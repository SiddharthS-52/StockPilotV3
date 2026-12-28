"""Run the Alembic migrations as the schema owner (a deploy step, not part of the API process)."""
from __future__ import annotations

from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]


def _config(owner_conninfo: str):
    from alembic.config import Config
    from .provision import sqlalchemy_url
    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND / "migrations"))
    cfg.set_main_option("sqlalchemy.url", sqlalchemy_url(owner_conninfo).render_as_string(hide_password=False).replace("%", "%%"))
    return cfg


def upgrade(owner_conninfo: str, revision: str = "head") -> None:
    from alembic import command
    command.upgrade(_config(owner_conninfo), revision)


def downgrade(owner_conninfo: str, revision: str = "base") -> None:
    from alembic import command
    command.downgrade(_config(owner_conninfo), revision)
