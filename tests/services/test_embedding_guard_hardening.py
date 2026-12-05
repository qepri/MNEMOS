"""Guard hardening (feature 011, US2, T214 review fixes).

- A record change in one process (CLI rollback, adopt) reaches the others at
  once, through a Redis generation counter, not after the 30 s cache.
- The Redis key is released and refreshed only by its holder.
- A guard that cannot read its table fails closed (`unknown`, blocking, not
  cached) instead of raising.
- Concept vectors alone make a library `unrecorded`.
- The graph rebuild route and the reasoning engine's vector paths honour the guard.
- Ingest re-checks the guard after marking the document `processing`.
- The query form falls back to CPU on a CUDA out-of-memory error.
"""
import numpy as np
import pytest

from tests.factories import make_chunk, make_document

pytestmark = [pytest.mark.service, pytest.mark.embedding_guard]


def _seed_chunk(session):
    doc = make_document(session, status="completed")
    make_chunk(session, doc, content="The warranty covers the battery.")
    session.commit()
    return doc


# --- cross-process invalidation ----------------------------------------------------

def test_a_generation_bump_invalidates_the_cache_immediately(guard_env):
    from app.extensions import db
    from app.services import embedding_record as er

    _seed_chunk(guard_env.session)
    guard_env.set_record()
    assert er.state() == er.OK

    # Another process changes the record and bumps the generation.
    guard_env.session.execute(db.text("UPDATE library_embedding_model SET model = 'test/model-b'"))
    guard_env.session.commit()
    er.bump_generation()

    assert er.state() == er.MISMATCH


def test_set_record_bumps_the_generation(guard_env):
    from app.services import embedding_record as er

    before = er._generation()
    er.set_record("test/model-a", 1024, "adopt")
    assert er._generation() != before


# --- key ownership -------------------------------------------------------------------

def test_release_with_another_token_leaves_the_key(guard_env):
    from app.services import embedding_record as er

    assert er.claim_reembed("winner")
    er.release_reembed("loser")
    assert guard_env.redis().get(er.REEMBED_KEY) == "winner"

    er.release_reembed("winner")
    assert er.reembed_active() is False


def test_refresh_extends_only_the_holders_key(guard_env):
    from app.services import embedding_record as er

    assert er.claim_reembed("winner")
    guard_env.redis().expire(er.REEMBED_KEY, 10)

    assert er.refresh_reembed("loser") is False
    assert guard_env.redis().ttl(er.REEMBED_KEY) <= 10
    assert er.refresh_reembed("winner") is True
    assert guard_env.redis().ttl(er.REEMBED_KEY) > 10


# --- fail closed ---------------------------------------------------------------------

def test_guard_fails_closed_and_does_not_cache_a_db_error(guard_env, monkeypatch):
    from sqlalchemy.exc import ProgrammingError

    from app.services import embedding_record as er

    guard_env.set_record()
    real = er.get_record

    def _missing_table():
        raise ProgrammingError("SELECT ...", {}, Exception('relation "library_embedding_model" does not exist'))

    monkeypatch.setattr(er, "get_record", _missing_table)
    assert er.state() == er.UNKNOWN
    assert er.vectors_usable() is False
    assert er.writes_blocked() == er.UNKNOWN

    monkeypatch.setattr(er, "get_record", real)
    assert er.state() == er.OK  # not cached


# --- concepts count as vectors -----------------------------------------------------------

def test_concept_vectors_without_chunks_are_unrecorded(guard_env):
    from app.models.knowledge_graph import Concept
    from app.services import embedding_record as er
    from tests.fakes.embeddings import deterministic_vector

    guard_env.session.add(Concept(name="orphan", embedding=deterministic_vector("orphan")))
    guard_env.session.commit()

    assert er.state() == er.UNRECORDED


# --- graph rebuild and reasoning ------------------------------------------------------------

def test_graph_rebuild_route_returns_409_while_writes_are_blocked(app, guard_env, monkeypatch):
    import threading

    _seed_chunk(guard_env.session)
    guard_env.set_record(model="test/model-b")
    monkeypatch.setattr(threading.Thread, "start",
                        lambda self: (_ for _ in ()).throw(AssertionError("rebuild started")))

    resp = app.test_client().post("/api/reasoning/reprocess", json={"missing_only": False})

    assert resp.status_code == 409
    assert resp.get_json()["reason"] == "mismatch"


def test_reasoning_skips_vector_lookups_on_a_mismatch(app, guard_env, monkeypatch):
    from app.services.embedder import EmbedderService
    from app.services.reasoning_engine import ReasoningEngine

    _seed_chunk(guard_env.session)
    guard_env.set_record(model="test/model-b")
    calls = []
    # _find_concept swallows exceptions, so record the call instead of raising.
    monkeypatch.setattr(EmbedderService, "embed", lambda self, t: calls.append(t) or [[0.0] * 1024])
    monkeypatch.setattr(ReasoningEngine, "__init__", lambda self: None)

    with app.app_context():
        assert ReasoningEngine()._find_concept("accumulator") is None
    assert calls == []


# --- ingest re-checks after marking processing -------------------------------------------------

def test_ingest_defers_when_blocked_after_it_marked_processing(guard_env, monkeypatch):
    """The re-embed claims its key, then looks for processing documents. Ingest
    marks the document processing, then checks the key. Either order of the two
    leaves one of them refusing; this is ingest's half."""
    from app.services import embedding_record as er
    from app.tasks import pipeline
    from app.tasks.processing import process_document_task

    guard_env.set_record()
    doc = make_document(guard_env.session, status="pending")
    guard_env.session.commit()
    statuses = []

    def _blocked_after_processing():
        guard_env.session.expire_all()
        statuses.append(guard_env.session.get(type(doc), doc.id).status)
        guard_env.session.commit()
        return er.REEMBED_ACTIVE

    queued = []
    monkeypatch.setattr(er, "writes_blocked", _blocked_after_processing)
    monkeypatch.setattr(process_document_task, "apply_async", lambda *a, **k: queued.append(k))
    monkeypatch.setattr(pipeline, "stage_extract",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("extracted while blocked")))

    process_document_task.apply(args=[str(doc.id)])

    assert statuses == ["processing"]
    assert queued and queued[0]["countdown"] == 60
    guard_env.session.expire_all()
    guard_env.session.refresh(doc)
    assert doc.status == "pending"
    assert doc.metadata_["pipeline"]["waiting"]["reason"] == er.REEMBED_ACTIVE


def test_embed_stage_refuses_when_writes_became_blocked(guard_env, fake_embeddings, monkeypatch):
    from app.services import embedding_record as er
    from app.tasks import pipeline

    fake_embeddings.install()
    doc = make_document(guard_env.session, status="processing")
    guard_env.session.commit()
    monkeypatch.setattr(er, "writes_blocked", lambda: er.REEMBED_ACTIVE)

    with pytest.raises(pipeline.WritesBlocked):
        pipeline.stage_embed_and_save(doc, [{"text": "a chunk"}], "english")


# --- query form OOM fallback ---------------------------------------------------------------

def test_query_form_falls_back_to_cpu_on_cuda_oom(monkeypatch):
    from app.services import embedder
    from config.settings import settings

    class _Model:
        def __init__(self):
            self.device = "cuda"

        def to(self, device):
            self.device = device
            return self

        def encode_query(self, texts, **kwargs):
            if self.device == "cuda":
                raise RuntimeError("CUDA out of memory. Tried to allocate 20.00 MiB")
            return np.ones((len(texts), 4), dtype=np.float32)

    model = _Model()
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "local")
    monkeypatch.setattr(embedder.EmbedderService, "_model", model)
    embedder._cached_embed_query.cache_clear()
    try:
        assert embedder.EmbedderService().embed_query("battery") == [1.0, 1.0, 1.0, 1.0]
        assert model.device == "cpu"
    finally:
        embedder._cached_embed_query.cache_clear()


@pytest.mark.parametrize("record_model, leaps", [("test/model-a", True), ("test/model-b", False)])
def test_semantic_leap_runs_only_while_vectors_are_usable(app, guard_env, monkeypatch, record_model, leaps):
    from app.models.knowledge_graph import Concept, HyperEdge, HyperEdgeMember
    from app.services.reasoning_engine import ReasoningEngine

    def vec(*head):
        return list(head) + [0.0] * (1024 - len(head))

    s = guard_env.session
    start, other = Concept(name="start node", embedding=vec(1.0)), Concept(name="other node", embedding=vec(0.0, 0.0, 1.0))
    bridge, goal = Concept(name="bridge node", embedding=vec(1.0, 0.1)), Concept(name="goal node", embedding=vec(0.0, 1.0))
    e1, e2 = HyperEdge(description="start with other"), HyperEdge(description="bridge with goal")
    s.add_all([start, other, bridge, goal, e1, e2])
    s.flush()
    s.add_all([HyperEdgeMember(hyper_edge_id=e1.id, concept_id=start.id),
               HyperEdgeMember(hyper_edge_id=e1.id, concept_id=other.id),
               HyperEdgeMember(hyper_edge_id=e2.id, concept_id=bridge.id),
               HyperEdgeMember(hyper_edge_id=e2.id, concept_id=goal.id)])
    s.commit()
    guard_env.set_record(model=record_model)
    monkeypatch.setattr(ReasoningEngine, "__init__", lambda self: None)
    monkeypatch.setattr(ReasoningEngine, "_synthesize_paths", lambda self, a, b, paths: paths)  # no LLM

    from app.services import reasoning_engine
    logged = []
    monkeypatch.setattr(reasoning_engine.logger, "info", lambda msg, *a, **k: logged.append(str(msg)))

    with app.app_context():
        ReasoningEngine().traverse("start node", "goal node", use_semantic_leap=True)

    assert any(m.startswith("Semantic Leap: start node -> bridge node") for m in logged) is leaps


def test_snapshot_bumps_the_generation_for_other_processes(guard_env, fake_embeddings, monkeypatch):
    """A worker that cached `ok` must see `partial` as soon as the snapshot commits."""
    from app.services import embedding_record as er
    from app.services.embedder import EmbedderService
    from app.tasks.reembed import reembed_all

    _seed_chunk(guard_env.session)
    guard_env.set_record()
    fake_embeddings.install()
    seen = []

    def _observe(self, texts):
        seen.append(er._generation())
        raise RuntimeError("stop after the snapshot")

    before = er._generation()
    monkeypatch.setattr(EmbedderService, "embed", _observe)
    assert reembed_all.apply().failed()

    assert seen and seen[0] != before
