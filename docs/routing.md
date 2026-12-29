# Learned routing

With several nodes, the driver learns which node leads the data of a statement. It sends the
statement, or the transaction that the statement begins, to that node. This removes the forwards
between nodes. It changes no result.

List the nodes in `endpoint`. No other setting is necessary:

```python
conn = camusdb.connect(endpoint="http://a:5095,http://b:5095,http://c:5095", database="test")
```

## Which statements are routed

| Statement | Where it goes |
| --- | --- |
| A query or a write on its own (autocommit) | The node that leads its data, when the driver knows it. |
| The first statement of a transaction | The same. The transaction begins there. |
| The other statements of a transaction, `commit()` and `rollback()` | The node where the transaction began. |
| DDL, `insert()`, and administration calls | The next node in turn. A transaction that begins with one of the first two begins there. |

`stream()` follows the same rules, but the server gives no advice for a stream. It uses a route that
an `execute()` of the same SQL text learned.

## Where a transaction begins

The first statement decides, so begin a transaction with a statement on the table that it uses most.

With `autocommit=False`, the first statement always begins the transaction, so nothing else changes.

A `transaction()` block sends nothing when it opens. Its first statement begins the transaction. Thus:

- `conn.transaction_id` is `None` until the first statement. `conn.in_transaction` is `True` from the
  start of the block.
- The first statement raises the error of a transaction that cannot begin. The whole block then
  fails: a later statement in it raises an error, and nothing commits.
- The transaction can see what other transactions committed between the start of the block and its
  first statement.
- A block that runs no statement sends nothing.

With one endpoint, or with `routing_mode="off"`, a `transaction()` block begins at once.

## How it works

1. The driver asks for advice with each query and each write, also in a transaction. The advice does
   not move that transaction. It decides where the next one begins.
2. The reply names the node that leads the data and the node that answered. The driver knows which
   endpoint it called, so it learns which endpoint reaches which node.
3. The next runs of the same SQL text go to the leader.

The rules:

- **Only listed endpoints.** The driver sends requests only to the endpoints in `endpoint`. A reply
  cannot add an address.
- **A node is a destination after it answered once.** Until then, statements go to each node in turn.
- **A route is for one database and one exact SQL text.** Use parameters, so that the text stays the
  same.
- **A route has a short life.** It ends after the shorter of the server's time and
  `routing_max_hint_age_ms`. Each reply renews it.
- **A load balancer is not a destination.** When an endpoint answers as a different node, the driver
  does not route to it for 60 seconds. The endpoint still gets statements in turn.
- **A node that does not answer is skipped.** Routing adds no retry. See
  [Several nodes](connecting.md#several-nodes).
- **The memory is limited.** The driver keeps at most 4096 routes and 4 MiB. Connections with the same
  endpoints and routing settings share them.

A server from before 2026-12-23 does not say which node answered. The driver then learns nothing,
unless you set `routing_nodes`.

## Settings

| Keyword | Connection-string key | Default | What it does |
| --- | --- | --- | --- |
| `routing_mode` | `RoutingMode` | `"auto"` | See the next table. |
| `routing_nodes` | `RoutingNodes` | learned | The map from node identities to endpoints. |
| `routing_max_hint_age_ms` | `RoutingMaxHintAge` | `5000` | The longest time to use a route, in milliseconds. |

| `routing_mode` | Routing is on when |
| --- | --- |
| `"auto"` | There are two or more different endpoints: those in `routing_nodes`, or those in `endpoint` when there is no `routing_nodes`. |
| `"learned"` | `routing_nodes` has one or more endpoints. Without `routing_nodes`, it is the same as `"auto"`. |
| `"off"` | Never. Each statement and each transaction goes to the next node in turn. |

Up to version 0.2.10, the driver ignored these connection-string keys and never routed. Set
`routing_mode="off"` to keep that behavior.

To write the map yourself, set `routing_nodes`. The driver then uses it as it is and learns no
identities:

```python
conn = camusdb.connect(
    endpoint="http://a:5095,http://b:5095",
    database="test",
    routing_nodes={"camus-a:7070": "http://a:5095", "camus-b:7070": "http://b:5095"},
)
```

- The identity of a node is its Raft address, `host:port`.
- The driver ignores an entry whose address is not in `endpoint`.
- In a connection string, put the value in quotes:
  `RoutingNodes='camus-a:7070=http://a:5095,camus-b:7070=http://b:5095'`.
