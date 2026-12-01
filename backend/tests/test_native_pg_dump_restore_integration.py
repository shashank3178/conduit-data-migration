# ruff: noqa: I001 -- preserve explicit stdlib/third-party/project import sections
import os
import shutil
import subprocess
import uuid

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict

from app.services.postgres_archive import (
    DumpOptions,
    PostgreSQLTarget,
    RestoreOptions,
    build_pg_dump_args,
    build_pg_restore_args,
)
from app.services.postgres_tools import PostgreSQLCredentials, run_postgres_tool


pytestmark = pytest.mark.skipif(
    not shutil.which("pg_dump") or not shutil.which("pg_restore"),
    reason="PostgreSQL client tools are not installed",
)


def test_directory_dump_restore_preserves_database_objects_and_data(tmp_path):
    dsn = os.getenv("TEST_POSTGRES_DSN") or os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set a dedicated TEST_POSTGRES_DSN or TEST_DATABASE_URL with CREATEDB privileges; DATABASE_URL is intentionally never used.")
    dsn = dsn.replace("postgresql+psycopg://", "postgresql://", 1)
    connection = conninfo_to_dict(dsn)
    host = connection.get("host") or "127.0.0.1"
    port = int(connection.get("port") or 5432)
    username = connection.get("user") or "postgres"
    password = connection.get("password") or ""
    sslmode = connection.get("sslmode") or "disable"
    suffix = uuid.uuid4().hex[:10]
    source_db = f"conduit_source_{suffix}"
    target_db = f"conduit_target_{suffix}"

    admin = psycopg.connect(
        host=host, port=port, dbname="postgres", user=username,
        password=password, sslmode=sslmode, autocommit=True,
    )
    server_major = int(admin.execute("SHOW server_version_num").fetchone()[0]) // 10000
    dump_version = subprocess.run(["pg_dump", "--version"], capture_output=True, text=True, check=True).stdout
    restore_version = subprocess.run(["pg_restore", "--version"], capture_output=True, text=True, check=True).stdout
    dump_major = int(dump_version.rsplit(" ", 1)[-1].split(".", 1)[0])
    restore_major = int(restore_version.rsplit(" ", 1)[-1].split(".", 1)[0])
    if dump_major != server_major or restore_major != server_major:
        admin.close()
        pytest.skip("PostgreSQL client and server major versions must match for archive integration tests.")
    try:
        admin.execute(f'CREATE DATABASE "{source_db}"')
        admin.execute(f'CREATE DATABASE "{target_db}"')

        with psycopg.connect(
            host=host, port=port, dbname=source_db, user=username,
            password=password, sslmode=sslmode,
        ) as source:
            source.execute("CREATE SCHEMA sales")
            source.execute("CREATE TYPE sales.order_state AS ENUM ('new', 'paid')")
            source.execute("""
                CREATE TABLE sales.orders (
                    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                    state sales.order_state NOT NULL,
                    amount numeric(12, 2) NOT NULL
                )
            """)
            source.execute(
                "INSERT INTO sales.orders (state, amount) VALUES (%s, %s), (%s, %s)",
                ("new", 10.25, "paid", 99.75),
            )
            source.execute("""
                CREATE VIEW sales.paid_orders AS
                SELECT id, amount FROM sales.orders WHERE state = 'paid'
            """)
            source.execute("""
                CREATE FUNCTION sales.order_count() RETURNS bigint
                LANGUAGE sql STABLE AS
                $$ SELECT count(*) FROM sales.orders $$
            """)

        source_target = PostgreSQLTarget(host, port, source_db, username)
        target_target = PostgreSQLTarget(host, port, target_db, username)
        credentials_source = PostgreSQLCredentials(
            host, port, source_db, username, password, sslmode=sslmode
        )
        credentials_target = PostgreSQLCredentials(
            host, port, target_db, username, password, sslmode=sslmode
        )
        archive = tmp_path / "full-database-archive"

        run_postgres_tool(
            "pg_dump",
            build_pg_dump_args(
                source_target,
                DumpOptions(archive_directory=archive, jobs=2, compression=0),
            ),
            credentials_source,
            timeout_seconds=120,
        )
        assert (archive / "toc.dat").is_file()

        run_postgres_tool(
            "pg_restore",
            build_pg_restore_args(
                target_target,
                RestoreOptions(archive_directory=archive, jobs=2),
            ),
            credentials_target,
            timeout_seconds=120,
        )

        with psycopg.connect(
            host=host, port=port, dbname=target_db, user=username,
            password=password, sslmode=sslmode,
        ) as target:
            rows = target.execute(
                "SELECT id, state::text, amount FROM sales.orders ORDER BY id"
            ).fetchall()
            assert rows == [(1, "new", 10.25), (2, "paid", 99.75)]
            assert target.execute("SELECT count(*) FROM sales.paid_orders").fetchone()[0] == 1
            assert target.execute("SELECT sales.order_count()").fetchone()[0] == 2
            assert target.execute(
                "SELECT last_value FROM sales.orders_id_seq"
            ).fetchone()[0] == 2
    finally:
        admin.execute(f'DROP DATABASE IF EXISTS "{target_db}" WITH (FORCE)')
        admin.execute(f'DROP DATABASE IF EXISTS "{source_db}" WITH (FORCE)')
        admin.close()
