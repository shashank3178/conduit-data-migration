import os
from contextlib import contextmanager

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://user:pass@localhost:5432/metadata")
os.environ.setdefault("AUTH0_DOMAIN", "example.auth0.com")
os.environ.setdefault("AUTH0_AUDIENCE", "https://api.example.local")
os.environ.setdefault("AUTH0_ISSUER", "https://example.auth0.com/")

from app.services.native_migration_validation import (
    _compare_objects,
    _fingerprint_table,
)


def test_object_comparison_reports_missing_unexpected_and_changed():
    source = {
        "table:public.orders": ["public", "orders", "r"],
        "column:public.orders.1": ["id", "integer"],
        "view:public.active_orders": ["select true"],
    }
    destination = {
        "table:public.orders": ["public", "orders", "r"],
        "column:public.orders.1": ["id", "bigint"],
        "table:public.audit": ["public", "audit", "r"],
    }
    report = _compare_objects(source, destination)
    assert report["missing_count"] == 1
    assert report["unexpected_count"] == 1
    assert report["changed_count"] == 1
    assert report["missing"][0]["object"] == "view:public.active_orders"


class _Copy:
    def __init__(self, rows):
        self.rows = rows

    def __enter__(self):
        return iter(self.rows)

    def __exit__(self, *_args):
        return False


class _Cursor:
    def __init__(self, rows):
        self.rows = rows

    def copy(self, _statement):
        return _Copy(self.rows)


class _Connection:
    def __init__(self, rows, primary_key=None):
        self.rows = rows
        self.primary_key = primary_key or []

    def execute(self, query, _params=None):
        class Result:
            def fetchall(inner_self):
                return [(name,) for name in self.primary_key]
        return Result()

    def cursor(self):
        return _Cursor(self.rows)


def test_partition_fingerprint_is_chunked_and_deterministic():
    rows = [b'{"id":1}\\n', b'{"id":2}\\n', b'{"id":3}\\n']
    first = _fingerprint_table(_Connection(rows, ["id"]), "public", "events", 2)
    second = _fingerprint_table(_Connection(rows, ["id"]), "public", "events", 2)
    assert first == second
    assert first["rows"] == 3
    assert [chunk["rows"] for chunk in first["chunks"]] == [2, 1]
    assert first["order"] == "primary_key"


def test_partition_fingerprint_without_primary_key_uses_canonical_row_sort():
    result = _fingerprint_table(
        _Connection([b'{"a":1}\\n', b'{"a":2}\\n']), "public", "heap", 10
    )
    assert result["rows"] == 2
    assert result["order"] == "canonical_row_sort"
