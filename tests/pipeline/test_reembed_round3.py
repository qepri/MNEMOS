"""Re-embed concurrency, third review of feature 011 slice 2b (T214).

- A rollback invalidates every cache as soon as it commits, not after the index build.
- The index is dropped before the snapshot, so a DROP that times out (a long
  streaming chat) leaves the library untouched instead of `partial`.
- A rollback whose index build fails after the commit reports it and points at
  `flask embedding-rebuild-index`; it does not pretend the rollback failed.
- The lock connection is released when claiming the Redis key raises.
- "Re-embed running" means the database lock is held, not only that the key exists.
- `documents-requeue-stuck --yes` refuses when no worker answers (a busy solo
  worker cannot), unless `--force`; it skips documents in active tasks.
- The concept backfill route holds the database lock in shared mode, so it and a
  re-embed or rollback exclude each other.
- The graph rebuild: parses the body before raising its flag, restores the
  previous status when refused, keeps a long TTL, includes `processing` documents.
- Summary/hypergraph tasks restore a status only if it is still `processing`, and
  restore it when deferring itself fails.
"""
import json

import pytest

from tests.factories import make_chunk, make_document
from tests.pipeline.test_reembed import _index_exists, _vectors, library  # noqa: F401
from tests.pipeline.test_reembed_concurrency import foreign_db_lock  # noqa: F401

pytestmark = [pytest.mark.pipeline, pytest.mark.embedding_guard]


# --- rollback timing and index failures --------------------------------------------------

def test_rollback_invalidates_before_building_the_index(guard_env, library, fake_embeddings, monkeypatch):
    from app.services import embedding_record as er
    from app.tasks import reembed

    fake_embeddings.install()
    assert reembed.reembed_all.apply().successful()
    order = []
    real_invalidate, real_create = er.invalidate, reembed._create_chunk_hnsw_index
    monkeypatch.setattr(er, "invalidate", lambda: order.append("invalidate") or real_invalidate())
    monkeypatch.setattr(reembed, "_create_chunk_hnsw_index", lambda: order.append("create") or real_create())

    reembed.reembed_rollback()

    assert "create" in order and order.index("invalidate") < order.index("create")


def test_a_failed_index_drop_leaves_the_library_untouched(guard_env, library, fake_embeddings, monkeypatch):
    from app.services import embedding_record as er
    from app.tasks import reembed

    fake_embeddings.install()
    before = _vectors(guard_env.session, "chunks")

    def _timeout():
        raise RuntimeError("canceling statement due to lock timeout")

    monkeypatch.setattr(reembed, "_drop_chunk_hnsw_index", _timeout)
    result = reembed.reembed_all.apply()

    assert result.failed() and "lock timeout" in str(result.result)
    assert er.get_snapshot_meta() is None
    er.reset_cache()
    assert er.state() != er.PARTIAL
    assert _vectors(guard_env.session, "chunks") == before
    guard_env.session.commit()


def test_rollback_reports_a_failed_index_build_without_failing(app, guard_env, library, fake_embeddings, monkeypatch):
    from app.services import embedding_record as er
    from app.tasks import reembed

    fake_embeddings.install()
    assert reembed.reembed_all.apply().successful()

    def _no_space():
        raise RuntimeError("could not extend file: No space left on device")

    monkeypatch.setattr(reembed, "_create_chunk_hnsw_index", _no_space)
    result = app.test_cli_runner().invoke(args=["reembed-rollback", "--yes"])
    monkeypatch.undo()

    assert result.exit_code == 0, result.output
    assert "embedding-rebuild-index" in result.output
    assert "EMBEDDING_MODEL=" in result.output
    assert er.get_snapshot_meta()["run_state"] == "restored"
    assert not _index_exists(guard_env.session)

    rebuilt = app.test_cli_runner().invoke(args=["embedding-rebuild-index", "--yes"])
    assert rebuilt.exit_code == 0, rebuilt.output
    assert _index_exists(guard_env.session)


def test_status_reports_a_missing_index(app, guard_env, library):
    from app.extensions import db
    from app.services import embedding_record as er

    guard_env.session.execute(db.text("DROP INDEX IF EXISTS ix_chunks_embedding"))
    guard_env.session.commit()

    assert er.status()["index_present"] is False
    out = app.test_cli_runner().invoke(args=["embedding-status"]).output
    assert "embedding-rebuild-index" in out


def test_the_db_lock_is_released_when_claiming_the_key_raises(guard_env, library, fake_embeddings, monkeypatch):
    import redis

    from app.services import embedding_record as er
    from app.tasks.reembed import reembed_all

    def _down(token):
        raise redis.ConnectionError("redis is down")

    monkeypatch.setattr(er, "claim_reembed", _down)
    assert reembed_all.apply().failed()
    monkeypatch.undo()
    assert er.db_lock_held() is False


# --- running vs a key left behind -----------------------------------------------------------

def test_a_key_without_the_db_lock_is_not_reported_as_running(app, guard_env):
    from app.services import embedding_record as er

    er.claim_reembed("dead-task")
    status = er.status()

    assert status["reembed_active"] is True
    assert status["reembed_running"] is False
    out = app.test_cli_runner().invoke(args=["embedding-status"]).output
    assert "reembed-clear-lock" in out


def test_a_held_db_lock_is_reported_as_running(guard_env, foreign_db_lock):
    from app.services import embedding_record as er

    er.claim_reembed("live-task")
    assert er.status()["reembed_running"] is True


# --- requeue-stuck --------------------------------------------------------------------------

def _stuck(guard_env, monkeypatch):
    from app.tasks.processing import process_document_task

    queued = []
    monkeypatch.setattr(process_document_task, "delay", lambda doc_id: queued.append(doc_id))
    doc = make_document(guard_env.session, status="processing")
    guard_env.session.commit()
    return doc, queued


def test_requeue_refuses_when_no_worker_answers(app, guard_env, monkeypatch):
    import app.cli as cli

    doc, queued = _stuck(guard_env, monkeypatch)
    monkeypatch.setattr(cli, "_documents_in_active_tasks", lambda: None)

    result = app.test_cli_runner().invoke(args=["documents-requeue-stuck", "--yes"])

    assert result.exit_code == 1 and "--force" in result.output
    assert queued == []
    forced = app.test_cli_runner().invoke(args=["documents-requeue-stuck", "--yes", "--force"])
    assert forced.exit_code == 0, forced.output
    assert queued == [str(doc.id)]


def test_requeue_skips_documents_in_active_tasks(app, guard_env, monkeypatch):
    import app.cli as cli

    doc, queued = _stuck(guard_env, monkeypatch)
    monkeypatch.setattr(cli, "_documents_in_active_tasks", lambda: {str(doc.id)})

    result = app.test_cli_runner().invoke(args=["documents-requeue-stuck", "--yes"])

    assert result.exit_code == 0
    assert "nothing is stuck" in result.output
    assert queued == []


# --- concept backfill excludes and is excluded by a re-embed ---------------------------------

def test_backfill_is_refused_while_a_reembed_holds_the_db_lock(app, guard_env, foreign_db_lock):
    guard_env.set_record()
    resp = app.test_client().post("/api/documents/backfill-concepts")

    assert resp.status_code == 409
    assert resp.get_json()["reason"] == "reembed_active"


def test_a_reembed_is_refused_while_a_backfill_holds_the_writer_lock(guard_env):
    from app.services import embedding_record as er
    from app.tasks.reembed import preflight

    with er.writer_lock() as held:
        assert held is True
        assert preflight()["reason"] == "reembed_active"
    assert preflight() is None


# --- graph rebuild ----------------------------------------------------------------------------

def test_graph_rebuild_without_a_body_does_not_leave_its_flag_up(app, guard_env, monkeypatch):
    from app.services import embedding_record as er

    er._redis().set(er.GRAPH_REPROCESS_KEY, json.dumps({"status": "completed"}))
    monkeypatch.setattr(er, "writes_blocked", lambda: er.MISMATCH)
    try:
        resp = app.test_client().post("/api/reasoning/reprocess")
        assert resp.status_code == 409
        assert json.loads(er._redis().get(er.GRAPH_REPROCESS_KEY))["status"] == "completed"
    finally:
        er._redis().delete(er.GRAPH_REPROCESS_KEY)


def test_graph_rebuild_keeps_a_long_ttl_and_includes_processing_documents(app, guard_env, monkeypatch):
    from app.api import reasoning
    from app.services.hypergraph_extractor import HypergraphExtractor

    done = make_document(guard_env.session, status="completed")
    busy = make_document(guard_env.session, status="processing")
    make_chunk(guard_env.session, busy)
    make_document(guard_env.session, status="processing")  # no chunks yet: ingest will extract it
    guard_env.session.commit()
    ttls, extracted = [], []
    real_set = reasoning.set_reprocessing_status
    monkeypatch.setattr(reasoning, "set_reprocessing_status",
                        lambda value, ttl=3600: ttls.append((value["status"], ttl)) or real_set(value, ttl))
    monkeypatch.setattr(HypergraphExtractor, "process_document", staticmethod(extracted.append))

    try:
        reasoning._run_graph_rebuild(app, missing_only=True)
    finally:
        guard_env.redis().delete(reasoning._REPROCESS_KEY)

    assert sorted(extracted) == sorted([str(done.id), str(busy.id)])
    assert all(ttl >= 6 * 3600 for status, ttl in ttls if status == "processing")


# --- task status restore -------------------------------------------------------------------

def test_hypergraph_task_leaves_a_status_someone_else_set(guard_env, monkeypatch):
    from app.models.document import Document
    from app.services.hypergraph_extractor import HypergraphExtractor
    from app.tasks.processing import reprocess_hypergraph_task

    guard_env.set_record()
    doc = make_document(guard_env.session, status="completed")
    guard_env.session.commit()

    def _requeued_meanwhile(doc_id):
        guard_env.session.get(Document, doc.id).status = "pending"
        guard_env.session.commit()

    monkeypatch.setattr(HypergraphExtractor, "process_document", staticmethod(_requeued_meanwhile))
    reprocess_hypergraph_task.apply(args=[str(doc.id)])

    guard_env.session.expire_all()
    assert guard_env.session.get(Document, doc.id).status == "pending"


@pytest.mark.parametrize("task_name", ["generate_summary_task", "reprocess_hypergraph_task"])
def test_a_failed_deferral_restores_the_status(guard_env, monkeypatch, task_name):
    from app.models.document import Document
    from app.services import embedding_record as er
    from app.tasks import processing

    task = getattr(processing, task_name)
    guard_env.set_record()
    doc = make_document(guard_env.session, status="completed")
    guard_env.session.commit()
    monkeypatch.setattr(er, "writes_blocked", lambda: er.REEMBED_ACTIVE)

    def _broker_down(*a, **k):
        raise ConnectionError("broker unreachable")

    monkeypatch.setattr(task, "apply_async", _broker_down)
    assert task.apply(args=[str(doc.id)]).failed()

    guard_env.session.expire_all()
    assert guard_env.session.get(Document, doc.id).status == "completed"


def test_the_hnsw_index_is_built_without_parallel_workers(guard_env, library, monkeypatch):
    # T215: a parallel HNSW build keeps its maintenance_work_mem (256 MB) in
    # /dev/shm, which Docker caps at 64 MB, so every rebuild on the live library
    # failed with "could not resize shared memory segment". A serial build uses
    # backend-local memory.
    from app.extensions import db
    from app.tasks import reembed

    guard_env.session.execute(db.text("DROP INDEX IF EXISTS ix_chunks_embedding"))
    guard_env.session.commit()
    seen = []
    real = db.session.execute

    def spy(statement, *args, **kwargs):
        seen.append(str(statement))
        return real(statement, *args, **kwargs)

    monkeypatch.setattr(db.session, "execute", spy)
    assert reembed.rebuild_chunk_index() is True
    monkeypatch.undo()

    workers = [i for i, s in enumerate(seen) if "max_parallel_maintenance_workers" in s]
    create = [i for i, s in enumerate(seen) if "CREATE INDEX" in s]
    assert workers and create and workers[0] < create[0], seen
    assert "= 0" in seen[workers[0]]
    assert _index_exists(guard_env.session)
