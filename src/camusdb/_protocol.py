"""The REST protocol, without I/O: request bodies, response checks and result decoding.

The sync and the async transports send what this module builds and give back to it what they
receive, so both speak exactly the same protocol.
"""

from __future__ import annotations

import functools
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, ParamSpec, TypeVar

from . import codes
from ._codec import Column, WireValue, decode_row, read_schema
from .errors import Error, InterfaceError, OperationalError, ProgrammingError, error_for_code
from .types import ColumnDescription, ColumnType, IsolationLevel, Locking

NDJSON = "application/x-ndjson"

_P = ParamSpec("_P")
_R = TypeVar("_R")

# What a decoder raises for a response that is valid JSON but not valid wire data: a cell of the wrong
# JSON type (TypeError), text that does not convert (ValueError, decimal.InvalidOperation), a number
# out of range (OverflowError), a missing field (KeyError) or a document nested too deep
# (RecursionError).
_MALFORMED = (TypeError, ValueError, ArithmeticError, LookupError, RecursionError)


def malformed_response(what: str, exc: BaseException) -> InterfaceError:
    return InterfaceError(
        f"{what}: the server sent a malformed response ({type(exc).__name__}: {sanitize(exc)})"
    )


def decoder(what: str) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]:
    """Make a response decoder raise :class:`InterfaceError` for a malformed response.

    Every exception the driver raises is an :class:`Error`, and a response from a server of another
    version, from a proxy or from a hostile endpoint must not break that rule.
    """

    def wrap(func: Callable[_P, _R]) -> Callable[_P, _R]:
        @functools.wraps(func)
        def checked(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            try:
                return func(*args, **kwargs)
            except _MALFORMED as exc:
                raise malformed_response(what, exc) from exc

        return checked

    return wrap


# Routes.
START_TRANSACTION = "/start-transaction"
COMMIT_TRANSACTION = "/commit-transaction"
ROLLBACK_TRANSACTION = "/rollback-transaction"
EXECUTE_QUERY = "/execute-sql-query"
EXECUTE_QUERY_STREAM = "/execute-sql-query-stream"
EXECUTE_NON_QUERY = "/execute-sql-non-query"
EXECUTE_DDL = "/execute-sql-ddl"
INSERT = "/insert"
PING = "/ping"
LOGIN = "/login"
LOGOUT = "/logout"
CREATE_DATABASE = "/create-db"
DROP_DATABASE = "/drop-db"


@dataclass(frozen=True)
class TransactionHandle:
    """A transaction the server began. It stays on the endpoint that began it."""

    pt: int
    counter: int
    endpoint: str

    @property
    def id(self) -> str:
        return f"{self.pt}:{self.counter}"


@dataclass(frozen=True, order=True)
class HlcTimestamp:
    """A hybrid logical clock (HLC) timestamp of the server: :attr:`Connection.commit_timestamp`.

    It is a wall-clock time plus a logical counter, with which the server orders events. Values compare
    by ``l``, then ``c``, then ``n``, as they do in the server. ``str()`` gives the server's log format.
    """

    # The order of the fields is the order of the comparison.
    l: int  # noqa: E741
    """The wall-clock time, in milliseconds since the Unix epoch."""
    c: int
    """The logical counter."""
    n: int
    """The id of the node whose clock made the value. It breaks a tie between two nodes."""

    def __str__(self) -> str:
        return f"HLC({self.n}:{self.l}:{self.c})"


@dataclass(frozen=True)
class TransactionOptions:
    isolation_level: IsolationLevel | None = None
    read_only: bool | None = None
    locking: Locking | None = None

    def wire(self) -> dict[str, str]:
        fields: dict[str, str] = {}
        if self.isolation_level is not None:
            fields["isolationLevel"] = self.isolation_level.value
        if self.read_only is not None:
            fields["transactionMode"] = "ReadOnly" if self.read_only else "ReadWrite"
        if self.locking is not None:
            fields["locking"] = self.locking.value
        return fields


@dataclass(frozen=True)
class Branch:
    """One row of :meth:`Connection.show_branches` or :meth:`Connection.show_ancestors`."""

    database: str | None
    id: str | None
    depth: int
    parent: str | None
    fork_timestamp: str | None


@dataclass
class Result:
    """A decoded statement result. ``schema`` is None when the statement returns no rows."""

    schema: list[Column] | None
    rows: list[tuple[Any, ...]]
    rowcount: int
    # The warning that the server sent with the statement, which succeeded, or None.
    warning: str | None = None


# --- Request bodies -------------------------------------------------------------------------------


def start_transaction_body(database: str, options: TransactionOptions) -> dict[str, Any]:
    return {"databaseName": database, **options.wire()}


def finalize_body(database: str, txn: TransactionHandle) -> dict[str, Any]:
    return {"databaseName": database, "txnIdPT": txn.pt, "txnIdCounter": txn.counter}


def sql_body(
    database: str,
    sql: str,
    parameters: Mapping[str, WireValue] | None,
    txn: TransactionHandle | None,
    autocommit: TransactionOptions | None,
    *,
    jsonb_as_text: bool = False,
) -> dict[str, Any]:
    """The body of the query, non-query and DDL routes.

    In a transaction the body names it. Outside one, ``autocommit`` sets the options of the short
    transaction the server begins for the statement.

    ``jsonb_as_text`` asks the server to send each JSONB cell as a JSON string that holds the
    document text. In the default form, a JSON null document and SQL NULL are the same token. A
    server older than the field ignores it and marks no column, so the decoder still reads the cells
    correctly.
    """
    body: dict[str, Any] = {"databaseName": database, "sql": sql}
    if parameters:
        body["parameters"] = parameters
    if jsonb_as_text:
        body["jsonbAsText"] = True
    if txn is not None:
        body["txnIdPT"] = txn.pt
        body["txnIdCounter"] = txn.counter
    elif autocommit is not None:
        body.update(autocommit.wire())
    return body


def insert_body(
    database: str, table: str, values: Mapping[str, WireValue], txn: TransactionHandle | None
) -> dict[str, Any]:
    body: dict[str, Any] = {"databaseName": database, "tableName": table, "values": values}
    if txn is not None:
        body["txnIdPT"] = txn.pt
        body["txnIdCounter"] = txn.counter
    return body


# --- Responses ------------------------------------------------------------------------------------


def parse_response(
    status_code: int,
    content: bytes,
    fallback: str = "request failed",
    headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Decode a JSON response, and raise the server's error if the response is a failure.

    The ``Retry-After`` header of a failure becomes :attr:`Error.retry_after`.
    """
    try:
        body = json.loads(content) if content else None
    except (ValueError, RecursionError):
        body = None

    if isinstance(body, dict):
        if status_code >= 400 or body.get("status") == "failed":
            raise error_for_code(
                body.get("code"),
                sanitize(body.get("message")) or fallback,
                retry_after=retry_after_seconds(headers),
            )
        return body

    if status_code >= 400:
        text = sanitize(content.decode("utf-8", "replace")) or fallback
        raise error_for_code(codes.UNKNOWN, f"HTTP {status_code}: {text}")
    raise InterfaceError(f"{fallback}: the server sent no JSON object")


# The longest Retry-After value that the driver reads: about 31 years. A longer value is not a
# real wait, and the hold of a login refusal is capped at 2 minutes anyway.
_MAX_RETRY_AFTER_DIGITS = 9


def retry_after_seconds(headers: Mapping[str, str] | None) -> float | None:
    """The HTTP ``Retry-After`` header in its seconds form, or None.

    The server sends it, in whole seconds, on a login that its rate limit refused. The date form, and
    any value that is not a positive whole number, give None.
    """
    if headers is None:
        return None
    value = headers.get("retry-after")
    if value is None:
        return None
    value = value.strip()
    if not value.isascii() or not value.isdigit() or len(value) > _MAX_RETRY_AFTER_DIGITS:
        return None
    seconds = int(value)
    return float(seconds) if seconds > 0 else None


def expect_ok(body: Mapping[str, Any], fallback: str) -> None:
    if body.get("status") != "ok":
        raise error_for_code(body.get("code"), sanitize(body.get("message")) or fallback)


@decoder("start transaction")
def parse_start_transaction(body: Mapping[str, Any], endpoint: str) -> TransactionHandle:
    expect_ok(body, "start transaction failed")
    return TransactionHandle(int(body["txnIdPT"]), int(body.get("txnIdCounter") or 0), endpoint)


def parse_commit_timestamp(body: Mapping[str, Any]) -> HlcTimestamp | None:
    """The commit timestamp in the answer of a commit, or None when the answer has none.

    The server sends null for a transaction that wrote nothing, and an older server sends no field.
    The commit is done when this runs, so a malformed value is None too: an error here would tell the
    caller that the commit failed.
    """
    raw = body.get("commitTimestamp")
    if not isinstance(raw, dict):
        return None
    parts = [raw.get(name) for name in ("l", "c", "n")]
    # A JSON true or false is an int in Python.
    values = [part for part in parts if isinstance(part, int) and not isinstance(part, bool)]
    if len(values) != len(parts):
        return None
    # The server uses all zeros for "no timestamp".
    return HlcTimestamp(*values) if any(values) else None


@decoder("query")
def parse_query(body: Mapping[str, Any]) -> Result:
    schema = read_schema(body.get("columns"))
    rows_raw = body.get("rows")
    rows = (
        [decode_row(schema, row) for row in rows_raw]
        if isinstance(rows_raw, list) and schema
        else []
    )
    return Result(schema, rows, len(rows))


@decoder("statement")
def parse_non_query(body: Mapping[str, Any]) -> Result:
    """A write's row count, its warning, and the rows of its RETURNING list when it has one."""
    rowcount = parse_rowcount(body)
    warning = parse_warning(body)
    if isinstance(body.get("columns"), list):
        schema = read_schema(body["columns"])
        raw = body.get("returningRows")
        rows = [decode_row(schema, row) for row in raw] if isinstance(raw, list) else []
        return Result(schema, rows, rowcount, warning)
    return Result(None, [], rowcount, warning)


@decoder("DDL statement")
def parse_ddl(body: Mapping[str, Any]) -> Result:
    """A schema change: the rows that it wrote, and its warning.

    ``CREATE TABLE ... AS SELECT`` reports the rows that it copied, and every other DDL statement
    reports 0. A server older than the count sends no ``rows`` field. The count is then not known,
    and it is -1, as PEP 249 says.
    """
    expect_ok(body, "DDL statement failed")
    raw = body.get("rows")
    rowcount = -1 if raw is None else int(raw)
    return Result(None, [], rowcount, parse_warning(body))


@decoder("statement")
def parse_rowcount(body: Mapping[str, Any]) -> int:
    """The ``rows`` count of a write. A missing count is 0."""
    return int(body.get("rows") or 0)


def parse_warning(body: Mapping[str, Any]) -> str | None:
    """The warning that the server sent with a statement that succeeded, or None.

    Today the server sends one with a time-travel copy that copies no rows, such as
    ``INSERT ... SELECT ... AS OF SYSTEM TIME``: the history at that snapshot can be reclaimed
    already. An empty string is no warning. The statement succeeded, so a warning that is not a string
    is ignored, not an error.
    """
    raw = body.get("warning")
    if not isinstance(raw, str):
        return None
    return sanitize(raw) or None


@decoder("login")
def parse_login(body: Mapping[str, Any]) -> tuple[str, float | None]:
    """The token and its remaining lifetime in seconds, if the server reported one."""
    token = body.get("token")
    if body.get("status") != "ok" or not token:
        raise error_for_code(
            body.get("code") or codes.AUTHENTICATION_FAILED,
            sanitize(body.get("message")) or "authentication failed",
        )
    expires_in = body.get("expiresInSeconds")
    if isinstance(expires_in, (int, float)) and expires_in > 0:
        return str(token), float(expires_in)
    expires_at = body.get("expiresAtUnixMs")
    if isinstance(expires_at, (int, float)):
        remaining = expires_at / 1000.0 - time.time()
        if remaining > 0:
            return str(token), remaining
    return str(token), None


def quote_identifier(name: str) -> str:
    """Delimit a database name for SQL text.

    The server trims the backticks and does not decode a doubled one, so a name that holds a
    backtick cannot be written safely, and it is refused.
    """
    if not name or "`" in name:
        raise ProgrammingError(f"{name!r} cannot be used as a database name", codes.INVALID_INPUT)
    return f"`{name}`"


def database_name_only(name: str, statement: str) -> str:
    """Return ``name`` when it names a database. Raise for a schema edition, such as ``shop@v2``.

    A request selects a schema edition with ``database@edition``, so a connection can hold that form.
    A database name cannot hold ``@``. The server refuses such a name too, but its error does not
    name the cause. The name is not cut at the ``@``: a drop removes the database with all its
    editions, so the caller must name the database.
    """
    separator = name.find("@")
    if separator < 0:
        return name
    raise ProgrammingError(
        f"{statement} takes the name of a database, and '{name}' names a schema edition; "
        f"use the database name '{name[:separator]}'",
        codes.INVALID_INPUT,
    )


def create_branch_sql(name: str, source: str, if_not_exists: bool) -> str:
    condition = "IF NOT EXISTS " if if_not_exists else ""
    return f"CREATE DATABASE {condition}{quote_identifier(name)} BRANCH FROM {quote_identifier(source)}"


def show_branches_sql(name: str) -> str:
    return f"SHOW BRANCHES FROM {quote_identifier(name)}"


def show_ancestors_sql(name: str) -> str:
    return f"SHOW ANCESTORS FROM {quote_identifier(name)}"


@decoder("branches")
def branches_from(result: Result) -> list[Branch]:
    """The rows of SHOW BRANCHES or SHOW ANCESTORS. An ancestor row has no parent column."""
    names = [column.name for column in result.schema or []]
    branches = []
    for values in result.rows:
        row = dict(zip(names, values, strict=False))
        branches.append(
            Branch(
                database=row.get("database"),
                id=row.get("id"),
                depth=int(row.get("depth") or 0),
                parent=row.get("parent"),
                fork_timestamp=row.get("fork_timestamp"),
            )
        )
    return branches


class StreamDecoder:
    """Decodes the NDJSON stream of the streaming query route, one line at a time.

    The first line is a header object with the schema. Each later line is a positional row array,
    and the last line is a trailer object. A trailer with ``"status": "failed"`` is an error that
    surfaced after rows began to arrive.
    """

    def __init__(self) -> None:
        self.schema: list[Column] | None = None
        self.finished = False

    @decoder("streaming query")
    def header(self, line: bytes) -> list[Column]:
        meta = json.loads(line)
        if not isinstance(meta, dict):
            raise InterfaceError("the streaming response did not start with a schema header")
        self._raise_if_failed(meta)
        self.schema = read_schema(meta.get("columns"))
        return self.schema

    @decoder("streaming query")
    def row(self, line: bytes) -> tuple[Any, ...] | None:
        """The decoded row, or None for the trailer."""
        value = json.loads(line)
        if isinstance(value, list):
            assert self.schema is not None
            return decode_row(self.schema, value)
        self.finished = True
        if isinstance(value, dict):
            self._raise_if_failed(value)
        return None

    @staticmethod
    def _raise_if_failed(meta: Mapping[str, Any]) -> None:
        if meta.get("status") == "failed":
            raise error_for_code(meta.get("code"), sanitize(meta.get("message")))


# The type_name of a column that the server marked as intervals. The .NET driver gives "Interval"
# from GetDataTypeName. This driver writes the names of ColumnType in capitals.
INTERVAL_TYPE_NAME = "INTERVAL"


def description(schema: list[Column] | None) -> tuple[ColumnDescription, ...] | None:
    """The PEP 249 ``description`` of a result: name, type_code and five unknown fields.

    Each entry also has ``type_name``, which is ``"INTERVAL"`` for a column that the server marked as
    intervals. See :class:`camusdb.ColumnDescription`.
    """
    if schema is None:
        return None
    return tuple(
        ColumnDescription(
            column.name,
            ColumnType(column.type),
            INTERVAL_TYPE_NAME if column.interval_as_text else None,
        )
        for column in schema
    )


# --- Error text -----------------------------------------------------------------------------------

_MAX_ERROR_LENGTH = 2048
_SECRET_PREFIXES = (
    "bearer ",
    "basic ",
    "password=",
    'password":',
    "pwd=",
    "accesstoken=",
    'token":',
)
_VALUE_ENDS = frozenset(" \"',;})\n\r")


def sanitize(text: Any) -> str:
    """Make server text safe to log: mask secrets, drop control characters, limit the length."""
    if not text:
        return ""
    text = str(text)
    out: list[str] = []
    length = 0
    i, n = 0, len(text)
    lower = text.lower()
    while i < n and length < _MAX_ERROR_LENGTH:
        prefix = next((p for p in _SECRET_PREFIXES if lower.startswith(p, i)), None)
        if prefix is not None:
            out.append(text[i : i + len(prefix)] + "***")
            length += len(prefix) + 3
            i += len(prefix)
            while i < n and text[i] in " \"'":
                i += 1
            while i < n and text[i] not in _VALUE_ENDS:
                i += 1
            continue
        c = text[i]
        # A newline lets the sender forge a second log entry; other control characters can rewrite
        # a terminal. Both become a space.
        out.append(" " if (c < " " or c == "\x7f") else c)
        length += 1
        i += 1
    if i < n:
        out.append("…")
    return "".join(out)


def unreachable(endpoint: str, cause: BaseException) -> Error:
    """The driver could not connect to ``endpoint``, so the request was not sent."""
    return error_for_code(
        codes.ENDPOINT_UNREACHABLE, f"{endpoint} is unreachable: {sanitize(cause)}"
    )


def connection_lost(endpoint: str, cause: BaseException) -> Error:
    """The connection to ``endpoint`` failed after the request was sent: its outcome is unknown."""
    return OperationalError(
        f"the connection to {endpoint} failed during the request, so its outcome is unknown: "
        f"{sanitize(cause)}",
        codes.UNKNOWN,
    )


class AnswerTimeout(OperationalError):
    """A request that was sent and got no answer within its timeout.

    It is an :class:`OperationalError` with the code ``CADB0000``, as is every request that was lost
    after it was sent. A COMMIT or a ROLLBACK uses the class to tell a lost answer from an answer of
    the server: the server can still finalize the transaction after the driver stopped waiting.
    """


def answer_timeout(endpoint: str) -> AnswerTimeout:
    """The request to ``endpoint`` was sent and timed out: its outcome is unknown."""
    return AnswerTimeout(f"the request to {endpoint} timed out", codes.UNKNOWN)
