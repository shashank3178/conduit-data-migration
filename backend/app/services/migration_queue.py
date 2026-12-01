"""Metadata-PostgreSQL queue leasing and stale-worker recovery."""
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.db.session import SessionLocal
from app.models.migration_run import MigrationRun, MigrationRunEvent


def claim_next_run(worker_id: str | None = None):
    """Atomically lease one queued migration using SKIP LOCKED."""
    with SessionLocal() as db:
        run = db.execute(
            select(MigrationRun)
            .where(MigrationRun.status == "queued")
            .order_by(MigrationRun.created_at)
            .with_for_update(skip_locked=True)
            .limit(1)
        ).scalar_one_or_none()
        if run is None:
            return None
        run.status = "running"
        run.worker_id = worker_id
        run.heartbeat_at = datetime.now(UTC)
        db.add(MigrationRunEvent(
            run_id=run.id,
            event_type="worker_claimed",
            details={"worker_id": worker_id} if worker_id else {},
        ))
        db.commit()
        return run.id


def recover_stale_runs(stale_after_seconds: int = 600) -> int:
    """Requeue expired leases; stage/artifact checkpoints decide what must rerun."""
    cutoff = datetime.now(UTC) - timedelta(seconds=stale_after_seconds)
    with SessionLocal() as db:
        stale = db.query(MigrationRun).filter(
            MigrationRun.status == "running",
            MigrationRun.heartbeat_at < cutoff,
        ).all()
        for run in stale:
            previous_worker_id = run.worker_id
            run.status = "queued"
            run.worker_id = None
            run.error_message = "Worker heartbeat expired; queued for durable stage recovery."
            db.add(MigrationRunEvent(
                run_id=run.id,
                event_type="worker_lease_expired",
                details={"stage": run.stage, "worker_id": previous_worker_id},
            ))
        db.commit()
        return len(stale)


def fail_retired_legacy_run(run_id) -> None:
    """Do not execute new work through the retired row-copy engine."""
    with SessionLocal() as db:
        run = db.get(MigrationRun, run_id)
        if run is None or run.status != "running":
            return
        now = datetime.now(UTC)
        run.status = "failed"
        run.stage = "failed"
        run.finished_at = now
        run.stage_finished_at = now
        run.error_message = (
            "This queued job uses the retired row-copy pipeline. Create a new migration run "
            "to execute it with the native pg_dump/pg_restore pipeline."
        )
        db.add(MigrationRunEvent(
            run_id=run.id,
            event_type="legacy_pipeline_retired",
            details={"pipeline_version": run.pipeline_version},
        ))
        db.commit()
