"""The library embedding model guard (feature 011, US2, T203).

contracts/embedding-switch.md section 2: the record of which model produced the
stored vectors is compared with the configured model. On a mismatch (or a
library with vectors but no record) retrieval is keyword-only, vector writes
wait, and /api/ready is 503. Nothing raises.

Every test here runs the real guard (`embedding_guard` marker) against the test
database and the test Redis; the configured model is `test/model-a` (1024).
"""
import pytest

from tests.factories import make_chunk, make_document

pytestmark = [pytest.mark.service, pytest.mark.embedding_guard]


def _seed_chunk(session, content="The warranty covers the battery for two years.", index=0, doc=None):
    doc = doc or make_document(session, status="completed")
    make_chunk(session, doc, content=content, chunk_index=index)
    session.commit()
    return doc


# --- states -------------------------------------------------------------------

def test_empty_library_without_record_is_unset(guard_env):
    from app.services import embedding_record as er

    assert er.state() == er.UNSET
    assert er.writes_blocked() is None
    assert er.vectors_usable() is True


def test_chunks_without_record_are_unrecorded_and_block_like_a_mismatch(guard_env):
    from app.services import embedding_record as er

    _seed_chunk(guard_env.session)

    assert er.state() == er.UNRECORDED
    assert er.writes_blocked() == er.UNRECORDED
    assert er.vectors_usable() is False


def test_matching_record_is_ok(guard_env):
    from app.services import embedding_record as er

    _seed_chunk(guard_env.session)
    guard_env.set_record()

    assert er.state() == er.OK
    assert er.writes_blocked() is None
    assert er.vectors_usable() is True


@pytest.mark.parametrize("model,dimension", [("test/model-b", 1024), ("test/model-a", 768)])
def test_record_differing_in_model_or_dimension_is_a_mismatch(guard_env, model, dimension):
    from app.services import embedding_record as er

    _seed_chunk(guard_env.session)
    guard_env.set_record(model=model, dimension=dimension)

    assert er.state() == er.MISMATCH
    assert er.writes_blocked() == er.MISMATCH
    assert er.vectors_usable() is False


def test_mismatch_logs_one_error_per_cache_period(guard_env, monkeypatch):
    from app.services import embedding_record as er

    errors = []
    monkeypatch.setattr(er.logger, "error", lambda *a, **k: errors.append(a))
    guard_env.set_record(model="test/model-b")

    for _ in range(3):
        er.state()
    assert len(errors) == 1
    assert "test/model-b" in (errors[0][0] % errors[0][1:])

    er.reset_cache()
    er.state()
    assert len(errors) == 2


def test_state_is_cached_until_reset(guard_env):
    from app.extensions import db
    from app.services import embedding_record as er

    guard_env.set_record()
    assert er.state() == er.OK

    # Changed behind the service's back (another process): the cache holds.
    guard_env.session.execute(db.text("UPDATE library_embedding_model SET model = 'test/model-b'"))
    guard_env.session.commit()
    assert er.state() == er.OK

    er.reset_cache()
    assert er.state() == er.MISMATCH


def test_set_record_upserts_and_rejects_unknown_set_by(guard_env):
    from app.services import embedding_record as er

    er.set_record("test/model-a", 1024, "reembed")
    er.set_record("test/model-a", 1024, "rollback")
    assert guard_env.record() == ("test/model-a", 1024, "rollback")

    with pytest.raises(ValueError):
        er.set_record("test/model-a", 1024, "manual")


def test_reembed_key_blocks_writes_and_is_claimed_once(guard_env):
    from app.services import embedding_record as er

    guard_env.set_record()
    assert er.claim_reembed("task-1") is True
    assert er.claim_reembed("task-2") is False
    assert er.reembed_active() is True
    assert er.writes_blocked() == er.REEMBED_ACTIVE
    assert 0 < guard_env.redis().ttl(er.REEMBED_KEY) <= er.REEMBED_KEY_TTL_SECONDS

    er.release_reembed()
    assert er.reembed_active() is False
    assert er.writes_blocked() is None


# --- CLI: embedding-adopt, embedding-status --------------------------------------

def test_embedding_adopt_without_yes_is_a_dry_run(app, guard_env):
    from app.services import embedding_record as er

    _seed_chunk(guard_env.session)
    result = app.test_cli_runner().invoke(args=["embedding-adopt"])

    assert result.exit_code == 1, result.output
    assert "test/model-a" in result.output
    assert guard_env.record() is None
    er.reset_cache()
    assert er.state() == er.UNRECORDED


def test_embedding_adopt_yes_resolves_unrecorded(app, guard_env):
    from app.services import embedding_record as er

    _seed_chunk(guard_env.session)
    result = app.test_cli_runner().invoke(args=["embedding-adopt", "--yes"])

    assert result.exit_code == 0, result.output
    assert guard_env.record() == ("test/model-a", 1024, "adopt")
    er.reset_cache()
    assert er.state() == er.OK


def test_embedding_status_cli_prints_state_and_both_models(app, guard_env):
    _seed_chunk(guard_env.session)
    guard_env.set_record(model="test/model-b")

    result = app.test_cli_runner().invoke(args=["embedding-status"])

    assert result.exit_code == 0, result.output
    assert "mismatch" in result.output
    assert "test/model-a" in result.output and "test/model-b" in result.output


# --- first ingest writes the record ----------------------------------------------

def test_first_ingest_into_empty_library_sets_record(guard_env, fake_embeddings):
    from app.tasks.pipeline import stage_embed_and_save

    fake_embeddings.install()
    doc = make_document(guard_env.session, status="processing")
    guard_env.session.commit()

    stage_embed_and_save(doc, [{"text": "first chunk"}, {"text": "second chunk"}], "english")

    assert guard_env.record() == ("test/model-a", 1024, "ingest")


def test_ingest_never_overwrites_an_existing_record(guard_env, fake_embeddings):
    from app.tasks.pipeline import stage_embed_and_save

    fake_embeddings.install()
    guard_env.set_record(set_by="reembed")
    doc = make_document(guard_env.session, status="processing")
    guard_env.session.commit()

    stage_embed_and_save(doc, [{"text": "another chunk"}], "english")

    assert guard_env.record() == ("test/model-a", 1024, "reembed")


# --- retrieval on a mismatch -------------------------------------------------------

def _mismatched_library(guard_env):
    doc = _seed_chunk(guard_env.session, content="The warranty covers the battery for two years.")
    _seed_chunk(guard_env.session, content="Reset the router by holding the button.", index=1, doc=doc)
    guard_env.set_record(model="test/model-b")
    return doc


def test_search_on_mismatch_is_keyword_only_and_does_not_raise(guard_env, fake_embeddings, monkeypatch):
    from app.services.rag import RAGService

    fake_embeddings.install()
    doc = _mismatched_library(guard_env)

    def _no_vector_pass(*args, **kwargs):
        raise AssertionError("vector pass ran on a mismatched library")

    monkeypatch.setattr(RAGService, "_vector_candidates", _no_vector_pass)
    monkeypatch.setattr(RAGService, "_exact_vector_scan", _no_vector_pass)

    results = RAGService(guard_env.session).search_similar_chunks(
        "battery warranty", document_ids=[str(doc.id)], top_k=3)

    hits = [c for c in results if not getattr(c, "_is_context_neighbor", False)]
    assert hits and "warranty" in hits[0].content


def test_search_on_ok_still_runs_the_vector_pass(guard_env, fake_embeddings, monkeypatch):
    from app.services.rag import RAGService

    fake_embeddings.install()
    doc = _seed_chunk(guard_env.session)
    guard_env.set_record()

    calls = []
    real = RAGService._vector_candidates

    def _spy(self, *args, **kwargs):
        calls.append(1)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(RAGService, "_vector_candidates", _spy)
    RAGService(guard_env.session).search_similar_chunks("battery", document_ids=[str(doc.id)], top_k=3)

    assert calls == [1]


def test_graph_rag_on_mismatch_returns_nothing_without_embedding(guard_env, monkeypatch):
    from app.services.rag import RAGService

    _mismatched_library(guard_env)
    rag = RAGService(guard_env.session)
    monkeypatch.setattr(rag.embedder, "embed_query",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("embedded on mismatch")))

    assert rag._retrieve_via_graph("battery") == []


def _concept(session, name):
    from app.models.knowledge_graph import Concept
    from tests.fakes.embeddings import deterministic_vector

    concept = Concept(name=name, embedding=deterministic_vector(name))
    session.add(concept)
    session.commit()
    return concept


def test_wiki_vector_fallbacks_are_skipped_on_mismatch(app, guard_env, monkeypatch):
    from app.services.embedder import EmbedderService

    _mismatched_library(guard_env)
    _concept(guard_env.session, "lithium battery")

    calls = []
    monkeypatch.setattr(EmbedderService, "embed", lambda self, t: calls.append(("embed", t)) or [[0.0] * 1024])
    monkeypatch.setattr(EmbedderService, "embed_query", lambda self, t: calls.append(("query", t)) or [0.0] * 1024)

    client = app.test_client()
    search = client.get("/api/wiki/search?q=accumulator")
    article = client.get("/api/wiki/article/accumulator")

    assert search.status_code == 200 and search.get_json()["results"] == []
    assert article.status_code == 404
    assert calls == []


# --- readiness and status route -----------------------------------------------------

# Module-level so the fake clock only ever advances: /api/ready caches for 5 s,
# and a per-test clock restarting at the same value would serve the previous
# test's cached answer (see tests/api/test_health.py).
_ready_clock = __import__("itertools").count(start=10_000)


@pytest.fixture
def ready_probe(monkeypatch):
    from config.settings import LLMProvider, settings

    monkeypatch.setattr("app.time.monotonic", lambda: next(_ready_clock) * 10.0)
    monkeypatch.setattr("app._migration_status", lambda: {"ok": True})
    monkeypatch.setattr(settings, "LLM_PROVIDER", LLMProvider.LM_STUDIO)


def test_ready_is_503_on_mismatch(app, guard_env, ready_probe):
    _mismatched_library(guard_env)

    resp = app.test_client().get("/api/ready")

    assert resp.status_code == 503
    body = resp.get_json()
    assert body["embedding_model"]["ok"] is False
    assert body["embedding_model"]["state"] == "mismatch"


def test_ready_is_200_when_record_matches(app, guard_env, ready_probe):
    _seed_chunk(guard_env.session)
    guard_env.set_record()

    resp = app.test_client().get("/api/ready")

    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["embedding_model"] == {"ok": True, "state": "ok"}


def test_embedding_status_route_returns_contract_shape(app, guard_env):
    _seed_chunk(guard_env.session)
    guard_env.set_record(model="test/model-b", set_by="migration")

    resp = app.test_client().get("/api/settings/embedding-status")

    assert resp.status_code == 200
    body = resp.get_json()
    assert set(body) == {"state", "configured", "record", "snapshot", "reembed_active",
                         "reembed_running", "index_present"}
    assert body["state"] == "mismatch"
    assert body["configured"] == {"model": "test/model-a", "dimension": 1024}
    assert body["record"]["model"] == "test/model-b"
    assert body["record"]["set_by"] == "migration"
    assert body["record"]["updated_at"]
    assert body["snapshot"] is None
    assert body["reembed_active"] is False
    assert body["reembed_running"] is False


def test_embedding_status_route_is_200_on_an_empty_library(app, guard_env):
    resp = app.test_client().get("/api/settings/embedding-status")

    assert resp.status_code == 200
    assert resp.get_json()["state"] == "unset"
    assert resp.get_json()["record"] is None
