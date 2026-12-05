"""Re-embed failure recovery (feature 011, US2, T214 review fixes).

A run that dies after some batches are committed leaves a library whose
vectors come from two models. That state is `partial`: it blocks retrieval and
writes like a mismatch, survives reverting the configuration, and is resolved
only by a retry (which keeps the original snapshot) or a rollback. Rollback is
gated like the re-embed itself, and both rebuild the HNSW index even when the
dimension does not change.
"""
import pytest

from tests.factories import make_document
from tests.pipeline.test_reembed import (  # noqa: F401  (fixtures)
    OLD_MODEL,
    _column_dim,
    _vectors,
    library,
    restore_schema,
)

pytestmark = [pytest.mark.pipeline, pytest.mark.embedding_guard]


def _index_oid(session):
    from app.extensions import db

    oid = session.execute(db.text("SELECT to_regclass('ix_chunks_embedding')::oid")).scalar()
    session.commit()
    return oid


def _snapshot_vectors(session):
    from app.extensions import db

    rows = session.execute(db.text("SELECT row_id::text, embedding::text FROM embedding_snapshot")).fetchall()
    session.commit()
    return dict(rows)


def _fail_after(monkeypatch, calls_ok):
    """embed() works `calls_ok` times, then raises: a run that dies after some
    batches were committed (one chunk per batch). Returns a restorer."""
    from app.services.embedder import EmbedderService
    from app.tasks import reembed

    monkeypatch.setattr(reembed, "CHUNK_BATCH", 1)
    real = EmbedderService.embed
    count = {"n": 0}

    def _flaky(self, texts):
        count["n"] += 1
        if count["n"] > calls_ok:
            raise RuntimeError("worker lost")
        return real(self, texts)

    monkeypatch.setattr(EmbedderService, "embed", _flaky)
    return lambda: monkeypatch.setattr(EmbedderService, "embed", real)


# --- partial runs ---------------------------------------------------------------

def test_failed_run_after_committed_batches_is_partial_and_blocks(guard_env, library, fake_embeddings, monkeypatch):
    from app.services import embedding_record as er
    from app.tasks.reembed import reembed_all

    fake_embeddings.install()
    _fail_after(monkeypatch, calls_ok=1)

    assert reembed_all.apply().failed()

    er.reset_cache()
    assert er.state() == er.PARTIAL
    assert er.vectors_usable() is False
    assert er.writes_blocked() == er.PARTIAL
    assert er.get_snapshot_meta()["run_state"] == "running"
    assert er.status()["state"] == er.PARTIAL


def test_reverting_the_config_after_a_partial_run_is_still_partial(guard_env, library, fake_embeddings, monkeypatch):
    from config.settings import settings
    from app.services import embedding_record as er
    from app.tasks.reembed import reembed_all

    fake_embeddings.install()
    _fail_after(monkeypatch, calls_ok=1)
    assert reembed_all.apply().failed()

    monkeypatch.setattr(settings, "EMBEDDING_MODEL", OLD_MODEL)
    er.reset_cache()
    # Some chunks hold test/model-a vectors: the record matching the
    # configuration must not make them look usable.
    assert er.state() == er.PARTIAL


def test_retry_after_a_partial_run_keeps_the_original_snapshot(guard_env, library, fake_embeddings, monkeypatch):
    from app.services import embedding_record as er
    from app.tasks.reembed import reembed_all

    fake_embeddings.install()
    session = guard_env.session
    original = {**_vectors(session, "chunks"), **_vectors(session, "concepts")}
    restore_embed = _fail_after(monkeypatch, calls_ok=1)
    assert reembed_all.apply().failed()

    restore_embed()
    result = reembed_all.apply()

    assert result.successful(), result.result
    assert _snapshot_vectors(session) == original
    meta = er.get_snapshot_meta()
    assert (meta["model"], meta["run_state"]) == (OLD_MODEL, "done")
    er.reset_cache()
    assert er.state() == er.OK


def test_rollback_after_a_partial_run_restores_the_original(app, guard_env, library, fake_embeddings, monkeypatch):
    from app.services import embedding_record as er
    from app.tasks.reembed import reembed_all

    fake_embeddings.install()
    session = guard_env.session
    before = (_vectors(session, "chunks"), _vectors(session, "concepts"))
    _fail_after(monkeypatch, calls_ok=1)
    assert reembed_all.apply().failed()

    result = app.test_cli_runner().invoke(args=["reembed-rollback", "--yes"])

    assert result.exit_code == 0, result.output
    session.expire_all()
    assert (_vectors(session, "chunks"), _vectors(session, "concepts")) == before
    assert guard_env.record() == (OLD_MODEL, 1024, "rollback")
    assert er.get_snapshot_meta()["run_state"] == "restored"


def test_partial_dimension_change_retry_then_rollback_restores_the_old_dimension(
        app, guard_env, library, fake_embeddings, monkeypatch, restore_schema):
    from config.settings import settings
    from app.tasks.reembed import reembed_all

    session = guard_env.session
    before = (_vectors(session, "chunks"), _vectors(session, "concepts"))
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSION", 768)
    fake_embeddings.install(dimension=768)
    restore_embed = _fail_after(monkeypatch, calls_ok=1)
    assert reembed_all.apply().failed()
    restore_embed()
    assert reembed_all.apply().successful()

    rollback = app.test_cli_runner().invoke(args=["reembed-rollback", "--yes"])

    assert rollback.exit_code == 0, rollback.output
    session.expire_all()
    assert _column_dim(session, "chunks") == 1024
    assert (_vectors(session, "chunks"), _vectors(session, "concepts")) == before


def test_adopt_refuses_a_partial_library(app, guard_env, library, fake_embeddings, monkeypatch):
    from app.tasks.reembed import reembed_all

    fake_embeddings.install()
    _fail_after(monkeypatch, calls_ok=1)
    assert reembed_all.apply().failed()

    result = app.test_cli_runner().invoke(args=["embedding-adopt", "--yes"])

    assert result.exit_code == 1
    assert "partial" in result.output
    assert guard_env.record() == (OLD_MODEL, 1024, "migration")


# --- rollback gating, index, key -------------------------------------------------

def test_rollback_refuses_while_a_document_is_processing(app, guard_env, library, fake_embeddings):
    from app.tasks.reembed import reembed_all

    fake_embeddings.install()
    assert reembed_all.apply().successful()
    session = guard_env.session
    after = _vectors(session, "chunks")
    make_document(session, status="processing")
    session.commit()

    result = app.test_cli_runner().invoke(args=["reembed-rollback", "--yes"])

    assert result.exit_code == 1
    assert "documents_processing" in result.output
    session.expire_all()
    assert _vectors(session, "chunks") == after
    assert guard_env.record() == ("test/model-a", 1024, "reembed")


def test_same_dimension_reembed_and_rollback_rebuild_the_index(app, guard_env, library, fake_embeddings):
    from app.tasks.reembed import reembed_all

    fake_embeddings.install()
    session = guard_env.session
    first = _index_oid(session)
    assert first is not None

    assert reembed_all.apply().successful()
    second = _index_oid(session)
    assert second is not None and second != first

    assert app.test_cli_runner().invoke(args=["reembed-rollback", "--yes"]).exit_code == 0
    third = _index_oid(session)
    assert third is not None and third != second


def test_preflight_refuses_while_the_graph_is_being_rebuilt(guard_env, library):
    from app.services import embedding_record as er
    from app.tasks.reembed import GRAPH_REPROCESS_KEY, preflight

    er._redis().set(GRAPH_REPROCESS_KEY, '{"status": "processing"}')
    try:
        assert preflight()["reason"] == "graph_reprocess_active"
    finally:
        er._redis().delete(GRAPH_REPROCESS_KEY)


def test_the_run_refreshes_its_key_ttl(guard_env, library, fake_embeddings, monkeypatch):
    from app.services import embedding_record as er
    from app.tasks import reembed

    fake_embeddings.install()
    refreshed = []
    real = er.refresh_reembed
    monkeypatch.setattr(er, "refresh_reembed", lambda token: refreshed.append(token) or real(token))

    assert reembed.reembed_all.apply().successful()
    assert refreshed and len(set(refreshed)) == 1


# --- operator escape hatches --------------------------------------------------------

def test_clear_lock_dry_run_then_yes(app, guard_env):
    from app.services import embedding_record as er

    er.claim_reembed("dead-task")
    dry = app.test_cli_runner().invoke(args=["reembed-clear-lock"])
    assert dry.exit_code == 1 and "dead-task" in dry.output
    assert er.reembed_active() is True

    done = app.test_cli_runner().invoke(args=["reembed-clear-lock", "--yes"])
    assert done.exit_code == 0, done.output
    assert er.reembed_active() is False


def test_requeue_stuck_documents(app, guard_env, monkeypatch):
    from app.tasks.processing import process_document_task

    queued = []
    monkeypatch.setattr(process_document_task, "delay", lambda doc_id: queued.append(doc_id))
    stuck = make_document(guard_env.session, status="processing")
    guard_env.session.commit()

    dry = app.test_cli_runner().invoke(args=["documents-requeue-stuck"])
    assert dry.exit_code == 1 and str(stuck.id) in dry.output
    assert queued == []

    # No worker runs in the tests, so nothing can rule out a live task: --force.
    done = app.test_cli_runner().invoke(args=["documents-requeue-stuck", "--yes", "--force"])
    assert done.exit_code == 0, done.output
    assert queued == [str(stuck.id)]
    guard_env.session.expire_all()
    guard_env.session.refresh(stuck)
    assert stuck.status == "pending"
