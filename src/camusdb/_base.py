"""State and rules that the sync and the async connection and cursor share."""

from __future__ import annotations

import random
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from . import _protocol as proto
from . import _sql, codes
from ._codec import encode_parameters
from ._config import Config, coerce_isolation, coerce_locking
from ._routing import ACCEPT_VERSION, StatementRouter
from .errors import Error, InterfaceError, InternalError, ProgrammingError, error_for_code
from .rows import RowFactory, RowMaker, tuple_row
from .types import ColumnDescription, IsolationLevel, Locking

# A COMMIT or ROLLBACK whose outcome is not resolved yet (CADB0509) is sent again, the same one on the
# same transaction, never replayed from the start: the commit may already have applied.
MAX_FINALIZE_ATTEMPTS = 10

# The shortest wait for the answer to a COMMIT or ROLLBACK, in seconds. The server retries a finalize
# whose outcome is not known for up to transaction_finalize_retry_budget_ms (15 s by default) before it
# answers, and the 10 s default timeout gave up first: the application then got an unclassified
# timeout (CADB0000) for a commit that the server decided seconds later. A server with a larger budget
# needs a `timeout` above it, which this floor then lets through.
FINALIZE_TIMEOUT_FLOOR = 20.0

# How many times a COMMIT or ROLLBACK whose answer did not arrive is sent again. With the floor above,
# a lost answer means that the node or the network failed, and the server refuses a copy of a finalize
# that still runs: one resend finds the outcome when the server kept it, and more would only make the
# wait longer.
MAX_LOST_ANSWER_RESENDS = 1


def finalize_delay(attempt: int) -> float:
    """50 ms x 2^attempt, at most 3.2 s: the server's contract for an unresolved finalize."""
    return 0.05 * (1 << min(attempt, 6))


def finalize_timeout(timeout: float) -> float:
    """The timeout of a COMMIT or ROLLBACK: the connection's ``timeout``, never below the floor.

    A statement keeps the connection's ``timeout``.
    """
    return max(timeout, FINALIZE_TIMEOUT_FLOOR)


class FinalizeRetry:
    """The retry rules of one COMMIT or ROLLBACK. The sync and the async connection share them.

    The connection sends the finalize with :attr:`timeout`. After each error, :meth:`resend` says if
    the connection sends the same finalize again, on the same transaction:

    * ``CADB0509`` from the server: the outcome is not resolved yet. Send again, up to
      ``MAX_FINALIZE_ATTEMPTS`` attempts, then raise it.
    * No answer within the timeout, after the request was sent: the server can still finalize the
      transaction, so from then on the outcome is unknown. Send again one time. A second lost answer
      raises ``CADB0509``.
    * After a lost answer, ``CADB0501``: the lost attempt still runs on the server. Send again, up to
      ``MAX_FINALIZE_ATTEMPTS`` attempts. Any other error raises ``CADB0509``: the lost attempt can
      have committed, so no later error can say that the commit failed.
    * Any other error, with no lost answer: raise it as it is.

    With ``resend_lost_answer`` False, the first lost answer raises ``CADB0509`` at once. A rollback
    that the driver makes on its own uses it: its error is dropped, and the server rolls back an idle
    transaction itself, so a second wait would only delay the caller.
    """

    def __init__(
        self, path: str, endpoint: str, timeout: float, *, resend_lost_answer: bool
    ) -> None:
        commit = path == proto.COMMIT_TRANSACTION
        self.name = "COMMIT" if commit else "ROLLBACK"
        self.fallback = "commit failed" if commit else "rollback failed"
        self.timeout = finalize_timeout(timeout)
        self._endpoint = endpoint
        self._resend_lost_answer = resend_lost_answer
        # The first attempt whose answer did not arrive. From then on, the outcome is unknown whatever
        # a later attempt answers short of success: the lost attempt can have committed.
        self._lost_answer: Error | None = None
        self._lost_answers = 0

    def resend(self, exc: Error, attempt: int) -> bool:
        """Whether to send the finalize again after ``exc``, the error of ``attempt`` (0 is the first).

        False means that the caller raises ``exc`` as it is. When the outcome stays unknown, this raises
        ``CADB0509``, chained from ``exc``.
        """
        last_attempt = attempt >= MAX_FINALIZE_ATTEMPTS
        if exc.code == codes.TRANSACTION_FINALIZE_UNRESOLVED:
            return not last_attempt
        if isinstance(exc, proto.AnswerTimeout):
            if self._lost_answer is None:
                self._lost_answer = exc
            self._lost_answers += 1
            if (
                not self._resend_lost_answer
                or self._lost_answers > MAX_LOST_ANSWER_RESENDS
                or last_attempt
            ):
                raise self._outcome_unknown(exc) from exc
            return True
        if self._lost_answer is not None:
            # CADB0501: a commit or a rollback of this transaction is in progress on the server. That
            # is the attempt whose answer was lost.
            if exc.code != codes.TRANSACTION_ALREADY_COMPLETED or last_attempt:
                raise self._outcome_unknown(exc) from exc
            return True
        return False

    def _outcome_unknown(self, last: Error) -> Error:
        """The ``CADB0509`` for a finalize whose answer was lost and that no later attempt resolved.

        ``last`` ended the loop: a second lost answer, or an answer that cannot say what the lost
        attempt did, such as an unknown transaction after that attempt finished and the server forgot
        the transaction.
        """
        name = self.name
        no_answer = f"no answer within {self.timeout:g} s"
        cause = f"the {name} sent to {self._endpoint} got {no_answer}"
        if last is not self._lost_answer:
            again = no_answer if isinstance(last, proto.AnswerTimeout) else str(last)
            cause += f"; the {name} sent again got: {again}"
        if name == "COMMIT":
            # The connection forgets the transaction when commit() raises, so the advice cannot be
            # to send COMMIT again.
            advice = (
                "The transaction can have committed. Check whether its writes applied; do not run "
                "it again from BEGIN."
            )
        else:
            advice = "The transaction cannot commit: the server rolls back a transaction that stays idle."
        return error_for_code(
            codes.TRANSACTION_FINALIZE_UNRESOLVED,
            f"The outcome of the {name} is not known ({cause}). {advice}",
        )


def retry_base_delay(attempt: int) -> float:
    """The wait before retry number ``attempt`` (1 for the first retry), before jitter, in seconds.

    min(20 ms x 2^(attempt - 1), 400 ms): the first retry waits 20 ms, the fifth 320 ms. The .NET and
    the TypeScript drivers use the same schedule.
    """
    # 20 ms x 2^5 is past the cap. The bound also keeps a large attempt number out of float overflow.
    return min(0.02 * (1 << min(max(attempt - 1, 0), 5)), 0.4)


def retry_delay(attempt: int) -> float:
    """The back-off before transaction replay number ``attempt``: retry_base_delay with 25% jitter."""
    base = retry_base_delay(attempt)
    return max(0.001, base + base * 0.25 * (2 * random.random() - 1))


def aborted_error() -> InternalError:
    return InternalError(
        "the current transaction failed and the server discarded it; call rollback() before you run "
        "another statement",
        codes.UNKNOWN,
    )


class ConnectionState:
    """Transaction state and settings of one connection."""

    def __init__(self, config: Config, row_factory: RowFactory | None) -> None:
        self.config = config
        # None when the connection names no database. Read it through `database`.
        self.database_name: str | None = config.database
        self.row_factory: RowFactory = row_factory or tuple_row
        self.closed = False
        # None when learned routing is off.
        self.router = StatementRouter.for_config(config)
        self._autocommit = config.autocommit
        self._isolation_level = config.isolation_level
        self._read_only = config.read_only
        self._locking = config.locking
        self.txn: proto.TransactionHandle | None = None
        # The options of a transaction() block whose BEGIN waits for its first statement, or None.
        # With learned routing on, that statement decides which node begins the transaction.
        self.deferred: proto.TransactionOptions | None = None
        # True after a statement of the transaction failed. The server discarded the transaction.
        self.txn_failed = False
        # The commit timestamp of the last transaction, or None.
        self.commit_timestamp: proto.HlcTimestamp | None = None

    # --- Settings ---------------------------------------------------------------------------------

    def _check_settable(self, name: str) -> None:
        if self.in_transaction:
            raise ProgrammingError(
                f"cannot change {name} while a transaction is active", codes.INVALID_INPUT
            )

    @property
    def autocommit(self) -> bool:
        return self._autocommit

    @autocommit.setter
    def autocommit(self, value: bool) -> None:
        self._check_settable("autocommit")
        self._autocommit = bool(value)

    @property
    def isolation_level(self) -> IsolationLevel | None:
        return self._isolation_level

    @isolation_level.setter
    def isolation_level(self, value: IsolationLevel | str | None) -> None:
        self._check_settable("isolation_level")
        self._isolation_level = coerce_isolation(value)

    @property
    def read_only(self) -> bool | None:
        return self._read_only

    @read_only.setter
    def read_only(self, value: bool | None) -> None:
        self._check_settable("read_only")
        self._read_only = None if value is None else bool(value)

    @property
    def locking(self) -> Locking | None:
        return self._locking

    @locking.setter
    def locking(self, value: Locking | str | None) -> None:
        self._check_settable("locking")
        self._locking = coerce_locking(value)

    def set_database(self, name: str) -> None:
        self._check_settable("the database")
        if not name:
            raise ProgrammingError("a database name is required", codes.INVALID_INPUT)
        self.database_name = name

    @property
    def database(self) -> str:
        """The database for a call that always runs against one.

        That is a transaction, the typed ``insert()``, ``create_database()`` and ``drop_database()``
        with no name, and the branch calls with no name. A SQL statement uses
        :attr:`statement_database` instead. A connection without a database can still create, branch,
        drop and list databases by name, ping, read node stats and run backups.

        Raises ProgrammingError when the connection names no database.
        """
        if self.database_name is None:
            raise ProgrammingError("a database is required", codes.INVALID_INPUT)
        return self.database_name

    @property
    def statement_database(self) -> str:
        """The database that a SQL statement carries: the connection's, or ``""`` when it names none.

        A SQL statement can need no database: ``SHOW DATABASES``, ``CREATE DATABASE``,
        ``SHOW USERS``, ``GRANT`` and ``SET CLUSTER SETTING``. Thus the server decides. It runs such a
        statement, and it refuses a table read with ``CADB0400``. The .NET driver sends the same.
        """
        return self.database_name or ""

    def options(
        self,
        isolation_level: IsolationLevel | str | None = None,
        read_only: bool | None = None,
        locking: Locking | str | None = None,
    ) -> proto.TransactionOptions:
        """The options of a transaction: each one given here, else the connection's setting."""
        return proto.TransactionOptions(
            isolation_level=coerce_isolation(isolation_level) or self._isolation_level,
            read_only=self._read_only if read_only is None else read_only,
            locking=coerce_locking(locking) or self._locking,
        )

    # --- Rules ------------------------------------------------------------------------------------

    def check_open(self) -> None:
        if self.closed:
            raise InterfaceError("the connection is closed")

    def check_usable(self) -> None:
        self.check_open()
        if self.txn_failed:
            raise aborted_error()

    @property
    def in_transaction(self) -> bool:
        return self.txn is not None or self.deferred is not None

    def options_to_begin(self, plan: Plan | None = None) -> proto.TransactionOptions | None:
        """The options of the transaction that a statement must begin first, or None.

        That is the transaction of a transaction() block that did not begin yet, or the implicit
        transaction (PEP 249 mode). A transaction belongs to a database. Thus a connection that names
        no database begins no implicit transaction, and each statement runs on its own, as with
        autocommit. ``plan`` is None for the typed insert.
        """
        if self.deferred is not None:
            return self.deferred
        if self.txn is not None or self._autocommit or self.database_name is None:
            return None
        return self.options() if plan is None or plan.begins_transaction else None

    def statement_failed(self) -> None:
        """Record that a statement sent in the transaction failed.

        The server discards a transaction when one of its statements fails. Thus a later statement
        must not run as if the transaction were still there. A failure before the request was sent,
        such as a value that cannot be bound, does not come here.

        A deferred BEGIN that failed comes here too. The statement that sent it did not run, so the
        rest of the block must not run without it.
        """
        if self.in_transaction:
            self.txn_failed = True

    def begin_transaction(self, txn: proto.TransactionHandle) -> None:
        self.txn = txn
        self.deferred = None
        self.commit_timestamp = None

    def defer_transaction(self, options: proto.TransactionOptions) -> None:
        """Open a transaction() block, and let its first statement send the BEGIN."""
        _ = self.database  # Raises now, not at the first statement, when there is no database.
        self.deferred = options
        self.commit_timestamp = None

    def end_transaction(self) -> None:
        self.txn = None
        self.deferred = None
        self.txn_failed = False


class Plan:
    """What one ``execute`` sends: the route, the body builder input and the target."""

    __slots__ = ("kind", "parameters", "sql")

    def __init__(self, sql: str, parameters: Mapping[str, Any] | None) -> None:
        if not isinstance(sql, str) or not sql.strip():
            raise ProgrammingError("the statement is empty", codes.INVALID_INPUT)
        self.sql = sql
        self.kind = _sql.classify(sql)
        if self.kind is _sql.StatementKind.DDL and parameters:
            raise ProgrammingError("a DDL statement takes no parameters", codes.INVALID_INPUT)
        self.parameters = encode_parameters(parameters)

    @property
    def route(self) -> str:
        if self.kind is _sql.StatementKind.QUERY:
            return proto.EXECUTE_QUERY
        if self.kind is _sql.StatementKind.DDL:
            return proto.EXECUTE_DDL
        return proto.EXECUTE_NON_QUERY

    @property
    def begins_transaction(self) -> bool:
        # A schema change does not open the implicit transaction: with no transaction open, it commits
        # on its own. In an open transaction it carries that transaction, and the server setting
        # transactional_ddl_enabled decides whether it becomes part of it. REFRESH MATERIALIZED VIEW
        # goes to the non-query endpoint, but the server never makes it part of a transaction.
        return self.kind is not _sql.StatementKind.DDL and not _sql.is_refresh(self.sql)

    def check_transaction(self, in_transaction: bool) -> None:
        if in_transaction and _sql.runs_in_own_transaction(self.sql):
            raise ProgrammingError(
                "TRUNCATE runs in its own transaction, which a ROLLBACK cannot undo, so it is refused "
                "inside a transaction. Commit or roll back first, or use autocommit",
                codes.STATEMENT_NOT_ALLOWED_IN_TRANSACTION,
            )

    def body(self, state: ConnectionState, txn: proto.TransactionHandle | None) -> dict[str, Any]:
        # Reads run in a snapshot with no locking mode, so only writes carry the autocommit options.
        autocommit = state.options() if self.kind is not _sql.StatementKind.QUERY else None
        return proto.sql_body(
            state.statement_database,
            self.sql,
            self.parameters,
            txn,
            autocommit,
            jsonb_as_text=self.kind is not _sql.StatementKind.DDL,
        )

    def result(self, body: Mapping[str, Any]) -> proto.Result:
        if self.kind is _sql.StatementKind.QUERY:
            return proto.parse_query(body)
        if self.kind is _sql.StatementKind.DDL:
            return proto.parse_ddl(body)
        return proto.parse_non_query(body)


class StreamPlan(Plan):
    """A statement for the streaming route: a read, or a write with a RETURNING list."""

    def __init__(self, sql: str, parameters: Mapping[str, Any] | None) -> None:
        super().__init__(sql, parameters)
        if self.kind is _sql.StatementKind.DDL:
            raise ProgrammingError(
                "stream() runs queries; use execute() for DDL", codes.INVALID_INPUT
            )
        self.write = _sql.is_dml(sql)
        # A write without RETURNING has no rows to stream; it runs on its own route.
        self.streams = not self.write or _sql.has_returning(sql)

    def body(self, state: ConnectionState, txn: proto.TransactionHandle | None) -> dict[str, Any]:
        autocommit = state.options() if self.write else None
        return proto.sql_body(
            state.statement_database,
            self.sql,
            self.parameters,
            txn,
            autocommit,
            jsonb_as_text=True,
        )


class Target:
    """The endpoint of one statement, and what the driver learns from its reply.

    A statement of a transaction goes to the endpoint that began the transaction. Any other statement
    goes to the learned endpoint of its SQL text, else to the next one in ``rotation``. When it is the
    first statement of a transaction, the transaction begins there too.

    A statement of a transaction asks for advice too. The advice does not move that transaction: it
    decides where the next one begins. The server gives advice for queries and writes only, so a DDL
    statement always uses the rotation.
    """

    __slots__ = ("_key", "_revision", "_router", "endpoint")

    def __init__(
        self,
        state: ConnectionState,
        plan: Plan,
        rotation: Callable[[], str],
    ) -> None:
        self._router: StatementRouter | None = None
        learned = None
        if state.router is not None and plan.kind is not _sql.StatementKind.DDL:
            self._router = state.router
            self._key = (state.statement_database, plan.sql, plan.kind)
            learned, self._revision = state.router.select(self._key)
        self.endpoint = state.txn.endpoint if state.txn is not None else learned or rotation()

    def ask_for_advice(self, body: dict[str, Any]) -> None:
        """Ask for advice in the reply. With routing off, the request stays as it was."""
        if self._router is not None:
            body["routingAcceptVersion"] = ACCEPT_VERSION

    def learn(self, response: Mapping[str, Any]) -> None:
        if self._router is not None:
            self._router.learn(self._key, self.endpoint, response, self._revision)


class CursorState:
    """The result buffer and the PEP 249 attributes of a cursor."""

    def __init__(self, row_factory: RowFactory) -> None:
        self.row_factory = row_factory
        self.arraysize = 1
        self.description: tuple[ColumnDescription, ...] | None = None
        self.rowcount = -1
        # The warning that the server sent with the last statement, which succeeded, or None.
        self.warning: str | None = None
        self.closed = False
        self._rows: list[tuple[Any, ...]] = []
        self._pos = 0
        self._make: RowMaker = tuple_row(())

    @property
    def rownumber(self) -> int | None:
        return self._pos if self.description is not None else None

    def reset(self) -> None:
        self.description = None
        self.rowcount = -1
        self.warning = None
        self._rows = []
        self._pos = 0

    def set_result(self, result: proto.Result) -> None:
        self.description = proto.description(result.schema)
        self._make = (
            self.row_factory(self.description) if self.description is not None else tuple_row(())
        )
        self._rows = result.rows
        self._pos = 0
        self.rowcount = result.rowcount
        self.warning = result.warning

    def set_streaming(self, description: tuple[ColumnDescription, ...] | None) -> RowMaker:
        self.description = description
        self._rows = []
        self._pos = 0
        self.rowcount = -1
        self._make = self.row_factory(description) if description is not None else tuple_row(())
        return self._make

    def check_open(self) -> None:
        if self.closed:
            raise InterfaceError("the cursor is closed")

    def check_result(self) -> None:
        self.check_open()
        if self.description is None:
            raise ProgrammingError("the last statement returned no rows", codes.INVALID_INPUT)

    def fetchone(self) -> Any:
        self.check_result()
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return self._make(row)

    def fetchmany(self, size: int | None = None) -> list[Any]:
        self.check_result()
        count = self.arraysize if size is None else size
        rows = self._rows[self._pos : self._pos + max(count, 0)]
        self._pos += len(rows)
        return [self._make(row) for row in rows]

    def fetchall(self) -> list[Any]:
        self.check_result()
        rows = self._rows[self._pos :]
        self._pos = len(self._rows)
        return [self._make(row) for row in rows]

    def scroll(self, value: int, mode: str = "relative") -> None:
        self.check_result()
        position = self._pos + value if mode == "relative" else value
        if mode not in ("relative", "absolute"):
            raise ProgrammingError(
                f"scroll mode {mode!r} is not 'relative' or 'absolute'", codes.INVALID_INPUT
            )
        if not 0 <= position <= len(self._rows):
            raise IndexError("scroll target is out of the result set")
        self._pos = position

    def iter_buffered(self) -> Iterator[Any]:
        while (row := self.fetchone()) is not None:
            yield row
