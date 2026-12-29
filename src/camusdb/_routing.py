"""Learned routing: send a statement to the node that leads its data.

Any node runs any statement, but a node that does not lead the data forwards the work to the node
that does. A server can add advice to a reply: the identity of the node that leads the data of the
statement, and the identity of the node that answered. The driver knows which endpoint it called, so
it learns which endpoint reaches which node, and sends the same SQL text to the leader next time.

Routing changes only the endpoint of a statement. It never changes a result, and it adds no request
and no retry. The rules are those of the .NET and TypeScript drivers:

* Only the configured endpoints are destinations. A reply can say which node an endpoint reaches. It
  cannot add an address, so a server can never send traffic or credentials somewhere else.
* A route that is missing, too old, or that leads to a paused endpoint falls back to the rotation of
  the endpoint pool.

The wire contract is in ``docs/sql-routing-advice.md`` of the server.
"""

from __future__ import annotations

import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from typing import Any, ClassVar

from ._config import Config
from ._endpoints import EndpointPool
from ._sql import StatementKind

# The version of the advice that the driver reads. A request that carries it asks for advice.
ACCEPT_VERSION = 1

# The only scope of an advice that lets the driver use a route for other parameter values.
_REUSABLE = "statementParametersIndependent"

# How long an endpoint is not a destination after it answered as a different node, in seconds.
AMBIGUITY_SECONDS = 60.0

MAX_ROUTES = 4096
MAX_ROUTE_BYTES = 4 * 1024 * 1024
# The approximate size of an entry without its texts.
_ENTRY_BYTES = 256

# A database, an exact SQL text and a statement kind. The text is not normalized: a route for one text
# never applies to another.
RouteKey = tuple[str, str, StatementKind]


class RouteCache:
    """The learned routes, bounded in number and in bytes. The least recently used one goes first.

    Each entry has a revision. A statement reads it when it is sent and gives it back with the
    advice of its reply, and the advice applies only to that same revision. Thus a slow reply cannot
    replace or remove a route that a faster reply already renewed.
    """

    def __init__(self, max_entries: int = MAX_ROUTES, max_bytes: int = MAX_ROUTE_BYTES) -> None:
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        # The node, the time when the route ends, the revision and the size.
        self._entries: OrderedDict[RouteKey, tuple[str, float, int, int]] = OrderedDict()
        self._bytes = 0
        self._revision = 0
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, key: RouteKey, now: float) -> tuple[str | None, int]:
        """The node of a route that is still valid, and its revision. ``(None, 0)`` when none is."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None, 0
            node, expires, revision, _ = entry
            if now >= expires:
                self._remove(key)
                return None, 0
            self._entries.move_to_end(key)
            return node, revision

    def learn(self, key: RouteKey, node: str, expires: float, observed: int) -> None:
        database, sql, _ = key
        size = _ENTRY_BYTES + sum(sys.getsizeof(text) for text in (database, sql, node))
        if size > self._max_bytes:
            # It would push every other route out, and then itself.
            return
        with self._lock:
            entry = self._entries.get(key)
            if (0 if entry is None else entry[2]) != observed:
                return
            if entry is not None:
                self._remove(key)
            self._revision += 1
            self._entries[key] = (node, expires, self._revision, size)
            self._bytes += size
            while len(self._entries) > self._max_entries or self._bytes > self._max_bytes:
                self._remove(next(iter(self._entries)))

    def clear(self, key: RouteKey, observed: int) -> None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry[2] == observed:
                self._remove(key)

    def _remove(self, key: RouteKey) -> None:
        self._bytes -= self._entries.pop(key)[3]


class NodeIdentities:
    """Which node each endpoint reaches, learned from ordinary replies.

    An endpoint that answers as different nodes is a load balancer, and a statement sent to it does
    not reach the node that the advice names. Thus each change of identity sets the endpoint aside
    for 60 seconds. A load balancer continues to change, so it stays aside. A node that was replaced
    behind its address changes one time. The rotation uses the endpoint in both cases.
    """

    def __init__(self) -> None:
        # The node, and the time from which the endpoint is a destination. An entry is replaced as a
        # whole, so a reader needs no lock.
        self._nodes: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def observe(self, endpoint: str, node: str, now: float) -> None:
        known = self._nodes.get(endpoint)
        if known is not None and known[0] == node:
            return
        with self._lock:
            known = self._nodes.get(endpoint)
            if known is None:
                self._nodes[endpoint] = (node, now)
            elif known[0] != node:
                self._nodes[endpoint] = (node, now + AMBIGUITY_SECONDS)

    def endpoint_of(self, node: str, pool: EndpointPool, now: float) -> str | None:
        """The first endpoint of the pool that reaches ``node`` and that can be a destination now."""
        for endpoint in pool.endpoints:
            known = self._nodes.get(endpoint)
            if (
                known is not None
                and known[0] == node
                and now >= known[1]
                and not pool.is_quarantined(endpoint)
            ):
                return endpoint
        return None


class StatementRouter:
    """The learned routes of one deployment.

    One router exists for each set of endpoints and routing settings in the process. An application
    that opens a connection for each request would otherwise never learn anything.

    ``nodes`` is the map that the user wrote, from node identities to endpoints. The router uses it
    as it is. With None, the router learns the map from the replies.
    """

    _registry: ClassVar[dict[object, StatementRouter]] = {}
    _registry_lock: ClassVar[threading.Lock] = threading.Lock()
    # A process that uses more configurations than this gets a router of its own for each connection.
    _MAX_SHARED: ClassVar[int] = 1024

    def __init__(
        self, pool: EndpointPool, nodes: Mapping[str, str] | None, max_hint_age_ms: float
    ) -> None:
        self._pool = pool
        self._nodes = nodes
        self._identities = NodeIdentities()
        self._max_hint_age_ms = max_hint_age_ms
        self.routes = RouteCache()
        # A test replaces the clock, so that it does not have to wait.
        self.clock: Callable[[], float] = time.monotonic

    @classmethod
    def for_config(cls, config: Config) -> StatementRouter | None:
        """The shared router of a configuration, or None when routing is off.

        One destination is not a choice. Thus routing needs two different endpoints, or, in the mode
        ``learned``, one endpoint in the map that the user wrote.
        """
        if config.routing_mode == "off":
            return None
        nodes = config.routing_nodes
        destinations = config.endpoints if nodes is None else [endpoint for _, endpoint in nodes]
        needed = 1 if nodes is not None and config.routing_mode == "learned" else 2
        if len({endpoint.lower() for endpoint in destinations}) < needed:
            return None
        key = (config.endpoints, nodes, config.routing_max_hint_age_ms)
        with cls._registry_lock:
            router = cls._registry.get(key)
            if router is None:
                router = cls(
                    EndpointPool.for_endpoints(config.endpoints),
                    None if nodes is None else dict(nodes),
                    config.routing_max_hint_age_ms,
                )
                if len(cls._registry) < cls._MAX_SHARED:
                    cls._registry[key] = router
            return router

    def select(self, key: RouteKey) -> tuple[str | None, int]:
        """The learned endpoint of a statement, or None to use the rotation, and the revision."""
        now = self.clock()
        node, revision = self.routes.get(key, now)
        if node is None:
            return None, revision
        if self._nodes is None:
            return self._identities.endpoint_of(node, self._pool, now), revision
        endpoint = self._nodes.get(node)
        if endpoint is not None and self._pool.is_quarantined(endpoint):
            endpoint = None
        return endpoint, revision

    def learn(self, key: RouteKey, endpoint: str, body: Mapping[str, Any], observed: int) -> None:
        """Apply the advice in the reply ``body`` that ``endpoint`` sent.

        The statement succeeded already. Thus advice that is missing, malformed or of another version
        is ignored, and never raises.
        """
        advice = body.get("routing")
        if not isinstance(advice, dict) or advice.get("version") != ACCEPT_VERSION:
            return
        now = self.clock()
        answering = advice.get("answeringNodeId")
        if isinstance(answering, str) and answering:
            self._identities.observe(endpoint, answering, now)

        disposition = advice.get("disposition")
        if disposition == "clear":
            self.routes.clear(key, observed)
            return
        node = advice.get("preferredNodeId")
        max_age_ms = advice.get("maxAgeMs")
        if (
            disposition != "prefer"
            or advice.get("reuseScope") != _REUSABLE
            or not isinstance(node, str)
            or not node
            or not isinstance(max_age_ms, int)
            or max_age_ms <= 0
            or (self._nodes is not None and node not in self._nodes)
        ):
            return
        # With a learned map, the node can be one that no endpoint reaches yet. The route is kept, and
        # it is used from the first statement after that node answered.
        lifetime = min(max_age_ms, self._max_hint_age_ms) / 1000
        self.routes.learn(key, node, now + lifetime, observed)
