# PostgreSQL dump/restore migration engine redesign

## Objective
Replace the default row-extraction/application-write executor with PostgreSQL-native archive migration. Product flow: Project → Connections → Discovery → Migration plan → Preflight → Dump → Restore → Validation → Report.

Retain the authenticated project, encrypted connection, discovery, planning and durable-worker foundations. Retire the old row-based executor from the default path. Keep a compatibility adapter only while historical runs/API contracts are migrated.

## Current-state findings (main)
- Stack: Next.js 15 / React 19, FastAPI, SQLAlchemy, Psycopg 3, metadata PostgreSQL, Auth0 JWT.
- API and worker are separate processes. Jobs are persisted in metadata PostgreSQL and claimed with PostgreSQL SKIP LOCKED; worker concurrency is configurable.
- backend/app/services/migration_execution.py currently performs keyset extraction and application-level destination writes. It includes checkpoints, retry, row quarantine and streaming key/value reconciliation.
- Discovery is metadata-only and already captures relation storage size. Physical size estimates must not be conflated with archive bytes.
- Planning includes table/column mappings and DDL preparation. For same-engine PostgreSQL dump/restore, mappings are not the transfer mechanism; retain them only for a future heterogeneous/transform path.
- feat/copy-and-native-postgres-engines is 44 commits ahead and 13 behind main (diverged). It adds COPY/staging/native engine code, but is not a clean fast-forward candidate. PR #16 explicitly states pg_dump/pg_restore is not integrated into the scheduler.
- Open PR #16 adds COPY/fingerprint logic, not the requested integrated dump/restore pipeline. PR #18 further modifies COPY staging. Neither should be merged blindly.
- v2/rebuild is out of scope.

## Target architecture
Next.js UI → FastAPI (Auth0/JWKS and project authorization) → durable metadata queue → stage workers:
1. Preflight worker (capability, permissions and capacity checks).
2. Dump worker (pg_dump, consistent source snapshot).
3. Artifact store (local scratch for development; object storage for distributed workers).
4. Restore worker (pg_restore with bounded parallelism).
5. Validation worker (catalog, object, data and sequence validation).

A run is a durable state machine: queued → preflight → dumping → dump_complete → restoring → restore_complete → validating → succeeded. Terminal states: failed, cancelled, needs_attention. Persist stage timestamps, attempts, heartbeat, exit code, sanitized stderr, artifact reference and retry classification.

## Pipeline design

### 1. Project and connections
Retain project CRUD and encrypted connection secrets. Preflight must check server version, client matching tool/server major versions, SSL, encoding, collation, privileges, extensions, large-object access, destination capacity, connection limits and conflicting objects. Never return decrypted credentials to the browser or put passwords in process arguments/logs. Use a protected temporary pgpass file or equivalent credential channel with strict permissions and guaranteed cleanup.

### 2. Discovery
Make storage-first metadata authoritative:
- Database total size bytes.
- Relation total bytes, heap bytes, index bytes and TOAST bytes.
- Estimated live/dead tuples as optional diagnostics only.
- Schema/object counts, extension inventory, server version, encoding, collation, timezone and large-object presence.
Physical relation size is source footprint, not expected transfer bytes. Row count must not be the primary size/progress metric.

### 3. Migration plan and preflight
Plan fields: source database/schemas/objects, target database, restore mode, ownership/ACL policy, tablespace policy, parallelism ceiling, compression policy and consistency requirements.
Support explicit modes:
- Create new target (recommended).
- Replace target objects (explicit destructive confirmation and backup acknowledgement).
- Schema-scoped restore.
Never silently drop or truncate destination objects.

### 4. Dump
- Default format: directory archive (pg_dump -Fd) for parallel dump and per-table artifacts.
- Use pg_dump --jobs=N only with directory format.
- Custom format (-Fc) for portable/single-stream cases; pg_restore can parallelize custom archives.
- Capture tool version, redacted arguments, exit code, duration, archive bytes, object manifest and stderr. The first implementation dumps the complete database (no `--table` filter) to preserve dependencies; a future schema/object subset mode needs dependency-aware TOC selection.
- Coordinate exported snapshots for parallel workers when consistent snapshot semantics are required. Document DDL/long-running transaction implications.
- Include schema, data, indexes, constraints, triggers, sequences and large objects according to plan.
- Ownership/ACL handling must be an explicit cross-environment policy.
A dump is a point-in-time logical snapshot, not continuous replication or CDC.

### 5. Artifact lifecycle
Treat the archive as an immutable run artifact with manifest and checksum. Development can use per-run scratch directories. Production distributed workers need durable object storage, run-scoped keys, encryption at rest, TTL/retention, quota checks and cleanup. Persist URI, bytes, checksum, manifest and lifecycle state. Restore can resume from a completed artifact without re-running dump.

### 6. Restore
Use pg_restore with bounded --jobs, --exit-on-error, and policy-controlled --no-owner / --no-acl / --clean / --if-exists. Destructive flags are allowed only for an explicitly approved replacement plan. Inspect the TOC with pg_restore --list for preflight and object selection. Respect PostgreSQL dependency order. A nonzero exit is failure even if some objects restored. Tune parallelism against destination connections, CPU, IOPS and WAL capacity.

### 7. Validation
Layer validation and always report method/confidence:
1. Artifact integrity: manifest/archive checksums and archive readability.
2. Object validation: schemas, tables, views, sequences, indexes, constraints, triggers, extensions and large objects.
3. Storage/catalog validation: size deltas are informational, not exact equality requirements.
4. Data validation: exact counts where affordable; deterministic bounded-memory partition fingerprints for large tables; optional full exact comparison for critical tables. Specify algorithm, partitioning, canonical type serialization, NULL/NaN/timezone semantics and snapshot identity. Hash match is probabilistic evidence, not mathematical proof.
5. Sequence validation: configuration and last values against restored table maxima where applicable.
6. User-configured read-only smoke tests.
Row count alone is never proof of correctness. Validation can be retried without dumping/restoring again.

## Metrics and UI semantics
Remove rows as the primary progress/size metric. Keep counts only as optional validation detail.
- Source footprint, selected footprint, archive bytes and restored relation bytes.
- Dump throughput = archive bytes / dump wall time (MiB/s).
- Restore throughput = archive bytes / restore wall time (MiB/s), explicitly labeled archive throughput.
- End-to-end throughput = archive bytes / total pipeline wall time.
- Dump, artifact transfer, restore and validation durations separately.
- Compression ratio = archive bytes / selected physical relation bytes; label approximate because logical archive and physical storage differ.
- Parallel jobs, peak worker CPU/memory, scratch/object-store usage, destination free space and WAL growth where observable.
- Per-stage status, retries, heartbeat and command exit status.
Do not claim network wire throughput unless measured at the network layer. Do not compare archive bytes and pg_total_relation_size as identical quantities.
UI: stage timeline, byte progress only when measurable, throughput, object manifest, validation outcomes, diagnostics, cancel/retry/resume and report export. Use indeterminate progress rather than fabricated percentage/ETA.

## SaaS management requirements
Projects: create, rename, archive/delete with dependency warning, overview.
Connections: create, edit/rename, test, discover, delete, source/target role, secret rotation without revealing existing secret.
Plans: create, rename, duplicate, edit, validate, archive/delete; show destructive restore settings in review.
Runs: list/filter/search, details, cancel, retry failed stage, resume restore from completed artifact, rerun validation, export report.
All destructive actions require confirmation and server-side authorization. Enforce project ownership on every route. Audit CRUD, credential rotation, destructive approval, cancellation and artifact cleanup.

## Proposed data model
- migration_runs: pipeline_version, stage, stage_started_at, stage_finished_at, stage_attempt, heartbeat_at, cancel_requested_at, failure_code/detail, source_snapshot_id, artifact_id.
- migration_artifacts: run_id, storage_uri, format, manifest_json, bytes, checksum, created_at, expires_at, cleanup_state.
- migration_run_stages: run_id, stage, status, attempt, started_at, finished_at, exit_code, stderr_tail, metrics_json.
- migration_run_objects: run_id, object identity/type, source/archive/restored bytes, status, validation_json.
- migration_validation_results: run_id, scope, method, status, metrics_json, samples_json, completed_at.
Keep run events append-only. Add Alembic revisions; never rewrite historical migrations.

## Failure, retry and cancellation
- Dump failure: retry only transient failures; otherwise fail with preflight/tool diagnostics.
- Completed dump + restore failure: retain artifact and retry restore from immutable archive.
- Validation failure: retain restored data/artifact; allow validation rerun.
- Worker death: lease expiry and heartbeat recovery requeue only the current idempotent stage.
- Cancellation: terminate process group, wait/kill with timeout, persist exit diagnostics, clean partial artifact. Do not mark cancelled while subprocess remains alive.
- Restore is not generally atomic for the whole database. Prefer restoring to a fresh database/schema and controlled cutover for high assurance.

## Branch and merge decision
Create a clean branch from main. Do not merge the diverged COPY branch or open PR #16/#18 as-is. Port isolated tested utilities deliberately after review. Do not delete historical feature branches/PR branches yet: they preserve audit history and may contain reusable work. Delete only after replacement is merged, verified and confirmed unreferenced. Leave v2/rebuild untouched.

## Delivery sequence
1. Baseline tests and inventory of models, migrations, routes, worker, UI and open PRs.
2. Add subprocess runner, tool discovery/version checks, secure credentials and unit tests.
3. Add stage/artifact models and Alembic migration.
4. Implement preflight and dump; test against disposable PostgreSQL.
5. Implement restore, retry and resume.
6. Implement layered validation and byte/throughput metrics.
7. Replace execution UI with pipeline monitor and size-first metrics.
8. Complete project/connection/plan CRUD and audit UX.
9. Test large objects, TOAST, sequences, identity, extensions, ACL/ownership, FK cycles, cancellation, worker crash, disk full, target conflicts, version incompatibility and restore retry.
10. Benchmark representative database sizes and parallelism levels. Publish measured results, never unmeasured throughput claims.

## Initial non-goals
Heterogeneous migration, arbitrary transformations, continuous CDC/zero-downtime cutover and cross-database distributed transactions are not part of the first native pipeline.
