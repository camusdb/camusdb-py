"""A connection with an endpoint and no database, against a fake server.

connect() used to refuse it with "a database is required", so admin code that only creates, branches
or drops databases by name had to name some other database that the call never used. Now the
connection opens and the admin calls work.

A SQL statement goes with an empty database, and the server decides: it runs SHOW DATABASES, CREATE
DATABASE, GRANT and the other statements that need no database, and it refuses a table read with
CADB0400. 0.2.5 to 0.2.7 refused every statement before it sent it, as .NET 0.19.6 did. A call that
always runs against one database still raises "a database is required" before anything is sent.
"""

import json

import httpx
import pytest

import camusdb
from camusdb import codes
from camusdb._config import build_config


class FakeServer:
    def __init__(self):
        self.requests: list[tuple[str, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        self.requests.append((request.url.path, body))
        if request.url.path == "/execute-sql-query":
            sql = body.get("sql", "")
            rows = [["questline_pr_12", "questline", 1]] if sql.startswith("SHOW BRANCHES") else []
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "columns": [
                        {"name": "database", "type": 4},
                        {"name": "parent", "type": 4},
                        {"name": "depth", "type": 2},
                    ],
                    "rows": rows,
                },
            )
        if request.url.path == "/execute-sql-query-stream":
            lines = [{"status": "ok", "columns": [{"name": "x", "type": 2}]}, {"status": "ok"}]
            return httpx.Response(200, content="\n".join(json.dumps(line) for line in lines))
        if request.url.path == "/execute-sql-non-query":
            return httpx.Response(200, json={"status": "ok", "rows": 1})
        if request.url.path == "/start-transaction":
            return httpx.Response(200, json={"status": "ok", "txnIdPT": 1, "txnIdCounter": 0})
        return httpx.Response(200, json={"status": "ok"})


@pytest.fixture
def server():
    return FakeServer()


@pytest.fixture
def connect(server):
    created = []

    def factory(**kwargs):
        kwargs.setdefault("endpoint", f"http://localhost:{9300 + len(created)}")
        conn = camusdb.connect(**kwargs)
        conn._transport._client = httpx.Client(transport=httpx.MockTransport(server))
        created.append(conn)
        return conn

    yield factory
    for conn in created:
        conn.close()


def test_a_connection_string_needs_no_database():
    assert build_config("Endpoint=http://a:1", {}).database is None
    assert build_config(None, {"endpoint": "http://a:1"}).database is None


def test_an_empty_database_name_is_still_refused():
    with pytest.raises(camusdb.ProgrammingError, match="cannot be empty"):
        build_config("Endpoint=http://a:1;Database=", {})


def test_the_connection_reports_no_database(connect):
    conn = connect()
    assert conn.database == ""
    assert "database=None" in repr(conn)


def test_admin_calls_by_name_work_without_a_database(server, connect):
    conn = connect()

    conn.create_branch("questline_pr_12", "questline")
    conn.create_database("x")
    conn.create_database("y", if_not_exists=True)
    assert [branch.database for branch in conn.show_branches("questline")] == ["questline_pr_12"]
    assert conn.show_ancestors("questline_pr_12") == []
    conn.drop_database("x")
    assert conn.ping()

    assert server.requests == [
        (
            "/execute-sql-non-query",
            {
                "databaseName": "questline",
                "sql": "CREATE DATABASE `questline_pr_12` BRANCH FROM `questline`",
            },
        ),
        ("/create-db", {"databaseName": "x", "ifNotExists": False}),
        ("/create-db", {"databaseName": "y", "ifNotExists": True}),
        (
            "/execute-sql-query",
            {"databaseName": "questline", "sql": "SHOW BRANCHES FROM `questline`"},
        ),
        (
            "/execute-sql-query",
            {"databaseName": "questline_pr_12", "sql": "SHOW ANCESTORS FROM `questline_pr_12`"},
        ),
        ("/drop-db", {"databaseName": "x"}),
        ("/ping", {}),
    ]


STATEMENTS = {
    "query": (lambda conn: conn.execute("SELECT * FROM quests"), "/execute-sql-query"),
    "write": (lambda conn: conn.execute("UPDATE quests SET done = true"), "/execute-sql-non-query"),
    "ddl": (
        lambda conn: conn.execute("CREATE TABLE quests (id OID PRIMARY KEY)"),
        "/execute-sql-ddl",
    ),
    "executemany": (
        lambda conn: conn.cursor().executemany("UPDATE quests SET a = @a", [{"a": 1}]),
        "/execute-sql-non-query",
    ),
    "stream": (
        lambda conn: list(conn.cursor().stream("SELECT * FROM quests")),
        "/execute-sql-query-stream",
    ),
}


@pytest.mark.parametrize("autocommit", [False, True])
@pytest.mark.parametrize("statement", sorted(STATEMENTS))
def test_a_statement_goes_with_an_empty_database(server, connect, statement, autocommit):
    run, path = STATEMENTS[statement]
    conn = connect(autocommit=autocommit)

    run(conn)

    # A transaction belongs to a database, so the PEP 249 mode begins none here.
    assert [request_path for request_path, _ in server.requests] == [path]
    body = server.requests[0][1]
    assert body["databaseName"] == ""
    assert "txnIdPT" not in body
    assert not conn.in_transaction
    conn.commit()  # Nothing to commit.
    assert len(server.requests) == 1


SERVER_STATEMENTS = [
    ("SHOW DATABASES", "/execute-sql-query"),
    ("CREATE DATABASE shop", "/execute-sql-non-query"),
    ("SHOW USERS", "/execute-sql-query"),
    ("GRANT SELECT ON shop.* TO app", "/execute-sql-non-query"),
    ("SET CLUSTER SETTING sql.defaults.statement_timeout = '30s'", "/execute-sql-non-query"),
]


@pytest.mark.parametrize("autocommit", [False, True])
def test_server_level_statements_run_without_a_database(server, connect, autocommit):
    conn = connect(autocommit=autocommit)

    for sql, _ in SERVER_STATEMENTS:
        conn.execute(sql)

    assert [(path, body["sql"], body["databaseName"]) for path, body in server.requests] == [
        (path, sql, "") for sql, path in SERVER_STATEMENTS
    ]


CALLS = {
    "insert": lambda conn: conn.cursor().insert("quests", {"id": 1}),
    "transaction": lambda conn: conn.transaction().__enter__(),
    "create_database with no name": lambda conn: conn.create_database(),
    "drop_database with no name": lambda conn: conn.drop_database(),
    "create_branch with no source": lambda conn: conn.create_branch("b"),
    "show_branches with no name": lambda conn: conn.show_branches(),
    "show_ancestors with no name": lambda conn: conn.show_ancestors(),
}


@pytest.mark.parametrize("autocommit", [False, True])
@pytest.mark.parametrize("call", sorted(CALLS))
def test_a_call_that_needs_a_database_raises_before_anything_is_sent(
    server, connect, call, autocommit
):
    conn = connect(autocommit=autocommit)

    with pytest.raises(camusdb.ProgrammingError, match=r"a database is required$") as raised:
        CALLS[call](conn)

    assert raised.value.code == codes.INVALID_INPUT
    assert server.requests == []
    assert not conn.in_transaction


def test_statements_run_after_the_database_is_set(server, connect):
    conn = connect(autocommit=True)
    conn.database = "questline"

    conn.execute("UPDATE quests SET done = true")

    assert server.requests[0][1]["databaseName"] == "questline"


@pytest.mark.anyio
async def test_async(server):
    import camusdb.aio

    conn = await camusdb.aio.connect(endpoint="http://localhost:9399", autocommit=True)
    conn._transport._client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    try:
        assert conn.database == ""

        await conn.create_branch("questline_pr_12", "questline")
        await conn.create_database("x")
        assert len(await conn.show_branches("questline")) == 1
        await conn.drop_database("x")

        for admin in (conn.create_database, conn.drop_database, conn.show_branches):
            with pytest.raises(camusdb.ProgrammingError, match=r"a database is required$"):
                await admin()
        with pytest.raises(camusdb.ProgrammingError, match=r"a database is required$"):
            await conn.cursor().insert("quests", {"id": 1})

        await conn.execute("SHOW DATABASES")
        await conn.execute("CREATE DATABASE shop")
        rows = [row async for row in conn.cursor().stream("SELECT * FROM quests")]
        assert rows == []

        assert [(path, body.get("databaseName")) for path, body in server.requests] == [
            ("/execute-sql-non-query", "questline"),
            ("/create-db", "x"),
            ("/execute-sql-query", "questline"),
            ("/drop-db", "x"),
            ("/execute-sql-query", ""),
            ("/execute-sql-non-query", ""),
            ("/execute-sql-query-stream", ""),
        ]

        conn.database = "questline"
        await conn.execute("UPDATE quests SET done = true")
        assert server.requests[-1][1]["databaseName"] == "questline"
    finally:
        await conn.close()
