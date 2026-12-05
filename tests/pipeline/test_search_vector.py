"""Regression guard for the historical bug where chunks.search_vector was
always NULL (or always indexed as English regardless of the row's actual
language): the update_chunk_search_vector trigger must use the language
stored on the row, and that language must be spelled the same way at
index-time (app/tasks/pipeline.py's PG_LANG_MAP) and query-time
(RAGService._detect_query_language) - both map to full config names like
'english'/'spanish', never raw ISO codes (CLAUDE.md Database section).
"""
import pytest

from tests.factories import make_chunk, make_document

pytestmark = pytest.mark.pipeline


@pytest.fixture(autouse=True)
def cleanup_tables(committing_db):
    committing_db.info["truncate"] = {"chunks", "documents", "user_preferences"}
    yield


def test_trigger_populates_search_vector_for_english(committing_db):
    from app.models.chunk import Chunk
    from sqlalchemy import func

    doc = make_document(committing_db, language="english")
    chunk = make_chunk(committing_db, doc, content="The quick brown fox.", language="english", chunk_index=0)
    committing_db.commit()

    english_hit = committing_db.query(Chunk).filter(
        Chunk.id == chunk.id,
        Chunk.search_vector.op("@@")(func.plainto_tsquery("english", "quick fox")),
    ).first()

    assert english_hit is not None


def test_trigger_populates_search_vector_for_spanish(committing_db):
    from app.models.chunk import Chunk
    from sqlalchemy import func

    doc = make_document(committing_db, language="spanish")
    chunk = make_chunk(committing_db, doc, content="El rápido zorro marrón.", language="spanish", chunk_index=0)
    committing_db.commit()

    spanish_hit = committing_db.query(Chunk).filter(
        Chunk.id == chunk.id,
        Chunk.search_vector.op("@@")(func.plainto_tsquery("spanish", "zorro rápido")),
    ).first()

    assert spanish_hit is not None


@pytest.mark.parametrize("language,content,query", [
    ("english", "The runners were running quickly.", "running"),
    ("spanish", "Los corredores estaban corriendo.", "corriendo"),
    ("simple", "running shoes wholesale", "running"),
])
def test_keyword_search_matches_with_the_rows_own_config(committing_db, monkeypatch, language, content, query):
    """Since feature 010 the query is parsed with chunk_ts_config() of each
    document in scope - the same function the trigger indexes with - so
    index-time and query-time configs cannot drift apart. ('simple' used to be
    queried as 'english' and never matched.)
    """
    from sqlalchemy.orm import selectinload
    from app.models.chunk import Chunk
    from app.models.document import Document
    from app.services.rag import RAGService

    monkeypatch.setattr(RAGService, "__init__", lambda self, db: setattr(self, "db", db))
    doc = make_document(committing_db, language=language)
    chunk = make_chunk(committing_db, doc, content=content, language=language, chunk_index=0)
    committing_db.commit()

    rag = RAGService(committing_db)
    eager = selectinload(Chunk.document).selectinload(Document.sections)
    hits = rag._keyword_candidates(query, [doc.id], 10, eager)

    assert [c.id for c in hits] == [chunk.id]
