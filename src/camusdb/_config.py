"""Connection settings: the keyword arguments of ``connect`` and the CamusDB connection string.

The connection string is the one the other CamusDB drivers use, so one string serves every
language::

    Endpoint=http://localhost:5095;Database=test;User=app;Password='pa;ss''word'

Keys are matched without regard to case. A value ends at the next ``;`` unless it is quoted. A quote
character is written twice to include it in a quoted value. A repeated key is an error.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any, TypeVar
from urllib.parse import urlsplit

from . import codes
from .errors import InterfaceError, NotSupportedError, ProgrammingError
from .types import IsolationLevel, Locking

_T = TypeVar("_T")

DEFAULT_TIMEOUT = 10.0
DEFAULT_TOKEN_LIFETIME = 600.0
# A full or a coordinated backup copies the base image of a whole node, which takes much longer than
# a statement.
DEFAULT_BACKUP_TIMEOUT = 300.0
# The longest time that a learned route is used, in milliseconds. The unit is that of the
# connection-string key, which the other drivers read too.
DEFAULT_ROUTING_MAX_HINT_AGE_MS = 5000.0


@dataclass(frozen=True)
class Config:
    endpoints: tuple[str, ...]
    # None when the connection names no database. See ConnectionState.database.
    database: str | None
    user: str | None = None
    password: str | None = field(default=None, repr=False)
    access_token: str | None = field(default=None, repr=False)
    timeout: float = DEFAULT_TIMEOUT
    token_lifetime: float = DEFAULT_TOKEN_LIFETIME
    isolation_level: IsolationLevel | None = None
    read_only: bool | None = None
    locking: Locking | None = None
    autocommit: bool = False
    http2: bool = False
    allow_insecure_credentials: bool = False
    backup_endpoint: str | None = None
    backup_timeout: float = DEFAULT_BACKUP_TIMEOUT
    # "auto", "learned" or "off". See StatementRouter.for_config.
    routing_mode: str = "auto"
    # Pairs of a node identity and a member of endpoints. None when the driver learns the pairs.
    routing_nodes: tuple[tuple[str, str], ...] | None = None
    routing_max_hint_age_ms: float = DEFAULT_ROUTING_MAX_HINT_AGE_MS

    def with_database(self, database: str) -> Config:
        return replace(self, database=database)


# Connection-string keys, lower-cased, to the keyword argument they set.
_KEYS: dict[str, str] = {
    "endpoint": "endpoint",
    "database": "database",
    "timeout": "timeout",
    "user": "user",
    "userid": "user",
    "uid": "user",
    "username": "user",
    "password": "password",
    "pwd": "password",
    "accesstoken": "access_token",
    "tokenlifetime": "token_lifetime",
    "isolationlevel": "isolation_level",
    "transactionmode": "transaction_mode",
    "readonly": "read_only",
    "locking": "locking",
    "autocommit": "autocommit",
    "httpversion": "http_version",
    "http2": "http2",
    "allowinsecurecredentials": "allow_insecure_credentials",
    "protocol": "protocol",
    "backupendpoint": "backup_endpoint",
    "backuptimeout": "backup_timeout",
    "routingmode": "routing_mode",
    "routingnodes": "routing_nodes",
    "routingmaxhintage": "routing_max_hint_age_ms",
}

# Keys of the .NET driver that tune features this driver does not have. They are accepted and have
# no effect, so one connection string can serve both drivers.
_IGNORED_KEYS = frozenset(
    {
        "maxautoprepare",
        "autoprepareminusages",
        "channelpoolsize",
        "coalescingthreshold",
        "coalescingdelay",
        "requestframes",
        "tracequerytext",
    }
)

_SECRET_KEYS = frozenset({"password", "pwd", "accesstoken"})


def parse_connection_string(text: str) -> dict[str, str]:
    """Parse a connection string into its keys (lower-cased) and values."""
    pairs: dict[str, str] = {}
    i, n = 0, len(text)
    while i < n:
        while i < n and (text[i].isspace() or text[i] == ";"):
            i += 1
        if i >= n:
            break
        eq = text.find("=", i)
        if eq < 0:
            raise ProgrammingError(
                f"connection string: {text[i:].strip()!r} has no '='", codes.INVALID_INPUT
            )
        key = text[i:eq].strip().lower()
        if not key:
            raise ProgrammingError("connection string: a value has no key", codes.INVALID_INPUT)
        i = eq + 1
        while i < n and text[i].isspace():
            i += 1
        if i < n and text[i] in "'\"":
            quote = text[i]
            i += 1
            chunks: list[str] = []
            while True:
                end = text.find(quote, i)
                if end < 0:
                    raise ProgrammingError(
                        f"connection string: the value of {key!r} has no closing quote",
                        codes.INVALID_INPUT,
                    )
                chunks.append(text[i:end])
                if end + 1 < n and text[end + 1] == quote:
                    chunks.append(quote)
                    i = end + 2
                    continue
                i = end + 1
                break
            value = "".join(chunks)
            while i < n and text[i].isspace():
                i += 1
            if i < n and text[i] != ";":
                raise ProgrammingError(
                    f"connection string: unexpected text after the value of {key!r}",
                    codes.INVALID_INPUT,
                )
        else:
            end = text.find(";", i)
            end = n if end < 0 else end
            value = text[i:end].strip()
            i = end
        if key in pairs:
            raise ProgrammingError(
                f"connection string: the key {key!r} is repeated", codes.INVALID_INPUT
            )
        pairs[key] = value
    return pairs


def redact(text: str) -> str:
    """Return the connection string with the password and the access token masked."""
    try:
        pairs = parse_connection_string(text)
    except ProgrammingError:
        # A string that does not parse cannot be masked reliably.
        return "<unparseable connection string>"
    return ";".join(
        f"{key}={'***' if key in _SECRET_KEYS else value}" for key, value in pairs.items()
    )


def build_config(dsn: str | None, overrides: Mapping[str, Any]) -> Config:
    """Merge a connection string and keyword arguments. A keyword argument wins over the string."""
    settings: dict[str, Any] = {}
    if dsn:
        for key, value in parse_connection_string(dsn).items():
            if key in _IGNORED_KEYS:
                continue
            if key not in _KEYS:
                raise ProgrammingError(
                    f"connection string: unknown key {key!r}", codes.INVALID_INPUT
                )
            settings[_KEYS[key]] = value
    unknown = set(overrides) - set(_KEYS.values())
    if unknown:
        raise TypeError(f"connect() got unexpected keyword arguments: {', '.join(sorted(unknown))}")
    settings.update({key: value for key, value in overrides.items() if value is not None})

    protocol = str(settings.pop("protocol", "rest")).strip().lower()
    if protocol != "rest":
        raise NotSupportedError(
            f"protocol {protocol!r} is not supported: this driver speaks the REST protocol only"
        )

    endpoints = _endpoints(settings.pop("endpoint", None))
    # Optional: a connection that only creates, branches or drops databases by name needs none. A
    # statement on such a connection raises "a database is required"; see ConnectionState.database.
    database = settings.pop("database", None)
    if database is not None and not str(database):
        raise ProgrammingError("a database name cannot be empty", codes.INVALID_INPUT)

    http_version = str(settings.pop("http_version", "1.1")).strip()
    if http_version not in {"1.1", "2", "2.0", "3", "3.0"}:
        http_version = "1.1"
    # HTTP/3 needs a QUIC client, which httpx does not have. The version is the highest that the
    # client asks for, not a demand, so the client uses HTTP/2, as the .NET driver does without QUIC.
    http2 = settings.pop("http2", None)
    http2 = http_version != "1.1" if http2 is None else _bool("http2", http2)

    transaction_mode = settings.pop("transaction_mode", None)
    read_only = settings.pop("read_only", None)
    if transaction_mode is not None and read_only is None:
        read_only = _enum_value(
            "TransactionMode", transaction_mode, {"readwrite": False, "readonly": True}
        )

    config = Config(
        endpoints=endpoints,
        database=None if database is None else str(database),
        user=_optional_str(settings.pop("user", None)),
        password=_optional_str(settings.pop("password", None), strip=False),
        access_token=_optional_str(settings.pop("access_token", None)),
        timeout=_positive_float("timeout", settings.pop("timeout", DEFAULT_TIMEOUT)),
        token_lifetime=_positive_float(
            "token_lifetime", settings.pop("token_lifetime", DEFAULT_TOKEN_LIFETIME)
        ),
        isolation_level=_isolation(settings.pop("isolation_level", None)),
        read_only=None if read_only is None else _bool("read_only", read_only),
        locking=_locking(settings.pop("locking", None)),
        autocommit=_bool("autocommit", settings.pop("autocommit", False)),
        http2=http2,
        allow_insecure_credentials=_bool(
            "allow_insecure_credentials", settings.pop("allow_insecure_credentials", False)
        ),
        backup_endpoint=_backup_endpoint(settings.pop("backup_endpoint", None)),
        backup_timeout=_positive_float(
            "backup_timeout", settings.pop("backup_timeout", DEFAULT_BACKUP_TIMEOUT)
        ),
        routing_mode=_enum_value(
            "routing_mode",
            settings.pop("routing_mode", "auto"),
            {"auto": "auto", "learned": "learned", "off": "off"},
        ),
        routing_nodes=_routing_nodes(settings.pop("routing_nodes", None), endpoints),
        routing_max_hint_age_ms=_positive_float(
            "routing_max_hint_age_ms",
            settings.pop("routing_max_hint_age_ms", DEFAULT_ROUTING_MAX_HINT_AGE_MS),
            unit="milliseconds",
        ),
    )
    if config.password is not None and not config.user:
        raise ProgrammingError("a password needs a user", codes.INVALID_INPUT)
    check_credentials_transport(config)
    return config


def check_credentials_transport(config: Config) -> None:
    """Refuse to send credentials in clear text to a host that is not this machine.

    The server refuses them too (``CADB0519``), but only after the password crossed the network.
    """
    if config.allow_insecure_credentials or (
        config.password is None and config.access_token is None
    ):
        return
    # The backup endpoint gets the same token as the other endpoints.
    targets = config.endpoints + ((config.backup_endpoint,) if config.backup_endpoint else ())
    for endpoint in targets:
        parts = urlsplit(endpoint)
        if parts.scheme == "https" or _is_loopback(parts.hostname):
            continue
        raise InterfaceError(
            f"credentials are configured for the endpoint {endpoint!r}, which is neither https nor "
            "loopback, so the password and the token would cross the network in clear text. Use "
            "https, or set allow_insecure_credentials=True when TLS ends at a proxy inside the "
            "trust boundary",
            codes.INSECURE_TRANSPORT,
        )


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


_ENDPOINT = re.compile(r"https?://[^\s/?#]+(/[^\s?#]*)?", re.IGNORECASE)


def _endpoints(raw: Any) -> tuple[str, ...]:
    if not raw:
        raise ProgrammingError(
            "an endpoint is required, such as 'http://localhost:5095'", codes.INVALID_INPUT
        )
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    endpoints: list[str] = []
    for item in items:
        endpoint = str(item).strip().rstrip("/")
        if not endpoint:
            continue
        # Before the other checks, so that no error text repeats the password.
        _check_userinfo(endpoint)
        if not _ENDPOINT.fullmatch(endpoint):
            raise ProgrammingError(
                f"{endpoint!r} is not an endpoint: expected an http:// or https:// URL",
                codes.INVALID_INPUT,
            )
        _check_endpoint_parts(endpoint)
        if endpoint not in endpoints:
            endpoints.append(endpoint)
    if not endpoints:
        raise ProgrammingError("an endpoint is required", codes.INVALID_INPUT)
    return tuple(endpoints)


def _check_userinfo(endpoint: str) -> None:
    """Refuse a user name or a password in the URL.

    httpx sends them as an ``Authorization: Basic`` header on each request, also over plain HTTP, and
    the server does not read that header. The credentials go in ``user`` and ``password``.
    """
    parts = urlsplit(endpoint)
    if "@" in parts.netloc:
        host = parts.netloc.rpartition("@")[2]
        raise ProgrammingError(
            f"the endpoint '{parts.scheme}://***@{host}' has a user name or a password in the URL; "
            "give them as user and password instead",
            codes.INVALID_INPUT,
        )


def _check_endpoint_parts(endpoint: str) -> None:
    """Refuse a host that is missing, a port that is not valid, and a ``.`` or ``..`` path segment.

    httpx removes a ``.`` or ``..`` segment, so the request would go to a different path than the
    one configured.
    """
    parts = urlsplit(endpoint)
    if not parts.hostname:
        raise ProgrammingError(f"the endpoint {endpoint!r} has no host", codes.INVALID_INPUT)
    try:
        parts.port  # noqa: B018 - the property raises ValueError for a port that is not valid
    except ValueError:
        raise ProgrammingError(
            f"the endpoint {endpoint!r} has a port that is not valid", codes.INVALID_INPUT
        ) from None
    if any(segment in {".", ".."} for segment in parts.path.split("/")):
        raise ProgrammingError(
            f"the endpoint {endpoint!r} has a '.' or '..' path segment", codes.INVALID_INPUT
        )


def _backup_endpoint(raw: Any) -> str | None:
    """One endpoint, used as it is: a backup is node-level, so it is not sent in rotation."""
    if raw is None or not str(raw).strip():
        return None
    endpoints = _endpoints(raw)
    if len(endpoints) > 1:
        raise ProgrammingError("backup_endpoint names one node, not a list", codes.INVALID_INPUT)
    return endpoints[0]


def _routing_nodes(raw: Any, endpoints: tuple[str, ...]) -> tuple[tuple[str, str], ...] | None:
    """The map from node identities to endpoints, or None when the user gave none.

    The text form is ``node=endpoint,node=endpoint``. A node identity is ``host:port``, so the first
    ``=`` separates the two. An entry whose address is not in ``endpoints`` is dropped, so the map
    cannot add a destination. A malformed entry is dropped too, as in the .NET and TypeScript drivers.
    """
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        pairs = [(str(node), str(address)) for node, address in raw.items()]
    elif isinstance(raw, str):
        entries = [entry for entry in raw.split(",") if entry.strip()]
        pairs = [(node, address) for node, _, address in (e.partition("=") for e in entries)]
    else:
        raise ProgrammingError(
            f"routing_nodes must be a mapping or a string, not {type(raw).__name__}",
            codes.INVALID_INPUT,
        )
    if not pairs:
        return None
    members = {endpoint.lower(): endpoint for endpoint in endpoints}
    nodes: dict[str, str] = {}
    for node, address in pairs:
        member = members.get(address.strip().rstrip("/").lower())
        if node.strip() and member is not None:
            nodes[node.strip()] = member
    return tuple(sorted(nodes.items()))


def _optional_str(value: Any, *, strip: bool = True) -> str | None:
    if value is None:
        return None
    text = str(value)
    if strip:
        text = text.strip()
    return text or None


def _positive_float(name: str, value: Any, *, unit: str = "seconds") -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ProgrammingError(
            f"{name} must be a number of {unit}, not {value!r}", codes.INVALID_INPUT
        ) from None
    if number <= 0:
        raise ProgrammingError(f"{name} must be greater than zero", codes.INVALID_INPUT)
    return number


def _bool(name: str, value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"true", "yes", "1"}:
        return True
    if text in {"false", "no", "0"}:
        return False
    raise ProgrammingError(f"{name} must be true or false, not {value!r}", codes.INVALID_INPUT)


def _enum_value(name: str, value: Any, choices: Mapping[str, _T]) -> _T:
    key = re.sub(r"[\s_-]", "", str(value)).lower()
    if key not in choices:
        raise ProgrammingError(
            f"{name} {value!r} is not one of: {', '.join(choices)}", codes.INVALID_INPUT
        )
    return choices[key]


def _isolation(value: Any) -> IsolationLevel | None:
    if value is None or isinstance(value, IsolationLevel):
        return value
    return _enum_value(
        "isolation_level",
        value,
        {
            "serializable": IsolationLevel.SERIALIZABLE,
            "readcommitted": IsolationLevel.READ_COMMITTED,
        },
    )


def _locking(value: Any) -> Locking | None:
    if value is None or isinstance(value, Locking):
        return value
    return _enum_value(
        "locking", value, {"pessimistic": Locking.PESSIMISTIC, "optimistic": Locking.OPTIMISTIC}
    )


def coerce_isolation(value: Any) -> IsolationLevel | None:
    return _isolation(value)


def coerce_locking(value: Any) -> Locking | None:
    return _locking(value)
