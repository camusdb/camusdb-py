# Errors

The driver raises the standard PEP 249 exceptions. Each exception has:

- `code`: the server's error code, such as `CADB0402`.
- `message`: the text of the error.
- `retry_after`: the time in seconds that the server asks you to wait before you send the same
  request again, or `None`. Most errors do not have it. The server sends it when its
  [login rate limit](authentication.md#the-login-rate-limit) refuses a login (`CADB0518`).

```python
try:
    conn.execute("INSERT INTO robots (id, name) VALUES (@id, @name)", row)
except camusdb.IntegrityError as exc:
    if exc.code == camusdb.codes.DUPLICATE_PRIMARY_KEY:
        ...
```

`camusdb.codes` has names for the codes that you are likely to handle.

| Exception | When |
| --- | --- |
| `IntegrityError` | A duplicate key, or a `NOT NULL`, `CHECK` or foreign key failure. |
| `DataError` | A value that is too long, out of range, or of the wrong type. |
| `ProgrammingError` | A syntax error, an unknown table or column, or a missing privilege. |
| `OperationalError` | A node that does not answer, a failed login, or a failed transaction. |
| `SerializationFailure` | A conflict between transactions. Run the transaction again. See [Retries](transactions.md#retries). |
| `NotSupportedError` | A feature that the server or the driver does not have. |
| `InternalError` | A statement after a failed statement in the same transaction, or a server fault. |
| `InterfaceError` | A wrong use of the driver, such as a closed connection. |

## Connection failures

When a request to a node fails, the driver raises an `OperationalError`. The code tells you if the
server received the request:

| Code | Name in `camusdb.codes` | What happened | Can you send the request again? |
| --- | --- | --- | --- |
| `CADB0001` | `ENDPOINT_UNREACHABLE` | The driver could not connect to the node. | Yes. The request was not sent. |
| `CADB0000` | `UNKNOWN` | The connection failed or timed out after the request was sent. | Only when it is safe to run the request two times. The server can execute the request before the failure, so the outcome is unknown. |

The driver also uses `CADB0000` for an error that has no other code. The driver does not send the
request again for either code, and `camusdb.is_retryable(exc)` is false for both. The .NET driver
from 0.21.4 and the TypeScript driver from 0.18.1 use the two codes in the same way. Their earlier
versions give `CADB0000` over REST for a refused connection too.

`commit()` and `rollback()` are different. When their answer does not arrive in time, the driver
sends the same commit or rollback again. When the outcome stays unknown, the driver raises
`CADB0509`, not `CADB0000`. See
[A commit with an unknown outcome](transactions.md#a-commit-with-an-unknown-outcome).
