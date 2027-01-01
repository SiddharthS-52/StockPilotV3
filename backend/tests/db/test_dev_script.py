"""scripts/dev_db.py provisions a working database from nothing, and can be run again."""
from __future__ import annotations

import sys
import uuid
from pathlib import Path

import psycopg

from app.persistence import provision
from tests.db.conftest import PASSWORDS

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import dev_db   # noqa: E402


def test_the_dev_setup_script_builds_a_usable_database_and_is_repeatable(server_url):
    name = "dev_" + uuid.uuid4().hex[:8]
    try:
        urls = dev_db.setup(server_url, name)
        again = dev_db.setup(server_url, name)                                 # idempotent
        assert urls == again
        with psycopg.connect(urls[provision.APP]) as c:
            assert c.execute("SELECT count(*) FROM products").fetchone()[0] == 0   # connects as the app role, tables exist
    finally:
        with psycopg.connect(server_url, autocommit=True) as admin:
            provision.drop_database(admin, name)
            provision.provision_roles(admin, PASSWORDS)     # roles belong to the whole server: the script set the development passwords, put the test ones back
