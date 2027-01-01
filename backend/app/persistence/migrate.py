"""Run the Alembic migrations as the schema owner (a deploy step, not part of the API process)."""
from __future__ import annotations

import re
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


def head_revision() -> str:
    """The newest migration, read from the migration files themselves (no Alembic needed at run time, so the API can check it)."""
    parents: dict[str, str | None] = {}
    for path in (BACKEND / "migrations" / "versions").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        revision = re.search(r"^revision\s*=\s*['\"]([^'\"]+)['\"]", text, re.M)
        down = re.search(r"^down_revision\s*=\s*(?:None|['\"]([^'\"]+)['\"])", text, re.M)
        if revision:
            parents[revision.group(1)] = down.group(1) if down else None
    heads = set(parents) - {d for d in parents.values() if d}
    if len(heads) != 1:
        raise RuntimeError(f"the migrations must form one chain; found heads {sorted(heads)}")
    return heads.pop()
