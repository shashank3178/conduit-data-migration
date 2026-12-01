# Migration execution and reliability

The API queues jobs in metadata PostgreSQL; a separately operated worker claims and executes them. The current `pg_dump_restore_v1` engine is database-scoped and transfers the complete source database, regardless of table checkboxes. Its archive includes schema and data objects; table selection and column mappings do not filter this engine. Selective table migration belongs to the future logical COPY engine.

## Start the API after configuring the metadata PostgreSQL URL. Alembic migrations are applied automatically during startup.

Run the API in one terminal:

~~~powershell
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
~~~

Run one or more durable workers in separate terminals:

~~~powershell
python -m app.worker
~~~

The worker queue uses PostgreSQL row locks (FOR UPDATE SKIP LOCKED); no Redis or Celery service is required. Multiple workers may process different runs concurrently.

## Native archive execution (`pg_dump_restore_v1`)

The native engine writes a PostgreSQL directory archive with parallel `pg_dump`, verifies the artifact checksum, restores with parallel `pg_restore`, and runs catalog-level structural validation. The worker selects a compatible client pair from configured binary directories. `pg_dump` must be at least as new as the source server, the restore client must understand the archive, and the destination major must not be older than the source major. Encoding differences are allowed with a warning; unrepresentable text can still fail during restore. Collation differences are reported because they can change string ordering semantics.

Parallel job counts are capped by the live connection headroom reported by each provider. `CONDUIT_PG_DUMP_JOBS` and `CONDUIT_PG_RESTORE_JOBS` are upper bounds, not guaranteed worker counts.

Queue options include `conflict_policy` (`fail` or `replace`), `ownership_mode` (`current_user` or `preserve`), and `privilege_mode` (`omit` or `preserve`). `fail` never drops existing objects. `replace` uses `pg_restore --clean --if-exists` with the archive TOC list, so cleanup is limited to objects in that archive; back up the destination first. `current_user` and `omit` are managed-database-friendly defaults. `preserve` requires source roles to exist at the destination and sufficient role/ownership/grant privileges.

If a restore is interrupted, the immutable archive is reused. The engine does not automatically clean a failed `fail`-policy restore because that could delete a pre-existing same-name destination object. A run originally queued with `replace` may clean only the archive-listed objects when it is resumed. A run queued with `fail` is never silently upgraded to destructive cleanup; if it left partial objects, start a new run with explicit `replace` authorization after reviewing the target. If restore completed but validation was interrupted, the engine revalidates without replaying the restore.

## Legacy row-copy execution semantics

The following write-strategy and per-table checkpoint notes describe the historical row-copy executor, not the native archive engine.

## Start a migration

1. Complete source and destination discovery.
2. Create and validate a plan.
3. Apply destination DDL where required.
4. Select a batch size (100–10,000).
5. Select INSERT_ONLY or UPSERT.
6. Queue the migration. A queued run remains queued until a worker claims it.
7. Inspect run, per-table progress, events and row errors.

Example native archive request body:

~~~json
{
  "pipeline_version": "pg_dump_restore_v1",
  "conflict_policy": "fail",
  "ownership_mode": "current_user",
  "privilege_mode": "omit"
}
~~~

The historical batch-size and write-strategy fields remain accepted for backward compatibility but do not control `pg_dump`/`pg_restore` execution.

Example legacy row-copy request body:

~~~json
{
  "batch_size": 1000,
  "write_strategy": "UPSERT",
  "max_retries": 3
}
~~~

### Write strategies

- INSERT_ONLY inserts new rows and skips any destination unique-key conflict.
- UPSERT inserts new rows and updates existing rows when mapped non-key values differ. It uses the source primary key as the conflict target and requires the corresponding unique/primary-key constraint on the destination.
- The source is authoritative for UPSERT. This implementation does not merge concurrent writes or synchronize deletes.

All source primary-key columns must be included and mapped. Checkpointed execution requires a primary key and currently supports integer, numeric, UUID, date, timestamp and text-like scalar key types. Unsupported or missing keys fail clearly rather than falling back to unsafe OFFSET paging.

## Reliability model

- Jobs are persisted in migration_runs.
- Workers claim queued jobs using SELECT FOR UPDATE SKIP LOCKED.
- Each table stores a maximum source key and the last committed keyset checkpoint.
- Destination batches commit independently; metadata progress is committed after each destination batch.
- Workers update heartbeats. Stale running jobs are returned to the queue and resumed from the last checkpoint.
- Transient destination connection failures are retried with bounded exponential backoff.
- A failed batch is isolated row by row under savepoints; rejected rows are written to migration_row_errors without storing source payloads.
- Cancellation is cooperative between batches.
- Resume is available for failed/cancelled runs. The retry-errors action replays affected tables from the beginning using the selected idempotent write strategy; prior quarantined row errors are marked resolved when those keys succeed.

Because source and destination are separate PostgreSQL transactions, there is no distributed atomic commit. A worker crash after a destination commit but before metadata checkpoint persistence can replay the last batch. INSERT_ONLY/UPSERT are idempotent for the selected key, but counters may classify replayed rows as skipped rather than preserving the original attempt's insert/update classification.

## Counters and validation

The API persists inserted, updated, skipped and failed row counts at run and table level. For each input row, the expected accounting is:

~~~text
source rows = inserted + updated + skipped + failed
~~~

After each table transfer, a streaming primary-key merge compares mapped source and destination columns. It counts missing, extra and changed rows without loading the entire table into application memory. Validation is marked passed only when there are no mismatches or quarantined rows.

This validation is exact for the mapped columns and primary-key ordering. It scans the source and destination tables and may increase runtime and database load. Existing destination-only rows are reported as extra rows; this is intentional for strict reconciliation.

## API

- POST /api/v1/projects/{project_id}/migration-plans/{plan_id}/runs — queue run
- GET /api/v1/projects/{project_id}/migration-plans/{plan_id}/runs — list runs
- GET .../runs/{run_id} — counters and status
- GET .../runs/{run_id}/tables — per-table progress
- GET .../runs/{run_id}/errors — row-level quarantined failures (up to 5,000)
- POST .../runs/{run_id}/retry-errors — reprocess affected tables and retry quarantined rows
- GET .../runs/{run_id}/events — queue, worker, batch and validation event history
- POST .../runs/{run_id}/resume — resume failed/cancelled run from persisted checkpoint
- POST .../runs/{run_id}/cancel — request cooperative cancellation

## Destination conflict behaviour

The native archive restore retains unrelated existing destination objects. Same-name conflicts fail by default. An explicitly configured `replace` policy cleans only the archive TOC objects. Dependency-safe skip-on-conflict is not implemented. Ownership and ACL preservation are opt-in because managed providers often restrict role creation, ownership changes and grants.

## Operational checks

From backend/:

~~~powershell
ruff check app tests
pytest -q
alembic current
alembic heads
~~~

From frontend/:

~~~powershell
npm run lint
npm run build
~~~

Test both strategies, unchanged UPSERT rows, composite primary keys, invalid destination rows, worker termination/restart, cancellation, and exact reconciliation against disposable PostgreSQL databases.

## Limitations

- No distributed transaction spans metadata and destination databases.
- A worker is a separately managed process; deployment must supervise it and keep at least one worker online.
- Retry is bounded for transient connection failures. Quarantined row errors are visible for diagnosis; correct the data/schema issue and start a new idempotent run to retry.
- Foreign-key dependency scheduling, delete synchronization, full schema alteration, and multi-source conflict resolution are not implemented.


## pgcopydb streaming execution (`pgcopydb_stream_v1`)

The optional `pgcopydb_stream_v1` engine performs a full database clone using direct PostgreSQL COPY streams. It is a separate engine from `pg_dump_restore_v1`; both are full-database engines and neither uses the plan's selected-table checkboxes as a filter.

### Install the runtime

The API/worker host must have the external `pgcopydb` executable installed. The backend detects it with `CONDUIT_PGCOPYDB_PATH` first, then `PATH`, and validates it by running `pgcopydb --version`.

- Debian/Ubuntu with the PostgreSQL PGDG repository configured: `sudo apt-get install pgcopydb`
- macOS with Homebrew: `brew install pgcopydb`
- Windows development: run the worker in WSL2 or on a Linux host. The upstream pgcopydb distribution does not provide a native Windows executable. Docker is not required.
- Optional explicit executable: `CONDUIT_PGCOPYDB_PATH=/absolute/path/to/pgcopydb`

The API can remain on Windows if the worker is operated separately on a supported Linux host, provided that host can reach metadata PostgreSQL, both endpoint databases, and the shared work directory.

### Runtime settings

| Setting | Default | Meaning |
|---|---:|---|
| `CONDUIT_PGCOPYDB_WORK_ROOT` | `storage/pgcopydb` | Durable per-run pgcopydb work directories; preserve this across worker restarts |
| `CONDUIT_PGCOPYDB_TABLE_JOBS` | up to 8 | Default table COPY concurrency when the request uses 0 |
| `CONDUIT_PGCOPYDB_INDEX_JOBS` | up to 8 | Default index concurrency when the request uses 0 |
| `CONDUIT_PGCOPYDB_MAX_JOBS` | 16 | Upper bound for adaptive concurrent jobs |
| `CONDUIT_PGCOPYDB_SPLIT_LARGER_THAN_BYTES` | 10 GiB | Server-side default split threshold; run-level setting takes precedence |
| `CONDUIT_PGCOPYDB_REQUIREMENTS_FILE` | unset | Optional pgcopydb extension requirements JSON |

The UI exposes table jobs, index jobs and large-table split threshold. A value of 0 for either job count selects the configured adaptive default. Effective concurrency is capped using destination connection headroom and CPU limits. pgcopydb internally schedules COPY workers, index/constraint workers and restore workers; these settings are upper bounds, not promises of simultaneous database connections.

### What it does

- Copies table data using direct COPY streams rather than a per-table application buffer or intermediate table-data archive.
- Runs independent table COPY tasks concurrently.
- Splits oversized tables into multiple non-overlapping work units using pgcopydb's supported split strategy.
- Builds indexes and constraints concurrently after their table data is ready.
- Restores schema pre-data and post-data, sequences, large objects and supported database objects as part of the clone.
- Uses pgcopydb's built-in TimescaleDB and Citus extension hooks when those extensions are detected. Both source and destination must have the relevant extension installed. The preflight fails when a source extension is missing on the destination; provider-specific extension packages and privileges remain prerequisites.
- Persists the pgcopydb work directory and log per migration run. Progress messages and heartbeats are written to migration events and stage metrics.

Connection credentials are passed to pgcopydb through its documented source/target URI environment variables, not command-line arguments. The environment is scoped to the child process; do not enable shell command tracing on production workers.

### Cross-major compatibility

Unlike archive-client compatibility, pgcopydb transfers logical PostgreSQL data and is intended for migrations between PostgreSQL major versions. The engine detects and records both server versions and supports same-major or forward-major migrations; it rejects major-version downgrades. This does not guarantee every schema feature, extension, collation, cast or provider-specific object is compatible. The destination must have compatible extensions installed and destination-side schema privileges. Always run a rehearsal migration and application validation before cutover.

### Failure recovery and consistency

The same per-run work directory is reused on retry. When pgcopydb's SQLite work catalog exists, the worker invokes `pgcopydb clone --resume --not-consistent`; completed table/index work is reused and an interrupted COPY transaction is retried. The pgcopydb log is retained for diagnostics.

Important: pgcopydb requires `--not-consistent` for resume after the original exported snapshot is gone. A resumed run can therefore use a newer source snapshot for remaining work. For a strict point-in-time copy, quiesce source writes for the full migration or use a separately designed CDC/cutover workflow. Phase 3 does not enable `--follow` or promise zero-downtime replication.

The destination database must already exist. `fail` is the default conflict policy. `replace` enables pgcopydb's `--drop-if-exists` behaviour and is destructive; back up the destination and review the objects before selecting it. The engine never enables replacement implicitly during recovery.

### Example run request

```json
{
  "pipeline_version": "pgcopydb_stream_v1",
  "conflict_policy": "fail",
  "ownership_mode": "current_user",
  "privilege_mode": "omit",
  "table_jobs": 0,
  "index_jobs": 0,
  "split_tables_larger_than_bytes": 10737418240
}
```

The existing `pg_dump_restore_v1` engine remains the default and continues to use its archive artifact, restore and validation workflow. pgcopydb runs do not produce a directory dump artifact; inspect their stage metrics and retained work-directory log instead.
