# Queries

## Parameters

Write a placeholder as `@name`, and give the values in a dictionary:

```python
conn.execute(
    "SELECT * FROM robots WHERE year = @year AND name = @name", {"year": 1984, "name": "T-800"}
)
```

The driver never puts a value into the SQL text. The server receives each value with its type.

## Types

| Python | CamusDB |
| --- | --- |
| `None` | `NULL` |
| `bool` | `BOOL` |
| `int` | `INT64` |
| `float` | `FLOAT64` |
| `decimal.Decimal` | `NUMERIC` |
| `str` | `STRING` or `OID` |
| `bytes` | `BYTES` |
| `datetime.date` | `DATE` |
| `datetime.datetime` | `DATETIME`, in UTC. A datetime with no time zone is taken as UTC. |
| `uuid.UUID` | `UUID` |
| `list`, `tuple` | `ARRAY` |
| `dict` | `JSONB`. See [JSONB](#jsonb). |
| `datetime.timedelta`, `camusdb.Interval` | `STRING` that holds interval text. See [INTERVAL](#interval). |

Results come back with the same Python types. An `OID` comes back as a `str`, and a `FLOAT32` comes
back as a `float`.

When the Python type is not enough, wrap the value in `Typed`:

```python
from camusdb import ColumnType, Typed

conn.execute(
    "INSERT INTO m (id, score, tags) VALUES (GEN_ID(), @score, @tags)",
    {
        "score": Typed(9.5, ColumnType.FLOAT32),
        # An empty array needs a type.
        "tags": Typed([], ColumnType.ARRAY, element_type=ColumnType.INT64),
    },
)
```

To make a new object id in Python, use `camusdb.ObjectId.generate()`.

`inf`, `-inf` and `nan` are float values too. JSON has no number for them, so the driver sends a
`FLOAT64` or `FLOAT32` parameter with one of these values as the string `"Infinity"`, `"-Infinity"` or
`"NaN"`. In a `FLOAT64` or `FLOAT32` cell or array element, the driver reads these three strings as
the float value. Any other string stays a `str`. A server that is older than the PostgreSQL float
rule cannot return these values, and it refuses them in a parameter.

## INTERVAL

An interval is a span of months, days and microseconds, as in PostgreSQL. The server must be from
2026-11-13 or later. An interval is a value of an expression only: no column, array element or
stored value can be an interval. Use it for date arithmetic, for example
`created > now() - INTERVAL '7 days'` or `finished - started`.

- A result interval comes back as ISO-8601 text (`P1DT2H`, `P-7D`, `PT0S`) in a `STRING` column, so
  the cell is a `str`.
- The server marks an interval column (server from 2026-12-16). For such a column,
  `cur.description[i].type_name` is `"INTERVAL"`. The `type_code` stays `ColumnType.STRING`, and the
  cell stays a `str`. For a string column, and for each column from an older server, `type_name` is
  `"STRING"`. The mark lets code find the cells to give to `Interval.parse()`.
- `camusdb.Interval.parse(text)` reads the text. An `Interval` has the `months`, `days` and
  `microseconds` parts. `str()` gives the ISO-8601 text.
- `Interval.to_timedelta()` gives a `datetime.timedelta`. A `timedelta` has no months, so an interval
  with a month part (for example from `age(a, b)`) causes a `ValueError`.
- A `timedelta` or an `Interval` parameter binds as its ISO-8601 text. The server does not read text
  as an interval by itself, so cast the parameter: `CAST(@p AS interval)`. The server rounds the
  seconds to a microsecond.
- The driver refuses a list of `timedelta` values, because the server has no interval elements. To
  bind the text of each element, use
  `Typed(value, ColumnType.ARRAY, element_type=ColumnType.STRING)`.
- Two `Interval` values are equal when their three parts are equal. The server compares two
  intervals by one total, where a month is 30 days, so `INTERVAL 'P1M' = INTERVAL 'P30D'` is true on
  the server.

```python
import datetime as dt

from camusdb import Interval

cur = conn.execute(
    "SELECT name, finished - started FROM jobs WHERE finished - started > CAST(@limit AS interval)",
    {"limit": dt.timedelta(hours=1)},
)
for name, length in cur:
    print(name, Interval.parse(length).to_timedelta())  # P1DT3H -> 1 day, 3:00:00
```

## JSONB

A `JSONB` column (alias `JSON`) holds one JSON document. The SQL follows PostgreSQL `jsonb`: the
operators `->`, `->>`, `@>`, `?` and the others, the `jsonb_*` functions, and GIN indexes.

- A `dict` parameter binds as `JSONB`. A `list` binds as an `ARRAY`. To bind a list as one JSON
  array document, use `Typed(value, ColumnType.JSONB)`.
- A `str` typed `ColumnType.JSONB` goes to the server as it is, and the server parses it. A plain
  `str` binds as a `STRING`.
- The server has no `ARRAY(JSONB)`, so a list of `dict` values is refused.
- Text that is not valid JSON fails with `CADB0418`. A document nested deeper than 512 levels fails
  with `CADB0419`. The driver refuses a `dict` or a `list` nested that deep with a `DataError`, before
  it sends the statement.

A `JSONB` cell comes back as a `str` in the PostgreSQL text form: one space after each `:` and each
`,`, and the keys in the stored order. Numbers keep all their digits. Use `json.loads()` to get a
`dict`, with `parse_float=decimal.Decimal` if the numbers must stay exact.

The driver does not give a `dict`, because JSON `null` and SQL `NULL` are different values. A JSON
`null` document comes back as the text `"null"`, and SQL `NULL` comes back as `None`. A server older
than this feature sends both as `None`.

`camusdb.format_jsonb(text)` gives the PostgreSQL text form of any JSON text.

```python
from camusdb import ColumnType, Typed

conn.execute("CREATE TABLE events (id OID PRIMARY KEY NOT NULL, payload JSONB NOT NULL)")
conn.execute("CREATE INDEX events_payload_gin ON events USING GIN (payload)")

conn.execute(
    "INSERT INTO events (id, payload) VALUES (GEN_ID(), @payload)",
    {"payload": {"kind": "login", "user": {"id": 7}}},
)

cur = conn.execute(
    "SELECT payload, payload -> 'user' ->> 'id' FROM events WHERE payload @> @filter",
    {"filter": Typed('{"kind": "login"}', ColumnType.JSONB)},
)
payload, user_id = cur.fetchone()  # '{"kind": "login", "user": {"id": 7}}', '7'
```

## Results

`execute()` reads all the rows into memory, and it returns the cursor:

```python
cur = conn.execute("SELECT id, name FROM robots")
cur.fetchone()
cur.fetchall()
```

- `cur.description` gives the name and the type of each column. Each entry is a
  `camusdb.ColumnDescription`: a tuple of the seven PEP 249 fields, with `name` and `type_code` as
  attributes too. From 0.2.10, each entry also has `type_name`, such as `"STRING"`, `"INT64"` or
  `"INTERVAL"`. See [INTERVAL](#interval).
- `cur.rowcount` is the number of rows that a query returned or that a write changed. For
  `CREATE TABLE ... AS SELECT`, it is the number of rows that the statement copied. For other DDL
  statements, it is 0. With a server that sends no count for DDL, it is -1.
- `cur.warning` is the warning that the server sent with the last statement, or `None`. See
  [Warnings](#warnings).

To get a generated key, add `RETURNING` to the write. `cur.lastrowid` is always `None`.

`UPSERT INTO` and `INSERT ... ON CONFLICT` are writes like `INSERT`. They take a `RETURNING` list
too.

```python
(new_id,) = conn.execute(
    "INSERT INTO robots (id, name) VALUES (GEN_ID(), @name) RETURNING id", {"name": "R2-D2"}
).fetchone()
```

## Warnings

The server can send a warning with a statement that succeeded. Today it does this for a time-travel
copy that copies no rows, because the history at that snapshot can be reclaimed already:

- `INSERT ... SELECT ... AS OF SYSTEM TIME`
- `CREATE TABLE ... AS SELECT ... AS OF SYSTEM TIME`

The driver does not raise an exception for a warning. Read it in `cur.warning`:

```python
cur = conn.execute("INSERT INTO robots_old SELECT * FROM robots AS OF SYSTEM TIME '-2h'")
if cur.warning:
    log.warning("copy: %s", cur.warning)
```

- A write and a DDL statement set `cur.warning`. A query, a streamed result and a failed statement
  set it to `None`.
- After `executemany()`, `cur.warning` is the last warning that one of the statements sent.

## Rows

A row is a tuple. To get a dictionary or a named tuple, set a row factory on the connection or on
one cursor:

```python
from camusdb.rows import dict_row, namedtuple_row

conn = camusdb.connect(..., row_factory=dict_row)
conn.execute("SELECT id, name FROM robots").fetchone()  # {'id': '6ae2...', 'name': 'T-800'}

cur = conn.cursor(row_factory=namedtuple_row)
```

## Large results

`stream()` gives the rows while they arrive, so a large result does not fill the memory:

```python
for row in conn.cursor().stream("SELECT * FROM events"):
    handle(row)
```

Read all the rows, or close the iterator, to free the connection.

## Insert without SQL

```python
conn.cursor().insert(
    "robots", {"id": camusdb.ObjectId.generate(), "name": "HAL 9000", "year": 1968}
)
```

## Inline functions

An inline function is a scalar function. Its C# body is dollar-quoted text in `CREATE FUNCTION`.
The operator deploys no DLL. The user needs the `CREATE` privilege on the database, not superuser.
The server setting `inline_functions_enabled` must be `true`.

```python
conn.execute("""
    CREATE OR REPLACE FUNCTION slugify(s STRING) RETURNS STRING LANGUAGE csharp AS $$
        return s.Trim().ToLowerInvariant().Replace(' ', '-');
    $$
""")
conn.execute("SELECT slugify(title) FROM posts").fetchall()
```

- `CREATE [OR REPLACE] FUNCTION`, `DROP FUNCTION` and `ALTER FUNCTION ... OWNER TO` are schema
  changes. `CREATE EXTENSION`, `ALTER EXTENSION` and `DROP EXTENSION` are schema changes too.
- The driver sends the body as you write it. If the body holds `$$`, use a tagged quote:
  `$fn$ ... $fn$`.
- The driver reads dollar-quoted text as one literal, so a word in the body is not a keyword.
- `SHOW FUNCTIONS` and `SHOW CREATE FUNCTION name` return rows.
- The types are `INT64`, `FLOAT64`, `FLOAT32`, `BOOL`, `STRING`, `UUID`, `BYTES`, `DATETIME`,
  `NUMERIC` and `ARRAY(E)`.

`camusdb.codes` names the error codes:

| Code | Name | When |
| --- | --- | --- |
| `CADB0838` | `INLINE_FUNCTION_COMPILE_FAILED` | The body does not compile. |
| `CADB0839` | `INLINE_FUNCTION_REFUSED` | The body uses a type or a member that is not allowed. |
| `CADB0840` | `INLINE_FUNCTION_BUDGET_EXCEEDED` | A call went over its time, memory, array or stack budget. |
| `CADB0841` | `INLINE_FUNCTIONS_DISABLED` | The feature is off. |
| `CADB0842` | `FUNCTION_ALREADY_EXISTS` | The name is taken. |
| `CADB0843` | `FUNCTION_NOT_FOUND` | No function has that name. |
| `CADB0844` | `FUNCTION_HAS_DEPENDENTS` | A view or a `CHECK` uses the function. |
| `CADB0845` | `INLINE_FUNCTION_UNAVAILABLE_ON_NODE` | This node cannot compile the function. |
| `CADB0809` | `EXTENSION_FUNCTION_FAILED` | The body threw an exception. |

The driver retries none of these errors.

## Inline procedures

An inline procedure is a procedure whose C# body is dollar-quoted text in `CREATE PROCEDURE`. It
needs server 0.20.1 or later. The user needs the `CREATE` privilege on the database. The server
setting `inline_procedures_enabled` must be `true`.

```python
conn.execute("""
    CREATE OR REPLACE PROCEDURE transfer(source STRING, target STRING, amount INT64)
    LANGUAGE csharp AS $$
        await Sql.Set("n", source).Set("a", amount)
                 .ExecuteAsync("UPDATE accounts SET balance = balance - @a WHERE name = @n");
        await Sql.Set("n", target).Set("a", amount)
                 .ExecuteAsync("UPDATE accounts SET balance = balance + @a WHERE name = @n");
    $$
""")
cur = conn.execute(
    "CALL transfer(@source, @target, @amount)",
    {"source": "alice", "target": "bob", "amount": 10},
)
print(cur.rowcount)  # The number of rows that the SQL of the body changed.
```

- `CREATE [OR REPLACE] PROCEDURE`, `DROP PROCEDURE` and `ALTER PROCEDURE ... OWNER TO` are schema
  changes. From 0.2.10, the driver sends them to the DDL endpoint. Earlier versions sent them to the
  non-query endpoint, and a server before 0.20.1 does not run them there.
- `CALL` is a write. It returns no rows, and `rowcount` is the number of rows that the body changed.
- The `@a` and `@n` names in the body belong to the SQL of the body. They are not parameters of the
  statement. The driver sends the body as you write it.
- A procedure name that is a keyword goes between backticks: ``CALL `order`(@id)``.
- `SHOW PROCEDURES` and `SHOW CREATE PROCEDURE name` return rows. Functions and procedures share one
  set of names.
- `CALL` needs the `EXECUTE` privilege: `GRANT EXECUTE ON PROCEDURE transfer TO teller`. Before a
  `GRANT`, only the owner and the superusers can call an inline procedure. A call without the
  privilege gets `CADB0517`.

Inline procedures use the compile and budget codes of inline functions (`CADB0838` to `CADB0841`),
and these codes:

| Code | Name | When |
| --- | --- | --- |
| `CADB0822` | `PROCEDURE_FAILED` | The body threw an exception. |
| `CADB0823` | `EXTENSION_CAUGHT_SQL_ERROR` | The body caught an error of its own SQL and returned. |
| `CADB0851` | `PROCEDURE_ALREADY_EXISTS` | The name is taken. |
| `CADB0852` | `PROCEDURE_OWNER_MISSING` | The owner of the procedure does not exist. A superuser fixes it with `ALTER PROCEDURE ... OWNER TO`. |

The driver retries none of these errors.
