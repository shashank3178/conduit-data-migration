"""Idempotent schema upgrade for the native dump/restore pipeline.

Run from backend with the project's virtual environment:
    python -m scripts.migrate_native_pipeline_schema

This is deliberately idempotent so it can safely be used on installations whose
Alembic head differs across deployed branches. The next consolidated Alembic
revision should absorb these statements after branch histories are reconciled.
"""
from sqlalchemy import create_engine, text

from app.core.config import settings


STATEMENTS = [
    "ALTER TABLE migration_runs ADD COLUMN IF NOT EXISTS pipeline_version varchar(32) NOT NULL DEFAULT 'row_copy'",
    "ALTER TABLE migration_runs ADD COLUMN IF NOT EXISTS stage varchar(32) NOT NULL DEFAULT 'queued'",
    "ALTER TABLE migration_runs ADD COLUMN IF NOT EXISTS stage_attempt integer NOT NULL DEFAULT 0",
    "ALTER TABLE migration_runs ADD COLUMN IF NOT EXISTS stage_started_at timestamptz",
    "ALTER TABLE migration_runs ADD COLUMN IF NOT EXISTS stage_finished_at timestamptz",
    "ALTER TABLE migration_runs ADD COLUMN IF NOT EXISTS cancel_requested_at timestamptz",
    "ALTER TABLE migration_runs ADD COLUMN IF NOT EXISTS source_size_bytes bigint NOT NULL DEFAULT 0",
    "ALTER TABLE migration_runs ADD COLUMN IF NOT EXISTS archive_size_bytes bigint NOT NULL DEFAULT 0",
    "ALTER TABLE migration_runs ADD COLUMN IF NOT EXISTS restored_size_bytes bigint NOT NULL DEFAULT 0",
    "ALTER TABLE migration_runs ADD COLUMN IF NOT EXISTS dump_duration_ms bigint NOT NULL DEFAULT 0",
    "ALTER TABLE migration_runs ADD COLUMN IF NOT EXISTS restore_duration_ms bigint NOT NULL DEFAULT 0",
    "ALTER TABLE migration_runs ADD COLUMN IF NOT EXISTS dump_throughput_mib_s double precision",
    "ALTER TABLE migration_runs ADD COLUMN IF NOT EXISTS restore_throughput_mib_s double precision",
    "ALTER TABLE migration_runs ADD COLUMN IF NOT EXISTS artifact_id uuid",
    """
    CREATE TABLE IF NOT EXISTS migration_run_stages (
        id uuid PRIMARY KEY,
        run_id uuid NOT NULL REFERENCES migration_runs(id) ON DELETE CASCADE,
        stage varchar(32) NOT NULL,
        status varchar(20) NOT NULL DEFAULT 'queued',
        attempt integer NOT NULL DEFAULT 1,
        started_at timestamptz,
        finished_at timestamptz,
        heartbeat_at timestamptz,
        exit_code integer,
        error_code varchar(80),
        error_message text,
        metrics jsonb NOT NULL DEFAULT '{}'::jsonb,
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS migration_artifacts (
        id uuid PRIMARY KEY,
        run_id uuid NOT NULL UNIQUE REFERENCES migration_runs(id) ON DELETE CASCADE,
        storage_uri text NOT NULL,
        archive_format varchar(20) NOT NULL DEFAULT 'directory',
        state varchar(20) NOT NULL DEFAULT 'writing',
        bytes bigint NOT NULL DEFAULT 0,
        checksum_sha256 varchar(64),
        manifest jsonb NOT NULL DEFAULT '{}'::jsonb,
        created_at timestamptz NOT NULL DEFAULT now(),
        completed_at timestamptz,
        expires_at timestamptz,
        cleanup_state varchar(20) NOT NULL DEFAULT 'retained'
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_migration_run_stages_run ON migration_run_stages(run_id, created_at)",
    "CREATE INDEX IF NOT EXISTS ix_migration_run_stages_status ON migration_run_stages(status, heartbeat_at)",
    "CREATE INDEX IF NOT EXISTS ix_migration_artifacts_run ON migration_artifacts(run_id)",
    "CREATE INDEX IF NOT EXISTS ix_migration_artifacts_state ON migration_artifacts(state, expires_at)",
]


def main() -> None:
    engine = create_engine(settings.database_url, pool_pre_ping=True)
    try:
        with engine.begin() as connection:
            for statement in STATEMENTS:
                connection.execute(text(statement))
    finally:
        engine.dispose()
    print("Native migration pipeline schema is ready.")


if __name__ == "__main__":
    main()
