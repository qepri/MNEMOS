from app.extensions import celery_app, db
from app.models.document import Document
from app.models.chunk import Chunk
from app.services.transcription import TranscriptionService
from app.services.pdf_processor import PDFProcessor
from app.services.vision_service import VisionService
from app.services.chunker import ChunkerService
from app.services.epub_processor import EpubProcessor
from app.services.embedder import EmbedderService
from app.services.youtube import YouTubeService
from app.services.llm_client import get_llm_client
from config.settings import settings
from app.utils.archive import archive_file
import os
import logging
import time
from uuid import UUID
import requests
import json
from app.utils.hf_downloader import HFDownloader

# Configure Logger for Worker
logger = logging.getLogger(__name__)

DEFER_SECONDS = 60


def _defer_if_blocked(task, document_id: str, mark_waiting: bool = False, reason: str = None):
    """Feature 011 write guard (contract section 2).

    While the library's vectors are another model's, or a re-embed runs, new
    vectors would land in the wrong space (or be overwritten mid-run). The task
    re-enqueues itself with a countdown: apply_async, not self.retry, which would
    burn max_retries on a wait that can legitimately last as long as a re-embed.
    The document goes (back) to `pending`, never `error`. Returns the result
    string when deferred, None when the task may proceed.

    process_document_task calls it right after committing status='processing':
    the re-embed claims its key and then looks for processing documents, so with
    this order one of the two always sees the other.
    """
    from app.services import embedding_record

    reason = reason or embedding_record.writes_blocked()
    if reason is None:
        return None
    logger.warning(f"Deferring {task.name} for document {document_id} by {DEFER_SECONDS}s: {reason}")
    if mark_waiting:
        from app.tasks import pipeline
        doc = db.session.get(Document, UUID(document_id))
        if doc:
            doc.status = 'pending'
            pipeline.record_stage(doc, 'waiting', 'waiting', reason=reason)
    task.apply_async(args=[document_id], countdown=DEFER_SECONDS)
    return f"Deferred: {reason}"


def _skip_text_only(document_id: str, stage: str):
    """Record `stage` as skipped for a text_only document; None for any other."""
    from app.tasks import pipeline

    doc = db.session.get(Document, UUID(document_id))
    if doc is None or not pipeline.is_text_only(doc):
        return None
    pipeline.record_stage(doc, stage, 'skipped', reason='text_only')
    return "Skipped: text_only"


def _mark_processing(document_id: str, progress: int):
    """Commit status='processing' before checking the guard (summary and
    hypergraph tasks), so a re-embed or rollback that claims its key next sees
    this document busy, or this task sees the key. Returns (doc, previous status)."""
    doc = db.session.get(Document, UUID(document_id))
    if doc is None:
        return None, None
    previous = doc.status
    doc.status = 'processing'
    doc.processing_progress = progress
    db.session.commit()
    return doc, previous


def _restore_status(document_id: str, status: str):
    """Put back `status`, only if the document is still `processing`: a status
    someone else set meanwhile (requeue-stuck, an ingest finishing) wins."""
    if status is None:
        return
    try:
        db.session.rollback()
        db.session.execute(
            db.text("UPDATE documents SET status = :s, "
                    "processing_progress = CASE WHEN :s = 'completed' THEN 100 ELSE processing_progress END "
                    "WHERE id = :id AND status = 'processing'"),
            {"s": status, "id": UUID(document_id)})
        db.session.commit()
    except Exception as exc:
        logger.error(f"Failed to restore status of document {document_id}: {exc}")


def _clear_waiting(doc):
    pipeline_meta = (doc.metadata_ or {}).get('pipeline') or {}
    if 'waiting' in pipeline_meta:
        from sqlalchemy.orm.attributes import flag_modified
        meta = dict(doc.metadata_)
        meta['pipeline'] = {k: v for k, v in pipeline_meta.items() if k != 'waiting'}
        doc.metadata_ = meta
        flag_modified(doc, "metadata_")


@celery_app.task(bind=True, max_retries=2, soft_time_limit=3300, time_limit=3600)
def process_document_task(self, document_id: str):
    """Process an uploaded document through the ingestion pipeline.

    Orchestration only - each stage lives in app/tasks/pipeline.py and records
    its own outcome on Document.metadata_['pipeline'].
    """
    from app import create_app
    from app.tasks import pipeline

    app = create_app()
    with app.app_context():
        try:
            logger.info(f"Starting processing for document {document_id}")

            doc = db.session.get(Document, UUID(document_id))
            if not doc:
                logger.error(f"Document {document_id} not found")
                return "Document not found"

            doc.status = 'processing'
            doc.processing_progress = 10
            db.session.commit()
            deferred = _defer_if_blocked(self, document_id, mark_waiting=True)
            if deferred:
                return deferred
            _clear_waiting(doc)
            db.session.commit()

            # Resume gate: the DB is the checkpoint. If chunks already exist,
            # extraction and embedding are skipped so an interrupted upload
            # does not re-burn local GPU time.
            existing_chunks = db.session.query(Chunk).filter_by(document_id=doc.id).count()
            if existing_chunks > 0:
                logger.info(
                    f"Resume: {existing_chunks} chunks already exist for doc {document_id}. "
                    f"Skipping extraction + embedding."
                )
                pipeline.record_stage(doc, 'extract', 'skipped', reason='chunks already exist')
                pipeline.set_progress(doc, 70)
            else:
                text_chunks = pipeline.stage_extract(doc)
                language = pipeline.stage_detect_language(doc, text_chunks)
                pipeline.stage_embed_and_save(doc, text_chunks, language)

            pipeline.stage_summarize(doc, _generate_summary_logic)
            pipeline.stage_hypergraph(doc)

            # Re-fetch: the user may have deleted the document mid-process.
            doc = db.session.get(Document, UUID(document_id))
            if not doc:
                logger.warning(
                    f"Document {document_id} was deleted during processing; nothing to finalize."
                )
                return "Deleted during processing"

            doc.status = 'completed'
            doc.processing_progress = 100
            db.session.commit()
            logger.info(f"Processing successfully completed for document {document_id}")
            return "Resumed and completed" if existing_chunks else "Processed"

        except pipeline.WritesBlocked as blocked:
            # Became blocked after the first check (nothing was embedded yet).
            db.session.rollback()
            return _defer_if_blocked(self, document_id, mark_waiting=True, reason=blocked.reason)

        except Exception as e:
            logger.exception(f"Error processing document {document_id}")
            db.session.rollback()
            try:
                fresh = db.session.get(Document, UUID(document_id))
                if fresh:
                    fresh.status = 'error'
                    fresh.error_message = str(e)
                    db.session.commit()
            except Exception as inner:
                logger.error(f"Failed to mark doc as error (likely deleted): {inner}")
            raise


def _generate_summary_logic(document_id):
    """Generate a summary for a document. Raises on failure.

    This used to catch-and-log, which meant stage_summarize could never see a
    failure and recorded 'completed' unconditionally - a failed summary was
    indistinguishable from a real one. Both callers now handle the exception
    themselves, each in the way that suits it: stage_summarize records a failed
    stage and carries on, generate_summary_task reports it to Celery.
    """
    from app.services.summary_service import SummaryService
    SummaryService.generate_summary(document_id)

@celery_app.task(bind=True, max_retries=2, soft_time_limit=1800, time_limit=2000)
def generate_summary_task(self, document_id: str):
    """
    Standalone task to generate summary (e.g. retry).
    """
    from app import create_app
    app = create_app()
    with app.app_context():
        # text_only documents (laws, contracts) are never rewritten by an LLM: refuse
        # before touching the status, so the document stays as it was.
        skipped = _skip_text_only(document_id, 'summarize')
        if skipped:
            return skipped
        # Summaries write concept vectors: same guard as ingest, checked after
        # the document is `processing` (the UI shows the bar meanwhile).
        doc, previous = _mark_processing(document_id, 50)
        try:
            deferred = _defer_if_blocked(self, document_id)
        except Exception:
            _restore_status(document_id, previous)
            raise
        if deferred:
            _restore_status(document_id, previous)
            return deferred
        try:
             _generate_summary_logic(document_id)

             # Mark done
             if doc:
                 doc.status = 'completed'
                 doc.processing_progress = 100
                 db.session.commit()
                 from app.tasks import pipeline
                 pipeline.record_stage(doc, 'summarize', 'completed')

             return "Summary generated"
        except Exception as e:
            logger.error(f"Error in generate_summary_task: {e}")
            # A failed summary must NOT fail the document. Its chunks and
            # embeddings are intact and searchable, which is the whole premise
            # of LLM-optional mode - marking it 'error' here would strand a
            # perfectly good document every time backfill hit an unreachable
            # LLM. Restore the terminal status, record the stage, and re-raise
            # so Celery still sees the failure.
            db.session.rollback()
            try:
                doc = db.session.get(Document, UUID(document_id))
                if doc:
                    doc.status = 'completed'
                    doc.processing_progress = 100
                    db.session.commit()
                    from app.tasks import pipeline
                    pipeline.record_stage(doc, 'summarize', 'failed', error=str(e))
            except Exception as inner:
                logger.error(f"Failed to record summary failure: {inner}")
            raise e

@celery_app.task(bind=True, max_retries=2, soft_time_limit=1800, time_limit=2000)
def reprocess_hypergraph_task(self, document_id: str):
    """
    Task to specifically re-run hypergraph extraction for a document.
    """
    from app import create_app
    app = create_app()
    with app.app_context():
        # text_only documents (laws, contracts) are never rewritten by an LLM: refuse
        # before touching the status, so the document stays as it was.
        skipped = _skip_text_only(document_id, 'hypergraph')
        if skipped:
            return skipped
        # Hypergraph extraction writes concept vectors: same guard as ingest,
        # checked after the document is `processing`, which it stays while the
        # extraction runs (a re-embed or rollback refuses meanwhile).
        _, previous = _mark_processing(document_id, 50)
        try:
            deferred = _defer_if_blocked(self, document_id)
        except Exception:
            _restore_status(document_id, previous)
            raise
        if deferred:
            _restore_status(document_id, previous)
            return deferred
        try:
            logger.info(f"Starting generic hypergraph reprocessing for {document_id}")
            from app.services.hypergraph_extractor import HypergraphExtractor

            HypergraphExtractor.process_document(document_id)
            return f"Hypergraph processed for {document_id}"

        except Exception as e:
            logger.error(f"Error in reprocess_hypergraph_task: {e}")
            raise e
        finally:
            _restore_status(document_id, previous)


@celery_app.task(bind=True)
def download_gguf_task(self, repo_id, filename, model_name):
    """
    Download a GGUF file from HF for llama.cpp.
    llama.cpp reads GGUF files directly from /models.
    """
    logger.info(f"Starting GGUF download: {repo_id}/{filename} as {model_name}")
    try:
        def progress_callback(current, total):
            if total > 0:
                percent = (current / total) * 100
                # Throttle updates slightly to avoid spamming Redis
                self.update_state(
                    state='PROGRESS',
                    meta={
                        'status': 'downloading',
                        'progress': percent,
                        'current': current,
                        'total': total,
                        'model_name': model_name
                    }
                )

        # Download GGUF file to models directory
        dest_path = HFDownloader.download_file(repo_id, filename, progress_callback)
        logger.info(f"Download complete: {dest_path}")

        # For llama.cpp: No import step needed. The server loads GGUF files directly from /models.
        # Just verify the file exists and is readable
        if not os.path.exists(dest_path):
            raise Exception(f"Downloaded file not found at {dest_path}")

        file_size = os.path.getsize(dest_path)
        logger.info(f"Successfully downloaded {filename} ({file_size / (1024**3):.2f} GB)")
        logger.info(f"Model ready for llama.cpp at: {dest_path}")

        return {
            'status': 'success',
            'model_name': model_name,
            'path': dest_path,
            'filename': filename,
            'size_gb': round(file_size / (1024**3), 2)
        }

    except Exception as e:
        logger.error(f"GGUF Task failed: {e}")
        return {'status': 'failure', 'error': str(e)}
