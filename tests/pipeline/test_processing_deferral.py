"""Vector writes wait while the library's vectors are not the configured model's,
or while a re-embed runs (feature 011, US2, T205; contract section 2).

A blocked task re-enqueues itself with apply_async(countdown=60) - not
self.retry, which would burn max_retries - as its first statement, before
anything sets status='processing'. The document stays `pending` with pipeline
stage `waiting`; it never becomes `error`.
"""
import pytest

from tests.factories import make_chunk, make_document

pytestmark = [pytest.mark.pipeline, pytest.mark.embedding_guard]


class _Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))


def _assert_requeued(recorder, document_id):
    assert len(recorder.calls) == 1, recorder.calls
    args, kwargs = recorder.calls[0]
    assert kwargs.get("countdown") == 60
    passed = kwargs.get("args") or (args[0] if args else None)
    assert list(passed) == [document_id]


def _explode(*args, **kwargs):
    raise AssertionError("ran while vector writes are blocked")


@pytest.fixture
def mismatched(guard_env):
    # A library with vectors from another model: writes_blocked() == 'mismatch'.
    doc = make_document(guard_env.session, status="completed")
    make_chunk(guard_env.session, doc, content="existing chunk")
    guard_env.session.commit()
    guard_env.set_record(model="test/model-b")
    return guard_env


def _assert_waiting(session, doc, reason):
    session.expire_all()
    session.refresh(doc)
    assert doc.status == "pending"
    assert doc.metadata_["pipeline"]["waiting"]["status"] == "waiting"
    assert doc.metadata_["pipeline"]["waiting"]["reason"] == reason


def test_process_document_defers_on_mismatch(mismatched, monkeypatch):
    from app.tasks import pipeline
    from app.tasks.processing import process_document_task

    recorder = _Recorder()
    monkeypatch.setattr(process_document_task, "apply_async", recorder)
    monkeypatch.setattr(pipeline, "stage_extract", _explode)
    doc = make_document(mismatched.session, status="pending")
    mismatched.session.commit()

    process_document_task.apply(args=[str(doc.id)])

    _assert_requeued(recorder, str(doc.id))
    _assert_waiting(mismatched.session, doc, "mismatch")


def test_process_document_defers_while_a_reembed_runs(guard_env, monkeypatch):
    from app.services import embedding_record as er
    from app.tasks import pipeline
    from app.tasks.processing import process_document_task

    guard_env.set_record()
    er.claim_reembed("t")
    recorder = _Recorder()
    monkeypatch.setattr(process_document_task, "apply_async", recorder)
    monkeypatch.setattr(pipeline, "stage_extract", _explode)
    doc = make_document(guard_env.session, status="pending")
    guard_env.session.commit()

    process_document_task.apply(args=[str(doc.id)])

    _assert_requeued(recorder, str(doc.id))
    _assert_waiting(guard_env.session, doc, "reembed_active")


def test_resume_path_is_deferred_too(mismatched, monkeypatch):
    from app.tasks import pipeline
    from app.tasks.processing import process_document_task

    recorder = _Recorder()
    monkeypatch.setattr(process_document_task, "apply_async", recorder)
    monkeypatch.setattr(pipeline, "stage_summarize", _explode)
    monkeypatch.setattr(pipeline, "stage_hypergraph", _explode)
    doc = make_document(mismatched.session, status="pending")
    make_chunk(mismatched.session, doc, content="already chunked", chunk_index=0)
    mismatched.session.commit()

    process_document_task.apply(args=[str(doc.id)])

    _assert_requeued(recorder, str(doc.id))
    _assert_waiting(mismatched.session, doc, "mismatch")


def test_deferred_document_does_not_trip_the_reembed_preflight(mismatched, monkeypatch):
    from app.tasks.processing import process_document_task
    from app.tasks.reembed import preflight

    monkeypatch.setattr(process_document_task, "apply_async", _Recorder())
    doc = make_document(mismatched.session, status="pending")
    mismatched.session.commit()

    process_document_task.apply(args=[str(doc.id)])

    # The re-embed is what unblocks the queue; a waiting document must not block it.
    assert preflight() is None


def test_summary_task_defers_and_leaves_status_alone(mismatched, monkeypatch):
    from app.services.summary_service import SummaryService
    from app.tasks.processing import generate_summary_task

    recorder = _Recorder()
    monkeypatch.setattr(generate_summary_task, "apply_async", recorder)
    monkeypatch.setattr(SummaryService, "generate_summary", staticmethod(_explode))
    doc = make_document(mismatched.session, status="completed")
    mismatched.session.commit()

    generate_summary_task.apply(args=[str(doc.id)])

    _assert_requeued(recorder, str(doc.id))
    mismatched.session.expire_all()
    mismatched.session.refresh(doc)
    assert doc.status == "completed"


def test_hypergraph_task_defers(mismatched, monkeypatch):
    from app.services.hypergraph_extractor import HypergraphExtractor
    from app.tasks.processing import reprocess_hypergraph_task

    recorder = _Recorder()
    monkeypatch.setattr(reprocess_hypergraph_task, "apply_async", recorder)
    monkeypatch.setattr(HypergraphExtractor, "process_document", staticmethod(_explode))
    doc = make_document(mismatched.session, status="completed")
    mismatched.session.commit()

    reprocess_hypergraph_task.apply(args=[str(doc.id)])

    _assert_requeued(recorder, str(doc.id))


def test_concept_backfill_route_returns_409_when_blocked(app, mismatched, monkeypatch):
    from app.services.embedder import EmbedderService

    monkeypatch.setattr(EmbedderService, "embed", _explode)
    make_document(mismatched.session, status="completed", metadata_={"key_concepts": ["battery"]})
    mismatched.session.commit()

    resp = app.test_client().post("/api/documents/backfill-concepts")

    assert resp.status_code == 409
    assert resp.get_json()["reason"] == "mismatch"
    assert resp.get_json()["error"]


def test_unblocked_document_processes_normally(guard_env, fake_embeddings, monkeypatch):
    # Control: with a matching record nothing is deferred.
    from app.tasks import pipeline
    from app.tasks.processing import process_document_task

    fake_embeddings.install()
    guard_env.set_record()
    recorder = _Recorder()
    monkeypatch.setattr(process_document_task, "apply_async", recorder)
    monkeypatch.setattr(pipeline, "stage_extract", lambda doc: [{"text": "fresh chunk"}])
    doc = make_document(guard_env.session, status="pending")
    guard_env.session.commit()

    process_document_task.apply(args=[str(doc.id)])

    assert recorder.calls == []
    guard_env.session.expire_all()
    guard_env.session.refresh(doc)
    assert doc.status == "completed"
