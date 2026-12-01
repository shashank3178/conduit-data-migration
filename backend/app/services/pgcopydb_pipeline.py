"""pgcopydb streaming engine with durable orchestration and resumable workdirs."""
from __future__ import annotations

import os
import queue
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import quote

import psycopg
from sqlalchemy.orm import Session

from app.db.session import SessionLocal
from app.models.connection import DatabaseConnection
from app.models.migration_plan import MigrationPlan
from app.models.migration_run import MigrationRun, MigrationRunEvent
from app.services.connection_service import decrypt_password

ENGINE_ID = "pgcopydb_stream_v1"
_PROGRESS = re.compile(r"(?:copied|processed|rows?)\D{0,20}(\d[\d,]*)", re.IGNORECASE)


def resolve_pgcopydb() -> tuple[str, str]:
    """Resolve and verify the external pgcopydb executable."""
    configured = os.getenv("CONDUIT_PGCOPYDB_PATH")
    executable = configured or shutil.which("pgcopydb")
    if not executable or not Path(executable).is_file():
        platform_note = (
            "pgcopydb currently needs a supported Linux/macOS worker. On Windows, run the worker "
            "inside WSL2 or on a Linux host; Docker is not required."
            if os.name == "nt" else
            "Install pgcopydb and add it to PATH, or set CONDUIT_PGCOPYDB_PATH."
        )
        raise RuntimeError(f"pgcopydb was not found. {platform_note}")
    try:
        result = subprocess.run(
            [executable, "version"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=10, check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("The configured pgcopydb executable could not be started.") from exc
    version = (result.stdout or result.stderr).strip()
    if not version.lower().startswith("pgcopydb"):
        raise RuntimeError(f"Unexpected pgcopydb version response: {version[:120]}")
    return str(Path(executable).resolve()), version


def _check_pgcopydb_server_compatibility(version_output: str, source_major: int, target_major: int) -> None:
    match = re.search(r"compatible with Postgres\s+([0-9,\sand]+)", version_output, re.IGNORECASE)
    if not match:
        return
    supported = {int(value) for value in re.findall(r"\d+", match.group(1))}
    unsupported = sorted({source_major, target_major} - supported)
    if unsupported:
        raise RuntimeError(
            "The installed pgcopydb/libpq build does not advertise compatibility with PostgreSQL "
            + ", ".join(map(str, unsupported))
            + f". Advertised server majors: {', '.join(map(str, sorted(supported)))}."
        )


def _pguri(record: DatabaseConnection) -> str:
    user = quote(record.username, safe="")
    host = record.host
    if any(ch in host for ch in "/?#@"):
        raise ValueError("The configured PostgreSQL host is not valid for a connection URI.")
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return (
        f"postgresql://{user}@{host}:{record.port}/"
        f"{quote(record.database, safe='')}?sslmode={quote(record.sslmode, safe='')}"
    )


def _pgpass_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace(":", "\\:")


def _private_pgpass(source: DatabaseConnection, target: DatabaseConnection) -> str:
    fd, path = tempfile.mkstemp(prefix="conduit-pgcopydb-pgpass-")
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            for record in (source, target):
                values = (record.host, str(record.port), record.database, record.username,
                          decrypt_password(record.password_encrypted))
                if any("\n" in value or "\r" in value for value in values):
                    raise ValueError("PostgreSQL connection fields cannot contain newline characters.")
                handle.write(":".join(_pgpass_escape(value) for value in values) + "\n")
        return path
    except Exception:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise


def _run_options(run_id: uuid.UUID) -> dict:
    with SessionLocal() as db:
        event = db.query(MigrationRunEvent).filter_by(
            run_id=run_id, event_type="run_queued"
        ).order_by(MigrationRunEvent.created_at.desc()).first()
        return dict(event.details or {}) if event else {}


def _connection_records(db: Session, plan: MigrationPlan):
    source = db.get(DatabaseConnection, plan.source_connection_id)
    target = db.get(DatabaseConnection, plan.destination_connection_id)
    if not source or not target:
        raise RuntimeError("The migration plan source or destination connection no longer exists.")
    if source.id == target.id or (
        source.host == target.host and source.port == target.port and source.database == target.database
    ):
        raise ValueError("Source and destination must be different PostgreSQL databases.")
    return source, target


def _capacity(record: DatabaseConnection) -> tuple[int, int, int]:
    with psycopg.connect(
        host=record.host, port=record.port, dbname=record.database,
        user=record.username, password=decrypt_password(record.password_encrypted),
        sslmode=record.sslmode, connect_timeout=10,
        application_name="Conduit pgcopydb capacity preflight",
    ) as conn:
        return conn.execute("""
            SELECT current_setting('max_connections')::int,
                   (SELECT count(*)::int FROM pg_stat_activity),
                   current_setting('superuser_reserved_connections')::int
        """).fetchone()


def _extension_report(source: DatabaseConnection, target: DatabaseConnection) -> list[dict]:
    def extensions(record):
        with psycopg.connect(
            host=record.host, port=record.port, dbname=record.database,
            user=record.username, password=decrypt_password(record.password_encrypted),
            sslmode=record.sslmode, connect_timeout=10,
            application_name="Conduit pgcopydb extension preflight",
        ) as conn:
            return dict(conn.execute(
                "SELECT extname, extversion FROM pg_extension ORDER BY extname"
            ).fetchall())
    source_ext, target_ext = extensions(source), extensions(target)
    report = []
    for name, version in source_ext.items():
        installed = target_ext.get(name)
        report.append({
            "name": name, "source_version": version, "destination_version": installed,
            "status": "missing" if not installed else ("version-mismatch" if installed != version else "installed"),
            "hook": "pgcopydb-native" if name in {"timescaledb", "citus"} else "standard",
        })
    missing = [item["name"] for item in report if item["status"] == "missing"]
    if missing:
        raise RuntimeError(
            "Destination is missing source extensions: " + ", ".join(missing) +
            ". Install provider-supported extension packages before migration."
        )
    return report


def _role_compatibility_report(source: DatabaseConnection, target: DatabaseConnection,
                                 ownership_mode: str, privilege_mode: str) -> list[dict]:
    if ownership_mode != "preserve" and privilege_mode != "preserve":
        return []
    with psycopg.connect(
        host=source.host, port=source.port, dbname=source.database,
        user=source.username, password=decrypt_password(source.password_encrypted),
        sslmode=source.sslmode, connect_timeout=10,
        application_name="Conduit pgcopydb role preflight",
    ) as conn:
        dependencies = conn.execute("""
            SELECT DISTINCT r.rolname, d.deptype
            FROM pg_shdepend d
            JOIN pg_roles r ON r.oid = d.refobjid
            WHERE d.refclassid = 'pg_authid'::regclass
              AND d.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
              AND d.deptype IN ('o', 'a')
              AND r.rolname NOT LIKE 'pg_%'
        """).fetchall()
    with psycopg.connect(
        host=target.host, port=target.port, dbname=target.database,
        user=target.username, password=decrypt_password(target.password_encrypted),
        sslmode=target.sslmode, connect_timeout=10,
        application_name="Conduit pgcopydb role preflight",
    ) as conn:
        target_roles = {
            name: {"superuser": bool(superuser), "member": bool(member), "current_user": bool(is_current_user)}
            for name, superuser, member, is_current_user in conn.execute("""
                SELECT rolname, rolsuper, pg_has_role(current_user, oid, 'MEMBER'),
                       rolname = current_user
                FROM pg_roles
            """).fetchall()
        }
    required = {
        name for name, dependency in dependencies
        if (dependency == "o" and ownership_mode == "preserve")
        or (dependency == "a" and privilege_mode == "preserve")
    }
    missing = sorted(required - target_roles.keys())
    if missing:
        raise RuntimeError(
            "Ownership/ACL preservation requires these source roles on the destination: "
            + ", ".join(missing) + ". Provision the roles before migration."
        )
    owner_roles = sorted({
        name for name, dependency in dependencies
        if dependency == "o" and ownership_mode == "preserve"
    })
    not_members = [
        name for name in owner_roles
        if not target_roles[name]["superuser"] and not target_roles[name]["member"]
    ]
    current_user_superuser = any(
        item["superuser"] and item["current_user"] for item in target_roles.values()
    )
    if not_members and not current_user_superuser:
        raise RuntimeError(
            "The destination account is not a member of source owner roles: "
            + ", ".join(not_members) + ". Grant role membership or use current_user ownership."
        )
    return [
        {"role": name, "dependency": dependency, "destination_exists": name in target_roles}
        for name, dependency in sorted(dependencies)
        if name in required
    ]


def _stage(db: Session, run: MigrationRun, name: str):
    from datetime import UTC, datetime
    from app.models.migration_pipeline import MigrationRunStage

    now = datetime.now(UTC)
    attempt = db.query(MigrationRunStage).filter_by(run_id=run.id, stage=name).count() + 1
    record = MigrationRunStage(
        run_id=run.id, stage=name, status="running", attempt=attempt,
        started_at=now, heartbeat_at=now, metrics={},
    )
    db.add(record)
    run.stage = name
    run.stage_attempt = attempt
    run.stage_started_at = now
    run.stage_finished_at = None
    run.heartbeat_at = now
    db.add(MigrationRunEvent(
        run_id=run.id, event_type="pipeline_stage_started",
        details={"stage": name, "attempt": attempt},
    ))
    db.commit()
    db.refresh(record)
    return record


def _persist_progress(run_id: uuid.UUID, stage_id: uuid.UUID, line: str, started: float, last_count: int | None, base_metrics: dict | None = None):
    from datetime import UTC, datetime
    from app.models.migration_pipeline import MigrationRunStage

    now = datetime.now(UTC)
    with SessionLocal() as db:
        run = db.get(MigrationRun, run_id)
        stage = db.get(MigrationRunStage, stage_id)
        if not run or not stage:
            return
        run.heartbeat_at = now
        stage.heartbeat_at = now
        stage.metrics = {
            **(stage.metrics or {}),
            **(base_metrics or {}),
            "elapsed_seconds": round(time.monotonic() - started, 1),
            "last_output": line[-500:],
            "reported_rows": last_count,
        }
        # Preserve a bounded event trail; the complete process log remains on disk.
        db.add(MigrationRunEvent(
            run_id=run_id, event_type="pgcopydb_progress",
            details={"stage": "copy", "message": line[-500:], "reported_rows": last_count},
        ))
        db.commit()


def _cancel_requested(run_id: uuid.UUID) -> bool:
    with SessionLocal() as db:
        run = db.get(MigrationRun, run_id)
        return run is None or run.status in {"cancel_requested", "cancelled"} or run.cancel_requested_at is not None


def _execute_pgcopydb(run_id: uuid.UUID, executable: str, source: DatabaseConnection,
                      target: DatabaseConnection, options: dict, workdir: Path, resume: bool, stage_id: uuid.UUID):
    source_capacity = _capacity(source)
    target_capacity = _capacity(target)
    source_headroom = max(0, source_capacity[0] - source_capacity[1] - source_capacity[2] - 2)
    target_headroom = max(0, target_capacity[0] - target_capacity[1] - target_capacity[2] - 2)
    headroom = max(1, min(source_headroom, target_headroom))
    cpu_limit = max(1, os.cpu_count() or 1)
    table_requested = max(1, int(options.get("table_jobs") or os.getenv("CONDUIT_PGCOPYDB_TABLE_JOBS", str(min(8, cpu_limit)))))
    index_requested = max(1, int(options.get("index_jobs") or os.getenv("CONDUIT_PGCOPYDB_INDEX_JOBS", str(min(8, cpu_limit)))))
    total_budget = min(headroom, max(1, int(os.getenv("CONDUIT_PGCOPYDB_MAX_JOBS", "16"))))
    table_jobs = max(1, min(table_requested, max(1, total_budget // 2)))
    index_jobs = max(1, min(index_requested, max(1, total_budget - table_jobs)))
    args = [
        "--verbose", "clone", "--dir", str(workdir),
        "--table-jobs", str(table_jobs), "--index-jobs", str(index_jobs),
        "--restore-jobs", str(max(1, min(index_jobs, total_budget))),
        "--fail-fast",
    ]
    split_bytes = int(options.get("split_tables_larger_than_bytes", 10 * 1024**3))
    if split_bytes > 0:
        args += ["--split-tables-larger-than", str(split_bytes)]
        args += ["--split-max-parts", str(max(2, min(16, table_jobs * 2)))]
    if options.get("conflict_policy", "fail") == "replace":
        args.append("--drop-if-exists")
    if options.get("ownership_mode", "current_user") != "preserve":
        args.append("--no-owner")
    if options.get("privilege_mode", "omit") != "preserve":
        args.append("--no-acl")
    requirements = os.getenv("CONDUIT_PGCOPYDB_REQUIREMENTS_FILE")
    if requirements:
        if not Path(requirements).is_file():
            raise RuntimeError("CONDUIT_PGCOPYDB_REQUIREMENTS_FILE does not point to a readable file.")
        args += ["--requirements", requirements]
    if resume:
        # pgcopydb requires --not-consistent when resuming with a fresh source snapshot.
        args += ["--resume", "--not-consistent"]

    env = os.environ.copy()
    env["PGCOPYDB_SOURCE_PGURI"] = _pguri(source)
    env["PGCOPYDB_TARGET_PGURI"] = _pguri(target)
    env["PGCONNECT_TIMEOUT"] = env.get("PGCONNECT_TIMEOUT", "10")
    env.pop("PGPASSWORD", None)
    env.pop("PGPASSFILE", None)
    log_path = workdir / "pgcopydb.log"
    workdir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    line_queue: queue.Queue[str | None] = queue.Queue()

    passfile = _private_pgpass(source, target)
    env["PGPASSFILE"] = passfile
    process = None
    thread = None
    try:
        with log_path.open("a", encoding="utf-8") as log:
            process = subprocess.Popen(
                [executable, *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                env=env, shell=False, start_new_session=(os.name != "nt"),
            )
            def reader():
                try:
                    assert process.stdout is not None
                    for raw in process.stdout:
                        log.write(raw)
                        log.flush()
                        line_queue.put(raw.rstrip())
                finally:
                    line_queue.put(None)
            thread = threading.Thread(target=reader, name=f"pgcopydb-log-{run_id}", daemon=True)
            thread.start()
            last_persist = time.monotonic()
            last_line = ""
            last_count = None
            progress_metrics = {
                "table_jobs": table_jobs, "index_jobs": index_jobs,
                "restore_jobs": max(1, min(index_jobs, total_budget)),
                "split_tables_larger_than_bytes": split_bytes,
                "pgcopydb_version": options.get("pgcopydb_version"),
            }
            _persist_progress(run_id, stage_id, "Starting pgcopydb clone", started, None, progress_metrics)
            while process.poll() is None:
                if _cancel_requested(run_id):
                    if os.name == "nt":
                        process.terminate()
                    else:
                        os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        if os.name != "nt":
                            os.killpg(process.pid, signal.SIGKILL)
                        else:
                            process.kill()
                        process.wait(timeout=5)
                    raise RuntimeError("pgcopydb migration was cancelled.")
                try:
                    line = line_queue.get(timeout=1)
                    if line:
                        last_line = line
                        match = _PROGRESS.search(line)
                        if match:
                            last_count = int(match.group(1).replace(",", ""))
                except queue.Empty:
                    pass
                if time.monotonic() - last_persist >= 5:
                    _persist_progress(run_id, stage_id, last_line, started, last_count, progress_metrics)
                    last_persist = time.monotonic()
            thread.join()
            code = process.returncode
    finally:
        if process is not None and process.poll() is None:
            try:
                if os.name == "nt":
                    process.terminate()
                else:
                    os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    if os.name == "nt":
                        process.kill()
                    else:
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        if thread is not None:
            thread.join(timeout=5)
        try:
            os.unlink(passfile)
        except FileNotFoundError:
            pass
    if code != 0:
        raise RuntimeError(
            f"pgcopydb exited with code {code}. See {log_path} for diagnostics. "
            "A retry resumes from pgcopydb's durable work directory."
        )
    return {
        "pgcopydb_version": options.get("pgcopydb_version"),
        "table_jobs": table_jobs, "index_jobs": index_jobs,
        "restore_jobs": max(1, min(index_jobs, total_budget)),
        "split_tables_larger_than_bytes": split_bytes,
        "elapsed_seconds": round(time.monotonic() - started, 2),
        "log_path": str(log_path),
    }


def execute_pgcopydb_run(run_id: uuid.UUID, worker_id: str | None = None) -> None:
    from datetime import UTC, datetime
    from app.models.migration_pipeline import MigrationRunStage

    options = _run_options(run_id)
    root = Path(os.getenv("CONDUIT_PGCOPYDB_WORK_ROOT", "storage/pgcopydb")).resolve()
    workdir = root / str(run_id)
    with SessionLocal() as db:
        run = db.get(MigrationRun, run_id)
        if not run:
            raise ValueError("Migration run no longer exists.")
        plan = db.get(MigrationPlan, run.plan_id)
        if not plan:
            raise ValueError("Migration plan no longer exists.")
        source, target = _connection_records(db, plan)
        db.expunge(source)
        db.expunge(target)
        run.worker_id = worker_id or run.worker_id
        stage = _stage(db, run, "pgcopydb_preflight")
        stage_id = stage.id

    try:
        active_stage_id = stage_id
        executable, version = resolve_pgcopydb()
        source_version = target_version = None
        with psycopg.connect(
            host=source.host, port=source.port, dbname=source.database,
            user=source.username, password=decrypt_password(source.password_encrypted),
            sslmode=source.sslmode, connect_timeout=10,
        ) as conn:
            source_info = conn.execute("""
                SELECT current_setting('server_version_num')::int,
                       pg_database_size(current_database()),
                       (SELECT count(*)::int FROM pg_class c
                        JOIN pg_namespace n ON n.oid=c.relnamespace
                        WHERE c.relkind IN ('r','p') AND n.nspname NOT IN ('pg_catalog','information_schema')
                          AND n.nspname NOT LIKE 'pg_%')
            """).fetchone()
            source_version, source_size_bytes, source_table_count = source_info
        with psycopg.connect(
            host=target.host, port=target.port, dbname=target.database,
            user=target.username, password=decrypt_password(target.password_encrypted),
            sslmode=target.sslmode, connect_timeout=10,
        ) as conn:
            target_version = int(conn.execute("SHOW server_version_num").fetchone()[0])
        if source_version < 90600 or target_version < 90600:
            raise RuntimeError("pgcopydb engine requires PostgreSQL 9.6 or newer on both endpoints.")
        source_major, target_major = source_version // 10000, target_version // 10000
        if target_major < source_major:
            raise RuntimeError("pgcopydb supports same-major or forward-major migrations; downgrade migrations require a separate schema/type conversion workflow.")
        _check_pgcopydb_server_compatibility(version, source_major, target_major)
        compatibility = "same-major" if source_major == target_major else "forward-cross-major"
        extensions = _extension_report(source, target)
        roles = _role_compatibility_report(
            source, target, options.get("ownership_mode", "current_user"),
            options.get("privilege_mode", "omit"),
        )
        src_capacity = _capacity(source)
        dst_capacity = _capacity(target)
        preflight = {
            "pgcopydb_version": version, "source_server_version_num": source_version,
            "destination_server_version_num": target_version, "compatibility": compatibility,
            "extensions": extensions, "roles": roles,
            "source_connection_headroom": max(0, src_capacity[0] - src_capacity[1] - src_capacity[2]),
            "destination_connection_headroom": max(0, dst_capacity[0] - dst_capacity[1] - dst_capacity[2]),
        }
        with SessionLocal() as db:
            run = db.get(MigrationRun, run_id)
            stage = db.get(MigrationRunStage, stage_id)
            run.source_size_bytes = int(source_size_bytes)
            run.total_tables = int(source_table_count)
            stage.status = "completed"
            stage.finished_at = datetime.now(UTC)
            stage.metrics = preflight
            db.add(MigrationRunEvent(
                run_id=run_id, event_type="pgcopydb_preflight", details=preflight,
            ))
            next_stage = _stage(db, run, "pgcopydb_clone")
            clone_stage_id = next_stage.id
            active_stage_id = clone_stage_id
            db.commit()

        # Only a pgcopydb-owned SQLite catalog is evidence that a prior clone
        # can be resumed. The diagnostic log alone must never trigger --resume.
        resume = workdir.exists() and any(
            item.is_file() and item.suffix.lower() in {".sqlite", ".sqlite3", ".db"}
            for item in workdir.rglob("*")
        )
        metrics = _execute_pgcopydb(run_id, executable, source, target, {
            **options, "pgcopydb_version": version,
        }, workdir, resume, clone_stage_id)
        with SessionLocal() as db:
            run = db.get(MigrationRun, run_id)
            stage = db.get(MigrationRunStage, clone_stage_id)
            with psycopg.connect(
                host=target.host, port=target.port, dbname=target.database,
                user=target.username, password=decrypt_password(target.password_encrypted),
                sslmode=target.sslmode, connect_timeout=10,
            ) as conn:
                run.restored_size_bytes = int(conn.execute(
                    "SELECT pg_database_size(current_database())"
                ).fetchone()[0])
            now = datetime.now(UTC)
            stage.status = "completed"
            stage.finished_at = now
            stage.heartbeat_at = now
            stage.metrics = metrics
            run.stage = "completed"
            run.status = "completed"
            run.finished_at = now
            run.stage_finished_at = now
            run.heartbeat_at = now
            db.add(MigrationRunEvent(
                run_id=run_id, event_type="pgcopydb_completed", details=metrics,
            ))
            db.commit()
    except Exception as exc:
        with SessionLocal() as db:
            run = db.get(MigrationRun, run_id)
            stage = db.get(MigrationRunStage, active_stage_id)
            now = datetime.now(UTC)
            if stage and stage.status == "running":
                stage.status = "cancelled" if _cancel_requested(run_id) else "failed"
                stage.finished_at = now
                stage.error_code = type(exc).__name__[:80]
                stage.error_message = str(exc)[:8000]
            if run:
                run.status = "cancelled" if _cancel_requested(run_id) else "failed"
                run.stage = run.status
                run.finished_at = now
                run.stage_finished_at = now
                run.error_message = str(exc)[:1200]
                db.add(MigrationRunEvent(
                    run_id=run_id, event_type="pgcopydb_failed",
                    details={"error": str(exc)[:1200], "workdir": str(workdir)},
                ))
            db.commit()
        raise
