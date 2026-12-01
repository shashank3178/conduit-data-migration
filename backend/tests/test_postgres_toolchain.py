import pytest

from app.services import postgres_tools


def test_toolchain_prefers_lowest_compatible_dump_and_restore(monkeypatch):
    paths = {
        "pg_dump": ["/pg/14/pg_dump", "/pg/15/pg_dump", "/pg/16/pg_dump"],
        "pg_restore": ["/pg/15/pg_restore", "/pg/16/pg_restore", "/pg/17/pg_restore"],
    }
    versions = {
        "/pg/14/pg_dump": (14, 0, 0),
        "/pg/15/pg_dump": (15, 0, 0),
        "/pg/16/pg_dump": (16, 0, 0),
        "/pg/15/pg_restore": (15, 0, 0),
        "/pg/16/pg_restore": (16, 0, 0),
        "/pg/17/pg_restore": (17, 0, 0),
    }
    monkeypatch.setattr(postgres_tools, "_candidate_tool_paths", lambda name: paths[name])
    monkeypatch.setattr(postgres_tools, "_client_version", lambda path: versions[path])

    pair = postgres_tools.resolve_postgres_toolchain(1500, 1700)

    assert pair.pg_dump == "/pg/15/pg_dump"
    assert pair.pg_restore == "/pg/15/pg_restore"
    assert pair.dump_version == (15, 0, 0)


def test_toolchain_uses_intermediate_client_when_source_major_missing(monkeypatch):
    paths = {
        "pg_dump": ["/pg/16/pg_dump"],
        "pg_restore": ["/pg/16/pg_restore", "/pg/17/pg_restore"],
    }
    versions = {
        "/pg/16/pg_dump": (16, 0, 0),
        "/pg/16/pg_restore": (16, 0, 0),
        "/pg/17/pg_restore": (17, 0, 0),
    }
    monkeypatch.setattr(postgres_tools, "_candidate_tool_paths", lambda name: paths[name])
    monkeypatch.setattr(postgres_tools, "_client_version", lambda path: versions[path])

    pair = postgres_tools.resolve_postgres_toolchain(1500, 1700)

    assert pair.dump_version[0] == 16
    assert pair.restore_version[0] == 16


def test_toolchain_rejects_downgrade(monkeypatch):
    with pytest.raises(postgres_tools.PostgreSQLToolError, match="downgrade"):
        postgres_tools.resolve_postgres_toolchain(1600, 1500)


def test_toolchain_reports_missing_compatible_binary(monkeypatch):
    paths = {
        "pg_dump": ["/pg/17/pg_dump"],
        "pg_restore": ["/pg/17/pg_restore"],
    }
    versions = {
        "/pg/17/pg_dump": (17, 0, 0),
        "/pg/17/pg_restore": (17, 0, 0),
    }
    monkeypatch.setattr(postgres_tools, "_candidate_tool_paths", lambda name: paths[name])
    monkeypatch.setattr(postgres_tools, "_client_version", lambda path: versions[path])

    with pytest.raises(postgres_tools.PostgreSQLToolError, match="No compatible PostgreSQL client pair"):
        postgres_tools.resolve_postgres_toolchain(1500, 1600)


def test_toolchain_honors_archive_dump_major_on_resume(monkeypatch):
    paths = {
        "pg_dump": ["/pg/15/pg_dump", "/pg/16/pg_dump"],
        "pg_restore": ["/pg/15/pg_restore", "/pg/16/pg_restore"],
    }
    versions = {
        "/pg/15/pg_dump": (15, 0, 0),
        "/pg/16/pg_dump": (16, 0, 0),
        "/pg/15/pg_restore": (15, 0, 0),
        "/pg/16/pg_restore": (16, 0, 0),
    }
    monkeypatch.setattr(postgres_tools, "_candidate_tool_paths", lambda name: paths[name])
    monkeypatch.setattr(postgres_tools, "_client_version", lambda path: versions[path])

    pair = postgres_tools.resolve_postgres_toolchain(1400, 1600, minimum_dump_major=1600)

    assert pair.dump_version[0] == 16
    assert pair.restore_version[0] == 16


def test_toolchain_distinguishes_postgresql_96_from_95(monkeypatch):
    paths = {
        "pg_dump": ["/pg/9.5/pg_dump", "/pg/9.6/pg_dump"],
        "pg_restore": ["/pg/9.5/pg_restore", "/pg/9.6/pg_restore"],
    }
    versions = {
        "/pg/9.5/pg_dump": (9, 5, 24),
        "/pg/9.6/pg_dump": (9, 6, 24),
        "/pg/9.5/pg_restore": (9, 5, 24),
        "/pg/9.6/pg_restore": (9, 6, 24),
    }
    monkeypatch.setattr(postgres_tools, "_candidate_tool_paths", lambda name: paths[name])
    monkeypatch.setattr(postgres_tools, "_client_version", lambda path: versions[path])

    with pytest.raises(postgres_tools.PostgreSQLToolError, match="downgrade"):
        postgres_tools.resolve_postgres_toolchain(906, 905)

    pair = postgres_tools.resolve_postgres_toolchain(906, 906)
    assert pair.dump_version == (9, 6, 24)


def test_single_tool_resolver_selects_lowest_compatible_binary(monkeypatch):
    paths = ["/pg/13/pg_dump", "/pg/15/pg_dump", "/pg/16/pg_dump"]
    versions = {
        "/pg/13/pg_dump": (13, 0, 0),
        "/pg/15/pg_dump": (15, 0, 0),
        "/pg/16/pg_dump": (16, 0, 0),
    }
    monkeypatch.setattr(postgres_tools, "_candidate_tool_paths", lambda _name: paths)
    monkeypatch.setattr(postgres_tools, "_client_version", lambda path: versions[path])

    assert postgres_tools.resolve_postgres_tool("pg_dump", minimum_major=14) == "/pg/15/pg_dump"


def test_newer_pg_restore_can_read_older_compatible_archive(monkeypatch):
    paths = {
        "pg_dump": ["/pg/15/pg_dump"],
        "pg_restore": ["/pg/17/pg_restore"],
    }
    versions = {
        "/pg/15/pg_dump": (15, 0, 0),
        "/pg/17/pg_restore": (17, 0, 0),
    }
    monkeypatch.setattr(postgres_tools, "_candidate_tool_paths", lambda name: paths[name])
    monkeypatch.setattr(postgres_tools, "_client_version", lambda path: versions[path])

    pair = postgres_tools.resolve_postgres_toolchain(1500, 1600)

    assert pair.dump_version[0] == 15
    assert pair.restore_version[0] == 17
