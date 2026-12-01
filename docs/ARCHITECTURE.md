# Architecture and operations

## PostgreSQL endpoints

Conduit uses three independent PostgreSQL roles:
- **Metadata:** application state, encrypted connection records, plans, run stages and artifact manifests.
- **Source:** catalog discovery, logical dump and independent validation input.
- **Destination:** logical restore and independent validation target.

Any reachable PostgreSQL deployment can be configured for each role, subject to PostgreSQL version, privilege, extension and provider capabilities. pgAdmin is a database administration client; it is not a PostgreSQL server. Docker is not required.

## Runtime services

- Next.js frontend
- FastAPI backend
- Independently supervised migration worker
- Metadata PostgreSQL
- Source and destination PostgreSQL endpoints
- Persistent artifact storage shared by workers
- Compatible PostgreSQL `pg_dump` and `pg_restore` binaries on each worker

## Automatic metadata migrations

Both API and worker startup call the shared Alembic upgrade helper before serving requests or polling jobs. The helper obtains a PostgreSQL session-level advisory lock, runs `alembic upgrade head`, then releases the lock. Concurrent starts serialize. Upgrade errors propagate and prevent that process from starting. Deploy migrations in a backward-compatible manner when rolling out multiple API/worker instances.

## Destination conflicts

Unrelated destination objects are not grounds to reject a migration. The default native restore policy is fail-on-conflict; restore errors are surfaced and no implicit destructive cleanup is performed. Explicit replace mode uses PostgreSQL `pg_restore --clean --if-exists` and may drop destination objects that collide with the archive. Back up first. Dependency-safe skip-on-conflict is not implemented yet and must not be approximated by suppressing restore errors.

## Operational requirements

Every worker needs compatible PostgreSQL client tools and access to the same persistent artifact store. Use TLS, least-privilege database roles and provider-specific connection settings. Provider-managed extensions, roles, tablespaces and privileged objects may not be portable.
