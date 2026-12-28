"""A throw-away PostgreSQL server, provisioned like production: three roles, an owner-owned database,
migrations run as the owner. Uses TEST_DB_ADMIN_URL (a superuser conninfo, as CI does with a Postgres
service container) or an embedded server (`pip install pixeltable-pgserver`); skips if neither exists."""
from __future__ import annotations

import os
import uuid

import psycopg
import pytest

from app.persistence import migrate, provision

PASSWORDS = {provision.OWNER: "owner-test-pw", provision.APP: "app-test-pw", provision.WORKER: "worker-test-pw"}


@pytest.fixture(scope="session")
def server_url(tmp_path_factory):
    url = os.environ.get("TEST_DB_ADMIN_URL")
    if url:
        yield url
        return
    try:
        import pixeltable_pgserver
    except ImportError:
        pytest.skip("no TEST_DB_ADMIN_URL and pixeltable-pgserver is not installed")
    server = pixeltable_pgserver.get_server(tmp_path_factory.mktemp("pg"), cleanup_mode="stop")
    yield server.get_uri()
    server.cleanup()


@pytest.fixture(scope="session")
def database(server_url):
    name = "sp_" + uuid.uuid4().hex[:10]
    with psycopg.connect(server_url, autocommit=True) as admin:
        provision.provision_roles(admin, PASSWORDS)
        provision.create_database(admin, name)
    urls = {role: provision.role_conninfo(server_url, role, PASSWORDS[role], name) for role in provision.ROLES}
    urls["admin"] = psycopg.conninfo.make_conninfo(server_url, dbname=name)
    migrate.upgrade(urls[provision.OWNER])
    yield urls
    with psycopg.connect(server_url, autocommit=True) as admin:
        provision.drop_database(admin, name)


@pytest.fixture
def fresh_database(server_url):
    """An empty, provisioned database (no migrations run), dropped afterwards."""
    name = "sp_" + uuid.uuid4().hex[:10]
    with psycopg.connect(server_url, autocommit=True) as admin:
        provision.provision_roles(admin, PASSWORDS)
        provision.create_database(admin, name)
    urls = {role: provision.role_conninfo(server_url, role, PASSWORDS[role], name) for role in provision.ROLES}
    yield urls
    with psycopg.connect(server_url, autocommit=True) as admin:
        provision.drop_database(admin, name)
