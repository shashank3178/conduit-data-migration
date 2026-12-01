import os
from pathlib import Path

import pytest

from app.services import postgres_tools as tools


def credentials():
    return tools.PostgreSQLCredentials(
        host="db.example", port=5432, database="app", username="migrator",
        password=r"p:a\\ss",
    )


def test_pgpass_escapes_colons_and_backslashes():
    assert tools._pgpass_escape(r"p:a\\ss") == r"p\\:a\\\\ss"


def test_temporary_pgpass_is_private_and_removed():
    with tools.temporary_pgpass(credentials()) as path:
        assert Path(path).exists()
        content = Path(path).read_text(encoding="utf-8")
        assert "db.example:5432:app:migrator:" in content
        if os.name != "nt":
            assert Path(path).stat().st_mode & 0o777 == 0o600
    assert not Path(path).exists()


def test_runner_uses_pgpass_and_never_passes_password_in_argv(monkeypatch):
    observed = {}
    monkeypatch.setattr(tools, "resolve_postgres_tool", lambda _name: "/usr/bin/pg_dump")

    class FakeProcess:
        pid = 1001
        returncode = 0

        def __init__(self, command, **kwargs):
            observed["command"] = command
            observed["env"] = kwargs["env"]
            observed["shell"] = kwargs["shell"]
            observed["passfile_content"] = Path(kwargs["env"]["PGPASSFILE"]).read_text()

        def poll(self):
            return 0

        def communicate(self, timeout=None):
            return "dump ok", ""

    monkeypatch.setattr(tools.subprocess, "Popen", FakeProcess)
    monkeypatch.setenv("PGPASSWORD", "ambient-secret")

    result = tools.run_postgres_tool(
        "pg_dump", ["--format=directory", "--file=/tmp/archive"], credentials()
    )

    assert result.stdout == "dump ok"
    assert observed["command"] == [
        "/usr/bin/pg_dump", "--format=directory", "--file=/tmp/archive"
    ]
    assert credentials().password not in " ".join(observed["command"])
    assert observed["env"].get("PGPASSWORD") is None
    assert observed["shell"] is False
    assert "p\\:a" in observed["passfile_content"]


def test_runner_raises_for_nonzero_exit(monkeypatch):
    monkeypatch.setattr(tools, "resolve_postgres_tool", lambda _name: "/usr/bin/pg_restore")

    class FailedProcess:
        pid = 1002
        returncode = 2

        def __init__(self, *_args, **_kwargs):
            pass

        def poll(self):
            return 2

        def communicate(self, timeout=None):
            return "", "restore failed"

    monkeypatch.setattr(tools.subprocess, "Popen", FailedProcess)
    with pytest.raises(tools.PostgreSQLToolError, match="exit code 2") as error:
        tools.run_postgres_tool(
            "pg_restore", ["--exit-on-error", "/tmp/archive"], credentials()
        )

    assert error.value.exit_code == 2
    assert error.value.stderr_tail == "restore failed"


def test_missing_client_tool_has_actionable_message(monkeypatch):
    monkeypatch.setattr(tools.shutil, "which", lambda _name: None)
    monkeypatch.delenv("CONDUIT_PG_BIN_DIR", raising=False)

    with pytest.raises(tools.PostgreSQLToolError, match="Install PostgreSQL client tools"):
        tools.resolve_postgres_tool("pg_dump")
