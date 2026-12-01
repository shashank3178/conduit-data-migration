"""Durable state and immutable artifacts for pg_dump/pg_restore pipeline.

Revision ID: a9b7c4d2e610
Revises: f6a1b2c3d4e5
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "a9b7c4d2e610"
down_revision: Union[str, None] = "f6a1b2c3d4e5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    additions = [
        sa.Column("pipeline_version", sa.String(32), nullable=False, server_default="row_copy"),
        sa.Column("stage", sa.String(32), nullable=False, server_default="queued"),
        sa.Column("stage_attempt", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("stage_started_at", sa.DateTime(timezone=True)),
        sa.Column("stage_finished_at", sa.DateTime(timezone=True)),
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True)),
        sa.Column("source_size_bytes", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("archive_size_bytes", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("restored_size_bytes", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("dump_duration_ms", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("restore_duration_ms", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("dump_throughput_mib_s", sa.Float()),
        sa.Column("restore_throughput_mib_s", sa.Float()),
        sa.Column("artifact_id", postgresql.UUID(as_uuid=True)),
    ]
    for column in additions:
        op.add_column("migration_runs", column)

    op.create_table(
        "migration_run_stages",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("stage", sa.String(32), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True)),
        sa.Column("exit_code", sa.Integer()),
        sa.Column("error_code", sa.String(80)),
        sa.Column("error_message", sa.Text()),
        sa.Column("metrics", postgresql.JSONB(astext_type=sa.Text()), nullable=False,
                  server_default=sa.text("CAST('{}' AS jsonb)")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(["run_id"], ["migration_runs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_migration_run_stages_run", "migration_run_stages", ["run_id", "created_at"]
    )
    op.create_index(
        "ix_migration_run_stages_status", "migration_run_stages", ["status", "heartbeat_at"]
    )

    op.create_table(
        "migration_artifacts",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("storage_uri", sa.Text(), nullable=False),
        sa.Column("archive_format", sa.String(20), nullable=False, server_default="directory"),
        sa.Column("state", sa.String(20), nullable=False, server_default="writing"),
        sa.Column("bytes", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("checksum_sha256", sa.String(64)),
        sa.Column("manifest", postgresql.JSONB(astext_type=sa.Text()), nullable=False,
                  server_default=sa.text("CAST('{}' AS jsonb)")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("cleanup_state", sa.String(20), nullable=False, server_default="retained"),
        sa.ForeignKeyConstraint(["run_id"], ["migration_runs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_id", name="uq_migration_artifacts_run"),
    )
    op.create_index("ix_migration_artifacts_run", "migration_artifacts", ["run_id"])
    op.create_index(
        "ix_migration_artifacts_state", "migration_artifacts", ["state", "expires_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_migration_artifacts_state", table_name="migration_artifacts")
    op.drop_index("ix_migration_artifacts_run", table_name="migration_artifacts")
    op.drop_table("migration_artifacts")
    op.drop_index("ix_migration_run_stages_status", table_name="migration_run_stages")
    op.drop_index("ix_migration_run_stages_run", table_name="migration_run_stages")
    op.drop_table("migration_run_stages")
    for column in (
        "artifact_id", "restore_throughput_mib_s", "dump_throughput_mib_s",
        "restore_duration_ms", "dump_duration_ms", "restored_size_bytes",
        "archive_size_bytes", "source_size_bytes", "cancel_requested_at",
        "stage_finished_at", "stage_started_at", "stage_attempt", "stage",
        "pipeline_version",
    ):
        op.drop_column("migration_runs", column)
