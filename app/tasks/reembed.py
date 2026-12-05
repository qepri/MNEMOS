"""Re-embed every chunk and concept with the configured EMBEDDING_MODEL, gated and reversible.

Feature 011, US2 (specs/011-qwen3-retrieval-models/contracts/embedding-switch.md, sections 3-4).

The extracted text, summaries and hypergraph topology are preserved; only the
vector columns are rewritten. The run is gated:

1. preflight() refuses while a document is processing, the concept graph is
   being rebuilt, or another re-embed or rollback runs. The route and the CLI
   call it before .delay(); the task repeats the check after claiming the Redis
   key (SET NX). Ingest marks its document `processing` before it checks the
   key, so whichever of the two looks second sees the other and refuses.
2. snapshot: every current vector is copied into embedding_snapshot (untyped
   vector, so it survives a resize) with verified counts, before any vector is
   touched, and the snapshot is marked run_state='running'. A snapshot failure
   ends the task before stage 3. While a snapshot is `running` the library is
   `partial` (vectors from two models, possibly), and the snapshot is never
   replaced: a retry reuses it, so the original vectors cannot be lost to a
   snapshot of a half-rewritten library.
3. resize (dimension change only), chunks, concepts (from the bare name, as
   ingest embeds them), index (always rebuilt), record + run_state='done' in
   one transaction.

The run holds a Postgres advisory lock on a dedicated connection and the Redis
key; both are released whatever happens, the key only by its holder.
`flask reembed-rollback --yes` restores the snapshot exactly (reembed_rollback below).

Vectors are written with raw SQL, not through the ORM: the models declare
Vector(settings.EMBEDDING_DIMENSION) at import time, and pgvector's bind
processor would reject the other dimension during a resize or a rollback.
"""
import json
import logging
import time
import uuid
from typing import Optional

from sqlalchemy import text
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from app.extensions import celery_app, db
from app.services import embedding_record
from app.services.embedding_record import GRAPH_REPROCESS_KEY  # noqa: F401  (re-exported)
from app.services.embedder import EmbedderService
from config.settings import settings

logger = logging.getLogger(__name__)

CHUNK_BATCH = 1000
CONCEPT_BATCH = 500
UNRECORDED_MODEL = "(unrecorded)"
VECTOR_TABLES = ("chunks", "concepts")
DDL_LOCK_TIMEOUT = "30s"
# A document deferred by the guard is `processing` for a moment on every retry
# (it commits that before it checks); look again before calling it busy.
DROP_LOCK_TIMEOUT = "3s"
DROP_ATTEMPTS = 10
DROP_RETRY_DELAY_SECONDS = 2
BUSY_RECHECKS = 3
BUSY_RECHECK_DELAY_SECONDS = 0.5


class ReembedRefused(RuntimeError):
    """The re-embed (or rollback) did not start; nothing was changed."""


def _current_vector_dim(table: str) -> Optional[int]:
    """The pgvector column's dimension (atttypmod). None if unknown."""
    try:
        row = db.session.execute(text(
            "SELECT atttypmod FROM pg_attribute "
            "WHERE attrelid = CAST(:t AS regclass) AND attname = 'embedding'"
        ), {"t": table}).first()
        if row and row[0] and row[0] > 0:
            return int(row[0])
    except SQLAlchemyError:
        db.session.rollback()
    return None


def _lock_timeout():
    # An ALTER/DROP waiting for a lock queues every later reader behind it, so a
    # stuck wait would freeze search; fail instead (the snapshot is intact).
    db.session.execute(text(f"SET LOCAL lock_timeout = '{DDL_LOCK_TIMEOUT}'"))


def _resize_vector_column(table: str, new_dim: int):
    """ALTER the column to a new dimension. Existing values are cleared (the
    snapshot holds them). Does not commit."""
    logger.warning(f"Resizing {table}.embedding to vector({new_dim}). Existing vectors are cleared.")
    _lock_timeout()
    if table == "chunks":
        db.session.execute(text("DROP INDEX IF EXISTS ix_chunks_embedding"))
    db.session.execute(text(f"ALTER TABLE {table} ALTER COLUMN embedding TYPE vector({int(new_dim)}) USING NULL"))


def _drop_chunk_hnsw_index():
    """Drop the HNSW index in its own short transaction, before any vector changes.

    It is rebuilt from scratch at the end, also when the dimension did not
    change (an index updated row by row through a full rewrite keeps the old
    space's dead entries until vacuum). Dropping it first and alone keeps the
    ACCESS EXCLUSIVE lock to a moment: a DROP in the same transaction as the
    CREATE would hold it, blocking every read of `chunks`, for the whole build.
    Search is keyword-only during the run anyway. Commits.

    The DROP still has to wait for open readers (a streaming chat keeps its
    transaction open for the whole answer), and every new search queues behind
    a waiting DROP. So each attempt waits only DROP_LOCK_TIMEOUT, then lets the
    queue drain and tries again; the run calls it before the snapshot, so if it
    never gets the lock nothing has changed.
    """
    for attempt in range(1, DROP_ATTEMPTS + 1):
        try:
            db.session.execute(text(f"SET LOCAL lock_timeout = '{DROP_LOCK_TIMEOUT}'"))
            db.session.execute(text("DROP INDEX IF EXISTS ix_chunks_embedding"))
            db.session.commit()
            return
        except OperationalError as exc:
            db.session.rollback()
            if attempt == DROP_ATTEMPTS:
                raise RuntimeError(f"could not drop the HNSW index: lock timeout after {DROP_ATTEMPTS} "
                                   f"attempts (long-running searches or chats); nothing was changed, "
                                   f"retry later") from exc
            logger.warning(f"DROP INDEX waited {DROP_LOCK_TIMEOUT} for readers (attempt {attempt}); retrying")
            time.sleep(DROP_RETRY_DELAY_SECONDS)


def _create_chunk_hnsw_index():
    """Build the HNSW index. CREATE INDEX takes SHARE: readers go on, only
    writers (deferred while a re-embed runs) wait. Does not commit.

    Serial on purpose: a parallel build keeps maintenance_work_mem (256 MB) in
    /dev/shm, which Docker caps at 64 MB by default, and failed on the live
    library with "could not resize shared memory segment" (T215). A serial
    build uses backend-local memory; for this library it takes seconds."""
    _lock_timeout()
    db.session.execute(text("SET LOCAL max_parallel_maintenance_workers = 0"))
    db.session.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_chunks_embedding ON chunks "
        "USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64)"
    ))


def _vector_literal(vec) -> str:
    return "[" + ",".join(repr(float(x)) for x in vec) + "]"


def _processing_documents() -> list:
    rows = db.session.execute(text(
        "SELECT id FROM documents WHERE status = 'processing' ORDER BY id")).fetchall()
    return [str(r[0]) for r in rows]


def _graph_reprocess_running() -> bool:
    try:
        raw = embedding_record._redis().get(GRAPH_REPROCESS_KEY)
        return bool(raw) and json.loads(raw).get("status") == "processing"
    except Exception as exc:  # unreadable status: do not block on it
        logger.warning(f"Cannot read {GRAPH_REPROCESS_KEY}: {exc}")
        return False


def _busy() -> Optional[dict]:
    """Writers that would race a re-embed or a rollback, or None."""
    busy = _processing_documents()
    for _ in range(BUSY_RECHECKS):
        if not busy:
            break
        time.sleep(BUSY_RECHECK_DELAY_SECONDS)
        busy = _processing_documents()
    if busy:
        return {"reason": "documents_processing", "documents": busy,
                "error": f"{len(busy)} document(s) are being processed; retry when they finish "
                         f"(`flask documents-requeue-stuck` if a worker restart left them stuck)."}
    if _graph_reprocess_running():
        return {"reason": "graph_reprocess_active",
                "error": "The concept graph is being rebuilt; retry when it finishes."}
    return None


def preflight() -> Optional[dict]:
    """Why a re-embed must not start now, or None.

    A mismatched or partial library is allowed on purpose: the re-embed is how a
    mismatch is resolved, and a retry is how a partial run is finished. Documents
    deferred by the write guard stay `pending`, so they do not block it either.
    """
    if embedding_record.reembed_active() or embedding_record.db_lock_held():
        return {"reason": "reembed_active", "error": "A re-embed or rollback is already running."}
    return _busy()


def _refuse_if_busy():
    refusal = _busy()
    if refusal:
        detail = ", ".join(refusal.get("documents", [])) or refusal["error"]
        raise ReembedRefused(f"{refusal['reason']}: {detail}")


def _take_snapshot() -> dict:
    """Snapshot the current vectors and record (verified counts), marked `running`.

    An unfinished run's snapshot is kept, not replaced: the live vectors may be
    half rewritten, and the snapshot is then the only copy of the originals.
    """
    meta = embedding_record.get_snapshot_meta()
    if meta and meta["run_state"] == "running":
        logger.warning(f"The previous re-embed did not finish; keeping its snapshot of {meta['model']} "
                       f"({meta['dimension']}), {meta['chunks']} chunks, {meta['concepts']} concepts.")
        return {"model": meta["model"], "dimension": int(meta["dimension"]),
                "chunk": meta["chunks"], "concept": meta["concepts"], "reused": True}

    record = embedding_record.get_record()
    dimension = _current_vector_dim("chunks") or (record or {}).get("dimension") \
        or int(settings.EMBEDDING_DIMENSION)
    model = record["model"] if record else UNRECORDED_MODEL

    db.session.execute(text("DELETE FROM embedding_snapshot"))
    db.session.execute(text("DELETE FROM embedding_snapshot_meta"))
    counts = {}
    for kind, table in (("chunk", "chunks"), ("concept", "concepts")):
        copied = db.session.execute(text(
            f"INSERT INTO embedding_snapshot (kind, row_id, embedding) "
            f"SELECT '{kind}', id, embedding FROM {table} WHERE embedding IS NOT NULL")).rowcount
        expected = db.session.execute(text(
            f"SELECT count(*) FROM {table} WHERE embedding IS NOT NULL")).scalar()
        if copied != expected:
            raise RuntimeError(f"{table}: copied {copied} of {expected} vectors")
        counts[kind] = copied
    db.session.execute(text(
        "INSERT INTO embedding_snapshot_meta (id, model, dimension, chunk_count, concept_count, run_state) "
        "VALUES (1, :m, :d, :c, :k, 'running')"),
        {"m": model, "d": int(dimension), "c": counts["chunk"], "k": counts["concept"]})
    db.session.commit()
    embedding_record.invalidate()  # the library is now `partial` until the run finishes
    logger.info(f"Snapshot: {counts['chunk']} chunk and {counts['concept']} concept vectors "
                f"of {model} ({dimension})")
    return {"model": model, "dimension": int(dimension), **counts, "reused": False}


def _reembed_table(task, token: str, table: str, text_sql: str, batch_size: int, stage: str,
                   embedder) -> int:
    total = db.session.execute(text(f"SELECT count(*) FROM {table}")).scalar()
    done = 0
    last_id = None
    while True:
        where = "WHERE id > :last" if last_id is not None else ""
        rows = db.session.execute(text(
            f"SELECT id, {text_sql} AS body FROM {table} {where} ORDER BY id LIMIT :n"),
            {"last": last_id, "n": batch_size}).fetchall()
        if not rows:
            break
        vectors = embedder.embed([r.body or "" for r in rows])
        db.session.execute(
            text(f"UPDATE {table} SET embedding = CAST(:v AS vector) WHERE id = :id"),
            [{"id": r.id, "v": _vector_literal(v)} for r, v in zip(rows, vectors)])
        db.session.commit()
        # The solo pool does not enforce time_limit, so the key's TTL is the
        # only bound; keep it alive while the run makes progress. A key that is
        # gone or someone else's means ingest no longer waits for this run: stop.
        if embedding_record.refresh_reembed(token) is False:
            raise RuntimeError("lost the re-embed key mid-run (deleted or expired); stopping. "
                               "The library stays partial: run the re-embed again or roll back.")
        done += len(rows)
        last_id = rows[-1].id
        logger.info(f"{stage}: {done}/{total}")
        task.update_state(state="PROGRESS", meta={"stage": stage, "done": done, "total": total})
    return total


def _run(task, token: str) -> dict:
    target_dim = int(settings.EMBEDDING_DIMENSION)
    target_model = settings.EMBEDDING_MODEL
    logger.info(f"Re-embed starting. Target: {target_model} ({target_dim}d)")

    # Force a fresh embedder so a model swap mid-session is picked up.
    EmbedderService._model = None
    EmbedderService._client = None

    # Before the snapshot: a DROP that never gets its lock then leaves the
    # library exactly as it was, not `partial` with nothing changed.
    _drop_chunk_hnsw_index()

    task.update_state(state="PROGRESS", meta={"stage": "snapshot"})
    try:
        snapshot = _take_snapshot()
    except Exception as exc:
        db.session.rollback()
        _restore_index_after_failure()
        raise RuntimeError(f"snapshot failed: {exc}") from exc

    resized = [t for t in VECTOR_TABLES if (_current_vector_dim(t) or target_dim) != target_dim]
    if resized:
        task.update_state(state="PROGRESS", meta={"stage": "resize", "tables": resized})
        for table in resized:
            _resize_vector_column(table, target_dim)
        db.session.commit()

    embedder = EmbedderService()
    chunks = _reembed_table(task, token, "chunks", "content", CHUNK_BATCH, "chunks", embedder)
    # The bare name, as ingest embeds concepts (FR-005: re-embed used to add the
    # description, so re-embedded concepts drifted from freshly ingested ones).
    concepts = _reembed_table(task, token, "concepts", "name", CONCEPT_BATCH, "concepts", embedder)

    task.update_state(state="PROGRESS", meta={"stage": "index"})
    _create_chunk_hnsw_index()
    db.session.commit()

    task.update_state(state="PROGRESS", meta={"stage": "record"})
    db.session.execute(text("UPDATE documents SET embedding_model_used = :m"), {"m": target_model})
    embedding_record.set_record(target_model, target_dim, "reembed", commit=False)
    db.session.execute(text("UPDATE embedding_snapshot_meta SET run_state = 'done'"))
    db.session.commit()
    embedding_record.invalidate()

    logger.info("Re-embed complete.")
    return {"chunks": chunks, "concepts": concepts, "model": target_model,
            "dimension": target_dim, "snapshot": snapshot}


@celery_app.task(bind=True, soft_time_limit=10800, time_limit=14400)
def reembed_all(self):
    """Re-embed every chunk and concept with settings.EMBEDDING_MODEL (gated, see module doc)."""
    from app import create_app
    app = create_app()
    with app.app_context():
        token = self.request.id or f"sync-{uuid.uuid4().hex}"
        lock = _claim(token)
        try:
            _refuse_if_busy()
            return _run(self, token)
        finally:
            db.session.rollback()
            _release(token, lock)


def _claim(token: str):
    """Take the database lock, then the Redis key. Returns the lock's connection.

    The database lock excludes another re-embed or rollback even if the Redis
    key was deleted by hand; the key is what ingest and the other writers check.
    """
    lock = embedding_record.acquire_db_lock()
    if lock is None:
        raise ReembedRefused("reembed_active: a re-embed, rollback or concept backfill is running (database lock)")
    try:
        claimed = embedding_record.claim_reembed(token)
    except Exception:
        embedding_record.release_db_lock(lock)
        raise
    if not claimed:
        embedding_record.release_db_lock(lock)
        raise ReembedRefused("reembed_active: another re-embed or rollback holds the key")
    return lock


def _release(token: str, lock) -> None:
    # Invalidate before releasing: once the key is gone a writer may start, and
    # it must not do so on a cached state from before this run's commit.
    embedding_record.invalidate()
    embedding_record.release_reembed(token)
    embedding_record.release_db_lock(lock)


def rollback_plan() -> Optional[dict]:
    """What reembed_rollback would do, or None when there is no snapshot."""
    meta = embedding_record.get_snapshot_meta()
    if meta is None:
        return None
    return {
        "snapshot": meta,
        "record": embedding_record.get_record(),
        "columns": {t: _current_vector_dim(t) for t in VECTOR_TABLES},
        "busy": preflight(),
    }


def reembed_rollback() -> dict:
    """Restore the snapshot's vectors exactly, in one transaction (contract section 4).

    Gated like the re-embed: refused while a document is processing or the graph
    is being rebuilt, since those write configured-model vectors after the
    restore. Works from a finished or an unfinished (partial) run. Rows not in
    the snapshot (none, normally: writes are deferred while a snapshot is
    `running`) get NULL and are counted. The record returns to the snapshot's
    model with set_by='rollback'; the operator then sets the environment back.
    """
    meta = embedding_record.get_snapshot_meta()
    if meta is None:
        raise ReembedRefused("no snapshot to restore")
    _refuse_if_restored(meta)
    token = f"rollback-{uuid.uuid4().hex}"
    lock = _claim(token)
    try:
        meta = embedding_record.get_snapshot_meta()  # re-read under the lock
        _refuse_if_restored(meta)
        _refuse_if_busy()
        dim = int(meta["dimension"])
        if _current_vector_dim("chunks") == dim:
            _drop_chunk_hnsw_index()
        for table in VECTOR_TABLES:
            if _current_vector_dim(table) != dim:
                _resize_vector_column(table, dim)
        restored, cleared = {}, {}
        for kind, table in (("chunk", "chunks"), ("concept", "concepts")):
            restored[table] = db.session.execute(text(
                f"UPDATE {table} t SET embedding = s.embedding FROM embedding_snapshot s "
                f"WHERE s.kind = '{kind}' AND s.row_id = t.id")).rowcount
            cleared[table] = db.session.execute(text(
                f"UPDATE {table} SET embedding = NULL WHERE embedding IS NOT NULL AND id NOT IN "
                f"(SELECT row_id FROM embedding_snapshot WHERE kind = '{kind}')")).rowcount
        if meta["model"] == UNRECORDED_MODEL:
            db.session.execute(text("DELETE FROM library_embedding_model"))
        else:
            embedding_record.set_record(meta["model"], dim, "rollback", commit=False)
        db.session.execute(text("UPDATE embedding_snapshot_meta SET run_state = 'restored'"))
        db.session.commit()
        # At once, not after the index build (minutes): until then other
        # processes would search the restored vectors with a cached `ok`.
        embedding_record.invalidate()
        logger.warning(f"Rollback restored {restored} vectors of {meta['model']} ({dim}); "
                       f"cleared rows not in the snapshot: {cleared}")
    except ReembedRefused:
        db.session.rollback()
        _release(token, lock)
        raise
    except Exception:
        db.session.rollback()
        _restore_index_after_failure()
        _release(token, lock)
        raise
    except BaseException:
        _release(token, lock)
        raise

    # The restore is committed; an index build failure from here on does not
    # undo it, so it is reported instead of raised (flask embedding-rebuild-index).
    try:
        index = rebuild_chunk_index()
    finally:
        _release(token, lock)
    return {"model": meta["model"], "dimension": dim, "restored": restored, "cleared": cleared,
            "index": index}


def rebuild_chunk_index() -> bool:
    """Create the HNSW index if it is missing. False (logged) if the build fails."""
    try:
        _create_chunk_hnsw_index()
        db.session.commit()
        return True
    except Exception as exc:
        db.session.rollback()
        logger.error(f"The HNSW index could not be built ({exc}); vector search runs as an exact "
                     f"scan until `flask embedding-rebuild-index --yes` succeeds.")
        return False


def _refuse_if_restored(meta: dict) -> None:
    # A second restore would NULL every vector ingested since the first one.
    if meta and meta["run_state"] == "restored":
        raise ReembedRefused(f"already restored: the snapshot of {meta['model']} ({meta['dimension']}) "
                             f"was rolled back to; nothing to do")


def _restore_index_after_failure() -> None:
    """After a failure that left the vectors as they were, put back an index the run dropped."""
    rebuild_chunk_index()


# ponytail: in-process smoke check, run with `python -m app.tasks.reembed`
if __name__ == "__main__":
    from app import create_app
    app = create_app()
    with app.app_context():
        e = EmbedderService()
        v = e.embed("the quick brown fox jumps over the lazy dog")
        assert isinstance(v, list) and len(v) == settings.EMBEDDING_DIMENSION, \
            f"embed returned len {len(v) if hasattr(v, '__len__') else '?'}, expected {settings.EMBEDDING_DIMENSION}"
        for tbl in VECTOR_TABLES:
            dim = _current_vector_dim(tbl)
            assert dim == settings.EMBEDDING_DIMENSION, \
                f"{tbl}.embedding is vector({dim}), settings says {settings.EMBEDDING_DIMENSION}. Run reembed_all to align."
        print("OK: embedder + column dims match settings.")
