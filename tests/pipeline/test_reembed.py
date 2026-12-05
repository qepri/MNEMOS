"""The gated re-embed and its rollback (feature 011, US2, T204).

contracts/embedding-switch.md sections 3 and 4: preflight refuses before
anything is queued; the task claims the Redis key, snapshots every vector
(verified counts) before touching one, re-embeds chunks and concepts (concepts
from the bare name, as ingest does), recreates the index, sets the record and
clears the key even on failure. `flask reembed-rollback --yes` restores the
snapshot exactly, including the old dimension.

reembed_all builds its own app/session (it runs in a Celery worker), so these
tests commit their rows (`guard_env` uses committing_db).
"""
import json

import pytest

from tests.factories import make_chunk, make_document
from tests.fakes.embeddings import deterministic_vector

pytestmark = [pytest.mark.pipeline, pytest.mark.embedding_guard]

OLD_MODEL = "test/model-old"
CHUNK_TEXTS = ("The warranty covers the battery.", "Reset the router by holding the button.")


def _old_vector(text):
    # Distinct from what the fake embedder returns for the same text, so a
    # restored vector can be told apart from a re-embedded one.
    return deterministic_vector("old:" + text)


@pytest.fixture
def library(guard_env):
    """Two chunks and one concept embedded by OLD_MODEL; the configuration now
    names test/model-a, so the record mismatches until the re-embed runs."""
    from app.models.knowledge_graph import Concept

    session = guard_env.session
    doc = make_document(session, status="completed")
    chunks = [make_chunk(session, doc, content=t, chunk_index=i, embedding=_old_vector(t))
              for i, t in enumerate(CHUNK_TEXTS)]
    concept = Concept(name="lithium battery", description="a rechargeable cell",
                      embedding=_old_vector("lithium battery"))
    session.add(concept)
    session.commit()
    guard_env.set_record(model=OLD_MODEL, set_by="migration")
    return {"doc": doc, "chunks": chunks, "concept": concept}


def _vectors(session, table):
    from app.extensions import db

    rows = session.execute(db.text(f"SELECT id, embedding::text FROM {table} ORDER BY id")).fetchall()
    session.commit()  # end the read transaction: the task's ALTER/UPDATE must not wait on it
    return {str(r[0]): r[1] for r in rows}


def _column_dim(session, table):
    from app.extensions import db

    dim = session.execute(db.text(
        "SELECT atttypmod FROM pg_attribute WHERE attrelid = CAST(:t AS regclass) "
        "AND attname = 'embedding'"), {"t": table}).scalar()
    session.commit()
    return dim


def _index_exists(session):
    from app.extensions import db

    exists = session.execute(db.text("SELECT to_regclass('ix_chunks_embedding')")).scalar() is not None
    session.commit()
    return exists


@pytest.fixture
def restore_schema(guard_env):
    """A dimension-change test resizes the shared test database's vector
    columns; put them back (and the HNSW index) whatever happens."""
    from app.extensions import db

    yield
    session = guard_env.session
    session.rollback()
    for table in ("chunks", "concepts"):
        if _column_dim(session, table) != 1024:
            session.execute(db.text("DROP INDEX IF EXISTS ix_chunks_embedding"))
            session.execute(db.text(f"ALTER TABLE {table} ALTER COLUMN embedding TYPE vector(1024) USING NULL"))
    session.execute(db.text(
        "CREATE INDEX IF NOT EXISTS ix_chunks_embedding ON chunks "
        "USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64)"))
    session.commit()


# --- the task -------------------------------------------------------------------

def test_reembed_snapshots_then_reembeds_and_sets_the_record(guard_env, library, fake_embeddings):
    from app.extensions import db
    from app.services import embedding_record as er
    from app.tasks.reembed import reembed_all

    fake_embeddings.install()
    session = guard_env.session
    before_chunks = _vectors(session, "chunks")
    before_concepts = _vectors(session, "concepts")

    result = reembed_all.apply()

    assert result.successful(), result.result
    session.expire_all()

    meta = session.execute(db.text(
        "SELECT model, dimension, chunk_count, concept_count FROM embedding_snapshot_meta")).fetchall()
    assert meta == [(OLD_MODEL, 1024, 2, 1)]
    snap = dict(session.execute(db.text(
        "SELECT row_id::text, embedding::text FROM embedding_snapshot")).fetchall())
    assert snap == {**before_chunks, **before_concepts}

    after_chunks = _vectors(session, "chunks")
    for chunk in library["chunks"]:
        assert after_chunks[str(chunk.id)] != before_chunks[str(chunk.id)]
    # Concepts are re-embedded from the bare name, as ingest embeds them.
    concept_vec = json.loads(session.execute(db.text(
        "SELECT embedding::text FROM concepts WHERE name = 'lithium battery'")).scalar())
    assert concept_vec == pytest.approx(deterministic_vector("lithium battery"), abs=1e-6)

    assert guard_env.record() == ("test/model-a", 1024, "reembed")
    assert er.state() == er.OK  # cache reset by the task
    assert er.reembed_active() is False
    assert _index_exists(session)


def test_reembed_holds_the_redis_key_while_embedding(guard_env, library, fake_embeddings, monkeypatch):
    from app.services import embedding_record as er
    from app.services.embedder import EmbedderService
    from app.tasks.reembed import reembed_all

    fake_embeddings.install()
    seen = []
    real_embed = EmbedderService.embed

    def _spy(self, texts):
        seen.append(er.reembed_active())
        return real_embed(self, texts)

    monkeypatch.setattr(EmbedderService, "embed", _spy)
    assert reembed_all.apply().successful()

    assert seen and all(seen)
    assert er.reembed_active() is False


def test_snapshot_failure_touches_no_vector_and_clears_the_key(guard_env, library, fake_embeddings, monkeypatch):
    from app.services import embedding_record as er
    from app.services.embedder import EmbedderService
    from app.tasks import reembed

    fake_embeddings.install()
    session = guard_env.session
    before = (_vectors(session, "chunks"), _vectors(session, "concepts"))

    def _boom(*args, **kwargs):
        raise RuntimeError("disk full")

    embedded = []
    monkeypatch.setattr(reembed, "_take_snapshot", _boom)
    monkeypatch.setattr(EmbedderService, "embed", lambda self, t: embedded.append(t))

    result = reembed.reembed_all.apply()

    assert result.failed()
    assert "snapshot failed" in str(result.result)
    assert embedded == []
    session.expire_all()
    assert (_vectors(session, "chunks"), _vectors(session, "concepts")) == before
    assert guard_env.record() == (OLD_MODEL, 1024, "migration")
    assert er.reembed_active() is False


def test_failure_mid_run_clears_the_key(guard_env, library, fake_embeddings, monkeypatch):
    from app.services import embedding_record as er
    from app.services.embedder import EmbedderService
    from app.tasks.reembed import reembed_all

    fake_embeddings.install()

    def _boom(self, texts):
        raise RuntimeError("CUDA out of memory")

    monkeypatch.setattr(EmbedderService, "embed", _boom)
    result = reembed_all.apply()

    assert result.failed()
    assert er.reembed_active() is False
    # The record still names the old model: the library is not called re-embedded.
    assert guard_env.record() == (OLD_MODEL, 1024, "migration")


def test_task_started_while_another_holds_the_key_fails_at_its_claim(guard_env, library, fake_embeddings):
    from app.services import embedding_record as er
    from app.tasks.reembed import reembed_all

    fake_embeddings.install()
    session = guard_env.session
    before = _vectors(session, "chunks")
    assert er.claim_reembed("the-other-task")

    result = reembed_all.apply()

    assert result.failed()
    assert "reembed_active" in str(result.result)
    session.expire_all()
    assert _vectors(session, "chunks") == before
    # The other task's key is not released by the loser.
    assert guard_env.redis().get(er.REEMBED_KEY) == "the-other-task"


# --- preflight, route, CLI ---------------------------------------------------------

def test_preflight_refuses_while_a_document_is_processing(guard_env, library):
    from app.tasks.reembed import preflight

    busy = make_document(guard_env.session, status="processing")
    guard_env.session.commit()

    refusal = preflight()

    assert refusal["reason"] == "documents_processing"
    assert refusal["documents"] == [str(busy.id)]


def test_preflight_refuses_while_a_reembed_is_active(guard_env, library):
    from app.services import embedding_record as er
    from app.tasks.reembed import preflight

    er.claim_reembed("t")
    assert preflight()["reason"] == "reembed_active"


def test_preflight_allows_a_mismatched_library(guard_env, library):
    # A re-embed is how a mismatch is resolved, so the guard must not block it.
    from app.tasks.reembed import preflight

    assert preflight() is None


def _no_delay(monkeypatch):
    from app.tasks.reembed import reembed_all

    def _fail():
        raise AssertionError(".delay() called despite a refusal")

    monkeypatch.setattr(reembed_all, "delay", _fail)


def test_route_returns_409_before_queueing(app, guard_env, library, monkeypatch):
    _no_delay(monkeypatch)
    busy = make_document(guard_env.session, status="processing")
    guard_env.session.commit()

    resp = app.test_client().post("/api/settings/reembed")

    assert resp.status_code == 409
    body = resp.get_json()
    assert body["reason"] == "documents_processing"
    assert body["documents"] == [str(busy.id)]
    assert body["error"]


def test_route_returns_202_when_started(app, guard_env, library, monkeypatch):
    from app.tasks.reembed import reembed_all

    class _Task:
        id = "task-123"

    monkeypatch.setattr(reembed_all, "delay", lambda: _Task())
    resp = app.test_client().post("/api/settings/reembed")

    assert resp.status_code == 202
    assert resp.get_json() == {"status": "started", "task_id": "task-123",
                               "target_model": "test/model-a", "target_dimension": 1024}


def test_cli_reembed_all_exits_nonzero_before_queueing(app, guard_env, library, monkeypatch):
    from app.services import embedding_record as er

    _no_delay(monkeypatch)
    er.claim_reembed("t")

    result = app.test_cli_runner().invoke(args=["reembed-all"])

    assert result.exit_code != 0
    assert "reembed_active" in result.output


# --- rollback ----------------------------------------------------------------------

def test_rollback_without_yes_changes_nothing(app, guard_env, library, fake_embeddings):
    from app.tasks.reembed import reembed_all

    fake_embeddings.install()
    assert reembed_all.apply().successful()
    session = guard_env.session
    session.expire_all()
    after = _vectors(session, "chunks")

    result = app.test_cli_runner().invoke(args=["reembed-rollback"])

    assert result.exit_code == 1
    assert OLD_MODEL in result.output
    session.expire_all()
    assert _vectors(session, "chunks") == after
    assert guard_env.record() == ("test/model-a", 1024, "reembed")


def test_rollback_restores_vectors_exactly(app, guard_env, library, fake_embeddings):
    from app.services import embedding_record as er
    from app.tasks.reembed import reembed_all

    fake_embeddings.install()
    session = guard_env.session
    before = (_vectors(session, "chunks"), _vectors(session, "concepts"))
    assert reembed_all.apply().successful()

    result = app.test_cli_runner().invoke(args=["reembed-rollback", "--yes"])

    assert result.exit_code == 0, result.output
    session.expire_all()
    assert (_vectors(session, "chunks"), _vectors(session, "concepts")) == before
    assert guard_env.record() == (OLD_MODEL, 1024, "rollback")
    er.reset_cache()
    assert er.state() == er.MISMATCH  # configuration still names test/model-a: set it back
    assert _index_exists(session)


def test_dimension_change_reembeds_and_rolls_back_to_the_old_dimension(
        app, guard_env, library, fake_embeddings, monkeypatch, restore_schema):
    from config.settings import settings
    from app.tasks.reembed import reembed_all

    session = guard_env.session
    before = (_vectors(session, "chunks"), _vectors(session, "concepts"))
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSION", 768)
    fake_embeddings.install(dimension=768)

    result = reembed_all.apply()

    assert result.successful(), result.result
    session.expire_all()
    assert _column_dim(session, "chunks") == 768
    assert _column_dim(session, "concepts") == 768
    assert guard_env.record() == ("test/model-a", 768, "reembed")
    assert _index_exists(session)

    rollback = app.test_cli_runner().invoke(args=["reembed-rollback", "--yes"])

    assert rollback.exit_code == 0, rollback.output
    session.expire_all()
    assert _column_dim(session, "chunks") == 1024
    assert (_vectors(session, "chunks"), _vectors(session, "concepts")) == before
    assert guard_env.record() == (OLD_MODEL, 1024, "rollback")
    assert _index_exists(session)
