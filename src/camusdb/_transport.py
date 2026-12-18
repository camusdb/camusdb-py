"""The sync HTTP transport."""

from __future__ import annotations

import importlib.util
import threading
import time
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx

from . import _protocol as proto
from . import codes
from ._auth import AuthState, Token, busy_login_retry_delay, is_rate_limit_refusal
from ._config import Config
from ._endpoints import EndpointPool
from .errors import Error, InterfaceError, OperationalError

USER_AGENT = "camusdb-python"


def client_options(config: Config) -> dict[str, Any]:
    if config.http2 and importlib.util.find_spec("h2") is None:
        raise InterfaceError("HTTP/2 needs the h2 package: pip install 'camusdb-py[http2]'")
    return {
        "http2": config.http2,
        "timeout": config.timeout,
        "headers": {"User-Agent": USER_AGENT, "Accept": "application/json"},
        # Credentials must not follow a redirect to another host.
        "follow_redirects": False,
    }


def translate_transport_error(pool: EndpointPool, endpoint: str, exc: httpx.HTTPError) -> Error:
    """Map an httpx failure to a driver error, and pause an endpoint that did not answer.

    Only a failed connect is ``CADB0001``: the request was not sent, so it is safe to send again.
    Every other failure is ``CADB0000``, because the server can already have executed the request.
    The .NET driver from 0.21.4 and the TypeScript driver from 0.18.1 use the two codes in the same
    way. Their earlier versions give ``CADB0000`` over REST for a refused connection too. A timeout
    after the request was sent is a :class:`~camusdb._protocol.AnswerTimeout`, so that a COMMIT or a
    ROLLBACK can tell it from an answer of the server.
    """
    if isinstance(exc, httpx.TimeoutException) and not isinstance(exc, httpx.ConnectTimeout):
        # The server may still be working on the request, so the endpoint is not marked.
        return proto.answer_timeout(endpoint)
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        pool.mark_unreachable(endpoint)
        return proto.unreachable(endpoint, exc)
    if isinstance(exc, httpx.TransportError):
        # A reset or a broken response after the request was sent, or part of it.
        pool.mark_unreachable(endpoint)
        return proto.connection_lost(endpoint, exc)
    return OperationalError(proto.sanitize(exc), codes.UNKNOWN)


class Transport:
    """Sends REST requests for one connection.

    Each method is one attempt, except for one replay after the server rejects a token that the
    driver can renew. A rejected request never reached execution, so the replay is safe.
    """

    def __init__(self, config: Config) -> None:
        self.pool = EndpointPool.for_endpoints(config.endpoints)
        self.auth = AuthState(config)
        self._client = httpx.Client(**client_options(config))
        self._closed = False
        # The token store calls the renewal timer back through this weak reference.
        self._ref = weakref.ref(self)

    def close(self) -> None:
        self._closed = True
        self._client.close()

    def next_endpoint(self) -> str:
        return self.pool.next()

    # --- Requests ---------------------------------------------------------------------------------

    def post(
        self,
        path: str,
        body: Any,
        *,
        endpoint: str | None = None,
        fallback: str = "request failed",
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return self._call("POST", path, body, endpoint=endpoint, fallback=fallback, timeout=timeout)

    def get(
        self,
        path: str,
        *,
        endpoint: str | None = None,
        fallback: str = "request failed",
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return self._call("GET", path, None, endpoint=endpoint, fallback=fallback, timeout=timeout)

    def _call(
        self,
        method: str,
        path: str,
        body: Any,
        *,
        endpoint: str | None,
        fallback: str,
        timeout: float | None,
    ) -> dict[str, Any]:
        target = endpoint or self.pool.next()
        for attempt in (0, 1):
            token = self._token(target)
            response = self._send(method, target, path, body, token, timeout)
            try:
                return proto.parse_response(
                    response.status_code, response.content, fallback, response.headers
                )
            except Error as exc:
                if attempt == 0 and self._renewable(exc, token):
                    self.auth.discard(token)
                    continue
                raise
        raise AssertionError("unreachable")

    @contextmanager
    def stream_lines(self, path: str, body: Any, *, endpoint: str) -> Iterator[Iterator[bytes]]:
        """Post ``body`` and give the non-empty lines of the response as they arrive."""
        for attempt in (0, 1):
            token = self._token(endpoint)
            headers = {"Accept": proto.NDJSON, **_bearer(token)}
            try:
                with self._client.stream(
                    "POST", endpoint + path, json=body, headers=headers
                ) as response:
                    if response.status_code >= 400:
                        content = response.read()
                        try:
                            proto.parse_response(
                                response.status_code,
                                content,
                                "streaming query failed",
                                response.headers,
                            )
                        except Error as exc:
                            if attempt == 0 and self._renewable(exc, token):
                                self.auth.discard(token)
                                continue
                            raise
                    yield _lines(response.iter_bytes())
                    return
            except httpx.HTTPError as exc:
                raise translate_transport_error(self.pool, endpoint, exc) from exc

    def _send(
        self,
        method: str,
        endpoint: str,
        path: str,
        body: Any,
        token: str | None,
        timeout: float | None,
    ) -> httpx.Response:
        try:
            return self._client.request(
                method,
                endpoint + path,
                json=body,
                headers=_bearer(token),
                timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT,
            )
        except httpx.HTTPError as exc:
            raise translate_transport_error(self.pool, endpoint, exc) from exc

    # --- Authentication ---------------------------------------------------------------------------

    def _renewable(self, exc: Error, token: str | None) -> bool:
        return (
            exc.code == codes.AUTHENTICATION_FAILED
            and token is not None
            and self.auth.can_login
            and self.auth.access_token is None
        )

    def _token(self, endpoint: str) -> str | None:
        auth = self.auth
        if auth.access_token is not None:
            return auth.access_token
        if not auth.can_login:
            return None
        cached = auth.cached()
        if cached is not None and cached.usable:
            auth.mark_used(self._ref)
            if not cached.fresh:
                self._start_renewal(cached)
            return cached.value
        # While a login refusal of the rate limit is held, a statement that needs a token fails at
        # once and sends no login.
        auth.check_refusal()
        with auth.login_lock():
            # Another thread may have logged in while this one waited.
            cached = auth.cached()
            if cached is not None and cached.usable:
                auth.mark_used(self._ref)
                return cached.value
            # The login that this thread waited for can have been refused by the rate limit.
            auth.check_refusal()
            return self.login(auth.user or "", auth.password, endpoint=endpoint)

    def renew_on_timer(self, key: tuple[object, ...], stale: Token) -> None:
        """Replace ``stale`` for the renewal timer of the token store. It runs in the timer thread."""
        if self._closed or self.auth.key != key:
            return
        claimed = self.auth.begin_renewal()
        if claimed is not None:
            self._renew(claimed, stale)

    def _start_renewal(self, stale: Token) -> None:
        """Start one login in a background thread to replace ``stale``, which is still sent."""
        key = self.auth.begin_renewal()
        if key is None:
            return
        thread = threading.Thread(
            target=self._renew, args=(key, stale), name="camusdb-token-renewal", daemon=True
        )
        try:
            thread.start()
        except BaseException:
            self.auth.end_renewal(key, failed=True)
            raise

    def _renew(self, key: tuple[object, ...], stale: Token) -> None:
        failed = False
        retry_after: float | None = None
        try:
            auth = self.auth
            with auth.login_lock():
                # A login, a logout or a rejected token while this thread waited already decided
                # what the next token is.
                current = auth.cached()
                if current is None or current.value != stale.value or not auth.can_login:
                    return
                # No statement waits for this login, so the new token is not marked as used.
                self._login(auth.user or "", auth.password)
        except Exception as exc:
            # The old token is still valid, so nothing failed yet: statements continue to send it, and
            # the timer or a later statement tries again after the retry delay, or after the retry
            # time of the rate limit. If the token expires first, the next statement logs in itself
            # and gets the error.
            failed = True
            retry_after = exc.retry_after if isinstance(exc, Error) else None
        finally:
            self.auth.end_renewal(key, failed, retry_after)

    def login(self, user: str, password: str, *, endpoint: str | None = None) -> str:
        """Log in for a caller that uses the token: a statement or :meth:`Connection.login`."""
        value = self._login(user, password, endpoint=endpoint)
        self.auth.mark_used(self._ref)
        return value

    def _login(self, user: str, password: str, *, endpoint: str | None = None) -> str:
        key = self.auth.key
        target = endpoint or self.pool.next()
        attempt = 0
        while True:
            issued = time.monotonic()
            response = self._send(
                "POST", target, proto.LOGIN, {"user": user, "password": password}, None, None
            )
            try:
                body = proto.parse_response(
                    response.status_code,
                    response.content,
                    "authentication failed",
                    response.headers,
                )
                break
            except Error as exc:
                if is_rate_limit_refusal(exc):
                    # A login sent before the retry time is refused again.
                    self.auth.hold_refusal(key, exc)
                    raise
                delay = busy_login_retry_delay(exc, attempt)
                if delay is None:
                    raise
                attempt += 1
                time.sleep(delay)
        value, expires_in = proto.parse_login(body)
        self.auth.store(value, expires_in, issued)
        return value

    def logout(self) -> None:
        token = self.auth.current_token
        if token is None:
            return
        target = self.pool.next()
        try:
            response = self._send("POST", target, proto.LOGOUT, None, token, None)
            proto.parse_response(
                response.status_code, response.content, "logout failed", response.headers
            )
        finally:
            self.auth.discard(token)


def _bearer(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


class LineSplitter:
    """Splits a byte stream into its non-empty lines, in time linear in the stream length.

    Lines are split on the newline byte only. A JSON text has no raw newline, so this is exact, and it
    is faster than a text decode of each chunk. The buffer holds only the part of the last line that is not
    complete, and each byte is copied a fixed number of times, also when a line is very long.
    """

    def __init__(self) -> None:
        self._pending = bytearray()

    def feed(self, chunk: bytes) -> list[bytes]:
        """The lines that ``chunk`` completes."""
        # The pending bytes hold no newline, so the search starts in the new chunk.
        start = len(self._pending)
        self._pending += chunk
        cut = self._pending.find(b"\n", start)
        if cut < 0:
            return []
        cut = self._pending.rfind(b"\n")
        complete = bytes(self._pending[:cut])
        del self._pending[: cut + 1]
        return [line for line in (part.strip() for part in complete.split(b"\n")) if line]

    def finish(self) -> list[bytes]:
        """The last line, when the stream did not end with a newline."""
        line = bytes(self._pending).strip()
        self._pending.clear()
        return [line] if line else []


def _lines(chunks: Iterator[bytes]) -> Iterator[bytes]:
    splitter = LineSplitter()
    for chunk in chunks:
        yield from splitter.feed(chunk)
    yield from splitter.finish()
