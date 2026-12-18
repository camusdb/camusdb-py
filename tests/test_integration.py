"""End-to-end tests against a CamusDB server. Run with CAMUSDB_TEST_ENDPOINT=http://localhost:5095."""

import asyncio
import datetime as dt
import decimal
import uuid

import pytest

import camusdb
from camusdb import ColumnType, ObjectId, Typed, codes

pytestmark = pytest.mark.integration

UTC = dt.timezone.utc


def test_ping(conn):
    assert conn.ping()


def test_every_type_round_trips(conn, table):
    row = {
        "id": ObjectId.generate(),
        "name": "T-800",
        "year": -(2**62),
        "price": 10.25,
        "score": Typed(9.5, ColumnType.FLOAT32),
        "total": decimal.Decimal("12345678901234567890.123456789"),
        "enabled": True,
        "ref": uuid.uuid4(),
        "payload": b"\x00\xde\xad\xbe\xef",
        "day": dt.date(2026, 5, 1),
        "seen": dt.datetime(2026, 5, 1, 12, 30, 15, 123456, tzinfo=UTC),
        "tags": [1, 2, 3],
    }
    columns = ", ".join(row)
    placeholders = ", ".join("@" + key for key in row)
    cur = conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", row)
    assert cur.rowcount == 1
    conn.commit()

    cur = conn.execute(f"SELECT {columns} FROM {table} WHERE id = @id", {"id": row["id"]})
    assert [d[0] for d in cur.description] == list(row)
    assert cur.description[1][1] == camusdb.STRING
    assert cur.description[2][1] == camusdb.NUMBER
    assert cur.description[9][1] == camusdb.DATETIME
    got = cur.fetchone()
    assert got == (
        str(row["id"]),
        "T-800",
        -(2**62),
        10.25,
        9.5,
        row["total"],
        True,
        row["ref"],
        row["payload"],
        row["day"],
        row["seen"],
        [1, 2, 3],
    )
    assert cur.fetchone() is None


def test_nulls(conn, table):
    conn.execute(
        f"INSERT INTO {table} (id, name, year, ref, tags) VALUES (GEN_ID(), @name, @year, @ref, @tags)",
        {"name": "nothing", "year": None, "ref": None, "tags": None},
    )
    assert conn.execute(f"SELECT year, ref, tags FROM {table}").fetchall() == [(None, None, None)]


def test_returning(conn, table):
    cur = conn.execute(
        f"INSERT INTO {table} (id, name, year) VALUES (GEN_ID(), @name, @year) RETURNING id, year * 2 AS doubled",
        {"name": "R2-D2", "year": 1977},
    )
    assert cur.rowcount == 1
    assert [d[0] for d in cur.description] == ["id", "doubled"]
    generated, doubled = cur.fetchone()
    assert len(generated) == 24
    assert doubled == 3954


def test_commit_and_rollback(endpoint, database, table):
    with camusdb.connect(endpoint=endpoint, database=database) as a:
        a.execute(f"INSERT INTO {table} (id, name) VALUES (GEN_ID(), 'kept')")
        a.commit()
        a.execute(f"INSERT INTO {table} (id, name) VALUES (GEN_ID(), 'dropped')")
        assert a.in_transaction
        a.rollback()
        assert not a.in_transaction
        assert a.execute(f"SELECT name FROM {table}").fetchall() == [("kept",)]


def test_a_failed_statement_aborts_the_transaction(conn, table):
    conn.execute(f"INSERT INTO {table} (id, name) VALUES (GEN_ID(), 'one')")
    with pytest.raises(camusdb.ProgrammingError) as info:
        conn.execute("SELECT * FROM table_that_does_not_exist")
    assert info.value.code == codes.TABLE_DOESNT_EXIST
    with pytest.raises(camusdb.InternalError):
        conn.execute("SELECT 1")
    conn.rollback()
    # The insert was part of the failed transaction.
    assert conn.execute(f"SELECT name FROM {table}").fetchall() == []


def test_duplicate_primary_key_is_an_integrity_error(conn, table):
    oid = ObjectId.generate()
    conn.autocommit = True
    conn.execute(f"INSERT INTO {table} (id, name) VALUES (@id, 'a')", {"id": oid})
    with pytest.raises(camusdb.IntegrityError):
        conn.execute(f"INSERT INTO {table} (id, name) VALUES (@id, 'b')", {"id": oid})


def test_value_too_long_is_a_data_error(conn, table):
    conn.autocommit = True
    with pytest.raises(camusdb.DataError) as info:
        conn.execute(f"INSERT INTO {table} (id, name) VALUES (GEN_ID(), @name)", {"name": "x" * 65})
    assert info.value.code == codes.VALUE_TOO_LONG


def test_syntax_error(conn):
    with pytest.raises(camusdb.ProgrammingError):
        conn.execute("SELEC 1")


def test_transaction_block_with_options(conn, table):
    conn.autocommit = True
    with conn.transaction(isolation_level="read committed", locking="optimistic"):
        conn.execute(f"INSERT INTO {table} (id, name) VALUES (GEN_ID(), 'opt')")
        assert conn.in_transaction
    assert not conn.in_transaction
    assert conn.execute(f"SELECT name FROM {table}").fetchall() == [("opt",)]


def test_run_transaction(conn, table):
    conn.autocommit = True

    def transfer(c):
        c.execute(f"INSERT INTO {table} (id, name, year) VALUES (GEN_ID(), 'acct', 100)")
        return c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    assert camusdb.run_transaction(conn, transfer) == 1


def test_executemany(conn, table):
    cur = conn.cursor()
    cur.executemany(
        f"INSERT INTO {table} (id, name, year) VALUES (GEN_ID(), @name, @year)",
        [{"name": f"r{i}", "year": 1900 + i} for i in range(5)],
    )
    assert cur.rowcount == 5
    conn.commit()
    assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (5,)


def test_stream(conn, table):
    conn.autocommit = True
    cur = conn.cursor()
    cur.executemany(
        f"INSERT INTO {table} (id, name, year) VALUES (GEN_ID(), @name, @year)",
        [{"name": f"r{i}", "year": i} for i in range(50)],
    )
    rows = list(
        cur.stream(f"SELECT name, year FROM {table} WHERE year >= @min ORDER BY year", {"min": 10})
    )
    assert len(rows) == 40
    assert rows[0] == ("r10", 10)
    assert [d[0] for d in cur.description] == ["name", "year"]
    assert cur.rowcount == 40


def test_stream_returning(conn, table):
    conn.autocommit = True
    rows = list(
        conn.cursor().stream(
            f"INSERT INTO {table} (id, name) VALUES (GEN_ID(), 'a'), (GEN_ID(), 'b') RETURNING name"
        )
    )
    assert sorted(rows) == [("a",), ("b",)]


def test_insert_route(conn, table):
    cur = conn.cursor()
    assert (
        cur.insert(table, {"id": ObjectId.generate(), "name": "typed", "year": 2001, "tags": [7]})
        == 1
    )
    conn.commit()
    assert conn.execute(f"SELECT name, year, tags FROM {table}").fetchone() == ("typed", 2001, [7])


def test_show_and_explain_use_the_query_route(conn, table):
    tables = [row[0] for row in conn.execute("SHOW TABLES").fetchall()]
    assert table in tables
    assert conn.execute(f"EXPLAIN SELECT * FROM {table}").description is not None
    assert conn.execute(f"DESCRIBE {table}").fetchall()


def test_ddl_inside_a_transaction_does_not_open_one(conn, table):
    conn.execute(f"CREATE INDEX idx_{table}_year ON {table} (year)")
    assert not conn.in_transaction


def test_truncate(conn, table):
    conn.autocommit = True
    conn.execute(f"INSERT INTO {table} (id, name) VALUES (GEN_ID(), 'gone')")
    conn.execute(f"TRUNCATE {table}")
    assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)


def test_branches(endpoint, database, table):
    branch = f"{database}_branch"
    with camusdb.connect(endpoint=endpoint, database=database, autocommit=True) as conn:
        conn.execute(f"INSERT INTO {table} (id, name) VALUES (GEN_ID(), 'parent row')")
        conn.create_branch(branch, if_not_exists=True)
        try:
            assert branch in [b.database for b in conn.show_branches()]
            conn.database = branch
            assert conn.execute(f"SELECT name FROM {table}").fetchall() == [("parent row",)]
            ancestors = conn.show_ancestors()
            assert database in [b.database for b in ancestors]
        finally:
            conn.drop_database(branch)


def test_an_admin_connection_needs_no_database(endpoint, database):
    branch = f"{database}_admin"
    other = f"{database}_other"
    with camusdb.connect(endpoint=endpoint, autocommit=True) as admin:
        admin.create_branch(branch, database)
        try:
            admin.create_database(other)
            assert branch in [b.database for b in admin.show_branches(database)]
            assert database in [b.database for b in admin.show_ancestors(branch)]
            with pytest.raises(camusdb.ProgrammingError, match=r"a database is required$"):
                admin.cursor().insert("robots", {"name": "T-800"})
            admin.drop_database(other)
        finally:
            admin.drop_database(branch)


@pytest.mark.parametrize("autocommit", [False, True])
def test_a_connection_without_a_database_runs_server_level_statements(
    endpoint, database, table, autocommit
):
    with camusdb.connect(endpoint=endpoint, autocommit=autocommit) as conn:
        rows = conn.execute("SHOW DATABASES").fetchall()
        assert any(database in row for row in rows)
        assert not conn.in_transaction

        # The server, not the driver, refuses a table read with no database.
        with pytest.raises(camusdb.ProgrammingError) as info:
            conn.execute(f"SELECT * FROM {table}")
        assert info.value.code == codes.INVALID_INPUT


def test_create_table_as_select_reports_the_copied_rows(conn, table):
    conn.autocommit = True
    for name in ("a", "b", "c"):
        conn.execute(f"INSERT INTO {table} (id, name) VALUES (GEN_ID(), @name)", {"name": name})
    copy = f"{table}_copy"
    cur = conn.execute(f"CREATE TABLE {copy} AS SELECT id, name FROM {table}")
    try:
        assert cur.rowcount == 3
        assert cur.warning is None
    finally:
        conn.execute(f"DROP TABLE {copy}")


def test_create_database_if_not_exists_is_idempotent(conn):
    conn.create_database(if_not_exists=True)
    with pytest.raises(camusdb.ProgrammingError) as info:
        conn.create_database()
    assert info.value.code == codes.DATABASE_ALREADY_EXISTS


@pytest.mark.anyio
async def test_async_round_trip(endpoint, database, table):
    import camusdb.aio

    async with await camusdb.aio.connect(endpoint=endpoint, database=database) as conn:
        cur = conn.cursor()
        await cur.executemany(
            f"INSERT INTO {table} (id, name, year) VALUES (GEN_ID(), @name, @year)",
            [{"name": "a", "year": 1}, {"name": "b", "year": 2}],
        )
        await conn.commit()
        cur = await conn.execute(f"SELECT name, year FROM {table} ORDER BY year")
        assert [row async for row in cur] == [("a", 1), ("b", 2)]

        streamed = [
            row async for row in conn.cursor().stream(f"SELECT name FROM {table} ORDER BY year")
        ]
        assert streamed == [("a",), ("b",)]

        with pytest.raises(camusdb.ProgrammingError):
            await conn.execute("SELECT * FROM missing_table")
        with pytest.raises(camusdb.InternalError):
            await conn.execute("SELECT 1")
        await conn.rollback()

        async def count(c):
            return (await (await c.execute(f"SELECT COUNT(*) FROM {table}")).fetchone())[0]

        conn.autocommit = True
        assert await camusdb.aio.run_transaction(conn, count) == 2
        assert await conn.ping()


def test_commit_timestamp(endpoint, database, table):
    name = "c_" + uuid.uuid4().hex[:10]
    with camusdb.connect(endpoint=endpoint, database=database, autocommit=True) as conn:
        conn.execute(f"CREATE TABLE {name} (id INT64 PRIMARY KEY NOT NULL, n INT64)")
        seen = []
        for n in range(3):
            with conn.transaction():
                conn.execute(f"UPSERT INTO {name} (id, n) VALUES (1, @n)", {"n": n})
            seen.append(conn.commit_timestamp)
        if seen[0] is None:
            pytest.skip("the server is older than the commit timestamp (0.18.4)")
        # Each transaction wrote the same row, so the commits are in this order.
        assert seen == sorted(seen)
        assert len(set(seen)) == 3

        with conn.transaction():
            conn.execute(f"SELECT n FROM {name}")
        assert conn.commit_timestamp is None

    async def run():
        import camusdb.aio

        async with await camusdb.aio.connect(endpoint=endpoint, database=database) as conn:
            await conn.execute(f"UPDATE {name} SET n = 9 WHERE id = 1")
            await conn.commit()
            return conn.commit_timestamp

    assert asyncio.run(run()) > seen[-1]


def test_ddl_in_a_transaction(endpoint, database):
    """With transactional_ddl_enabled on, the rollback undoes the table. With it off, the table stays."""
    kept, undone = ("d_" + uuid.uuid4().hex[:10] for _ in range(2))
    with camusdb.connect(endpoint=endpoint, database=database, autocommit=True) as conn:
        with conn.transaction():
            conn.execute(f"CREATE TABLE {kept} (id INT64 PRIMARY KEY NOT NULL)")
            conn.execute(f"INSERT INTO {kept} (id) VALUES (1)")
        assert conn.execute(f"SELECT id FROM {kept}").fetchall() == [(1,)]

        with pytest.raises(ZeroDivisionError), conn.transaction():
            conn.execute(f"CREATE TABLE {undone} (id INT64 PRIMARY KEY NOT NULL)")
            conn.execute(f"INSERT INTO {undone} (id) VALUES (1)")
            raise ZeroDivisionError
        try:
            # Setting off: the table is there, but its row rolled back.
            assert conn.execute(f"SELECT id FROM {undone}").fetchall() == []
        except camusdb.ProgrammingError as exc:
            assert exc.code == codes.TABLE_DOESNT_EXIST


def test_refresh_materialized_view(endpoint, database):
    name = "m_" + uuid.uuid4().hex[:10]
    with camusdb.connect(endpoint=endpoint, database=database) as conn:
        conn.execute(f"CREATE TABLE {name} (id INT64 PRIMARY KEY NOT NULL)")
        conn.execute(f"CREATE MATERIALIZED VIEW {name}_mv AS SELECT id FROM {name}")
        conn.execute(f"INSERT INTO {name} (id) VALUES (1)")
        conn.commit()
        conn.execute(f"REFRESH MATERIALIZED VIEW {name}_mv")
        assert not conn.in_transaction
        assert conn.execute(f"SELECT id FROM {name}_mv").fetchall() == [(1,)]


def test_node_stats(conn):
    stats = conn.node_stats(conn.endpoints[0])
    assert stats.address == conn.endpoints[0]
    assert stats.node.version
    assert stats.data_volume is not None
    assert stats.data_volume.total_bytes > 0
    assert stats.cpu.processor_count > 0


def test_backups(conn):
    """A full backup, an incremental on it, and the chain. Needs a server with kahuna.backup_dir."""
    try:
        full = conn.backups.take_full()
    except camusdb.Error as exc:
        if exc.code == codes.BACKUP_NOT_CONFIGURED:
            pytest.skip("the server has no kahuna.backup_dir")
        # With authentication off, the server accepts backup calls from loopback only. Under Docker
        # port mapping, the server does not see the client as loopback.
        if exc.code == codes.INSUFFICIENT_PRIVILEGE:
            pytest.skip(f"the server refuses backup calls from this client: {exc.message}")
        raise
    assert full.type == "Full"
    assert full.created_at is not None

    incremental = conn.backups.take_incremental(full.backup_id)
    assert incremental.parent_backup_id == full.backup_id or incremental.was_substituted

    ids = [backup.backup_id for backup in conn.backups.list()]
    assert full.backup_id in ids
    assert incremental.backup_id in ids

    chain = conn.backups.chain(incremental.backup_id)
    assert chain[-1].backup_id == incremental.backup_id
    assert chain[0].min_recoverable_physical_ms is not None

    preview = conn.backups.preview_garbage_collection()
    assert preview.applied is False


def test_upsert(endpoint, database):
    name = "u_" + uuid.uuid4().hex[:10]
    with camusdb.connect(endpoint=endpoint, database=database, autocommit=True) as conn:
        conn.execute(f"CREATE TABLE {name} (k STRING(16) PRIMARY KEY NOT NULL, n INT64 NOT NULL)")
        assert conn.execute(f"UPSERT INTO {name} (k, n) VALUES ('a', 1)").rowcount == 1
        cur = conn.execute(f"UPSERT INTO {name} (k, n) VALUES ('a', 7) RETURNING n")
        assert cur.fetchall() == [(7,)]
        assert list(conn.cursor().stream(f"UPSERT INTO {name} (k, n) VALUES ('b', 2)")) == []
        assert conn.execute(f"SELECT k, n FROM {name} ORDER BY k").fetchall() == [
            ("a", 7),
            ("b", 2),
        ]


def test_jsonb(endpoint, database):
    name = "j_" + uuid.uuid4().hex[:10]
    with camusdb.connect(endpoint=endpoint, database=database, autocommit=True) as conn:
        conn.execute(f"CREATE TABLE {name} (id INT64 PRIMARY KEY NOT NULL, doc JSONB)")
        conn.execute(f"CREATE INDEX {name}_gin ON {name} USING GIN (doc)")
        documents = [
            {"kind": "login", "user": {"id": 7}, "price": decimal.Decimal("2.50")},
            Typed("null", ColumnType.JSONB),
            Typed('"abc"', ColumnType.JSONB),
            None,
        ]
        for i, doc in enumerate(documents):
            conn.execute(f"INSERT INTO {name} (id, doc) VALUES (@id, @doc)", {"id": i, "doc": doc})

        cur = conn.execute(f"SELECT doc FROM {name} ORDER BY id")
        assert cur.description[0][1] == ColumnType.JSONB
        assert cur.fetchall() == [
            ('{"kind": "login", "user": {"id": 7}, "price": 2.50}',),
            ("null",),
            ('"abc"',),
            (None,),
        ]
        streamed = list(conn.cursor().stream(f"SELECT doc FROM {name} ORDER BY id"))
        assert [row[0] for row in streamed] == [
            '{"kind": "login", "user": {"id": 7}, "price": 2.50}',
            "null",
            '"abc"',
            None,
        ]

        cur = conn.execute(
            f"SELECT id, doc -> 'user' ->> 'id' FROM {name} WHERE doc @> @filter",
            {"filter": {"kind": "login"}},
        )
        assert cur.fetchall() == [(0, "7")]

        cur = conn.execute(
            f"UPDATE {name} SET doc = @doc WHERE id = 1 RETURNING doc",
            {"doc": Typed("null", ColumnType.JSONB)},
        )
        assert cur.fetchall() == [("null",)]


def test_interval(endpoint, database):
    started = dt.datetime(2024, 1, 31, 10, 0, 0, tzinfo=dt.timezone.utc)
    finished = dt.datetime(2024, 2, 1, 13, 30, 15, 250_000, tzinfo=dt.timezone.utc)
    span = dt.timedelta(days=1, hours=2, minutes=3, seconds=4, microseconds=123_457)
    name = "i_" + uuid.uuid4().hex[:10]
    with camusdb.connect(endpoint=endpoint, database=database, autocommit=True) as conn:
        cur = conn.execute(
            "SELECT CAST(@span AS interval) AS span, "
            "CAST(@finished AS datetime) - CAST(@started AS datetime) AS elapsed, "
            "age(CAST('2001-04-10' AS date), CAST('1957-06-13' AS date)) AS age, "
            "CAST(@started AS datetime) + CAST(@span AS interval) AS moved, "
            "CAST(@interval AS interval) AS months",
            {
                "span": span,
                "started": started,
                "finished": finished,
                "interval": camusdb.Interval(14, -3, 5_000_000),
            },
        )
        assert cur.description[0][1] == ColumnType.STRING
        row = cur.fetchone()
        assert row[0] == "P1DT2H3M4.123457S"
        assert camusdb.Interval.parse(row[0]).to_timedelta() == span
        assert camusdb.Interval.parse(row[1]).to_timedelta() == finished - started
        assert camusdb.Interval.parse(row[2]) == camusdb.Interval(525, 27, 0)
        assert row[3] == started + span
        assert camusdb.Interval.parse(row[4]) == camusdb.Interval(14, -3, 5_000_000)

        streamed = list(
            conn.cursor().stream(
                "SELECT CAST(@a AS interval) * 1.5, -CAST(@a AS interval)",
                {"a": dt.timedelta(days=1, hours=2)},
            )
        )
        assert streamed == [("P1DT15H", "P-1DT-2H")]

        conn.execute(
            f"CREATE TABLE {name} (id INT64 PRIMARY KEY NOT NULL, name STRING NOT NULL, "
            "started DATETIME NOT NULL, finished DATETIME NOT NULL)"
        )
        for i, (job, length) in enumerate(
            [("short", dt.timedelta(minutes=5)), ("long", dt.timedelta(hours=3))]
        ):
            conn.execute(
                f"INSERT INTO {name} (id, name, started, finished) "
                "VALUES (@id, @name, @started, @finished)",
                {"id": i, "name": job, "started": started, "finished": started + length},
            )
        cur = conn.execute(
            f"SELECT name, finished - started FROM {name} "
            "WHERE finished - started > CAST(@limit AS interval)",
            {"limit": dt.timedelta(hours=1)},
        )
        assert cur.fetchall() == [("long", "PT3H")]


def test_interval_column_mark(endpoint, database):
    """The server marks an interval column (2026-12-16). The type and the cell stay STRING."""
    sql = (
        "SELECT CAST(@a AS interval) AS span, 'P1D' AS label, "
        "CAST(@t AS datetime) - CAST(@t AS datetime) AS zero, CAST(@t AS datetime) AS t"
    )
    parameters = {"a": dt.timedelta(hours=2), "t": dt.datetime(2024, 1, 31, tzinfo=UTC)}
    with camusdb.connect(endpoint=endpoint, database=database, autocommit=True) as conn:
        cur = conn.execute(sql, parameters)
        if cur.description[0].type_name == "STRING":
            pytest.skip("the server is older than the interval mark (2026-12-16)")
        assert [(c.type_code, c.type_name) for c in cur.description] == [
            (ColumnType.STRING, "INTERVAL"),
            (ColumnType.STRING, "STRING"),
            (ColumnType.STRING, "INTERVAL"),
            (ColumnType.DATETIME, "DATETIME"),
        ]
        assert cur.fetchone()[:3] == ("PT2H", "P1D", "PT0S")

        streaming = conn.cursor()
        assert [row[:3] for row in streaming.stream(sql, parameters)] == [("PT2H", "P1D", "PT0S")]
        assert [c.type_name for c in streaming.description] == [
            "INTERVAL",
            "STRING",
            "INTERVAL",
            "DATETIME",
        ]


def test_inline_procedure_ddl(endpoint, database):
    """CREATE PROCEDURE goes to the DDL endpoint, so it opens no implicit transaction (0.2.10)."""
    procedure = "p_" + uuid.uuid4().hex[:10]
    table = "acc_" + uuid.uuid4().hex[:10]
    with camusdb.connect(endpoint=endpoint, database=database) as conn:
        conn.execute(
            f"CREATE TABLE {table} (name STRING PRIMARY KEY NOT NULL, balance INT64 NOT NULL)"
        )
        conn.execute(f"INSERT INTO {table} (name, balance) VALUES ('a', 100), ('b', 0)")
        conn.commit()
        try:
            conn.execute(
                f"CREATE OR REPLACE PROCEDURE {procedure}(source STRING, target STRING, "
                "amount INT64) LANGUAGE csharp AS $$\n"
                f'    await Sql.Set("n", source).Set("a", amount).ExecuteAsync('
                f'"UPDATE {table} SET balance = balance - @a WHERE name = @n");\n'
                f'    await Sql.Set("n", target).Set("a", amount).ExecuteAsync('
                f'"UPDATE {table} SET balance = balance + @a WHERE name = @n");\n'
                "$$"
            )
        except camusdb.Error as exc:
            if exc.code == codes.INLINE_FUNCTIONS_DISABLED:
                pytest.skip("the server has inline_procedures_enabled off")
            if exc.code == codes.SQL_SYNTAX_ERROR:
                pytest.skip("the server is older than inline procedures (0.20.1)")
            raise
        assert not conn.in_transaction
        names = [row[0] for row in conn.execute("SHOW PROCEDURES").fetchall()]
        conn.commit()
        assert procedure in names

        with camusdb.connect(endpoint=endpoint, database=database, autocommit=True) as caller:
            cur = caller.execute(
                f"CALL {procedure}(@source, @target, @amount)",
                {"source": "a", "target": "b", "amount": 30},
            )
            assert cur.rowcount == 2
            balances = caller.execute(f"SELECT name, balance FROM {table} ORDER BY name")
            assert balances.fetchall() == [("a", 70), ("b", 30)]

        conn.execute(f"DROP PROCEDURE {procedure}")
        assert not conn.in_transaction


def test_schema_edition(endpoint):
    """An edition block with the implicit transaction, then statements through ``db@v2``."""
    name = "ed_" + uuid.uuid4().hex[:10]
    with camusdb.connect(endpoint=endpoint, autocommit=True) as admin:
        admin.create_database(name)
        try:
            with camusdb.connect(endpoint=endpoint, database=name, autocommit=True) as conn:
                conn.execute("CREATE TABLE orders (id INT64 PRIMARY KEY NOT NULL, total INT64)")
                conn.execute("INSERT INTO orders (id, total) VALUES (1, 10)")

            with camusdb.connect(endpoint=endpoint, database=name) as conn:
                try:
                    with conn.transaction():
                        conn.execute("BEGIN EDITION 'v2'")
                        conn.execute(
                            "ALTER TABLE orders ADD COLUMN region STRING NOT NULL USING ('unknown')"
                        )
                        conn.execute("ALTER TABLE orders RENAME TO customer_orders")
                except camusdb.Error as exc:
                    if exc.code in (codes.SQL_SYNTAX_ERROR, "CADB0856"):
                        pytest.skip(f"the server has no schema editions: {exc.message}")
                    raise

            edition = f"{name}@v2"
            with camusdb.connect(endpoint=endpoint, database=edition, autocommit=True) as v2:
                rows = v2.execute("SELECT id, total, region FROM customer_orders").fetchall()
                assert rows == [(1, 10, "unknown")]
                for call in (v2.create_database, v2.drop_database):
                    with pytest.raises(camusdb.ProgrammingError, match="names a schema edition"):
                        call()
            with camusdb.connect(endpoint=endpoint, database=name, autocommit=True) as old:
                assert old.execute("SELECT id, total FROM orders").fetchall() == [(1, 10)]

            cur = admin.execute(f"ALTER DATABASE {name} ROLLBACK EDITION 'v2'")
            assert "region" in (cur.warning or "")
        finally:
            admin.drop_database(name)
