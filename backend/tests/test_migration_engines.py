import pytest

from app.services.migration_engines import (
    ENGINE_CAPABILITIES,
    is_supported_engine,
    select_engine,
)


def test_native_archive_engine_is_registered():
    assert is_supported_engine("pg_dump_restore_v1")
    assert "pg_dump_restore_v1" in ENGINE_CAPABILITIES


def test_native_archive_is_selected_as_default():
    assert select_engine(None) == "pg_dump_restore_v1"


def test_native_archive_rejects_selective_table_requirement():
    with pytest.raises(ValueError, match="complete database"):
        select_engine("pg_dump_restore_v1", selective_tables=True)


def test_native_archive_accepts_explicit_conflict_policies():
    assert select_engine("pg_dump_restore_v1", conflict_policy="fail")
    assert select_engine("pg_dump_restore_v1", conflict_policy="replace")


def test_native_archive_rejects_unsupported_conflict_policy():
    with pytest.raises(ValueError, match="does not support destination conflict policy"):
        select_engine("pg_dump_restore_v1", conflict_policy="skip")


def test_unknown_engine_is_not_silently_selected():
    with pytest.raises(ValueError, match="Unknown or unavailable"):
        select_engine("not-installed")


def test_native_run_schema_accepts_explicit_restore_policies():
    from app.schemas.migration_run import MigrationRunCreate

    request = MigrationRunCreate(
        conflict_policy="replace",
        ownership_mode="preserve",
        privilege_mode="preserve",
    )
    assert request.conflict_policy == "replace"
    assert request.ownership_mode == "preserve"
    assert request.privilege_mode == "preserve"
