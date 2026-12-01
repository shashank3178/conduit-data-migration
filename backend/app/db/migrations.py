"""Serialize automatic Alembic upgrades across API and worker processes."""
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import text

from app.db.session import engine

_MIGRATION_LOCK_KEY = 731_904_221
_BACKEND_DIR = Path(__file__).resolve().parents[2]


def ensure_database_schema() -> None:
    """Upgrade metadata PostgreSQL to head while holding a session advisory lock."""
    config = Config(str(_BACKEND_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(_BACKEND_DIR / "migrations"))
    with engine.connect() as lock_connection:
        lock_connection.execute(
            text("SELECT pg_advisory_lock(:lock_key)"),
            {"lock_key": _MIGRATION_LOCK_KEY},
        )
        lock_connection.commit()
        try:
            command.upgrade(config, "head")
        finally:
            lock_connection.execute(
                text("SELECT pg_advisory_unlock(:lock_key)"),
                {"lock_key": _MIGRATION_LOCK_KEY},
            )
            lock_connection.commit()
