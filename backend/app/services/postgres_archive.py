"""Argument builders for the native PostgreSQL archive pipeline.

All identifiers are passed as individual argv values (never through a shell).
Secrets are supplied by the pgpass context in postgres_tools.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PostgreSQLTarget:
    host: str
    port: int
    database: str
    username: str


@dataclass(frozen=True)
class DumpOptions:
    archive_directory: Path
    jobs: int = 4
    schemas: tuple[str, ...] = ()
    include_blobs: bool = True


@dataclass(frozen=True)
class RestoreOptions:
    archive_directory: Path
    jobs: int = 4
    no_owner: bool = True
    no_acl: bool = True
    replace_objects: bool = False


def _connection_args(target: PostgreSQLTarget) -> list[str]:
    if not target.host or not target.database or not target.username:
        raise ValueError("Host, database and username are required.")
    if not 1 <= target.port <= 65535:
        raise ValueError("PostgreSQL port must be between 1 and 65535.")
    return [
        "--host", target.host,
        "--port", str(target.port),
        "--username", target.username,
        "--no-password",
    ]


def build_pg_dump_args(target: PostgreSQLTarget, options: DumpOptions) -> list[str]:
    if not 1 <= options.jobs <= 32:
        raise ValueError("Dump parallelism must be between 1 and 32.")
    archive = Path(options.archive_directory)
    if archive.exists() and (not archive.is_dir() or any(archive.iterdir())):
        raise ValueError("Dump archive directory must be empty or not yet created.")

    args = [
        "--format=directory",
        f"--jobs={options.jobs}",
        f"--file={archive}",
        "--verbose",
    ]
    args.extend(_connection_args(target))
    args.extend(["--dbname", target.database])
    if not options.include_blobs:
        args.append("--no-blobs")
    for schema in options.schemas:
        if not schema or "\x00" in schema:
            raise ValueError("Schema names must be non-empty and cannot contain NUL.")
        args.extend(["--schema", schema])
    return args


def build_pg_restore_args(target: PostgreSQLTarget, options: RestoreOptions) -> list[str]:
    if not 1 <= options.jobs <= 32:
        raise ValueError("Restore parallelism must be between 1 and 32.")
    archive = Path(options.archive_directory)
    if not archive.is_dir():
        raise ValueError("The completed directory archive does not exist.")

    args = [
        "--format=directory",
        f"--jobs={options.jobs}",
        "--exit-on-error",
        "--verbose",
    ]
    args.extend(_connection_args(target))
    args.extend(["--dbname", target.database])
    if options.no_owner:
        args.append("--no-owner")
    if options.no_acl:
        args.append("--no-acl")
    if options.replace_objects:
        args.extend(["--clean", "--if-exists"])
    args.append(str(archive))
    return args
