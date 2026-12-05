"""Retrieval quality harness (feature 010, US6 / SC-001).

The shared `fake_embeddings` fixture hashes whole strings, so similarity
between a question and a passage is noise - useless for measuring retrieval.
This module installs a bag-of-words embedder instead: tokens are hashed into
dimensions, and a small synonym table folds words like "automobile"/"car"
onto one token. That gives the vector pass genuine *meaning-only* matches the
keyword pass cannot see, which is exactly the property hybrid retrieval is
supposed to exploit.

Scenarios (tags):
- small_selection : the answer is in one selected document among a large,
                    lexically similar library (filtered vector search must
                    not starve).
- conversational  : the question carries filler words the passage lacks
                    (keyword search must not require every word).
- toc_decoy       : a table-of-contents chunk contains every query word, so
                    it tops both lists; the real answer is a meaning-only hit
                    (fusion must not collapse to the intersection).
- synonym         : pure paraphrase, no shared keywords.

BASELINE_* below were measured on the pre-010 retrieval code (see
specs/010-optimal-rag-retrieval/research-notes.md).
"""
import hashlib
import math
import re
import uuid

import pytest

from tests.factories import make_document

pytestmark = pytest.mark.service

DIM = 1024
K = 5

_SYNONYMS = {
    "automobile": "car", "vehicle": "car", "engine": "motor",
    "fix": "repair", "fixing": "repair", "repairing": "repair",
    "guarantee": "warranty", "restart": "reset", "reboot": "reset",
    "modem": "router", "cleaning": "clean", "clean": "clean",
    "accumulator": "battery", "lasts": "duration", "long": "duration",
    "blocked": "clog", "clogged": "clog", "jammed": "clog",
    "temperature": "degrees", "keep": "store",
}
_STOP = {
    "the", "a", "an", "of", "to", "is", "are", "and", "or", "in", "on", "for",
    "my", "i", "do", "does", "how", "what", "can", "you", "me", "it", "be",
    "should", "with", "by", "from", "until", "when", "this", "that", "please",
    "tell", "which", "at", "between", "every",
}


def _tokens(text):
    out = []
    for w in re.findall(r"\w+", text.lower()):
        if w in _STOP:
            continue
        w = _SYNONYMS.get(w, w)
        if len(w) > 4 and w.endswith("s"):
            w = w[:-1]
        out.append(w)
    return out


def bow_vector(text):
    vec = [0.0] * DIM
    for tok in _tokens(text):
        h = hashlib.sha1(tok.encode()).digest()
        vec[int.from_bytes(h[:4], "big") % DIM] += 1.0 if h[4] & 1 else -1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


@pytest.fixture
def bow_embeddings(monkeypatch):
    from app.services.embedder import EmbedderService

    def embed(self, texts):
        if isinstance(texts, str):
            return bow_vector(texts)
        return [bow_vector(t) for t in texts]

    monkeypatch.setattr(EmbedderService, "embed", embed)
    monkeypatch.setattr(EmbedderService, "embed_query", lambda self, text: bow_vector(text))


MANUAL = [
    # 0
    "Contents: router reset, router lights, router password, battery warranty, "
    "motor repair, filter cleaning, pump error codes, storage temperature.",
    # 1
    "Repairing a car motor requires removing the cylinder head and checking every gasket.",
    # 2
    "The battery pack guarantee covers twenty four months from the date of purchase.",
    # 3
    "Hold the power button for ten seconds; the lights blink twice and the router restarts.",
    # 4
    "Firmware updates install automatically overnight while the device is idle.",
    # 5
    "Wash the air filter under running water every three months to keep airflow efficient.",
    # 6
    "Error code E42 means the water pump is clogged by debris; flush the inlet.",
    # 7
    "Keep the unit somewhere dry, between ten and thirty degrees.",
    # 8
    "The touchscreen calibration menu lives under display settings.",
    # 9
    "Default admin password is printed on the label under the base.",
]


def _seed(session):
    from sqlalchemy import insert
    from app.models.chunk import Chunk

    manual = make_document(session, filename="manual.pdf", original_filename="manual.pdf")
    rows = [
        dict(id=uuid.uuid4(), document_id=manual.id, content=t, chunk_index=i,
             language="english", embedding=bow_vector(t), metadata_={})
        for i, t in enumerate(MANUAL)
    ]

    # A large, lexically similar library the user did NOT select. Its chunks
    # are closer to the small_selection questions than the manual's own answer,
    # so an unfiltered-then-filtered vector search runs out of candidates.
    for d in range(40):
        doc = make_document(session, filename=f"forum-{d}.pdf", original_filename=f"forum-{d}.pdf")
        for i in range(50):
            text = (f"Forum thread {d}-{i}: my router lights blink and the power button reset "
                    f"does nothing, hold button seconds again, router power lights reset button.")
            rows.append(dict(id=uuid.uuid4(), document_id=doc.id, content=text, chunk_index=i,
                             language="english", embedding=bow_vector(text), metadata_={}))
    session.execute(insert(Chunk), rows)
    session.flush()
    return manual


def _cases(manual):
    m = str(manual.id)

    def case(q, idx, tag):
        return {"question": q, "document_ids": [m], "tag": tag,
                "expected": [{"document_id": m, "chunk_index": idx}]}

    return [
        case("How long should I hold the power button to restart my router?", 3, "small_selection"),
        case("router lights blink after power button reset, what now", 3, "small_selection"),
        case("Can you please tell me how long the battery guarantee lasts for the pack?", 2, "conversational"),
        case("what should I do when error E42 shows and the pump is jammed with dirt", 6, "conversational"),
        case("router reset", 3, "toc_decoy"),
        case("battery warranty", 2, "toc_decoy"),
        case("motor repair", 1, "toc_decoy"),
        case("storage temperature", 7, "toc_decoy"),
        case("fixing an automobile engine", 1, "synonym"),
        case("how often to clean the filter", 5, "synonym"),
    ]


# Measured on pre-010 code (T003). The new pipeline must not regress overall
# and must improve on the scenarios it was built for.
BASELINE_RECALL = 0.5
BASELINE_BY_TAG = {"conversational": 0.5, "small_selection": 1.0, "synonym": 0.5, "toc_decoy": 0.25}
# small_selection already passed on the old code (its questions happened to
# match every keyword) - it is a non-regression check, not a targeted gain.
TARGETED = ("conversational", "toc_decoy", "synonym")


def test_retrieval_eval_recall(db_session, bow_embeddings, capsys):
    from app.evaluation.retrieval_eval import evaluate, format_report
    from app.services.rag import RAGService

    manual = _seed(db_session)
    report = evaluate(RAGService(db_session), _cases(manual), k=K)

    with capsys.disabled():
        print("\n" + format_report(report))

    assert report["recall"] >= BASELINE_RECALL
    for tag, baseline in BASELINE_BY_TAG.items():
        assert report["by_tag"][tag]["recall"] >= baseline, tag
    for tag in TARGETED:
        assert report["by_tag"][tag]["recall"] > BASELINE_BY_TAG[tag], tag


# --- Feature 011, US1: model labels and side-by-side reranker runs ---------

def test_report_labels_models(db_session, bow_embeddings):
    from config.settings import settings
    from app.evaluation.retrieval_eval import evaluate
    from app.services.rag import RAGService

    manual = _seed(db_session)
    report = evaluate(RAGService(db_session), _cases(manual), k=K)

    assert report["embedding_model"] == settings.EMBEDDING_MODEL
    assert report["embedding_dimension"] == settings.EMBEDDING_DIMENSION
    assert report["reranker"] == "none"  # autouse fixture disables reranking


def test_evaluate_rerankers_runs_each_in_order(db_session, bow_embeddings, monkeypatch):
    from config.settings import settings
    from app.evaluation.retrieval_eval import evaluate, evaluate_rerankers
    from app.services import reranker
    from app.services.rag import RAGService

    manual = _seed(db_session)
    cases = _cases(manual)
    rag = RAGService(db_session)
    plain = evaluate(rag, cases, k=K)

    seen_models = []

    def fake_rerank(query, passages):
        if not reranker.is_enabled():
            return None
        seen_models.append(settings.RERANKER_MODEL)
        return [1.0 / (i + 1) for i in range(len(passages))]  # keep fused order

    monkeypatch.setattr(reranker, "rerank", fake_rerank)
    monkeypatch.setattr(reranker, "active_model",
                        lambda: settings.RERANKER_MODEL if reranker.is_enabled() else "none")
    before = (settings.RERANKER_MODEL, settings.RERANKER_ENABLED)

    runs = evaluate_rerankers(rag, cases, k=K, rerankers=["none", "stub/a"])

    assert [r["reranker"] for r in runs] == ["none", "stub/a"]
    # "none" is exactly the fused-order evaluation.
    assert runs[0]["recall"] == plain["recall"] and runs[0]["mrr"] == plain["mrr"]
    assert seen_models and set(seen_models) == {"stub/a"}
    assert (settings.RERANKER_MODEL, settings.RERANKER_ENABLED) == before


def test_cli_json_shape(monkeypatch, capsys, tmp_path):
    import json
    from app.evaluation import retrieval_eval

    def fake_run(cases, k, rerankers):
        labels = rerankers or ["configured"]
        return [{"k": k, "n": 0, "recall": 0.0, "mrr": 0.0, "by_tag": {}, "cases": [],
                 "embedding_model": "m", "embedding_dimension": 1, "reranker": r} for r in labels]

    monkeypatch.setattr(retrieval_eval, "_run", fake_run)
    cases = tmp_path / "cases.json"
    cases.write_text("[]", encoding="utf-8")

    retrieval_eval.main([str(cases), "--json"])
    assert isinstance(json.loads(capsys.readouterr().out), dict)

    retrieval_eval.main([str(cases), "--json", "--reranker", "a"])
    assert isinstance(json.loads(capsys.readouterr().out), dict)

    retrieval_eval.main([str(cases), "--json", "--reranker", "a", "--reranker", "none"])
    out = json.loads(capsys.readouterr().out)
    assert isinstance(out, list) and [r["reranker"] for r in out] == ["a", "none"]


def test_format_report_lists_each_run():
    from app.evaluation.retrieval_eval import format_report

    def run(label, recall):
        return {"k": 5, "n": 1, "recall": recall, "mrr": recall, "by_tag": {}, "cases": [],
                "embedding_model": "BAAI/bge-m3", "embedding_dimension": 1024, "reranker": label}

    text = format_report([run("BAAI/bge-reranker-v2-m3", 0.9), run("none", 0.7)])
    lines = text.splitlines()
    assert lines[0].startswith("embedding: BAAI/bge-m3 (1024)")
    assert "BAAI/bge-reranker-v2-m3" in lines[1] and "0.900" in lines[1]
    assert "none (fused)" in lines[2] and "0.700" in lines[2]
    assert format_report(run("none", 0.7)).splitlines()[1].startswith("reranker none (fused)")
