"""Service tests for app/services/rag.py against real Postgres/pgvector.

Covers the feature-010 pipeline: over-retrieval + RRF (no floor) + optional
rerank + MMR selection, per-document FTS configs with OR semantics, the shared
query/stream pipeline, follow-up condensing, and the budget policy. Only the
LLM/embedding HTTP calls are faked.
"""
import json
import math
import os
import uuid
from types import SimpleNamespace

import pytest

from tests.factories import make_chunk, make_document

pytestmark = pytest.mark.service


# ---------------------------------------------------------------------------
# Golden / characterization harness. Snapshots the EXACT system_prompt,
# user_prompt and normalized sources that query() produces. Regenerated
# deliberately for feature 010 (numbered passages); delete
# rag_query_golden.json to re-capture, then review the diff.
# ---------------------------------------------------------------------------

_GOLDEN_PATH = os.path.join(os.path.dirname(__file__), "rag_query_golden.json")


def _assert_golden(key, value):
    data = {}
    if os.path.exists(_GOLDEN_PATH):
        with open(_GOLDEN_PATH, encoding="utf-8") as f:
            data = json.load(f)
    if key in data:
        assert value == data[key], (
            f"RAG prompt changed for '{key}' - if intended, regenerate the oracle and review the diff"
        )
    else:
        data[key] = value
        with open(_GOLDEN_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False, sort_keys=True)


def _capture_query(rag, **kwargs):
    """Run query() while capturing the exact prompt handed to the LLM."""
    captured = {}

    def fake_chat(system=None, messages=None, images=None, **kw):
        captured["system"] = system
        captured["user"] = messages[0]["content"]
        captured["images"] = images
        return "CANNED-ANSWER"

    rag.llm.chat = fake_chat
    result = rag.query(**kwargs)
    return captured, result


def _normalized_sources(sources):
    """Drop nondeterministic ids so sources can be snapshotted."""
    return [
        {"document": s.get("document"), "location": s.get("location"), "type": s.get("type"),
         "citation": s.get("citation")}
        for s in sources
    ]


@pytest.fixture
def no_prefs(db_session):
    """Budget/memory behaviour reads UserPreferences.first(); make it absent
    regardless of what other tests left in the shared container."""
    from app.models.user_preferences import UserPreferences
    from app.models.memory import UserMemory

    db_session.query(UserMemory).delete()
    db_session.query(UserPreferences).delete()
    db_session.flush()


def test_golden_query_docs_selected(db_session, fake_embeddings, no_prefs):
    from app.services.rag import RAGService

    fake_embeddings.install()
    doc = make_document(db_session, filename="paris.pdf", original_filename="paris.pdf")
    make_chunk(db_session, doc, content="Paris is the capital of France.", chunk_index=0)
    db_session.commit()

    rag = RAGService(db_session)
    captured, result = _capture_query(
        rag, question="What is the capital of France?", document_ids=[str(doc.id)]
    )

    _assert_golden("docs_selected.system", captured["system"])
    _assert_golden("docs_selected.user", captured["user"])
    _assert_golden("docs_selected.sources", _normalized_sources(result["sources"]))
    assert result["answer"] == "CANNED-ANSWER"
    assert set(result.keys()) == {"answer", "sources", "context_warning", "search_queries"}
    assert captured["images"] is None


def test_golden_query_vanilla_no_docs(db_session, fake_embeddings, no_prefs):
    from app.services.rag import RAGService

    fake_embeddings.install()
    rag = RAGService(db_session)
    captured, result = _capture_query(rag, question="Tell me a joke.", document_ids=[])

    _assert_golden("vanilla.system", captured["system"])
    _assert_golden("vanilla.user", captured["user"])
    assert result["sources"] == []
    assert result["answer"] == "CANNED-ANSWER"


def test_golden_query_images_passthrough(db_session, fake_embeddings, no_prefs):
    from app.services.rag import RAGService

    fake_embeddings.install()
    rag = RAGService(db_session)
    imgs = ["data:image/png;base64,AAAA"]
    captured, result = _capture_query(rag, question="What is in this image?", document_ids=[], images=imgs)

    assert captured["images"] == imgs
    _assert_golden("images.system", captured["system"])
    _assert_golden("images.user", captured["user"])


def test_golden_query_over_budget_trims_deterministically(db_session, fake_embeddings, monkeypatch, no_prefs):
    import app.services.rag as rag_mod
    from app.services.rag import RAGService

    fake_embeddings.install()
    doc = make_document(db_session, filename="big.pdf", original_filename="big.pdf")
    for i in range(8):
        make_chunk(db_session, doc, content=f"Passage number {i} about topic {i}: " + ("lorem ipsum " * 20),
                   chunk_index=i)
    db_session.commit()

    monkeypatch.setattr(rag_mod, "_count_tokens", lambda text, model="": len(text))
    monkeypatch.setattr(rag_mod, "_model_ctx_size", lambda model, provider="": 6000)

    rag = RAGService(db_session)
    captured, result = _capture_query(rag, question="Summarize everything.", document_ids=[str(doc.id)], top_k=8)

    survivors = sum(1 for i in range(8) if f"Passage number {i} " in captured["user"])
    assert 0 < survivors < 8, f"expected partial trim, {survivors} survived"
    _assert_golden("over_budget.user", captured["user"])


@pytest.fixture(autouse=True)
def openai_provider(monkeypatch):
    from config.settings import settings, LLMProvider
    from app.services.llm_client import reset_client

    monkeypatch.setattr(settings, "LLM_PROVIDER", LLMProvider.OPENAI)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    reset_client()
    yield
    reset_client()


# ---------------------------------------------------------------------------
# Retrieval
# ---------------------------------------------------------------------------

def test_search_similar_chunks_finds_relevant_chunk_and_its_neighbor(db_session, fake_embeddings):
    from app.services.rag import RAGService

    fake_embeddings.install()
    doc = make_document(db_session, language="english")
    make_chunk(db_session, doc, content="pgvector stores embeddings efficiently.", chunk_index=0)
    target = make_chunk(db_session, doc, content="Reciprocal rank fusion merges vector and keyword search.", chunk_index=1)
    make_chunk(db_session, doc, content="Neighbor chunk that should be pulled in by adjacency expansion.", chunk_index=2)
    db_session.commit()

    rag = RAGService(db_session)
    results = rag.search_similar_chunks("reciprocal rank fusion", document_ids=[str(doc.id)], top_k=1)

    assert results[0].id == target.id
    neighbors = {c.chunk_index for c in results if getattr(c, "_is_context_neighbor", False)}
    assert neighbors == {0, 2}


def test_search_similar_chunks_only_returns_chunks_from_requested_documents(db_session, fake_embeddings):
    from app.services.rag import RAGService

    fake_embeddings.install()
    doc_a = make_document(db_session, filename="a.pdf")
    make_chunk(db_session, doc_a, content="Content belonging to document A.", chunk_index=0)
    doc_b = make_document(db_session, filename="b.pdf")
    make_chunk(db_session, doc_b, content="Content belonging to document B.", chunk_index=0)
    db_session.commit()

    rag = RAGService(db_session)
    results = rag.search_similar_chunks("content", document_ids=[str(doc_a.id)], top_k=10)

    assert results and all(c.document_id == doc_a.id for c in results)


def test_search_fills_top_k_from_a_small_selection_of_a_large_library(db_session, fake_embeddings):
    """FR-006: the selected document has 12 chunks; asking for 10 must return 10
    primary hits, however many unselected chunks sit closer to the query."""
    from sqlalchemy import insert
    from app.models.chunk import Chunk
    from app.services.rag import RAGService
    from tests.fakes.embeddings import deterministic_vector

    fake_embeddings.install()
    selected = make_document(db_session, filename="selected.pdf")
    for i in range(12):
        make_chunk(db_session, selected, content=f"Selected document passage {i}.", chunk_index=i)
    rows = []
    for d in range(10):
        other = make_document(db_session, filename=f"other-{d}.pdf")
        for i in range(60):
            text = f"Unselected library passage {d}-{i}."
            rows.append(dict(id=uuid.uuid4(), document_id=other.id, content=text, chunk_index=i,
                             language="english", embedding=deterministic_vector(text), metadata_={}))
    db_session.execute(insert(Chunk), rows)
    db_session.flush()

    rag = RAGService(db_session)
    results = rag.search_similar_chunks("anything at all", document_ids=[str(selected.id)], top_k=10)
    primary = [c for c in results if not getattr(c, "_is_context_neighbor", False)]

    assert len(primary) == 10
    assert all(c.document_id == selected.id for c in results)


def test_exact_vector_scan_orders_by_true_distance(db_session, fake_embeddings):
    from sqlalchemy.orm import selectinload
    from app.models.chunk import Chunk
    from app.models.document import Document
    from app.services.rag import RAGService
    from tests.fakes.embeddings import deterministic_vector
    import numpy as np

    fake_embeddings.install()
    doc = make_document(db_session)
    chunks = [make_chunk(db_session, doc, content=f"Chunk {i}", chunk_index=i) for i in range(8)]
    q = deterministic_vector("query text")

    rag = RAGService(db_session)
    eager = selectinload(Chunk.document).selectinload(Document.sections)
    rows = rag._exact_vector_scan(q, [doc.id], 5, eager)

    def dist(c):
        a, b = np.asarray(c.embedding, dtype=float), np.asarray(q, dtype=float)
        return 1 - a @ b / (np.linalg.norm(a) * np.linalg.norm(b))

    expected = [c.id for c in sorted(chunks, key=dist)[:5]]
    assert [c.id for c, _ in rows] == expected


def test_keyword_search_matches_partial_word_overlap(db_session, fake_embeddings):
    """FR-007: a conversational question must match a chunk that contains some,
    not all, of its words (plainto_tsquery's AND semantics never did)."""
    from sqlalchemy.orm import selectinload
    from app.models.chunk import Chunk
    from app.models.document import Document
    from app.services.rag import RAGService

    fake_embeddings.install()
    doc = make_document(db_session, language="english")
    target = make_chunk(db_session, doc, content="The battery warranty covers twenty four months.", chunk_index=0)
    make_chunk(db_session, doc, content="Unrelated text about display calibration.", chunk_index=1)
    db_session.flush()

    rag = RAGService(db_session)
    eager = selectinload(Chunk.document).selectinload(Document.sections)
    hits = rag._keyword_candidates("could you please tell me how long the battery warranty lasts",
                                   [doc.id], 10, eager)

    assert [c.id for c in hits] == [target.id]


def test_keyword_search_uses_the_documents_own_language_config(db_session, fake_embeddings):
    """A document indexed with 'simple' (unsupported language) must be matched
    with 'simple' at query time; an English parse stems 'running' to 'run' and
    never matched it."""
    from sqlalchemy.orm import selectinload
    from app.models.chunk import Chunk
    from app.models.document import Document
    from app.services.rag import RAGService

    fake_embeddings.install()
    doc = make_document(db_session, language="simple")
    target = make_chunk(db_session, doc, content="running shoes wholesale", chunk_index=0, language="simple")
    db_session.flush()

    rag = RAGService(db_session)
    eager = selectinload(Chunk.document).selectinload(Document.sections)
    hits = rag._keyword_candidates("running", [doc.id], 10, eager)

    assert [c.id for c in hits] == [target.id]


def test_stop_word_only_query_does_not_break_search(db_session, fake_embeddings):
    from app.services.rag import RAGService

    fake_embeddings.install()
    doc = make_document(db_session, language="english")
    make_chunk(db_session, doc, content="Some content.", chunk_index=0)
    db_session.flush()

    rag = RAGService(db_session)
    results = rag.search_similar_chunks("the of and ?!", document_ids=[str(doc.id)], top_k=5)

    assert len(results) == 1  # vector pass still answers


def test_rrf_keeps_single_method_hits_when_both_agree_on_the_top():
    """FR-003: the old half-of-top-score floor reduced this to {A}."""
    from app.services.rag import _rrf

    a, b, c, d = (SimpleNamespace(id=x) for x in "abcd")
    fused = [chunk.id for chunk, _ in _rrf([[a, b, c], [a, d]])]

    assert fused[0] == "a"
    assert set(fused) == {"a", "b", "c", "d"}


def test_mmr_selects_from_a_wider_pool(db_session, fake_embeddings):
    """FR-005: with a pool larger than top_k, near-duplicates of the best hit
    lose to a distinct passage."""
    from app.services.rag import RAGService

    fake_embeddings.install()
    rag = RAGService(db_session)
    base = [1.0, 0.0, 0.0]
    dup = SimpleNamespace(id="dup", embedding=[0.99, 0.01, 0.0], content="dup")
    top = SimpleNamespace(id="top", embedding=base, content="top")
    distinct = SimpleNamespace(id="distinct", embedding=[0.0, 1.0, 0.0], content="distinct")
    fused = [(top, 0.033), (dup, 0.032), (distinct, 0.031)]

    selected = rag._rank_and_select("q", [1.0, 0.0, 0.0], fused, top_k=2)

    assert {c.id for c in selected} == {"top", "distinct"}


def test_reranker_reorders_candidates(db_session, fake_embeddings, monkeypatch):
    from app.services import reranker
    from app.services.rag import RAGService

    fake_embeddings.install()
    doc = make_document(db_session, language="english")
    chunks = [make_chunk(db_session, doc, content=f"Passage {i} text.", chunk_index=i * 5) for i in range(4)]
    db_session.flush()
    favourite = chunks[3]

    monkeypatch.setattr(reranker, "rerank",
                        lambda q, passages: [0.99 if p == favourite.content else 0.1 for p in passages])

    rag = RAGService(db_session)
    results = rag.search_similar_chunks("passage", document_ids=[str(doc.id)], top_k=4)

    assert results[0].id == favourite.id
    assert results[0]._score == pytest.approx(0.99)


def test_reranker_load_failure_degrades_to_fused_order(db_session, fake_embeddings, monkeypatch):
    import sentence_transformers
    from config.settings import settings
    from app.services import reranker
    from app.services.rag import RAGService

    def broken(*a, **k):
        raise OSError("model download blocked")

    monkeypatch.setattr(settings, "RERANKER_ENABLED", "true")
    monkeypatch.setattr(sentence_transformers, "CrossEncoder", broken)
    reranker.reset()

    fake_embeddings.install()
    doc = make_document(db_session, language="english")
    make_chunk(db_session, doc, content="Something to find.", chunk_index=0)
    db_session.flush()

    rag = RAGService(db_session)
    assert rag.search_similar_chunks("find", document_ids=[str(doc.id)], top_k=3)
    assert reranker.rerank("q", ["p"]) is None  # cached failure, no retry


def test_neighbor_flag_does_not_leak_between_searches(db_session, fake_embeddings):
    from app.services.rag import RAGService

    fake_embeddings.install()
    doc = make_document(db_session, language="english")
    make_chunk(db_session, doc, content="alpha first passage", chunk_index=0)
    second = make_chunk(db_session, doc, content="beta second passage", chunk_index=1)
    db_session.flush()

    rag = RAGService(db_session)
    rag.search_similar_chunks("alpha first passage", document_ids=[str(doc.id)], top_k=1)
    assert second._is_context_neighbor is True

    results = rag.search_similar_chunks("beta second passage", document_ids=[str(doc.id)], top_k=2)
    assert all(not getattr(c, "_is_context_neighbor", False) for c in results)


@pytest.mark.parametrize("model,provider,expected", [
    ("gpt-4o-mini", "", 128000),
    ("gpt-4", "", 8192),
    ("gpt-4.1-mini", "", 1047576),
    ("openai/gpt-4o", "", 128000),
    ("claude-sonnet-5-5", "", 200000),
    ("local-model", "", 8192),
])
def test_model_ctx_size_longest_prefix(model, provider, expected):
    from app.services.rag import _model_ctx_size

    assert _model_ctx_size(model, provider) == expected


def test_model_ctx_size_trusts_llamacpp_setting(monkeypatch):
    from config.settings import settings, LLMProvider
    from app.services.rag import _model_ctx_size

    monkeypatch.setattr(settings, "LLAMACPP_NUM_CTX", 32768)
    assert _model_ctx_size("local-model", LLMProvider.LLAMACPP) == 32768


# ---------------------------------------------------------------------------
# query() / stream_query() and prompt building
# ---------------------------------------------------------------------------

def test_query_without_document_ids_returns_no_sources(db_session, fake_llm, fake_embeddings):
    from app.services.rag import RAGService

    fake_embeddings.install()
    fake_llm.completion(text="A vanilla answer with no document context.", provider="openai")

    rag = RAGService(db_session)
    result = rag.query(question="What is the capital of France?", document_ids=[])

    assert result["sources"] == []
    assert result["answer"]


def test_query_with_document_ids_cites_numbered_sources(db_session, fake_llm, fake_embeddings):
    from app.services.rag import RAGService

    fake_embeddings.install()
    doc = make_document(db_session, filename="paris.pdf", original_filename="paris.pdf")
    make_chunk(db_session, doc, content="Paris is the capital of France.", chunk_index=0)
    db_session.commit()

    fake_llm.completion(text="Paris is the capital [1].", provider="openai")

    rag = RAGService(db_session)
    result = rag.query(question="What is the capital of France?", document_ids=[str(doc.id)])

    assert result["sources"][0]["citation"] == 1
    assert result["sources"][0]["document"] == "paris.pdf"


def _history(*pairs):
    return [SimpleNamespace(role=r, content=c) for r, c in pairs]


def test_stream_and_query_send_identical_prompts_and_sources(db_session, fake_embeddings, no_prefs):
    """FR-001 / SC-002."""
    from app.services.rag import RAGService

    fake_embeddings.install()
    doc = make_document(db_session, filename="paris.pdf", original_filename="paris.pdf")
    for i in range(3):
        make_chunk(db_session, doc, content=f"Fact {i} about Paris.", chunk_index=i)
    db_session.flush()
    kwargs = dict(question="Tell me about Paris", document_ids=[str(doc.id)], top_k=3,
                  conversation_history=_history(("user", "hi"), ("assistant", "hello")))

    rag = RAGService(db_session)
    rag._condense_question = lambda q, h: q  # isolate from the rewrite call
    captured, result = _capture_query(rag, **kwargs)

    streamed = {}

    def fake_stream(system=None, messages=None, **kw):
        streamed["system"], streamed["user"] = system, messages[0]["content"]
        yield "tok"

    rag.llm.stream_chat = fake_stream
    events = list(rag.stream_query(**kwargs))

    assert streamed == {"system": captured["system"], "user": captured["user"]}
    metadata = next(e for e in events if e["type"] == "metadata")
    assert _normalized_sources(metadata["sources"]) == _normalized_sources(result["sources"])
    assert events[-1] == {"type": "done", "answer": "tok"}


def test_stream_aborts_like_query_when_selected_documents_yield_nothing(db_session, fake_embeddings):
    from app.services.rag import RAGService, _NO_CONTEXT_ANSWER

    fake_embeddings.install()
    rag = RAGService(db_session)
    rag.llm.stream_chat = lambda **kw: pytest.fail("must not generate without context")

    events = list(rag.stream_query(question="Q", document_ids=[str(uuid.uuid4())]))

    assert events == [
        {"type": "metadata", "sources": [], "search_queries": []},
        {"type": "token", "delta": _NO_CONTEXT_ANSWER},
        {"type": "done", "answer": _NO_CONTEXT_ANSWER},
    ]


def test_stream_trims_to_budget(db_session, fake_embeddings, monkeypatch, no_prefs):
    import app.services.rag as rag_mod
    from app.services.rag import RAGService

    fake_embeddings.install()
    doc = make_document(db_session, filename="big.pdf", original_filename="big.pdf")
    for i in range(8):
        make_chunk(db_session, doc, content=f"Passage {i}: " + ("lorem ipsum " * 20), chunk_index=i * 3)
    db_session.flush()

    monkeypatch.setattr(rag_mod, "_count_tokens", lambda text, model="": len(text))
    monkeypatch.setattr(rag_mod, "_model_ctx_size", lambda *a, **k: 4096 + 1500)

    rag = RAGService(db_session)
    sent = {}

    def fake_stream(system=None, messages=None, **kw):
        sent["system"], sent["user"] = system, messages[0]["content"]
        yield "ok"

    rag.llm.stream_chat = fake_stream
    list(rag.stream_query(question="Summarize", document_ids=[str(doc.id)], top_k=8))

    assert len(sent["user"]) <= 1500 - len(sent["system"])
    assert "Passage" in sent["user"]


def test_follow_up_is_condensed_for_retrieval_only(db_session, fake_embeddings, no_prefs):
    """FR-008: retrieval sees the standalone rewrite; the model still answers
    the question the user actually asked."""
    from app.services.rag import RAGService, _CONDENSE_SYSTEM_PROMPT

    fake_embeddings.install()
    doc = make_document(db_session)
    make_chunk(db_session, doc, content="The second model is a transformer.", chunk_index=0)
    db_session.flush()

    rag = RAGService(db_session)
    seen_queries = []
    real_search = rag.search_similar_chunks
    rag.search_similar_chunks = lambda q, *a, **k: seen_queries.append(q) or real_search(q, *a, **k)

    prompts = {}

    def fake_chat(system=None, messages=None, images=None, **kw):
        if system == _CONDENSE_SYSTEM_PROMPT:
            return "What architecture does the second model use?"
        prompts["user"] = messages[0]["content"]
        return "answer"

    rag.llm.chat = fake_chat
    rag.query(question="and the second one?", document_ids=[str(doc.id)],
              conversation_history=_history(("user", "Which models are compared?"), ("assistant", "Two models.")))

    assert seen_queries == ["What architecture does the second model use?"]
    assert "Current Question: and the second one?" in prompts["user"]


def test_no_history_means_no_rewrite_call(db_session, fake_embeddings, no_prefs):
    from app.services.rag import RAGService, _CONDENSE_SYSTEM_PROMPT

    fake_embeddings.install()
    doc = make_document(db_session)
    make_chunk(db_session, doc, content="Content.", chunk_index=0)
    db_session.flush()

    rag = RAGService(db_session)
    systems = []
    rag.llm.chat = lambda system=None, messages=None, images=None, **kw: systems.append(system) or "a"
    rag.query(question="Q", document_ids=[str(doc.id)])

    assert _CONDENSE_SYSTEM_PROMPT not in systems


@pytest.mark.parametrize("llm_output", ["line one\nline two", "", "x" * 500, RuntimeError("down")])
def test_condense_falls_back_to_original_question(db_session, fake_embeddings, llm_output):
    from app.services.rag import RAGService

    fake_embeddings.install()
    rag = RAGService(db_session)

    def fake_chat(**kw):
        if isinstance(llm_output, Exception):
            raise llm_output
        return llm_output

    rag.llm.chat = fake_chat
    assert rag._condense_question("orig?", _history(("user", "a"), ("assistant", "b"))) == "orig?"


def test_condense_strips_reasoning_and_labels(db_session, fake_embeddings):
    from app.services.rag import RAGService

    fake_embeddings.install()
    rag = RAGService(db_session)
    rag.llm.chat = lambda **kw: "<think>hmm\nok</think>\nStandalone question: What is X?"

    assert rag._condense_question("it?", _history(("user", "X?"))) == "What is X?"


def test_build_prompt_selects_rag_vs_vanilla_system_prompt(db_session, fake_embeddings, no_prefs):
    from app.services.rag import RAGService

    fake_embeddings.install()
    doc = make_document(db_session, filename="p.pdf", original_filename="p.pdf")
    chunk = make_chunk(db_session, doc, content="Some grounded fact.", chunk_index=0)
    db_session.flush()

    rag = RAGService(db_session)

    with_docs = rag._build_prompt(
        question="Q", chunks=[chunk], graph_sections=[], conversation_history=None,
        system_prompt=None, web_search=False, images=None, document_ids=[str(doc.id)],
    )
    assert with_docs["proceed"] is True
    assert "ONLY the numbered passages" in with_docs["system_prompt"]
    assert "[1]" in with_docs["user_prompt"]

    vanilla = rag._build_prompt(
        question="Q", chunks=[], graph_sections=[], conversation_history=None,
        system_prompt=None, web_search=False, images=None, document_ids=[],
    )
    assert vanilla["proceed"] is True
    assert "to the best of your ability" in vanilla["system_prompt"]
    assert vanilla["sources"] == []


def test_build_prompt_aborts_when_docs_requested_but_no_context(db_session, fake_embeddings):
    from app.services.rag import RAGService

    fake_embeddings.install()
    rag = RAGService(db_session)

    bundle = rag._build_prompt(
        question="Q", chunks=[], graph_sections=[], conversation_history=None,
        system_prompt=None, web_search=False, images=None, document_ids=["some-doc-id"],
    )
    assert bundle == {"proceed": False}

    proceeds = rag._build_prompt(
        question="Q", chunks=[], graph_sections=[], conversation_history=None,
        system_prompt=None, web_search=False, images=["data:image/png;base64,AAAA"],
        document_ids=["some-doc-id"],
    )
    assert proceeds["proceed"] is True


def test_build_prompt_injects_user_memories(db_session, fake_embeddings):
    from app.services.rag import RAGService
    from app.models.user_preferences import UserPreferences
    from app.models.memory import UserMemory

    fake_embeddings.install()
    # flush (not commit) so the rows live only inside this test's rolled-back
    # transaction; clear first so `.first()` is deterministic.
    db_session.query(UserMemory).delete()
    db_session.query(UserPreferences).delete()
    db_session.add(UserPreferences(memory_enabled=True))
    db_session.add(UserMemory(content="User prefers concise answers."))
    db_session.flush()

    rag = RAGService(db_session)
    bundle = rag._build_prompt(
        question="Q", chunks=[], graph_sections=[], conversation_history=None,
        system_prompt=None, web_search=False, images=None, document_ids=[],
    )
    assert "User Profile / Memories:" in bundle["system_prompt"]
    assert "User prefers concise answers." in bundle["system_prompt"]


# ---------------------------------------------------------------------------
# _fit_to_budget policy (FR-011). Token counting is char-based and the budget
# is set exactly: ctx = reserve(4096, no prefs row) + len("SYS") + target.
# ---------------------------------------------------------------------------

def _spaced_chunks(session, n, size=15):
    doc = make_document(session, filename="big.pdf", original_filename="big.pdf")
    # Non-adjacent indices so each chunk is its own passage.
    return [make_chunk(session, doc, content=f"Passage {i}: " + ("alpha beta " * size), chunk_index=i * 3)
            for i in range(n)]


def _bundle(rag, chunks, history=(), web=""):
    bundle = rag._build_prompt(
        question="Q", chunks=list(chunks), graph_sections=[], conversation_history=list(history),
        system_prompt="SYS", web_search=False, images=None, document_ids=["x"],
    )
    if web:
        bundle["web_context"] = web
        bundle["web_sources"] = [{"type": "web", "document": "w"}]
        rag._apply(bundle, bundle["history"], bundle["chunks"], True)
    return bundle


def _set_budget(monkeypatch, target):
    import app.services.rag as rag_mod

    monkeypatch.setattr(rag_mod, "_count_tokens", lambda text, model="": len(text))
    monkeypatch.setattr(rag_mod, "_model_ctx_size", lambda *a, **k: 4096 + 3 + target)


@pytest.fixture
def budget_rag(db_session, fake_embeddings, no_prefs):
    from app.services.rag import RAGService

    fake_embeddings.install()
    return RAGService(db_session)


def _long_history(n=6, size=300):
    return _history(*[("user" if i % 2 == 0 else "assistant", f"msg{i} " + "h" * size) for i in range(n)])


def test_budget_trims_old_history_before_any_chunk(db_session, budget_rag, monkeypatch):
    chunks = _spaced_chunks(db_session, 3)
    history = _long_history()
    target = len(budget_rag._render(_bundle(budget_rag, chunks, history), history[-2:], chunks)[0])
    _set_budget(monkeypatch, target)

    bundle = _bundle(budget_rag, chunks, history)
    budget_rag._fit_to_budget(bundle)

    assert len(bundle["chunks"]) == 3
    assert [m.content for m in bundle["history"]] == [m.content for m in history[-2:]]


def test_budget_drops_low_ranked_chunks_before_the_last_exchange(db_session, budget_rag, monkeypatch):
    chunks = _spaced_chunks(db_session, 4)
    history = _long_history()
    target = len(budget_rag._render(_bundle(budget_rag, chunks, history), history[-2:], chunks[:1])[0])
    _set_budget(monkeypatch, target)

    bundle = _bundle(budget_rag, chunks, history)
    budget_rag._fit_to_budget(bundle)

    assert [c.id for c in bundle["chunks"]] == [chunks[0].id]
    assert len(bundle["history"]) == 2


def test_budget_drops_last_exchange_rather_than_every_chunk(db_session, budget_rag, monkeypatch):
    chunks = _spaced_chunks(db_session, 3)
    history = _long_history(n=2, size=3000)
    target = len(budget_rag._render(_bundle(budget_rag, chunks, history), [], chunks[:1])[0])
    _set_budget(monkeypatch, target)

    bundle = _bundle(budget_rag, chunks, history)
    budget_rag._fit_to_budget(bundle)

    assert bundle["history"] == []
    assert len(bundle["chunks"]) == 1


def test_budget_keeps_web_results_while_trimming_chunks(db_session, budget_rag, monkeypatch):
    chunks = _spaced_chunks(db_session, 4)
    web = "Query: q\nSome web result text."
    probe = _bundle(budget_rag, chunks, web=web)
    target = len(budget_rag._render(probe, [], chunks[:2], True)[0])
    _set_budget(monkeypatch, target)

    bundle = _bundle(budget_rag, chunks, web=web)
    budget_rag._fit_to_budget(bundle)

    assert len(bundle["chunks"]) == 2
    assert "=== WEB SEARCH RESULTS ===" in bundle["user_prompt"]
    assert any(s.get("type") == "web" for s in bundle["sources"])


@pytest.mark.parametrize("scenario", ["no_trim", "partial", "drop_all"])
def test_budget_keeps_the_largest_fitting_prefix(db_session, budget_rag, monkeypatch, scenario):
    chunks = _spaced_chunks(db_session, 7)
    probe = _bundle(budget_rag, chunks)
    lengths = [len(budget_rag._render(probe, [], chunks[:k])[0]) for k in range(len(chunks) + 1)]
    target = {"no_trim": lengths[-1] + 500, "partial": lengths[3] + 1, "drop_all": 1}[scenario]
    _set_budget(monkeypatch, target)

    bundle = _bundle(budget_rag, chunks)
    budget_rag._fit_to_budget(bundle)

    oracle = max((k for k, n in enumerate(lengths) if n <= target), default=0)
    assert len(bundle["chunks"]) == oracle


def test_budget_assembles_a_bounded_number_of_times(db_session, budget_rag, monkeypatch):
    n = 40
    chunks = _spaced_chunks(db_session, n, size=10)
    probe = _bundle(budget_rag, chunks)
    _set_budget(monkeypatch, len(probe["user_prompt"]) // 20)

    calls = {"n": 0}
    real_render = budget_rag._render
    monkeypatch.setattr(budget_rag, "_render",
                        lambda *a, **k: calls.__setitem__("n", calls["n"] + 1) or real_render(*a, **k))

    bundle = _bundle(budget_rag, chunks)
    calls["n"] = 0
    budget_rag._fit_to_budget(bundle)

    bound = 2 * math.ceil(math.log2(n + 1)) + 4
    assert calls["n"] <= bound, f"rendered {calls['n']} times, expected <= {bound}"
    assert 0 < len(bundle["chunks"]) < n
