"""Library-level embedding model record and the pre-re-embed vector snapshot.

Schema: migrations/versions/a008_embedding_model_record.py.
Behaviour: app/services/embedding_record.py (guard) and app/tasks/reembed.py
(snapshot and rollback). See specs/011-qwen3-retrieval-models/contracts/embedding-switch.md.
"""
from pgvector.sqlalchemy import Vector
from sqlalchemy import CheckConstraint, Column, DateTime, Integer, SmallInteger, Text, func
from sqlalchemy.dialects.postgresql import UUID

from app.extensions import db


class LibraryEmbeddingModel(db.Model):
    """The one row (id = 1) naming the model that produced the stored vectors."""
    __tablename__ = 'library_embedding_model'
    __table_args__ = (
        CheckConstraint('id = 1', name='ck_library_embedding_model_singleton'),
        CheckConstraint("set_by IN ('migration', 'ingest', 'reembed', 'rollback', 'adopt')",
                        name='ck_library_embedding_model_set_by'),
    )

    id = Column(SmallInteger, primary_key=True, default=1)
    model = Column(Text, nullable=False)
    dimension = Column(Integer, nullable=False)
    set_by = Column(Text, nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(),
                        onupdate=func.now())


class EmbeddingSnapshotMeta(db.Model):
    """What the snapshot holds: the record and counts just before the last re-embed."""
    __tablename__ = 'embedding_snapshot_meta'
    __table_args__ = (
        CheckConstraint('id = 1', name='ck_embedding_snapshot_meta_singleton'),
        CheckConstraint("run_state IN ('running', 'done', 'restored')",
                        name='ck_embedding_snapshot_meta_run_state'),
    )

    id = Column(SmallInteger, primary_key=True, default=1)
    model = Column(Text, nullable=False)
    dimension = Column(Integer, nullable=False)
    chunk_count = Column(Integer, nullable=False)
    concept_count = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    # running (re-embed unfinished: vectors may be mixed) | done | restored
    run_state = Column(Text, nullable=False, server_default='running')


class EmbeddingSnapshot(db.Model):
    """One saved vector. `embedding` is untyped, so any dimension fits."""
    __tablename__ = 'embedding_snapshot'
    __table_args__ = (CheckConstraint("kind IN ('chunk', 'concept')", name='ck_embedding_snapshot_kind'),)

    kind = Column(Text, primary_key=True)
    row_id = Column(UUID(as_uuid=True), primary_key=True)
    embedding = Column(Vector(), nullable=False)
