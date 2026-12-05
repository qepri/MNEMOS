"""LLM-proposed evaluation cases (feature 011, T107 follow-up).

The proposer reads every chunk of a document in windows and asks the LLM which
passages answer which question, so the expected chunks never come from the
retriever being evaluated. A fake LLM stands in: it "answers" a question with
every passage in the window that contains the question's keyword.
"""
import json
import re
import uuid

import pytest

from tests.factories import make_document

pytestmark = pytest.mark.service

DOC = uuid.UUID("cccccccc-0000-4000-8000-000000000001")
TEXTS = [f"Filler passage number {i} about nothing in particular." for i in range(20)]
TEXTS[3] = "The pump error E42 means the inlet is clogged."
TEXTS[15] = "To fix E42, flush the inlet with water."
TEXTS[9] = "The warranty lasts two years."
KEYWORDS = {"What does E42 mean?": "E42", "How long is the warranty?": "warranty",
            "Who wrote the preface?": "preface"}


def _seed(session):
    from sqlalchemy import insert
    from app.models.chunk import Chunk

    make_document(session, id=DOC, filename="manual.pdf", original_filename="manual.pdf")
    session.execute(insert(Chunk), [dict(id=uuid.uuid4(), document_id=DOC, content=t, chunk_index=i,
                                         language="english", metadata_={}) for i, t in enumerate(TEXTS)])
    session.flush()


class FakeLLM:
    """Answers from keywords; can fail a set number of times, or answer out of window."""

    def __init__(self, fail_first=0, stray_index=None, score=3):
        self.calls, self.fail_first, self.stray_index, self.score = [], fail_first, stray_index, score

    def chat(self, system, messages, json_schema=None, **kw):
        prompt = messages[-1]["content"]
        self.calls.append(prompt)
        if len(self.calls) <= self.fail_first:
            raise RuntimeError("provider timeout")
        questions = dict(re.findall(r"^Q(\d+): (.+)$", prompt, re.M))
        passages = dict(re.findall(r"^\[(\d+)\] (.+)$", prompt, re.M))
        answers = []
        for qn, q in questions.items():
            hits = [{"index": int(i), "score": self.score} for i, t in passages.items()
                    if KEYWORDS[q].lower() in t.lower()]
            if self.stray_index is not None:
                hits.append({"index": self.stray_index, "score": 3})
            if hits:
                answers.append({"question": int(qn), "passages": hits})
        return "Sure, here you go:\n" + json.dumps({"answers": answers})


QUESTIONS = list(KEYWORDS)


def test_scans_every_chunk_and_finds_answers_far_apart(db_session):
    from app.evaluation.case_proposer import propose

    _seed(db_session)
    llm = FakeLLM()
    result = propose(db_session, llm, str(DOC), QUESTIONS, window=6, workers=1)

    assert len(llm.calls) == 4                       # 20 chunks / 6 per window, rounded up
    seen = sorted(int(i) for c in llm.calls for i in re.findall(r"^\[(\d+)\]", c, re.M))
    assert seen == list(range(20))                   # every chunk read exactly once
    by_q = {r["question"]: r for r in result["proposals"]}
    assert [m["chunk_index"] for m in by_q["What does E42 mean?"]["expected"]] == [3, 15]
    assert [m["chunk_index"] for m in by_q["How long is the warranty?"]["expected"]] == [9]
    assert by_q["Who wrote the preface?"]["expected"] == []
    assert result["failed_windows"] == []


def test_ignores_indexes_outside_the_window_and_weak_scores(db_session):
    from app.evaluation.case_proposer import propose

    _seed(db_session)
    stray = propose(db_session, FakeLLM(stray_index=999), str(DOC), QUESTIONS, window=6, workers=1)
    assert all(m["chunk_index"] != 999 for p in stray["proposals"] for m in p["expected"])

    weak = propose(db_session, FakeLLM(score=2), str(DOC), QUESTIONS, window=6, workers=1)
    assert all(p["expected"] == [] for p in weak["proposals"])


def test_caps_the_expected_chunks_per_question(db_session):
    from app.evaluation.case_proposer import propose

    _seed(db_session)
    result = propose(db_session, FakeLLM(stray_index=0), str(DOC), QUESTIONS, window=6, workers=1,
                     max_expected=1)
    assert all(len(p["expected"]) <= 1 for p in result["proposals"])


def test_a_failing_window_is_retried_then_reported(db_session):
    from app.evaluation.case_proposer import propose

    _seed(db_session)
    retried = propose(db_session, FakeLLM(fail_first=1), str(DOC), QUESTIONS, window=6, workers=1)
    assert retried["failed_windows"] == []

    failed = propose(db_session, FakeLLM(fail_first=99), str(DOC), QUESTIONS, window=6, workers=1)
    assert len(failed["failed_windows"]) == 4
    assert all(p["expected"] == [] for p in failed["proposals"])


def test_read_questions_strips_numbering(tmp_path):
    from app.evaluation.case_proposer import read_questions

    path = tmp_path / "q.txt"
    path.write_text("1. who is X?\n\n 2) what is Y?\n# a comment\nplain question\n", encoding="utf-8")
    assert read_questions(path) == ["who is X?", "what is Y?", "plain question"]


def test_cli_writes_cases_and_lists_unanswered(db_session, monkeypatch, tmp_path, capsys):
    import contextlib

    from app.evaluation import case_proposer
    from app.evaluation.case_helper import check_cases

    _seed(db_session)

    @contextlib.contextmanager
    def scope():
        yield db_session, FakeLLM()

    monkeypatch.setattr(case_proposer, "_scope", scope)
    qfile = tmp_path / "q.txt"
    qfile.write_text("\n".join(QUESTIONS), encoding="utf-8")
    out = tmp_path / "eval" / "cases.json"

    assert case_proposer.main([str(qfile), "--doc", "cccccccc", "--out", str(out), "--dry-run",
                               "--window", "6", "--workers", "1"]) == 0
    assert not out.exists()

    assert case_proposer.main([str(qfile), "--doc", "cccccccc", "--out", str(out),
                               "--window", "6", "--workers", "1"]) == 0
    cases = json.loads(out.read_text(encoding="utf-8"))
    assert [c["question"] for c in cases] == QUESTIONS[:2]
    assert all(c["tag"] == "llm" and c["document_ids"] == [str(DOC)] for c in cases)
    assert check_cases(db_session, cases) == {"errors": [], "warnings": []}
    printed = capsys.readouterr().out
    assert "no answer found" in printed and "Who wrote the preface?" in printed


def test_cli_writes_nothing_when_a_window_fails(db_session, monkeypatch, tmp_path, capsys):
    import contextlib

    from app.evaluation import case_proposer

    _seed(db_session)
    llm = FakeLLM()
    real = llm.chat

    def flaky(system, messages, **kw):  # the window holding chunk 12 always fails
        if "[12] " in messages[-1]["content"]:
            raise RuntimeError("Error code: 402 - Insufficient Balance")
        return real(system, messages, **kw)

    llm.chat = flaky

    @contextlib.contextmanager
    def scope():
        yield db_session, llm

    monkeypatch.setattr(case_proposer, "_scope", scope)
    qfile = tmp_path / "q.txt"
    qfile.write_text("\n".join(QUESTIONS), encoding="utf-8")
    out = tmp_path / "cases.json"

    assert case_proposer.main([str(qfile), "--doc", "cccccccc", "--out", str(out),
                               "--window", "6", "--workers", "1"]) == 1
    assert not out.exists()
    assert "nothing written" in capsys.readouterr().out


# --- resume and report (011 debt D2, D3) -------------------------------------

def _cli(case_proposer, monkeypatch, db_session, llm):
    import contextlib

    @contextlib.contextmanager
    def scope():
        yield db_session, llm

    monkeypatch.setattr(case_proposer, "_scope", scope)


def _failing_on(chunk, llm):
    real = llm.chat

    def chat(system, messages, **kw):
        if f"[{chunk}] " in messages[-1]["content"]:
            raise RuntimeError("Error code: 402 - Insufficient Balance")
        return real(system, messages, **kw)

    llm.chat = chat
    return llm


def test_a_rerun_only_asks_for_the_windows_that_failed(db_session, monkeypatch, tmp_path):
    from app.evaluation import case_proposer

    _seed(db_session)
    qfile = tmp_path / "q.txt"
    qfile.write_text("\n".join(QUESTIONS), encoding="utf-8")
    out = tmp_path / "cases.json"
    args = [str(qfile), "--doc", "cccccccc", "--out", str(out), "--window", "6", "--workers", "1"]

    _cli(case_proposer, monkeypatch, db_session, _failing_on(12, FakeLLM()))
    assert case_proposer.main(args) == 1
    assert not out.exists()
    assert (tmp_path / "cases.json.labels.json").exists()

    second = FakeLLM()
    _cli(case_proposer, monkeypatch, db_session, second)
    assert case_proposer.main(args) == 0
    assert len(second.calls) == 1                     # only the window that failed
    assert "[12] " in second.calls[0]
    cases = json.loads(out.read_text(encoding="utf-8"))
    assert [c["question"] for c in cases] == QUESTIONS[:2]


def test_changed_questions_do_not_reuse_saved_labels(db_session, monkeypatch, tmp_path):
    from app.evaluation import case_proposer

    _seed(db_session)
    qfile = tmp_path / "q.txt"
    out = tmp_path / "cases.json"
    args = [str(qfile), "--doc", "cccccccc", "--out", str(out), "--window", "6", "--workers", "1", "--dry-run"]

    qfile.write_text("\n".join(QUESTIONS), encoding="utf-8")
    _cli(case_proposer, monkeypatch, db_session, FakeLLM())
    assert case_proposer.main(args) == 0

    qfile.write_text("\n".join(QUESTIONS[:2]), encoding="utf-8")
    fresh = FakeLLM()
    _cli(case_proposer, monkeypatch, db_session, fresh)
    assert case_proposer.main(args) == 0
    assert len(fresh.calls) == 4                      # labels were for other questions


def test_the_outcome_is_written_to_a_report_file(db_session, monkeypatch, tmp_path):
    from app.evaluation import case_proposer

    _seed(db_session)
    qfile = tmp_path / "q.txt"
    qfile.write_text("\n".join(QUESTIONS), encoding="utf-8")
    out = tmp_path / "cases.json"
    args = [str(qfile), "--doc", "cccccccc", "--out", str(out), "--window", "6", "--workers", "1"]

    _cli(case_proposer, monkeypatch, db_session, _failing_on(12, FakeLLM()))
    case_proposer.main(args)
    report = (tmp_path / "cases.json.report.txt").read_text(encoding="utf-8")
    assert "402" in report and "nothing written" in report

    _cli(case_proposer, monkeypatch, db_session, FakeLLM())
    case_proposer.main(args)
    report = (tmp_path / "cases.json.report.txt").read_text(encoding="utf-8")
    assert "no answer found: Who wrote the preface?" in report and "2 cases appended" in report


# --- model override and empty replies (011 debt D4) --------------------------

def test_model_override_reaches_the_llm_and_keys_the_cache(db_session, monkeypatch, tmp_path):
    from app.evaluation import case_proposer

    _seed(db_session)
    qfile = tmp_path / "q.txt"
    qfile.write_text("\n".join(QUESTIONS), encoding="utf-8")
    out = tmp_path / "cases.json"
    args = [str(qfile), "--doc", "cccccccc", "--out", str(out), "--window", "6", "--workers", "1", "--dry-run"]

    seen = []
    first = FakeLLM()
    real = first.chat
    first.chat = lambda system, messages, **kw: (seen.append(kw.get("model")), real(system, messages, **kw))[1]
    _cli(case_proposer, monkeypatch, db_session, first)
    assert case_proposer.main(args + ["--model", "cheap-model"]) == 0
    assert seen == ["cheap-model"] * 4

    other = FakeLLM()
    _cli(case_proposer, monkeypatch, db_session, other)
    assert case_proposer.main(args) == 0
    assert len(other.calls) == 4                      # labels from another model are not reused


def test_an_empty_reply_is_reported_as_such(db_session):
    from app.evaluation.case_proposer import propose

    _seed(db_session)
    llm = FakeLLM()
    llm.chat = lambda system, messages, **kw: ""
    result = propose(db_session, llm, str(DOC), QUESTIONS, window=6, workers=1)
    assert len(result["failed_windows"]) == 4
    assert "empty reply" in str(result["failed_windows"][0]["error"])
