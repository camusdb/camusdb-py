# Connecting

`connect()` takes a connection string, keyword arguments, or both. When both set a value, the keyword
argument wins.

```python
import camusdb

conn = camusdb.connect("Endpoint=http://localhost:5095;Database=test")
conn = camusdb.connect(endpoint="http://localhost:5095", database="test", timeout=30)
```

`connect()` does not contact the server. The first statement sends the first request.

## The connection string

The string has the same format as in the .NET driver, so one string works for both.

- Keys are not case-sensitive.
- Put a value in quotes when it has a `;` or spaces: `Password='pa;ss'`.

To log a connection string without its password, use `camusdb.redact_connection_string(text)`.

## Settings

| Keyword | Connection-string key | Default | What it does |
| --- | --- | --- | --- |
| `endpoint` | `Endpoint` | required | The URL of a node. A list, or a comma-separated string, names several nodes. The URL cannot hold a user name or a password: use `user` and `password`. |
| `database` | `Database` | required for tables | The database that statements and transactions use. A connection without it can still manage databases and run statements that need no database, such as `SHOW DATABASES`. See [A connection without a database](administration.md#a-connection-without-a-database). `shop@v2` selects the [schema edition](schema-editions.md) `v2` of the database `shop`. |
| `user`, `password` | `User`, `Password` | none | See [Authentication](authentication.md). |
| `access_token` | `AccessToken` | none | A token that you got elsewhere. See [Authentication](authentication.md). |
| `timeout` | `Timeout` | `10` | The time limit of each request, in seconds. `commit()` and `rollback()` wait at least 20 seconds. See [A commit with an unknown outcome](transactions.md#a-commit-with-an-unknown-outcome). |
| `autocommit` | `Autocommit` | `False` | See [Transactions](transactions.md). |
| `isolation_level` | `IsolationLevel` | server default | `"Serializable"` or `"ReadCommitted"`. |
| `read_only` | `TransactionMode=ReadOnly` | server default | Make transactions read-only. |
| `locking` | `Locking` | server default | `"Pessimistic"` or `"Optimistic"`. |
| `http2` | `HttpVersion=2` | `False` | Use HTTP/2. Install `camusdb-py[http2]` first. |
| `backup_endpoint` | `BackupEndpoint` | none | The node for backup calls. See [Administration](administration.md#backups). |
| `backup_timeout` | `BackupTimeout` | `300` | The time limit of each backup call, in seconds. |
| `routing_mode`, `routing_nodes`, `routing_max_hint_age_ms` | `RoutingMode`, `RoutingNodes`, `RoutingMaxHintAge` | `"auto"` | See [Learned routing](routing.md#settings). |
| `row_factory` | | tuples | See [Queries](queries.md#rows). |

The driver accepts the other .NET keys, but they have no effect.

## Several nodes

```python
conn = camusdb.connect(endpoint="http://a:5095,http://b:5095,http://c:5095", database="test")
```

- The driver learns which node leads the data of a statement, and sends the statement there. Until
  then, it uses the next node in turn. See [Learned routing](routing.md).
- A transaction stays on the node where it began.
- When a node does not answer, the driver raises an `OperationalError` and skips that node for 30
  seconds. The driver does not send the request again. The error code tells you if the request was
  sent. See [Connection failures](errors.md#connection-failures).
