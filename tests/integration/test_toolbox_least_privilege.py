"""The toolbox runs with the grants `setup:upgrade` gives it, not with the root user the other tests use.

Every gateway test runs as root, so a table the toolbox SQL needs but `TOOLBOX_GRANTS` lacks stays invisible
until a deployment (the connector tables were missing: the registry could not be built, 503).
"""
from __future__ import annotations

import os

import pytest

from agento.framework import db_grants

from .conftest import TEST_DB, _test_connection
from .test_mcp_gateway_flow import _audit, _enable, _run, _token, _tools, _world, conn  # noqa: F401  (fixture)

pytestmark = pytest.mark.xdist_group("mcp_gateway_sync")
PASSWORD = "t-pw-least-privilege"
BACKEND = f"bk_{TEST_DB}"[:32]
TOOLBOX = f"tb_{TEST_DB}"[:32]


@pytest.fixture
def toolbox_user(monkeypatch):
    monkeypatch.setattr(db_grants, "TOOLBOX_USER", TOOLBOX)
    admin = _test_connection(autocommit=True)
    db_grants.apply_grants(admin, backend_user=BACKEND, backend_password=PASSWORD, toolbox_password=PASSWORD)
    monkeypatch.setenv("TEST_SETUP_MYSQL_USER", admin.user.decode() if isinstance(admin.user, bytes) else admin.user)
    monkeypatch.setenv("TEST_SETUP_MYSQL_PASSWORD", os.environ.get("TEST_MYSQL_PASSWORD", "cronagent_root"))
    monkeypatch.setenv("TEST_MYSQL_USER", TOOLBOX)
    monkeypatch.setenv("TEST_MYSQL_PASSWORD", PASSWORD)
    yield TOOLBOX
    with admin.cursor() as cur:  # still the connection of the setup user: the env now names the toolbox user
        for user in (BACKEND, TOOLBOX):
            cur.execute("DROP USER IF EXISTS %s@'%%'", (user,))
    admin.close()


def test_a_connector_syncs_and_its_tool_is_called_as_the_toolbox_user(conn, toolbox_user):  # noqa: F811
    (view, _), cid = _world(conn)
    _enable(conn, view, "gw", "gw__echo")
    token = _token(conn, view)
    res = _run({"point": cid}, _tools(), {"sync": cid}, {"open": "s", "token": token},
               {"call": "s", "tool": "gw__echo", "args": {"q": "x"}})
    assert res["out"][2]["ok"] is True and res["out"][-1]["ok"] is True, res
    assert [a["outcome"] for a in _audit(conn)] == ["ok"]


def test_the_toolbox_user_cannot_write_what_it_only_reads(conn, toolbox_user):  # noqa: F811
    import pymysql

    tb = pymysql.connect(host=conn.host, port=conn.port, user=TOOLBOX, password=PASSWORD, database=TEST_DB,
                         autocommit=True)
    try:
        with tb.cursor() as cur:
            for sql in ("DELETE FROM mcp_connector", "DELETE FROM module_tool", "UPDATE agent_view SET label = 'x'",
                        "DELETE FROM core_config_data", "SELECT 1 FROM credential"):
                with pytest.raises(pymysql.err.OperationalError, match="denied"):
                    cur.execute(sql)
    finally:
        tb.close()
