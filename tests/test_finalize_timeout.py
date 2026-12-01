"""The timeout of a COMMIT or a ROLLBACK.

The server retries a finalize whose outcome is not known for up to
``transaction_finalize_retry_budget_ms`` (15 s by default) before it answers. So a COMMIT or a ROLLBACK
waits at least 20 s, and an answer that does not arrive is an unknown outcome (CADB0509), never an
unclassified timeout (CADB0000).

One test of each API runs a real HTTP server that answers the commit after 12 s. The other tests mock
HTTP and raise the timeout at once. Each test has its own endpoint, because connections to the same
endpoints share one pool.
"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

import camusdb
import camusdb.aio
from camusdb import codes
from camusdb._base import MAX_FINALIZE_ATTEMPTS, finalize_timeout
from camusdb._protocol import AnswerTimeout
from camusdb._transport import client_options
from camusdb.errors import error_for_code

COMMIT_ANSWER = {
    "status": "ok",
    "causalToken": {"n": 1, "l": 1795124033390, "c": 0},
    "commitTimestamp": {"n": 2, "l": 1795124033385, "c": 7},
}
SAMPLE = camusdb.HlcTimestamp(l=1795124033385, c=7, n=2)

# The answers that FakeServer gives to a COMMIT or a ROLLBACK.
TIMEOUT = "timeout"  # the request was sent, and its answer did not arrive in time
CONNECT_TIMEOUT = "connect-timeout"  # the request was not sent
OK = (200, COMMIT_ANSWER)
IN_PROGRESS = (
    409,
    {
        "status": "failed",
        "code": "CADB0501",
        "message": "A commit or rollback is already in progress for this transaction",
    },
)
UNKNOWN_TRANSACTION = (
    400,
    {"status": "failed", "code": "CADB0400", "message": "Unknown transaction"},
)
CONFLICT = (409, {"status": "failed", "code": "CADB0502", "message": "transaction conflict"})


class FakeServer:
    """Starts a transaction and runs a statement at once, and gives the listed answers to a COMMIT or
    a ROLLBACK, one for each call. The last answer repeats."""

    def __init__(self, *, commit=(OK,), rollback=((200, {"status": "ok"}),)):
        self.answers = {
            "/commit-transaction": list(commit),
            "/rollback-transaction": list(rollback),
        }
        # The path and the read timeout of each request.
        self.calls: list[tuple[str, float]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((path, request.extensions["timeout"]["read"]))
        if path == "/start-transaction":
            return httpx.Response(200, json={"status": "ok", "txnIdPT": 77, "txnIdCounter": 3})
        if path == "/execute-sql-non-query":
            return httpx.Response(200, json={"status": "ok", "rows": 1})
        answers = self.answers[path]
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if answer == TIMEOUT:
            raise httpx.ReadTimeout("timed out", request=request)
        if answer == CONNECT_TIMEOUT:
            raise httpx.ConnectTimeout("timed out", request=request)
        status, body = answer
        return httpx.Response(status, json=body)

    def count(self, path):
        return sum(1 for called, _ in self.calls if called == path)

    def timeouts(self, path):
        return [timeout for called, timeout in self.calls if called == path]


@pytest.fixture(autouse=True)
def no_back_off(monkeypatch):
    monkeypatch.setattr("camusdb.connection.finalize_delay", lambda attempt: 0)
    monkeypatch.setattr("camusdb.aio.connection.finalize_delay", lambda attempt: 0)


def connect(server, port, **kwargs):
    conn = camusdb.connect(endpoint=f"http://localhost:{port}", database="test", **kwargs)
    # The options of the real client, so that the timeouts are the ones the driver sets.
    conn._transport._client = httpx.Client(
        transport=httpx.MockTransport(server), **client_options(conn._state.config)
    )
    return conn


async def connect_async(server, port, **kwargs):
    conn = await camusdb.aio.connect(endpoint=f"http://localhost:{port}", database="test", **kwargs)
    conn._transport._client = httpx.AsyncClient(
        transport=httpx.MockTransport(server), **client_options(conn._state.config)
    )
    return conn


def check_unknown_outcome(exc, name):
    assert isinstance(exc, camusdb.OperationalError)
    assert exc.code == codes.TRANSACTION_FINALIZE_UNRESOLVED
    assert exc.message.startswith(f"The outcome of the {name} is not known (")
    assert not camusdb.is_retryable(exc)


# --- The timeout of the finalize call -------------------------------------------------------------


def test_the_finalize_timeout_is_the_timeout_but_never_below_the_floor():
    assert finalize_timeout(10) == 20
    assert finalize_timeout(1) == 20
    assert finalize_timeout(45) == 45


def test_a_commit_waits_20_s_and_a_statement_the_timeout():
    server = FakeServer()
    conn = connect(server, 9600)
    conn.execute("UPDATE t SET a = 1")
    conn.commit()
    conn.execute("UPDATE t SET a = 1")
    conn.rollback()
    conn.close()
    assert server.timeouts("/start-transaction") == [10, 10]
    assert server.timeouts("/execute-sql-non-query") == [10, 10]
    assert server.timeouts("/commit-transaction") == [20]
    assert server.timeouts("/rollback-transaction") == [20]


def test_a_timeout_above_the_floor_applies_to_the_commit():
    server = FakeServer()
    conn = connect(server, 9601, timeout=45)
    conn.execute("UPDATE t SET a = 1")
    conn.commit()
    conn.close()
    assert server.timeouts("/commit-transaction") == [45]


def test_a_statement_that_times_out_is_still_an_unknown_outcome_with_code_cadb0000():
    def handler(request):
        raise httpx.ReadTimeout("timed out", request=request)

    conn = connect(handler, 9602, autocommit=True)
    with pytest.raises(camusdb.OperationalError) as info:
        conn.execute("UPDATE t SET a = 1")
    assert info.value.code == codes.UNKNOWN
    assert info.value.message == "the request to http://localhost:9602 timed out"
    conn.close()


# --- A commit whose answer is lost ----------------------------------------------------------------


def test_a_commit_whose_answer_never_arrives_is_an_unknown_outcome():
    server = FakeServer(commit=[TIMEOUT])
    conn = connect(server, 9610)
    conn.execute("UPDATE t SET a = 1")
    with pytest.raises(camusdb.OperationalError) as info:
        conn.commit()

    error = info.value
    check_unknown_outcome(error, "COMMIT")
    assert error.message == (
        "The outcome of the COMMIT is not known (the COMMIT sent to http://localhost:9610 got no "
        "answer within 20 s; the COMMIT sent again got: no answer within 20 s). The transaction can "
        "have committed. Check whether its writes applied; do not run it again from BEGIN."
    )
    assert isinstance(error.__cause__, AnswerTimeout)
    assert error.__cause__.code == codes.UNKNOWN
    assert conn.commit_timestamp is None
    assert not conn.in_transaction
    # One resend on the same transaction, then the unknown outcome.
    assert server.count("/commit-transaction") == 2
    assert server.count("/start-transaction") == 1
    conn.close()


def test_a_commit_resent_after_a_lost_answer_reports_the_answer_of_the_resend():
    server = FakeServer(commit=[TIMEOUT, OK])
    conn = connect(server, 9611)
    conn.execute("UPDATE t SET a = 1")
    conn.commit()
    assert conn.commit_timestamp == SAMPLE
    assert server.count("/commit-transaction") == 2
    conn.close()


def test_a_resend_that_the_server_refuses_while_the_lost_attempt_runs_waits_for_it():
    server = FakeServer(commit=[TIMEOUT, IN_PROGRESS, OK])
    conn = connect(server, 9612)
    conn.execute("UPDATE t SET a = 1")
    conn.commit()
    assert conn.commit_timestamp == SAMPLE
    assert server.count("/commit-transaction") == 3
    conn.close()


def test_the_wait_for_a_lost_attempt_that_still_runs_is_bounded():
    server = FakeServer(commit=[TIMEOUT, IN_PROGRESS])
    conn = connect(server, 9613)
    conn.execute("UPDATE t SET a = 1")
    with pytest.raises(camusdb.OperationalError) as info:
        conn.commit()
    check_unknown_outcome(info.value, "COMMIT")
    assert "the COMMIT sent again got: CADB0501: A commit or rollback" in info.value.message
    assert info.value.__cause__.code == codes.TRANSACTION_ALREADY_COMPLETED
    assert server.count("/commit-transaction") == MAX_FINALIZE_ATTEMPTS + 1
    conn.close()


def test_a_resend_that_finds_no_transaction_is_an_unknown_outcome():
    # The lost attempt finished and the server forgot the transaction: it can have committed.
    server = FakeServer(commit=[TIMEOUT, UNKNOWN_TRANSACTION])
    conn = connect(server, 9614)
    conn.execute("UPDATE t SET a = 1")
    with pytest.raises(camusdb.OperationalError) as info:
        conn.commit()
    check_unknown_outcome(info.value, "COMMIT")
    assert "the COMMIT sent again got: CADB0400: Unknown transaction" in info.value.message
    assert info.value.__cause__.code == codes.INVALID_INPUT
    assert server.count("/commit-transaction") == 2
    conn.close()


def test_a_conflict_without_a_lost_answer_still_reaches_the_caller_as_it_is():
    server = FakeServer(commit=[CONFLICT])
    conn = connect(server, 9615)
    conn.execute("UPDATE t SET a = 1")
    with pytest.raises(camusdb.SerializationFailure) as info:
        conn.commit()
    assert info.value.code == codes.TRANSACTION_CONFLICT
    assert camusdb.is_retryable(info.value)
    assert server.count("/commit-transaction") == 1
    conn.close()


def test_a_commit_that_was_not_sent_is_not_a_lost_answer():
    # A connect timeout sent nothing, so the commit did not run: CADB0001, as before.
    server = FakeServer(commit=[CONNECT_TIMEOUT])
    conn = connect(server, 9616)
    conn.execute("UPDATE t SET a = 1")
    with pytest.raises(camusdb.OperationalError) as info:
        conn.commit()
    assert info.value.code == codes.ENDPOINT_UNREACHABLE
    assert server.count("/commit-transaction") == 1
    conn.close()


def test_an_unresolved_commit_after_a_lost_answer_is_sent_again():
    server = FakeServer(commit=[TIMEOUT, (500, {"status": "failed", "code": "CADB0509"}), OK])
    conn = connect(server, 9617)
    conn.execute("UPDATE t SET a = 1")
    conn.commit()
    assert conn.commit_timestamp == SAMPLE
    assert server.count("/commit-transaction") == 3
    conn.close()


def test_a_commit_at_the_end_of_a_transaction_block_is_resent():
    server = FakeServer(commit=[TIMEOUT, OK])
    conn = connect(server, 9618)
    with conn.transaction():
        conn.execute("UPDATE t SET a = 1")
    assert conn.commit_timestamp == SAMPLE
    assert server.count("/commit-transaction") == 2
    conn.close()


def test_run_transaction_does_not_replay_an_unknown_outcome():
    server = FakeServer(commit=[TIMEOUT])
    conn = connect(server, 9619)
    with pytest.raises(camusdb.OperationalError) as info:
        camusdb.run_transaction(conn, lambda c: c.execute("UPDATE t SET a = 1"))
    check_unknown_outcome(info.value, "COMMIT")
    assert server.count("/start-transaction") == 1
    conn.close()


# --- A rollback whose answer is lost --------------------------------------------------------------


def test_a_rollback_whose_answer_never_arrives_is_an_unknown_outcome():
    server = FakeServer(rollback=[TIMEOUT])
    conn = connect(server, 9620)
    conn.execute("UPDATE t SET a = 1")
    with pytest.raises(camusdb.OperationalError) as info:
        conn.rollback()
    check_unknown_outcome(info.value, "ROLLBACK")
    assert info.value.message.endswith(
        "The transaction cannot commit: the server rolls back a transaction that stays idle."
    )
    assert server.count("/rollback-transaction") == 2
    assert not conn.in_transaction
    conn.close()


def _rollback_in_transaction_block(conn):
    with pytest.raises(RuntimeError), conn.transaction():
        conn.execute("UPDATE t SET a = 1")
        raise RuntimeError("the application failed")


def _rollback_in_connection_block(conn):
    with pytest.raises(RuntimeError), conn:
        conn.execute("UPDATE t SET a = 1")
        raise RuntimeError("the application failed")


def _rollback_on_close(conn):
    conn.execute("UPDATE t SET a = 1")
    conn.close()


@pytest.mark.parametrize(
    ("rollback", "port"),
    [
        pytest.param(_rollback_in_transaction_block, 9621, id="transaction-block"),
        pytest.param(_rollback_in_connection_block, 9622, id="connection-block"),
        pytest.param(_rollback_on_close, 9623, id="close"),
    ],
)
def test_a_rollback_that_the_driver_makes_on_its_own_is_not_resent(rollback, port):
    server = FakeServer(rollback=[TIMEOUT])
    conn = connect(server, port)
    rollback(conn)
    assert server.count("/rollback-transaction") == 1
    assert server.timeouts("/rollback-transaction") == [20]
    assert not conn.in_transaction
    conn.close()


# --- The replay classifier ------------------------------------------------------------------------


def test_an_unknown_outcome_is_not_replayable_whatever_its_cause():
    conflict = error_for_code(codes.TRANSACTION_CONFLICT, "transaction conflict")
    unknown = error_for_code(codes.TRANSACTION_FINALIZE_UNRESOLVED, "outcome unknown")
    unknown.__cause__ = conflict
    wrapper = RuntimeError("wrapper")
    wrapper.__cause__ = unknown
    assert not camusdb.is_retryable(unknown)
    assert not camusdb.is_retryable(wrapper)
    assert camusdb.is_retryable(conflict)


# --- asyncio --------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_async_a_commit_waits_20_s_and_a_statement_the_timeout():
    server = FakeServer()
    conn = await connect_async(server, 9630)
    await conn.execute("UPDATE t SET a = 1")
    await conn.commit()
    await conn.close()
    assert server.timeouts("/execute-sql-non-query") == [10]
    assert server.timeouts("/commit-transaction") == [20]


@pytest.mark.anyio
async def test_async_a_commit_whose_answer_never_arrives_is_an_unknown_outcome():
    server = FakeServer(commit=[TIMEOUT])
    conn = await connect_async(server, 9631)
    await conn.execute("UPDATE t SET a = 1")
    with pytest.raises(camusdb.OperationalError) as info:
        await conn.commit()
    check_unknown_outcome(info.value, "COMMIT")
    assert isinstance(info.value.__cause__, AnswerTimeout)
    assert server.count("/commit-transaction") == 2
    await conn.close()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("answers", "calls", "port"),
    [
        pytest.param([TIMEOUT, OK], 2, 9632, id="resend-ok"),
        pytest.param([TIMEOUT, IN_PROGRESS, OK], 3, 9633, id="in-progress-then-ok"),
    ],
)
async def test_async_a_commit_resent_after_a_lost_answer_reports_the_answer(answers, calls, port):
    server = FakeServer(commit=answers)
    conn = await connect_async(server, port)
    await conn.execute("UPDATE t SET a = 1")
    await conn.commit()
    assert conn.commit_timestamp == SAMPLE
    assert server.count("/commit-transaction") == calls
    await conn.close()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("answers", "port"),
    [
        pytest.param([TIMEOUT, UNKNOWN_TRANSACTION], 9634, id="unknown-transaction"),
        pytest.param([CONFLICT], 9635, id="conflict"),
    ],
)
async def test_async_a_later_error_is_an_unknown_outcome_only_after_a_lost_answer(answers, port):
    server = FakeServer(commit=answers)
    conn = await connect_async(server, port)
    await conn.execute("UPDATE t SET a = 1")
    with pytest.raises(camusdb.OperationalError) as info:
        await conn.commit()
    if answers[0] == TIMEOUT:
        check_unknown_outcome(info.value, "COMMIT")
        assert info.value.__cause__.code == codes.INVALID_INPUT
    else:
        assert info.value.code == codes.TRANSACTION_CONFLICT
    assert server.count("/commit-transaction") == len(answers)
    await conn.close()


@pytest.mark.anyio
async def test_async_a_rollback_whose_answer_never_arrives_is_an_unknown_outcome():
    server = FakeServer(rollback=[TIMEOUT])
    conn = await connect_async(server, 9636)
    await conn.execute("UPDATE t SET a = 1")
    with pytest.raises(camusdb.OperationalError) as info:
        await conn.rollback()
    check_unknown_outcome(info.value, "ROLLBACK")
    assert server.count("/rollback-transaction") == 2
    await conn.close()


async def _async_rollback_in_transaction_block(conn):
    with pytest.raises(RuntimeError):
        async with conn.transaction():
            await conn.execute("UPDATE t SET a = 1")
            raise RuntimeError("the application failed")


async def _async_rollback_in_connection_block(conn):
    with pytest.raises(RuntimeError):
        async with conn:
            await conn.execute("UPDATE t SET a = 1")
            raise RuntimeError("the application failed")


async def _async_rollback_on_close(conn):
    await conn.execute("UPDATE t SET a = 1")
    await conn.close()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("rollback", "port"),
    [
        pytest.param(_async_rollback_in_transaction_block, 9637, id="transaction-block"),
        pytest.param(_async_rollback_in_connection_block, 9638, id="connection-block"),
        pytest.param(_async_rollback_on_close, 9639, id="close"),
    ],
)
async def test_async_a_rollback_that_the_driver_makes_on_its_own_is_not_resent(rollback, port):
    server = FakeServer(rollback=[TIMEOUT])
    conn = await connect_async(server, port)
    await rollback(conn)
    assert server.count("/rollback-transaction") == 1
    assert not conn.in_transaction
    await conn.close()


# --- A real server that answers the commit after 12 s ---------------------------------------------


SLOW_SERVER_ANSWERS = {
    "/start-transaction": {"status": "ok", "txnIdPT": 77, "txnIdCounter": 3},
    "/execute-sql-non-query": {"status": "ok", "rows": 1},
    "/commit-transaction": COMMIT_ANSWER,
}


class SlowCommitServer:
    """A CamusDB node on a real socket: it starts a transaction and runs a statement at once, and
    answers the commit only after ``delay`` seconds, as a server that retries a finalize does."""

    def __init__(self, delay: float) -> None:
        self.commits = 0
        lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/commit-transaction":
                    with lock:
                        owner.commits += 1
                    time.sleep(delay)
                body = json.dumps(SLOW_SERVER_ANSWERS.get(self.path, {"status": "ok"})).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass  # the client went away: nothing to answer

            def log_message(self, format, *args):
                pass

        # ThreadingHTTPServer answers on daemon threads, so a commit that still sleeps does not hold
        # up the end of the test.
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self._httpd.server_address[1]}"

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc_info):
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join()


def test_a_commit_that_the_server_answers_after_12_s_returns_the_answer():
    # Default settings: timeout=10. Before the floor, the driver gave up at 10 s with CADB0000.
    with SlowCommitServer(12.0) as server:
        conn = camusdb.connect(endpoint=server.endpoint, database="test")
        try:
            conn.execute("UPDATE t SET a = 1")
            conn.commit()
            assert conn.commit_timestamp == SAMPLE
            assert server.commits == 1
        finally:
            conn.close()


@pytest.mark.anyio
async def test_async_a_commit_that_the_server_answers_after_12_s_returns_the_answer():
    with SlowCommitServer(12.0) as server:
        conn = await camusdb.aio.connect(endpoint=server.endpoint, database="test")
        try:
            await conn.execute("UPDATE t SET a = 1")
            await conn.commit()
            assert conn.commit_timestamp == SAMPLE
            assert server.commits == 1
        finally:
            await conn.close()
