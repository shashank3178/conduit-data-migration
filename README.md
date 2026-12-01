# Conduit — PostgreSQL Data Migration Platform

CONDUIT is a PostgreSQL-to-PostgreSQL migration workbench using Next.js 15, React 19, Tailwind, FastAPI, SQLAlchemy, Psycopg 3, and PostgreSQL. Its workflow is **projects → database connections → discovery → migration planning → preflight → native engine (pg_dump/pg_restore archive or pgcopydb streaming) → validation**.

> Implemented: authenticated projects, Fernet-encrypted connections, catalog discovery, migration planning, a durable pg_dump/pg_restore archive engine, and an optional pgcopydb streaming engine. Runs persist stage attempts, heartbeats, engine-specific progress, and failure diagnostics in metadata PostgreSQL. Historical row-copy records remain readable, but queued legacy jobs are marked failed with an explicit retirement message.

## Architecture

~~~text
Browser (Next.js) → Auth0 session/server actions → FastAPI /api/v1 (JWT RS256/JWKS)
                                                 ├─ Metadata PostgreSQL (plans, runs, stages, artifacts)
                                                 ├─ Source PostgreSQL → pg_dump (directory archive)
                                                 ├─ Shared artifact storage (checksum + manifest)
                                                 └─ Destination PostgreSQL ← pg_restore (parallel jobs)
~~~

| Service | Local address |
|---|---|
| Frontend | http://localhost:3000 |
| Backend | http://localhost:8000 |
| Swagger | http://localhost:8000/docs |
| Metadata DB | Configured PostgreSQL endpoint |
| Source DB | Configured PostgreSQL endpoint (e.g. Neon or Supabase) |
| Destination DB | Configured PostgreSQL endpoint (e.g. Neon or Supabase) |

## How the migration works (native PostgreSQL pipeline)

1. **Authentication and project scope:** existing Auth0 RS256/JWKS validation, project ownership checks, and encrypted connection records are retained unchanged.
2. **Discovery and planning:** existing catalog discovery supplies source table candidates, relation sizes, and metadata. The archive covers the complete database, including functions, types, sequences, views, extension declarations and other dependencies. Native restore preserves source schema/table names and column definitions; the legacy column-mapping editor is informational and is not applied.
3. **Preflight:** worker checks source/destination reachability, PostgreSQL major-version compatibility, encoding and collation compatibility, and destination restore prerequisites. Existing schemas (including provider-created public schemas) and already-installed extensions are reused. Unrelated destination objects are retained. Same-name table/view/type/function conflicts fail during restore by default; the engine does not silently overwrite them.
4. **Dump:** worker executes parallel `pg_dump --format=directory --jobs=N` for the complete database. The plan's regular-table selection is a coverage check, not a subset filter; complete dumps preserve functions, types, sequences, views, extensions, and other dependencies. Credentials are passed through a short-lived private pgpass file, never command-line arguments. PostgreSQL's parallel dump workers use a consistent exported snapshot.
5. **Artifact:** the directory archive is stored beneath `CONDUIT_ARTIFACT_ROOT/<run-id>/archive`. Metadata PostgreSQL stores its URI, byte size, SHA-256 checksum, file manifest, and lifecycle state. A completed artifact is reused after restore failure; workers must share the configured artifact directory.
6. **Restore:** worker executes `pg_restore --format=directory --jobs=N --exit-on-error`. First attempts do not use destructive flags. The restore TOC omits CREATE SCHEMA/EXTENSION entries when those schemas/extensions already exist. Other same-name object conflicts fail by default. Destructive replacement is only enabled through an explicit conflict policy; retries never implicitly authorize destructive cleanup.
7. **Durable state and recovery:** each run has persisted preflight/dump/restore stage records, attempt counters, start/finish/heartbeat timestamps, exit codes, metrics and bounded error output. Worker leases are coordinated using metadata PostgreSQL `FOR UPDATE SKIP LOCKED`. Expired workers are requeued; a completed dump is not repeated.
8. **Cancellation:** cancellation is recorded in metadata PostgreSQL and the worker terminates the PostgreSQL CLI process group. The run is marked cancelled only after the subprocess exits.
9. **Metrics:** source selected relation footprint, archive bytes, restored database size, dump/restore durations and archive MiB/s are recorded separately. Physical relation bytes and logical archive bytes are different measurements and must not be interpreted as equal.
10. **Validation:** an independent post-restore stage compares database objects, table data fingerprints and sequence state, producing a durable validation report.

Migration execution is dispatched through a common engine registry. The registered engines are `pg_dump_restore_v1` (default archive engine) and `pgcopydb_stream_v1` (streaming COPY engine); additional engines can implement the same contract without changing the worker queue. Each new run records its destination conflict policy (`fail` or `replace`), ownership mode (`current_user` or `preserve`), and privilege mode (`omit` or `preserve`) in the durable run event. The native pipeline no longer requires identical server major versions or all discovered regular tables to be selected. Its client compatibility check requires pg_dump to be at least as new as the source server and pg_restore to understand the produced archive; native downgrade to an older PostgreSQL major is not supported. The native pipeline remains PostgreSQL-to-PostgreSQL logical archive migration. It is not CDC/continuous replication and does not provide zero-downtime cutover. The archive contains PostgreSQL extension declarations, not extension binaries; install compatible extension packages on the destination server before production runs.
## Setup (Windows PowerShell)

Prerequisites: Git, Python 3.11+, Node.js 20+ LTS, reachable metadata/source/destination PostgreSQL endpoints, compatible PostgreSQL client tools, and an Auth0 application/API. Docker is not required.

### 1. Clone and configure
~~~powershell
git clone https://github.com/shashank3178/conduit-data-migration.git
cd conduit-data-migration
git checkout redesign/pgdump-restore-pipeline
New-Item -ItemType File backend/.env -Force
New-Item -ItemType File frontend/.env.local -Force
~~~
Edit backend/.env:
- DATABASE_URL=postgresql+psycopg://<metadata-user>:<password>@<metadata-host>:5432/<metadata-db>
- AUTH0_DOMAIN (tenant domain without scheme)
- AUTH0_ISSUER (exact issuer URL including trailing slash)
- AUTH0_AUDIENCE=https://api.conduit.local
- CONNECTION_ENCRYPTION_KEY (stable Fernet key)

Generate Fernet key:
~~~powershell
cd backend
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
cd ..
~~~
Configure frontend/.env.local with the Auth0 environment variables consumed by the Next.js authentication configuration (client ID, client secret, issuer/domain, audience and AUTH0_SECRET). Never commit real secrets.

### 2. Configure PostgreSQL endpoints

Use your existing metadata PostgreSQL server (managed through pgAdmin if desired), and register source/destination endpoints such as Neon and Supabase in the application. pgAdmin is a database client, not the database server. Use provider-required SSL settings.

### 3. Install backend
~~~powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
~~~
Alembic upgrades run automatically when the API or worker starts. A PostgreSQL advisory lock serializes concurrent startup upgrades; a migration failure prevents that process from starting. You do not need to run `alembic upgrade head` after pulling updates.

### 4. Install frontend
In another terminal:
~~~powershell
cd conduit-data-migration\frontend
npm ci
~~~

## Run the app locally

**Terminal 1 — backend:**
~~~powershell
cd conduit-data-migration\backend
.\.venv\Scripts\Activate.ps1
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
~~~

**Terminal 2 — migration worker:**
~~~powershell
cd conduit-data-migration\backend
.\\.venv\Scripts\Activate.ps1
python -m app.worker
~~~
Keep at least one worker running; multiple worker processes may share the PostgreSQL-backed queue. Each worker process can also run multiple jobs concurrently by setting `CONDUIT_WORKER_CONCURRENCY` (default `1`, maximum `32`). Start with `2` and increase only after checking source/destination connection limits, metadata pool capacity, and database CPU/IO. The API and worker are already separate processes; the API only enqueues durable jobs.

**Terminal 3 — frontend:**
~~~powershell
cd conduit-data-migration\frontend
npm run dev
~~~

Visit http://localhost:3000 and sign in with Auth0. Open Dashboard → Migration planning. Swagger: http://localhost:8000/docs.

## Run a migration

1. Sign in and create a project.
2. Register the source PostgreSQL connection and destination PostgreSQL connection. Use each provider's connection URI/host, database, username, password and SSL requirements.
3. Test both connections and run discovery.
4. Create and validate a migration plan.
5. Confirm the source database is the intended migration scope. The native archive workflow migrates the complete database; table checkboxes and column mappings do not filter or transform the archive.
6. Review the destination conflict policy. Unrelated existing destination objects are retained. Same-name object conflicts fail by default. Explicit `replace` mode is destructive and must only be used after a backup. Dependency-safe `skip` mode is not currently available.
7. Start the migration and monitor preflight, dump, artifact, restore and validation stages.
8. Review the validation report before directing application traffic to the destination.

Use dedicated non-production databases when first testing a provider connection. Do not use production databases for integration tests or destructive replacement experiments.

## API/authentication

Protected APIs use Auth0 access tokens for audience https://api.conduit.local. FastAPI validates RS256/JWKS signature, issuer, and audience. Next.js server actions obtain tokens and forward them; tokens are not passed into client components.

- /users/me and /projects
- /projects/{project_id}/connections (CRUD/test)
- /projects/{project_id}/connections/{connection_id}/discover and /discovery
- /projects/{project_id}/migration-plans (plan, selection, mapping, validation, DDL)
- /projects/{project_id}/migration-plans/{plan_id}/runs (queue/list/status/table progress/cancel/resume)
- /projects/{project_id}/migration-plans/{plan_id}/runs/{run_id}/errors (row-level rejects) and /retry-errors (retry quarantined rows)
- /projects/{project_id}/migration-plans/{plan_id}/runs/{run_id}/events (audit/telemetry) and /pipeline (native stages/artifact manifest)
- /projects/{project_id}/migration-plans/{plan_id}/runs/{run_id}/report and /report.csv (JSON/CSV exports)

Swagger Authorize: Bearer <access-token>. Do not paste real tokens into chat, source, commits, or logs.

## Code map

| Concern | Source |
|---|---|
| JWT and project ownership | backend/app/api/dependencies.py |
| Settings/DB session | backend/app/core/config.py; backend/app/db/session.py |
| Connection encryption/test | backend/app/services/connection_service.py |
| Catalog discovery | backend/app/services/discovery_service.py |
| Plan/mapping/validation | backend/app/services/migration_plan_service.py |
| Type allow-list and DDL | backend/app/services/migration_ddl.py |
| Native dump / artifact / restore pipeline | backend/app/services/native_migration_pipeline.py; postgres_tools.py; postgres_archive.py |
| Durable queue lease / recovery | backend/app/services/migration_queue.py |
| Durable worker dispatch and stage heartbeat | backend/app/worker.py |
| Native pipeline state models / Alembic revision | backend/app/models/migration_pipeline.py; backend/migrations/versions/a9b7c4d2e610_native_dump_restore_pipeline.py |
| Run/checkpoint/error/event models | backend/app/models/migration_run.py; backend/migrations/versions/f6a1b2c3d4e5_phase6_reliability.py |
| Plan/run APIs | backend/app/api/routes/migration_plans.py; migration_runs.py |
| Run models/revision | backend/app/models/migration_run.py; backend/migrations/versions/c81f3a9d2e40_add_migration_execution.py |
| Planning/execution UI | frontend/src/app/dashboard/migration-planning/planning-client.tsx; execution-panel.tsx |

## Checks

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

Automated backend tests cover discovery serialization, DDL generation, checkpoint key serialization, and write-outcome accounting. Run the complete suite and exercise UPSERT, worker restart, row rejects, and reconciliation against disposable PostgreSQL databases before production use.

## Safety and limitations

- A worker crash after a destination commit but before metadata checkpoint commit can replay the last batch. INSERT_ONLY and UPSERT are idempotent for the configured conflict key, but cross-database atomic commits are not provided; aggregate counters after an ambiguous crash need reconciliation.
- Native archive migration does not require primary keys. The historical row-copy executor still requires a mapped primary key for checkpointing.
- UPSERT is source-authoritative and requires a matching destination unique/primary-key constraint. It does not synchronize deletes or resolve concurrent writes from two authoritative systems.
- Transient connection failures are retried; row-level constraint/conversion failures are quarantined. Correct the underlying issue and start a new idempotent run to retry rejected rows.
- Validation compares mapped columns and keys exactly. It is streaming, but a full table scan can add substantial runtime and database load.
- Foreign-key dependency scheduling, delete synchronization, schema alteration, and cross-database distributed transactions remain outside this implementation.
- The native pipeline preserves source schema/table names and does not support destination table/column renaming or heterogeneous type transformations. Existing unrelated destination objects are retained; existing schemas and installed extensions are reused; other same-name conflicts fail by default. Destructive replacement must be explicitly enabled. Do not pre-create destination tables.
- Back up data, use least privilege and SSL for remote databases, and never log secrets or sensitive row payloads.

## Step guides
- [Architecture](docs/ARCHITECTURE.md)
- [Data connections](docs/DATA_CONNECTIONS.md)
- [Data discovery](docs/DATA_DISCOVERY.md)
- [Migration planning](docs/MIGRATION_PLANNING.md)
- [Migration execution](docs/MIGRATION_EXECUTION.md)

Documentation uses product step/domain names rather than historical phase numbers.


### Native pipeline configuration

Install PostgreSQL client binaries compatible with the source and destination server majors on every worker. The worker discovers versioned installations on PATH, standard Windows PostgreSQL installation directories, `/usr/lib/postgresql/*/bin`, and `/usr/local/pgsql*/bin`. Set `CONDUIT_PG_BIN_DIR` for one preferred installation or `CONDUIT_PG_BIN_DIRS` to a path-separated list of installation `bin` directories. The selector chooses the lowest compatible dump/restore pair and retains the selected archive tool version for restart recovery. Native archive restore supports same-major and forward-major migrations, not major-version downgrades. Set `CONDUIT_ARTIFACT_ROOT` to a persistent directory shared by all workers (for example, a mounted volume); the default is `backend/storage/migration-artifacts` and is suitable only for a single-host development setup. Tune `CONDUIT_PG_DUMP_JOBS` and `CONDUIT_PG_RESTORE_JOBS` independently (defaults: 4; maximum: 32). Effective parallelism is reduced automatically to fit currently available source/destination connections; the selected job counts are recorded in preflight metrics. `CONDUIT_PG_DUMP_COMPRESSION` defaults to 0 for throughput and accepts 0–9; increase it when artifact storage or network transfer is the bottleneck. Configure `CONDUIT_PG_TOOL_TIMEOUT_SECONDS` (default 86400) and `CONDUIT_ARTIFACT_CHECKSUM_WORKERS` (default 4, maximum 16). Artifact checksums are computed concurrently after dump completion and verified before a resumed restore. Restore cleanup is limited to objects in the archive TOC and only enabled by the explicit `replace` policy. A failed/interrupted `fail`-policy restore is never automatically cleaned because the engine cannot safely distinguish pre-existing conflicts from partially restored objects. Ownership defaults to the connected destination user and ACLs are omitted; run options can request preservation when source roles exist at the destination and the destination account has sufficient privileges. Post-restore catalog validation compares relations, columns, constraints, routines and types without scanning table data. Ensure artifact storage has capacity for the full compressed/logical archive plus working space.

### Native migration throughput and size metrics

- Per-table and database footprint use PostgreSQL `pg_total_relation_size`; table size includes indexes and TOAST storage and is a storage estimate, not exact transfer bytes.
- Per-batch `logical_bytes` is the UTF-8 JSON-serialized size of the fetched row payload. It is a repeatable application-level estimate, not TCP/TLS wire-byte accounting.
- Source fetch duration and destination write duration are measured separately. Destination write duration includes the destination transaction and commit.
- Database round-trip latency is measured with a `SELECT 1` probe after connecting. It is a baseline RTT measurement, not continuous packet-level latency.
- The UI therefore labels byte progress and ETA as approximate. For exact wire throughput, instrument the worker's client socket/driver layer or use database/network telemetry from the hosting provider.
- `CONDUIT_WORKER_CONCURRENCY` controls concurrent migration jobs per worker process (default 1, maximum 32). Increase gradually; concurrency multiplies source, destination, and metadata connection demand. Multiple worker processes remain supported through the durable `SKIP LOCKED` queue.


## Streaming migration engine (Phase 3)

The registered `pgcopydb_stream_v1` engine is an optional full-database logical streaming path alongside the default `pg_dump_restore_v1` archive engine. It uses pgcopydb for direct COPY streaming, parallel table workers, parallel index/constraint creation, same-table splitting for oversized relations, sequence/large-object handling, and extension-aware TimescaleDB/Citus hooks. The engine supports same-major and forward-major PostgreSQL migrations without requiring source and destination major versions to match; major-version downgrades are rejected and schema/extension compatibility must still be verified.

Install pgcopydb on the worker host (Debian/Ubuntu with PGDG: `sudo apt-get install pgcopydb`; macOS: `brew install pgcopydb`). Configure `CONDUIT_PGCOPYDB_PATH` if the executable is not on PATH. Native Windows workers are not supported by upstream pgcopydb; use WSL2 or a Linux worker host. This does not introduce a Docker dependency. The API and worker can be on separate hosts if the worker can reach metadata PostgreSQL, source/destination databases, and the persistent `CONDUIT_PGCOPYDB_WORK_ROOT`.

The execution UI lets operators choose the engine and set table/index concurrency and the large-table split threshold. Zero job counts use adaptive defaults bounded by database connection headroom and CPU capacity. Run progress is persisted as migration events and stage metrics; pgcopydb's SQLite work catalog and logs are retained for resume/diagnostics. Resuming after a lost snapshot uses pgcopydb's `--resume --not-consistent` mode, so strict point-in-time consistency requires source write quiescence or a separately configured CDC/cutover workflow. Phase 3 does not enable `--follow` or claim zero-downtime replication.

See [Migration execution](docs/MIGRATION_EXECUTION.md#pgcopydb-streaming-execution-pgcopydb_stream_v1) for installation, environment settings, compatibility caveats, extension requirements and recovery behaviour.
