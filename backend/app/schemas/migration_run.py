import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

RunStatus = Literal["queued", "running", "completed", "failed", "cancel_requested", "cancelled", "partially_failed"]
PipelineVersion = Literal["pg_dump_restore_v1", "pgcopydb_stream_v1"]
ConflictPolicy = Literal["fail", "replace"]
OwnershipMode = Literal["current_user", "preserve"]
PrivilegeMode = Literal["omit", "preserve"]
WriteStrategy = Literal["INSERT_ONLY", "UPSERT"]


class MigrationRunCreate(BaseModel):
    batch_size: int = Field(default=1000, ge=100, le=10000)
    write_strategy: WriteStrategy = "INSERT_ONLY"
    max_retries: int = Field(default=3, ge=0, le=10)
    pipeline_version: PipelineVersion = "pg_dump_restore_v1"
    conflict_policy: ConflictPolicy = "fail"
    ownership_mode: OwnershipMode = "current_user"
    privilege_mode: PrivilegeMode = "omit"
    table_jobs: int = Field(default=0, ge=0, le=64)
    index_jobs: int = Field(default=0, ge=0, le=64)
    split_tables_larger_than_bytes: int = Field(default=10737418240, ge=0, le=1099511627776)


class MigrationRunTableResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    plan_table_id: uuid.UUID
    source_schema: str
    source_table: str
    destination_schema: str
    destination_table: str
    status: str
    total_rows: int
    migrated_rows: int
    inserted_rows: int
    updated_rows: int
    skipped_rows: int
    failed_rows: int
    retry_count: int
    validation_status: str
    mismatch_rows: int
    error_message: str | None


class MigrationRowErrorResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    run_table_id: uuid.UUID
    source_key: dict
    error_type: str
    error_message: str
    attempts: int
    created_at: datetime
    resolved_at: datetime | None


class MigrationRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    project_id: uuid.UUID
    plan_id: uuid.UUID
    status: RunStatus
    batch_size: int
    write_strategy: WriteStrategy
    max_retries: int
    total_tables: int
    completed_tables: int
    total_rows: int
    migrated_rows: int
    inserted_rows: int
    updated_rows: int
    skipped_rows: int
    failed_rows: int
    validation_status: str
    mismatch_rows: int
    heartbeat_at: datetime | None
    error_message: str | None
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime

    pipeline_version: str = "pg_dump_restore_v1"
    stage: str = "queued"
    stage_attempt: int = 0
    source_size_bytes: int = 0
    archive_size_bytes: int = 0
    restored_size_bytes: int = 0
    dump_duration_ms: int = 0
    restore_duration_ms: int = 0
    dump_throughput_mib_s: float | None = None
    restore_throughput_mib_s: float | None = None
    artifact_id: uuid.UUID | None = None
    worker_id: str | None = None

class MigrationRunEventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    run_table_id: uuid.UUID | None
    event_type: str
    details: dict
    created_at: datetime
