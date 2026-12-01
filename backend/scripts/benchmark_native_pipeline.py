"""Progressive end-to-end PostgreSQL archive pipeline benchmark.

Example (from backend):
  python scripts/benchmark_native_pipeline.py --rows 100000,1000000,5000000

The harness provisions isolated source/target databases, seeds a partitioned
dataset, then runs the same directory-format pg_dump, artifact manifest/hash,
parallel pg_restore, and independent validation primitives as the worker.
Provisioning time is reported separately and excluded from migration throughput.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import psycopg
from cryptography.fernet import Fernet
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

os.environ.setdefault("AUTH0_DOMAIN", "example.auth0.com")
os.environ.setdefault("AUTH0_AUDIENCE", "https://api.example.local")
os.environ.setdefault("AUTH0_ISSUER", "https://example.auth0.com/")
if not os.environ.get("CONNECTION_ENCRYPTION_KEY"):
    os.environ["CONNECTION_ENCRYPTION_KEY"] = Fernet.generate_key().decode("ascii")

from app.services.connection_service import encrypt_password
from app.services.native_migration_pipeline import _archive_manifest, _client_major, _preflight
from app.services.native_migration_validation import validate_databases
from app.services.postgres_archive import (
    DumpOptions,
    PostgreSQLTarget,
    RestoreOptions,
    build_pg_dump_args,
    build_pg_restore_args,
)


def _tool(name: str) -> str:
    configured = os.getenv("CONDUIT_PG_BIN_DIR")
    return str(Path(configured) / (name + (".exe" if os.name == "nt" else ""))) if configured else name


def _run(name: str, args: list[str], password: str | None, timeout: int) -> float:
    env = os.environ.copy()
    if password is not None:
        env["PGPASSWORD"] = password
    started = time.perf_counter()
    result = subprocess.run(
        [_tool(name), *args], env=env, capture_output=True, text=True,
        timeout=timeout, check=False,
    )
    elapsed = time.perf_counter() - started
    if result.returncode:
        raise RuntimeError(
            f"{name} failed with exit code {result.returncode}: "
            f"{(result.stderr or result.stdout)[-6000:]}"
        )
    return elapsed


def _db_dsn(admin_dsn: str, database: str) -> str:
    return make_conninfo(admin_dsn, dbname=database)


def _target(dsn: str) -> PostgreSQLTarget:
    values = conninfo_to_dict(dsn)
    return PostgreSQLTarget(
        host=values.get("host", "localhost"),
        port=int(values.get("port", "5432")),
        database=values["dbname"],
        username=values["user"],
    )


def _create_database(admin_dsn: str, database: str) -> None:
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(database)))


def _drop_database(admin_dsn: str, database: str) -> None:
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=%s AND pid<>pg_backend_pid()",
            (database,),
        )
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database)))


def _connection_record(dsn: str):
    values = conninfo_to_dict(dsn)
    return SimpleNamespace(
        id=uuid.uuid4(),
        host=values.get("host", "localhost"),
        port=int(values.get("port", "5432")),
        database=values["dbname"],
        username=values["user"],
        password_encrypted=encrypt_password(values.get("password", "")),
        sslmode=values.get("sslmode", "prefer"),
    )

def _seed(dsn: str, rows: int, payload_bytes: int) -> dict:
    half = max(1, rows // 2)
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("""
            CREATE TABLE public.events (
                id BIGINT GENERATED ALWAYS AS IDENTITY,
                tenant_id INTEGER NOT NULL,
                payload TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL,
                PRIMARY KEY (id)
            ) PARTITION BY RANGE (id)
        """)
        conn.execute(
            sql.SQL("CREATE TABLE public.events_p1 PARTITION OF public.events FOR VALUES FROM (1) TO ({})").format(sql.Literal(half + 1))
        )
        conn.execute(
            sql.SQL("CREATE TABLE public.events_p2 PARTITION OF public.events FOR VALUES FROM ({}) TO ({})").format(
                sql.Literal(half + 1), sql.Literal(rows + 1)
            )
        )
        conn.execute("CREATE INDEX events_tenant_idx ON public.events (tenant_id)")
        conn.execute("""
            INSERT INTO public.events (tenant_id, payload, created_at)
            SELECT (g %% 10000)::integer,
                   repeat(md5(g::text), %s),
                   TIMESTAMPTZ '2024-01-01 00:00:00+00' + g * INTERVAL '1 second'
            FROM generate_series(1, %s) AS g
        """, (max(1, (payload_bytes + 31) // 32), rows))
        conn.execute("""
            CREATE VIEW public.recent_events AS
            SELECT id,tenant_id,created_at FROM public.events
            WHERE created_at >= TIMESTAMPTZ '2024-01-01'
        """)
        db_size = int(conn.execute("SELECT pg_database_size(current_database())").fetchone()[0])
        sequence_count = int(conn.execute("""
            SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE c.relkind='S' AND n.nspname='public'
        """).fetchone()[0])
    return {"seed_rows": rows, "source_database_bytes": db_size, "sequence_count": sequence_count}


def run_benchmark(admin_dsn: str, row_counts: list[int], jobs: int, payload_bytes: int,
                  chunk_rows: int, timeout: int, keep_databases: bool) -> dict:
    admin_values = conninfo_to_dict(admin_dsn)
    password = admin_values.get("password")
    results = []
    for rows in row_counts:
        suffix = uuid.uuid4().hex[:8]
        source_db = f"conduit_bench_src_{rows}_{suffix}"
        destination_db = f"conduit_bench_dst_{rows}_{suffix}"
        source_dsn = _db_dsn(admin_dsn, source_db)
        destination_dsn = _db_dsn(admin_dsn, destination_db)
        archive_root = Path(tempfile.mkdtemp(prefix=f"conduit-bench-{rows}-"))
        archive = archive_root / "archive"
        try:
            _create_database(admin_dsn, source_db)
            _create_database(admin_dsn, destination_db)
            setup_started = time.perf_counter()
            seed = _seed(source_dsn, rows, payload_bytes)
            setup_seconds = time.perf_counter() - setup_started

            source_target = _target(source_dsn)
            destination_target = _target(destination_dsn)
            pipeline_started = time.perf_counter()
            preflight_started = time.perf_counter()
            preflight = _preflight(_connection_record(source_dsn), _connection_record(destination_dsn))
            free_bytes = shutil.disk_usage(archive_root).free
            if free_bytes < preflight["source_size_bytes"]:
                raise RuntimeError("Benchmark artifact volume has less free space than the source database footprint.")
            if preflight["source_connections_free"] < jobs + 1:
                raise RuntimeError("Benchmark source connection capacity is below pg_dump parallelism.")
            if preflight["destination_connections_free"] < jobs:
                raise RuntimeError("Benchmark destination connection capacity is below pg_restore parallelism.")
            dump_client = subprocess.run([_tool("pg_dump"), "--version"], capture_output=True, text=True, check=True).stdout.strip()
            restore_client = subprocess.run([_tool("pg_restore"), "--version"], capture_output=True, text=True, check=True).stdout.strip()
            if _client_major(dump_client) != preflight["source_server_version_num"] // 10000:
                raise RuntimeError("Benchmark pg_dump client major version does not match the source server.")
            if _client_major(restore_client) != preflight["destination_server_version_num"] // 10000:
                raise RuntimeError("Benchmark pg_restore client major version does not match the destination server.")
            preflight_seconds = time.perf_counter() - preflight_started
            dump_seconds = _run(
                "pg_dump",
                build_pg_dump_args(source_target, DumpOptions(archive, jobs=jobs, compression=0)),
                password, timeout,
            )
            checksum_started = time.perf_counter()
            archive_bytes, checksum, manifest = _archive_manifest(archive)
            checksum_seconds = time.perf_counter() - checksum_started
            restore_seconds = _run(
                "pg_restore",
                build_pg_restore_args(
                    destination_target, RestoreOptions(archive, jobs=jobs, no_owner=True, no_acl=True)
                ),
                password, timeout,
            )
            validation_started = time.perf_counter()
            validation = validate_databases(source_dsn, destination_dsn, chunk_rows=chunk_rows)
            validation_seconds = time.perf_counter() - validation_started
            with psycopg.connect(destination_dsn) as conn:
                restored_bytes = int(conn.execute("SELECT pg_database_size(current_database())").fetchone()[0])
            pipeline_seconds = time.perf_counter() - pipeline_started
            result = {
                "rows": rows,
                "seed": seed,
                "archive_bytes": archive_bytes,
                "restored_database_bytes": restored_bytes,
                "archive_file_count": manifest["file_count"],
                "archive_sha256": checksum,
                "preflight_seconds": round(preflight_seconds, 3),
                "preflight": preflight,
                "artifact_storage_free_bytes": free_bytes,
                "setup_seconds_excluded": round(setup_seconds, 3),
                "dump_seconds": round(dump_seconds, 3),
                "artifact_hash_seconds": round(checksum_seconds, 3),
                "restore_seconds": round(restore_seconds, 3),
                "validation_seconds": round(validation_seconds, 3),
                "end_to_end_seconds": round(pipeline_seconds, 3),
                "dump_mib_per_second": round((archive_bytes / 1048576) / max(dump_seconds, 0.001), 3),
                "restore_mib_per_second": round((archive_bytes / 1048576) / max(restore_seconds, 0.001), 3),
                "validation_status": validation["status"],
                "validation": validation,
            }
            results.append(result)
            print(json.dumps({k: v for k, v in result.items() if k != "validation"}, sort_keys=True), flush=True)
            if validation["status"] != "passed":
                raise RuntimeError(f"Validation failed for {rows:,} rows; see benchmark report.")
        finally:
            if not keep_databases:
                _drop_database(admin_dsn, destination_db)
                _drop_database(admin_dsn, source_db)
            shutil.rmtree(archive_root, ignore_errors=True)
    with psycopg.connect(admin_dsn) as admin:
        server_version = admin.execute("SHOW server_version").fetchone()[0]
    return {
        "benchmark": "conduit-native-postgres-pipeline",
        "created_at": datetime.now(UTC).isoformat(),
        "platform": platform.platform(),
        "cpu_count": os.cpu_count(),
        "postgres_server_version": server_version,
        "artifact_storage_free_bytes": shutil.disk_usage(tempfile.gettempdir()).free,
        "postgres_client_dump_version": subprocess.run(
            [_tool("pg_dump"), "--version"], capture_output=True, text=True, check=True
        ).stdout.strip(),
        "jobs": jobs,
        "payload_bytes_per_row": payload_bytes,
        "fingerprint_chunk_rows": chunk_rows,
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", default=os.getenv("CONDUIT_BENCHMARK_ADMIN_DSN") or os.getenv("DATABASE_URL", "").replace("+psycopg", ""),
                        help="Admin PostgreSQL DSN with CREATEDB privileges")
    parser.add_argument("--rows", default="100000,1000000,5000000",
                        help="Comma-separated progressively larger row counts")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--payload-bytes", type=int, default=512)
    parser.add_argument("--chunk-rows", type=int, default=100000)
    parser.add_argument("--timeout", type=int, default=86400)
    parser.add_argument("--output", default="benchmark-results.json")
    parser.add_argument("--keep-databases", action="store_true")
    args = parser.parse_args()
    if not args.dsn:
        parser.error("Provide --dsn or set CONDUIT_BENCHMARK_ADMIN_DSN/DATABASE_URL.")
    rows = [int(item.strip()) for item in args.rows.split(",") if item.strip()]
    if not rows or any(item < 1 for item in rows) or rows != sorted(set(rows)):
        parser.error("--rows must be a strictly increasing comma-separated list of positive integers.")
    report = run_benchmark(
        args.dsn, rows, args.jobs, args.payload_bytes, args.chunk_rows,
        args.timeout, args.keep_databases,
    )
    output = Path(args.output)
    output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Benchmark report: {output.resolve()}")


if __name__ == "__main__":
    main()
