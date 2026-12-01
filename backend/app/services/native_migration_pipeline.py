"""Durable pg_dump -> local/shared artifact -> pg_restore worker pipeline.

This engine intentionally does not import or call the legacy row-copy executor.
It reuses the existing authenticated plan and encrypted connection records.
"""
from __future__ import annotations

import hashlib
import logging
import os
import shlex
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from sqlalchemy.orm import Session

from app.db.session import SessionLocal
from app.models.connection import DatabaseConnection
from app.models.migration_pipeline import MigrationArtifact, MigrationRunStage
from app.models.migration_plan import MigrationPlan, MigrationPlanTable
from app.models.migration_run import MigrationRun, MigrationRunEvent
from app.services.connection_service import decrypt_password
from app.services.postgres_archive import (
    DumpOptions,
    PostgreSQLTarget,
    RestoreOptions,
    build_pg_dump_args,
    build_pg_restore_args,
)
from app.services.postgres_tools import (
    PostgreSQLCredentials,
    PostgreSQLToolCancelled,
    resolve_postgres_toolchain,
    run_postgres_tool,
)

logger = logging.getLogger(__name__)
PIPELINE_VERSION = "pg_dump_restore_v1"


def _event(db: Session, run: MigrationRun, event_type: str, **details) -> None:
    db.add(MigrationRunEvent(run_id=run.id, event_type=event_type, details=details))


def _credentials(record: DatabaseConnection) -> PostgreSQLCredentials:
    return PostgreSQLCredentials(
        host=record.host, port=record.port, database=record.database,
        username=record.username, password=decrypt_password(record.password_encrypted),
        sslmode=record.sslmode,
    )


def _target(record: DatabaseConnection) -> PostgreSQLTarget:
    return PostgreSQLTarget(
        host=record.host, port=record.port, database=record.database, username=record.username,
    )


def _artifact_root() -> Path:
    configured = os.getenv("CONDUIT_ARTIFACT_ROOT")
    root = Path(configured) if configured else Path(__file__).resolve().parents[2] / "storage" / "migration-artifacts"
    root.mkdir(parents=True, exist_ok=True)
    try:
        root.chmod(0o700)
    except OSError:
        pass
    return root


def _cancel_requested(run_id: uuid.UUID) -> bool:
    with SessionLocal() as db:
        run = db.get(MigrationRun, run_id)
        return run is None or run.status in {"cancel_requested", "cancelled"} or run.cancel_requested_at is not None


def _assert_not_cancelled(run_id: uuid.UUID) -> None:
    if _cancel_requested(run_id):
        raise PostgreSQLToolCancelled("Migration run cancellation was requested.")


def _stage_start(db: Session, run: MigrationRun, stage: str) -> MigrationRunStage:
    run = db.get(MigrationRun, run.id)
    now = datetime.now(UTC)
    previous = db.query(MigrationRunStage).filter_by(run_id=run.id, stage=stage, status="running").all()
    for item in previous:
        item.status = "interrupted"
        item.finished_at = now
        item.error_code = "WORKER_INTERRUPTED"
    attempt = (db.query(MigrationRunStage).filter_by(run_id=run.id, stage=stage).count() or 0) + 1
    record = MigrationRunStage(
        run_id=run.id, stage=stage, status="running", attempt=attempt,
        started_at=now, heartbeat_at=now, metrics={},
    )
    db.add(record)
    run.stage = stage
    run.stage_attempt = attempt
    run.stage_started_at = now
    run.stage_finished_at = None
    run.heartbeat_at = now
    _event(db, run, "pipeline_stage_started", stage=stage, attempt=attempt)
    db.commit()
    db.refresh(record)
    return record


def _stage_finish(db: Session, run: MigrationRun, stage_record: MigrationRunStage, *, metrics=None, exit_code=0) -> None:
    run = db.get(MigrationRun, run.id)
    now = datetime.now(UTC)
    stage_record.status = "completed"
    stage_record.finished_at = now
    stage_record.heartbeat_at = now
    stage_record.exit_code = exit_code
    stage_record.metrics = metrics or {}
    run.stage_finished_at = now
    run.heartbeat_at = now
    _event(db, run, "pipeline_stage_completed", stage=stage_record.stage, metrics=stage_record.metrics)
    db.commit()


def _start_stage(run_id: uuid.UUID, stage: str) -> MigrationRunStage:
    with SessionLocal() as db:
        run = db.get(MigrationRun, run_id)
        if run is None:
            raise ValueError("Migration run no longer exists.")
        return _stage_start(db, run, stage)


def _finish_stage(run_id: uuid.UUID, stage_record: MigrationRunStage, *, metrics=None) -> None:
    with SessionLocal() as db:
        run = db.get(MigrationRun, run_id)
        stage = db.get(MigrationRunStage, stage_record.id)
        if run is None or stage is None:
            raise ValueError("Migration stage record disappeared before completion.")
        _stage_finish(db, run, stage, metrics=metrics)


def _stage_fail(run_id: uuid.UUID, stage_record: MigrationRunStage | None, exc: Exception) -> None:
    with SessionLocal() as db:
        run = db.get(MigrationRun, run_id)
        if run is None:
            return
        now = datetime.now(UTC)
        if stage_record:
            current = db.get(MigrationRunStage, stage_record.id)
            if current and current.status == "running":
                current.status = "cancelled" if isinstance(exc, PostgreSQLToolCancelled) else "failed"
                current.finished_at = now
                current.error_code = type(exc).__name__[:80]
                current.error_message = getattr(exc, "stderr_tail", "")[-8000:] or str(exc)[:1200]
                current.exit_code = getattr(exc, "exit_code", None)
        if isinstance(exc, PostgreSQLToolCancelled) or run.status == "cancel_requested":
            run.status = "cancelled"
            run.stage = "cancelled"
        else:
            run.status = "failed"
            run.stage = "failed"
            run.error_message = f"{type(exc).__name__}: {str(exc)[:1000]}"
        run.finished_at = now
        run.stage_finished_at = now
        run.heartbeat_at = now
        _event(db, run, "pipeline_cancelled" if run.status == "cancelled" else "pipeline_failed",
               stage=run.stage, error_type=type(exc).__name__)
        db.commit()



def _run_restore_policies(run_id: uuid.UUID) -> dict[str, str]:
    """Read immutable per-run restore policies; old records use safe defaults."""
    with SessionLocal() as db:
        event = db.query(MigrationRunEvent).filter_by(
            run_id=run_id, event_type="run_queued"
        ).order_by(MigrationRunEvent.created_at.desc()).first()
        details = event.details or {} if event else {}
    policies = {
        "conflict_policy": str(details.get("conflict_policy") or os.getenv("CONDUIT_RESTORE_CONFLICT_POLICY", "fail")).lower(),
        "ownership_mode": str(details.get("ownership_mode") or "current_user").lower(),
        "privilege_mode": str(details.get("privilege_mode") or "omit").lower(),
    }
    allowed = {
        "conflict_policy": {"fail", "replace"},
        "ownership_mode": {"current_user", "preserve"},
        "privilege_mode": {"omit", "preserve"},
    }
    for key, choices in allowed.items():
        if policies[key] not in choices:
            raise ValueError(f"Unsupported native restore {key}: {policies[key]}")
    return policies

def _preflight(source_record: DatabaseConnection, destination_record: DatabaseConnection, conflict_policy: str = "fail", ownership_mode: str = "current_user", privilege_mode: str = "omit") -> dict:
    conflict_policy = conflict_policy.strip().lower()
    if conflict_policy not in {"fail", "replace"}:
        raise ValueError(
            "CONDUIT_RESTORE_CONFLICT_POLICY must be 'fail' or 'replace'. "
            "Dependency-safe 'skip' is not implemented."
        )
    if source_record.id == destination_record.id:
        raise ValueError("Source and destination connections must be different.")
    if (
        source_record.host == destination_record.host
        and source_record.port == destination_record.port
        and source_record.database == destination_record.database
    ):
        raise ValueError("Source and destination point to the same PostgreSQL database.")

    with psycopg.connect(
        host=source_record.host, port=source_record.port, dbname=source_record.database,
        user=source_record.username, password=decrypt_password(source_record.password_encrypted),
        sslmode=source_record.sslmode, connect_timeout=10, application_name="Conduit native preflight",
    ) as source:
        source_info = source.execute("""
            SELECT current_setting('server_version_num')::int,
                   current_setting('server_encoding'),
                   (SELECT datcollate FROM pg_database WHERE datname=current_database()),
                   pg_database_size(current_database())
        """).fetchone()
        unreadable_tables = int(source.execute("""
            SELECT count(*) FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p', 'm')
              AND n.nspname NOT IN ('pg_catalog', 'information_schema')
              AND n.nspname NOT LIKE 'pg_%'
              AND NOT has_table_privilege(c.oid, 'SELECT')
        """).fetchone()[0])
        unreadable_sequences = int(source.execute("""
            SELECT count(*) FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind = 'S'
              AND n.nspname NOT IN ('pg_catalog', 'information_schema')
              AND CASE WHEN c.relkind = 'S' THEN NOT has_sequence_privilege(c.oid, 'SELECT') ELSE false END
        """).fetchone()[0])
        foreign_tables = int(source.execute("""
            SELECT count(*) FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind = 'f'
              AND n.nspname NOT IN ('pg_catalog', 'information_schema')
        """).fetchone()[0])
        source_extensions = dict(source.execute(
            "SELECT extname, extversion FROM pg_extension ORDER BY extname"
        ).fetchall())
        source_schemas = {
            row[0] for row in source.execute("""
                SELECT nspname FROM pg_namespace
                WHERE nspname NOT IN ('pg_catalog', 'information_schema')
                  AND nspname NOT LIKE 'pg_%'
            """).fetchall()
        }
        source_object_schemas = {
            row[0] for row in source.execute("""
                SELECT DISTINCT n.nspname
                FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
                  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
                  AND n.nspname NOT LIKE 'pg_%'
                  AND NOT EXISTS (
                    SELECT 1 FROM pg_depend d
                    WHERE d.classid = 'pg_class'::regclass
                      AND d.objid = c.oid AND d.deptype = 'e'
                  )
                UNION
                SELECT DISTINCT n.nspname
                FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                  AND NOT EXISTS (
                    SELECT 1 FROM pg_depend d
                    WHERE d.classid = 'pg_proc'::regclass
                      AND d.objid = p.oid AND d.deptype = 'e'
                  )
                UNION
                SELECT DISTINCT n.nspname
                FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
                WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                  AND t.typtype IN ('c', 'd', 'e', 'r')
                  AND NOT EXISTS (
                    SELECT 1 FROM pg_depend d
                    WHERE d.classid = 'pg_type'::regclass
                      AND d.objid = t.oid AND d.deptype = 'e'
                  )
            """).fetchall()
        }
        role_dependencies = source.execute("""
            SELECT DISTINCT r.rolname, d.deptype
            FROM pg_shdepend d
            JOIN pg_roles r ON r.oid = d.refobjid
            WHERE d.refclassid = 'pg_authid'::regclass
              AND d.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
              AND d.deptype IN ('o', 'a')
              AND r.rolname NOT LIKE 'pg_%'
        """).fetchall()
        source_owner_roles = {name for name, dependency in role_dependencies if dependency == 'o'}
        source_acl_roles = {name for name, dependency in role_dependencies if dependency == 'a'}
        source_referenced_roles = source_owner_roles | source_acl_roles
        source_capacity = source.execute("""
            SELECT current_setting('max_connections')::int,
                   (SELECT count(*)::int FROM pg_stat_activity),
                   current_setting('superuser_reserved_connections')::int
        """).fetchone()


    with psycopg.connect(
        host=destination_record.host, port=destination_record.port, dbname=destination_record.database,
        user=destination_record.username, password=decrypt_password(destination_record.password_encrypted),
        sslmode=destination_record.sslmode, connect_timeout=10, application_name="Conduit native preflight",
    ) as destination:
        destination_info = destination.execute("""
            SELECT current_setting('server_version_num')::int,
                   current_setting('server_encoding'),
                   (SELECT datcollate FROM pg_database WHERE datname=current_database()),
                   pg_database_size(current_database()),
                   (
                     (SELECT count(*) FROM pg_class c
                      JOIN pg_namespace n ON n.oid = c.relnamespace
                      WHERE c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
                        AND n.nspname NOT IN ('pg_catalog', 'information_schema')
                        AND n.nspname NOT LIKE 'pg_%'
                        AND NOT EXISTS (
                          SELECT 1 FROM pg_depend d
                          WHERE d.classid = 'pg_class'::regclass
                            AND d.objid = c.oid AND d.deptype = 'e'
                        ))
                     +
                     (SELECT count(*) FROM pg_namespace n
                      WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'public')
                        AND n.nspname NOT LIKE 'pg_%'
                        AND NOT EXISTS (SELECT 1 FROM pg_extension e WHERE e.extnamespace = n.oid))
                     +
                     (SELECT count(*) FROM pg_type t
                      JOIN pg_namespace n ON n.oid = t.typnamespace
                      WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                        AND t.typtype IN ('c', 'd', 'e', 'r')
                        AND NOT EXISTS (
                          SELECT 1 FROM pg_depend d
                          WHERE d.classid = 'pg_type'::regclass
                            AND d.objid = t.oid AND d.deptype = 'e'
                        ))
                     +
                     (SELECT count(*) FROM pg_proc p
                      JOIN pg_namespace n ON n.oid = p.pronamespace
                      WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                        AND NOT EXISTS (
                          SELECT 1 FROM pg_depend d
                          WHERE d.classid = 'pg_proc'::regclass
                            AND d.objid = p.oid AND d.deptype = 'e'
                        ))
                   )::bigint,
                   has_database_privilege(current_user, current_database(), 'CREATE'),
                   has_schema_privilege(current_user, 'public', 'CREATE')
        """).fetchone()
        installed_extensions = dict(destination.execute(
            "SELECT extname, extversion FROM pg_extension ORDER BY extname"
        ).fetchall())
        destination_role_membership = {
            row[0]: bool(row[1]) for row in destination.execute("""
                SELECT rolname, pg_has_role(current_user, oid, 'MEMBER')
                FROM pg_roles
            """).fetchall()
        }
        destination_roles = set(destination_role_membership)
        destination_schema_rights = {
            row[0]: bool(row[1]) for row in destination.execute("""
                SELECT n.nspname, has_schema_privilege(current_user, n.oid, 'CREATE')
                FROM pg_namespace n
                WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                  AND n.nspname NOT LIKE 'pg_%'
            """).fetchall()
        }
        target_is_superuser = bool(destination.execute(
            "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
        ).fetchone()[0])
        extension_versions_query = (
            "SELECT name, version, trusted FROM pg_available_extension_versions"
            if destination_info[0] >= 130000
            else "SELECT name, version, false AS trusted FROM pg_available_extension_versions"
        )
        available_extensions = {
            (name, version): bool(trusted)
            for name, version, trusted in destination.execute(extension_versions_query).fetchall()
        }
        destination_capacity = destination.execute("""
            SELECT current_setting('max_connections')::int,
                   (SELECT count(*)::int FROM pg_stat_activity),
                   current_setting('superuser_reserved_connections')::int
        """).fetchone()

    compatibility_warnings = []
    if source_info[1] != destination_info[1]:
        compatibility_warnings.append(
            f"Database encoding differs ({source_info[1]} -> {destination_info[1]}). "
            "PostgreSQL converts text during restore; characters not representable at the destination will fail restore."
        )
    if source_info[2] != destination_info[2]:
        compatibility_warnings.append(
            f"Database collation differs ({source_info[2]} -> {destination_info[2]}). "
            "String ordering and comparison semantics may differ after migration."
        )
    if unreadable_tables:
        raise ValueError(f"Source role cannot SELECT from {unreadable_tables} regular table(s); pg_dump requires read access.")
    if unreadable_sequences:
        raise ValueError(f"Source role cannot SELECT from {unreadable_sequences} sequence(s); pg_dump requires sequence access.")
    if foreign_tables:
        raise ValueError(
            f"Source database contains {foreign_tables} foreign table(s). Foreign table data is not included by default; "
            "detach or separately migrate foreign data before using the native archive pipeline."
        )
    missing_schemas = sorted(source_schemas - set(destination_schema_rights))
    schemas_without_create = sorted(
        schema for schema in source_object_schemas
        if schema in destination_schema_rights and not destination_schema_rights[schema]
    )
    if schemas_without_create:
        raise ValueError(
            "Destination role lacks CREATE privilege on source schemas: "
            + ", ".join(schemas_without_create[:30])
        )
    if missing_schemas and not destination_info[5]:
        raise ValueError(
            "Destination role needs CREATE privilege on the database to create source schemas: "
            + ", ".join(missing_schemas[:30])
        )
    incompatible_extensions = []
    for name, version in source_extensions.items():
        installed_version = installed_extensions.get(name)
        if installed_version and installed_version != version:
            incompatible_extensions.append(f"{name} target={installed_version}, source={version}")
        elif not installed_version:
            trusted = available_extensions.get((name, version))
            if trusted is None:
                incompatible_extensions.append(f"{name} ({version}) package/version unavailable")
            elif not trusted and not target_is_superuser:
                incompatible_extensions.append(f"{name} ({version}) requires a superuser to install")
    if incompatible_extensions:
        raise ValueError(
            "Destination extension prerequisites are not satisfied: "
            + ", ".join(incompatible_extensions)
        )
    if not destination_info[6]:
        raise ValueError("Destination role requires CREATE privilege on the public schema.")
    if ownership_mode == "preserve" or privilege_mode == "preserve":
        required_roles = set()
        if ownership_mode == "preserve":
            required_roles.update(source_owner_roles)
        if privilege_mode == "preserve":
            required_roles.update(source_acl_roles)
        missing_roles = sorted(required_roles - destination_roles)
        if missing_roles:
            raise ValueError(
                "Ownership/privilege preservation requires these source roles to exist on the destination: "
                + ", ".join(missing_roles[:30])
            )
        if ownership_mode == "preserve" and not target_is_superuser:
            roles_without_membership = sorted(
                role for role in source_owner_roles
                if not destination_role_membership.get(role, False)
            )
            if roles_without_membership:
                raise ValueError(
                    "Destination account cannot assume these source owner roles: "
                    + ", ".join(roles_without_membership[:30])
                )
    return {
        "source_server_version_num": source_info[0],
        "destination_server_version_num": destination_info[0],
        "source_encoding": source_info[1],
        "destination_encoding": destination_info[1],
        "source_collation": source_info[2],
        "destination_collation": destination_info[2],
        "source_size_bytes": int(source_info[3]),
        "source_database_size_bytes": int(source_info[3]),
        "destination_initial_size_bytes": int(destination_info[3]),
        "destination_user_objects": int(destination_info[4]),
        "source_tables_without_select": unreadable_tables,
        "source_sequences_without_select": unreadable_sequences,
        "source_foreign_tables": foreign_tables,
        "source_extensions": source_extensions,
        "source_schemas": sorted(source_schemas),
        "source_object_schemas": sorted(source_object_schemas),
        "destination_schemas_without_create": schemas_without_create,
        "compatibility_warnings": compatibility_warnings,
        "source_referenced_roles": sorted(source_referenced_roles),
        "missing_destination_roles": sorted(source_referenced_roles - destination_roles),
        "ownership_mode": ownership_mode,
        "privilege_mode": privilege_mode,
        "destination_create_privilege": bool(destination_info[5]),
        "destination_public_schema_create_privilege": bool(destination_info[6]),
        "destination_is_superuser": target_is_superuser,
        "source_connections_free": max(0, source_capacity[0] - source_capacity[1] - source_capacity[2]),
        "destination_connections_free": max(0, destination_capacity[0] - destination_capacity[1] - destination_capacity[2]),
    }


def _archive_manifest(path: Path, cancel_check=None) -> tuple[int, str, dict]:
    files = sorted(p for p in path.rglob("*") if p.is_file())
    if not files:
        raise RuntimeError("pg_dump returned successfully but the archive directory is empty.")

    cancel_state = {"last_check": 0.0, "cancelled": False}
    cancel_lock = threading.Lock()

    def should_cancel() -> bool:
        if not cancel_check:
            return False
        now = time.monotonic()
        if now - cancel_state["last_check"] >= 5:
            with cancel_lock:
                now = time.monotonic()
                if now - cancel_state["last_check"] >= 5:
                    cancel_state["cancelled"] = bool(cancel_check())
                    cancel_state["last_check"] = now
        return cancel_state["cancelled"]

    def hash_file(file_path: Path) -> tuple[str, int, str]:
        if should_cancel():
            raise PostgreSQLToolCancelled("Archive processing was cancelled.")
        file_hash = hashlib.sha256()
        size = 0
        with file_path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
                size += len(chunk)
                file_hash.update(chunk)
                if should_cancel():
                    raise PostgreSQLToolCancelled("Archive processing was cancelled.")
        return file_path.relative_to(path).as_posix(), size, file_hash.hexdigest()

    workers = max(1, min(16, int(os.getenv("CONDUIT_ARTIFACT_CHECKSUM_WORKERS", "4"))))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="conduit-artifact-hash") as pool:
        hashed_files = list(pool.map(hash_file, files))

    digest = hashlib.sha256()
    total = 0
    entries = []
    for relative, size, file_checksum in hashed_files:
        total += size
        digest.update(relative.encode("utf-8"))
        digest.update(bytes([0]))
        digest.update(size.to_bytes(8, "big"))
        digest.update(bytes.fromhex(file_checksum))
        entries.append({"path": relative, "bytes": size, "sha256": file_checksum})

    manifest = {"format": "directory", "files": entries, "file_count": len(entries), "bytes": total}
    return total, digest.hexdigest(), manifest


def _verify_artifact(path: Path, artifact: MigrationArtifact, cancel_check=None) -> None:
    if not path.is_dir():
        raise RuntimeError("Completed migration archive is missing from its configured artifact storage.")
    actual_bytes, actual_checksum, _manifest = _archive_manifest(path, cancel_check=cancel_check)
    if actual_bytes != artifact.bytes or actual_checksum != artifact.checksum_sha256:
        raise RuntimeError("Migration archive integrity check failed; artifact size or SHA-256 checksum differs from its manifest.")




def _build_restore_toc_list(
    archive_path: Path,
    destination_record: DatabaseConnection,
    destination_credentials: PostgreSQLCredentials,
    run_id: uuid.UUID,
    pg_restore_executable: str | None = None,
) -> Path:
    """Exclude CREATE SCHEMA/EXTENSION entries already present at the target.

    This lets pg_restore reuse common provider-created schemas (notably public)
    and already-installed compatible extensions without touching their contents.
    Other object-name collisions remain errors under the default fail policy.
    """
    listing = _run_tool(
        "pg_restore", ["--list", str(archive_path)], destination_credentials, run_id,
        executable=pg_restore_executable,
    ).stdout
    with psycopg.connect(
        host=destination_record.host, port=destination_record.port,
        dbname=destination_record.database, user=destination_record.username,
        password=decrypt_password(destination_record.password_encrypted),
        sslmode=destination_record.sslmode, connect_timeout=10,
        application_name="Conduit restore conflict inspection",
    ) as destination:
        schemas = {
            row[0] for row in destination.execute(
                "SELECT nspname FROM pg_namespace WHERE nspname NOT LIKE 'pg_%' AND nspname <> 'information_schema'"
            ).fetchall()
        }
        extensions = {
            row[0] for row in destination.execute("SELECT extname FROM pg_extension").fetchall()
        }
    filtered = []
    for line in listing.splitlines():
        try:
            fields = shlex.split(line)
        except ValueError:
            filtered.append(line)
            continue
        object_type_index = next(
            (index for index, value in enumerate(fields) if value in {"SCHEMA", "EXTENSION"}),
            None,
        )
        if object_type_index is not None and object_type_index + 2 < len(fields):
            object_type = fields[object_type_index]
            object_name = fields[object_type_index + 2]
            if (object_type == "SCHEMA" and object_name in schemas) or (
                object_type == "EXTENSION" and object_name in extensions
            ):
                continue
        filtered.append(line)
    toc_path = archive_path.parent / f"restore-{run_id}-toc.list"
    toc_path.write_text("\\n".join(filtered) + "\\n", encoding="utf-8")
    return toc_path


def _catalog_snapshot(record: DatabaseConnection) -> dict[str, set[tuple]]:
    """Return a bounded catalog-only signature; no table data is scanned."""
    with psycopg.connect(
        host=record.host, port=record.port, dbname=record.database,
        user=record.username, password=decrypt_password(record.password_encrypted),
        sslmode=record.sslmode, connect_timeout=10,
        application_name="Conduit native structural validation",
    ) as connection:
        relations = {
            tuple(row) for row in connection.execute("""
                SELECT n.nspname, c.relname, c.relkind
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f', 'i', 'I')
                  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
                  AND n.nspname NOT LIKE 'pg_%'
                  AND NOT EXISTS (
                    SELECT 1 FROM pg_depend d
                    WHERE d.classid = 'pg_class'::regclass
                      AND d.objid = c.oid AND d.deptype = 'e'
                  )
            """).fetchall()
        }
        columns = {
            tuple(row) for row in connection.execute("""
                SELECT n.nspname, c.relname, a.attname, a.attnum,
                       format_type(a.atttypid, a.atttypmod),
                       a.attnotnull
                FROM pg_attribute a
                JOIN pg_class c ON c.oid = a.attrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE a.attnum > 0 AND NOT a.attisdropped
                  AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
                  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
                  AND n.nspname NOT LIKE 'pg_%'
            """).fetchall()
        }
        constraints = {
            tuple(row) for row in connection.execute("""
                SELECT n.nspname, c.relname, con.conname, con.contype
                FROM pg_constraint con
                JOIN pg_class c ON c.oid = con.conrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                  AND n.nspname NOT LIKE 'pg_%'
            """).fetchall()
        }
        routines = {
            tuple(row) for row in connection.execute("""
                SELECT n.nspname, p.proname,
                       pg_get_function_identity_arguments(p.oid)
                FROM pg_proc p
                JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                  AND NOT EXISTS (
                    SELECT 1 FROM pg_depend d
                    WHERE d.classid = 'pg_proc'::regclass
                      AND d.objid = p.oid AND d.deptype = 'e'
                  )
            """).fetchall()
        }
        types = {
            tuple(row) for row in connection.execute("""
                SELECT n.nspname, t.typname, t.typtype
                FROM pg_type t
                JOIN pg_namespace n ON n.oid = t.typnamespace
                WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                  AND t.typtype IN ('c', 'd', 'e', 'r')
                  AND NOT EXISTS (
                    SELECT 1 FROM pg_depend d
                    WHERE d.classid = 'pg_type'::regclass
                      AND d.objid = t.oid AND d.deptype = 'e'
                  )
            """).fetchall()
        }
    return {
        "relations": relations,
        "columns": columns,
        "constraints": constraints,
        "routines": routines,
        "types": types,
    }


def _validate_restored_database(
    source_record: DatabaseConnection, destination_record: DatabaseConnection
) -> dict:
    """Verify that every source catalog signature exists at the destination."""
    source = _catalog_snapshot(source_record)
    destination = _catalog_snapshot(destination_record)
    missing = {
        category: sorted(source[category] - destination[category])
        for category in source
        if source[category] - destination[category]
    }
    metrics = {
        "source_object_counts": {key: len(value) for key, value in source.items()},
        "destination_object_counts": {key: len(value) for key, value in destination.items()},
        "missing_object_counts": {key: len(value) for key, value in missing.items()},
        "structural_validation": "passed" if not missing else "failed",
    }
    if missing:
        summary = ", ".join(f"{key}={len(value)}" for key, value in metrics["missing_object_counts"].items() if value)
        examples = next(iter(missing.values()))[:5]
        raise ValueError(
            f"Post-restore structural validation found missing or incompatible catalog objects ({summary}). "
            f"Examples: {examples}"
        )
    return metrics


def _selected_tables(db: Session, plan: MigrationPlan) -> list[MigrationPlanTable]:
    candidates = db.query(MigrationPlanTable).filter_by(plan_id=plan.id).order_by(
        MigrationPlanTable.source_schema, MigrationPlanTable.source_table
    ).all()
    # Native archive execution is database-scoped. The plan's table list is
    # discovery metadata only; it must never be treated as a table filter.
    # Keep returning selected rows for run metrics and compatibility with
    # historical plan records, but do not require all tables to be selected.
    return [table for table in candidates if table.selected and table.source_table_type == "table"]


def _server_major(version_num: int) -> int:
    # PostgreSQL 9.x used 9.5/9.6 major releases; PostgreSQL 10+ uses one integer.
    return version_num // 100 if version_num < 100000 else version_num // 10000


def _version_release_major(version: tuple[int, int, int]) -> int:
    return version[0] * 100 + version[1] if version[0] < 10 else version[0]


def _run_tool(tool: str, args: list[str], credentials: PostgreSQLCredentials, run_id: uuid.UUID, *, executable: str | None = None):
    timeout = int(os.getenv("CONDUIT_PG_TOOL_TIMEOUT_SECONDS", "86400"))
    return run_postgres_tool(
        tool, args, credentials, timeout_seconds=max(60, timeout),
        cancel_check=lambda: _cancel_requested(run_id),
        executable=executable,
    )


def execute_native_run(run_id: uuid.UUID, worker_id: str | None = None) -> None:
    """Execute or resume a native pipeline run using its durable artifact checkpoint."""
    stage_record = None
    dump_jobs = max(1, min(32, int(os.getenv("CONDUIT_PG_DUMP_JOBS", "4"))))
    restore_jobs = max(1, min(32, int(os.getenv("CONDUIT_PG_RESTORE_JOBS", "4"))))
    try:
        with SessionLocal() as db:
            run = db.get(MigrationRun, run_id)
            if not run or run.pipeline_version != PIPELINE_VERSION:
                return
            if run.status not in {"queued", "running"}:
                return
            plan = db.get(MigrationPlan, run.plan_id)
            if not plan:
                raise ValueError("Migration plan no longer exists.")
            source_record = db.get(DatabaseConnection, plan.source_connection_id)
            destination_record = db.get(DatabaseConnection, plan.destination_connection_id)
            if not source_record or not destination_record:
                raise ValueError("Source or destination connection no longer exists.")
            _selected_tables(db, plan)
            run.status = "running"
            run.worker_id = worker_id or run.worker_id
            run.started_at = run.started_at or datetime.now(UTC)
            run.heartbeat_at = datetime.now(UTC)
            run.error_message = None
            _event(db, run, "native_pipeline_started", pipeline_version=PIPELINE_VERSION, worker_id=run.worker_id)
            db.commit()
            source_credentials = _credentials(source_record)
            destination_credentials = _credentials(destination_record)
            source_target = _target(source_record)
            destination_target = _target(destination_record)
            artifact = db.query(MigrationArtifact).filter_by(run_id=run.id).one_or_none()
            root = _artifact_root()
            run_dir = root / str(run.id)
            archive_path = Path(artifact.storage_uri) if artifact else run_dir / "archive"
            reuse_completed_artifact = bool(artifact and artifact.state == "completed" and archive_path.is_dir())
            completed_restore = db.query(MigrationRunStage).filter_by(
                run_id=run.id, stage="restore", status="completed"
            ).order_by(MigrationRunStage.created_at.desc()).first()
            completed_validation = db.query(MigrationRunStage).filter_by(
                run_id=run.id, stage="validation", status="completed"
            ).order_by(MigrationRunStage.created_at.desc()).first()
            restore_recovery = db.query(MigrationRunStage).filter(
                MigrationRunStage.run_id == run.id,
                MigrationRunStage.stage == "restore",
                MigrationRunStage.status.in_(["failed", "interrupted", "running"]),
            ).count() > 0 or bool(completed_restore and not completed_validation)
            if completed_restore and completed_validation:
                # Recover a crash after both restore and validation were committed.
                run.status = "completed"
                run.stage = "restore_complete"
                run.validation_status = "passed"
                run.finished_at = run.finished_at or datetime.now(UTC)
                run.heartbeat_at = datetime.now(UTC)
                db.commit()
                return
            restore_already_completed = bool(completed_restore)
            running_stages = db.query(MigrationRunStage).filter_by(
                run_id=run.id, status="running"
            ).all()
            for unfinished_stage in running_stages:
                now = datetime.now(UTC)
                if artifact and artifact.state == "completed" and unfinished_stage.stage == "artifact":
                    unfinished_stage.status = "completed"
                    unfinished_stage.finished_at = artifact.completed_at or now
                    unfinished_stage.heartbeat_at = unfinished_stage.finished_at
                    unfinished_stage.metrics = {
                        "archive_bytes": artifact.bytes,
                        "checksum_sha256": artifact.checksum_sha256,
                        "file_count": (artifact.manifest or {}).get("file_count", 0),
                        "recovered_after_worker_restart": True,
                    }
                else:
                    unfinished_stage.status = "interrupted"
                    unfinished_stage.finished_at = now
                    unfinished_stage.heartbeat_at = now
                    unfinished_stage.error_code = "WORKER_INTERRUPTED"
            if running_stages:
                db.commit()
                if artifact is not None:
                    db.refresh(artifact)
            db.refresh(source_record)
            db.refresh(destination_record)

        # Resolve per-run policies and a compatible source/destination toolchain.
        policies = _run_restore_policies(run_id)
        conflict_policy = policies["conflict_policy"]
        ownership_mode = policies["ownership_mode"]
        privilege_mode = policies["privilege_mode"]
        stage_record = _start_stage(run_id, "preflight")
        preflight = _preflight(
            source_record, destination_record,
            conflict_policy=conflict_policy,
            ownership_mode=ownership_mode,
            privilege_mode=privilege_mode,
        )
        source_major = _server_major(preflight["source_server_version_num"])
        destination_major = _server_major(preflight["destination_server_version_num"])
        archive_toolchain = (artifact.manifest or {}).get("toolchain", {}) if artifact else {}
        archive_dump_major = archive_toolchain.get("pg_dump_major")
        toolchain = resolve_postgres_toolchain(
            source_major, destination_major,
            minimum_dump_major=int(archive_dump_major) if archive_dump_major else None,
        )
        dump_client_version = ".".join(map(str, toolchain.dump_version))
        restore_client_version = ".".join(map(str, toolchain.restore_version))
        preflight.update({
            "pg_dump_version": dump_client_version,
            "pg_restore_version": restore_client_version,
            "pg_dump_binary": Path(toolchain.pg_dump).name,
            "pg_restore_binary": Path(toolchain.pg_restore).name,
            "pg_dump_binary_path": toolchain.pg_dump,
            "pg_restore_binary_path": toolchain.pg_restore,
            "configured_dump_jobs": dump_jobs,
            "configured_restore_jobs": restore_jobs,
        })
        if not reuse_completed_artifact:
            free_bytes = shutil.disk_usage(_artifact_root()).free
            preflight["artifact_storage_free_bytes"] = free_bytes
            dump_jobs = min(dump_jobs, max(0, preflight["source_connections_free"] - 1))
            if dump_jobs < 1:
                raise ValueError(
                    "Source has insufficient free connections for parallel pg_dump. "
                    "At least two connections must be available; reduce other workloads or increase provider capacity."
                )
            if free_bytes < preflight["source_size_bytes"]:
                raise ValueError(
                    "Artifact storage free space is smaller than the source database footprint; "
                    "free space or configure CONDUIT_ARTIFACT_ROOT on a larger volume."
                )
        restore_jobs = min(restore_jobs, preflight["destination_connections_free"])
        if restore_jobs < 1:
            raise ValueError(
                "Destination has no free connections for pg_restore. Close idle workloads or increase provider capacity."
            )
        preflight["effective_dump_jobs"] = dump_jobs if not reuse_completed_artifact else 0
        preflight["effective_restore_jobs"] = restore_jobs
        preflight["artifact_reused"] = reuse_completed_artifact
        preflight["restore_recovery"] = restore_recovery
        _finish_stage(run_id, stage_record, metrics=preflight)
        with SessionLocal() as db:
            current = db.get(MigrationRun, run_id)
            current.source_size_bytes = preflight["source_size_bytes"]
            db.commit()

        if not reuse_completed_artifact:
            stage_record = _start_stage(run_id, "dump")
            run_dir.mkdir(parents=True, exist_ok=True)
            if archive_path.exists():
                shutil.rmtree(archive_path)
            with SessionLocal() as db:
                artifact = db.query(MigrationArtifact).filter_by(run_id=run_id).one_or_none()
                if artifact is None:
                    artifact = MigrationArtifact(
                        run_id=run_id, storage_uri=str(archive_path), archive_format="directory",
                        state="writing", bytes=0, manifest={}, cleanup_state="retained",
                    )
                    db.add(artifact)
                else:
                    artifact.storage_uri = str(archive_path)
                    artifact.state = "writing"
                    artifact.bytes = 0
                    artifact.manifest = {}
                    artifact.checksum_sha256 = None
                    artifact.completed_at = None
                db.commit()
                db.refresh(artifact)
                current = db.get(MigrationRun, run_id)
                current.artifact_id = artifact.id
                db.commit()
            started = time.monotonic()
            dump_options = DumpOptions(
                archive_directory=archive_path,
                jobs=dump_jobs,
                compression=int(os.getenv("CONDUIT_PG_DUMP_COMPRESSION", "0")),
            )
            _run_tool("pg_dump", build_pg_dump_args(source_target, dump_options), source_credentials, run_id, executable=toolchain.pg_dump)
            dump_duration_ms = max(1, round((time.monotonic() - started) * 1000))
            with SessionLocal() as db:
                current = db.get(MigrationRun, run_id)
                current.dump_duration_ms = dump_duration_ms
                db.commit()
            _finish_stage(run_id, stage_record, metrics={
                "duration_ms": dump_duration_ms,
                "parallel_jobs": dump_jobs,
                "archive_format": "directory",
            })

            stage_record = _start_stage(run_id, "artifact")
            archive_bytes, checksum, manifest = _archive_manifest(archive_path, cancel_check=lambda: _cancel_requested(run_id))
            manifest["toolchain"] = {
                "pg_dump_version": list(toolchain.dump_version),
                "pg_dump_major": _version_release_major(toolchain.dump_version),
                "pg_restore_version": list(toolchain.restore_version),
                "pg_restore_major": _version_release_major(toolchain.restore_version),
            }
            with SessionLocal() as db:
                current = db.get(MigrationRun, run_id)
                saved_artifact = db.query(MigrationArtifact).filter_by(run_id=run_id).one()
                saved_artifact.state = "completed"
                saved_artifact.bytes = archive_bytes
                saved_artifact.checksum_sha256 = checksum
                saved_artifact.manifest = manifest
                saved_artifact.completed_at = datetime.now(UTC)
                current.archive_size_bytes = archive_bytes
                current.dump_throughput_mib_s = round((archive_bytes / 1048576) / (dump_duration_ms / 1000), 3)
                current.stage = "artifact_complete"
                _event(db, current, "dump_artifact_completed", artifact_id=str(saved_artifact.id),
                       archive_bytes=archive_bytes, checksum_sha256=checksum, file_count=manifest["file_count"])
                db.commit()
                db.refresh(current)
                db.refresh(saved_artifact)
                run = current
                artifact = saved_artifact
            _finish_stage(run_id, stage_record, metrics={
                "archive_bytes": archive_bytes,
                "checksum_sha256": checksum,
                "file_count": manifest["file_count"],
                "throughput_mib_s": run.dump_throughput_mib_s,
            })
        else:
            with SessionLocal() as db:
                run = db.get(MigrationRun, run_id)
                _event(db, run, "dump_artifact_reused", artifact_id=str(artifact.id),
                       archive_bytes=artifact.bytes)
                db.commit()

        _assert_not_cancelled(run_id)
        if reuse_completed_artifact:
            stage_record = _start_stage(run_id, "artifact")
            _verify_artifact(archive_path, artifact, cancel_check=lambda: _cancel_requested(run_id))
            _finish_stage(run_id, stage_record, metrics={
                "archive_bytes": artifact.bytes,
                "checksum_sha256": artifact.checksum_sha256,
                "file_count": (artifact.manifest or {}).get("file_count", 0),
                "verified_on_resume": True,
            })
            stage_record = None
        if not restore_already_completed:
            stage_record = _start_stage(run_id, "restore")
            toc_path = _build_restore_toc_list(
                archive_path, destination_record, destination_credentials, run_id,
                pg_restore_executable=toolchain.pg_restore,
            )
            restore_options = RestoreOptions(
                archive_directory=archive_path,
                jobs=restore_jobs,
                no_owner=True,
                no_acl=True,
                replace_objects=conflict_policy == "replace",
                clean_objects=(conflict_policy == "replace"),
                ownership_mode=ownership_mode,
                privilege_mode=privilege_mode,
                toc_list=toc_path,
            )
            started = time.monotonic()
            try:
                _run_tool("pg_restore", build_pg_restore_args(destination_target, restore_options),
                          destination_credentials, run_id, executable=toolchain.pg_restore)
            finally:
                toc_path.unlink(missing_ok=True)
            restore_duration_ms = max(1, round((time.monotonic() - started) * 1000))
            _assert_not_cancelled(run_id)
    
        else:
            # Restore was committed but validation was interrupted. Revalidate
            # the existing target; do not replay or clean successfully restored objects.
            with SessionLocal() as db:
                run = db.get(MigrationRun, run_id)
                restore_duration_ms = run.restore_duration_ms or 1
                restore_rate = run.restore_throughput_mib_s
        with psycopg.connect(
            host=destination_record.host, port=destination_record.port, dbname=destination_record.database,
            user=destination_record.username, password=decrypt_password(destination_record.password_encrypted),
            sslmode=destination_record.sslmode, connect_timeout=10,
        ) as destination:
            restored_size = int(destination.execute("SELECT pg_database_size(current_database())").fetchone()[0])
        with SessionLocal() as db:
            run = db.get(MigrationRun, run_id)
            run.restored_size_bytes = restored_size
            if not restore_already_completed:
                run.restore_duration_ms = restore_duration_ms
                run.restore_throughput_mib_s = round((artifact.bytes / 1048576) / (restore_duration_ms / 1000), 3)
                _event(db, run, "native_pipeline_restore_completed",
                       archive_bytes=artifact.bytes, restored_size_bytes=restored_size,
                       duration_ms=restore_duration_ms, throughput_mib_s=run.restore_throughput_mib_s)
            run.heartbeat_at = datetime.now(UTC)
            db.commit()
            restore_rate = run.restore_throughput_mib_s
        if not restore_already_completed:
            _finish_stage(run_id, stage_record, metrics={
                "archive_bytes": artifact.bytes, "restored_database_bytes": restored_size,
                "duration_ms": restore_duration_ms, "throughput_mib_s": restore_rate,
                "effective_parallel_jobs": restore_jobs,
                "scoped_cleanup": bool(conflict_policy == "replace"),
                "restore_recovery_detected": restore_recovery,
                "restore_replayed": True,
                "ownership_mode": ownership_mode,
                "privilege_mode": privilege_mode,
            })

        stage_record = _start_stage(run_id, "validation")
        try:
            validation_metrics = _validate_restored_database(source_record, destination_record)
        except Exception as validation_error:
            with SessionLocal() as db:
                run = db.get(MigrationRun, run_id)
                run.validation_status = "failed"
                _event(db, run, "validation_finished", status="failed", error=str(validation_error)[:1000],
                       validation={"structural_validation": "failed", "error": str(validation_error)[:1000]})
                db.commit()
            raise
        _finish_stage(run_id, stage_record, metrics=validation_metrics)
        with SessionLocal() as db:
            run = db.get(MigrationRun, run_id)
            run.status = "completed"
            run.stage = "restore_complete"
            run.validation_status = "passed"
            run.finished_at = datetime.now(UTC)
            run.stage_finished_at = run.finished_at
            run.heartbeat_at = run.finished_at
            _event(db, run, "validation_finished", status="passed", validation=validation_metrics)
            db.commit()
    except Exception as exc:
        logger.exception("Native migration run %s failed", run_id)
        _stage_fail(run_id, stage_record, exc)
