"""Bearer tokens: one login for each set of credentials, shared by the whole process.

The server verifies a password slowly on purpose (PBKDF2) and limits logins to 20 for each account
each minute. Thus the token is cached for each (deployment, user, password), and every connection
with the same credentials uses it.

Renewal: at 80% of its lifetime the token is still sent, and one login in the background replaces
it, so a statement does not wait for a login that it does not need yet. A timer starts that login
at the renewal point, also when no statement arrives then. A statement that finds the token past
its renewal point also starts it, in case the timer is late. A statement waits for a login only
when there is no token, or when the token reached 95% of its lifetime before a renewal succeeded. A
token that reaches 95% is never sent, because the server can expire it while the request travels.
After a background renewal fails, the next one starts 5 seconds later at the earliest.

Idle credentials: the timer renews a token only if a statement used it. When no statement uses a
token before its renewal point, the token expires, so a process does not keep logging in for a
database that it stopped using. With the server default of 15 minutes, a gap of up to about 14
minutes between statements never makes a statement wait for a login.

Busy server: the server refuses a login with CADB0518 when all its key-derivation slots are in use.
The driver sends that login again, up to three times, after a short random wait.

Rate limit: the server also refuses a login with CADB0518 when the account or the address is past its
login rate limit. That refusal carries a retry time (the HTTP Retry-After header). The server counts
each login, also one that it refuses, so the driver sends no login for these credentials before the
retry time. Until then, a statement that needs a new token gets the refusal at once. See
_TokenStore.hold_refusal.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import random
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Protocol

from . import codes
from ._config import Config
from .errors import Error

RENEW_AT = 0.80
EXPIRE_AT = 0.95

# The most sets of credentials whose tokens the process keeps. A service that changes its password
# from time to time must not keep a live token for each old password. When the store is full, the
# set used least recently loses its token, and its next statement logs in again.
MAX_CACHED_CREDENTIALS = 64

# The key of the credentials digest. It is random and new in each process, so a digest read from a
# memory dump cannot be checked against a guessed password without this key too.
_DIGEST_KEY = os.urandom(32)


def password_digest(password: str) -> str:
    """A digest of ``password`` that identifies it in the token store, and in nothing else."""
    return hmac.new(_DIGEST_KEY, password.encode(), hashlib.sha256).hexdigest()


# The minimum time between a failed background renewal and the next one, in seconds. The token is
# still valid, so the wait costs nothing. Without the wait, each statement after a failed renewal
# starts a new login, against a server that is down or that limits the logins of this account.
RENEWAL_RETRY_DELAY = 5.0

# The waits, in seconds, before each new attempt of a login that the server refused as busy
# (CADB0518). A refused login runs no statement, so a new attempt is always safe. The list is short,
# because an older server also reports its login rate limit with the same code and no retry time,
# and a few seconds do not clear that limit. A refusal that has a retry time is the rate limit, and
# the driver holds it instead (see MAX_REFUSAL_HOLD). Each wait is random, between 0.5 and 1.5 times
# its value, so many clients that the server refused together do not come back together.
BUSY_LOGIN_RETRY_DELAYS: tuple[float, ...] = (0.25, 0.75, 1.5)

# The longest time, in seconds, that the driver holds a login that the rate limit refused, whatever
# retry time the server sends. It limits the effect of a wrong value. The login windows of the server
# are one minute long.
MAX_REFUSAL_HOLD = 120.0


def is_rate_limit_refusal(exc: BaseException) -> bool:
    """True for a login that the server's rate limit refused: ``CADB0518`` with a retry time."""
    return (
        isinstance(exc, Error)
        and exc.code == codes.TOO_MANY_AUTH_ATTEMPTS
        and exc.retry_after is not None
    )


def busy_login_retry_delay(exc: Error, attempt: int) -> float | None:
    """The wait before the next attempt of a refused login, or None when no attempt is left.

    A refusal by the rate limit gets None: a login sent before its retry time is refused again.
    """
    delays = BUSY_LOGIN_RETRY_DELAYS
    if exc.code != codes.TOO_MANY_AUTH_ATTEMPTS or attempt >= len(delays):
        return None
    if exc.retry_after is not None:
        return None
    delay = delays[attempt]
    return delay * (0.5 + random.random()) if delay > 0 else 0.0


@dataclass(frozen=True)
class Token:
    value: str
    # time.monotonic() before the login request. The server starts the lifetime when it issues the
    # token, so the count starts early, and the time of the login counts against the token.
    issued: float
    lifetime: float  # seconds

    def age_fraction(self) -> float:
        return (time.monotonic() - self.issued) / self.lifetime

    @property
    def fresh(self) -> bool:
        """The token is young enough that it needs no renewal."""
        return self.age_fraction() < RENEW_AT

    @property
    def usable(self) -> bool:
        """The token can still be sent, while a renewal is not available."""
        return self.age_fraction() < EXPIRE_AT

    def renewal_due(self) -> float:
        """The seconds until the renewal point of the token. Zero or less when it is past."""
        return self.issued + self.lifetime * RENEW_AT - time.monotonic()


class Renewer(Protocol):
    """A transport through which the renewal timer logs in: the sync or the asyncio transport."""

    def renew_on_timer(self, key: tuple[object, ...], stale: Token) -> None:
        """Replace ``stale``, the token of ``key``, in the background. It runs in the timer thread."""


class _TokenStore:
    def __init__(self) -> None:
        # Least recently used first.
        self._tokens: OrderedDict[tuple[object, ...], Token] = OrderedDict()
        self._login_locks: dict[tuple[object, ...], threading.Lock] = {}
        # The keys that have a background renewal in flight: at most one for each key.
        self._renewing: set[tuple[object, ...]] = set()
        # For each key, the time.monotonic() before which no background renewal starts.
        self._renewal_retry_after: dict[tuple[object, ...], float] = {}
        # The keys whose token a statement used after its login. The timer renews only these.
        self._used: set[tuple[object, ...]] = set()
        # For each key, a weak reference to the last transport that used its token. The timer logs in
        # through it. A weak reference does not keep a dropped connection alive.
        self._renewers: dict[tuple[object, ...], Callable[[], Renewer | None]] = {}
        # For each key, the timer that fires at the renewal point of its token, or after the retry
        # delay when a renewal failed.
        self._timers: dict[tuple[object, ...], threading.Timer] = {}
        # For each key, the login that the rate limit refused, and the time.monotonic() until which
        # the driver holds it. See hold_refusal.
        self._held: dict[tuple[object, ...], tuple[Error, float]] = {}
        self._lock = threading.Lock()

    def clear(self) -> None:
        with self._lock:
            for timer in self._timers.values():
                timer.cancel()
            self._timers.clear()
            self._tokens.clear()
            self._renewing.clear()
            self._renewal_retry_after.clear()
            self._used.clear()
            self._renewers.clear()
            self._held.clear()

    def get(self, key: tuple[object, ...]) -> Token | None:
        with self._lock:
            token = self._tokens.get(key)
            if token is not None:
                self._tokens.move_to_end(key)
            return token

    def put(self, key: tuple[object, ...], token: Token) -> None:
        with self._lock:
            # A login succeeded, so the rate limit no longer refuses these credentials.
            self._held.pop(key, None)
            self._tokens[key] = token
            self._tokens.move_to_end(key)
            # The new token served no statement yet. A caller that waited for this login marks it.
            self._used.discard(key)
            self._schedule(key, token.renewal_due())
            while len(self._tokens) > MAX_CACHED_CREDENTIALS:
                oldest, _ = self._tokens.popitem(last=False)
                self._forget(oldest)
            self._prune_locks()

    def discard(self, key: tuple[object, ...], value: str | None = None) -> None:
        """Forget the token, but only if it is still ``value``: a newer token stays."""
        with self._lock:
            current = self._tokens.get(key)
            if current is not None and (value is None or current.value == value):
                del self._tokens[key]
                self._forget(key)

    def mark_used(self, key: tuple[object, ...], renewer: Callable[[], Renewer | None]) -> None:
        """Record that a statement sent the token of ``key`` through ``renewer``."""
        with self._lock:
            if key in self._tokens:
                self._used.add(key)
                self._renewers[key] = renewer

    def login_lock(self, key: tuple[object, ...]) -> threading.Lock:
        with self._lock:
            lock = self._login_locks.get(key)
            if lock is None:
                self._prune_locks()
                lock = self._login_locks[key] = threading.Lock()
            return lock

    def _forget(self, key: tuple[object, ...]) -> None:
        # The renewal state of a key without a token. A renewal in flight ends by itself.
        self._renewal_retry_after.pop(key, None)
        self._used.discard(key)
        self._renewers.pop(key, None)
        timer = self._timers.pop(key, None)
        if timer is not None:
            timer.cancel()

    def _prune_locks(self) -> None:
        # A lock is dropped only when its key has no token and nobody holds it. A thread that took
        # the lock object before the drop still uses it, and at worst two logins run at the same
        # time, which costs a login but is correct.
        if len(self._login_locks) <= MAX_CACHED_CREDENTIALS:
            return
        for key in [k for k in self._login_locks if k not in self._tokens]:
            if not self._login_locks[key].locked():
                del self._login_locks[key]

    def begin_renewal(self, key: tuple[object, ...]) -> bool:
        """Claim the background renewal of ``key``. False when one is in flight, or must wait."""
        with self._lock:
            if key in self._renewing:
                return False
            if time.monotonic() < self._renewal_retry_after.get(key, 0.0):
                return False
            if self._held_until(key) > 0:
                return False
            self._renewing.add(key)
            return True

    def end_renewal(
        self, key: tuple[object, ...], failed: bool, retry_after: float | None = None
    ) -> None:
        """Release the claim of :meth:`begin_renewal`.

        After a failure, the next renewal starts after ``RENEWAL_RETRY_DELAY``, or after
        ``retry_after`` (at most ``MAX_REFUSAL_HOLD``) when the rate limit refused the login.
        """
        with self._lock:
            self._renewing.discard(key)
            if failed:
                delay = max(RENEWAL_RETRY_DELAY, min(retry_after or 0.0, MAX_REFUSAL_HOLD))
                self._renewal_retry_after[key] = time.monotonic() + delay
                # The old token is still valid. The timer, or a later statement, tries again.
                if key in self._tokens:
                    self._schedule(key, delay)
            else:
                self._renewal_retry_after.pop(key, None)

    # --- The login rate limit ---------------------------------------------------------------------

    def hold_refusal(self, key: tuple[object, ...], refusal: Error) -> None:
        """Hold a login of ``key`` that the rate limit refused, until its retry time.

        The hold is at most ``MAX_REFUSAL_HOLD``. Until it ends, :meth:`check_refusal` raises the
        refusal for each statement that needs a new token, and the driver sends no login for ``key``.
        The server counts each login that it refuses, so a login sent in this time only makes the
        refusals continue. A token from before the refusal is still sent until it expires.

        A login that succeeds ends the hold, and so does :meth:`release_refusal`. The end of the hold
        is random, up to a tenth later, so the connections that one window refused do not all log in
        at the instant the next window starts.
        """
        wait = min(refusal.retry_after or 0.0, MAX_REFUSAL_HOLD)
        if wait <= 0:
            return
        now = time.monotonic()
        with self._lock:
            # Expired holds are removed here, so the table does not grow.
            for old in [k for k, (_, until) in self._held.items() if until <= now]:
                del self._held[old]
            self._held[key] = (refusal, now + wait * (1 + 0.1 * random.random()))

    def check_refusal(self, key: tuple[object, ...]) -> None:
        """Raise the held refusal of ``key`` while it is held.

        Each caller gets a new error of the same class, code and message, whose
        :attr:`~camusdb.Error.retry_after` is the time that remains.
        """
        with self._lock:
            held = self._held.get(key)
            remaining = self._held_until(key)
        if held is None or remaining <= 0:
            return
        refusal = held[0]
        error = type(refusal)(refusal.message, refusal.code)
        error.retry_after = remaining
        raise error

    def release_refusal(self, key: tuple[object, ...]) -> None:
        """End the hold of ``key``: the caller logs in explicitly."""
        with self._lock:
            self._held.pop(key, None)

    def _held_until(self, key: tuple[object, ...]) -> float:
        """The seconds until the hold of ``key`` ends, or zero or less when there is none.

        Call it under the lock.
        """
        held = self._held.get(key)
        return held[1] - time.monotonic() if held is not None else 0.0

    # --- The renewal timer ------------------------------------------------------------------------

    def _schedule(self, key: tuple[object, ...], delay: float) -> None:
        """Set the timer of ``key`` to fire once after ``delay`` seconds. Call it under the lock."""
        old = self._timers.pop(key, None)
        if old is not None:
            old.cancel()
        timer = threading.Timer(max(delay, 0.0), self._on_timer, args=(key,))
        timer.name = "camusdb-token-timer"
        timer.daemon = True
        try:
            timer.start()
        except RuntimeError:
            # No new thread, for example at interpreter shutdown. A statement still starts the renewal.
            return
        self._timers[key] = timer

    def _on_timer(self, key: tuple[object, ...]) -> None:
        """Start the background renewal of the token of ``key``. It runs in the timer thread.

        It does nothing in these cases:

        * The key has no token: a logout or a rejected token discarded it.
        * The token can no longer be sent. The next statement logs in itself.
        * No statement used the token after its login. The token is left to expire.
        * A renewal is in flight. On a failure, that renewal sets the timer again.
        * No open connection used the token.

        After a failed renewal, and while a login refusal is held, it sets the timer again for the end
        of that wait.
        """
        with self._lock:
            if self._timers.get(key) is not threading.current_thread():
                return  # A later schedule or a cancel replaced this timer.
            del self._timers[key]
            token = self._tokens.get(key)
            if token is None or key not in self._used or not token.usable:
                return
            if key in self._renewing:
                return
            wait = max(
                self._renewal_retry_after.get(key, 0.0) - time.monotonic(), self._held_until(key)
            )
            if wait > 0:
                self._schedule(key, wait)
                return
            ref = self._renewers.get(key)
        renewer = ref() if ref is not None else None
        if renewer is None:
            return
        # The token is still valid: on a failure, a statement past the renewal point starts the renewal.
        with suppress(Exception):
            renewer.renew_on_timer(key, token)


TOKENS = _TokenStore()


class AuthState:
    """The credentials of one connection, and access to the shared token for them."""

    def __init__(self, config: Config) -> None:
        self._endpoints = config.endpoints
        self.default_lifetime = config.token_lifetime
        self.access_token = config.access_token
        self.user: str | None = None
        self._password: str | None = None
        self._key: tuple[object, ...] = ()
        self.set_credentials(config.user, config.password)

    def set_credentials(self, user: str | None, password: str | None) -> None:
        self.user = user
        self._password = password
        digest = password_digest(password) if password is not None else None
        self._key = (self._endpoints, user, digest)

    @property
    def key(self) -> tuple[object, ...]:
        """The key of these credentials in the token store."""
        return self._key

    @property
    def can_login(self) -> bool:
        return self.user is not None and self._password is not None

    @property
    def password(self) -> str:
        assert self._password is not None
        return self._password

    @property
    def enabled(self) -> bool:
        return self.access_token is not None or self.can_login

    def cached(self) -> Token | None:
        return TOKENS.get(self._key) if self.can_login else None

    def store(self, value: str, expires_in: float | None, issued: float | None = None) -> Token:
        """Cache a token. ``issued`` is the time.monotonic() before the login request."""
        lifetime = expires_in if expires_in and expires_in > 0 else self.default_lifetime
        token = Token(value, time.monotonic() if issued is None else issued, lifetime)
        TOKENS.put(self._key, token)
        return token

    def discard(self, value: str | None = None) -> None:
        TOKENS.discard(self._key, value)

    def mark_used(self, renewer: Callable[[], Renewer | None]) -> None:
        """Record that a statement sends the cached token. The renewal timer renews only such a token."""
        TOKENS.mark_used(self._key, renewer)

    def login_lock(self) -> threading.Lock:
        return TOKENS.login_lock(self._key)

    def begin_renewal(self) -> tuple[object, ...] | None:
        """Claim the background renewal. The key to give to :meth:`end_renewal`, or None."""
        key = self._key
        return key if TOKENS.begin_renewal(key) else None

    @staticmethod
    def end_renewal(
        key: tuple[object, ...], failed: bool, retry_after: float | None = None
    ) -> None:
        TOKENS.end_renewal(key, failed, retry_after)

    @staticmethod
    def hold_refusal(key: tuple[object, ...], refusal: Error) -> None:
        """Hold a login of ``key`` that the rate limit refused. See :meth:`_TokenStore.hold_refusal`."""
        TOKENS.hold_refusal(key, refusal)

    def check_refusal(self) -> None:
        """Raise the held refusal of these credentials, if there is one."""
        TOKENS.check_refusal(self._key)

    def release_refusal(self) -> None:
        """End the hold of these credentials, for an explicit login."""
        TOKENS.release_refusal(self._key)

    @property
    def current_token(self) -> str | None:
        if self.access_token is not None:
            return self.access_token
        token = self.cached()
        return token.value if token is not None and token.usable else None
