"""Argument builders for PostgreSQL directory-format archive operations."""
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
    compression: int = 0
    schemas: tuple[str, ...] = ()
    tables: tuple[tuple[str, str], ...] = ()
    include_blobs: bool = True


@dataclass(frozen=True)
class RestoreOptions:
    archive_directory: Path
    jobs: int = 4
    no_owner: bool = True
    no_acl: bool = True
    replace_objects: bool = False
    clean_objects: bool = False
    conflict_policy: str = "fail"
    ownership_mode: str = "current_user"
    privilege_mode: str = "omit"
    toc_list: Path | None = None


def _connection_args(target: PostgreSQLTarget) -> list[str]:
    if not target.host or not target.database or not target.username:
        raise ValueError("Host, database and username are required.")
    if not 1 <= target.port <= 65535:
        raise ValueError("PostgreSQL port must be between 1 and 65535.")
    return ["--host", target.host, "--port", str(target.port),
            "--username", target.username, "--no-password"]


def build_pg_dump_args(target: PostgreSQLTarget, options: DumpOptions) -> list[str]:
    if not 1 <= options.jobs <= 32:
        raise ValueError("Dump parallelism must be between 1 and 32.")
    if not 0 <= options.compression <= 9:
        raise ValueError("Dump compression must be between 0 and 9.")
    archive = Path(options.archive_directory)
    if archive.exists() and (not archive.is_dir() or any(archive.iterdir())):
        raise ValueError("Dump archive directory must be empty or not yet created.")
    if options.schemas and options.tables:
        raise ValueError("Choose schema selection or table selection, not both.")

    args = ["--format=directory", f"--jobs={options.jobs}", f"--compress={options.compression}", f"--file={archive}"]
    args.extend(_connection_args(target))
    args.extend(["--dbname", target.database])
    if not options.include_blobs:
        args.append("--no-blobs")
    for schema in options.schemas:
        if not schema or "\\x00" in schema:
            raise ValueError("Schema names must be non-empty and cannot contain NUL.")
        args.extend(["--schema", schema])
    for schema, table in options.tables:
        if not schema or not table or "\\x00" in schema or "\\x00" in table:
            raise ValueError("Table identifiers must be non-empty and cannot contain NUL.")
        schema_pattern = '"' + schema.replace('"', '""') + '"'
        table_pattern = '"' + table.replace('"', '""') + '"'
        args.extend(["--table", schema_pattern + "." + table_pattern])
    return args


def build_pg_restore_args(target: PostgreSQLTarget, options: RestoreOptions) -> list[str]:
    if not 1 <= options.jobs <= 32:
        raise ValueError("Restore parallelism must be between 1 and 32.")
    archive = Path(options.archive_directory)
    if not archive.is_dir():
        raise ValueError("The completed directory archive does not exist.")
    args = ["--format=directory", f"--jobs={options.jobs}", "--exit-on-error", "--no-tablespaces"]
    args.extend(_connection_args(target))
    args.extend(["--dbname", target.database])
    if options.ownership_mode not in {"current_user", "preserve"}:
        raise ValueError("Ownership mode must be current_user or preserve.")
    if options.privilege_mode not in {"omit", "preserve"}:
        raise ValueError("Privilege mode must be omit or preserve.")
    if options.ownership_mode == "current_user" or (options.no_owner and options.ownership_mode != "preserve"):
        args.append("--no-owner")
    if options.privilege_mode == "omit" or (options.no_acl and options.privilege_mode != "preserve"):
        args.append("--no-acl")
    policy = options.conflict_policy.strip().lower()
    if policy not in {"fail", "replace"}:
        raise ValueError("Restore conflict policy must be 'fail' or 'replace'; dependency-safe skip is not implemented.")
    if policy == "replace" or options.replace_objects or options.clean_objects:
        args.extend(["--clean", "--if-exists"])
    if options.toc_list is not None:
        if not Path(options.toc_list).is_file():
            raise ValueError("The filtered PostgreSQL archive TOC list does not exist.")
        args.extend(["--use-list", str(options.toc_list)])
    args.append(str(archive))
    return args
