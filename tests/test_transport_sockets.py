"""Transport failures on real sockets: the errors that httpx raises, not mocked ones.

A refused connection is ``CADB0001``: the request was not sent, so it is safe to send again. A
connection that the server reset or closed after it read the request is ``CADB0000``, because the
server can already have executed the request. Each case uses its own loopback port, because
connections to the same endpoints share one pool.
"""

import socket
import struct
import threading

import pytest

import camusdb
from camusdb import codes
from camusdb._endpoints import EndpointPool


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class LosingServer:
    """Reads each whole request and ends the connection with no response: RST or FIN."""

    def __init__(self, reset: bool):
        self.reset = reset
        self.request_lines: list[str] = []
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen()
        self._listener.settimeout(0.2)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self._listener.getsockname()[1]}"

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with conn:
                self.request_lines.append(self._read_request(conn))
                if self.reset:
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))

    @staticmethod
    def _read_request(conn: socket.socket) -> str:
        conn.settimeout(5)
        received = b""
        while b"\r\n\r\n" not in received:
            chunk = conn.recv(4096)
            if not chunk:
                return received.decode("latin-1").split("\r\n", 1)[0]
            received += chunk
        head, _, body = received.partition(b"\r\n\r\n")
        length = 0
        for line in head.decode("latin-1").split("\r\n")[1:]:
            name, _, value = line.partition(":")
            if name.strip().lower() == "content-length":
                length = int(value.strip())
        while len(body) < length:
            chunk = conn.recv(4096)
            if not chunk:
                break
            body += chunk
        return head.decode("latin-1").split("\r\n", 1)[0]

    def close(self) -> None:
        self._stop.set()
        self._listener.close()
        self._thread.join(timeout=5)


@pytest.fixture(params=[True, False], ids=["reset", "close"])
def losing_server(request):
    server = LosingServer(reset=request.param)
    yield server
    server.close()


def _check(exc, code, endpoint):
    assert isinstance(exc, camusdb.OperationalError)
    assert exc.code == code
    assert EndpointPool.for_endpoints((endpoint,)).is_quarantined(endpoint)


def test_a_refused_connection_is_endpoint_unreachable():
    endpoint = f"http://127.0.0.1:{_free_port()}"
    with (
        camusdb.connect(endpoint=endpoint, database="test", autocommit=True) as conn,
        pytest.raises(camusdb.OperationalError) as info,
    ):
        conn.execute("SELECT 1")
    _check(info.value, codes.ENDPOINT_UNREACHABLE, endpoint)


def test_a_connection_lost_after_the_request_was_sent_is_unknown(losing_server):
    endpoint = losing_server.endpoint
    with (
        camusdb.connect(endpoint=endpoint, database="test", autocommit=True) as conn,
        pytest.raises(camusdb.OperationalError) as info,
    ):
        conn.execute("SELECT 1")
    _check(info.value, codes.UNKNOWN, endpoint)
    assert any("/execute-sql-query" in line for line in losing_server.request_lines)


@pytest.mark.anyio
async def test_async_a_refused_connection_is_endpoint_unreachable():
    import camusdb.aio

    endpoint = f"http://127.0.0.1:{_free_port()}"
    conn = await camusdb.aio.connect(endpoint=endpoint, database="test", autocommit=True)
    try:
        with pytest.raises(camusdb.OperationalError) as info:
            await conn.execute("SELECT 1")
        _check(info.value, codes.ENDPOINT_UNREACHABLE, endpoint)
    finally:
        await conn.close()


@pytest.mark.anyio
async def test_async_a_connection_lost_after_the_request_was_sent_is_unknown(losing_server):
    import camusdb.aio

    endpoint = losing_server.endpoint
    conn = await camusdb.aio.connect(endpoint=endpoint, database="test", autocommit=True)
    try:
        with pytest.raises(camusdb.OperationalError) as info:
            await conn.execute("SELECT 1")
        _check(info.value, codes.UNKNOWN, endpoint)
        assert any("/execute-sql-query" in line for line in losing_server.request_lines)
    finally:
        await conn.close()
