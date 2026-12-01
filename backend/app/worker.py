"""Run durable migration jobs from metadata PostgreSQL."""
import os
import signal
import socket
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, datetime

from app.db.migrations import ensure_database_schema
from app.db.session import SessionLocal
from app.models.migration_pipeline import MigrationRunStage
from app.models.migration_run import MigrationRun
from app.services.migration_queue import claim_next_run, fail_retired_legacy_run, recover_stale_runs
from app.services.migration_engines import execute_migration_run, is_supported_engine
from app.services.native_migration_pipeline import PIPELINE_VERSION
from app.services.native_migration_validation import (
    execute_native_validation,
    process_pending_validations,
)

_shutdown = False


def _stop(*_args):
    global _shutdown
    _shutdown = True


def _heartbeat(run_id, worker_id, stop_event):
    interval = max(5, int(os.getenv("CONDUIT_WORKER_HEARTBEAT_SECONDS", "20")))
    while not stop_event.wait(interval):
        with SessionLocal() as db:
            run = db.get(MigrationRun, run_id)
            if run is None or run.status != "running" or run.worker_id != worker_id:
                return
            now = datetime.now(UTC)
            run.heartbeat_at = now
            stage = db.query(MigrationRunStage).filter_by(run_id=run_id, status="running").order_by(MigrationRunStage.created_at.desc()).first()
            if stage:
                stage.heartbeat_at = now
            db.commit()


def _execute_claimed(run_id, worker_id):
    stop_event = threading.Event()
    heartbeat = threading.Thread(
        target=_heartbeat, args=(run_id, worker_id, stop_event),
        name=f"conduit-heartbeat-{worker_id}", daemon=True,
    )
    heartbeat.start()
    try:
        with SessionLocal() as db:
            run = db.get(MigrationRun, run_id)
            pipeline_version = run.pipeline_version if run else None
        if is_supported_engine(pipeline_version):
            execute_migration_run(pipeline_version, run_id, worker_id=worker_id)
            # Validation is an independent post-restore stage. It does not
            # change the restore outcome, but it must finish before reporting
            # the run as fully validated.
            execute_native_validation(run_id, worker_id=worker_id)
        else:
            # The old row-copy engine is no longer an execution option. Existing
            # historical runs remain queryable, but queued legacy jobs must be
            # recreated as native archive runs.
            fail_retired_legacy_run(run_id)
    finally:
        stop_event.set()
        heartbeat.join(timeout=2)


def main():
    ensure_database_schema()
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    worker_id = os.getenv("CONDUIT_WORKER_ID") or f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    poll_seconds = max(0.25, float(os.getenv("CONDUIT_WORKER_POLL_SECONDS", "2")))
    stale_seconds = max(60, int(os.getenv("CONDUIT_WORKER_STALE_SECONDS", "1800")))
    concurrency = max(1, min(32, int(os.getenv("CONDUIT_WORKER_CONCURRENCY", "1"))))
    last_recovery = 0.0
    last_validation_scan = 0.0

    # Every run owns independent PostgreSQL client processes and short-lived
    # metadata sessions. SKIP LOCKED coordinates this pool with other workers.
    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="conduit-run") as pool:
        active = set()
        while not _shutdown:
            completed = {future for future in active if future.done()}
            for future in completed:
                try:
                    future.result()
                except Exception:
                    import logging
                    logging.getLogger(__name__).exception("Unexpected migration worker task failure")
            active.difference_update(completed)

            now = time.monotonic()
            if now - last_recovery >= 30:
                recover_stale_runs(stale_after_seconds=stale_seconds)
                last_recovery = now

            if now - last_validation_scan >= 30 and len(active) < concurrency and not _shutdown:
                active.add(pool.submit(process_pending_validations, 1, worker_id))
                last_validation_scan = now

            while len(active) < concurrency and not _shutdown:
                run_id = claim_next_run(worker_id=worker_id)
                if run_id is None:
                    break
                active.add(pool.submit(_execute_claimed, run_id, worker_id))

            if active:
                wait(active, timeout=poll_seconds, return_when=FIRST_COMPLETED)
            else:
                time.sleep(poll_seconds)

        # Allow in-flight native stages to finish during graceful shutdown.
        # If the process is forcibly stopped, the stale lease is recovered and
        # the next worker resumes from the durable archive/stage checkpoint.
        for future in active:
            future.result()


if __name__ == "__main__":
    main()
