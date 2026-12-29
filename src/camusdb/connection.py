"""The sync PEP 249 connection and cursor."""

from __future__ import annotations

import builtins
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from types import TracebackType
from typing import Any, TypeVar

from . import _admin, codes
from . import _protocol as proto
from ._admin import BackupGcResult, BackupInfo, NodeStats
from ._base import (
    MAX_FINALIZE_ATTEMPTS,
    ConnectionState,
    CursorState,
    FinalizeRetry,
    Plan,
    StreamPlan,
    Target,
    finalize_delay,
    retry_delay,
)
from ._codec import encode_row
from ._config import Config, build_config
from ._protocol import Branch, HlcTimestamp
from ._transport import Transport
from .errors import DatabaseError, Error, InterfaceError, InternalError, ProgrammingError
from .retry import is_retryable
from .rows import RowFactory
from .types import ColumnDescription, IsolationLevel, Locking

__all__ = ["Backups", "Connection", "Cursor", "connect", "run_transaction"]

T = TypeVar("T")


def connect(
    dsn: str | None = None,
    *,
    endpoint: str | Sequence[str] | None = None,
    database: str | None = None,
    user: str | None = None,
    password: str | None = None,
    access_token: str | None = None,
    timeout: float | None = None,
    autocommit: bool | None = None,
    isolation_level: IsolationLevel | str | None = None,
    read_only: bool | None = None,
    locking: Locking | str | None = None,
    http2: bool | None = None,
    token_lifetime: float | None = None,
    allow_insecure_credentials: bool | None = None,
    backup_endpoint: str | None = None,
    backup_timeout: float | None = None,
    routing_mode: str | None = None,
    routing_nodes: Mapping[str, str] | str | None = None,
    routing_max_hint_age_ms: float | None = None,
    row_factory: RowFactory | None = None,
) -> Connection:
    """Open a connection to CamusDB.

    ``dsn`` is an optional CamusDB connection string, such as
    ``"Endpoint=http://localhost:5095;Database=test"``. A keyword argument wins over the same key in
    the string. ``endpoint`` can name several nodes, as a list or comma-separated. The driver learns
    which node leads the data of a statement, and sends the statement, or the transaction that it
    begins, to that node. Until then, and with ``routing_mode="off"``, it uses the nodes in rotation.
    See docs/routing.md.

    No network request is made here: the first statement makes the first request.
    """
    config = build_config(
        dsn,
        {
            "endpoint": endpoint,
            "database": database,
            "user": user,
            "password": password,
            "access_token": access_token,
            "timeout": timeout,
            "autocommit": autocommit,
            "isolation_level": isolation_level,
            "read_only": read_only,
            "locking": locking,
            "http2": http2,
            "token_lifetime": token_lifetime,
            "allow_insecure_credentials": allow_insecure_credentials,
            "backup_endpoint": backup_endpoint,
            "backup_timeout": backup_timeout,
            "routing_mode": routing_mode,
            "routing_nodes": routing_nodes,
            "routing_max_hint_age_ms": routing_max_hint_age_ms,
        },
    )
    return Connection(config, row_factory=row_factory)


class Connection:
    """A connection to one CamusDB deployment and database.

    By default the connection follows PEP 249: the first statement begins a transaction, and
    :meth:`commit` or :meth:`rollback` ends it. Set ``autocommit = True`` to run each statement in its
    own short transaction, and use :meth:`transaction` for an explicit block.

    Use the connection as a context manager to commit on success, roll back on an error, and close::

        with camusdb.connect("Endpoint=http://localhost:5095;Database=test") as conn:
            conn.execute("INSERT INTO robots (id, name) VALUES (GEN_ID(), @name)", {"name": "T-800"})
    """

    def __init__(self, config: Config, *, row_factory: RowFactory | None = None) -> None:
        self._state = ConnectionState(config, row_factory)
        self._transport = Transport(config)
        self._backups: Backups | None = None

    # --- PEP 249 ----------------------------------------------------------------------------------

    def cursor(self, *, row_factory: RowFactory | None = None) -> Cursor:
        self._state.check_open()
        return Cursor(self, row_factory=row_factory or self._state.row_factory)

    def commit(self) -> None:
        """Commit the current transaction. With no transaction, do nothing.

        The commit waits at least 20 seconds for its answer. When its outcome stays unknown, this
        raises OperationalError with the code ``CADB0509``: the transaction can have committed, so
        do not run it again from its start.
        """
        state = self._state
        state.check_open()
        if state.txn_failed:
            state.end_transaction()
            raise InternalError(
                "the transaction failed and the server rolled it back: nothing was committed",
                codes.UNKNOWN,
            )
        txn = state.txn
        if txn is None:
            # A transaction() block that ran no statement can have sent no BEGIN.
            state.end_transaction()
            return
        try:
            body = self._finalize(proto.COMMIT_TRANSACTION, txn)
            state.commit_timestamp = proto.parse_commit_timestamp(body)
        finally:
            state.end_transaction()

    def rollback(self) -> None:
        """Roll back the current transaction. With no transaction, do nothing."""
        self._rollback(resend_lost_answer=True)

    def _rollback(self, *, resend_lost_answer: bool) -> None:
        # A rollback that the driver makes on its own, after an error in a `with` block, sends no
        # second ROLLBACK after a lost answer. See FinalizeRetry.
        state = self._state
        state.check_open()
        txn = state.txn
        if txn is None:
            state.end_transaction()
            return
        failed = state.txn_failed
        try:
            self._finalize(proto.ROLLBACK_TRANSACTION, txn, resend_lost_answer=resend_lost_answer)
        except Error:
            # The server discarded a failed transaction already; there is nothing left to undo.
            if not failed:
                raise
        finally:
            state.end_transaction()

    def close(self) -> None:
        """Roll back an open transaction and release the HTTP connections. A second call does nothing."""
        state = self._state
        if state.closed:
            return
        try:
            if state.txn is not None and not state.txn_failed:
                self._finalize(proto.ROLLBACK_TRANSACTION, state.txn, resend_lost_answer=False)
        except Error:
            pass
        finally:
            state.end_transaction()
            state.closed = True
            self._transport.close()

    def __enter__(self) -> Connection:
        self._state.check_open()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        try:
            if not self._state.closed:
                if exc_type is None:
                    self.commit()
                else:
                    with suppress(Error):
                        self._rollback(resend_lost_answer=False)
        finally:
            self.close()

    # --- Settings ---------------------------------------------------------------------------------

    @property
    def closed(self) -> bool:
        return self._state.closed

    @property
    def autocommit(self) -> bool:
        return self._state.autocommit

    @autocommit.setter
    def autocommit(self, value: bool) -> None:
        self._state.autocommit = value

    @property
    def isolation_level(self) -> IsolationLevel | None:
        """The isolation level of new transactions. None means the server default (serializable)."""
        return self._state.isolation_level

    @isolation_level.setter
    def isolation_level(self, value: IsolationLevel | str | None) -> None:
        self._state.isolation_level = value

    @property
    def read_only(self) -> bool | None:
        return self._state.read_only

    @read_only.setter
    def read_only(self, value: bool | None) -> None:
        self._state.read_only = value

    @property
    def locking(self) -> Locking | None:
        return self._state.locking

    @locking.setter
    def locking(self, value: Locking | str | None) -> None:
        self._state.locking = value

    @property
    def database(self) -> str:
        """The database that statements run against, or an empty string when there is none."""
        return self._state.database_name or ""

    @database.setter
    def database(self, name: str) -> None:
        self._state.set_database(name)

    @property
    def endpoints(self) -> tuple[str, ...]:
        return self._state.config.endpoints

    @property
    def row_factory(self) -> RowFactory:
        return self._state.row_factory

    @row_factory.setter
    def row_factory(self, value: RowFactory) -> None:
        self._state.row_factory = value

    @property
    def transaction_id(self) -> str | None:
        """The id of the current transaction, as ``"pt:counter"``, or None.

        It is None too in a :meth:`transaction` block that waits for its first statement to begin.
        """
        return self._state.txn.id if self._state.txn is not None else None

    @property
    def commit_timestamp(self) -> HlcTimestamp | None:
        """The commit timestamp of the connection's last transaction, or None.

        This is the hybrid logical clock timestamp that the server gives to every write of the
        transaction. A successful :meth:`commit` sets it, also the commit at the end of a
        :meth:`transaction` block. It is None in these cases:

        * the connection did not commit a transaction yet, or a transaction is open,
        * the last transaction rolled back, or its commit failed,
        * the last transaction wrote nothing,
        * the server is older than 0.18.4.

        A statement that runs outside a transaction does not change it. Two transactions that write the
        same row are in commit-timestamp order. Other transactions do not always have this order.
        """
        return self._state.commit_timestamp

    @property
    def in_transaction(self) -> bool:
        return self._state.in_transaction

    def __repr__(self) -> str:
        status = "closed" if self.closed else "open"
        return f"<camusdb.Connection {status} database={self._state.database_name!r} endpoints={list(self.endpoints)!r}>"

    # --- Shortcuts --------------------------------------------------------------------------------

    def execute(self, operation: str, parameters: Mapping[str, Any] | None = None) -> Cursor:
        """Create a cursor, run ``operation`` on it and return it."""
        return self.cursor().execute(operation, parameters)

    @contextmanager
    def transaction(
        self,
        *,
        isolation_level: IsolationLevel | str | None = None,
        read_only: bool | None = None,
        locking: Locking | str | None = None,
    ) -> Iterator[Connection]:
        """Run a block in one transaction: commit when it ends, roll back when it raises.

        The transaction begins at once. With learned routing on (several endpoints), it begins with
        the first statement of the block instead, on the node that leads the data of that statement.
        A block that runs no statement then sends nothing.

        An argument left as None takes the connection's setting. Transactions do not nest: with a
        transaction already open, this raises ProgrammingError.
        """
        state = self._state
        state.check_open()
        if state.in_transaction:
            raise ProgrammingError(
                "a transaction is already active; commit or roll back first", codes.INVALID_INPUT
            )
        options = state.options(isolation_level, read_only, locking)
        if state.router is None:
            self._begin(options, self._transport.next_endpoint())
        else:
            state.defer_transaction(options)
        try:
            yield self
        except BaseException:
            with suppress(Error):
                self._rollback(resend_lost_answer=False)
            raise
        else:
            self.commit()

    # --- Authentication ---------------------------------------------------------------------------

    def login(self, user: str, password: str) -> str:
        """Log in as ``user`` and return the bearer token. Later statements send that token.

        Use it when the password is not in the connection settings, for example when it comes from
        a secret manager. The driver renews the token with these credentials when it expires.

        It always sends a login. It also ends a hold of the login rate limit (see
        docs/authentication.md).
        """
        if not user or password is None:
            raise ProgrammingError("a user and a password are required", codes.INVALID_INPUT)
        self._state.check_open()
        self._transport.auth.set_credentials(user, password)
        # An explicit login is the caller's own decision, so it ends a hold of the login rate limit.
        self._transport.auth.release_refusal()
        return self._transport.login(user, password)

    def logout(self) -> None:
        """Revoke the current token on the server. A later statement logs in again."""
        self._state.check_open()
        self._transport.logout()

    @property
    def access_token(self) -> str | None:
        """The bearer token that statements send now, or None."""
        return self._transport.auth.current_token

    # --- Administration ---------------------------------------------------------------------------

    def ping(self) -> bool:
        """Return True when the next endpoint in rotation answers."""
        self._state.check_open()
        body = self._transport.get(proto.PING, fallback="ping failed")
        return body.get("status") == "ok"

    def create_database(self, name: str | None = None, *, if_not_exists: bool = False) -> None:
        """Create a database: ``name``, or the connection's database.

        A schema edition (``shop@v2``) raises ProgrammingError, and nothing is sent.
        """
        self._state.check_open()
        name = proto.database_name_only(name or self._state.database, "CREATE DATABASE")
        body = {"databaseName": name, "ifNotExists": if_not_exists}
        self._with_create_retry(
            lambda: proto.expect_ok(
                self._transport.post(
                    proto.CREATE_DATABASE, body, fallback="create database failed"
                ),
                "create database failed",
            ),
            if_not_exists,
        )

    def drop_database(self, name: str | None = None) -> None:
        """Drop a database: ``name``, or the connection's database.

        A schema edition (``shop@v2``) raises ProgrammingError, and nothing is sent.
        """
        self._state.check_open()
        name = proto.database_name_only(name or self._state.database, "DROP DATABASE")
        body = self._transport.post(
            proto.DROP_DATABASE, {"databaseName": name}, fallback="drop database failed"
        )
        proto.expect_ok(body, "drop database failed")

    def create_branch(
        self, name: str, source: str | None = None, *, if_not_exists: bool = False
    ) -> None:
        """Create the copy-on-write branch ``name`` of ``source`` (the connection's database by default).

        A schema edition (``shop@v2``) as ``name`` or ``source`` raises ProgrammingError, and nothing is
        sent.
        """
        source = proto.database_name_only(source or self._state.database, "CREATE DATABASE")
        name = proto.database_name_only(name, "CREATE DATABASE")
        sql = proto.create_branch_sql(name, source, if_not_exists)
        self._with_create_retry(lambda: self._admin(proto.EXECUTE_NON_QUERY, sql, source), False)

    def show_branches(self, name: str | None = None) -> list[Branch]:
        """Every branch that descends from a database, at any depth."""
        name = name or self._state.database
        body = self._admin(proto.EXECUTE_QUERY, proto.show_branches_sql(name), name)
        return proto.branches_from(proto.parse_query(body))

    def show_ancestors(self, name: str | None = None) -> list[Branch]:
        """The chain of databases that a branch descends from, nearest parent first."""
        name = name or self._state.database
        body = self._admin(proto.EXECUTE_QUERY, proto.show_ancestors_sql(name), name)
        return proto.branches_from(proto.parse_query(body))

    def node_stats(self, endpoint: str | None = None) -> NodeStats:
        """The disk, CPU and memory of one node.

        Without ``endpoint``, the next node in rotation answers. Each node answers only for itself,
        so to monitor a cluster, call this one time for each of :attr:`endpoints`.
        """
        self._state.check_open()
        target = _admin.node_endpoint(self.endpoints, endpoint) or self._transport.next_endpoint()
        body = self._transport.get(_admin.NODE_STATS, endpoint=target, fallback="node stats failed")
        return _admin.parse_node_stats(body, target)

    @property
    def backups(self) -> Backups:
        """The node's backup administration API. See :class:`Backups`."""
        if self._backups is None:
            self._backups = Backups(self)
        return self._backups

    def _admin(self, route: str, sql: str, target: str) -> dict[str, Any]:
        # A server-level statement: it runs outside the connection's transaction. It carries the
        # connection's database, or ``target`` (a database the statement names) when there is none.
        self._state.check_open()
        database = self._state.database_name or target
        return self._transport.post(route, proto.sql_body(database, sql, None, None, None))

    def _with_create_retry(self, create: Callable[[], object], if_not_exists: bool) -> None:
        # Concurrent creates can collide while the server allocates the database id; that conflict
        # is retryable. A create with IF NOT EXISTS that loses a registration race is a success.
        for attempt in range(1, 6):
            try:
                create()
                return
            except DatabaseError as exc:
                if if_not_exists and exc.code == codes.DATABASE_ALREADY_EXISTS:
                    return
                if attempt == 5 or not is_retryable(exc):
                    raise
                time.sleep(min(0.05 * (1 << (attempt - 1)), 0.8))

    # --- Internals for the cursor -----------------------------------------------------------------

    def _begin(self, options: proto.TransactionOptions, endpoint: str) -> None:
        state = self._state
        body = proto.start_transaction_body(state.database, options)
        try:
            response = self._transport.post(
                proto.START_TRANSACTION,
                body,
                endpoint=endpoint,
                fallback="start transaction failed",
            )
            txn = proto.parse_start_transaction(response, endpoint)
        except Error:
            state.statement_failed()
            raise
        state.begin_transaction(txn)

    def _target_for(self, plan: Plan) -> Target:
        """Where ``plan`` goes. When it must begin a transaction, the transaction begins there first."""
        state = self._state
        state.check_usable()
        plan.check_transaction(state.in_transaction)
        target = Target(state, plan, self._transport.next_endpoint)
        options = state.options_to_begin(plan)
        if options is not None:
            self._begin(options, target.endpoint)
        return target

    def _finalize(
        self, path: str, txn: proto.TransactionHandle, *, resend_lost_answer: bool = True
    ) -> dict[str, Any]:
        """Send a COMMIT or ROLLBACK, and send it again on the same transaction while its outcome is
        not known. See :class:`~camusdb._base.FinalizeRetry` for the rules.
        """
        body = proto.finalize_body(self._state.database, txn)
        retry = FinalizeRetry(
            path, txn.endpoint, self._state.config.timeout, resend_lost_answer=resend_lost_answer
        )
        for attempt in range(MAX_FINALIZE_ATTEMPTS + 1):
            try:
                response = self._transport.post(
                    path,
                    body,
                    endpoint=txn.endpoint,
                    fallback=retry.fallback,
                    timeout=retry.timeout,
                )
                proto.expect_ok(response, retry.fallback)
                return response
            except Error as exc:
                if not retry.resend(exc, attempt):
                    raise
            time.sleep(finalize_delay(attempt))
        raise AssertionError("unreachable")

    def _run(self, plan: Plan) -> proto.Result:
        target = self._target_for(plan)
        body = plan.body(self._state, self._state.txn)
        target.ask_for_advice(body)
        try:
            response = self._transport.post(plan.route, body, endpoint=target.endpoint)
            result = plan.result(response)
        except Error:
            self._state.statement_failed()
            raise
        target.learn(response)
        return result


class Cursor:
    """A PEP 249 cursor. Results are buffered: every row is in memory when ``execute`` returns.

    Use :meth:`stream` for a large result, whose rows arrive while you read them.
    """

    def __init__(self, connection: Connection, *, row_factory: RowFactory) -> None:
        self._connection = connection
        self._state = CursorState(row_factory)

    @property
    def connection(self) -> Connection:
        return self._connection

    @property
    def description(self) -> tuple[ColumnDescription, ...] | None:
        return self._state.description

    @property
    def rowcount(self) -> int:
        return self._state.rowcount

    @property
    def warning(self) -> str | None:
        """The warning that the server sent with the last statement, or None.

        The server sends a warning with a statement that succeeded but needs your attention. Today
        that is a time-travel copy that copies no rows, such as ``INSERT ... SELECT ... AS OF SYSTEM
        TIME``: the history at that snapshot can be reclaimed already. A write and a DDL statement set
        it. A query, a streamed result and a failed statement set it to None. After
        :meth:`executemany`, it is the last warning that one of the statements sent.
        """
        return self._state.warning

    @property
    def rownumber(self) -> int | None:
        return self._state.rownumber

    @property
    def lastrowid(self) -> None:
        """Always None. Use ``INSERT ... RETURNING id`` to read a generated key."""
        return None

    @property
    def arraysize(self) -> int:
        return self._state.arraysize

    @arraysize.setter
    def arraysize(self, value: int) -> None:
        self._state.arraysize = value

    @property
    def closed(self) -> bool:
        return self._state.closed

    def close(self) -> None:
        self._state.closed = True
        self._state.reset()

    def __enter__(self) -> Cursor:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _check(self) -> None:
        self._state.check_open()
        self._connection._state.check_open()

    def execute(self, operation: str, parameters: Mapping[str, Any] | None = None) -> Cursor:
        """Run one statement. Placeholders are ``@name``; ``parameters`` maps each name to its value.

        A key in ``parameters`` can be written with or without the ``@``. Returns the cursor.
        """
        self._check()
        self._state.reset()
        result = self._connection._run(Plan(operation, parameters))
        self._state.set_result(result)
        return self

    def executemany(self, operation: str, seq_of_parameters: Iterable[Mapping[str, Any]]) -> Cursor:
        """Run one statement for each set of parameters. ``rowcount`` is the total."""
        self._check()
        total = 0
        counted = False
        warning = None
        for parameters in seq_of_parameters:
            self.execute(operation, parameters)
            if self._state.rowcount >= 0:
                total += self._state.rowcount
                counted = True
            warning = self._state.warning or warning
        self._state.reset()
        self._state.rowcount = total if counted else -1
        self._state.warning = warning
        return self

    def stream(self, operation: str, parameters: Mapping[str, Any] | None = None) -> Iterator[Any]:
        """Run a query and give its rows as they arrive from the network.

        The rows never all sit in memory at once. The schema is in ``description`` when the first row
        arrives. Close the iterator, or read it to its end, to release the HTTP connection.

        The server cannot retry a serializable conflict that surfaces after rows began to arrive;
        it is raised from the iteration instead.
        """
        self._check()
        plan = StreamPlan(operation, parameters)
        if not plan.streams:
            self.execute(operation, parameters)
            return iter(())
        return self._stream(plan)

    def _stream(self, plan: StreamPlan) -> Iterator[Any]:
        conn = self._connection
        self._state.reset()
        # The stream route sends no advice, so a stream uses a learned route but learns none.
        endpoint = conn._target_for(plan).endpoint
        decoder = proto.StreamDecoder()
        try:
            with conn._transport.stream_lines(
                proto.EXECUTE_QUERY_STREAM,
                plan.body(conn._state, conn._state.txn),
                endpoint=endpoint,
            ) as lines:
                header = next(lines, None)
                if header is None:
                    raise InterfaceError("the streaming response ended before the schema header")
                make = self._state.set_streaming(proto.description(decoder.header(header)))
                count = 0
                for line in lines:
                    row = decoder.row(line)
                    if row is None:
                        break
                    count += 1
                    yield make(row)
                self._state.rowcount = count
        except Error:
            conn._state.statement_failed()
            raise
        except ValueError as exc:
            conn._state.statement_failed()
            raise InterfaceError(f"malformed streaming response: {exc}") from exc

    def insert(self, table: str, row: Mapping[str, Any]) -> int:
        """Insert one row through the typed insert route, with no SQL text. Returns the row count."""
        self._check()
        conn = self._connection
        state = conn._state
        state.check_usable()
        # Unlike a SQL statement, the typed insert always needs the connection's database.
        database = state.database
        if not table:
            raise ProgrammingError("a table name is required", codes.INVALID_INPUT)
        values = encode_row(row)
        options = state.options_to_begin()
        if options is not None:
            conn._begin(options, conn._transport.next_endpoint())
        txn = state.txn
        self._state.reset()
        try:
            body = conn._transport.post(
                proto.INSERT,
                proto.insert_body(database, table, values, txn),
                endpoint=txn.endpoint if txn else None,
                fallback="insert failed",
            )
        except Error:
            state.statement_failed()
            raise
        self._state.rowcount = proto.parse_rowcount(body)
        return self._state.rowcount

    def fetchone(self) -> Any:
        return self._state.fetchone()

    def fetchmany(self, size: int | None = None) -> list[Any]:
        return self._state.fetchmany(size)

    def fetchall(self) -> list[Any]:
        return self._state.fetchall()

    def scroll(self, value: int, mode: str = "relative") -> None:
        self._state.scroll(value, mode)

    def __iter__(self) -> Iterator[Any]:
        return self._state.iter_buffered()

    def setinputsizes(self, sizes: Any) -> None:
        """Does nothing: values carry their own types."""

    def setoutputsize(self, size: Any, column: int | None = None) -> None:
        """Does nothing: results are not truncated."""


class Backups:
    """The node's online backup administration API: take, list, check and expire backups.

    A backup is node-wide. It holds every database on the server, not only the connection's database.
    The calls go to the connection's ``backup_endpoint`` when it has one, else to the next node in
    rotation. Each call has the time limit ``backup_timeout``, 300 seconds by default.

    With authentication on, the connection must log in as a superuser. With authentication off, the
    server accepts these calls from this machine only.

    A restore is not here. It writes a new data directory, and an operator must then start a new
    server on that directory, so an application cannot complete it.
    """

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def take_full(self) -> BackupInfo:
        """Take a full backup: a complete image that restores with no parent."""
        fallback = "take full backup failed"
        return _admin.parse_backup(self._post(_admin.BACKUP_FULL, None, fallback), fallback)

    def take_incremental(self, parent_backup_id: str | uuid.UUID) -> BackupInfo:
        """Take a backup of the changes since ``parent_backup_id``.

        When the parent is older than the retention floor, the server takes a full backup instead.
        The call succeeds, and :attr:`BackupInfo.was_substituted` is True.
        """
        fallback = "take incremental backup failed"
        body = {"parentBackupId": _admin.backup_id(parent_backup_id, "parent_backup_id")}
        return _admin.parse_backup(self._post(_admin.BACKUP_INCREMENTAL, body, fallback), fallback)

    def take_coordinated(self) -> BackupInfo:
        """Take a full backup of the cluster at one consistent cut across every partition.

        Send it to the coordinator node: set ``backup_endpoint`` to that node. Another node refuses
        with ``CADB070E``.
        """
        fallback = "take coordinated backup failed"
        return _admin.parse_backup(self._post(_admin.BACKUP_COORDINATED, None, fallback), fallback)

    def list(self) -> builtins.list[BackupInfo]:
        """Every backup in the catalog. An entry whose manifest is bad has ``is_invalid`` set."""
        fallback = "list backups failed"
        return _admin.parse_backup_list(self._get(_admin.BACKUPS, fallback), fallback)

    def chain(self, leaf_backup_id: str | uuid.UUID) -> builtins.list[BackupInfo]:
        """The restore chain that ends at ``leaf_backup_id``, root first. The server checks it.

        A chain that cannot restore is refused with ``CADB0701`` or ``CADB0706``. The first entry
        has the restorable window of the whole chain.
        """
        fallback = "get backup chain failed"
        leaf = _admin.backup_id(leaf_backup_id, "leaf_backup_id")
        return _admin.parse_backup_list(
            self._get(_admin.backup_chain_path(leaf), fallback), fallback
        )

    def preview_garbage_collection(self) -> BackupGcResult:
        """What a retention pass would delete now. Nothing is deleted."""
        path = _admin.backup_gc_path(dry_run=True)
        return _admin.parse_backup_gc(self._post(path, None, "backup garbage collection failed"))

    def collect_garbage(self) -> BackupGcResult:
        """Run retention now, and delete what :meth:`preview_garbage_collection` reports.

        The server runs retention after each backup and on a timer. Use this to free space at once
        after you make the retention limits smaller.
        """
        path = _admin.backup_gc_path(dry_run=False)
        return _admin.parse_backup_gc(self._post(path, None, "backup garbage collection failed"))

    def _post(self, path: str, body: Any, fallback: str) -> dict[str, Any]:
        conn = self._connection
        conn._state.check_open()
        return conn._transport.post(
            path,
            body,
            endpoint=self._endpoint(),
            fallback=fallback,
            timeout=conn._state.config.backup_timeout,
        )

    def _get(self, path: str, fallback: str) -> dict[str, Any]:
        conn = self._connection
        conn._state.check_open()
        return conn._transport.get(
            path,
            endpoint=self._endpoint(),
            fallback=fallback,
            timeout=conn._state.config.backup_timeout,
        )

    def _endpoint(self) -> str:
        conn = self._connection
        return conn._state.config.backup_endpoint or conn._transport.next_endpoint()


def run_transaction(
    connection: Connection,
    func: Callable[[Connection], T],
    *,
    max_attempts: int = 5,
    isolation_level: IsolationLevel | str | None = None,
    read_only: bool | None = None,
    locking: Locking | str | None = None,
) -> T:
    """Run ``func(connection)`` in a transaction, and replay it after a serialization conflict.

    A conflict aborts the whole transaction, so ``func`` must do all of its reads and writes again on
    each attempt; it must not keep state from an earlier attempt. Any other error is raised at once.
    The back-off before retry n is min(20 ms x 2^(n - 1), 400 ms), with 25% jitter: the first retry
    waits 20 ms, the second 40 ms, and the fifth 320 ms.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    for attempt in range(1, max_attempts + 1):
        try:
            with connection.transaction(
                isolation_level=isolation_level, read_only=read_only, locking=locking
            ):
                return func(connection)
        except Error as exc:
            if attempt == max_attempts or not is_retryable(exc):
                raise
            time.sleep(retry_delay(attempt))
    raise AssertionError("unreachable")
