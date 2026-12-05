"""Passage assembly and numbered citations (feature 010, US4)."""
import pytest

from tests.factories import make_chunk, make_document

pytestmark = pytest.mark.service

OVERLAP = "shared overlap sentence of the two chunks."  # > 20 chars, as the chunker repeats


def _neighbor(chunk):
    chunk._is_context_neighbor = True
    return chunk


def test_adjacent_chunks_merge_once_in_reading_order(db_session):
    from app.services.rag_context import build_passages, render_context

    doc = make_document(db_session, original_filename="book.pdf")
    c4 = make_chunk(db_session, doc, content=f"Chunk four begins. {OVERLAP}", chunk_index=4, page_number=7)
    c5 = make_chunk(db_session, doc, content=f"{OVERLAP} Chunk five continues.", chunk_index=5, page_number=7)
    c6 = make_chunk(db_session, doc, content="Chunk six on the next page.", chunk_index=6, page_number=8)

    # Rank order: c5 is the hit, its neighbours follow.
    context, sources = render_context(build_passages([c5, _neighbor(c4), _neighbor(c6)]), overlap=100)

    assert context.count(OVERLAP) == 1
    assert context.index("Chunk four") < context.index("Chunk five") < context.index("Chunk six")
    # Page boundary (no overlap found) keeps a line break instead of gluing words.
    assert "Chunk five continues.\nChunk six" in context
    assert len(sources) == 1
    src = sources[0]
    assert src["citation"] == 1 and src["location"] == "pp. 7–8"
    assert src["chunk_id"] == str(c5.id)
    assert src["chunk_ids"] == [str(c4.id), str(c5.id), str(c6.id)]
    assert src["type"] == "chunk" and src["page_number"] == 7


def test_citations_follow_print_order_and_map_to_sources(db_session):
    from app.services.rag_context import build_passages, render_context

    doc_a = make_document(db_session, original_filename="a.pdf")
    doc_b = make_document(db_session, original_filename="b.pdf")
    a9 = make_chunk(db_session, doc_a, content="A nine.", chunk_index=9)
    b0 = make_chunk(db_session, doc_b, content="B zero.", chunk_index=0)
    a1 = make_chunk(db_session, doc_a, content="A one.", chunk_index=1)

    context, sources = render_context(build_passages([a9, b0, a1]), overlap=100)

    # Doc A first (it holds the best hit), its passages in reading order.
    assert context.index("[1]") < context.index("A one.") < context.index("[2]") < context.index("A nine.")
    assert context.index("=== Document: b.pdf ===") < context.index("[3]") < context.index("B zero.")
    assert [(s["citation"], s["text"]) for s in sources] == [(1, "A one."), (2, "A nine."), (3, "B zero.")]


def test_neighbor_only_passage_is_typed_context(db_session):
    from app.services.rag_context import build_passages, render_context

    doc = make_document(db_session)
    diagram = make_chunk(db_session, doc, content="[Diagram on page 2] A flow chart.", chunk_index=3,
                         metadata_={"chunk_type": "diagram"})
    after = make_chunk(db_session, doc, content="Text after the diagram.", chunk_index=4)

    passages = build_passages([diagram, _neighbor(after)])
    _, sources = render_context(passages, overlap=100)

    assert [s["type"] for s in sources] == ["chunk", "context"]
    assert passages[0].rank < passages[1].rank


def test_media_passages_use_timestamps(db_session):
    from app.services.rag_context import build_passages, render_context

    doc = make_document(db_session, original_filename="talk.mp3", file_type="audio")
    c = make_chunk(db_session, doc, content="Spoken words.", chunk_index=0, start_time=65.0, end_time=130.0)

    context, sources = render_context(build_passages([c]), overlap=100)

    assert sources[0]["location"] == "1:05–2:10"
    assert sources[0]["start_time"] == 65.0
    assert "[1] · 1:05–2:10" in context


def test_scores_come_from_primary_chunks_only(db_session):
    from app.services.rag_context import build_passages, render_context

    doc = make_document(db_session)
    hit = make_chunk(db_session, doc, content="Hit.", chunk_index=0)
    nb = make_chunk(db_session, doc, content="Neighbour.", chunk_index=1)
    hit._score = 0.42
    nb._score = 0.99
    _, sources = render_context(build_passages([hit, _neighbor(nb)]), overlap=100)

    assert sources[0]["score"] == pytest.approx(0.42)


def test_empty_input_renders_nothing():
    from app.services.rag_context import build_passages, render_context

    assert render_context(build_passages([]), overlap=100) == ("", [])
