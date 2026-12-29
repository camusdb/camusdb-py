"""Learned routing: which node a statement goes to, and what the driver learns from each reply."""

import itertools
import json

import httpx
import pytest

import camusdb
import camusdb.aio
from camusdb._config import build_config
from camusdb._endpoints import EndpointPool
from camusdb._routing import NodeIdentities, RouteCache, StatementRouter
from camusdb._sql import StatementKind

SQL = "UPDATE t SET a = 1 WHERE id = @id"
KEY = ("db", SQL, StatementKind.NON_QUERY)

_clusters = itertools.count()


def prefer(leader, answering=None, **changes):
    advice = {
        "version": 1,
        "disposition": "prefer",
        "preferredNodeId": leader,
        "reuseScope": "statementParametersIndependent",
        "dependencyToken": "token",
        "maxAgeMs": 5000,
        "provenance": "placementHint",
        "reason": "singleTableHash",
        "answeringNodeId": answering,
    }
    return {"status": "ok", "routing": {**advice, **changes}}


def clear(answering=None):
    return {
        "status": "ok",
        "routing": {
            "version": 1,
            "disposition": "clear",
            "maxAgeMs": 0,
            "reason": "ineligible",
            "answeringNodeId": answering,
        },
    }


class Deployment:
    """A pool and a router on a clock that the test moves."""

    def __init__(self, *endpoints, nodes=None):
        self.now = 0.0
        self.pool = EndpointPool(endpoints)
        self.router = StatementRouter(self.pool, nodes, 5000)
        self.router.clock = lambda: self.now

    def select(self, key=KEY):
        return self.router.select(key)[0]

    def reply(self, endpoint, body, key=KEY):
        _, revision = self.router.select(key)
        self.router.learn(key, endpoint, body, revision)


class TestRouter:
    def test_a_node_is_a_destination_after_it_answered_once(self):
        d = Deployment("http://a", "http://b")
        d.reply("http://a", prefer("node-b", "node-a"))
        assert d.select() is None

        # Any reply of the node teaches its identity, also one for a different statement.
        d.reply("http://b", clear("node-b"), key=("db", "SELECT 1", StatementKind.QUERY))
        assert d.select() == "http://b"

    def test_a_route_belongs_to_one_database_text_and_kind(self):
        d = Deployment("http://a", "http://b")
        d.reply("http://b", prefer("node-b", "node-b"))
        assert d.select() == "http://b"
        assert d.select(("other", SQL, StatementKind.NON_QUERY)) is None
        assert d.select(("db", SQL.lower(), StatementKind.NON_QUERY)) is None
        assert d.select(("db", SQL, StatementKind.QUERY)) is None

    def test_a_clear_removes_the_route(self):
        d = Deployment("http://a", "http://b")
        d.reply("http://b", prefer("node-b", "node-b"))
        d.reply("http://b", clear("node-b"))
        assert d.select() is None
        assert len(d.router.routes) == 0

    @pytest.mark.parametrize(("max_age", "end"), [(2000, 2.0), (60_000, 5.0)])
    def test_a_route_ends_after_the_shorter_time(self, max_age, end):
        d = Deployment("http://a", "http://b")
        d.reply("http://b", prefer("node-b", "node-b", maxAgeMs=max_age))
        d.now = end - 0.001
        assert d.select() == "http://b"
        d.now = end
        assert d.select() is None

    def test_a_load_balancer_is_not_a_destination(self):
        d = Deployment("http://lb", "http://b")
        d.reply("http://lb", prefer("node-a", "node-a"))
        assert d.select() == "http://lb"

        d.reply("http://lb", prefer("node-c", "node-c"))
        assert d.select() is None
        # Each change starts the 60 seconds again.
        d.now = 59.0
        d.reply("http://lb", prefer("node-a", "node-a"))
        d.now = 61.0
        d.reply("http://lb", prefer("node-a", "node-a"))
        assert d.select() is None

    def test_a_node_replaced_behind_its_address_is_used_again(self):
        d = Deployment("http://a", "http://b")
        d.reply("http://a", prefer("node-a", "node-a"))
        d.reply("http://a", prefer("node-a2", "node-a2"))
        d.now = 60.0
        d.reply("http://a", prefer("node-a2", "node-a2"))
        assert d.select() == "http://a"

    def test_a_paused_endpoint_is_skipped(self):
        d = Deployment("http://a", "http://b", "http://b-alias")
        d.reply("http://b", prefer("node-b", "node-b"))
        d.pool.mark_unreachable("http://b")
        assert d.select() is None
        # A second address of the same node takes its place.
        d.reply("http://b-alias", prefer("node-b", "node-b"))
        assert d.select() == "http://b-alias"

    def test_a_reply_cannot_add_an_address(self):
        d = Deployment("http://a", "http://b")
        d.reply("http://a", prefer("http://evil", "node-a"))
        d.reply("http://a", prefer("http://evil", "node-a"))
        assert d.select() is None
        # The router never learns an endpoint that is not in the pool.
        d.reply("http://evil", prefer("node-e", "node-e"))
        assert d.select() is None

    def test_a_written_map_is_used_as_it_is(self):
        d = Deployment("http://a", "http://b", nodes={"node-b": "http://b"})
        d.reply("http://a", prefer("node-b", "node-a"))
        assert d.select() == "http://b"
        d.pool.mark_unreachable("http://b")
        assert d.select() is None

        # A node that the map leaves out is never a destination, also after it answered.
        other = ("db", "DELETE FROM t", StatementKind.NON_QUERY)
        d.reply("http://a", prefer("node-a", "node-a"), key=other)
        assert d.select(other) is None

    def test_a_slow_reply_does_not_replace_a_newer_route(self):
        d = Deployment("http://a", "http://b")
        _, slow = d.router.select(KEY)
        d.reply("http://b", prefer("node-b", "node-b"))
        d.router.learn(KEY, "http://a", prefer("node-a", "node-a"), slow)
        assert d.select() == "http://b"
        d.router.learn(KEY, "http://a", clear("node-a"), slow)
        assert d.select() == "http://b"

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"routing": None},
            {"routing": "prefer"},
            {"routing": []},
            {"routing": {}},
            prefer("node-b", "node-b", version=2),
            prefer("node-b", "node-b", disposition="other"),
            prefer("node-b", "node-b", reuseScope="other"),
            prefer("node-b", "node-b", reuseScope=None),
            prefer("node-b", "node-b", maxAgeMs=0),
            prefer("node-b", "node-b", maxAgeMs=-1),
            prefer("node-b", "node-b", maxAgeMs="5000"),
            prefer("node-b", "node-b", maxAgeMs=None),
            prefer(None, "node-b"),
            prefer("", "node-b"),
            prefer(["node-b"], {"a": 1}),
        ],
    )
    def test_advice_that_is_not_usable_is_ignored(self, body):
        d = Deployment("http://a", "http://b")
        d.reply("http://b", body)
        assert d.select() is None
        assert len(d.router.routes) == 0


class TestRouteCache:
    def test_the_least_recently_used_route_goes_first(self):
        cache = RouteCache(max_entries=2)
        keys = [("db", f"SELECT {i}", StatementKind.QUERY) for i in range(3)]
        cache.learn(keys[0], "n", 10.0, 0)
        cache.learn(keys[1], "n", 10.0, 0)
        assert cache.get(keys[0], 0.0)[0] == "n"
        cache.learn(keys[2], "n", 10.0, 0)
        assert [cache.get(key, 0.0)[0] for key in keys] == ["n", None, "n"]

    def test_the_size_is_bounded_in_bytes(self):
        cache = RouteCache(max_bytes=10_000)
        for i in range(100):
            cache.learn(("db", f"{i:02}" + "x" * 1000, StatementKind.QUERY), "n", 10.0, 0)
        assert 1 <= len(cache) < 10
        assert cache._bytes <= 10_000

    def test_a_huge_statement_does_not_empty_the_cache(self):
        cache = RouteCache(max_bytes=10_000)
        cache.learn(KEY, "n", 10.0, 0)
        cache.learn(("db", "x" * 20_000, StatementKind.QUERY), "n", 10.0, 0)
        assert cache.get(KEY, 0.0)[0] == "n"
        assert len(cache) == 1

    def test_the_byte_count_returns_to_zero(self):
        cache = RouteCache()
        cache.learn(KEY, "n", 10.0, 0)
        _, revision = cache.get(KEY, 0.0)
        cache.learn(KEY, "a longer node name", 10.0, revision)
        assert cache.get(KEY, 10.0) == (None, 0)
        assert cache._bytes == 0


def test_the_first_identity_is_a_destination_at_once():
    identities = NodeIdentities()
    pool = EndpointPool(("http://a",))
    identities.observe("http://a", "node-a", 100.0)
    assert identities.endpoint_of("node-a", pool, 100.0) == "http://a"


class TestConfiguration:
    def router(self, **settings):
        settings.setdefault("endpoint", "http://a:1,http://b:1")
        return StatementRouter.for_config(build_config(None, settings))

    def test_two_endpoints_turn_routing_on(self):
        assert self.router() is not None
        assert self.router(routing_mode="learned") is not None
        assert self.router(routing_mode="off") is None

    def test_one_endpoint_is_not_a_choice(self):
        assert self.router(endpoint="http://a:1") is None
        assert self.router(endpoint="http://a:1", routing_mode="learned") is None
        assert self.router(endpoint="http://a:1,http://A:1") is None

    def test_a_written_map(self):
        one = {"node-a": "http://a:1"}
        two = {**one, "node-b": "http://b:1"}
        assert self.router(routing_nodes=one) is None
        assert self.router(routing_nodes=one, routing_mode="learned") is not None
        assert self.router(routing_nodes=two) is not None
        # A map with no usable entry is still a map, so the driver does not learn one.
        assert self.router(routing_nodes={"n": "http://other:1"}, routing_mode="learned") is None

    def test_the_connection_string(self):
        config = build_config(
            "Endpoint=http://a:1,http://b:1/;RoutingMode=Learned;RoutingMaxHintAge=250;"
            "RoutingNodes='camus-b:7070=http://B:1/, camus-a:7070 = http://a:1,"
            "camus-c:7070=http://c:1,bad,=http://a:1,empty='",
            {},
        )
        assert config.routing_mode == "learned"
        assert config.routing_max_hint_age_ms == 250
        assert config.routing_nodes == (
            ("camus-a:7070", "http://a:1"),
            ("camus-b:7070", "http://b:1"),
        )

    @pytest.mark.parametrize("nodes", [None, "", " ", {}])
    def test_no_map(self, nodes):
        config = build_config("Endpoint=http://a:1", {"routing_nodes": nodes})
        assert config.routing_nodes is None

    @pytest.mark.parametrize(
        "settings",
        [
            {"routing_mode": "sometimes"},
            {"routing_nodes": 5},
            {"routing_max_hint_age_ms": 0},
            {"routing_max_hint_age_ms": "soon"},
        ],
    )
    def test_a_bad_value_is_refused(self, settings):
        with pytest.raises(camusdb.ProgrammingError, match="routing_"):
            self.router(**settings)

    def test_equal_configurations_share_a_router(self):
        assert self.router() is self.router(routing_mode="learned")
        assert self.router() is not self.router(routing_max_hint_age_ms=100)
        assert self.router() is not self.router(endpoint="http://a:1,http://c:1")

    def test_the_registry_is_bounded(self, monkeypatch):
        monkeypatch.setattr(StatementRouter, "_registry", {})
        monkeypatch.setattr(StatementRouter, "_MAX_SHARED", 1)
        assert self.router() is self.router()
        other = {"endpoint": "http://c:1,http://d:1"}
        assert self.router(**other) is not self.router(**other)
        assert len(StatementRouter._registry) == 1


class Cluster:
    """Three nodes, of which one leads every table. Each node answers as itself."""

    def __init__(self, names=("a", "b", "c"), leader="c"):
        number = next(_clusters)
        # The pool and the router are shared by endpoint set, so each cluster has its own names.
        self.endpoints = [f"http://{name}{number}.test:1" for name in names]
        self.hosts = {f"{name}{number}.test": name for name in names}
        self.leader = leader
        self.down = set()
        # The code of the error that a path answers with.
        self.failures = {}
        self.gives_advice = True
        self.requests = []

    def __call__(self, request):
        name = self.hosts[request.url.host]
        if name in self.down:
            raise httpx.ConnectError("connection refused")
        body = json.loads(request.content) if request.content else {}
        path = request.url.path
        self.requests.append((name, path, body))
        if path in self.failures:
            error = {"status": "failed", "code": self.failures[path], "message": "failed"}
            return httpx.Response(500, json=error)
        if path == "/start-transaction":
            return httpx.Response(200, json={"status": "ok", "txnIdPT": 1, "txnIdCounter": 0})
        if path == "/execute-sql-query-stream":
            return httpx.Response(200, content=b'{"columns":[{"name":"x","type":2}]}\n[1]\n{}\n')
        reply = {"status": "ok", "rows": 1}
        if path == "/execute-sql-query":
            reply = {"status": "ok", "columns": [{"name": "x", "type": 2}], "rows": [[1]]}
        if self.gives_advice and body.get("routingAcceptVersion") == 1:
            reply["routing"] = prefer(self.leader, name)["routing"]
        return httpx.Response(200, json=reply)

    def nodes(self):
        return [name for name, _, _ in self.requests]

    def paths(self):
        return [path for _, path, _ in self.requests]


@pytest.fixture
def connect():
    created = []

    def factory(cluster, **settings):
        settings.setdefault("endpoint", cluster.endpoints)
        settings.setdefault("autocommit", True)
        conn = camusdb.connect(database="test", **settings)
        conn._transport._client = httpx.Client(transport=httpx.MockTransport(cluster))
        created.append(conn)
        return conn

    yield factory
    for conn in created:
        conn.close()


@pytest.mark.parametrize("sql", ["SELECT x FROM t", SQL])
def test_a_repeated_statement_settles_on_the_leader(connect, sql):
    cluster = Cluster()
    conn = connect(cluster)
    for _ in range(6):
        conn.execute(sql)
    # The rotation goes on until the leader answered once.
    assert cluster.nodes() == ["a", "b", "c", "c", "c", "c"]
    assert all(body["routingAcceptVersion"] == 1 for _, _, body in cluster.requests)


def test_connections_to_one_cluster_share_what_they_learned(connect):
    cluster = Cluster()
    for _ in range(3):
        connect(cluster).execute(SQL)
    connect(cluster).execute(SQL)
    assert cluster.nodes()[-1] == "c"


def test_routing_off_keeps_the_rotation_and_the_request(connect):
    cluster = Cluster()
    conn = connect(cluster, routing_mode="off")
    for _ in range(6):
        conn.execute(SQL)
    assert cluster.nodes() == ["a", "b", "c"] * 2
    assert all("routingAcceptVersion" not in body for _, _, body in cluster.requests)


def test_one_endpoint_keeps_the_request(connect):
    cluster = Cluster(names=("a",), leader="a")
    connect(cluster).execute(SQL)
    assert "routingAcceptVersion" not in cluster.requests[0][2]


def test_ddl_and_typed_inserts_use_the_rotation(connect):
    cluster = Cluster()
    conn = connect(cluster)
    for _ in range(2):
        conn.execute("CREATE TABLE t (id OID PRIMARY KEY NOT NULL)")
        conn.cursor().insert("t", {"a": 1})
    assert cluster.nodes() == ["a", "b", "c", "a"]
    assert all("routingAcceptVersion" not in body for _, _, body in cluster.requests)


def test_a_stream_uses_the_route_and_asks_for_nothing(connect):
    cluster = Cluster()
    conn = connect(cluster)
    sql = "SELECT x FROM t"
    for _ in range(3):
        conn.execute(sql)
    cluster.requests.clear()
    for _ in range(2):
        assert list(conn.cursor().stream(sql)) == [(1,)]
    assert cluster.nodes() == ["c", "c"]
    assert all("routingAcceptVersion" not in body for _, _, body in cluster.requests)


def test_a_dead_leader_falls_back_to_the_rotation(connect):
    cluster = Cluster()
    conn = connect(cluster)
    for _ in range(4):
        conn.execute(SQL)
    cluster.down = {"c"}
    # Routing adds no retry: the statement that meets the dead node fails.
    with pytest.raises(camusdb.OperationalError) as failure:
        conn.execute(SQL)
    assert failure.value.code == camusdb.codes.ENDPOINT_UNREACHABLE

    cluster.requests.clear()
    cluster.leader = "b"
    for _ in range(4):
        conn.execute(SQL)
    assert cluster.nodes()[1:] == ["b", "b", "b"]


def test_a_failed_statement_teaches_nothing(connect):
    cluster = Cluster()
    conn = connect(cluster)
    cluster.failures = {"/execute-sql-non-query": "CADB0300"}
    for _ in range(3):
        with pytest.raises(camusdb.IntegrityError):
            conn.execute(SQL)
    assert len(conn._state.router.routes) == 0


def test_an_older_server_leaves_the_rotation(connect):
    cluster = Cluster()
    # It ignores the version in the request.
    cluster.gives_advice = False
    conn = connect(cluster)
    for _ in range(4):
        conn.execute(SQL)
    assert cluster.nodes() == ["a", "b", "c", "a"]


@pytest.mark.anyio
async def test_the_asyncio_connection_routes_too():
    cluster = Cluster()
    conn = await camusdb.aio.connect(endpoint=cluster.endpoints, database="test", autocommit=True)
    conn._transport._client = httpx.AsyncClient(transport=httpx.MockTransport(cluster))
    async with conn:
        sql = "SELECT x FROM t"
        for _ in range(5):
            await conn.execute(sql)
        assert cluster.nodes() == ["a", "b", "c", "c", "c"]
        assert cluster.requests[0][2]["routingAcceptVersion"] == 1

        cluster.requests.clear()
        assert [row async for row in conn.cursor().stream(sql)] == [(1,)]
        assert cluster.nodes() == ["c"]
        assert "routingAcceptVersion" not in cluster.requests[0][2]


BEGIN = "/start-transaction"
COMMIT = "/commit-transaction"
ROLLBACK = "/rollback-transaction"
QUERY = "/execute-sql-query"
WRITE = "/execute-sql-non-query"


class TestTransactions:
    def test_the_first_statement_decides_where_the_transaction_begins(self, connect):
        cluster = Cluster()
        conn = connect(cluster, autocommit=False)
        # The advice of a transaction does not move it. It decides where the next one begins.
        for node in ("a", "b", "c", "c", "c"):
            cluster.requests.clear()
            conn.execute(SQL)
            conn.execute(SQL)
            conn.commit()
            assert cluster.nodes() == [node] * 4
            assert cluster.paths() == [BEGIN, WRITE, WRITE, COMMIT]
            asked = [body.get("routingAcceptVersion") for _, _, body in cluster.requests]
            assert asked == [None, 1, 1, None]

    def test_a_block_and_autocommit_share_the_routes(self, connect):
        cluster = Cluster()
        conn = connect(cluster)
        for _ in range(3):
            conn.execute(SQL)
        cluster.requests.clear()
        with conn.transaction():
            conn.execute(SQL)
            conn.execute("DELETE FROM t")
        assert cluster.nodes() == ["c"] * 4

    def test_a_block_begins_with_its_first_statement(self, connect):
        cluster = Cluster()
        conn = connect(cluster)
        with conn.transaction(isolation_level="ReadCommitted", locking="optimistic"):
            assert cluster.requests == []
            assert conn.in_transaction
            assert conn.transaction_id is None
            with pytest.raises(camusdb.ProgrammingError, match="already active"):
                conn.transaction().__enter__()
            with pytest.raises(camusdb.ProgrammingError, match="while a transaction is active"):
                conn.autocommit = False
            conn.execute(SQL)
            assert conn.transaction_id == "1:0"
        assert cluster.paths() == [BEGIN, WRITE, COMMIT]
        begin = cluster.requests[0][2]
        assert begin["isolationLevel"] == "ReadCommitted"
        assert begin["locking"] == "Optimistic"
        assert not conn.in_transaction

    @pytest.mark.parametrize("settings", [{"routing_mode": "off"}, {"endpoint": 1}])
    def test_without_routing_a_block_begins_at_once(self, connect, settings):
        cluster = Cluster()
        if "endpoint" in settings:
            settings = {"endpoint": cluster.endpoints[0]}
        with connect(cluster, **settings).transaction():
            assert cluster.paths() == [BEGIN]

    def test_a_block_with_no_statement_sends_nothing(self, connect):
        cluster = Cluster()
        conn = connect(cluster)
        with conn.transaction():
            pass
        assert not conn.in_transaction
        with pytest.raises(ZeroDivisionError), conn.transaction():
            raise ZeroDivisionError
        assert not conn.in_transaction
        assert conn.commit_timestamp is None
        assert cluster.requests == []

    @pytest.mark.parametrize("end", ["commit", "rollback"])
    def test_a_block_that_the_caller_ends_early(self, connect, end):
        cluster = Cluster()
        conn = connect(cluster)
        with conn.transaction():
            getattr(conn, end)()
            assert not conn.in_transaction
            # The transaction ended, so this statement commits on its own.
            conn.execute(SQL)
        assert cluster.paths() == [WRITE]

    def test_the_first_statement_can_be_ddl_an_insert_or_a_stream(self, connect):
        cluster = Cluster()
        conn = connect(cluster)
        with conn.transaction():
            conn.execute("CREATE TABLE t (id OID PRIMARY KEY NOT NULL)")
        with conn.transaction():
            conn.cursor().insert("t", {"a": 1})
        with conn.transaction():
            list(conn.cursor().stream("SELECT x FROM t"))
        assert cluster.paths() == [
            *(BEGIN, "/execute-sql-ddl", COMMIT),
            *(BEGIN, "/insert", COMMIT),
            *(BEGIN, "/execute-sql-query-stream", COMMIT),
        ]
        assert cluster.nodes() == ["a"] * 3 + ["b"] * 3 + ["c"] * 3
        assert all(body["txnIdPT"] == 1 for _, path, body in cluster.requests if path != BEGIN)

    def test_truncate_is_refused_before_the_transaction_begins(self, connect):
        cluster = Cluster()
        conn = connect(cluster)
        with conn.transaction():
            with pytest.raises(camusdb.ProgrammingError, match="TRUNCATE"):
                conn.execute("TRUNCATE TABLE t")
            assert cluster.requests == []
            conn.execute(SQL)
        assert cluster.paths() == [BEGIN, WRITE, COMMIT]

    def test_a_begin_that_fails_fails_the_whole_block(self, connect):
        cluster = Cluster()
        conn = connect(cluster)
        cluster.failures = {BEGIN: "CADB0010"}
        # The statement that sent the BEGIN did not run. A later one must not commit without it.
        with (
            pytest.raises(camusdb.InternalError, match="nothing was committed"),
            conn.transaction(),
        ):
            with pytest.raises(camusdb.ProgrammingError) as failure:
                conn.execute(SQL)
            assert failure.value.code == "CADB0010"
            cluster.failures = {}
            with pytest.raises(camusdb.InternalError, match="call rollback"):
                conn.execute(SQL)
        assert cluster.paths() == [BEGIN]
        assert not conn.in_transaction
        with conn.transaction():
            conn.execute(SQL)
        assert cluster.paths() == [BEGIN, BEGIN, WRITE, COMMIT]

    def test_an_implicit_begin_that_fails_can_be_tried_again(self, connect):
        cluster = Cluster()
        conn = connect(cluster, autocommit=False)
        cluster.failures = {BEGIN: "CADB0010"}
        with pytest.raises(camusdb.ProgrammingError):
            conn.execute(SQL)
        assert not conn.in_transaction
        cluster.failures = {}
        conn.execute(SQL)
        assert conn.in_transaction

    def test_a_block_needs_a_database_at_once(self, connect):
        cluster = Cluster()
        conn = camusdb.connect(endpoint=cluster.endpoints, autocommit=True)
        with pytest.raises(camusdb.ProgrammingError, match="database is required"):
            conn.transaction().__enter__()
        assert not conn.in_transaction
        conn.close()

    def test_close_in_a_block_that_did_not_begin(self, connect):
        cluster = Cluster()
        conn = connect(cluster)
        conn.transaction().__enter__()
        conn.close()
        assert cluster.requests == []

    def test_a_replay_begins_again_on_the_leader(self, connect, monkeypatch):
        monkeypatch.setattr("camusdb.connection.retry_delay", lambda attempt: 0)
        cluster = Cluster()
        conn = connect(cluster)
        for _ in range(3):
            conn.execute(SQL)
        cluster.requests.clear()
        attempts = []

        def work(c):
            attempts.append(c.transaction_id)
            cluster.failures = {WRITE: "CADB0502"} if len(attempts) == 1 else {}
            c.execute(SQL)

        camusdb.run_transaction(conn, work)
        assert attempts == [None, None]
        # The rollback of the failed attempt goes to the same node.
        assert cluster.paths() == [BEGIN, WRITE, ROLLBACK, BEGIN, WRITE, COMMIT]
        assert cluster.nodes() == ["c"] * 6


@pytest.mark.anyio
async def test_asyncio_transactions():
    cluster = Cluster()
    conn = await camusdb.aio.connect(endpoint=cluster.endpoints, database="test")
    conn._transport._client = httpx.AsyncClient(transport=httpx.MockTransport(cluster))
    async with conn:
        for node in ("a", "b", "c", "c"):
            cluster.requests.clear()
            await conn.execute(SQL)
            await conn.commit()
            assert cluster.nodes() == [node] * 3

        cluster.requests.clear()
        async with conn.transaction():
            assert conn.in_transaction
            assert conn.transaction_id is None
        assert cluster.requests == []
        async with conn.transaction():
            assert [row async for row in conn.cursor().stream("SELECT x FROM t")] == [(1,)]
        async with conn.transaction():
            await conn.cursor().insert("t", {"a": 1})
        assert cluster.paths()[1::3] == ["/execute-sql-query-stream", "/insert"]

        cluster.requests.clear()
        cluster.failures = {BEGIN: "CADB0010"}
        with pytest.raises(camusdb.InternalError, match="nothing was committed"):
            async with conn.transaction():
                with pytest.raises(camusdb.ProgrammingError):
                    await conn.execute(SQL)
        assert cluster.paths() == [BEGIN]
        assert not conn.in_transaction
