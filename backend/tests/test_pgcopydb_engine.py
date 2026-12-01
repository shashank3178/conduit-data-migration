import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.schemas.migration_run import MigrationRunCreate
from app.services.migration_engines import ENGINE_CAPABILITIES, is_supported_engine, select_engine
from app.services.pgcopydb_pipeline import (\n    _check_pgcopydb_server_compatibility, _pguri, _private_pgpass, resolve_pgcopydb,\n)


def test_pgcopydb_engine_is_registered_and_full_database():
    assert is_supported_engine("pgcopydb_stream_v1")
    capabilities = ENGINE_CAPABILITIES["pgcopydb_stream_v1"]
    assert capabilities.full_database is True
    assert capabilities.selective_tables is False
    assert capabilities.cross_major_version is True


def test_pgcopydb_engine_can_be_selected_for_cross_major_migration():
    assert select_engine(
        "pgcopydb_stream_v1", full_database=True, cross_major_version=True
    ) == "pgcopydb_stream_v1"


def test_pgcopydb_engine_rejects_selective_table_contract():
    with pytest.raises(ValueError, match="complete database"):
        select_engine("pgcopydb_stream_v1", selective_tables=True)


def test_run_schema_accepts_pgcopydb_and_adaptive_job_options():
    run = MigrationRunCreate(
        pipeline_version="pgcopydb_stream_v1",
        table_jobs=6,
        index_jobs=4,
        split_tables_larger_than_bytes=5 * 1024**3,
    )
    assert run.pipeline_version == "pgcopydb_stream_v1"
    assert run.table_jobs == 6
    assert run.index_jobs == 4
    assert run.split_tables_larger_than_bytes == 5 * 1024**3


def test_pgcopydb_runtime_detection_reports_missing_binary(monkeypatch):
    monkeypatch.delenv("CONDUIT_PGCOPYDB_PATH", raising=False)
    monkeypatch.setattr("app.services.pgcopydb_pipeline.shutil.which", lambda _: None)
    with pytest.raises(RuntimeError, match="pgcopydb was not found"):
        resolve_pgcopydb()


def test_pgcopydb_runtime_detection_validates_version(monkeypatch, tmp_path):
    executable = tmp_path / "pgcopydb"
    executable.write_text("binary-placeholder", encoding="utf-8")
    monkeypatch.setenv("CONDUIT_PGCOPYDB_PATH", str(executable))
    monkeypatch.setattr(
        "app.services.pgcopydb_pipeline.subprocess.run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0, stdout="pgcopydb version 0.18", stderr=""
        ),
    )
    path, version = resolve_pgcopydb()
    assert Path(path) == executable.resolve()
    assert "0.18" in version


def test_pgcopydb_connection_uri_does_not_embed_password(monkeypatch):
    monkeypatch.setattr("app.services.pgcopydb_pipeline.decrypt_password", lambda _: "secret")
    record = SimpleNamespace(
        username="migrator", host="db.example.test", port=5432,
        database="appdb", sslmode="require", password_encrypted="encrypted",
    )
    uri = _pguri(record)
    assert "secret" not in uri
    assert "migrator@" in uri
    assert "sslmode=require" in uri


def test_pgcopydb_pgpass_file_contains_both_endpoints_and_is_private(monkeypatch):
    monkeypatch.setattr(
        "app.services.pgcopydb_pipeline.decrypt_password",
        lambda value: f"plain-{value}",
    )
    source = SimpleNamespace(
        host="source.example.test", port=5432, database="source_db",
        username="source_user", password_encrypted="source-secret",
    )
    target = SimpleNamespace(
        host="target.example.test", port=5432, database="target_db",
        username="target_user", password_encrypted="target-secret",
    )
    path = _private_pgpass(source, target)
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2
        assert "source.example.test:5432:source_db:source_user:plain-source-secret" == lines[0]
        assert "target.example.test:5432:target_db:target_user:plain-target-secret" == lines[1]
        if __import__("os").name != "nt":
            assert Path(path).stat().st_mode & 0o777 == 0o600
    finally:
        Path(path).unlink(missing_ok=True)


def test_pgcopydb_version_compatibility_accepts_advertised_major_versions():
    output = "pgcopydb version 0.18; compatible with Postgres 14, 15, 16, 17, and 18"
    _check_pgcopydb_server_compatibility(output, 16, 18)


def test_pgcopydb_version_compatibility_rejects_unadvertised_major_versions():
    output = "pgcopydb version 0.18; compatible with Postgres 14, 15, 16, 17, and 18"
    with pytest.raises(RuntimeError, match="does not advertise compatibility"):
        _check_pgcopydb_server_compatibility(output, 16, 19)
