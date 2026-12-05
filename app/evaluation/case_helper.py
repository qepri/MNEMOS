"""Author retrieval-evaluation cases for your own library (feature 011, US3).

`retrieval_eval` needs cases - a question, the documents it is scoped to, and
the chunk(s) that answer it - but writing them by hand means reading raw
database rows. This helper finds the passages for you and writes the cases
file in the harness format. It only reads the library; the one thing it
writes is the cases file.

Inside the app container (``uploads/`` is bind-mounted to ``data/uploads/``
on the host and gitignored, so the file persists and stays private)::

    python -m app.evaluation.case_helper docs --match manual
    python -m app.evaluation.case_helper find "what does error E42 mean" --doc 3f2a9c1b --grep E42
    python -m app.evaluation.case_helper show 3f2a9c1b 17
    python -m app.evaluation.case_helper add uploads/eval/cases.json \\
        --question "what does error E42 mean" --doc 3f2a9c1b --expect 3f2a9c1b:17 --tag error_codes
    python -m app.evaluation.case_helper check uploads/eval/cases.json
    python -m app.evaluation.retrieval_eval uploads/eval/cases.json --k 10

`find` lists retrieval's top hits in fused order (``R<rank>``; ``--rerank``
uses the configured reranker instead) *and* plain text
matches for ``--grep`` (``G``). Pick the passage that actually answers the
question, not just the top hit: cases built only from what the retriever
already returns would measure it against itself.

Document references are a full UUID or a unique prefix of at least 8
characters; saved files always hold full UUIDs.
"""
import argparse
import contextlib
import json
import logging
import os
import re
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Dict, List, Optional

MIN_PREFIX = 8
GREP_LIMIT = 50
_PREFIX_RE = re.compile(r"^[0-9a-f-]+$")
SNIPPET = 80
FIND_SNIPPET = 160


class CaseError(ValueError):
    """Invalid input for the helper; the message is meant for the user."""


# --- library lookups -------------------------------------------------------

def resolve_document(session, ref: str):
    from sqlalchemy import String, cast
    from app.models.document import Document

    ref = (ref or "").strip().lower()
    try:
        full = uuid.UUID(ref)
    except ValueError:
        full = None  # not a full UUID: treat as a prefix
    if full is not None:
        doc = session.get(Document, full)
        if doc is None:
            raise CaseError(f"no document with id {ref}")
        return doc
    if len(ref) < MIN_PREFIX or not _PREFIX_RE.match(ref):
        raise CaseError(f"document reference '{ref}' must be a UUID or at least {MIN_PREFIX} hex characters of one")
    matches = (session.query(Document)
               .filter(cast(Document.id, String).startswith(ref, autoescape=True))
               .order_by(Document.original_filename).all())
    if not matches:
        raise CaseError(f"no document id starts with '{ref}'")
    if len(matches) > 1:
        listed = ", ".join(f"{d.id} ({d.original_filename or d.filename})" for d in matches)
        raise CaseError(f"'{ref}' matches {len(matches)} documents: {listed}")
    return matches[0]


def list_documents(session, match: Optional[str] = None) -> List[Dict]:
    from sqlalchemy import func, or_
    from app.models.chunk import Chunk
    from app.models.document import Document

    q = (session.query(Document, func.count(Chunk.id))
         .outerjoin(Chunk, Chunk.document_id == Document.id)
         .filter(Document.status == "completed")
         .group_by(Document.id)
         .order_by(Document.original_filename))
    if match:
        like = f"%{match}%"
        q = q.filter(or_(Document.original_filename.ilike(like), Document.filename.ilike(like)))
    return [{"id": str(d.id), "filename": d.original_filename or d.filename,
             "language": d.language, "chunks": n} for d, n in q.all()]


def _snippet(text: str, n: int) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= n else flat[: n - 1] + "…"


def find_candidates(rag, session, question: str, document_ids: List[str], k: int = 8,
                    grep: Optional[str] = None) -> List[Dict]:
    """Retrieval hits (source R<rank>) plus text matches (G), merged, scoped.

    Retrieval uses whatever reranker is configured at call time; the CLI turns
    reranking off by default so the candidates do not favour one of the
    rerankers the cases will later compare."""
    from app.models.chunk import Chunk

    found: Dict[tuple, Dict] = {}

    def _row(chunk, source):
        return {"document_id": str(chunk.document_id), "chunk_index": chunk.chunk_index,
                "page": chunk.page_number, "source": source,
                "snippet": _snippet(chunk.content, FIND_SNIPPET)}

    results = rag.search_similar_chunks(question, document_ids=document_ids, top_k=k)
    primary = [c for c in results if not getattr(c, "_is_context_neighbor", False)][:k]
    for rank, chunk in enumerate(primary, start=1):
        found.setdefault((str(chunk.document_id), chunk.chunk_index), _row(chunk, f"R{rank}"))

    if grep:
        matches = (session.query(Chunk)
                   .filter(Chunk.document_id.in_([uuid.UUID(d) for d in document_ids]))
                   .filter(Chunk.content.icontains(grep, autoescape=True))
                   .order_by(Chunk.document_id, Chunk.chunk_index)
                   .limit(GREP_LIMIT).all())
        for chunk in matches:
            key = (str(chunk.document_id), chunk.chunk_index)
            if key in found:
                if not found[key]["source"].endswith("+G"):
                    found[key]["source"] += "+G"
            else:
                found[key] = _row(chunk, "G")
    return list(found.values())


def chunk_with_context(session, document_id: str, chunk_index: int, context: int = 1) -> List[Dict]:
    from app.models.chunk import Chunk

    rows = (session.query(Chunk)
            .filter(Chunk.document_id == uuid.UUID(str(document_id)))
            .filter(Chunk.chunk_index.between(chunk_index - context, chunk_index + context))
            .order_by(Chunk.chunk_index).all())
    if not any(c.chunk_index == chunk_index for c in rows):
        raise CaseError(f"document {document_id} has no chunk {chunk_index}")
    return [{"chunk_index": c.chunk_index, "page": c.page_number, "content": c.content,
             "is_target": c.chunk_index == chunk_index} for c in rows]


def _get_chunk(session, document_id, chunk_index):
    from app.models.chunk import Chunk

    return (session.query(Chunk)
            .filter(Chunk.document_id == uuid.UUID(str(document_id)))
            .filter(Chunk.chunk_index == int(chunk_index)).first())


# --- cases file ------------------------------------------------------------

def _load_cases(path: Path) -> List[Dict]:
    if not path.exists():
        return []
    try:
        with open(path, encoding="utf-8") as f:
            cases = json.load(f)
    except ValueError as e:  # JSONDecodeError, including an empty file
        raise CaseError(f"{path} is not valid JSON: {e}") from None
    if not isinstance(cases, list):
        raise CaseError(f"{path} is not a JSON list of cases")
    return cases


def _write_atomic(path: Path, cases: List[Dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".cases-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cases, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def add_case(session, path, question: str, doc_refs: List[str], expect_refs: List[str],
             tag: str = "") -> Dict:
    """Validate and append one case; nothing is written if any part is invalid."""
    question = (question or "").strip()
    if not question:
        raise CaseError("the question is empty")
    if not doc_refs:
        raise CaseError("give at least one --doc")
    if not expect_refs:
        raise CaseError("give at least one --expect DOC:CHUNK_INDEX")

    scoped = []
    for ref in doc_refs:
        doc_id = str(resolve_document(session, ref).id)
        if doc_id not in scoped:
            scoped.append(doc_id)

    expected = []
    for ref in expect_refs:
        doc_ref, sep, idx = ref.rpartition(":")
        if not sep or not doc_ref or not re.fullmatch(r"[0-9]+", idx.strip()):
            raise CaseError(f"--expect '{ref}' must look like DOC:CHUNK_INDEX")
        doc_id = str(resolve_document(session, doc_ref).id)
        if doc_id not in scoped:
            raise CaseError(f"--expect '{ref}' is not in the scoped documents (--doc)")
        chunk = _get_chunk(session, doc_id, int(idx))
        if chunk is None:
            raise CaseError(f"document {doc_id} has no chunk {idx}")
        expected.append({"document_id": doc_id, "chunk_index": chunk.chunk_index,
                         "snippet": " ".join(chunk.content.split())[:SNIPPET]})

    case = {"question": question, "document_ids": scoped, "expected": expected}
    if tag:
        case["tag"] = tag

    path = Path(path)
    cases = _load_cases(path)
    cases.append(case)
    _write_atomic(path, cases)
    return case


def check_cases(session, cases: List[Dict]) -> Dict[str, List[str]]:
    """Errors: expected chunk gone. Warnings: its text changed (reprocessed)."""
    errors, warnings = [], []
    for n, case in enumerate(cases, start=1):
        if not isinstance(case, dict):
            errors.append(f"case {n}: not an object")
            continue
        label = f"case {n} ({case.get('question', '')!r})"
        for e in case.get("expected") or []:
            try:
                where = f"{e['document_id']}:{e['chunk_index']}"
                chunk = _get_chunk(session, e["document_id"], e["chunk_index"])
            except (KeyError, TypeError, ValueError):
                errors.append(f"{label}: malformed expected entry {e!r}")
                continue
            if chunk is None:
                errors.append(f"{label}: chunk {where} is missing")
            elif e.get("snippet") and not " ".join(chunk.content.split()).startswith(e["snippet"]):
                warnings.append(f"{label}: chunk {where} text changed since the case was written")
    return {"errors": errors, "warnings": warnings}


# --- CLI -------------------------------------------------------------------

@contextlib.contextmanager
def _session_scope():
    from app import create_app
    from app.extensions import db
    from app.services.rag import RAGService

    app = create_app()
    # The app logs JSON INFO lines to stdout; keep the listing readable.
    logging.getLogger().setLevel(logging.WARNING)
    with app.app_context():
        yield db.session, RAGService(db.session)


def _cmd_docs(session, rag, args):
    for d in list_documents(session, args.match):
        print(f"{d['id'][:MIN_PREFIX]}  {d['chunks']:>5} chunks  {d['language'] or '':<10} {d['filename']}")
    return 0


def _cmd_find(session, rag, args):
    from config.settings import settings
    from app.services import reranker

    doc_ids = [str(resolve_document(session, r).id) for r in args.doc]
    saved = settings.RERANKER_ENABLED
    if not args.rerank:
        settings.RERANKER_ENABLED = "false"
    try:
        rows = find_candidates(rag, session, args.question, doc_ids, k=args.k, grep=args.grep)
        ranking = reranker.active_model()
    finally:
        settings.RERANKER_ENABLED = saved
    shown = "none (fused order)" if ranking == "none" else ranking
    print(f"retrieval: {settings.EMBEDDING_MODEL}, reranker {shown}")
    if not rows:
        print("no candidates - try --grep with a word the answer must contain")
        return 0
    for r in rows:
        page = f"p{r['page']}" if r["page"] is not None else "  "
        print(f"{r['document_id'][:MIN_PREFIX]}:{r['chunk_index']:<5} {page:>5} {r['source']:<7} {r['snippet']}")
    if sum(r["source"].endswith("G") for r in rows) >= GREP_LIMIT:
        print(f"(grep listed only the first {GREP_LIMIT} matches - use a more specific --grep)")
    print("\nconfirm with: show DOC CHUNK_INDEX   save with: add CASES --question ... --doc ... --expect DOC:CHUNK_INDEX")
    return 0


def _cmd_show(session, rag, args):
    doc = resolve_document(session, args.doc)
    for r in chunk_with_context(session, str(doc.id), args.chunk_index, context=args.context):
        marker = ">>" if r["is_target"] else "  "
        page = f" (page {r['page']})" if r["page"] is not None else ""
        print(f"{marker} chunk {r['chunk_index']}{page}\n{r['content']}\n")
    return 0


def _cmd_add(session, rag, args):
    case = add_case(session, args.cases, args.question, args.doc, args.expect, tag=args.tag or "")
    total = len(_load_cases(Path(args.cases)))
    print(f"added case {total} to {args.cases}: {case['question']!r} -> "
          + ", ".join(f"{e['document_id'][:MIN_PREFIX]}:{e['chunk_index']}" for e in case["expected"]))
    return 0


def _cmd_check(session, rag, args):
    cases = _load_cases(Path(args.cases))
    result = check_cases(session, cases)
    for w in result["warnings"]:
        print(f"WARNING {w}")
    for e in result["errors"]:
        print(f"MISSING {e}")
    print(f"{len(cases)} cases, {len(result['errors'])} missing, {len(result['warnings'])} changed")
    return 1 if result["errors"] else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("docs", help="List documents with their short ids")
    p.add_argument("--match", help="Only filenames containing this text")
    p.set_defaults(fn=_cmd_docs)

    p = sub.add_parser("find", help="Candidate passages for a question")
    p.add_argument("question")
    p.add_argument("--doc", action="append", required=True, help="Document id or prefix (repeatable)")
    p.add_argument("--k", type=int, default=8)
    p.add_argument("--grep", help="Also list chunks containing this text")
    p.add_argument("--rerank", action="store_true",
                   help="Rank with the configured reranker (default: fused order, so cases do not favour one reranker)")
    p.set_defaults(fn=_cmd_find)

    p = sub.add_parser("show", help="Show a chunk with its neighbours")
    p.add_argument("doc")
    p.add_argument("chunk_index", type=int)
    p.add_argument("--context", type=int, default=1)
    p.set_defaults(fn=_cmd_show)

    p = sub.add_parser("add", help="Append a case to a cases file")
    p.add_argument("cases")
    p.add_argument("--question", required=True)
    p.add_argument("--doc", action="append", required=True)
    p.add_argument("--expect", action="append", required=True, metavar="DOC:CHUNK_INDEX")
    p.add_argument("--tag")
    p.set_defaults(fn=_cmd_add)

    p = sub.add_parser("check", help="Verify every expected chunk still exists")
    p.add_argument("cases")
    p.set_defaults(fn=_cmd_check)

    args = parser.parse_args(argv)
    try:
        with _session_scope() as (session, rag):
            return args.fn(session, rag, args)
    except CaseError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
