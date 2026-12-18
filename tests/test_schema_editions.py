"""Schema editions: ``Database=shop@v2`` selects the edition ``v2`` of the database ``shop``.

A statement and a transaction carry the name as it is, and the server reads the edition from it. The
calls that create, branch or drop a database take the name of a database, so they refuse an edition
name before they send anything. The server refuses it too, with an error that does not name the
cause. The .NET driver has the same rule from 0.21.3 (f28be13), and the TypeScript driver from 0.18.0.
"""

import json

import httpx
import pytest

import camusdb
from camusdb import _protocol as proto
from camusdb import codes


class FakeServer:
    def __init__(self):
        self.requests: list[tuple[str, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        self.requests.append((request.url.path, body))
        if request.url.path == "/execute-sql-query":
            return httpx.Response(
                200, json={"status": "ok", "columns": [{"name": "x", "type": 2}], "rows": [[1]]}
            )
        if request.url.path == "/execute-sql-non-query":
            return httpx.Response(200, json={"status": "ok", "rows": 1})
        return httpx.Response(200, json={"status": "ok"})

    def paths(self):
        return [path for path, _ in self.requests]


@pytest.fixture
def server():
    return FakeServer()


@pytest.fixture
def connect(server):
    created = []

    def factory(**kwargs):
        kwargs.setdefault("endpoint", f"http://localhost:{9400 + len(created)}")
        conn = camusdb.connect(**kwargs)
        conn._transport._client = httpx.Client(transport=httpx.MockTransport(server))
        created.append(conn)
        return conn

    yield factory
    for conn in created:
        conn.close()


def _assert_edition_refusal(info, statement, name, database):
    assert info.value.code == codes.INVALID_INPUT
    assert statement in info.value.message
    assert f"'{name}' names a schema edition" in info.value.message
    assert f"use the database name '{database}'" in info.value.message


def test_a_database_name_passes_and_an_edition_name_is_refused():
    assert proto.database_name_only("shop", "DROP DATABASE") == "shop"
    with pytest.raises(camusdb.ProgrammingError) as info:
        proto.database_name_only("shop@v2", "DROP DATABASE")
    _assert_edition_refusal(info, "DROP DATABASE", "shop@v2", "shop")


def test_a_statement_carries_the_edition(server, connect):
    conn = connect(database="shop@v2", autocommit=True)
    assert conn.execute("SELECT x FROM orders").fetchall() == [(1,)]
    assert server.requests[0][1]["databaseName"] == "shop@v2"


@pytest.mark.parametrize(
    ("call", "statement", "name", "database"),
    [
        (lambda conn: conn.create_database(), "CREATE DATABASE", "shop@v2", "shop"),
        (
            lambda conn: conn.create_database(if_not_exists=True),
            "CREATE DATABASE",
            "shop@v2",
            "shop",
        ),
        (lambda conn: conn.create_database("other@base"), "CREATE DATABASE", "other@base", "other"),
        (lambda conn: conn.drop_database(), "DROP DATABASE", "shop@v2", "shop"),
        (lambda conn: conn.drop_database("other@v3"), "DROP DATABASE", "other@v3", "other"),
        # The source of a branch is the connection's database by default.
        (lambda conn: conn.create_branch("pr_1"), "CREATE DATABASE", "shop@v2", "shop"),
        (lambda conn: conn.create_branch("pr_1@v2", "main"), "CREATE DATABASE", "pr_1@v2", "pr_1"),
    ],
)
def test_the_database_calls_refuse_an_edition_before_they_send(
    server, connect, call, statement, name, database
):
    conn = connect(database="shop@v2", autocommit=True)
    with pytest.raises(camusdb.ProgrammingError) as info:
        call(conn)
    _assert_edition_refusal(info, statement, name, database)
    assert server.requests == []


def test_the_database_calls_send_a_database_name(server, connect):
    conn = connect(database="shop@v2", autocommit=True)
    conn.create_database("shop", if_not_exists=True)
    conn.create_branch("pr_1", "shop")
    conn.drop_database("pr_1")
    assert server.paths() == ["/create-db", "/execute-sql-non-query", "/drop-db"]
    assert server.requests[0][1]["databaseName"] == "shop"
    assert server.requests[1][1]["sql"] == "CREATE DATABASE `pr_1` BRANCH FROM `shop`"
    assert server.requests[2][1] == {"databaseName": "pr_1"}


@pytest.mark.anyio
async def test_async(server):
    import camusdb.aio

    conn = await camusdb.aio.connect(
        endpoint="http://localhost:9410", database="shop@v2", autocommit=True
    )
    conn._transport._client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    try:
        for call, statement in [
            (lambda: conn.create_database(), "CREATE DATABASE"),
            (lambda: conn.drop_database(), "DROP DATABASE"),
            (lambda: conn.create_branch("pr_1"), "CREATE DATABASE"),
        ]:
            with pytest.raises(camusdb.ProgrammingError) as info:
                await call()
            _assert_edition_refusal(info, statement, "shop@v2", "shop")
        with pytest.raises(camusdb.ProgrammingError) as info:
            await conn.create_branch("pr_1@v2", "shop")
        _assert_edition_refusal(info, "CREATE DATABASE", "pr_1@v2", "pr_1")
        assert server.requests == []

        await conn.create_database("shop", if_not_exists=True)
        await conn.drop_database("shop")
        assert server.paths() == ["/create-db", "/drop-db"]
    finally:
        await conn.close()
