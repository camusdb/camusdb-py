# Authentication

Authentication is off on the server by default. Then you need no credentials.

When the server has authentication on, give a user and a password:

```python
conn = camusdb.connect(
    endpoint="https://db.example:5095", database="shop", user="app", password=secret
)
```

The driver logs in one time and gets a token. Each statement then sends the token, not the password.

- All the connections of the process with the same user and password share one token. This matters,
  because the server permits only 20 logins for each user each minute.
- The driver gets a new token before the old one expires. At 80% of the token lifetime, a timer in
  the driver logs in again in the background, also when no statement arrives then. Statements
  continue to send the old token, and they do not wait. A statement waits for a login only when
  there is no token, or when the token reached 95% of its lifetime.
- The timer renews a token only if a statement used it. If no statement uses a token before its
  renewal point, the driver lets it expire, and the next statement waits for a login. Thus a process
  does not keep logging in for a database that it stopped using. With the server default lifetime
  of 15 minutes, a gap of up to about 14 minutes between statements never makes a statement wait.
- If a background login fails, the driver tries again 5 seconds later at the earliest. If the
  [login rate limit](#the-login-rate-limit) refused it, the driver waits for the retry time of the
  server.
- The server checks only a few passwords at the same time. When it is busy, it refuses a login with
  `CADB0518`. The driver sends the login again, up to three times, after about 250 ms, 750 ms and
  1.5 s. A refused login runs no statement, so a new try is safe.
- The server also limits the logins of each user and of each address. It refuses a login above the
  limit with `CADB0518` and a retry time. See [The login rate limit](#the-login-rate-limit).
- If the server rejects the token, the driver logs in again and sends the statement one more time.

## The login rate limit

The server counts each login, also a login that it refuses. Thus, from 0.2.10, the driver does not
send a login again before the retry time of the server (the HTTP `Retry-After` header):

- The driver holds the refusal until the retry time. All the connections of the process with the
  same user and password share the hold, as they share the token.
- In that time, a statement that needs a new token fails at once with `CADB0518`. The driver sends no
  login for it.
- `retry_after` on the error gives the time that remains, in seconds.
- A statement that has a valid token is not affected.
- `conn.login()` always sends a login. A call to `conn.login()`, or a login that succeeds, ends the
  hold.
- The driver holds a refusal for 2 minutes at most, whatever retry time the server sends.

```python
try:
    conn.execute("SELECT * FROM robots")
except camusdb.OperationalError as exc:
    if exc.code == camusdb.codes.TOO_MANY_AUTH_ATTEMPTS and exc.retry_after is not None:
        ...  # Try again after exc.retry_after seconds.
    raise
```

A server that sends no retry time (0.20.0 and earlier) gets the three quick tries of a busy server.
Before 0.2.10, the driver also gave the three quick tries to a refusal of the rate limit. These tries
only extended the refusals.

## A token from elsewhere

If you already have a token, give it with `access_token`. The driver does not renew this token.

## Log in later

To keep the password out of the settings, log in on the open connection:

```python
conn = camusdb.connect(endpoint="https://db.example:5095", database="shop")
conn.login("app", password)
...
conn.logout()
```

## Users and privileges

Users and privileges are SQL statements. Give the password as a parameter, so that it does not get
into the query logs:

```python
conn.execute("CREATE USER app IDENTIFIED BY @password", {"password": "app-secret"})
conn.execute("GRANT SELECT ON shop.* TO app")
```

## TLS

The driver sends credentials only over `https://`, or to this machine (`localhost`). For any other
endpoint, `connect()` raises an `InterfaceError` before it sends anything.

If TLS ends at a proxy that you trust, set `allow_insecure_credentials=True`.

## Error codes

| Code | Meaning |
| --- | --- |
| `CADB0516` | The login failed, or the token is not valid. |
| `CADB0517` | The user does not have the privilege. |
| `CADB0518` | The server refused the login. It is busy, or the user or the address is at its login rate limit. A refusal of the rate limit has `retry_after`. See [The login rate limit](#the-login-rate-limit). |
| `CADB0519` | Credentials over plain HTTP. See [TLS](#tls). |
