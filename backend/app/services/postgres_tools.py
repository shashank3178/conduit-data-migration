"""Safe subprocess boundary for PostgreSQL native client tools."""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable, Iterator, Sequence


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


def resolve_postgres_tool(name: str) -> str:
    if name not in {"pg_dump", "pg_restore", "pg_isready", "psql"}:
        raise ValueError(f"Unsupported PostgreSQL tool: {name}")
    bin_dir = os.getenv("CONDUIT_PG_BIN_DIR")
    executable_name = f"{name}.exe" if os.name == "nt" else name
    candidate = Path(bin_dir) / executable_name if bin_dir else None
    resolved = str(candidate) if candidate and candidate.is_file() else shutil.which(name)
    if not resolved:
        raise PostgreSQLToolError(
            f"{name} was not found. Install PostgreSQL client tools or configure CONDUIT_PG_BIN_DIR."
        )
    return resolved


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
) -> ToolResult:
    """Run a PostgreSQL CLI with private pgpass, timeout and process cancellation."""
    executable = resolve_postgres_tool(tool)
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
