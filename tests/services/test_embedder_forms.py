"""Query form vs document form (feature 011, US2, T205; contract section 6).

embed() is the document form; embed_query() is the query form, which for a
local model is SentenceTransformer.encode_query (it applies the model's own
`query` prompt when it has one, e.g. Qwen3-Embedding, and is a plain encode
otherwise, e.g. bge-m3). Remote providers get no prompt.

Callers: wiki /search embeds the user's query (query form); the wiki article
fuzzy lookup and the reasoning engine match a name to concept names (document
form).
"""
import json

import numpy as np
import pytest

pytestmark = pytest.mark.service


class _StubSentenceTransformer:
    prompts = {"query": "Instruct: find passages\nQuery: ", "document": ""}

    def __init__(self):
        self.calls = []

    def _vectors(self, texts):
        texts = [texts] if isinstance(texts, str) else list(texts)
        return np.ones((len(texts), 4), dtype=np.float32)

    def encode(self, texts, **kwargs):
        self.calls.append(("encode", texts))
        return self._vectors(texts)

    def encode_query(self, texts, **kwargs):
        self.calls.append(("encode_query", texts))
        return self._vectors(texts)


@pytest.fixture
def local_stub(monkeypatch):
    from app.services import embedder
    from config.settings import settings

    stub = _StubSentenceTransformer()
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "local")
    monkeypatch.setattr(embedder.EmbedderService, "_model", stub)
    embedder._cached_embed_query.cache_clear()
    yield stub
    embedder._cached_embed_query.cache_clear()


def test_local_embed_query_uses_encode_query(local_stub):
    from app.services.embedder import EmbedderService

    vec = EmbedderService().embed_query("  how long does the battery last  ")

    assert [name for name, _ in local_stub.calls] == ["encode_query"]
    texts = local_stub.calls[0][1]
    assert list([texts] if isinstance(texts, str) else texts) == ["how long does the battery last"]
    assert vec == [1.0, 1.0, 1.0, 1.0]


def test_local_embed_query_is_cached(local_stub):
    from app.services.embedder import EmbedderService

    EmbedderService().embed_query("battery")
    EmbedderService().embed_query("battery")

    assert len(local_stub.calls) == 1


def test_local_embed_uses_encode(local_stub):
    from app.services.embedder import EmbedderService

    EmbedderService().embed(["a passage", "another"])

    assert [name for name, _ in local_stub.calls] == ["encode"]


def test_remote_embed_query_sends_the_bare_text(fake_embeddings):
    from app.services import embedder

    embedder._cached_embed_query.cache_clear()
    fake_embeddings.install()
    try:
        vec = embedder.EmbedderService().embed_query("battery life")
    finally:
        embedder._cached_embed_query.cache_clear()

    request = fake_embeddings._router.calls.last.request
    assert json.loads(request.content)["input"] == ["battery life"]
    assert len(vec) == 1024


# --- which callers use which form ----------------------------------------------------

@pytest.fixture
def form_spy(monkeypatch):
    from app.services.embedder import EmbedderService

    calls = []
    monkeypatch.setattr(EmbedderService, "embed",
                        lambda self, t: calls.append(("embed", t)) or [[0.1] * 1024 for _ in (t if isinstance(t, list) else [t])])
    monkeypatch.setattr(EmbedderService, "embed_query",
                        lambda self, t: calls.append(("query", t)) or [0.1] * 1024)
    return calls


@pytest.fixture
def one_concept(db_session):
    from app.models.knowledge_graph import Concept
    from tests.fakes.embeddings import deterministic_vector

    db_session.add(Concept(name="lithium battery", embedding=deterministic_vector("lithium battery")))
    db_session.flush()


def test_wiki_search_embeds_the_query_form(client, one_concept, form_spy):
    resp = client.get("/api/wiki/search?q=Accumulator")

    assert resp.status_code == 200
    assert [kind for kind, _ in form_spy] == ["query"]
    assert form_spy[0][1] == "accumulator"


def test_wiki_article_lookup_embeds_the_document_form(client, one_concept, form_spy):
    client.get("/api/wiki/article/accumulator")

    assert [kind for kind, _ in form_spy] == ["embed"]


def test_reasoning_engine_concept_match_embeds_the_document_form(db_session, one_concept, form_spy):
    from app.services.reasoning_engine import ReasoningEngine

    engine = ReasoningEngine.__new__(ReasoningEngine)  # skip the LLM client
    engine._find_concept("accumulator")

    assert [kind for kind, _ in form_spy] == ["embed"]
