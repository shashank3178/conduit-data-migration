"""Independent PostgreSQL post-restore validation.

The validator compares database object definitions, exact sequence state, and
streamed, deterministic row fingerprints. Data is hashed in bounded row chunks
so memory use is independent of table size. Leaf partitions are fingerprinted
individually; ordinary tables are treated as one leaf.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import psycopg
from psycopg import sql

from app.db.session import SessionLocal
from app.models.connection import DatabaseConnection
from app.models.migration_pipeline import MigrationRunStage
from app.models.migration_plan import MigrationPlan
from app.models.migration_run import MigrationRun, MigrationRunEvent
from app.services.connection_service import decrypt_password

logger = logging.getLogger(__name__)
DEFAULT_FINGERPRINT_CHUNK_ROWS = 100_000


def _connect(record: DatabaseConnection | str, application_name: str):
    if isinstance(record, str):
        return psycopg.connect(record, application_name=application_name, autocommit=True)
    return psycopg.connect(
        host=record.host,
        port=record.port,
        dbname=record.database,
        user=record.username,
        password=decrypt_password(record.password_encrypted),
        sslmode=record.sslmode,
        connect_timeout=15,
        application_name=application_name,
        autocommit=True,
    )


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _object_snapshot(conn) -> dict[str, dict]:
    """Return stable definitions for user-visible database objects.

    Owners and ACLs are deliberately excluded because the archive pipeline
    restores without --owner/--no-acl. Extension-owned objects are excluded
    because extension installation, not pg_dump object replay, owns them.
    """
    queries = {
        "schema": """
            SELECT n.nspname
            FROM pg_namespace n
            WHERE n.nspname NOT IN ('pg_catalog','information_schema')
              AND n.nspname NOT LIKE 'pg_toast%'
            ORDER BY 1
        """,
        "relation": """
            SELECT n.nspname, c.relname, c.relkind, c.relpersistence,
                   c.relrowsecurity,c.relforcerowsecurity,c.reloptions,
                   COALESCE(pg_get_expr(c.relpartbound,c.oid),''),
                   COALESCE(parent_ns.nspname || '.' || parent.relname, '') AS parent
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            LEFT JOIN pg_inherits i ON i.inhrelid=c.oid
            LEFT JOIN pg_class parent ON parent.oid=i.inhparent
            LEFT JOIN pg_namespace parent_ns ON parent_ns.oid=parent.relnamespace
            WHERE c.relkind IN ('r','p','v','m','f','S')
              AND n.nspname NOT IN ('pg_catalog','information_schema')
              AND n.nspname NOT LIKE 'pg_toast%'
              AND NOT EXISTS (SELECT 1 FROM pg_depend d
                WHERE d.classid='pg_class'::regclass AND d.objid=c.oid AND d.deptype='e')
            ORDER BY 1,2
        """,
        "column": """
            SELECT n.nspname, c.relname, a.attnum, a.attname,
                   format_type(a.atttypid,a.atttypmod), a.attnotnull,
                   COALESCE(pg_get_expr(ad.adbin,ad.adrelid), ''),
                   a.attidentity, a.attgenerated,
                   COALESCE(coll.collname,'')
            FROM pg_attribute a
            JOIN pg_class c ON c.oid=a.attrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace
            LEFT JOIN pg_attrdef ad ON ad.adrelid=c.oid AND ad.adnum=a.attnum
            LEFT JOIN pg_collation coll ON coll.oid=a.attcollation
            WHERE a.attnum>0 AND NOT a.attisdropped
              AND c.relkind IN ('r','p','v','m','f')
              AND n.nspname NOT IN ('pg_catalog','information_schema')
              AND n.nspname NOT LIKE 'pg_toast%'
              AND NOT EXISTS (SELECT 1 FROM pg_depend d
                WHERE d.classid='pg_class'::regclass AND d.objid=c.oid AND d.deptype='e')
            ORDER BY 1,2,3
        """,
        "constraint": """
            SELECT n.nspname,c.relname,con.conname,con.contype,
                   pg_get_constraintdef(con.oid,true),con.convalidated,
                   con.condeferrable,con.condeferred
            FROM pg_constraint con
            JOIN pg_class c ON c.oid=con.conrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname NOT IN ('pg_catalog','information_schema')
              AND n.nspname NOT LIKE 'pg_toast%'
            ORDER BY 1,2,3
        """,
        "index": """
            SELECT n.nspname,c.relname,i.relname,pg_get_indexdef(i.oid),
                   x.indisunique,x.indisprimary,x.indisvalid
            FROM pg_index x JOIN pg_class c ON c.oid=x.indrelid
            JOIN pg_class i ON i.oid=x.indexrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname NOT IN ('pg_catalog','information_schema')
              AND n.nspname NOT LIKE 'pg_toast%'
              AND NOT EXISTS (SELECT 1 FROM pg_depend d
                WHERE d.classid='pg_class'::regclass AND d.objid=i.oid AND d.deptype='e')
            ORDER BY 1,2,3
        """,
        "partitioning": """
            SELECT n.nspname,c.relname,pt.partstrat,pg_get_partkeydef(c.oid),
                   COALESCE(pg_get_expr(pt.partexprs,pt.partrelid),'')
            FROM pg_partitioned_table pt JOIN pg_class c ON c.oid=pt.partrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname NOT IN ('pg_catalog','information_schema')
            ORDER BY 1,2
        """,
        "view": """
            SELECT n.nspname,c.relname,c.relkind,pg_get_viewdef(c.oid,true)
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE c.relkind IN ('v','m')
              AND n.nspname NOT IN ('pg_catalog','information_schema')
              AND NOT EXISTS (SELECT 1 FROM pg_depend d
                WHERE d.classid='pg_class'::regclass AND d.objid=c.oid AND d.deptype='e')
            ORDER BY 1,2
        """,
        "routine": """
            SELECT n.nspname,p.proname,pg_get_function_identity_arguments(p.oid),
                   pg_get_functiondef(p.oid)
            FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
            WHERE n.nspname NOT IN ('pg_catalog','information_schema')
              AND NOT EXISTS (SELECT 1 FROM pg_aggregate ag WHERE ag.aggfnoid=p.oid)
              AND NOT EXISTS (SELECT 1 FROM pg_depend d
                WHERE d.classid='pg_proc'::regclass AND d.objid=p.oid AND d.deptype='e')
            ORDER BY 1,2,3
        """,
        "aggregate": """
            SELECT n.nspname,p.proname,pg_get_function_identity_arguments(p.oid),
                   a.aggkind,a.aggnumdirectargs,a.aggtransfn::regprocedure::text,
                   a.aggfinalfn::regprocedure::text,a.aggcombinefn::regprocedure::text,
                   a.aggserialfn::regprocedure::text,a.aggdeserialfn::regprocedure::text,
                   a.aggtranstype::regtype::text
            FROM pg_aggregate a JOIN pg_proc p ON p.oid=a.aggfnoid
            JOIN pg_namespace n ON n.oid=p.pronamespace
            WHERE n.nspname NOT IN ('pg_catalog','information_schema')
              AND NOT EXISTS (SELECT 1 FROM pg_depend d
                WHERE d.classid='pg_proc'::regclass AND d.objid=p.oid AND d.deptype='e')
            ORDER BY 1,2,3
        """,
        "domain": """
            SELECT n.nspname,t.typname,format_type(t.typbasetype,t.typtypmod),
                   t.typnotnull,t.typdefault
            FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace
            WHERE t.typtype='d'
              AND n.nspname NOT IN ('pg_catalog','information_schema')
            ORDER BY 1,2
        """,
        "policy": """
            SELECT schemaname,tablename,policyname,permissive,roles,cmd,qual,with_check
            FROM pg_policies
            WHERE schemaname NOT IN ('pg_catalog','information_schema')
            ORDER BY 1,2,3
        """,
        "enum": """
            SELECT n.nspname,t.typname,e.enumlabel,e.enumsortorder
            FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace
            JOIN pg_enum e ON e.enumtypid=t.oid
            WHERE n.nspname NOT IN ('pg_catalog','information_schema')
            ORDER BY 1,2,4
        """,
        "trigger": """
            SELECT n.nspname,c.relname,t.tgname,pg_get_triggerdef(t.oid,true),
                   t.tgenabled
            FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE NOT t.tgisinternal
              AND n.nspname NOT IN ('pg_catalog','information_schema')
            ORDER BY 1,2,3
        """,
        "extension": """
            SELECT extname,extversion,n.nspname
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            ORDER BY 1
        """,
        "sequence_definition": """
            SELECT n.nspname,c.relname,s.seqstart,s.seqincrement,s.seqmin,
                   s.seqmax,s.seqcache,s.seqcycle
            FROM pg_sequence s JOIN pg_class c ON c.oid=s.seqrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname NOT IN ('pg_catalog','information_schema')
            ORDER BY 1,2
        """,
    }
    server_version = int(conn.execute("SHOW server_version_num").fetchone()[0])
    if server_version < 120000:
        queries["column"] = queries["column"].replace("a.attgenerated", "''::char")
    result = {}
    identity_columns = {
        "schema": (0,), "relation": (0, 1, 2), "column": (0, 1, 2),
        "constraint": (0, 1, 2), "index": (0, 1, 2), "view": (0, 1),
        "partitioning": (0, 1),
        "routine": (0, 1, 2), "aggregate": (0, 1, 2), "domain": (0, 1),
        "policy": (0, 1, 2), "enum": (0, 1, 2), "trigger": (0, 1, 2),
        "extension": (0,), "sequence_definition": (0, 1),
    }
    for kind, query in queries.items():
        for row in conn.execute(query).fetchall():
            identity = _canonical([row[index] for index in identity_columns[kind]])
            result[f"{kind}:{identity}"] = list(row)
    return result


def _compare_objects(source: dict, destination: dict) -> dict:
    source_keys, destination_keys = set(source), set(destination)
    common = source_keys & destination_keys
    changed = [
        {"object": key, "source": source[key], "destination": destination[key]}
        for key in sorted(common) if source[key] != destination[key]
    ]
    missing = [{"object": key, "definition": source[key]} for key in sorted(source_keys - destination_keys)]
    unexpected = [{"object": key, "definition": destination[key]} for key in sorted(destination_keys - source_keys)]
    return {
        "source_count": len(source),
        "destination_count": len(destination),
        "missing_count": len(missing),
        "unexpected_count": len(unexpected),
        "changed_count": len(changed),
        "missing": missing[:1000],
        "unexpected": unexpected[:1000],
        "changed": changed[:1000],
        "details_truncated": len(missing) + len(unexpected) + len(changed) > 1000,
    }


def _leaf_tables(conn) -> list[tuple[str, str]]:
    rows = conn.execute("""
        SELECT n.nspname,c.relname
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE c.relkind IN ('r','m')
          AND n.nspname NOT IN ('pg_catalog','information_schema')
          AND n.nspname NOT LIKE 'pg_toast%'
          AND NOT EXISTS (SELECT 1 FROM pg_inherits i WHERE i.inhrelid=c.oid)
        ORDER BY 1,2
    """).fetchall()
    return [(row[0], row[1]) for row in rows]


def _primary_key_columns(conn, schema: str, table: str) -> list[str]:
    return [row[0] for row in conn.execute("""
        SELECT a.attname
        FROM pg_index i
        JOIN pg_class c ON c.oid=i.indrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        JOIN unnest(i.indkey) WITH ORDINALITY AS k(attnum,ord) ON true
        JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum=k.attnum
        WHERE i.indisprimary AND n.nspname=%s AND c.relname=%s
        ORDER BY k.ord
    """, (schema, table)).fetchall()]


def _fingerprint_table(conn, schema: str, table: str, chunk_rows: int, heartbeat=None) -> dict:
    keys = _primary_key_columns(conn, schema, table)
    if keys:
        ordering = sql.SQL(", ").join(sql.Identifier(key) for key in keys)
        order_mode = "primary_key"
    else:
        # jsonb text is canonical and provides a deterministic order for heaps
        # without a primary key; this may require a server-side sort.
        ordering = sql.SQL('to_jsonb(t)::text COLLATE "C"')
        order_mode = "canonical_row_sort"
    statement = sql.SQL(
        "COPY (SELECT to_jsonb(t)::text FROM {} AS t ORDER BY {}) TO STDOUT"
    ).format(sql.Identifier(schema, table), ordering)
    chunks = []
    current = hashlib.sha256()
    in_chunk = 0
    total = 0
    with conn.cursor().copy(statement) as copy:
        for row in copy:
            current.update(row)
            in_chunk += 1
            total += 1
            if in_chunk >= chunk_rows:
                if heartbeat:
                    heartbeat({"table": f"{schema}.{table}", "rows_in_table": total})
                chunks.append({"partition": len(chunks), "rows": in_chunk, "sha256": current.hexdigest()})
                current = hashlib.sha256()
                in_chunk = 0
    if in_chunk:
        chunks.append({"partition": len(chunks), "rows": in_chunk, "sha256": current.hexdigest()})
    root = hashlib.sha256(_canonical(chunks).encode("utf-8")).hexdigest()
    return {"rows": total, "chunks": chunks, "sha256": root, "order": order_mode}


def _sequence_states(conn) -> dict[str, dict]:
    definitions = conn.execute("""
        SELECT n.nspname,c.relname,s.seqstart,s.seqincrement,s.seqmin,
               s.seqmax,s.seqcache,s.seqcycle
        FROM pg_sequence s JOIN pg_class c ON c.oid=s.seqrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname NOT IN ('pg_catalog','information_schema')
        ORDER BY 1,2
    """).fetchall()
    states = {}
    for schema, name, start, increment, minimum, maximum, cache, cycle in definitions:
        statement = sql.SQL("SELECT last_value,is_called FROM {}").format(sql.Identifier(schema, name))
        last_value, is_called = conn.execute(statement).fetchone()
        states[f"{schema}.{name}"] = {
            "start": start, "increment": increment, "min": minimum, "max": maximum,
            "cache": cache, "cycle": cycle, "last_value": last_value, "is_called": is_called,
        }
    return states


def validate_databases(source_record, destination_record, *, chunk_rows: int | None = None,
                       heartbeat=None) -> dict:
    """Run independent object, data, and sequence checks with bounded memory."""
    chunk_rows = chunk_rows or max(1, int(os.getenv(
        "CONDUIT_VALIDATION_CHUNK_ROWS", str(DEFAULT_FINGERPRINT_CHUNK_ROWS)
    )))
    started_at = datetime.now(UTC)
    started = time.monotonic()
    with _connect(source_record, "Conduit validation source") as source, _connect(
        destination_record, "Conduit validation destination"
    ) as destination:
        source_objects = _object_snapshot(source)
        destination_objects = _object_snapshot(destination)
        object_report = _compare_objects(source_objects, destination_objects)

        source_tables = _leaf_tables(source)
        destination_tables = set(_leaf_tables(destination))
        data_missing = sorted(set(source_tables) - destination_tables)
        data_unexpected = sorted(destination_tables - set(source_tables))
        data_mismatches = []
        data_totals = {"source_rows": 0, "destination_rows": 0, "tables_compared": 0}
        for index, (schema, table) in enumerate(source_tables, start=1):
            if (schema, table) not in destination_tables:
                continue
            source_fp = _fingerprint_table(source, schema, table, chunk_rows, heartbeat=heartbeat)
            destination_fp = _fingerprint_table(destination, schema, table, chunk_rows, heartbeat=heartbeat)
            data_totals["source_rows"] += source_fp["rows"]
            data_totals["destination_rows"] += destination_fp["rows"]
            data_totals["tables_compared"] += 1
            if (
                source_fp["rows"] != destination_fp["rows"]
                or source_fp["chunks"] != destination_fp["chunks"]
                or source_fp["order"] != destination_fp["order"]
            ):
                data_mismatches.append({
                    "table": f"{schema}.{table}",
                    "source": source_fp,
                    "destination": destination_fp,
                })
            if heartbeat:
                heartbeat({"tables_validated": index, "total_tables": len(source_tables),
                           "rows_validated": data_totals["source_rows"]})
        source_sequences = _sequence_states(source)
        destination_sequences = _sequence_states(destination)
        sequence_missing = sorted(set(source_sequences) - set(destination_sequences))
        sequence_unexpected = sorted(set(destination_sequences) - set(source_sequences))
        sequence_changed = [
            {"sequence": key, "source": source_sequences[key], "destination": destination_sequences[key]}
            for key in sorted(set(source_sequences) & set(destination_sequences))
            if source_sequences[key] != destination_sequences[key]
        ]

    data_report = {
        **data_totals,
        "chunk_rows": chunk_rows,
        "missing_partitions": [f"{s}.{t}" for s, t in data_missing],
        "unexpected_partitions": [f"{s}.{t}" for s, t in data_unexpected],
        "mismatched_partitions": data_mismatches[:1000],
        "mismatch_count": len(data_mismatches),
    }
    sequence_report = {
        "source_count": len(source_sequences),
        "destination_count": len(destination_sequences),
        "missing": sequence_missing,
        "unexpected": sequence_unexpected,
        "changed": sequence_changed[:1000],
        "mismatch_count": len(sequence_missing) + len(sequence_unexpected) + len(sequence_changed),
    }
    object_ok = not (object_report["missing_count"] or object_report["unexpected_count"] or object_report["changed_count"])
    data_ok = not (data_missing or data_unexpected or data_mismatches)
    sequences_ok = sequence_report["mismatch_count"] == 0
    passed = object_ok and data_ok and sequences_ok
    return {
        "status": "passed" if passed else "failed",
        "started_at": started_at.isoformat(),
        "duration_ms": max(1, round((time.monotonic() - started) * 1000)),
        "checks": {
            "objects": {"status": "passed" if object_ok else "failed", **object_report},
            "partitioned_data": {"status": "passed" if data_ok else "failed", **data_report},
            "sequences": {"status": "passed" if sequences_ok else "failed", **sequence_report},
        },
    }


def execute_native_validation(run_id: uuid.UUID, worker_id: str | None = None) -> None:
    """Validate a restored run and persist a durable report/event."""
    stage = None
    with SessionLocal() as db:
        run = db.get(MigrationRun, run_id)
        if run is None or run.pipeline_version != "pg_dump_restore_v1":
            return
        if run.status != "completed" or run.validation_status in {"passed", "failed"}:
            return
        active = db.query(MigrationRunStage).filter_by(
            run_id=run_id, stage="validation", status="running"
        ).order_by(MigrationRunStage.created_at.desc()).first()
        if active and active.heartbeat_at and (datetime.now(UTC) - active.heartbeat_at).total_seconds() < 1800:
            return
        plan = db.get(MigrationPlan, run.plan_id)
        source_record = db.get(DatabaseConnection, plan.source_connection_id) if plan else None
        destination_record = db.get(DatabaseConnection, plan.destination_connection_id) if plan else None
        source = SimpleNamespace(**{key: getattr(source_record, key) for key in ("host", "port", "database", "username", "password_encrypted", "sslmode")}) if source_record else None
        destination = SimpleNamespace(**{key: getattr(destination_record, key) for key in ("host", "port", "database", "username", "password_encrypted", "sslmode")}) if destination_record else None
        if not source or not destination:
            run.validation_status = "error"
            run.error_message = "Validation could not load source/destination connection records."
            db.commit()
            return
        if active:
            active.status = "interrupted"
            active.finished_at = datetime.now(UTC)
            active.error_code = "VALIDATION_WORKER_INTERRUPTED"
        attempt = db.query(MigrationRunStage).filter_by(run_id=run_id, stage="validation").count() + 1
        stage = MigrationRunStage(
            run_id=run_id, stage="validation", status="running", attempt=attempt,
            started_at=datetime.now(UTC), heartbeat_at=datetime.now(UTC), metrics={},
        )
        db.add(stage)
        run.validation_status = "running"
        run.stage = "validation"
        run.worker_id = worker_id or run.worker_id
        db.add(MigrationRunEvent(run_id=run_id, event_type="validation_started",
                                 details={"attempt": attempt, "worker_id": worker_id}))
        db.commit()
        db.refresh(stage)

    def heartbeat(metrics):
        with SessionLocal() as db:
            current = db.get(MigrationRunStage, stage.id)
            run = db.get(MigrationRun, run_id)
            if current and current.status == "running":
                current.heartbeat_at = datetime.now(UTC)
                current.metrics = metrics
            if run:
                run.heartbeat_at = datetime.now(UTC)
            db.commit()

    try:
        report = validate_databases(source, destination, heartbeat=heartbeat)
        with SessionLocal() as db:
            run = db.get(MigrationRun, run_id)
            current = db.get(MigrationRunStage, stage.id)
            now = datetime.now(UTC)
            run.validation_status = report["status"]
            run.mismatch_rows = sum(
                abs(item["source"]["rows"] - item["destination"]["rows"])
                for item in report["checks"]["partitioned_data"]["mismatched_partitions"]
            )
            run.stage = "validation_complete" if report["status"] == "passed" else "validation_failed"
            current.status = "completed"
            current.finished_at = now
            current.heartbeat_at = now
            current.metrics = {
                "duration_ms": report["duration_ms"],
                "status": report["status"],
                "tables_compared": report["checks"]["partitioned_data"]["tables_compared"],
                "rows_compared": report["checks"]["partitioned_data"]["source_rows"],
                "object_mismatches": (
                    report["checks"]["objects"]["missing_count"]
                    + report["checks"]["objects"]["unexpected_count"]
                    + report["checks"]["objects"]["changed_count"]
                ),
                "data_mismatches": report["checks"]["partitioned_data"]["mismatch_count"],
                "sequence_mismatches": report["checks"]["sequences"]["mismatch_count"],
            }
            db.add(MigrationRunEvent(run_id=run_id, event_type="validation_finished",
                                     details={"validation": report}))
            db.commit()
    except Exception as exc:
        logger.exception("Independent validation failed for migration run %s", run_id)
        with SessionLocal() as db:
            run = db.get(MigrationRun, run_id)
            current = db.get(MigrationRunStage, stage.id)
            now = datetime.now(UTC)
            if run:
                run.validation_status = "error"
                run.stage = "validation_error"
                run.error_message = f"ValidationError: {str(exc)[:1000]}"
                run.heartbeat_at = now
            if current:
                current.status = "failed"
                current.finished_at = now
                current.error_code = type(exc).__name__[:80]
                current.error_message = str(exc)[:8000]
            db.add(MigrationRunEvent(run_id=run_id, event_type="validation_failed",
                                     details={"error_type": type(exc).__name__, "message": str(exc)[:1000]}))
            db.commit()


def process_pending_validations(limit: int = 4, worker_id: str | None = None) -> int:
    """Recover completed restores whose validation was not yet started/finished."""
    with SessionLocal() as db:
        pending = db.query(MigrationRun.id).filter(
            MigrationRun.pipeline_version == "pg_dump_restore_v1",
            MigrationRun.status == "completed",
            MigrationRun.validation_status.in_(("pending", "running", "error")),
        ).order_by(MigrationRun.finished_at).limit(limit).all()
    for (run_id,) in pending:
        execute_native_validation(run_id, worker_id=worker_id)
    return len(pending)
