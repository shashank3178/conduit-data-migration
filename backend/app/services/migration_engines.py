"""Migration-engine contracts and deterministic engine dispatch.

Engines own execution; the orchestrator owns durable queueing, engine selection,
and shared worker lifecycle. Add new engines here without coupling the worker
to engine-specific implementation modules.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class MigrationRequest:
    run_id: uuid.UUID
    worker_id: str | None = None


class MigrationEngine(Protocol):
    engine_id: str

    def execute(self, request: MigrationRequest) -> None: ...


@dataclass(frozen=True)
class EngineCapabilities:
    full_database: bool
    selective_tables: bool
    cross_major_version: bool
    destination_conflicts: tuple[str, ...]
    column_mapping: bool = False
    change_data_capture: bool = False


ENGINE_CAPABILITIES = {
    "pgcopydb_stream_v1": EngineCapabilities(\n        full_database=True,\n        selective_tables=False,\n        cross_major_version=True,\n        destination_conflicts=("fail", "replace"),\n    ),\n    "pg_dump_restore_v1": EngineCapabilities(
        full_database=True,
        selective_tables=False,
        cross_major_version=True,
        destination_conflicts=("fail", "replace"),
    ),
}


def select_engine(
    requested_engine: str | None,
    *,
    full_database: bool = True,
    selective_tables: bool = False,
    cross_major_version: bool = False,
    conflict_policy: str = "fail",
) -> str:
    """Resolve an explicitly requested engine or the current safe default.

    Future engines register capabilities here; unsupported requirements fail
    with an actionable message rather than silently selecting the wrong path.
    """
    engine_id = requested_engine or "pg_dump_restore_v1"
    capabilities = ENGINE_CAPABILITIES.get(engine_id)
    if capabilities is None:
        raise ValueError(f"Unknown or unavailable migration engine: {engine_id}")
    if selective_tables and not capabilities.selective_tables:
        raise ValueError(f"{engine_id} migrates the complete database and cannot perform selective-table migration.")
    if cross_major_version and not capabilities.cross_major_version:
        raise ValueError(f"{engine_id} does not support this source/destination version combination.")
    if conflict_policy not in capabilities.destination_conflicts:
        raise ValueError(f"{engine_id} does not support destination conflict policy '{conflict_policy}'.")
    if full_database and not capabilities.full_database:
        raise ValueError(f"{engine_id} cannot migrate a complete database.")
    return engine_id


class NativeArchiveEngine:
    engine_id = "pg_dump_restore_v1"

    def execute(self, request: MigrationRequest) -> None:
        from app.services.native_migration_pipeline import execute_native_run

        execute_native_run(request.run_id, worker_id=request.worker_id)


class PgcopydbStreamingEngine:
    engine_id = "pgcopydb_stream_v1"

    def execute(self, request: MigrationRequest) -> None:
        from app.services.pgcopydb_pipeline import execute_pgcopydb_run

        execute_pgcopydb_run(request.run_id, worker_id=request.worker_id)


ENGINE_ADAPTERS: dict[str, MigrationEngine] = {
    "pg_dump_restore_v1": NativeArchiveEngine(),
    "pgcopydb_stream_v1": PgcopydbStreamingEngine(),
}


def is_supported_engine(engine_id: str | None) -> bool:
    return bool(engine_id and engine_id in ENGINE_ADAPTERS)


def execute_migration_run(engine_id: str, run_id: uuid.UUID, worker_id: str | None = None) -> None:
    """Dispatch a durable run to its registered engine implementation."""
    adapter = ENGINE_ADAPTERS.get(engine_id)
    if adapter is None:
        raise ValueError(f"Migration engine '{engine_id}' is not registered.")
    adapter.execute(MigrationRequest(run_id=run_id, worker_id=worker_id))
