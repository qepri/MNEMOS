"""Re-embed concurrency (feature 011, US2, T214 second review).

- A re-embed and a rollback hold a Postgres advisory lock on a dedicated
  connection for their whole run, so they exclude each other even if the Redis
  key is deleted by hand (it dies with the connection, unlike a TTL).
- A run that loses its Redis key stops instead of carrying on unseen.
- The HNSW index is dropped before any vector changes and only created at the
  end, so no exclusive lock is held while it builds (readers keep reading).
- A rollback releases the key only after it has invalidated every cache, and a
  restored snapshot cannot be restored twice.
- Summary and hypergraph tasks mark their document `processing` before checking
  the guard (as ingest does), so a CLI rollback sees them.
- The graph rebuild sets its flag before checking the guard, and refreshes it
  while it runs.
"""
import pytest

from tests.factories import make_document
from tests.pipeline.test_reembed import (  # noqa: F401  (fixtures)
    OLD_MODEL,
    _index_exists,
    _vectors,
    library,
)

pytestmark = [pytest.mark.pipeline, pytest.mark.embedding_guard]


@pytest.fixture
def foreign_db_lock(app):
    """Another process holding the re-embed advisory lock."""
    from app.extensions import db
    from app.services import embedding_record as er

    with app.app_context():
        conn = db.engine.connect()
        assert conn.execute(db.text("SELECT pg_try_advisory_lock(:k)"), {"k": er.REEMBED_DB_LOCK}).scalar()
        conn.commit()
        try:
            yield
        finally:
            conn.execute(db.text("SELECT pg_advisory_unlock(:k)"), {"k": er.REEMBED_DB_LOCK})
            conn.commit()
            conn.close()


# --- the database lock ----------------------------------------------------------------

def test_rollback_is_refused_while_another_process_holds_the_db_lock(app, guard_env, library, fake_embeddings,
                                                                      foreign_db_lock):
    from app.services import embedding_record as er
    from app.tasks.reembed import ReembedRefused, reembed_rollback

    # A snapshot to roll back to, written as if by an earlier run.
    from app.extensions import db
    guard_env.session.execute(db.text(
        "INSERT INTO embedding_snapshot_meta (id, model, dimension, chunk_count, concept_count, run_state) "
        "VALUES (1, :m, 1024, 0, 0, 'done')"), {"m": OLD_MODEL})
    guard_env.session.commit()
    assert er.reembed_active() is False  # the Redis key is gone, the run is not

    with pytest.raises(ReembedRefused, match="reembed_active"):
        reembed_rollback()
    assert er.reembed_active() is False  # the refused rollback leaves no key behind


def test_reembed_is_refused_while_another_process_holds_the_db_lock(guard_env, library, fake_embeddings,
                                                                    foreign_db_lock):
    from app.tasks.reembed import preflight, reembed_all

    fake_embeddings.install()
    before = _vectors(guard_env.session, "chunks")

    assert preflight()["reason"] == "reembed_active"
    result = reembed_all.apply()

    assert result.failed() and "reembed_active" in str(result.result)
    assert _vectors(guard_env.session, "chunks") == before


def test_clear_lock_refuses_while_a_run_holds_the_db_lock(app, guard_env, foreign_db_lock):
    from app.services import embedding_record as er

    er.claim_reembed("live-task")
    result = app.test_cli_runner().invoke(args=["reembed-clear-lock", "--yes"])

    assert result.exit_code == 1
    assert "running" in result.output
    assert er.reembed_active() is True


def test_db_lock_is_released_after_a_run(guard_env, library, fake_embeddings):
    from app.services import embedding_record as er
    from app.tasks.reembed import reembed_all

    fake_embeddings.install()
    assert reembed_all.apply().successful()
    assert er.db_lock_held() is False


# --- losing the Redis key --------------------------------------------------------------------

def test_a_run_that_loses_its_key_stops_and_leaves_the_new_holder_alone(guard_env, library, fake_embeddings,
                                                                         monkeypatch):
    from app.services import embedding_record as er
    from app.services.embedder import EmbedderService
    from app.tasks import reembed

    fake_embeddings.install()
    monkeypatch.setattr(reembed, "CHUNK_BATCH", 1)
    real = EmbedderService.embed

    def _key_stolen(self, texts):
        guard_env.redis().set(er.REEMBED_KEY, "intruder")
        return real(self, texts)

    monkeypatch.setattr(EmbedderService, "embed", _key_stolen)
    result = reembed.reembed_all.apply()

    assert result.failed() and "lost" in str(result.result)
    assert guard_env.redis().get(er.REEMBED_KEY) == "intruder"
    er.reset_cache()
    assert er.state() == er.PARTIAL
    assert guard_env.record() == (OLD_MODEL, 1024, "migration")


# --- index: dropped first, built last, no exclusive lock while building ----------------------

def test_the_index_is_gone_before_any_vector_changes(guard_env, library, fake_embeddings, monkeypatch):
    from app.services.embedder import EmbedderService
    from app.tasks.reembed import reembed_all

    fake_embeddings.install()
    seen = []
    real = EmbedderService.embed

    def _spy(self, texts):
        seen.append(_index_exists(guard_env.session))
        return real(self, texts)

    monkeypatch.setattr(EmbedderService, "embed", _spy)
    assert reembed_all.apply().successful()

    assert seen and not any(seen)
    assert _index_exists(guard_env.session)


def test_index_creation_does_not_take_an_exclusive_lock(guard_env, library, fake_embeddings, monkeypatch):
    from app.extensions import db
    from app.tasks import reembed

    fake_embeddings.install()
    statements = []
    real_execute = db.session.execute

    def _record(stmt, *args, **kwargs):
        statements.append(str(stmt))
        return real_execute(stmt, *args, **kwargs)

    monkeypatch.setattr(db.session, "execute", _record)
    assert reembed.reembed_all.apply().successful()
    monkeypatch.undo()

    create = [i for i, s in enumerate(statements) if s.startswith("CREATE INDEX")]
    drops = [i for i, s in enumerate(statements) if s.startswith("DROP INDEX")]
    assert create and drops
    # The drop comes before any vector write, and nothing drops after the create
    # (a DROP in the create's transaction would hold ACCESS EXCLUSIVE through the build).
    first_update = min(i for i, s in enumerate(statements) if s.startswith("UPDATE chunks SET embedding"))
    assert max(drops) < first_update < create[-1]


# --- rollback ordering and double restore ---------------------------------------------------

def test_rollback_invalidates_caches_before_releasing_the_key(app, guard_env, library, fake_embeddings, monkeypatch):
    from app.services import embedding_record as er
    from app.tasks.reembed import reembed_all, reembed_rollback

    fake_embeddings.install()
    assert reembed_all.apply().successful()
    order = []
    real_invalidate, real_release = er.invalidate, er.release_reembed
    monkeypatch.setattr(er, "invalidate", lambda: order.append("invalidate") or real_invalidate())
    monkeypatch.setattr(er, "release_reembed", lambda token=None: order.append("release") or real_release(token))

    reembed_rollback()

    assert order[-1] == "release"
    assert "invalidate" in order[:-1]


def test_a_restored_snapshot_cannot_be_restored_again(app, guard_env, library, fake_embeddings):
    from app.tasks.reembed import reembed_all

    fake_embeddings.install()
    assert reembed_all.apply().successful()
    runner = app.test_cli_runner()
    assert runner.invoke(args=["reembed-rollback", "--yes"]).exit_code == 0
    after_first = _vectors(guard_env.session, "chunks")

    again = runner.invoke(args=["reembed-rollback", "--yes"])

    assert again.exit_code == 1
    assert "already restored" in again.output
    assert _vectors(guard_env.session, "chunks") == after_first


def test_rollback_is_refused_while_the_graph_is_being_rebuilt(app, guard_env, library, fake_embeddings):
    from app.services import embedding_record as er
    from app.tasks.reembed import GRAPH_REPROCESS_KEY, reembed_all

    fake_embeddings.install()
    assert reembed_all.apply().successful()
    er._redis().set(GRAPH_REPROCESS_KEY, '{"status": "processing"}')
    try:
        result = app.test_cli_runner().invoke(args=["reembed-rollback", "--yes"])
    finally:
        er._redis().delete(GRAPH_REPROCESS_KEY)

    assert result.exit_code == 1
    assert "graph_reprocess_active" in result.output
    assert guard_env.record() == ("test/model-a", 1024, "reembed")


# --- tasks mark their document processing before checking ------------------------------------

def _status_when_checked(guard_env, doc, monkeypatch, blocked):
    from app.services import embedding_record as er

    seen = []

    def _check():
        guard_env.session.expire_all()
        seen.append(guard_env.session.get(type(doc), doc.id).status)
        guard_env.session.commit()
        return blocked

    monkeypatch.setattr(er, "writes_blocked", _check)
    return seen


@pytest.mark.parametrize("blocked", [None, "reembed_active"])
def test_summary_task_is_processing_when_it_checks_and_restores_status(guard_env, monkeypatch, blocked):
    from app.services.summary_service import SummaryService
    from app.tasks.processing import generate_summary_task

    guard_env.set_record()
    doc = make_document(guard_env.session, status="completed")
    guard_env.session.commit()
    seen = _status_when_checked(guard_env, doc, monkeypatch, blocked)
    monkeypatch.setattr(generate_summary_task, "apply_async", lambda *a, **k: None)
    monkeypatch.setattr(SummaryService, "generate_summary", staticmethod(lambda doc_id: None))

    generate_summary_task.apply(args=[str(doc.id)])

    assert seen == ["processing"]
    guard_env.session.expire_all()
    guard_env.session.refresh(doc)
    assert doc.status == "completed"


@pytest.mark.parametrize("blocked", [None, "reembed_active"])
def test_hypergraph_task_is_processing_while_it_runs_and_restores_status(guard_env, monkeypatch, blocked):
    from app.services.hypergraph_extractor import HypergraphExtractor
    from app.tasks.processing import reprocess_hypergraph_task

    guard_env.set_record()
    doc = make_document(guard_env.session, status="completed")
    guard_env.session.commit()
    seen = _status_when_checked(guard_env, doc, monkeypatch, blocked)
    during = []

    def _extract(doc_id):
        guard_env.session.expire_all()
        during.append(guard_env.session.get(type(doc), doc.id).status)
        guard_env.session.commit()

    monkeypatch.setattr(reprocess_hypergraph_task, "apply_async", lambda *a, **k: None)
    monkeypatch.setattr(HypergraphExtractor, "process_document", staticmethod(_extract))

    reprocess_hypergraph_task.apply(args=[str(doc.id)])

    assert seen == ["processing"]
    assert during == ([] if blocked else ["processing"])
    guard_env.session.expire_all()
    guard_env.session.refresh(doc)
    assert doc.status == "completed"


def test_ingest_blocked_mid_run_is_deferred_not_failed(guard_env, fake_embeddings, monkeypatch):
    from app.models.chunk import Chunk
    from app.services import embedding_record as er
    from app.tasks import pipeline
    from app.tasks.processing import process_document_task

    fake_embeddings.install()
    guard_env.set_record()
    doc = make_document(guard_env.session, status="pending")
    guard_env.session.commit()
    answers = iter([None, er.REEMBED_ACTIVE])  # free at the start, blocked by the embed stage
    monkeypatch.setattr(er, "writes_blocked", lambda: next(answers))
    monkeypatch.setattr(pipeline, "stage_extract", lambda d: [{"text": "a chunk"}])
    monkeypatch.setattr(pipeline, "stage_detect_language", lambda d, c: "english")
    queued = []
    monkeypatch.setattr(process_document_task, "apply_async", lambda *a, **k: queued.append(k))

    result = process_document_task.apply(args=[str(doc.id)])

    assert result.successful(), result.result
    assert queued and queued[0]["countdown"] == 60
    guard_env.session.expire_all()
    guard_env.session.refresh(doc)
    assert doc.status == "pending"
    assert doc.metadata_["pipeline"]["waiting"]["reason"] == er.REEMBED_ACTIVE
    assert guard_env.session.query(Chunk).filter_by(document_id=doc.id).count() == 0


# --- graph rebuild flag ---------------------------------------------------------------------

def test_graph_rebuild_sets_its_flag_before_checking_and_clears_it_when_refused(app, guard_env, monkeypatch):
    import json

    from app.services import embedding_record as er

    seen = []

    def _check():
        raw = er._redis().get(er.GRAPH_REPROCESS_KEY)
        seen.append(json.loads(raw)["status"] if raw else None)
        return er.MISMATCH

    monkeypatch.setattr(er, "writes_blocked", _check)
    try:
        resp = app.test_client().post("/api/reasoning/reprocess", json={"missing_only": True})
        assert resp.status_code == 409
        assert seen == ["processing"]
        raw = er._redis().get(er.GRAPH_REPROCESS_KEY)
        assert raw is None or json.loads(raw)["status"] != "processing"
    finally:
        er._redis().delete(er.GRAPH_REPROCESS_KEY)


def test_graph_rebuild_refreshes_its_flag_for_every_document(app, guard_env, monkeypatch):
    from app.api import reasoning
    from app.services.hypergraph_extractor import HypergraphExtractor

    for _ in range(3):
        make_document(guard_env.session, status="completed")
    guard_env.session.commit()
    sets = []
    real_set = reasoning.set_reprocessing_status
    monkeypatch.setattr(reasoning, "set_reprocessing_status",
                        lambda value, ttl=3600: sets.append(value["status"]) or real_set(value, ttl))
    monkeypatch.setattr(HypergraphExtractor, "process_document", staticmethod(lambda doc_id: None))

    try:
        reasoning._run_graph_rebuild(app, missing_only=True)
    finally:
        guard_env.redis().delete(reasoning._REPROCESS_KEY)

    assert sets.count("processing") >= 3
    assert sets[-1] == "completed"


# --- a waiting document that flashes `processing` does not refuse the re-embed ---------------

def test_a_document_that_is_only_briefly_processing_does_not_refuse(guard_env, monkeypatch):
    from app.tasks import reembed

    answers = iter([["doc-flashing"], []])
    monkeypatch.setattr(reembed, "_processing_documents", lambda: next(answers, []))
    monkeypatch.setattr(reembed, "BUSY_RECHECK_DELAY_SECONDS", 0)

    assert reembed.preflight() is None


def test_a_document_that_stays_processing_still_refuses(guard_env, monkeypatch):
    from app.tasks import reembed

    monkeypatch.setattr(reembed, "_processing_documents", lambda: ["doc-real"])
    monkeypatch.setattr(reembed, "BUSY_RECHECK_DELAY_SECONDS", 0)

    assert reembed.preflight()["documents"] == ["doc-real"]
