import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://user:pass@localhost:5432/metadata")
os.environ.setdefault("AUTH0_DOMAIN", "example.auth0.com")
os.environ.setdefault("AUTH0_AUDIENCE", "https://api.example.local")
os.environ.setdefault("AUTH0_ISSUER", "https://example.auth0.com/")

import pytest

from app.services.native_migration_pipeline import (
    _archive_manifest,
    _client_major,
    _selected_tables,
    _verify_artifact,
)


def test_client_major_parses_postgres_cli_version():
    assert _client_major("pg_dump (PostgreSQL) 17.4") == 17
    assert _client_major("pg_restore (PostgreSQL) 16.8") == 16


def test_client_major_rejects_unrecognized_version():
    with pytest.raises(ValueError, match="Could not parse"):
        _client_major("PostgreSQL client version unavailable")


def test_archive_manifest_hashes_files_and_detects_tampering(tmp_path):
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "toc.dat").write_bytes(b"toc")
    (archive / "data").mkdir()
    (archive / "data" / "table.dat").write_bytes(b"table payload")

    size, checksum, manifest = _archive_manifest(archive)
    assert size == len(b"toc") + len(b"table payload")
    assert manifest["file_count"] == 2
    artifact = SimpleNamespace(bytes=size, checksum_sha256=checksum)
    _verify_artifact(archive, artifact)

    (archive / "data" / "table.dat").write_bytes(b"modified")
    with pytest.raises(RuntimeError, match="integrity check failed"):
        _verify_artifact(archive, artifact)


class Query:
    def __init__(self, values):
        self.values = values

    def filter_by(self, **_kwargs):
        return self

    def order_by(self, *_args):
        return self

    def all(self):
        return self.values


class FakeDB:
    def __init__(self, values):
        self.values = values

    def query(self, _model):
        return Query(self.values)


def table(name, selected=True, target_name=None, kind="table"):
    return SimpleNamespace(
        source_schema="public",
        source_table=name,
        destination_schema="public",
        destination_table=target_name or name,
        source_table_type=kind,
        selected=selected,
    )


def test_selected_tables_requires_complete_database_coverage():
    db = FakeDB([table("customers"), table("orders")])
    selected = _selected_tables(db, SimpleNamespace(id=uuid4()))
    assert [item.source_table for item in selected] == ["customers", "orders"]

    partial = FakeDB([table("customers"), table("orders", selected=False)])
    with pytest.raises(ValueError, match="complete database"):
        _selected_tables(partial, SimpleNamespace(id=uuid4()))


def test_selected_tables_rejects_table_renaming():
    db = FakeDB([table("customers", target_name="customers_v2")])
    with pytest.raises(ValueError, match="preserves source schema/table names"):
        _selected_tables(db, SimpleNamespace(id=uuid4()))
