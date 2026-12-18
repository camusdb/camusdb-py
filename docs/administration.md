# Administration

## Databases and branches

```python
conn.ping()  # True when the server answers
conn.create_database("shop", if_not_exists=True)
conn.drop_database("shop")

conn.create_branch("shop_test", source="shop")  # a copy of "shop" that shares its storage
conn.show_branches("shop")
conn.show_ancestors("shop_test")

conn.database = "shop_test"  # use another database on this connection
```

Without a name, these methods use the connection's database.

`create_database()`, `drop_database()` and `create_branch()` take the name of a database, not of a
[schema edition](schema-editions.md). From 0.2.10, a name such as `shop@v2` raises
`ProgrammingError` with the code `CADB0400` before the driver sends anything. To keep the old name of
a renamed database, see [Database aliases](schema-editions.md#database-aliases).

### A connection without a database

A connection that only creates, branches, drops or lists databases by name does not need
`database`. Connect with `endpoint` only:

```python
with camusdb.connect(endpoint="http://localhost:5095", autocommit=True) as admin:
    # or: camusdb.connect("Endpoint=http://localhost:5095", autocommit=True)
    admin.create_database("shop", if_not_exists=True)
    admin.create_branch("shop_test", source="shop")
    admin.drop_database("shop_test")
```

On such a connection, `ping()`, `node_stats()` and `backups` also work. `conn.database` is an empty
string.

A SQL statement (`execute`, `executemany`, `stream`) goes to the server with an empty database. The
server decides what to do with it:

- It runs a statement that needs no database, such as `SHOW DATABASES`, `CREATE DATABASE`,
  `SHOW USERS`, `GRANT` and `SET CLUSTER SETTING`.
- It refuses a statement that reads or writes a table with `CADB0400` `DatabaseName is required`.

```python
with camusdb.connect(endpoint="http://localhost:5095") as admin:
    admin.execute("CREATE DATABASE shop")
    admin.execute("GRANT SELECT ON shop.* TO app")
    print(admin.execute("SHOW DATABASES").fetchall())
```

A transaction belongs to a database. Thus a connection without a database begins no implicit
transaction, also when `autocommit` is off. Each statement then runs on its own, and `commit()` has
nothing to commit.

These calls always need a database. They raise `ProgrammingError` `a database is required` (code
`CADB0400`) before the driver sends anything:

- `insert()`,
- `transaction()`,
- `create_database()`, `drop_database()`, `show_branches()` and `show_ancestors()` with no name, and
  `create_branch()` with no `source`.

Set `conn.database = "name"` to use a database.

Up to 0.2.4, `connect()` raised `a database is required` without `database`. Admin code had to name
some database, which the admin calls did not use. From 0.2.5 to 0.2.7, each SQL statement raised the
same error before the driver sent it, so a connection without a database could not run
`SHOW DATABASES`.

## Node statistics

`node_stats()` gives the disk, CPU and memory of one node:

```python
stats = conn.node_stats()
print(stats.data_volume.available_bytes, stats.cpu.process_cpu_percent)
```

Each node gives only its own statistics. To see all the nodes, call `conn.node_stats(endpoint)` for
each one in `conn.endpoints`.

A value that the node could not read is `-1`. `stats.errors` tells you why.

With authentication on, the user must be a superuser or have the `MONITOR` privilege.

## Backups

`conn.backups` takes and manages backups while the server runs:

```python
full = conn.backups.take_full()
incremental = conn.backups.take_incremental(full.backup_id)  # only the changes since `full`

conn.backups.list()  # all the backups
conn.backups.chain(incremental.backup_id)  # the backups that a restore needs

conn.backups.preview_garbage_collection()  # what the cleanup would delete
conn.backups.collect_garbage()  # delete old backups now
```

- A backup has all the databases on the server, not only the connection's database.
- The server must have a backup directory (`kahuna.backup_dir`).
- With authentication on, the user must be a superuser. With authentication off, the server accepts
  backup calls from the same machine only.
- If an incremental backup is not possible, the server takes a full backup. Then
  `backup.was_substituted` is `True`.
- In a cluster, `take_coordinated()` takes one consistent backup of all the nodes. Set
  `backup_endpoint` to the coordinator node.

The driver cannot restore a backup. See the server's documentation for restores.
