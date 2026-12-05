"""Evaluation case authoring helper (feature 011, US3 / FR-008).

The helper reads the library and writes one cases file. Tests seed a tiny
library in the disposable database, use the bag-of-words embedder from the
retrieval-eval tests so retrieval is meaningful, and write cases to tmp_path.
"""
import contextlib
import json
import uuid

import pytest

from tests.factories import make_document
from tests.services.test_retrieval_eval import bow_embeddings, bow_vector  # noqa: F401  (fixture)

pytestmark = pytest.mark.service

ID_A = uuid.UUID("aaaaaaaa-0000-4000-8000-000000000001")
ID_A2 = uuid.UUID("aaaaaaaa-0000-4000-8000-000000000002")  # shares the 8-char prefix with ID_A
ID_B = uuid.UUID("bbbbbbbb-0000-4000-8000-000000000003")

PUMP = [
    "Installation: mount the pump on a level surface.",
    "Error code E42 means the water pump is clogged by debris; flush the inlet.",
    "Warranty covers two years from purchase.",
    "Replace the impeller seal when it leaks.",
]
ROUTER = [
    "Hold the power button for ten seconds to restart the router.",
    "The admin password is printed under the base.",
]


def _seed(session):
    from sqlalchemy import insert
    from app.models.chunk import Chunk

    rows = []
    for doc_id, name, texts in ((ID_A, "pump.pdf", PUMP), (ID_A2, "pump-v2.pdf", PUMP[:1]),
                                (ID_B, "router.pdf", ROUTER)):
        make_document(session, id=doc_id, filename=name, original_filename=name)
        rows += [dict(id=uuid.uuid4(), document_id=doc_id, content=t, chunk_index=i,
                      language="english", embedding=bow_vector(t), metadata_={})
                 for i, t in enumerate(texts)]
    session.execute(insert(Chunk), rows)
    session.flush()


# --- resolve_document ------------------------------------------------------

def test_resolve_document(db_session):
    from app.evaluation.case_helper import CaseError, resolve_document

    _seed(db_session)
    assert resolve_document(db_session, str(ID_B)).id == ID_B
    assert resolve_document(db_session, "bbbbbbbb").id == ID_B

    with pytest.raises(CaseError) as ambiguous:
        resolve_document(db_session, "aaaaaaaa")
    assert "pump.pdf" in str(ambiguous.value) and "pump-v2.pdf" in str(ambiguous.value)

    with pytest.raises(CaseError):
        resolve_document(db_session, "cccccccc")
    with pytest.raises(CaseError):
        resolve_document(db_session, "bbbb")
    for wildcard in ("%%%%%%%%", "________"):
        with pytest.raises(CaseError):
            resolve_document(db_session, wildcard)


def test_list_documents(db_session):
    from app.evaluation.case_helper import list_documents

    _seed(db_session)
    rows = {r["filename"]: r for r in list_documents(db_session)}
    assert rows["pump.pdf"]["chunks"] == len(PUMP)
    assert [r["filename"] for r in list_documents(db_session, match="router")] == ["router.pdf"]


# --- find_candidates -------------------------------------------------------

def test_find_candidates_merges_retrieval_and_grep(db_session, bow_embeddings):
    from app.evaluation.case_helper import find_candidates
    from app.services.rag import RAGService

    _seed(db_session)
    rag = RAGService(db_session)

    found = find_candidates(rag, db_session, "pump error E42 clogged", [str(ID_A)], k=2, grep="impeller")
    by_idx = {c["chunk_index"]: c for c in found}

    assert all(c["document_id"] == str(ID_A) for c in found)  # scoped
    assert by_idx[1]["source"].startswith("R")                 # retrieval hit
    assert by_idx[3]["source"] == "G"                          # grep-only hit the retriever missed
    assert len(found) == len({(c["document_id"], c["chunk_index"]) for c in found})  # de-duplicated

    # grep stays inside the scoped documents: "Installation" is also in ID_A2.
    scoped = find_candidates(rag, db_session, "pump error E42 clogged", [str(ID_A)], k=1, grep="Installation")
    assert {c["document_id"] for c in scoped} == {str(ID_A)}
    assert any(c["chunk_index"] == 0 and c["source"].endswith("G") for c in scoped)

    # LIKE wildcards are literal: no chunk contains "%", so grep adds nothing.
    literal = find_candidates(rag, db_session, "pump error E42 clogged", [str(ID_A)], k=1, grep="%")
    assert not any(c["source"].endswith("G") for c in literal)

    both = find_candidates(rag, db_session, "pump error E42 clogged", [str(ID_A)], k=2, grep="E42")
    hit = next(c for c in both if c["chunk_index"] == 1)
    assert hit["source"].startswith("R") and hit["source"].endswith("+G")


# --- chunk_with_context ----------------------------------------------------

def test_chunk_with_context(db_session):
    from app.evaluation.case_helper import chunk_with_context

    _seed(db_session)
    rows = chunk_with_context(db_session, str(ID_A), 1, context=1)
    assert [r["chunk_index"] for r in rows] == [0, 1, 2]
    assert [r["is_target"] for r in rows] == [False, True, False]


# --- add_case / check_cases ------------------------------------------------

def test_add_case_writes_harness_format(db_session, bow_embeddings, tmp_path):
    from app.evaluation.case_helper import add_case
    from app.evaluation.retrieval_eval import evaluate
    from app.services.rag import RAGService

    _seed(db_session)
    path = tmp_path / "eval" / "cases.json"

    add_case(db_session, path, "What does E42 mean?", ["aaaaaaaa-0000-4000-8000-000000000001"],
             [f"{ID_A}:1"], tag="error_codes")
    add_case(db_session, path, "How do I restart the router?", ["bbbbbbbb"], ["bbbbbbbb:0"])

    cases = json.loads(path.read_text(encoding="utf-8"))
    assert len(cases) == 2
    assert cases[0]["document_ids"] == [str(ID_A)]
    assert cases[0]["expected"][0]["document_id"] == str(ID_A)
    assert cases[0]["expected"][0]["chunk_index"] == 1
    assert cases[0]["expected"][0]["snippet"] == PUMP[1][:80]
    assert cases[0]["tag"] == "error_codes"
    assert cases[1]["document_ids"] == [str(ID_B)]  # prefix expanded to full UUID

    report = evaluate(RAGService(db_session), cases, k=3)  # loads unchanged
    assert report["n"] == 2


def test_add_case_rejects_bad_input(db_session, tmp_path):
    from app.evaluation.case_helper import CaseError, add_case

    _seed(db_session)
    path = tmp_path / "cases.json"

    with pytest.raises(CaseError, match="scoped"):
        add_case(db_session, path, "q", [str(ID_A)], [f"{ID_B}:0"])
    with pytest.raises(CaseError, match="chunk"):
        add_case(db_session, path, "q", [str(ID_A)], [f"{ID_A}:99"])
    with pytest.raises(CaseError, match="question"):
        add_case(db_session, path, "   ", [str(ID_A)], [f"{ID_A}:1"])
    with pytest.raises(CaseError):
        add_case(db_session, path, "q", [str(ID_A)], ["no-colon"])
    for bad in (f"{ID_A}:--5", f"{ID_A}:\u00b2", f"{ID_A}:-1"):
        with pytest.raises(CaseError):
            add_case(db_session, path, "q", [str(ID_A)], [bad])
    assert not path.exists()

    path.write_text("", encoding="utf-8")  # an empty or malformed file is a clean error
    with pytest.raises(CaseError, match="JSON"):
        add_case(db_session, path, "q", [str(ID_A)], [f"{ID_A}:1"])  # nothing written on rejection


def test_check_cases_flags_missing_and_drift(db_session, tmp_path):
    from app.evaluation.case_helper import add_case, check_cases
    from app.models.chunk import Chunk

    _seed(db_session)
    path = tmp_path / "cases.json"
    add_case(db_session, path, "E42?", [str(ID_A)], [f"{ID_A}:1"])
    add_case(db_session, path, "Warranty?", [str(ID_A)], [f"{ID_A}:2"])
    cases = json.loads(path.read_text(encoding="utf-8"))

    assert check_cases(db_session, cases) == {"errors": [], "warnings": []}

    db_session.query(Chunk).filter_by(document_id=ID_A, chunk_index=1).update(
        {"content": "Completely different text after reprocessing."})
    db_session.query(Chunk).filter_by(document_id=ID_A, chunk_index=2).delete()
    db_session.flush()

    assert len(check_cases(db_session, ["oops", {"question": "x", "expected": [{"chunk_index": 1}]}])["errors"]) == 2

    result = check_cases(db_session, cases)
    assert len(result["errors"]) == 1 and "Warranty?" in result["errors"][0]
    assert len(result["warnings"]) == 1 and "E42?" in result["warnings"][0]


# --- CLI -------------------------------------------------------------------

def test_cli_add_and_check(db_session, monkeypatch, tmp_path, capsys):
    from app.evaluation import case_helper
    from app.models.chunk import Chunk

    _seed(db_session)

    @contextlib.contextmanager
    def scope():
        yield db_session, None

    monkeypatch.setattr(case_helper, "_session_scope", scope)
    path = tmp_path / "cases.json"

    assert case_helper.main(["add", str(path), "--question", "E42?", "--doc", "aaaaaaaa-0000-4000-8000-000000000001",
                             "--expect", f"{ID_A}:1", "--tag", "codes"]) == 0
    assert case_helper.main(["check", str(path)]) == 0

    assert case_helper.main(["add", str(path), "--question", "q", "--doc", "aaaaaaaa",
                             "--expect", "aaaaaaaa:1"]) == 2  # ambiguous prefix -> error, no write
    assert len(json.loads(path.read_text(encoding="utf-8"))) == 1

    db_session.query(Chunk).filter_by(document_id=ID_A, chunk_index=1).delete()
    db_session.flush()
    assert case_helper.main(["check", str(path)]) == 1
    assert "missing" in capsys.readouterr().out.lower()
