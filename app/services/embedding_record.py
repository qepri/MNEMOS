"""Which embedding model produced the library's vectors, and may we use or write them now?

Feature 011, US2 (specs/011-qwen3-retrieval-models/contracts/embedding-switch.md, section 2).

The library-level record (table library_embedding_model, one row) names the model and
dimension that produced every stored chunk and concept vector. It is compared with the
configured settings:

- ok          record matches the configured model and dimension
- unset       no record and no stored vectors (an empty library; the first ingest writes it)
- mismatch    record exists, model or dimension differs from the configuration
- unrecorded  no record but stored vectors exist (e.g. a pre-a008 dump restored);
              treated exactly like a mismatch until `flask embedding-adopt --yes` or a re-embed
- partial     a re-embed started and did not finish (snapshot run_state 'running'), so the
              vectors may come from two models. Reverting the configuration does not clear
              it; only a finished retry or `flask reembed-rollback --yes` does
- unknown     the guard could not read its tables (e.g. a008 not applied yet). Fails closed
              and is never cached

A blocking state never raises: retrieval skips the vector pass (keyword-only) and vector
writes are deferred (writes_blocked). Mixing two vector spaces in one search is the failure
this module exists to prevent; a wrong-space cosine still returns plausible-looking neighbours.

The state is cached per process for CACHE_TTL_SECONDS, and also keyed by a Redis
generation counter: whatever changes the record or the snapshot's run_state calls
invalidate() after committing, so the other processes (app, worker, mcp, a CLI) recompute
on their next call instead of up to 30 s later. Without Redis the TTL alone applies.
"""
import logging
import time
from contextlib import contextmanager
from typing import Optional

import redis
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.extensions import db
from config.settings import settings

logger = logging.getLogger(__name__)

OK = "ok"
UNSET = "unset"
MISMATCH = "mismatch"
UNRECORDED = "unrecorded"
PARTIAL = "partial"
UNKNOWN = "unknown"
BLOCKING_STATES = (MISMATCH, UNRECORDED, PARTIAL, UNKNOWN)
REEMBED_ACTIVE = "reembed_active"

CACHE_TTL_SECONDS = 30
REEMBED_KEY = "mnemos:reembed:active"
REEMBED_KEY_TTL_SECONDS = 4 * 3600
# pg advisory lock held by a re-embed or rollback for its whole run (any int; "mnem").
REEMBED_DB_LOCK = 0x6D6E656D
GENERATION_KEY = "mnemos:embedding:generation"
# Set by POST /api/reasoning/reprocess while it rebuilds the concept graph (it
# writes concept vectors from a thread in the app process, outside Celery).
GRAPH_REPROCESS_KEY = "mnemos:reprocessing_status"

SET_BY_VALUES = ("migration", "ingest", "reembed", "rollback", "adopt")

_cache = {"state": None, "at": 0.0, "gen": None}
_redis_client = None

# Delete / extend the key only while it still holds our token, so a task whose
# key expired and was re-claimed cannot release or prolong the new holder's.
_RELEASE_IF_OWNER = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0"
_REFRESH_IF_OWNER = ("if redis.call('get', KEYS[1]) == ARGV[1] then "
                     "return redis.call('expire', KEYS[1], ARGV[2]) end return 0")


def _redis():
    global _redis_client
    if _redis_client is None:
        _redis_client = redis.from_url(settings.REDIS_URL, decode_responses=True)
    return _redis_client


def configured() -> dict:
    return {"model": settings.EMBEDDING_MODEL, "dimension": int(settings.EMBEDDING_DIMENSION)}


def reset_cache() -> None:
    """Forget this process's cached state (other processes keep theirs)."""
    _cache["state"] = None
    _cache["at"] = 0.0
    _cache["gen"] = None


def _generation() -> Optional[str]:
    try:
        return _redis().get(GENERATION_KEY)
    except redis.RedisError:
        return None


def bump_generation() -> None:
    try:
        _redis().incr(GENERATION_KEY)
    except redis.RedisError as exc:
        logger.warning("embedding_record: cannot bump %s (other processes catch up within %ss): %s",
                       GENERATION_KEY, CACHE_TTL_SECONDS, exc)


def invalidate() -> None:
    """Call after committing a change to the record or the snapshot's run_state."""
    reset_cache()
    bump_generation()


def get_record() -> Optional[dict]:
    """The stored record, read from the database (never cached)."""
    row = db.session.execute(text(
        "SELECT model, dimension, set_by, updated_at FROM library_embedding_model WHERE id = 1"
    )).first()
    if row is None:
        return None
    return {"model": row.model, "dimension": row.dimension, "set_by": row.set_by,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None}


def _has_stored_vectors() -> bool:
    return bool(db.session.execute(text(
        "SELECT EXISTS (SELECT 1 FROM chunks WHERE embedding IS NOT NULL) "
        "OR EXISTS (SELECT 1 FROM concepts WHERE embedding IS NOT NULL)")).scalar())


def _run_unfinished() -> bool:
    return bool(db.session.execute(text(
        "SELECT EXISTS (SELECT 1 FROM embedding_snapshot_meta WHERE run_state = 'running')")).scalar())


def _compute_state() -> str:
    if _run_unfinished():
        return PARTIAL
    record = get_record()
    if record is None:
        return UNRECORDED if _has_stored_vectors() else UNSET
    want = configured()
    if record["model"] == want["model"] and int(record["dimension"]) == want["dimension"]:
        return OK
    return MISMATCH


def state() -> str:
    """The cached guard state. Logs one ERROR per cache period while blocking."""
    now = time.monotonic()
    gen = _generation()
    if (_cache["state"] is not None and now - _cache["at"] < CACHE_TTL_SECONDS
            and _cache["gen"] == gen):
        return _cache["state"]
    try:
        current = _compute_state()
    except SQLAlchemyError as exc:
        db.session.rollback()
        logger.error("embedding model guard cannot read its tables (%s); vector search and "
                     "vector writes stay off until it can (flask db upgrade?)", exc)
        reset_cache()
        return UNKNOWN
    _cache.update(state=current, at=now, gen=gen)
    if current in BLOCKING_STATES:
        if current == PARTIAL:
            logger.error("embedding model partial: a re-embed did not finish, so the stored vectors "
                         "may come from two models. Vector search and vector writes are disabled. "
                         "Run the re-embed again (it keeps the saved vectors) or `flask reembed-rollback --yes`.")
        else:
            record = get_record()
            stored = f"{record['model']} ({record['dimension']})" if record else "no record"
            want = configured()
            logger.error(
                "embedding model %s: library vectors are %s, configured model is %s (%s). "
                "Vector search and vector writes are disabled until the configuration matches, "
                "or the library is re-embedded / adopted (flask embedding-status).",
                current, stored, want["model"], want["dimension"])
    return current


def vectors_usable() -> bool:
    """May retrieval run a vector pass? (unset is fine: there is nothing to mix with.)"""
    return state() not in BLOCKING_STATES


def set_record(model: str, dimension: int, set_by: str, commit: bool = True) -> None:
    """Upsert the record. With commit=False the caller commits, then calls invalidate()."""
    if set_by not in SET_BY_VALUES:
        raise ValueError(f"set_by must be one of {SET_BY_VALUES}, got {set_by!r}")
    db.session.execute(text(
        "INSERT INTO library_embedding_model (id, model, dimension, set_by, updated_at) "
        "VALUES (1, :m, :d, :s, now()) "
        "ON CONFLICT (id) DO UPDATE SET model = EXCLUDED.model, dimension = EXCLUDED.dimension, "
        "set_by = EXCLUDED.set_by, updated_at = now()"),
        {"m": model, "d": int(dimension), "s": set_by})
    if commit:
        db.session.commit()
        invalidate()
    else:
        reset_cache()


def record_first_ingest(commit: bool = True) -> bool:
    """Write the record from the configuration if none exists. Returns True if written.

    Called by stage_embed_and_save after the first vectors of an empty library are saved.
    ON CONFLICT DO NOTHING: an existing record is never overwritten by ingest.
    """
    want = configured()
    result = db.session.execute(text(
        "INSERT INTO library_embedding_model (id, model, dimension, set_by) "
        "VALUES (1, :m, :d, 'ingest') ON CONFLICT (id) DO NOTHING"),
        {"m": want["model"], "d": want["dimension"]})
    written = bool(result.rowcount)
    if commit:
        db.session.commit()
    if written and commit:
        invalidate()
    else:
        reset_cache()
    return written


def reembed_active() -> bool:
    try:
        return bool(_redis().exists(REEMBED_KEY))
    except redis.RedisError as exc:
        # Without Redis no task runs at all, so there is no re-embed to protect.
        logger.warning("embedding_record: cannot read %s from Redis: %s", REEMBED_KEY, exc)
        return False


def reembed_holder() -> Optional[dict]:
    """Who holds the re-embed key and for how long, or None."""
    r = _redis()
    token = r.get(REEMBED_KEY)
    if token is None:
        return None
    return {"token": token, "ttl_seconds": r.ttl(REEMBED_KEY)}


def claim_reembed(token: str) -> bool:
    """SET NX with a TTL. False when another re-embed or rollback holds the key."""
    return bool(_redis().set(REEMBED_KEY, token or "unknown", nx=True, ex=REEMBED_KEY_TTL_SECONDS))


def refresh_reembed(token: str) -> Optional[bool]:
    """Extend the key's TTL while `token` still holds it (called once per batch).

    True: extended. False: the key is gone or held by someone else (the caller
    must stop). None: Redis did not answer (transient; the caller carries on,
    the database lock still excludes a rollback).
    """
    try:
        return bool(_redis().eval(_REFRESH_IF_OWNER, 1, REEMBED_KEY, token, REEMBED_KEY_TTL_SECONDS))
    except redis.RedisError as exc:
        logger.warning("embedding_record: cannot refresh %s: %s", REEMBED_KEY, exc)
        return None


def acquire_db_lock():
    """Take the re-embed/rollback advisory lock on a dedicated connection.

    Returns the connection (pass it to release_db_lock), or None when another
    process holds it. Unlike the Redis key it cannot expire or be deleted by
    hand while its holder lives, and it dies with the holder's connection.
    """
    conn = db.engine.connect()
    try:
        got = conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": REEMBED_DB_LOCK}).scalar()
        conn.commit()
    except Exception:
        conn.invalidate()
        conn.close()
        raise
    if got:
        return conn
    conn.close()
    return None


def release_db_lock(conn) -> None:
    if conn is None:
        return
    try:
        conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": REEMBED_DB_LOCK})
        conn.commit()
        conn.close()
    except Exception as exc:
        # Never hand a connection that may still hold the lock back to the pool.
        logger.error("embedding_record: cannot release the re-embed database lock (%s); dropping the connection", exc)
        conn.invalidate()
        conn.close()


@contextmanager
def writer_lock():
    """Hold the re-embed lock in shared mode while writing vectors outside Celery
    (the concept backfill route). Yields False when a re-embed or rollback holds
    it exclusively; while held, a re-embed or rollback cannot start."""
    conn = db.engine.connect()
    held = False
    try:
        held = bool(conn.execute(text("SELECT pg_try_advisory_lock_shared(:k)"),
                                 {"k": REEMBED_DB_LOCK}).scalar())
        conn.commit()
        yield held
    finally:
        try:
            if held:
                conn.execute(text("SELECT pg_advisory_unlock_shared(:k)"), {"k": REEMBED_DB_LOCK})
                conn.commit()
            conn.close()
        except Exception as exc:
            logger.error("embedding_record: cannot release the shared writer lock (%s); dropping the connection", exc)
            conn.invalidate()
            conn.close()


def index_present() -> Optional[bool]:
    """Does the chunk HNSW index exist? None if it cannot be read."""
    try:
        return bool(db.session.execute(text(
            "SELECT EXISTS (SELECT 1 FROM pg_indexes WHERE indexname = 'ix_chunks_embedding')")).scalar())
    except SQLAlchemyError:
        db.session.rollback()
        return None


def db_lock_held() -> bool:
    """Does any process (this one included, on another connection) hold the lock?"""
    try:
        conn = acquire_db_lock()
    except SQLAlchemyError as exc:
        logger.warning("embedding_record: cannot check the re-embed database lock: %s", exc)
        return False
    if conn is None:
        return True
    release_db_lock(conn)
    return False


def release_reembed(token: Optional[str] = None) -> None:
    """Delete the key if `token` holds it. token=None deletes it unconditionally
    (only `flask reembed-clear-lock --yes`, after the operator saw the holder)."""
    try:
        if token is None:
            _redis().delete(REEMBED_KEY)
        else:
            _redis().eval(_RELEASE_IF_OWNER, 1, REEMBED_KEY, token)
    except redis.RedisError as exc:
        logger.error("embedding_record: cannot clear %s (expires in %ss): %s",
                     REEMBED_KEY, REEMBED_KEY_TTL_SECONDS, exc)


def writes_blocked() -> Optional[str]:
    """Why vector writes must wait: 'reembed_active' or a blocking state, or None."""
    if reembed_active():
        return REEMBED_ACTIVE
    current = state()
    if current in BLOCKING_STATES:
        return current
    return None


def get_snapshot_meta() -> Optional[dict]:
    row = db.session.execute(text(
        "SELECT model, dimension, chunk_count, concept_count, created_at, run_state "
        "FROM embedding_snapshot_meta WHERE id = 1")).first()
    if row is None:
        return None
    return {"model": row.model, "dimension": row.dimension, "chunks": row.chunk_count,
            "concepts": row.concept_count, "run_state": row.run_state,
            "created_at": row.created_at.isoformat() if row.created_at else None}


def status() -> dict:
    """The contract section 3 shape, shared by the route, the CLI and the MCP tool.

    Recomputes the state (does not trust the cache), since an operator asking is
    exactly when a stale answer would mislead.
    """
    reset_cache()
    current = state()
    try:
        record, snapshot = get_record(), get_snapshot_meta()
    except SQLAlchemyError:
        db.session.rollback()
        record = snapshot = None
    return {
        "state": current,
        "configured": configured(),
        "record": record,
        "snapshot": snapshot,
        # The key outlives a killed run by up to its TTL; the database lock does
        # not, so "running" is the lock and a key without it is a leftover.
        "reembed_active": reembed_active(),
        "reembed_running": db_lock_held(),
        "index_present": index_present(),
    }
