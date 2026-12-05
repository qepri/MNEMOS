"""Flask CLI commands. Registered from create_app().

The embedding commands are the operator side of feature 011, US2
(specs/011-qwen3-retrieval-models/contracts/embedding-switch.md, section 4).
Rollback and adopt are CLI-only on purpose: the API is reachable from the LAN
without authentication, and rewriting what the library's vectors mean is an
operator action.
"""
import sys

import click
from flask.cli import with_appcontext


def _print_status(status: dict) -> None:
    configured = status["configured"]
    record = status["record"]
    snapshot = status["snapshot"]
    click.echo(f"state:          {status['state']}")
    click.echo(f"configured:     {configured['model']} ({configured['dimension']})")
    if record:
        click.echo(f"library record: {record['model']} ({record['dimension']}), "
                   f"set by {record['set_by']} at {record['updated_at']}")
    else:
        click.echo("library record: none")
    if snapshot:
        click.echo(f"snapshot:       {snapshot['model']} ({snapshot['dimension']}), "
                   f"{snapshot['chunks']} chunks, {snapshot['concepts']} concepts, "
                   f"taken {snapshot['created_at']}, re-embed {snapshot['run_state']}")
    else:
        click.echo("snapshot:       none")
    running = status.get("reembed_running")
    click.echo(f"re-embed running: {'yes' if running else 'no'}")
    if status["reembed_active"] and not running:
        click.echo("A re-embed key is set but no re-embed or rollback holds the database lock: it is "
                   "left from a run that stopped. Ingest waits until `flask reembed-clear-lock --yes`.")
    if status.get("index_present") is False:
        click.echo("The chunk HNSW index is missing: vector search runs as an exact scan. "
                   "Rebuild it with `flask embedding-rebuild-index --yes`.")
    if status["state"] == "partial" and running:
        click.echo("A re-embed is running: search is keyword-only and ingest waits until it finishes.")
    elif status["state"] == "partial":
        click.echo("A re-embed did not finish: the vectors may come from two models. Run "
                   "`flask reembed-all` again (it keeps the saved vectors) or `flask reembed-rollback --yes`.")


def _documents_in_active_tasks():
    """Document ids that a worker is processing right now, or None if no worker answered."""
    from app.extensions import celery_app

    try:
        active = celery_app.control.inspect(timeout=2).active()
    except Exception:
        return None
    if not active:
        return None
    ids = set()
    for tasks in active.values():
        for task in tasks:
            for arg in task.get("args") or []:
                ids.add(str(arg))
    return ids


def register(app):
    @app.cli.command("reembed-all")
    @click.option("--sync", is_flag=True, help="Run in this process instead of via the Celery worker.")
    @with_appcontext
    def reembed_all_cmd(sync):
        """Re-embed all chunks and concepts with the configured EMBEDDING_MODEL.

        Snapshots the current vectors first; `flask reembed-rollback --yes` restores them.
        """
        from app.tasks.reembed import preflight, reembed_all

        refusal = preflight()
        if refusal:
            click.echo(f"Refused ({refusal['reason']}): {refusal['error']}", err=True)
            for doc_id in refusal.get("documents", []):
                click.echo(f"  processing: {doc_id}", err=True)
            sys.exit(1)
        if sync:
            click.echo("Running re-embed in this process (no Celery)...")
            result = reembed_all.apply()
            if result.failed():
                click.echo(f"Failed: {result.result}", err=True)
                sys.exit(1)
            click.echo(f"Done: {result.result}")
        else:
            task = reembed_all.delay()
            click.echo(f"Enqueued. Task ID: {task.id}")
            click.echo("Poll status: GET /api/settings/reembed/status/<task_id>")

    @app.cli.command("reembed-rollback")
    @click.option("--yes", is_flag=True, help="Restore the snapshot. Without it, only print what would happen.")
    @with_appcontext
    def reembed_rollback_cmd(yes):
        """Restore the vectors saved before the last re-embed, exactly."""
        from app.tasks.reembed import ReembedRefused, reembed_rollback, rollback_plan

        plan = rollback_plan()
        if plan is None:
            click.echo("No snapshot: nothing to roll back to.", err=True)
            sys.exit(1)
        snap, record = plan["snapshot"], plan["record"]
        click.echo(f"Snapshot: {snap['model']} ({snap['dimension']}), {snap['chunks']} chunks, "
                   f"{snap['concepts']} concepts, taken {snap['created_at']}, re-embed {snap['run_state']}")
        click.echo(f"Current:  {record['model'] + ' (' + str(record['dimension']) + ')' if record else 'no record'}; "
                   f"columns {plan['columns']}")
        if plan["busy"]:
            click.echo(f"Would be refused now ({plan['busy']['reason']}): {plan['busy']['error']}", err=True)
        if not yes:
            click.echo("Dry run. Re-run with --yes to restore the snapshot.")
            sys.exit(1)
        try:
            result = reembed_rollback()
        except ReembedRefused as exc:
            click.echo(f"Refused: {exc}", err=True)
            sys.exit(1)
        click.echo(f"Restored: {result['restored']}; cleared (not in snapshot): {result['cleared']}")
        if not result.get("index", True):
            click.echo("Warning: the vectors are restored but the HNSW index could not be built; vector "
                       "search runs as an exact scan until `flask embedding-rebuild-index --yes` succeeds.", err=True)
        click.echo(f"Now set EMBEDDING_MODEL={result['model']} and EMBEDDING_DIMENSION={result['dimension']} "
                   f"and restart app, worker and mcp.")

    @app.cli.command("embedding-status")
    @with_appcontext
    def embedding_status_cmd():
        """Show the library's embedding model record against the configuration."""
        from app.services import embedding_record

        _print_status(embedding_record.status())

    @app.cli.command("embedding-adopt")
    @click.option("--yes", is_flag=True, help="Write the record. Without it, only print what would happen.")
    @with_appcontext
    def embedding_adopt_cmd(yes):
        """Record the configured model as the one that produced the stored vectors.

        For a library with vectors but no record (e.g. restored from a pre-a008
        dump). Only correct if the configured model really produced them.
        """
        from app.services import embedding_record
        from app.tasks.reembed import _current_vector_dim

        status = embedding_record.status()
        configured = status["configured"]
        _print_status(status)
        if status["state"] == embedding_record.OK:
            click.echo("Already recorded; nothing to adopt.")
            return
        if status["state"] == embedding_record.MISMATCH:
            click.echo("Refused: a record exists and names another model. Fix the configuration "
                       "or re-embed (flask reembed-all); adopt is for a library with no record.", err=True)
            sys.exit(1)
        if status["state"] in (embedding_record.PARTIAL, embedding_record.UNKNOWN):
            click.echo(f"Refused: the library is {status['state']}; adopt cannot vouch for these vectors. "
                       "Finish or roll back the re-embed (partial), or apply migrations (unknown).", err=True)
            sys.exit(1)
        column = _current_vector_dim("chunks")
        if column and column != configured["dimension"]:
            click.echo(f"Refused: chunks.embedding is vector({column}) but EMBEDDING_DIMENSION is "
                       f"{configured['dimension']}: the configured model did not produce these vectors.", err=True)
            sys.exit(1)
        if not yes:
            click.echo(f"Dry run. Re-run with --yes to record {configured['model']} "
                       f"({configured['dimension']}) as the library's model.")
            sys.exit(1)
        embedding_record.set_record(configured["model"], configured["dimension"], "adopt")
        click.echo(f"Recorded {configured['model']} ({configured['dimension']}).")

    @app.cli.command("reembed-clear-lock")
    @click.option("--yes", is_flag=True, help="Delete the key. Without it, only show who holds it.")
    @with_appcontext
    def reembed_clear_lock_cmd(yes):
        """Delete a re-embed key left by a worker that died mid-run.

        Only when no re-embed or rollback is really running: check the worker log
        first. While the key exists, ingest waits and a new re-embed or rollback is refused.
        """
        from app.services import embedding_record

        holder = embedding_record.reembed_holder()
        if holder is None:
            click.echo("No re-embed key is set.")
            return
        click.echo(f"Held by {holder['token']}, expires in {holder['ttl_seconds']}s.")
        if embedding_record.db_lock_held():
            click.echo("Refused: that re-embed or rollback is still running (it holds the database lock). "
                       "Deleting its key would let ingest write into a half-rewritten library.", err=True)
            sys.exit(1)
        if not yes:
            click.echo("Dry run. Re-run with --yes to delete it (only if that task is not running).")
            sys.exit(1)
        embedding_record.release_reembed()
        embedding_record.invalidate()
        click.echo("Deleted.")

    @app.cli.command("embedding-rebuild-index")
    @click.option("--yes", is_flag=True, help="Build it. Without it, only say whether it is missing.")
    @with_appcontext
    def embedding_rebuild_index_cmd(yes):
        """Create the chunk HNSW index if it is missing (after a failed build)."""
        from app.services import embedding_record
        from app.tasks.reembed import rebuild_chunk_index

        if embedding_record.index_present():
            click.echo("The chunk HNSW index exists; nothing to do.")
            return
        if embedding_record.reembed_active() or embedding_record.db_lock_held():
            click.echo("Refused: a re-embed or rollback is running; it builds the index itself.", err=True)
            sys.exit(1)
        if not yes:
            click.echo("The chunk HNSW index is missing. Re-run with --yes to build it.")
            sys.exit(1)
        if not rebuild_chunk_index():
            click.echo("Failed: see the log.", err=True)
            sys.exit(1)
        click.echo("Built.")

    @app.cli.command("documents-requeue-stuck")
    @click.option("--yes", is_flag=True, help="Requeue them. Without it, only list them.")
    @click.option("--force", is_flag=True, help="Requeue even though no worker answered (check the log first).")
    @with_appcontext
    def documents_requeue_stuck_cmd(yes, force):
        """Set documents stuck in `processing` back to `pending` and requeue them.

        A worker restart mid-task leaves the document `processing` for good, and
        that blocks re-embed and rollback. Only when no worker is processing
        them: check the worker log first. Already-saved chunks are kept (resume).
        """
        from app.extensions import db
        from app.models.document import Document
        from app.tasks.processing import process_document_task

        stuck = db.session.query(Document).filter(Document.status == 'processing').all()
        if not stuck:
            click.echo("No document is in `processing`.")
            return
        active = _documents_in_active_tasks()
        if active is None:
            # A solo-pool worker busy with a task cannot answer, so silence is
            # exactly what a document that really is being processed looks like.
            click.echo("No Celery worker answered, so a document a busy worker is processing right now "
                       "cannot be told apart from a stuck one. Check the worker log; if nothing is "
                       "running, re-run with --yes --force.", err=True)
            if yes and not force:
                sys.exit(1)
        else:
            running = [d for d in stuck if str(d.id) in active]
            for doc in running:
                click.echo(f"  skipped (a worker is processing it now): {doc.id}")
            stuck = [d for d in stuck if str(d.id) not in active]
            if not stuck:
                click.echo("Every `processing` document is in a running task; nothing is stuck.")
                return
        for doc in stuck:
            click.echo(f"  {doc.id}  {doc.original_filename}  progress {doc.processing_progress}%")
        if not yes:
            click.echo(f"Dry run: {len(stuck)} document(s). Re-run with --yes to requeue them.")
            sys.exit(1)
        ids = [str(doc.id) for doc in stuck]
        for doc in stuck:
            doc.status = 'pending'
        db.session.commit()
        failed = []
        for doc_id in ids:
            try:
                process_document_task.delay(doc_id)
            except Exception as exc:
                failed.append(doc_id)
                click.echo(f"  could not queue {doc_id}: {exc}", err=True)
        click.echo(f"Requeued {len(ids) - len(failed)} document(s).")
        if failed:
            click.echo(f"{len(failed)} document(s) are `pending` with no task; requeue them from the "
                       f"documents page once the broker is reachable.", err=True)
            sys.exit(1)
