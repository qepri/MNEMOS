"""Context assembly for RAG answers.

Retrieved chunks are turned into *passages*: runs of consecutive chunks from
one document, stitched back into continuous text (the inter-chunk overlap the
chunker deliberately repeats is removed) and presented in reading order. Each
passage gets a citation number [n], and each returned source carries the same
number, so an answer's citations map one-to-one to what the UI shows.

Ranking is preserved separately from presentation: `build_passages` returns
passages ordered by retrieval rank (what the budget fit trims from the tail),
while `render_context` prints them grouped by document in reading order.
"""

import logging
from dataclasses import dataclass, field
from typing import List, Optional, Union

from app.models.chunk import Chunk
from app.models.document import Document
from app.models.section import DocumentSection

logger = logging.getLogger(__name__)


def _format_time(seconds: float) -> str:
    """Convert seconds to MM:SS or HH:MM:SS."""
    if seconds is None: return ""
    hours, remainder = divmod(int(seconds), 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _is_diagram(chunk: Chunk) -> bool:
    return bool(chunk.metadata_) and chunk.metadata_.get("chunk_type") == "diagram"


@dataclass
class Passage:
    document: Optional[Document]
    kind: str                                   # chunk | context | graph_node | graph_chunk
    rank: int                                   # retrieval priority, lower is better
    chunks: List[Chunk] = field(default_factory=list)
    section: Optional[DocumentSection] = None   # graph_node passages only

    @property
    def first(self) -> Optional[Chunk]:
        return self.chunks[0] if self.chunks else None

    def location(self) -> str:
        if self.section is not None:
            return f"Graph Cluster: {self.section.title}"
        first, last = self.chunks[0], self.chunks[-1]
        if first.start_time is not None:
            return f"{_format_time(first.start_time)}–{_format_time(last.end_time or last.start_time)}"
        pages = sorted({c.page_number for c in self.chunks if c.page_number})
        if not pages:
            return ""
        return f"p. {pages[0]}" if len(pages) == 1 else f"pp. {pages[0]}–{pages[-1]}"

    def section_title(self) -> Optional[str]:
        if self.document is None or not self.chunks or not self.chunks[0].page_number:
            return None
        page = self.chunks[0].page_number
        for sec in self.document.sections or []:
            if sec.start_page and sec.end_page and sec.start_page <= page <= sec.end_page:
                return sec.title
        return None

    def text(self, overlap: int) -> str:
        if self.section is not None:
            return self.section.content or ""
        from app.services.chunker import ChunkerService

        merged = self.chunks[0].content
        for prev, cur in zip(self.chunks, self.chunks[1:]):
            part = ChunkerService.strip_overlap(prev.content, cur.content, overlap=overlap)
            # No overlap found means the chunker split at a page boundary
            # (chunks never span pages): keep the two apart.
            merged += part if part != cur.content else "\n" + cur.content
        return merged

    def score(self) -> Optional[float]:
        scores = [c._score for c in self.chunks
                  if getattr(c, "_score", None) is not None and not getattr(c, "_is_context_neighbor", False)]
        return max(scores) if scores else None


def build_passages(chunks: List[Chunk], graph_results: List[Union[DocumentSection, Chunk]] = ()) -> List[Passage]:
    """Group retrieved chunks into passages, ordered by retrieval rank.

    `chunks` is in rank order (primary hits first, then context neighbors). A
    passage's rank is the best rank of a primary chunk in it; a passage made
    only of neighbors ranks after every primary passage.
    """
    position = {}
    for pos, c in enumerate(chunks):
        position.setdefault(c.id, pos)

    by_doc = {}
    for c in chunks:
        if c.id in by_doc.setdefault(c.document_id, {}):
            continue
        by_doc[c.document_id][c.id] = c

    passages: List[Passage] = []
    for doc_chunks in by_doc.values():
        ordered = sorted(doc_chunks.values(), key=lambda c: c.chunk_index)
        runs, run = [], [ordered[0]]
        for prev, cur in zip(ordered, ordered[1:]):
            contiguous = cur.chunk_index == prev.chunk_index + 1
            if contiguous and not _is_diagram(prev) and not _is_diagram(cur):
                run.append(cur)
            else:
                runs.append(run)
                run = [cur]
        runs.append(run)

        for run in runs:
            primary = [position[c.id] for c in run if not getattr(c, "_is_context_neighbor", False)]
            rank = min(primary) if primary else len(chunks) + min(position[c.id] for c in run)
            passages.append(Passage(
                document=run[0].document,
                kind="chunk" if primary else "context",
                rank=rank,
                chunks=run,
            ))

    passages.sort(key=lambda p: p.rank)

    # Graph-RAG results (feature 010 leaves graph retrieval as is): rendered as
    # their own passages after the retrieved ones.
    seen = {c.id for c in chunks}
    base = 2 * len(chunks) + 1
    for i, item in enumerate(graph_results or []):
        if not item.document_id:
            continue
        if isinstance(item, DocumentSection):
            passages.append(Passage(document=item.document, kind="graph_node", rank=base + i,
                                    section=item))
        elif item.id not in seen:
            seen.add(item.id)
            passages.append(Passage(document=item.document, kind="graph_chunk", rank=base + i,
                                    chunks=[item]))
    return passages


def _document_header(doc: Optional[Document]) -> List[str]:
    name = doc.original_filename if doc else "Unknown Document"
    lines = [f"=== Document: {name} ==="]
    meta = []
    if doc is not None:
        if doc.metadata_:
            if 'author' in doc.metadata_: meta.append(f"Author: {doc.metadata_['author']}")
            if 'language' in doc.metadata_: meta.append(f"Lang: {doc.metadata_['language']}")
        if doc.summary:
            # Truncate summary to avoid token bloat
            meta.append(f"Summary: {doc.summary.replace(chr(10), ' ')[:300]}...")
    if meta:
        lines.append(" | ".join(meta))
    return lines


def _source(passage: Passage, number: int, text: str) -> dict:
    doc = passage.document
    first = passage.first
    primary = [c for c in passage.chunks if not getattr(c, "_is_context_neighbor", False)]
    anchor = primary[0] if primary else first
    if passage.section is not None:
        text = text[:200] + "..."
    return {
        "citation": number,
        "document": doc.original_filename if doc else "Unknown Document",
        "document_id": str(doc.id) if doc else None,
        "file_type": doc.file_type if doc else None,
        "youtube_url": getattr(doc, "youtube_url", None) if doc else None,
        "chunk_id": str(anchor.id) if anchor else None,
        "chunk_ids": [str(c.id) for c in passage.chunks],
        "location": passage.location(),
        "page_number": first.page_number if first else None,
        "start_time": first.start_time if first else None,
        "end_time": passage.chunks[-1].end_time if first else None,
        "text": text,
        "type": passage.kind,
        "score": passage.score(),
        "metadata": doc.metadata_ if doc else None,
    }


def render_context(passages: List[Passage], overlap: int = 0):
    """Print passages grouped by document (documents in rank order, passages in
    reading order), numbering citations in print order.

    Returns (context_string, sources) - one source per passage, carrying the
    same [n] the model sees.
    """
    docs = {}
    for p in sorted(passages, key=lambda p: p.rank):
        key = str(p.document.id) if p.document is not None else "unknown"
        docs.setdefault(key, []).append(p)

    lines, sources = [], []
    number = 0
    for group in docs.values():
        lines.extend(_document_header(group[0].document))
        lines.append("")

        def reading_order(p):
            return (p.section is not None, p.first.chunk_index if p.first else 0)

        for p in sorted(group, key=reading_order):
            number += 1
            text = p.text(overlap)
            label = [f"[{number}]"]
            loc = p.location()
            if loc:
                label.append(loc)
            title = p.section_title()
            if title:
                label.append(f"Chapter: {title}")
            if p.kind.startswith("graph"):
                label.append("(Graph Linked)")
            lines.append(" · ".join(label))
            lines.append(text)
            lines.append("")
            sources.append(_source(p, number, text))
        lines.append("")

    return "\n".join(lines).strip(), sources


def build_hierarchical_context(db, chunks: List[Chunk], graph_results: List[Union[DocumentSection, Chunk]], overlap: int = None):
    """Back-compat entry point: passages from chunks + graph results, rendered.
    Returns (formatted_context_string, sources_list)."""
    if overlap is None:
        from app.services.chunker import ChunkerService
        _, overlap = ChunkerService._get_chunk_settings()
    return render_context(build_passages(chunks, graph_results), overlap)
