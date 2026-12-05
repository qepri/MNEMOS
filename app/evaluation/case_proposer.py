"""Propose retrieval-evaluation cases with the LLM (feature 011, T107 follow-up).

Marking by hand which passages answer each question is the slow part of writing
cases. This reads *every* chunk of a document, a window at a time, and asks the
configured LLM which passages answer which of your questions. The expected
chunks therefore never come from the retriever being evaluated: cases built
from retrieval's own hits would measure it against itself.

Only passages the LLM scores 3 ("directly answers") are kept, at most
``--max-expected`` per question, best first. Questions with none are listed as
"no answer found" and not written. If any window fails (after one retry)
nothing is written, since the unread chunks may hold answers. Cases are tagged ``llm`` so a report can
tell them from hand-marked ones; spot-check a few with
``case_helper show`` before trusting a result that hinges on them.

Inside the app container (keep the questions and cases under ``uploads/eval/``,
which is gitignored)::

    python -m app.evaluation.case_proposer uploads/eval/questions.txt --doc 0f4242ee \\
        --out uploads/eval/llm_cases.json
    python -m app.evaluation.retrieval_eval uploads/eval/llm_cases.json \\
        --reranker BAAI/bge-reranker-v2-m3 --reranker Qwen/Qwen3-Reranker-0.6B --reranker none

The questions file has one question per line; leading numbering ("1.", "2)")
and lines starting with ``#`` are ignored. The document's text is sent to the
configured LLM provider, the same one the summary stage already uses.
"""
import argparse
import contextlib
import hashlib
import json
import os
import tempfile
import threading
import logging
import re
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List

from app.evaluation.case_helper import CaseError, add_case, resolve_document

WINDOW = 8
MAX_EXPECTED = 6
MIN_SCORE = 3
WORKERS = 4
ATTEMPTS = 2

log = logging.getLogger(__name__)

SYSTEM = (
    "You label evaluation data for a search engine. You are given numbered passages from one "
    "book and a list of questions. For each question, list the passages that directly answer "
    "it, or contain a substantial part of the answer. Score each listed passage: 3 = directly "
    "answers, 2 = related but does not answer, 1 = mentions the topic. Leave a question out "
    "when no passage answers it. Use only the passage numbers shown. Reply with JSON only."
)

SCHEMA = {
    "name": "passage_labels",
    "schema": {
        "type": "object",
        "properties": {"answers": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "question": {"type": "integer"},
                "passages": {"type": "array", "items": {
                    "type": "object",
                    "properties": {"index": {"type": "integer"}, "score": {"type": "integer"}},
                    "required": ["index", "score"]}},
            },
            "required": ["question", "passages"]}}},
        "required": ["answers"],
    },
}

_NUMBERING = re.compile(r"^\s*\d+\s*[.)]\s*")


def read_questions(path) -> List[str]:
    questions = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        line = _NUMBERING.sub("", line).strip()
        if line:
            questions.append(line)
    return questions


def _prompt(questions: List[str], window: List[tuple]) -> str:
    qs = "\n".join(f"Q{n}: {q}" for n, q in enumerate(questions, start=1))
    ps = "\n".join(f"[{idx}] {' '.join(text.split())}" for idx, text in window)
    return (f"Questions:\n{qs}\n\nPassages:\n{ps}\n\n"
            'Reply as {"answers": [{"question": <Q number>, "passages": [{"index": <passage number>, '
            '"score": 1|2|3}]}]}')


def _parse(raw: str, n_questions: int, valid: set) -> Dict[int, Dict[int, int]]:
    """{question number: {chunk_index: score}}; anything malformed or out of range is dropped."""
    if not raw.strip():
        # A reasoning model can spend the whole max_tokens thinking and return no content
        # (still billed): seen with deepseek-v4-pro on 2026-12-04. Use --model.
        raise ValueError("empty reply (a reasoning model may have used max_tokens thinking; try --model)")
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object in the reply")
    data = json.loads(raw[start:end + 1])
    found: Dict[int, Dict[int, int]] = {}
    for ans in data.get("answers") or []:
        try:
            qn = int(ans["question"])
        except (KeyError, TypeError, ValueError):
            continue
        if not 1 <= qn <= n_questions:
            continue
        for p in ans.get("passages") or []:
            try:
                idx, score = int(p["index"]), int(p["score"])
            except (KeyError, TypeError, ValueError):
                continue
            if idx in valid:
                found.setdefault(qn, {})[idx] = max(score, found.get(qn, {}).get(idx, 0))
    return found


def _label_window(llm, questions, window, model=None):
    valid = {idx for idx, _ in window}
    error = None
    for _ in range(ATTEMPTS):
        try:
            extra = {"model": model} if model else {}
            raw = llm.chat(SYSTEM, [{"role": "user", "content": _prompt(questions, window)}],
                           json_schema=SCHEMA, **extra)
            return _parse(raw or "", len(questions), valid), None
        except Exception as e:  # provider errors and malformed replies alike: retry, then report
            error = e
    return {}, error


class LabelCache:
    """Labels of every window that succeeded, saved after each one (011 debt D2).

    A run that dies (memory, a closed terminal, the provider) resumes from here
    and asks only for the missing windows, so paid calls are not repeated. The
    key covers the prompt, the document, the questions and the window size;
    if any changed, the saved labels answer a different request and are ignored.
    """

    def __init__(self, path, document_id: str, questions: List[str], window: int, model=None):
        self.path = Path(path) if path else None
        # The model is part of the request: labels from two models are never mixed.
        request = [SYSTEM, str(document_id), questions, window] + ([model] if model else [])
        self.key = hashlib.sha256(json.dumps(request)
                                  .encode("utf-8")).hexdigest()
        self.windows: Dict[str, Dict] = {}
        self._lock = threading.Lock()
        if self.path and self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if data.get("key") == self.key:
                    self.windows = data.get("windows") or {}
            except (ValueError, AttributeError):
                log.warning("ignoring unreadable label cache %s", self.path)

    @staticmethod
    def name(w) -> str:
        return f"{w[0][0]}-{w[-1][0]}"

    def get(self, w):
        saved = self.windows.get(self.name(w))
        if saved is None:
            return None
        return {int(q): {int(i): s for i, s in hits.items()} for q, hits in saved.items()}

    def put(self, w, found) -> None:
        if not self.path:
            return
        with self._lock:
            self.windows[self.name(w)] = {str(q): {str(i): s for i, s in h.items()} for q, h in found.items()}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".labels-", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({"key": self.key, "windows": self.windows}, f)
                os.replace(tmp, self.path)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise


def propose(session, llm, document_id: str, questions: List[str], window: int = WINDOW,
            workers: int = WORKERS, max_expected: int = MAX_EXPECTED, progress=None,
            cache_path=None, model=None) -> Dict:
    from app.models.chunk import Chunk

    rows = (session.query(Chunk.chunk_index, Chunk.content)
            .filter(Chunk.document_id == uuid.UUID(str(document_id)))
            .order_by(Chunk.chunk_index).all())
    windows = [[(r.chunk_index, r.content) for r in rows[i:i + window]]
               for i in range(0, len(rows), window)]
    cache = LabelCache(cache_path, document_id, questions, window, model)

    def run(w):
        saved = cache.get(w)
        if saved is not None:
            return w, (saved, None)
        found, error = _label_window(llm, questions, w, model)
        if error is None:
            cache.put(w, found)
        return w, (found, error)

    if workers > 1:
        from flask import current_app

        app = current_app._get_current_object()

        def run_in_app(w):
            with app.app_context():
                return run(w)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(run_in_app, windows))
    else:
        results = [run(w) for w in windows]

    scores: Dict[int, Dict[int, int]] = {}
    failed = []
    for w, (found, error) in results:
        if error is not None:
            failed.append({"chunks": f"{w[0][0]}-{w[-1][0]}", "error": str(error)})
        for qn, hits in found.items():
            scores.setdefault(qn, {}).update(hits)
        if progress:
            progress(w)

    proposals = []
    for n, q in enumerate(questions, start=1):
        strong = sorted(((idx, s) for idx, s in scores.get(n, {}).items() if s >= MIN_SCORE),
                        key=lambda t: (-t[1], t[0]))[:max_expected]
        proposals.append({"question": q, "expected": [{"chunk_index": idx, "score": s}
                                                      for idx, s in sorted(strong)]})
    return {"proposals": proposals, "failed_windows": failed, "windows": len(windows)}


# --- CLI -------------------------------------------------------------------

@contextlib.contextmanager
def _scope():
    from app import create_app
    from app.extensions import db
    from app.services.llm_client import get_llm_client

    app = create_app()
    logging.getLogger().setLevel(logging.WARNING)
    with app.app_context():
        yield db.session, get_llm_client()


def _finish(session, args, doc_id: str, questions: List[str], result: Dict):
    """Write the cases (unless a window failed or --dry-run); return report lines and exit code."""
    lines = ["WARNING chunks %s were not labelled: %s" % (f["chunks"], f["error"])
             for f in result["failed_windows"]]
    if result["failed_windows"] and not args.dry_run:
        # An incomplete scan misses answers in the unread chunks; cases written
        # from it would quietly be wrong, so write none. Rerunning resumes.
        lines.append(f"{len(result['failed_windows'])} of {result['windows']} windows failed; nothing written "
                     f"to {args.out}. Fix the LLM provider and rerun: labelled windows are reused.")
        return lines, 1

    written, unanswered = 0, []
    for p in result["proposals"]:
        if not p["expected"]:
            unanswered.append(p["question"])
            continue
        lines.append(f"{p['question']}\n    -> " + ", ".join(str(e["chunk_index"]) for e in p["expected"]))
        if not args.dry_run:
            add_case(session, args.out, p["question"], [doc_id],
                     [f"{doc_id}:{e['chunk_index']}" for e in p["expected"]], tag=args.tag)
            written += 1
    lines += [f"no answer found: {q}" for q in unanswered]
    action = "dry run, nothing written" if args.dry_run else f"{written} cases appended to {args.out}"
    lines.append(f"{len(questions)} questions, {result['windows']} windows, {action}")
    return lines, 1 if result["failed_windows"] else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("questions", help="Text file, one question per line")
    parser.add_argument("--doc", required=True, help="Document id or prefix")
    parser.add_argument("--out", required=True, help="Cases file to append to")
    parser.add_argument("--tag", default="llm")
    parser.add_argument("--window", type=int, default=WINDOW, help="Chunks per LLM call")
    parser.add_argument("--workers", type=int, default=WORKERS, help="Parallel LLM calls")
    parser.add_argument("--max-expected", type=int, default=MAX_EXPECTED)
    parser.add_argument("--model", help="Model for labelling on the configured connection "
                                        "(e.g. a cheaper one without reasoning); the app's model is unchanged")
    parser.add_argument("--dry-run", action="store_true", help="Print the proposals, write nothing")
    args = parser.parse_args(argv)

    try:
        questions = read_questions(args.questions)
        if not questions:
            raise CaseError(f"{args.questions} has no questions")
        with _scope() as (session, llm):
            doc_id = str(resolve_document(session, args.doc).id)
            done = [0]

            def progress(_w):
                done[0] += 1
                print(f"\rlabelled {done[0]} windows", end="", file=sys.stderr, flush=True)

            result = propose(session, llm, doc_id, questions, window=args.window,
                             workers=args.workers, max_expected=args.max_expected, progress=progress,
                             cache_path=f"{args.out}.labels.json", model=args.model)
            print(file=sys.stderr)
            lines, code = _finish(session, args, doc_id, questions, result)
            # The outcome also goes to a file: stdout is lost with the terminal (011 debt D3).
            report = Path(f"{args.out}.report.txt")
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text("\n".join(lines) + "\n", encoding="utf-8")
            print("\n".join(lines))
            return code
    except CaseError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
