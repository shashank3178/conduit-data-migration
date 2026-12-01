# ruff: noqa: I001 -- preserve explicit stdlib/third-party/project import sections
import pytest

from app.services.postgres_archive import (
    DumpOptions,
    PostgreSQLTarget,
    RestoreOptions,
    build_pg_dump_args,
    build_pg_restore_args,
)


TARGET = PostgreSQLTarget(
    host="db.example", port=5432, database="warehouse", username="migration_user"
)


def test_dump_builder_uses_directory_archive_and_parallel_jobs(tmp_path):
    archive = tmp_path / "dump"
    args = build_pg_dump_args(
        TARGET, DumpOptions(archive_directory=archive, jobs=6, schemas=("sales", "audit"))
    )

    assert "--format=directory" in args
    assert "--jobs=6" in args
    assert "--compress=0" in args
    assert f"--file={archive}" in args
    assert args[args.index("--schema") + 1] == "sales"
    assert args[args.index("--schema", args.index("--schema") + 1) + 1] == "audit"
    assert "--no-password" in args
    assert "warehouse" in args


def test_dump_builder_rejects_invalid_parallelism_and_nonempty_archive(tmp_path):
    with pytest.raises(ValueError, match="parallelism"):
        build_pg_dump_args(TARGET, DumpOptions(tmp_path / "dump", jobs=0))

    archive = tmp_path / "existing"
    archive.mkdir()
    (archive / "toc.dat").write_text("already exists")
    with pytest.raises(ValueError, match="must be empty"):
        build_pg_dump_args(TARGET, DumpOptions(archive))


def test_restore_builder_does_not_enable_destructive_flags_by_default(tmp_path):
    archive = tmp_path / "dump"
    archive.mkdir()
    args = build_pg_restore_args(TARGET, RestoreOptions(archive, jobs=4))

    assert "--jobs=4" in args
    assert "--exit-on-error" in args
    assert "--no-tablespaces" in args
    assert "--no-owner" in args
    assert "--no-acl" in args
    assert "--clean" not in args
    assert "--if-exists" not in args


def test_restore_builder_requires_explicit_replace_mode(tmp_path):
    archive = tmp_path / "dump"
    archive.mkdir()
    args = build_pg_restore_args(
        TARGET, RestoreOptions(archive, replace_objects=True)
    )

    assert "--clean" in args
    assert "--if-exists" in args


def test_archive_paths_and_schema_values_are_validated(tmp_path):
    with pytest.raises(ValueError, match="does not exist"):
        build_pg_restore_args(TARGET, RestoreOptions(tmp_path / "missing"))

    with pytest.raises(ValueError, match="Schema names"):
        build_pg_dump_args(TARGET, DumpOptions(tmp_path / "dump", schemas=("",)))


def test_restore_builder_rejects_unsupported_skip_policy(tmp_path):
    archive = tmp_path / "dump"
    archive.mkdir()
    with pytest.raises(ValueError, match="skip is not implemented"):
        build_pg_restore_args(TARGET, RestoreOptions(archive, conflict_policy="skip"))


def test_restore_builder_enables_clean_only_for_explicit_replace_policy(tmp_path):
    archive = tmp_path / "dump"
    archive.mkdir()
    args = build_pg_restore_args(TARGET, RestoreOptions(archive, conflict_policy="replace"))
    assert "--clean" in args
    assert "--if-exists" in args


def test_restore_builder_uses_filtered_toc_list(tmp_path):
    archive = tmp_path / "dump"
    archive.mkdir()
    toc = tmp_path / "restore.list"
    toc.write_text("1; 0 0 COMMENT - test\\n", encoding="utf-8")
    args = build_pg_restore_args(TARGET, RestoreOptions(archive, toc_list=toc))
    assert args[args.index("--use-list") + 1] == str(toc)


def test_restore_builder_scopes_cleanup_to_archive_toc(tmp_path):
    archive = tmp_path / "dump"
    archive.mkdir()
    toc = tmp_path / "restore.list"
    toc.write_text("1; 0 0 TABLE public customers owner\\n", encoding="utf-8")
    args = build_pg_restore_args(
        TARGET,
        RestoreOptions(archive, toc_list=toc, clean_objects=True),
    )
    assert "--clean" in args
    assert "--if-exists" in args
    assert args[args.index("--use-list") + 1] == str(toc)


def test_restore_builder_can_preserve_owner_and_acl(tmp_path):
    archive = tmp_path / "dump"
    archive.mkdir()
    args = build_pg_restore_args(
        TARGET,
        RestoreOptions(
            archive,
            ownership_mode="preserve",
            privilege_mode="preserve",
        ),
    )
    assert "--no-owner" not in args
    assert "--no-acl" not in args


def test_restore_builder_defaults_to_current_user_and_omits_acl(tmp_path):
    archive = tmp_path / "dump"
    archive.mkdir()
    args = build_pg_restore_args(TARGET, RestoreOptions(archive))
    assert "--no-owner" in args
    assert "--no-acl" in args
