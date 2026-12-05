"""library-level embedding model record, plus the pre-re-embed vector snapshot

Feature 011, US2 (contracts/embedding-switch.md, section 1).

- library_embedding_model: one row (id = 1) naming the model and dimension
  that produced the stored vectors. The guard in app/services/embedding_record.py
  compares it with the configured model, so no search mixes vector spaces.
- embedding_snapshot_meta / embedding_snapshot: the state just before the last
  re-embed, used by `flask reembed-rollback` to restore the vectors exactly.
  meta.run_state says whether that re-embed finished: a `running` snapshot
  is never overwritten (a retry reuses it), since the live vectors may already
  be half rewritten.
  The snapshot column is an untyped `vector`, so it keeps the old dimension
  even if the re-embed resized chunks.embedding.

Backfill: an existing library (any embedded chunk) gets a record naming
settings.EMBEDDING_MODEL, and the dimension read from the chunks.embedding
column itself. Migrations run in the app container (RUN_MIGRATIONS=true on that
service only), whose settings are the model ingest has been using. The values
are printed, and a dimension that disagrees with the settings is warned about:
it means the configured settings are wrong for this library (research R-10).
An empty library gets no record; the first ingest writes it.

Additive and safe on a live database: three new tables, no existing row
changes.

downgrade() DROPS the three tables, destroying the snapshot: once downgraded,
`flask reembed-rollback` has nothing to restore. Stored vectors are untouched,
and documents.embedding_model_used, which stays informational, is not involved.

Revision ID: a008_embedding_model_record
Revises: a007_file_type_text
Create Date: 2026-11-25

"""
from alembic import op
import sqlalchemy as sa
from pgvector.sqlalchemy import Vector

revision = 'a008_embedding_model_record'
down_revision = 'a007_file_type_text'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'library_embedding_model',
        sa.Column('id', sa.SmallInteger(), primary_key=True),
        sa.Column('model', sa.Text(), nullable=False),
        sa.Column('dimension', sa.Integer(), nullable=False),
        sa.Column('set_by', sa.Text(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint('id = 1', name='ck_library_embedding_model_singleton'),
        sa.CheckConstraint("set_by IN ('migration', 'ingest', 'reembed', 'rollback', 'adopt')",
                           name='ck_library_embedding_model_set_by'),
    )
    op.create_table(
        'embedding_snapshot_meta',
        sa.Column('id', sa.SmallInteger(), primary_key=True),
        sa.Column('model', sa.Text(), nullable=False),
        sa.Column('dimension', sa.Integer(), nullable=False),
        sa.Column('chunk_count', sa.Integer(), nullable=False),
        sa.Column('concept_count', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        # running: a re-embed started from this snapshot and has not finished, so
        # the live vectors may be a mix of two models (guard state `partial`);
        # done: it finished; restored: a rollback put the snapshot back.
        sa.Column('run_state', sa.Text(), nullable=False, server_default='running'),
        sa.CheckConstraint('id = 1', name='ck_embedding_snapshot_meta_singleton'),
        sa.CheckConstraint("run_state IN ('running', 'done', 'restored')",
                           name='ck_embedding_snapshot_meta_run_state'),
    )
    op.create_table(
        'embedding_snapshot',
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column('row_id', sa.UUID(), nullable=False),
        sa.Column('embedding', Vector(), nullable=False),  # untyped: any dimension
        sa.PrimaryKeyConstraint('kind', 'row_id'),
        sa.CheckConstraint("kind IN ('chunk', 'concept')", name='ck_embedding_snapshot_kind'),
    )

    bind = op.get_bind()
    # Chunks or concepts, as the guard counts them (a record-less library with
    # only concept vectors would otherwise read `unrecorded` and defer all ingest).
    has_vectors = bind.execute(sa.text(
        "SELECT EXISTS (SELECT 1 FROM chunks WHERE embedding IS NOT NULL) "
        "OR EXISTS (SELECT 1 FROM concepts WHERE embedding IS NOT NULL)")).scalar()
    if not has_vectors:
        print("a008: empty library, no embedding model record written (first ingest sets it)")
        return

    from config.settings import settings

    column_dim = bind.execute(sa.text(
        "SELECT atttypmod FROM pg_attribute "
        "WHERE attrelid = 'chunks'::regclass AND attname = 'embedding'")).scalar()
    dimension = int(column_dim) if column_dim and column_dim > 0 else int(settings.EMBEDDING_DIMENSION)
    bind.execute(sa.text(
        "INSERT INTO library_embedding_model (id, model, dimension, set_by) "
        "VALUES (1, :m, :d, 'migration')"), {"m": settings.EMBEDDING_MODEL, "d": dimension})
    print(f"a008: recorded library embedding model {settings.EMBEDDING_MODEL} ({dimension})")
    if dimension != int(settings.EMBEDDING_DIMENSION):
        print(f"a008: WARNING chunks.embedding is vector({dimension}) but EMBEDDING_DIMENSION is "
              f"{settings.EMBEDDING_DIMENSION}: the configured settings do not match this library. "
              f"Check `flask embedding-status` before searching.")


def downgrade():
    # Destroys the snapshot (see module docstring). Stored vectors are untouched.
    op.drop_table('embedding_snapshot')
    op.drop_table('embedding_snapshot_meta')
    op.drop_table('library_embedding_model')
