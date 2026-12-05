"""Migration chain round-trip: baseline -> head applies in order, and the
chain reverses without error. Run in isolation: `pytest -m migration`
(see conftest.py for why this must be its own process).
"""
import pytest

pytestmark = pytest.mark.migration


def test_upgrade_reaches_head_in_order(scratch_app):
    from flask_migrate import upgrade
    from alembic.runtime.migration import MigrationContext
    from app.extensions import db

    with scratch_app.app_context():
        try:
            upgrade()
        except Exception as exc:  # noqa: BLE001
            pytest.fail(f"Migration chain failed to reach head: {exc}")

        with db.engine.connect() as conn:
            head = MigrationContext.configure(conn).get_current_revision()
        assert head, "Migration chain applied but produced no head revision"


def test_downgrade_round_trip_does_not_error(scratch_app):
    from flask_migrate import upgrade, downgrade

    with scratch_app.app_context():
        upgrade()  # empty -> head (idempotent if already there from another test)

        try:
            downgrade(revision="base")
        except Exception as exc:  # noqa: BLE001
            pytest.fail(f"Downgrade to base failed: {exc}")

        # Re-upgrade so subsequent tests in this module start from a known
        # (head) state regardless of execution order.
        upgrade()


def test_baseline_plus_fts_revisions_create_search_vector_trigger(scratch_app):
    """Regression guard for the historical bug where chunks.search_vector
    was always NULL: confirms the update_chunk_search_vector trigger exists
    once a005/a006 are applied on top of the baseline (CLAUDE.md Database
    section).
    """
    from flask_migrate import upgrade
    from app.extensions import db

    with scratch_app.app_context():
        upgrade()  # ensure head

        result = db.session.execute(
            db.text(
                "SELECT 1 FROM pg_trigger WHERE tgname = 'update_chunk_search_vector'"
            )
        ).fetchone()
        assert result is not None, "update_chunk_search_vector trigger is missing at head"


# --- a008_embedding_model_record (feature 011, US2) -------------------------

_DOC = "11111111-0000-4000-8000-000000000001"


def _seed_embedded_chunk(db):
    vec = "[" + ",".join(["0.01"] * 1024) + "]"
    db.session.execute(db.text(
        "INSERT INTO documents (id, filename, file_type) VALUES (:id, 'm.pdf', 'pdf')"), {"id": _DOC})
    db.session.execute(db.text(
        "INSERT INTO chunks (id, document_id, content, chunk_index, embedding) "
        "VALUES (gen_random_uuid(), :d, 'x', 0, CAST(:v AS vector))"), {"d": _DOC, "v": vec})
    db.session.commit()


def _record(db):
    return db.session.execute(db.text(
        "SELECT model, dimension, set_by FROM library_embedding_model")).fetchall()


def test_a008_empty_library_gets_no_record(scratch_app):
    from flask_migrate import upgrade, downgrade
    from app.extensions import db

    with scratch_app.app_context():
        upgrade()
        downgrade(revision="a007_file_type_text")
        upgrade(revision="a008_embedding_model_record")
        assert _record(db) == []
        # The snapshot tables exist and start empty.
        assert db.session.execute(db.text("SELECT count(*) FROM embedding_snapshot")).scalar() == 0
        assert db.session.execute(db.text("SELECT count(*) FROM embedding_snapshot_meta")).scalar() == 0
        upgrade()


def test_a008_backfills_record_for_existing_library(scratch_app):
    from flask_migrate import upgrade, downgrade
    from app.extensions import db
    from config.settings import settings

    with scratch_app.app_context():
        upgrade()
        downgrade(revision="a007_file_type_text")
        _seed_embedded_chunk(db)
        try:
            upgrade(revision="a008_embedding_model_record")
            assert _record(db) == [(settings.EMBEDDING_MODEL, 1024, "migration")]

            # Singleton: a second row is refused by the CHECK constraint.
            import sqlalchemy
            with pytest.raises(sqlalchemy.exc.IntegrityError):
                db.session.execute(db.text(
                    "INSERT INTO library_embedding_model (id, model, dimension, set_by) "
                    "VALUES (2, 'x', 1, 'adopt')"))
            db.session.rollback()

            # The untyped snapshot column accepts any dimension.
            db.session.execute(db.text(
                "INSERT INTO embedding_snapshot (kind, row_id, embedding) "
                "VALUES ('chunk', gen_random_uuid(), '[1,2,3]')"))
            db.session.rollback()

            downgrade(revision="a007_file_type_text")
            assert db.session.execute(db.text(
                "SELECT to_regclass('library_embedding_model')")).scalar() is None
        finally:
            db.session.rollback()
            db.session.execute(db.text("DELETE FROM documents WHERE id = :id"), {"id": _DOC})
            db.session.commit()
            upgrade()
