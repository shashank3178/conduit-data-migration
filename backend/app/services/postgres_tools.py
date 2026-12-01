"""Safe subprocess boundary for PostgreSQL native client tools."""
from __future__ import annotations

import glob
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


class PostgreSQLToolError(RuntimeError):
    def __init__(self, message: str, *, exit_code: int | None = None, stderr_tail: str = ""):
        super().__init__(message)
        self.exit_code = exit_code
        self.stderr_tail = stderr_tail


class PostgreSQLToolCancelled(PostgreSQLToolError):
    """Raised after the native process has been terminated for cancellation."""


@dataclass(frozen=True)
class PostgreSQLCredentials:
    host: str
    port: int
    database: str
    username: str
    password: str
    sslmode: str = "prefer"


@dataclass(frozen=True)
class ToolResult:
    executable: str
    exit_code: int
    stdout: str
    stderr_tail: str


def _candidate_tool_paths(name: str) -> list[str]:
    executable_name = f"{name}.exe" if os.name == "nt" else name
    candidates: list[str] = []
    configured = os.getenv("CONDUIT_PG_BIN_DIRS", "")
    for directory in configured.split(os.pathsep):
        if directory:
            candidates.append(str(Path(directory) / executable_name))
    single = os.getenv("CONDUIT_PG_BIN_DIR")
    if single:
        candidates.append(str(Path(single) / executable_name))
    if os.name == "nt":
        roots = [
            os.getenv("ProgramFiles", r"C:\Program Files"),
            os.getenv("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        ]
        for root in roots:
            candidates.extend(glob.glob(str(Path(root) / "PostgreSQL" / "*" / "bin" / executable_name)))
    else:
        candidates.extend(glob.glob(f"/usr/lib/postgresql/*/bin/{executable_name}"))
        candidates.extend(glob.glob(f"/usr/local/pgsql*/bin/{executable_name}"))
    path_candidate = shutil.which(name)
    if path_candidate:
        candidates.append(path_candidate)
    # Preserve preference order while removing duplicate executable paths.
    return list(dict.fromkeys(str(Path(item).resolve()) for item in candidates if Path(item).is_file()))


def _client_version(executable: str) -> tuple[int, int, int]:
    try:
        result = subprocess.run(
            [executable, "--version"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=8, check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PostgreSQLToolError(
            f"Unable to inspect PostgreSQL client binary {Path(executable).name}."
        ) from exc
    match = re.search(r"\b(\d+)\.(\d+)(?:\.(\d+))?", result.stdout or result.stderr)
    if not match:
        match = re.search(r"\b(\d+)(?:\.(\d+))?", result.stdout or result.stderr)
    if not match:
        raise PostgreSQLToolError(f"Could not parse PostgreSQL client version for {Path(executable).name}.")
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    patch = int(match.group(3) or 0)
    # PostgreSQL 10+ uses a single-number major version.
    return major, minor, patch


def resolve_postgres_tool(name: str, *, minimum_major: int | None = None) -> str:
    if name not in {"pg_dump", "pg_restore", "pg_isready", "psql"}:
        raise ValueError(f"Unsupported PostgreSQL tool: {name}")
    candidates = _candidate_tool_paths(name)
    if not candidates:
        raise PostgreSQLToolError(
            f"{name} was not found. Install PostgreSQL client tools or configure "
            "CONDUIT_PG_BIN_DIR / CONDUIT_PG_BIN_DIRS."
        )
    compatible: list[tuple[tuple[int, int, int], str]] = []
    for candidate in candidates:
        try:
            version = _client_version(candidate)
        except PostgreSQLToolError:
            continue
        if minimum_major is None or version[0] >= minimum_major:
            compatible.append((version, candidate))
    if not compatible:
        discovered = []
        for path in candidates:
            try:
                discovered.append(f"{Path(path).parent.name} ({_client_version(path)[0]})")
            except PostgreSQLToolError:
                discovered.append(f"{Path(path).parent.name} (unusable)")
        found = ", ".join(discovered)
        requirement = f" at least PostgreSQL {minimum_major}" if minimum_major is not None else ""
        raise PostgreSQLToolError(
            f"No compatible {name} binary{requirement} was found. Available: {found}. "
            "Install a compatible PostgreSQL client or configure CONDUIT_PG_BIN_DIRS."
        )
    # Prefer the lowest compatible major to avoid generating newer archive/SQL
    # features than the destination server can consume.
    return min(compatible, key=lambda item: (item[0], candidates.index(item[1])))[1]


@dataclass(frozen=True)
class PostgreSQLToolchain:
    pg_dump: str
    pg_restore: str
    dump_version: tuple[int, int, int]
    restore_version: tuple[int, int, int]


def _release_major(version: tuple[int, int, int]) -> int:
    # Before PostgreSQL 10, major releases were named 9.x; preserve 9.6 vs 9.5 ordering.
    return version[0] * 100 + version[1] if version[0] < 10 else version[0] * 100


def _format_release_major(value: int) -> str:
    return f"{value // 100}.{value % 100}" if value < 1000 else str(value // 100)


def resolve_postgres_toolchain(source_major: int, destination_major: int, *, minimum_dump_major: int | None = None) -> PostgreSQLToolchain:
    if destination_major < source_major:
        raise PostgreSQLToolError(
            "Native pg_dump/pg_restore cannot perform a PostgreSQL major-version downgrade. "
            "Use a logical migration engine for downgrade or type transformations."
        )
    def available_versions(name: str) -> list[tuple[tuple[int, int, int], str]]:
        available = []
        for path in _candidate_tool_paths(name):
            try:
                available.append((_client_version(path), path))
            except PostgreSQLToolError:
                continue
        return available

    dumps = available_versions("pg_dump")
    restores = available_versions("pg_restore")
    pairs = []
    for dump_version, dump_path in dumps:
        if not max(source_major, minimum_dump_major or source_major) <= _release_major(dump_version) <= destination_major:
            continue
        for restore_version, restore_path in restores:
            if _release_major(dump_version) <= _release_major(restore_version):
                pairs.append((dump_version, restore_version, dump_path, restore_path))
    if not pairs:
        dump_found = sorted({_release_major(version) for version, _ in dumps})
        restore_found = sorted({_release_major(version) for version, _ in restores})
        raise PostgreSQLToolError(
            "No compatible PostgreSQL client pair is installed for "
            f"source major {_format_release_major(source_major)} and destination major {_format_release_major(destination_major)}. "
            f"pg_dump majors found: {dump_found or 'none'}; "
            f"pg_restore majors found: {restore_found or 'none'}. "
            "Install matching or intermediate client binaries, or configure "
            "CONDUIT_PG_BIN_DIRS with multiple PostgreSQL bin directories."
        )
    dump_version, restore_version, dump_path, restore_path = min(
        pairs, key=lambda item: (item[0], item[1])
    )
    return PostgreSQLToolchain(
        pg_dump=dump_path, pg_restore=restore_path,
        dump_version=dump_version, restore_version=restore_version,
    )


def _pgpass_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace(":", "\\:")


@contextmanager
def temporary_pgpass(credentials: PostgreSQLCredentials) -> Iterator[str]:
    values = (
        credentials.host, str(credentials.port), credentials.database,
        credentials.username, credentials.password,
    )
    if any("\n" in value or "\r" in value for value in values):
        raise ValueError("PostgreSQL connection fields cannot contain newline characters.")
    line = ":".join(_pgpass_escape(value) for value in values)
    fd, path = tempfile.mkstemp(prefix="conduit-pgpass-")
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(line + "\n")
        yield path
    finally:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


def _terminate_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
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
        except OSError:
            pass
        process.wait(timeout=5)


def run_postgres_tool(
    tool: str,
    arguments: Sequence[str],
    credentials: PostgreSQLCredentials,
    *,
    timeout_seconds: int | None = None,
    stderr_limit: int = 8000,
    cancel_check: Callable[[], bool] | None = None,
    poll_seconds: float = 1.0,
    executable: str | None = None,
) -> ToolResult:
    """Run a PostgreSQL CLI with private pgpass, timeout and process cancellation."""
    executable = executable or resolve_postgres_tool(tool)
    command = [executable, *map(str, arguments)]
    env = os.environ.copy()
    env.pop("PGPASSWORD", None)
    env.pop("PGPASSFILE", None)
    env["PGCONNECT_TIMEOUT"] = env.get("PGCONNECT_TIMEOUT", "10")
    env["PGSSLMODE"] = credentials.sslmode

    with temporary_pgpass(credentials) as passfile:
        env["PGPASSFILE"] = passfile
        process = None
        started = time.monotonic()
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                shell=False,
                start_new_session=(os.name != "nt"),
                creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0),
            )
            while True:
                if cancel_check:
                    try:
                        cancelled = cancel_check()
                    except Exception as exc:
                        _terminate_process(process)
                        process.communicate()
                        raise PostgreSQLToolError(
                            "Unable to verify cancellation state; PostgreSQL process was stopped safely."
                        ) from exc
                    if cancelled:
                        _terminate_process(process)
                        stdout, stderr = process.communicate()
                        raise PostgreSQLToolCancelled(
                        f"{tool} was cancelled.", exit_code=process.returncode,
                        stderr_tail=_tail(stderr, stderr_limit),
                    )
                if timeout_seconds is not None and time.monotonic() - started > timeout_seconds:
                    _terminate_process(process)
                    stdout, stderr = process.communicate()
                    raise PostgreSQLToolError(
                        f"{tool} exceeded its execution timeout.",
                        exit_code=process.returncode, stderr_tail=_tail(stderr, stderr_limit),
                    )
                try:
                    stdout, stderr = process.communicate(timeout=max(0.1, poll_seconds))
                    break
                except subprocess.TimeoutExpired:
                    continue
        except PostgreSQLToolError:
            raise
        except OSError as exc:
            raise PostgreSQLToolError(f"Unable to start {tool}: {exc.__class__.__name__}") from exc

    stderr_tail = _tail(stderr, stderr_limit)
    if process.returncode != 0:
        raise PostgreSQLToolError(
            f"{tool} failed with exit code {process.returncode}.",
            exit_code=process.returncode, stderr_tail=stderr_tail,
        )
    return ToolResult(executable, process.returncode, stdout, stderr_tail)


def _tail(value: str | bytes | None, limit: int) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    return value[-max(0, limit):]
