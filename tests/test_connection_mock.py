"""Connection behavior against a fake server: what the driver sends, and how it reacts."""

import hashlib
import json
import threading
import time

import httpx
import pytest

import camusdb
import camusdb._auth
from camusdb import codes
from camusdb._auth import TOKENS, Token
from camusdb._config import build_config
from camusdb._endpoints import EndpointPool
from camusdb._transport import LineSplitter


class FakeServer:
    def __init__(self):
        self.requests: list[tuple[str, dict, dict]] = []
        self.handlers = {}
        self.txn = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        self.requests.append((request.url.path, body, dict(request.headers)))
        handler = self.handlers.get(request.url.path)
        if handler is not None:
            result = handler(body, request)
            if isinstance(result, httpx.Response):
                return result
            return httpx.Response(200, json=result)
        return httpx.Response(200, json=self.default(request.url.path))

    def default(self, path):
        if path == "/start-transaction":
            self.txn += 1
            return {"status": "ok", "txnIdPT": 1000 + self.txn, "txnIdCounter": 0}
        if path == "/execute-sql-query":
            return {"status": "ok", "columns": [{"name": "x", "type": 2}], "rows": [[1], [2]]}
        if path == "/execute-sql-non-query":
            return {"status": "ok", "rows": 3}
        return {"status": "ok"}

    def paths(self):
        return [path for path, _, _ in self.requests]


def failure(code, message="failed", status=500):
    return httpx.Response(status, json={"status": "failed", "code": code, "message": message})


@pytest.fixture
def server():
    return FakeServer()


@pytest.fixture
def connect(server):
    created = []

    def factory(**kwargs):
        kwargs.setdefault("endpoint", f"http://localhost:{9000 + len(created)}")
        kwargs.setdefault("database", "test")
        conn = camusdb.connect(**kwargs)
        conn._transport._client = httpx.Client(transport=httpx.MockTransport(server))
        created.append(conn)
        return conn

    yield factory
    for conn in created:
        conn.close()


def test_the_first_statement_begins_a_transaction(server, connect):
    conn = connect()
    rows = conn.execute("SELECT x FROM t WHERE y = @y", {"y": 5}).fetchall()
    assert rows == [(1,), (2,)]
    assert server.paths() == ["/start-transaction", "/execute-sql-query"]
    _, body, _ = server.requests[1]
    assert body == {
        "databaseName": "test",
        "sql": "SELECT x FROM t WHERE y = @y",
        "parameters": {"@y": {"type": 2, "longValue": 5}},
        "txnIdPT": 1001,
        "txnIdCounter": 0,
        "jsonbAsText": True,
    }
    conn.commit()
    assert server.paths()[-1] == "/commit-transaction"
    assert not conn.in_transaction


def test_autocommit_sends_the_options_with_each_write(server, connect):
    conn = connect(autocommit=True, isolation_level="ReadCommitted", locking="optimistic")
    cur = conn.execute("UPDATE t SET x = 1")
    assert cur.rowcount == 3
    assert cur.description is None
    _, body, _ = server.requests[0]
    assert body["isolationLevel"] == "ReadCommitted"
    assert body["locking"] == "Optimistic"
    assert "txnIdPT" not in body
    # A read carries no autocommit options.
    conn.execute("SELECT 1")
    _, body, _ = server.requests[1]
    assert "isolationLevel" not in body


def test_ddl_goes_to_its_route_and_opens_no_transaction(server, connect):
    conn = connect()
    cur = conn.execute("CREATE TABLE t (id OID PRIMARY KEY NOT NULL)")
    assert server.paths() == ["/execute-sql-ddl"]
    assert cur.rowcount == -1
    assert not conn.in_transaction


def test_create_table_as_select_reports_the_copied_rows(server, connect):
    server.handlers["/execute-sql-ddl"] = lambda body, req: {"status": "ok", "rows": 6}
    conn = connect(autocommit=True)
    cur = conn.execute("CREATE TABLE robots_copy AS SELECT * FROM robots")
    assert cur.rowcount == 6
    assert cur.description is None

    # Other DDL reports 0. A server older than the count sends none, and the count is not known.
    server.handlers["/execute-sql-ddl"] = lambda body, req: {"status": "ok", "rows": 0}
    assert conn.execute("CREATE INDEX i ON robots (name)").rowcount == 0
    server.handlers["/execute-sql-ddl"] = lambda body, req: {"status": "ok"}
    assert conn.execute("CREATE INDEX j ON robots (year)").rowcount == -1


def test_a_malformed_ddl_count_is_an_interface_error(server, connect):
    server.handlers["/execute-sql-ddl"] = lambda body, req: {"status": "ok", "rows": "many"}
    conn = connect(autocommit=True)
    with pytest.raises(camusdb.InterfaceError, match="malformed"):
        conn.execute("CREATE TABLE robots_copy AS SELECT * FROM robots")


_HISTORY_WARNING = "the AS OF SYSTEM TIME snapshot copied no rows; its history can be reclaimed"


@pytest.mark.parametrize(
    ("path", "sql"),
    [
        ("/execute-sql-non-query", "INSERT INTO b SELECT * FROM a AS OF SYSTEM TIME '-1h'"),
        ("/execute-sql-ddl", "CREATE TABLE b AS SELECT * FROM a AS OF SYSTEM TIME '-1h'"),
    ],
)
def test_the_warning_of_a_statement_that_succeeded_is_kept(server, connect, path, sql):
    server.handlers[path] = lambda body, req: {
        "status": "ok",
        "rows": 0,
        "warning": _HISTORY_WARNING,
    }
    conn = connect(autocommit=True)
    cur = conn.cursor()
    assert cur.warning is None

    cur.execute(sql)
    assert cur.warning == _HISTORY_WARNING
    assert cur.rowcount == 0

    # A query clears it.
    cur.execute("SELECT 1")
    assert cur.warning is None


@pytest.mark.parametrize("warning", [None, "", 42, ["x"]])
def test_no_warning_or_a_malformed_one_is_none(server, connect, warning):
    server.handlers["/execute-sql-non-query"] = lambda body, req: {
        "status": "ok",
        "rows": 1,
        "warning": warning,
    }
    conn = connect(autocommit=True)
    assert conn.execute("UPDATE t SET x = 1").warning is None


def test_a_warning_is_cleaned_like_an_error_message(server, connect):
    server.handlers["/execute-sql-non-query"] = lambda body, req: {
        "status": "ok",
        "rows": 0,
        "warning": "copied\x1b[2J no rows",
    }
    conn = connect(autocommit=True)
    assert "\x1b" not in conn.execute("UPDATE t SET x = 1").warning


def test_a_failed_statement_clears_the_warning(server, connect):
    conn = connect(autocommit=True)
    cur = conn.cursor()
    server.handlers["/execute-sql-non-query"] = lambda body, req: {
        "status": "ok",
        "rows": 0,
        "warning": _HISTORY_WARNING,
    }
    cur.execute("UPDATE t SET x = 1")
    server.handlers["/execute-sql-non-query"] = lambda body, req: failure("CADB0405")
    with pytest.raises(camusdb.Error):
        cur.execute("UPDATE t SET x = 1")
    assert cur.warning is None


def test_executemany_keeps_the_last_warning(server, connect):
    replies = iter(
        [
            {"status": "ok", "rows": 0, "warning": "first"},
            {"status": "ok", "rows": 0, "warning": "second"},
            {"status": "ok", "rows": 2},
        ]
    )
    server.handlers["/execute-sql-non-query"] = lambda body, req: next(replies)
    conn = connect(autocommit=True)
    cur = conn.cursor().executemany("UPDATE t SET x = @x", [{"x": 1}, {"x": 2}, {"x": 3}])
    assert cur.warning == "second"
    assert cur.rowcount == 2


@pytest.mark.anyio
async def test_async_ddl_count_and_warning(server):
    import camusdb.aio

    server.handlers["/execute-sql-ddl"] = lambda body, req: {
        "status": "ok",
        "rows": 6,
        "warning": _HISTORY_WARNING,
    }
    conn = await camusdb.aio.connect(
        endpoint="http://localhost:9120", database="test", autocommit=True
    )
    conn._transport._client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    try:
        cur = await conn.execute("CREATE TABLE b AS SELECT * FROM a AS OF SYSTEM TIME '-1h'")
        assert (cur.rowcount, cur.warning) == (6, _HISTORY_WARNING)
        await cur.executemany("UPDATE t SET x = @x", [{"x": 1}])
        assert (cur.rowcount, cur.warning) == (3, None)
    finally:
        await conn.close()


def test_truncate_is_refused_in_a_transaction(server, connect):
    conn = connect()
    conn.execute("SELECT 1")
    with pytest.raises(camusdb.ProgrammingError) as info:
        conn.execute("TRUNCATE t")
    assert info.value.code == codes.STATEMENT_NOT_ALLOWED_IN_TRANSACTION
    # The refusal happened before anything was sent, so the transaction is still good.
    conn.execute("SELECT 1")


def test_a_failed_statement_aborts_the_transaction(server, connect):
    conn = connect()
    server.handlers["/execute-sql-query"] = lambda body, req: failure(
        "CADB0011", "Table 'x' doesn't exist"
    )
    with pytest.raises(camusdb.ProgrammingError):
        conn.execute("SELECT * FROM x")
    with pytest.raises(camusdb.InternalError, match="rollback"):
        conn.execute("SELECT 1")
    # The server discarded the transaction, so a failed rollback is not an error.
    server.handlers["/rollback-transaction"] = lambda body, req: failure(
        "CADB0400", "Unknown transaction"
    )
    conn.rollback()
    del server.handlers["/execute-sql-query"]
    assert conn.execute("SELECT 1").fetchone() == (1,)


def test_commit_of_a_failed_transaction_is_an_error(server, connect):
    conn = connect()
    server.handlers["/execute-sql-non-query"] = lambda body, req: failure("CADB0300")
    with pytest.raises(camusdb.IntegrityError):
        conn.execute("INSERT INTO t (a) VALUES (1)")
    with pytest.raises(camusdb.InternalError, match="nothing was committed"):
        conn.commit()
    assert not conn.in_transaction


def test_an_unresolved_commit_is_sent_again(server, connect, monkeypatch):
    monkeypatch.setattr("camusdb.connection.finalize_delay", lambda attempt: 0)
    answers = iter([failure("CADB0509"), failure("CADB0509"), {"status": "ok"}])
    server.handlers["/commit-transaction"] = lambda body, req: next(answers)
    conn = connect()
    conn.execute("SELECT 1")
    conn.commit()
    assert server.paths().count("/commit-transaction") == 3


COMMIT_TIMESTAMP = {"n": 2, "l": 1795124033385, "c": 7}


def test_a_commit_reports_its_timestamp(server, connect):
    server.handlers["/commit-transaction"] = lambda body, req: {
        "status": "ok",
        "causalToken": {"n": 1, "l": 1795124033390, "c": 0},
        "commitTimestamp": COMMIT_TIMESTAMP,
    }
    conn = connect()
    assert conn.commit_timestamp is None
    conn.execute("UPDATE t SET a = 1")
    conn.commit()
    assert conn.commit_timestamp == camusdb.HlcTimestamp(l=1795124033385, c=7, n=2)
    assert str(conn.commit_timestamp) == "HLC(2:1795124033385:7)"

    # A commit with no transaction, and a statement outside a transaction, do not change it.
    conn.commit()
    conn.autocommit = True
    conn.execute("UPDATE t SET a = 1")
    assert conn.commit_timestamp is not None

    # A new transaction clears it, and a rollback does not set it.
    conn.autocommit = False
    conn.execute("UPDATE t SET a = 1")
    assert conn.commit_timestamp is None
    conn.rollback()
    assert conn.commit_timestamp is None

    with conn.transaction():
        conn.execute("UPDATE t SET a = 1")
    conn.close()
    assert conn.commit_timestamp is not None


@pytest.mark.anyio
async def test_an_async_commit_reports_its_timestamp(server, monkeypatch):
    import camusdb.aio

    monkeypatch.setattr("camusdb.aio.connection.finalize_delay", lambda attempt: 0)
    answers = iter(
        [
            failure("CADB0509"),
            {"status": "ok", "commitTimestamp": COMMIT_TIMESTAMP},
            {"status": "ok"},
        ]
    )
    server.handlers["/commit-transaction"] = lambda body, req: next(answers)
    conn = await camusdb.aio.connect(endpoint="http://localhost:9110", database="test")
    conn._transport._client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    try:
        await conn.execute("UPDATE t SET a = 1")
        await conn.commit()
        assert conn.commit_timestamp == camusdb.HlcTimestamp(1795124033385, 7, 2)
        # An older server sends no field.
        async with conn.transaction():
            assert conn.commit_timestamp is None
        assert conn.commit_timestamp is None
    finally:
        await conn.close()


def test_a_rollback_answer_gives_no_commit_timestamp(server, connect):
    server.handlers["/rollback-transaction"] = lambda body, req: {
        "status": "ok",
        "commitTimestamp": COMMIT_TIMESTAMP,
    }
    conn = connect()
    conn.execute("UPDATE t SET a = 1")
    conn.rollback()
    assert conn.commit_timestamp is None


def test_a_failed_commit_gives_no_commit_timestamp(server, connect):
    server.handlers["/commit-transaction"] = lambda body, req: failure("CADB0502")
    conn = connect()
    conn.execute("UPDATE t SET a = 1")
    with pytest.raises(camusdb.SerializationFailure):
        conn.commit()
    assert conn.commit_timestamp is None


def test_a_commit_sent_again_reports_the_commit_that_landed(server, connect, monkeypatch):
    monkeypatch.setattr("camusdb.connection.finalize_delay", lambda attempt: 0)
    answers = iter([failure("CADB0509"), {"status": "ok", "commitTimestamp": COMMIT_TIMESTAMP}])
    server.handlers["/commit-transaction"] = lambda body, req: next(answers)
    conn = connect()
    conn.execute("UPDATE t SET a = 1")
    conn.commit()
    assert conn.commit_timestamp == camusdb.HlcTimestamp(1795124033385, 7, 2)


@pytest.mark.parametrize(
    "value",
    [
        None,
        {"n": 0, "l": 0, "c": 0},
        {"n": 1, "l": 5},
        {"n": 1, "l": "5", "c": 0},
        {"n": 1, "l": 5, "c": True},
        {"n": 1, "l": 5.5, "c": 0},
        [1, 2, 3],
        "HLC(1:2:3)",
    ],
)
def test_a_commit_without_a_usable_timestamp_still_succeeds(server, connect, value):
    server.handlers["/commit-transaction"] = lambda body, req: {
        "status": "ok",
        "commitTimestamp": value,
    }
    conn = connect()
    conn.execute("UPDATE t SET a = 1")
    conn.commit()
    assert conn.commit_timestamp is None
    assert not conn.in_transaction


def test_hlc_timestamps_compare_by_time_then_counter_then_node():
    def hlc(n, l, c):  # noqa: E741
        return camusdb.HlcTimestamp(l=l, c=c, n=n)

    ordered = [hlc(9, 100, 9), hlc(1, 100, 10), hlc(0, 101, 0), hlc(2, 101, 0)]
    assert sorted(reversed(ordered)) == ordered
    assert hlc(1, 5, 2) == hlc(1, 5, 2)
    assert hlc(1, 5, 2) != hlc(2, 5, 2)
    assert len({hlc(1, 5, 2), hlc(1, 5, 2), hlc(2, 5, 2)}) == 2


def test_ddl_in_a_transaction_carries_the_transaction(server, connect):
    conn = connect()
    with conn.transaction():
        conn.execute("CREATE TABLE t (id INT64 PRIMARY KEY NOT NULL)")
    assert server.paths() == ["/start-transaction", "/execute-sql-ddl", "/commit-transaction"]
    assert server.requests[1][1]["txnIdPT"] == 1001


def test_ddl_that_the_server_refuses_aborts_the_transaction(server, connect):
    server.handlers["/execute-sql-ddl"] = lambda body, req: failure("CADB0538")
    conn = connect()
    with pytest.raises(camusdb.ProgrammingError) as info, conn.transaction():
        conn.execute("ALTER TABLE t REWRITE STORAGE")
    assert info.value.code == codes.STATEMENT_NOT_ALLOWED_IN_TRANSACTION
    assert server.paths()[-1] == "/rollback-transaction"


def test_refresh_opens_no_transaction(server, connect):
    conn = connect()
    conn.execute("REFRESH MATERIALIZED VIEW v")
    assert server.paths() == ["/execute-sql-non-query"]
    assert not conn.in_transaction

    # In an open transaction it carries the transaction, and the server decides.
    conn.execute("SELECT 1")
    conn.execute("REFRESH MATERIALIZED VIEW v")
    assert server.requests[-1][1]["txnIdPT"] == 1001


def test_the_transaction_block(server, connect):
    conn = connect(autocommit=True)
    with conn.transaction(read_only=True):
        conn.execute("SELECT 1")
    assert server.paths() == ["/start-transaction", "/execute-sql-query", "/commit-transaction"]
    assert server.requests[0][1]["transactionMode"] == "ReadOnly"

    with pytest.raises(ZeroDivisionError), conn.transaction():
        conn.execute("SELECT 1")
        raise ZeroDivisionError
    assert server.paths()[-1] == "/rollback-transaction"


def test_run_transaction_replays_a_conflict(server, connect, monkeypatch):
    monkeypatch.setattr("camusdb.connection.retry_delay", lambda attempt: 0)
    answers = iter([failure("CADB0502"), {"status": "ok", "rows": 1}])
    server.handlers["/execute-sql-non-query"] = lambda body, req: next(answers)
    conn = connect(autocommit=True)

    calls = []

    def work(c):
        calls.append(1)
        return c.execute("UPDATE t SET a = 1").rowcount

    assert camusdb.run_transaction(conn, work) == 1
    assert len(calls) == 2


def test_the_connection_context_manager_commits_and_closes(server, connect):
    conn = connect()
    with conn:
        conn.execute("INSERT INTO t (a) VALUES (1)")
    assert server.paths()[-1] == "/commit-transaction"
    assert conn.closed
    with pytest.raises(camusdb.InterfaceError):
        conn.cursor()


def test_returning_rows_come_back_from_a_write(server, connect):
    server.handlers["/execute-sql-non-query"] = lambda body, req: {
        "status": "ok",
        "rows": 1,
        "columns": [{"name": "id", "type": 1}],
        "returningRows": [["6ae24c3a5c7d131d88e2ed42"]],
    }
    conn = connect(autocommit=True)
    cur = conn.execute("INSERT INTO t (id) VALUES (GEN_ID()) RETURNING id")
    assert cur.rowcount == 1
    assert cur.description[0][:2] == ("id", camusdb.ColumnType.ID)
    assert cur.description[0][1] == camusdb.ROWID
    assert cur.fetchone() == ("6ae24c3a5c7d131d88e2ed42",)


def test_fetch_without_rows_is_an_error(server, connect):
    conn = connect(autocommit=True)
    cur = conn.execute("UPDATE t SET a = 1")
    with pytest.raises(camusdb.ProgrammingError):
        cur.fetchone()


def test_row_factories(server, connect):
    conn = connect(autocommit=True, row_factory=camusdb.rows.dict_row)
    assert conn.execute("SELECT x FROM t").fetchall() == [{"x": 1}, {"x": 2}]
    cur = conn.cursor(row_factory=camusdb.rows.namedtuple_row)
    assert cur.execute("SELECT x FROM t").fetchone().x == 1


def test_fetchmany_and_iteration(server, connect):
    conn = connect(autocommit=True)
    cur = conn.execute("SELECT x FROM t")
    assert cur.fetchmany(1) == [(1,)]
    assert list(cur) == [(2,)]
    assert cur.fetchone() is None
    cur.scroll(0, "absolute")
    assert cur.fetchall() == [(1,), (2,)]


def test_stream(server, connect):
    lines = [
        {"status": "ok", "columns": [{"name": "x", "type": 2}]},
        [1],
        [2],
        {"status": "ok", "total": 2},
    ]
    server.handlers["/execute-sql-query-stream"] = lambda body, req: httpx.Response(
        200, content="\n".join(json.dumps(line) for line in lines) + "\n"
    )
    conn = connect(autocommit=True)
    cur = conn.cursor()
    assert list(cur.stream("SELECT x FROM t")) == [(1,), (2,)]
    assert cur.description[0][0] == "x"
    assert cur.rowcount == 2
    assert server.requests[0][2]["accept"] == "application/x-ndjson"


def test_a_failure_after_rows_began_is_raised_from_the_iteration(server, connect):
    lines = [
        {"status": "ok", "columns": [{"name": "x", "type": 2}]},
        [1],
        {"status": "failed", "code": "CADB0502", "message": "conflict"},
    ]
    server.handlers["/execute-sql-query-stream"] = lambda body, req: httpx.Response(
        200, content="\n".join(json.dumps(line) for line in lines)
    )
    conn = connect(autocommit=True)
    rows = conn.cursor().stream("SELECT x FROM t")
    assert next(rows) == (1,)
    with pytest.raises(camusdb.SerializationFailure):
        next(rows)


def test_ddl_does_not_ask_for_jsonb_text(server, connect):
    conn = connect(autocommit=True)
    conn.execute("CREATE TABLE t (id OID PRIMARY KEY NOT NULL)")
    _, body, _ = server.requests[0]
    assert "jsonbAsText" not in body


def test_a_streamed_upsert_without_returning_runs_as_a_write(server, connect):
    conn = connect(autocommit=True, isolation_level="ReadCommitted")
    cur = conn.cursor()
    assert list(cur.stream("UPSERT INTO counters (k, n) VALUES ('a', 1)")) == []
    assert cur.rowcount == 3
    assert server.paths() == ["/execute-sql-non-query"]
    _, body, _ = server.requests[0]
    assert body["isolationLevel"] == "ReadCommitted"


def test_a_streamed_upsert_with_returning_carries_the_autocommit_options(server, connect):
    lines = [
        {"status": "ok", "columns": [{"name": "n", "type": 2}]},
        [7],
        {"status": "ok", "total": 1},
    ]
    server.handlers["/execute-sql-query-stream"] = lambda body, req: httpx.Response(
        200, content="\n".join(json.dumps(line) for line in lines)
    )
    conn = connect(autocommit=True, isolation_level="ReadCommitted")
    rows = list(conn.cursor().stream("UPSERT INTO counters (k, n) VALUES ('a', 7) RETURNING n"))
    assert rows == [(7,)]
    _, body, _ = server.requests[0]
    assert body["isolationLevel"] == "ReadCommitted"
    assert body["jsonbAsText"] is True


def test_jsonb_round_trip(server, connect):
    server.handlers["/execute-sql-query"] = lambda body, req: {
        "status": "ok",
        "columns": [{"name": "doc", "type": 13, "jsonbAsText": True}],
        "rows": [['{"kind": "login"}'], ["null"], [None]],
    }
    conn = connect(autocommit=True)
    cur = conn.execute("SELECT doc FROM events WHERE doc @> @filter", {"filter": {"kind": "login"}})
    assert cur.fetchall() == [('{"kind": "login"}',), ("null",), (None,)]
    assert cur.description[0][1] == camusdb.ColumnType.JSONB
    assert cur.description[0][1] == camusdb.STRING
    _, body, _ = server.requests[0]
    assert body["parameters"]["@filter"] == {"type": 13, "strValue": '{"kind": "login"}'}


def test_insert_route(server, connect):
    conn = connect(autocommit=True)
    server.handlers["/insert"] = lambda body, req: {"status": "ok", "rows": 1}
    assert conn.cursor().insert("robots", {"name": "T-800", "year": 1984}) == 1
    _, body, _ = server.requests[0]
    assert body == {
        "databaseName": "test",
        "tableName": "robots",
        "values": {
            "name": {"type": 3, "strValue": "T-800"},
            "year": {"type": 2, "longValue": 1984},
        },
    }


class TestAuthentication:
    def setup_method(self):
        TOKENS.clear()

    def teardown_method(self):
        TOKENS.clear()

    @staticmethod
    def _age_token(conn, value, fraction, lifetime=100.0):
        """Cache ``value`` for the credentials of ``conn`` as a token at ``fraction`` of its life.

        The token gets no renewal timer, so only a statement starts its renewal. A timer for a token
        that is past its renewal point fires at once, and it would race with the statement.
        """
        auth = conn._transport.auth
        TOKENS.put(auth._key, Token(value, time.monotonic() - fraction * lifetime, lifetime))
        TOKENS._timers.pop(auth._key).cancel()

    @staticmethod
    def _wait_for_renewals():
        for thread in threading.enumerate():
            if thread.name == "camusdb-token-renewal":
                thread.join(5)

    @staticmethod
    def _wait_until(condition, timeout=5.0):
        deadline = time.monotonic() + timeout
        while not condition():
            assert time.monotonic() < deadline, "timed out"
            time.sleep(0.01)

    @staticmethod
    def _short_logins(server, monkeypatch, replies=()):
        """Logins with a 1-second token that the timer renews after 0.2 seconds.

        ``replies`` gives the reply of each login in turn. None, or no reply left, gives the next token.
        """
        monkeypatch.setattr(camusdb._auth, "RENEW_AT", 0.2)
        tokens = iter(["tok-1", "tok-2", "tok-3"])
        replies = iter(replies)

        def login(body, req):
            reply = next(replies, None)
            if reply is not None:
                return reply
            return {"status": "ok", "token": next(tokens), "expiresInSeconds": 1}

        server.handlers["/login"] = login

    def test_the_timer_renews_a_used_token_when_no_statement_arrives(
        self, server, connect, monkeypatch
    ):
        self._short_logins(server, monkeypatch)
        conn = connect(
            endpoint="http://localhost:9111", user="app", password="secret", autocommit=True
        )

        conn.execute("SELECT 1")
        self._wait_until(lambda: conn.access_token == "tok-2")

        assert server.paths() == ["/login", "/execute-sql-query", "/login"]
        assert server.requests[2][2].get("authorization") is None
        # No statement used tok-2. Its timer fires 0.2 seconds after its login and lets it expire.
        time.sleep(0.4)
        assert server.paths().count("/login") == 2

    def test_a_token_that_no_statement_used_is_not_renewed(self, server, connect, monkeypatch):
        self._short_logins(server, monkeypatch)
        conn = connect(
            endpoint="http://localhost:9112", user="app", password="secret", autocommit=True
        )

        conn._transport.auth.store("tok-0", 1.0)
        time.sleep(0.4)

        assert server.paths() == []

    def test_a_closed_connection_does_not_renew_on_the_timer(self, server, connect, monkeypatch):
        self._short_logins(server, monkeypatch)
        conn = connect(
            endpoint="http://localhost:9113", user="app", password="secret", autocommit=True
        )

        conn.execute("SELECT 1")
        conn.close()
        time.sleep(0.4)

        assert server.paths() == ["/login", "/execute-sql-query"]

    def test_a_failed_timer_renewal_is_tried_again(self, server, connect, monkeypatch):
        monkeypatch.setattr(camusdb._auth, "RENEWAL_RETRY_DELAY", 0.1)
        replies = [None, failure("CADB0516", status=401)]
        self._short_logins(server, monkeypatch, replies)
        conn = connect(
            endpoint="http://localhost:9114", user="app", password="secret", autocommit=True
        )

        conn.execute("SELECT 1")
        self._wait_until(lambda: conn.access_token == "tok-2")

        assert server.paths() == ["/login", "/execute-sql-query", "/login", "/login"]

    @pytest.mark.anyio
    async def test_async_timer_renewal(self, server, monkeypatch):
        import asyncio

        import camusdb.aio

        self._short_logins(server, monkeypatch)
        conn = await camusdb.aio.connect(
            endpoint="http://localhost:9115",
            database="test",
            user="app",
            password="secret",
            autocommit=True,
        )
        conn._transport._client = httpx.AsyncClient(transport=httpx.MockTransport(server))
        try:
            await conn.execute("SELECT 1")
            deadline = time.monotonic() + 5
            while conn.access_token != "tok-2":
                assert time.monotonic() < deadline, "timed out"
                await asyncio.sleep(0.01)
        finally:
            await conn.close()

        assert server.paths() == ["/login", "/execute-sql-query", "/login"]

    def test_an_old_token_is_sent_while_a_background_login_replaces_it(self, server, connect):
        server.handlers["/login"] = lambda body, req: {
            "status": "ok",
            "token": "new",
            "expiresInSeconds": 900,
        }
        conn = connect(
            endpoint="http://localhost:9103", user="app", password="secret", autocommit=True
        )
        self._age_token(conn, "old", 0.85)

        conn.execute("SELECT 1")
        self._wait_for_renewals()
        conn.execute("SELECT 1")

        sent = [(path, headers.get("authorization")) for path, _, headers in server.requests]
        assert sent.count(("/login", None)) == 1
        queries = [auth for path, auth in sent if path == "/execute-sql-query"]
        assert queries == ["Bearer old", "Bearer new"]
        assert conn.access_token == "new"

    def test_a_failed_background_renewal_keeps_the_old_token(self, server, connect):
        server.handlers["/login"] = lambda body, req: failure("CADB0516", status=401)
        conn = connect(
            endpoint="http://localhost:9104", user="app", password="secret", autocommit=True
        )
        self._age_token(conn, "old", 0.85)

        conn.execute("SELECT 1")
        self._wait_for_renewals()
        conn.execute("SELECT 1")
        self._wait_for_renewals()

        # The second statement does not start a new login: the retry waits 5 seconds.
        assert server.paths().count("/login") == 1
        queries = [
            headers["authorization"]
            for path, _, headers in server.requests
            if path == "/execute-sql-query"
        ]
        assert queries == ["Bearer old", "Bearer old"]

    def test_an_expired_token_waits_for_the_login(self, server, connect):
        server.handlers["/login"] = lambda body, req: {"status": "ok", "token": "new"}
        conn = connect(
            endpoint="http://localhost:9105", user="app", password="secret", autocommit=True
        )
        self._age_token(conn, "old", 0.96)
        conn.execute("SELECT 1")
        assert server.paths() == ["/login", "/execute-sql-query"]
        assert server.requests[1][2]["authorization"] == "Bearer new"

    def test_a_busy_login_is_sent_again(self, server, connect, monkeypatch):
        monkeypatch.setattr(camusdb._auth, "BUSY_LOGIN_RETRY_DELAYS", (0, 0, 0))
        replies = iter([failure("CADB0518", status=429), failure("CADB0518", status=429)])
        server.handlers["/login"] = lambda body, req: next(
            replies, {"status": "ok", "token": "tok"}
        )
        conn = connect(
            endpoint="http://localhost:9106", user="app", password="secret", autocommit=True
        )
        conn.execute("SELECT 1")
        assert server.paths() == ["/login", "/login", "/login", "/execute-sql-query"]

    def test_a_login_busy_four_times_fails(self, server, connect, monkeypatch):
        monkeypatch.setattr(camusdb._auth, "BUSY_LOGIN_RETRY_DELAYS", (0, 0, 0))
        server.handlers["/login"] = lambda body, req: failure("CADB0518", status=429)
        conn = connect(
            endpoint="http://localhost:9107", user="app", password="secret", autocommit=True
        )
        with pytest.raises(camusdb.Error) as info:
            conn.execute("SELECT 1")
        assert info.value.code == codes.TOO_MANY_AUTH_ATTEMPTS
        assert server.paths() == ["/login"] * 4

    def test_another_refusal_is_not_sent_again(self, server, connect, monkeypatch):
        monkeypatch.setattr(camusdb._auth, "BUSY_LOGIN_RETRY_DELAYS", (0, 0, 0))
        server.handlers["/login"] = lambda body, req: failure("CADB0516", status=401)
        conn = connect(
            endpoint="http://localhost:9108", user="app", password="wrong", autocommit=True
        )
        with pytest.raises(camusdb.Error):
            conn.execute("SELECT 1")
        assert server.paths() == ["/login"]

    @staticmethod
    def _rate_limited(retry_after="30"):
        return httpx.Response(
            429,
            headers={"Retry-After": retry_after},
            json={"status": "failed", "code": "CADB0518", "message": "too many login attempts"},
        )

    def test_a_rate_limited_login_is_held_until_the_retry_time(self, server, connect):
        server.handlers["/login"] = lambda body, req: self._rate_limited("30")
        conn = connect(
            endpoint="http://localhost:9116", user="app", password="secret", autocommit=True
        )

        # No quick retries: a login sent before the retry time is refused again.
        with pytest.raises(camusdb.OperationalError) as first:
            conn.execute("SELECT 1")
        assert first.value.code == codes.TOO_MANY_AUTH_ATTEMPTS
        assert first.value.retry_after == 30.0
        assert server.paths() == ["/login"]

        # The next statement gets the refusal at once, with the time that remains.
        with pytest.raises(camusdb.OperationalError) as second:
            conn.execute("SELECT 1")
        assert second.value is not first.value
        assert second.value.code == codes.TOO_MANY_AUTH_ATTEMPTS
        assert second.value.message == first.value.message
        assert 25.0 < second.value.retry_after <= 33.0
        assert server.paths() == ["/login"]

        # Another connection with the same credentials shares the hold.
        other = connect(
            endpoint="http://localhost:9116", user="app", password="secret", autocommit=True
        )
        with pytest.raises(camusdb.OperationalError):
            other.execute("SELECT 1")
        assert server.paths() == ["/login"]

    def test_the_hold_is_capped_and_a_login_after_it_ends_it(self, server, connect, monkeypatch):
        monkeypatch.setattr(camusdb._auth, "MAX_REFUSAL_HOLD", 0.05)
        replies = iter([self._rate_limited("3600")])
        server.handlers["/login"] = lambda body, req: next(
            replies, {"status": "ok", "token": "tok"}
        )
        conn = connect(
            endpoint="http://localhost:9117", user="app", password="secret", autocommit=True
        )

        with pytest.raises(camusdb.OperationalError) as info:
            conn.execute("SELECT 1")
        assert info.value.retry_after == 3600.0
        time.sleep(0.1)

        conn.execute("SELECT 1")
        assert server.paths() == ["/login", "/login", "/execute-sql-query"]
        assert TOKENS._held == {}

    def test_an_explicit_login_ends_the_hold(self, server, connect):
        replies = iter([self._rate_limited("30")])
        server.handlers["/login"] = lambda body, req: next(
            replies, {"status": "ok", "token": "tok"}
        )
        conn = connect(
            endpoint="http://localhost:9118", user="app", password="secret", autocommit=True
        )
        with pytest.raises(camusdb.OperationalError):
            conn.execute("SELECT 1")

        assert conn.login("app", "secret") == "tok"
        conn.execute("SELECT 1")
        assert server.paths() == ["/login", "/login", "/execute-sql-query"]

    def test_a_token_from_before_the_refusal_is_still_sent(self, server, connect):
        server.handlers["/login"] = lambda body, req: self._rate_limited("30")
        conn = connect(
            endpoint="http://localhost:9119", user="app", password="secret", autocommit=True
        )
        self._age_token(conn, "old", 0.85)

        # The background renewal is refused. The statements continue with the valid token.
        conn.execute("SELECT 1")
        self._wait_for_renewals()
        conn.execute("SELECT 1")
        self._wait_for_renewals()

        assert server.paths().count("/login") == 1
        queries = [
            headers["authorization"]
            for path, _, headers in server.requests
            if path == "/execute-sql-query"
        ]
        assert queries == ["Bearer old", "Bearer old"]
        # The next renewal waits for the retry time, not for the 5-second delay.
        key = conn._transport.auth.key
        assert TOKENS._renewal_retry_after[key] - time.monotonic() > 25.0
        assert TOKENS._timers[key] is not None

    @pytest.mark.anyio
    async def test_async_rate_limited_login_is_held(self, server):
        import camusdb.aio

        replies = iter([self._rate_limited("30")])
        server.handlers["/login"] = lambda body, req: next(
            replies, {"status": "ok", "token": "tok"}
        )
        conn = await camusdb.aio.connect(
            endpoint="http://localhost:9121",
            database="test",
            user="app",
            password="secret",
            autocommit=True,
        )
        conn._transport._client = httpx.AsyncClient(transport=httpx.MockTransport(server))
        try:
            with pytest.raises(camusdb.OperationalError) as first:
                await conn.execute("SELECT 1")
            assert first.value.retry_after == 30.0
            with pytest.raises(camusdb.OperationalError) as second:
                await conn.execute("SELECT 1")
            assert 25.0 < second.value.retry_after <= 33.0
            assert server.paths() == ["/login"]

            assert await conn.login("app", "secret") == "tok"
            await conn.execute("SELECT 1")
        finally:
            await conn.close()
        assert server.paths() == ["/login", "/login", "/execute-sql-query"]

    @pytest.mark.anyio
    async def test_async_background_renewal_and_busy_login(self, server, monkeypatch):
        import camusdb.aio

        monkeypatch.setattr(camusdb._auth, "BUSY_LOGIN_RETRY_DELAYS", (0, 0, 0))
        replies = iter([failure("CADB0518", status=429)])
        server.handlers["/login"] = lambda body, req: next(
            replies, {"status": "ok", "token": "new", "expiresInSeconds": 900}
        )
        conn = await camusdb.aio.connect(
            endpoint="http://localhost:9109",
            database="test",
            user="app",
            password="secret",
            autocommit=True,
        )
        conn._transport._client = httpx.AsyncClient(transport=httpx.MockTransport(server))
        try:
            self._age_token(conn, "old", 0.85)
            await conn.execute("SELECT 1")
            renewals = list(conn._transport._renewals)
            assert len(renewals) == 1
            await renewals[0]
            await conn.execute("SELECT 1")
        finally:
            await conn.close()

        queries = [
            headers["authorization"]
            for path, _, headers in server.requests
            if path == "/execute-sql-query"
        ]
        assert queries == ["Bearer old", "Bearer new"]
        assert server.paths().count("/login") == 2

    def test_one_login_is_shared_by_connections(self, server, connect):
        server.handlers["/login"] = lambda body, req: {
            "status": "ok",
            "token": "tok-1",
            "expiresInSeconds": 900,
        }
        endpoint = "http://localhost:9100"
        a = connect(endpoint=endpoint, user="app", password="secret", autocommit=True)
        b = connect(endpoint=endpoint, user="app", password="secret", autocommit=True)
        a.execute("SELECT 1")
        b.execute("SELECT 1")
        assert server.paths().count("/login") == 1
        assert server.requests[0][1] == {"user": "app", "password": "secret"}
        assert "authorization" not in server.requests[0][2]
        assert all(
            headers["authorization"] == "Bearer tok-1" for _, _, headers in server.requests[1:]
        )
        assert a.access_token == "tok-1"

    def test_a_rejected_token_is_renewed_and_the_request_replayed(self, server, connect):
        tokens = iter(["old", "new"])
        server.handlers["/login"] = lambda body, req: {"status": "ok", "token": next(tokens)}
        server.handlers["/execute-sql-query"] = lambda body, req: (
            failure("CADB0516", status=401)
            if req.headers["authorization"] == "Bearer old"
            else server.default("/execute-sql-query")
        )
        conn = connect(
            endpoint="http://localhost:9101", user="app", password="secret", autocommit=True
        )
        assert conn.execute("SELECT 1").fetchall() == [(1,), (2,)]
        assert server.paths() == ["/login", "/execute-sql-query", "/login", "/execute-sql-query"]

    def test_a_static_token_is_not_renewed(self, server, connect):
        server.handlers["/execute-sql-query"] = lambda body, req: failure("CADB0516", status=401)
        conn = connect(endpoint="http://localhost:9102", access_token="static", autocommit=True)
        with pytest.raises(camusdb.OperationalError) as info:
            conn.execute("SELECT 1")
        assert info.value.code == codes.AUTHENTICATION_FAILED
        assert "/login" not in server.paths()

    def test_no_credentials_send_no_header(self, server, connect):
        conn = connect(autocommit=True)
        conn.execute("SELECT 1")
        assert "authorization" not in server.requests[0][2]


def test_an_unreachable_endpoint_is_paused(server, connect):
    conn = connect(endpoint="http://localhost:9200,http://localhost:9201", autocommit=True)

    def refuse(request):
        if request.url.port == 9200:
            raise httpx.ConnectError("refused", request=request)
        return server(request)

    conn._transport._client = httpx.Client(transport=httpx.MockTransport(refuse))
    pool = EndpointPool.for_endpoints(("http://localhost:9200", "http://localhost:9201"))
    pool._rotation = iter(range(100))  # start the rotation at the first endpoint
    with pytest.raises(camusdb.OperationalError) as info:
        conn.execute("SELECT 1")
    assert info.value.code == codes.ENDPOINT_UNREACHABLE
    assert pool.is_quarantined("http://localhost:9200")
    for _ in range(3):
        conn.execute("SELECT 1")


# Only a failed connect is CADB0001: the request was not sent. The .NET driver from 0.21.4 and the
# TypeScript driver from 0.18.1 use the same rule.
# A failure after the request was sent is CADB0000, because the server can already have executed it.
# Each case has its own port, because connections to the same endpoints share one pool.
TRANSPORT_FAILURES = [
    pytest.param(httpx.ConnectError, codes.ENDPOINT_UNREACHABLE, 9210, id="connect-refused"),
    pytest.param(httpx.ConnectTimeout, codes.ENDPOINT_UNREACHABLE, 9211, id="connect-timeout"),
    pytest.param(httpx.ReadError, codes.UNKNOWN, 9212, id="reset-after-send"),
    pytest.param(httpx.WriteError, codes.UNKNOWN, 9213, id="write-failed"),
    pytest.param(httpx.RemoteProtocolError, codes.UNKNOWN, 9214, id="no-response"),
]


def _fail_with(error):
    def handler(request):
        raise error("connection failed", request=request)

    return handler


def _check_transport_failure(exc, code, endpoint):
    assert isinstance(exc, camusdb.OperationalError)
    assert exc.code == code
    assert not camusdb.is_retryable(exc)
    if code == codes.UNKNOWN:
        assert "outcome is unknown" in exc.message
    # The endpoint is paused for each of these failures.
    assert EndpointPool.for_endpoints((endpoint,)).is_quarantined(endpoint)


@pytest.mark.parametrize(("error", "code", "port"), TRANSPORT_FAILURES)
def test_only_a_failed_connect_is_endpoint_unreachable(connect, error, code, port):
    endpoint = f"http://localhost:{port}"
    conn = connect(endpoint=endpoint, autocommit=True)
    conn._transport._client = httpx.Client(transport=httpx.MockTransport(_fail_with(error)))
    with pytest.raises(camusdb.OperationalError) as info:
        conn.execute("SELECT 1")
    _check_transport_failure(info.value, code, endpoint)


@pytest.mark.anyio
@pytest.mark.parametrize(("error", "code", "port"), TRANSPORT_FAILURES)
async def test_async_only_a_failed_connect_is_endpoint_unreachable(error, code, port):
    import camusdb.aio

    endpoint = f"http://localhost:{port + 100}"
    conn = await camusdb.aio.connect(endpoint=endpoint, database="test", autocommit=True)
    conn._transport._client = httpx.AsyncClient(transport=httpx.MockTransport(_fail_with(error)))
    try:
        with pytest.raises(camusdb.OperationalError) as info:
            await conn.execute("SELECT 1")
        _check_transport_failure(info.value, code, endpoint)
    finally:
        await conn.close()


class _ResetStream(httpx.SyncByteStream):
    """A response body that the server resets after its first line."""

    def __iter__(self):
        yield json.dumps({"status": "ok", "columns": [{"name": "x", "type": 2}]}).encode() + b"\n"
        raise httpx.ReadError("connection reset by peer")


def test_a_stream_reset_after_its_first_line_is_not_endpoint_unreachable(server, connect):
    server.handlers["/execute-sql-query-stream"] = lambda body, req: httpx.Response(
        200, stream=_ResetStream()
    )
    conn = connect(endpoint="http://localhost:9220", autocommit=True)
    with pytest.raises(camusdb.OperationalError) as info:
        list(conn.cursor().stream("SELECT x FROM t"))
    _check_transport_failure(info.value, codes.UNKNOWN, "http://localhost:9220")


def test_a_writable_cte_runs_as_a_write_with_the_autocommit_options(server, connect):
    conn = connect(autocommit=True, isolation_level="ReadCommitted")
    conn.execute("WITH x AS (SELECT 1) DELETE FROM t")
    path, body, _ = server.requests[0]
    assert path == "/execute-sql-non-query"
    assert body["isolationLevel"] == "ReadCommitted"


def test_a_malformed_stream_row_is_an_interface_error(server, connect):
    lines = [{"status": "ok", "columns": [{"name": "x", "type": 12}]}, ["12.34abc"]]
    server.handlers["/execute-sql-query-stream"] = lambda body, req: httpx.Response(
        200, content="\n".join(json.dumps(line) for line in lines)
    )
    conn = connect(autocommit=True)
    with pytest.raises(camusdb.InterfaceError, match="malformed"):
        list(conn.cursor().stream("SELECT x FROM t"))


def test_a_malformed_insert_count_is_an_interface_error(server, connect):
    server.handlers["/insert"] = lambda body, req: {"status": "ok", "rows": "many"}
    conn = connect(autocommit=True)
    with pytest.raises(camusdb.InterfaceError, match="malformed"):
        conn.cursor().insert("robots", {"name": "T-800"})


class TestLineSplitter:
    def test_lines_across_chunks(self):
        splitter = LineSplitter()
        assert splitter.feed(b'{"a"') == []
        assert splitter.feed(b": 1}\n\n [1") == [b'{"a": 1}']
        assert splitter.feed(b"]\n[2]\r\n[3") == [b"[1]", b"[2]"]
        assert splitter.finish() == [b"[3"]
        assert splitter.finish() == []

    def test_a_long_line_in_small_chunks_takes_linear_time(self):
        # 8 MB with no newline in 1 KB chunks. The old buffer copied all of it for each chunk, which
        # took about 9 s; a linear buffer takes milliseconds.
        splitter = LineSplitter()
        chunk = b"x" * 1024
        start = time.perf_counter()
        for _ in range(8 * 1024):
            assert splitter.feed(chunk) == []
        assert splitter.finish() == [chunk * 8 * 1024]
        assert time.perf_counter() - start < 2.0


class TestTokenStore:
    def setup_method(self):
        TOKENS.clear()

    def test_the_key_holds_no_plain_hash_of_the_password(self):
        auth = camusdb._auth.AuthState(build_config(None, _CREDENTIALS))
        plain = hashlib.sha256(b"hunter2").hexdigest()
        assert plain not in repr(auth._key)
        assert auth._key == camusdb._auth.AuthState(build_config(None, _CREDENTIALS))._key

    def test_old_credentials_are_evicted(self, monkeypatch):
        monkeypatch.setattr(camusdb._auth, "MAX_CACHED_CREDENTIALS", 3)
        auth = camusdb._auth.AuthState(build_config(None, _CREDENTIALS))
        keys = []
        for i in range(5):
            auth.set_credentials("app", f"password-{i}")
            auth.login_lock()
            auth.store(f"token-{i}", 600)
            keys.append(auth._key)
        assert [TOKENS.get(key) is not None for key in keys] == [False, False, True, True, True]
        assert len(TOKENS._login_locks) <= 3 + 1


_CREDENTIALS = {
    "endpoint": "http://localhost:1",
    "database": "d",
    "user": "app",
    "password": "hunter2",
}
