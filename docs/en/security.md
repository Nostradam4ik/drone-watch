# Security

[← Back to the README](../../README.md) · [Français](../fr/security.md)

- [Sensor authentication](#sensor-authentication)
- [Mosquitto broker: accounts and ACLs](#mosquitto-broker-accounts-and-acls)
- [TLS between the broker and its clients](#tls-between-the-broker-and-its-clients)
- [HTTPS for the API, dashboard and WebSocket](#https-for-the-api-dashboard-and-websocket)
- [Dashboard sign-in](#dashboard-sign-in)
- [Dependencies and builds](#dependencies-and-builds)
- [What is not covered](#what-is-not-covered)
- [Untrusted events](#untrusted-events)

## Sensor authentication

In `live` mode every event must carry a valid key of **its own** sensor, otherwise it is rejected
(`stats.events_unauthorized`; the dashboard shows a "no valid key" badge). This applies to heartbeats too: a forged "I am alive"
would hide the failure of the real sensor, so an event without a key does not even count as a sign of life.

```sh
dronewatch-keygen radar1 rf1 ac1       # the key (show it only to the sensor) and the key_sha256 line for the configuration
```

```yaml
sensors:
  - id: radar1
    key_sha256: "86c5..."             # quoted; the server stores only the hash and cannot recover the key
```

- **HTTP:** header `X-API-Key: <key>`. A key belongs to one sensor: events of other sensors in the request are rejected, and if
  none is accepted because of the key, the response is 401. So one request means one sensor.
- **MQTT:** a `"key"` field in every event: `{"sensor_id": "rf1", "key": "...", "ts": ..., "azimuth_deg": ...}`, and an event
  from topic `dronewatch/events/<id>` must belong to sensor `<id>`, otherwise it is dropped (`events_unauthorized`).
- **Fail-closed:** in `live` mode the service does not start unless every sensor has `key_sha256`. It can only be switched off
  deliberately: `auth: {mode: disabled}` (with a warning in the log). Demo mode has no authentication.
- **Rotation:** new key → replace `key_sha256` and the line in `deploy/mosquitto.passwd` → restart the service and broker →
  update the sensor.
- Keys and their values are never logged or returned in errors.

## Mosquitto broker: accounts and ACLs

The broker in `docker-compose.yml` is closed: `allow_anonymous false`, user name and password (`deploy/mosquitto.passwd`),
rights from an ACL (`deploy/mosquitto.acl`).

| User | Password | Rights |
|---|---|---|
| `radar1`, `rf1`, `ac1` (one per sensor) | the sensor key, the same as in `X-API-Key` | **write** only to `dronewatch/events/<own id>`, read nothing |
| `dronewatch-service` | the service's `MQTT_PASSWORD` | read `dronewatch/events/#`, write nothing |
| `healthcheck` | separate | read only `$SYS/broker/uptime` |

As a result, a sensor cannot write to another sensor's topic or read events (and therefore keys) of other sensors or the
`#`/`$SYS` topics, and a stranger without an account cannot connect at all. `use_username_as_clientid true` prevents connecting
with someone else's `client_id` (for example `dronewatch-service`) to push that client off: by the MQTT specification the
broker disconnects the existing client, but here the client name always equals the user name, which cannot be forged.

New sensor: `dronewatch-keygen sensor9` prints the key, the `key_sha256` line for the service and the line for
`mosquitto.passwd`; the ACL needs no change (`pattern write dronewatch/events/%u` covers all sensors by user name). After
changing `passwd` or `acl`: `docker compose restart mosquitto` (at start-up the broker copies the files with the required 0700
permissions, otherwise "future versions will refuse to load them").

The service connects with `MQTT_USER` / `MQTT_PASSWORD` (or `mqtt: {username, password}` in the configuration; environment
variables win). A wrong password is logged once (without the password). **Note:** Mosquitto silently accepts a subscription
that the ACL forbids and simply delivers nothing, so a wrong ACL is invisible in the broker's reply. The dashboard symptom is
the MQTT badge "no events for N s (check the ACL)" on a working connection (`mqtt.idle_s` in `/api/health`).

**One bad message cannot stop the others.** All sensors share one connection, so a message the service cannot process (not JSON,
nested too deeply, over 1 MiB) is dropped and counted in `events_rejected`, and the service keeps reading. The broker itself does
not deliver messages over 1 MiB (`message_size_limit` in `mosquitto.conf`). If the network loop ever fails, the MQTT badge shows
"disconnected" and the service starts the loop again within seconds.

## TLS between the broker and its clients

The broker listens **with TLS only** (port 8883); there is no plain listener on 1883. User names, passwords, sensor keys and
events travel encrypted (TLS 1.2 or 1.3; the broker rejects 1.0 and 1.1, verified).

The service and the emulator trust **only** the broker's CA, not all system CAs, and always verify the certificate and host
name: the code has no "do not verify" mode. A foreign CA or a name outside the SAN is rejected during the handshake, before any
user name or password is sent. The client's minimum version is TLS 1.2.

**Demo certificates.** The `certs` service (`deploy/gen-certs.sh`) creates them in Docker volumes on the first
`docker compose up`; the repository holds no private keys (a test checks this). The volumes are separate: `certs-ca` (public
`ca.crt` only) is visible to the broker, service and emulator; `certs-server` (`server.crt`, `server.key`) to the broker only.
The CA key is not stored anywhere: the CA is single-use, signs one certificate and disappears, so nobody can issue another one
that clients would trust. Certificates are reissued automatically when less than 30 days remain, the SANs change or files are
missing (or force it: `docker volume rm saasfor_certs-ca saasfor_certs-server`). This creates a new CA, so the service and
emulator must reload `ca.crt`: `certs` runs first on every `docker compose up`, but already running clients need a restart.
The certificate is issued for `mosquitto`, `localhost` and `127.0.0.1`; other names come from the `CERT_SANS` variable of the
`certs` service.

**Your own certificates (production).** The single-use demo CA is unsuitable for trust between organisations. Use a broker
certificate from your own CA with the broker host name in its SAN (the strict X.509 mode of Python 3.13+ also requires
`authorityKeyIdentifier`). Put `server.crt` and `server.key` where the broker reads them (`certfile`/`keyfile` in
`mosquitto.conf`; the key readable by the `mosquitto` owner only), and give `ca.crt` to the service and the sensors.

Client settings:
- **Service:** `MQTT_CA_CERT=/path/ca.crt` (or `mqtt.ca_cert`) enables TLS trusting only that CA; `MQTT_TLS=1` (or
  `mqtt.tls: true`) without `ca_cert` trusts the system store. The port is `MQTT_PORT` (8883). With a user name but no TLS the
  service logs a warning and the dashboard badge says the link is unencrypted.
- **Emulator:** `--mqtt-ca CA.PEM` or `--mqtt-tls`; `--mqtt` must use a name from the SAN (for example `localhost:8883`).
- **From the host:** `docker compose cp mosquitto:/mosquitto/certs-ca/ca.crt ./ca.crt`.
- A TLS error in the service (untrusted CA, name outside the SAN, broker without TLS) is logged once with a hint and without the
  password.

## HTTPS for the API, dashboard and WebSocket

In Docker the service serves **HTTPS only** (port 8000): dashboard, REST API (`X-API-Key` for `POST /api/events`, state,
alerts) and WebSocket (`wss://`, chosen by the front end under `https:`). There is no plain listener. TLS 1.2 and 1.3 are
accepted (1.0 and 1.1 are rejected, verified).

The image entry point `serve.py` is **fail-closed**: without `TLS_CERT_FILE` and `TLS_KEY_FILE` the service does not start, so
sensor keys cannot accidentally travel over plain HTTP. To run unencrypted on purpose (localhost only, or behind your own TLS
proxy): `ALLOW_INSECURE_HTTP=1` (a warning goes to stderr; only the value `1` works). The image deliberately does not run
`uvicorn` directly, which would bypass this check.

The same `certs` service creates the service certificate, but a **separate** one (SAN `service`, `localhost`, `127.0.0.1`) in a
**separate volume** `certs-http`: only the service sees its key, and only the broker sees the broker key. The service
certificate is not valid for the broker name and vice versa (verified). The same single-use CA signs both. The container
healthcheck (`healthcheck.py`) uses HTTPS and verifies the certificate as strictly as any client.

**Container.** The service image runs as uid 10001, not root. In `docker-compose.yml` its file system is read-only (it writes
only to the `incidents` volume and to `/tmp`), all kernel capabilities are dropped and `no-new-privileges` is set; the cluster
node (`deploy/ha-cluster`) does the same. The HTTPS key and the `incidents` volume belong to that uid: `certs` issues the key
to it, and on a stand created before this change it only changes the owner (certificates are not reissued, so the CA stays
trusted); the one-shot `data-owner` service hands the `incidents` volume over before the service starts. On a cluster node, run
`chown 10001:10001 certs/http.key` once.

The sensor emulator (uid 65534) and Qdrant (the `-unprivileged` image, uid 1000) run under the same limits; Qdrant writes only to
its `qdrant-data` and `qdrant-snapshots` volumes and to `/tmp`. On a stand whose `qdrant-data` volume was written by the older
root image, the one-shot `qdrant-owner` service changes the owner before Qdrant starts, and the data stays. All of this is
checked in CI by `sh scripts/check_service_user.sh`.

**Clients.**
- **Emulator:** `--url https://service:8000 --ca CA.PEM` (the default address is `https://127.0.0.1:8000`). For a development
  service without TLS: `--url http://127.0.0.1:8000` (with a warning that keys will travel in clear text).
- **Browser:** it does not know the demo CA, so it shows a certificate warning. Add `ca.crt` to the trusted certificates
  (`docker compose cp service:/certs/ca.crt ./ca.crt`) or accept an exception for the page. The demo certificate is issued for
  `localhost` and `127.0.0.1`, so open `https://localhost:8000` or `https://127.0.0.1:8000`.
- **curl:** `curl --cacert ca.crt https://localhost:8000/api/health`. On Windows (schannel) add `--ssl-no-revoke`: curl there
  requires a revocation check, and the demo CA has neither CRL nor OCSP. This disables only the revocation check; the chain and
  host name are verified as usual.
- On Windows a client tries `localhost` as IPv6 `::1` first, where the service does not listen, and may wait about 2 s before
  falling back to IPv4. The engine drops sensor events whose `ts` is older than 2 s, so sensors should use `127.0.0.1` or a DNS
  name.

**Your own certificates (production).** Put the service certificate and key where the container reads them (`/tls/http.crt`
and `/tls/http.key`) or change `TLS_CERT_FILE`/`TLS_KEY_FILE`; the host name must be in the SAN and the certificate needs
`authorityKeyIdentifier`. Give clients the signing CA. Alternatively, put a reverse proxy (nginx, Caddy, Traefik) in front,
with `ALLOW_INSECURE_HTTP=1` only on the internal interface between proxy and service: the proxy must then forward WebSocket
(`Upgrade`) and is responsible for TLS.

**HSTS is deliberately not set.** It applies to a host name regardless of port, and for `localhost` it would break all your
other plain `localhost` services in the browser. For a real domain name, enable it on the proxy.

## Dashboard sign-in

Only signed-in users see state, alerts and the WebSocket. These are **credentials separate from the sensors'**: an operator
cannot send events, and a sensor key does not open the dashboard (covered by a test).

| Without sign-in | After sign-in |
|---|---|
| `GET /` → 303 to `/login`; `/login` (form) | `/`, `/api/state`, `/api/config`, `/api/sensors`, `/api/incidents`, `/api/me` |
| `/api/state` and other reads → 401; `/ws` → 403 | `/ws` (WebSocket); detailed `/api/health` |
| `/api/health` → only `{"ok": true}` (for healthchecks) | `POST /api/logout` |

`POST /api/events` is not part of this: it is protected by the sensor key.

**Users.** The configuration holds only a scrypt hash, never the password:

```sh
dronewatch-keygen --dashboard-user operator --role operator            # asks for the password twice, prints the configuration line
dronewatch-keygen --dashboard-user operator --role operator --generate # random password, shown once
```

```yaml
dashboard:
  auth: required          # default in live mode; disabled only deliberately (warning in the log)
  session_ttl_s: 28800    # session lifetime (8 hours)
  users:
    - {name: operator, role: operator, password_hash: "scrypt$16384$8$5$..."}
```

New hashes use scrypt with N=2^14, r=8, p=5, one of the settings recommended by the
[OWASP Password Storage Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html#scrypt)
(about 16 MB per check). Older hashes (`scrypt$16384$8$1$...`) keep working and the service names their users in a start-up
warning: run `dronewatch-keygen` again and replace the line, because a stored hash cannot be strengthened without the
password. For every request that reaches password verification, the service computes scrypt once per distinct (N, r, p) set
found in the configuration, whatever the username. While old and new hashes coexist, each check therefore costs both.
**Before rolling back** to a version that only accepts p up to 4, restore the old hashes: it refuses to start with the new
ones.

**Several processes (shared sessions).** By default, sessions and the sign-in limit live in one process. To share them, add
Redis: `pip install 'dronewatch[redis]'` and

```yaml
dashboard:
  session_store: redis
  redis_url: rediss://redis.internal:6380/0   # TLS; plain redis:// only on localhost. Better put the password in DRONEWATCH_REDIS_URL
```

Fail-closed: an unreachable Redis at start-up stops the service from starting; at run time sign-in, session checks and the
WebSocket return 503 (the state broadcast goes quiet) instead of "no session" or "limit not reached". There is no in-memory
fallback. Redis stores only the SHA-256 of the token; its TTL enforces the session lifetime. **Scope:** only sessions and the
sign-in limit are shared. The engine (tracks, alerts, MQTT, incident database and audit log) stays per process, so several
processes without a shared engine see different pictures. AI and audit rate limits are per process too. For redundancy see
[high availability](operations.md#high-availability).

**Roles.** `role` is mandatory (the configuration does not load without it, and `dronewatch-keygen` requires `--role`). Each
role includes the rights of the one below:

| Role | May |
|---|---|
| `viewer` | read state, alerts, sensors, incidents, WebSocket; see the decision summary of an alert |
| `operator` | + confirm and dismiss alerts, ask the AI assistant |
| `admin` | + change the sensor layout and preview coverage (demo), read the audit log |

The server checks the role on every route (a guard test fails CI if a route has none); the interface merely hides what is not
available. An insufficient role gets 403 and a `denied` audit record. Without sign-in (demo without users, or a deliberate
`dashboard.auth: disabled`) an anonymous visitor is **only a viewer**: reads, changes nothing. An unknown role in a session
grants nothing.

**Fail-closed:** in `live` mode the service does not start without at least one user (the message points to
`dronewatch-keygen`). In `demo` mode with configured users, sign-in is also mandatory. Passwords have at least 12 characters
(`dronewatch-keygen` refuses shorter ones).

**How it is protected.**
- **Session:** a long random token in the `dw_session` cookie (`HttpOnly`, `SameSite=Strict`, `Secure` under HTTPS). The server
  keeps only the token's SHA-256. With the default in-memory store a restart signs everyone out. Sign-out destroys the session
  on the server; the WebSocket closes within one scan (≤0.5 s). When a session expires, its WebSocket closes too.
- **Password guessing:** at most 8 sign-in attempts per 5 minutes from one address (a successful sign-in resets the counter),
  then 429 with `Retry-After`; even the correct password is refused while blocked. An attempt is counted atomically BEFORE the
  password check, so a parallel burst cannot get past the limit (verified: 30 simultaneous requests give exactly 8 password
  checks and 22 refusals). Checking costs the same for existing and unknown names (timing does not reveal which names exist),
  and the error reply is identical. Over-long passwords are rejected before hashing.
- **Cross-site request forgery:** sign-in and sign-out accept only `application/json` (a foreign site's form cannot send it);
  `Origin`, if present, must match the host (for WebSocket too). The cookie is `SameSite=Strict`.
- **Headers:** `Cache-Control: no-store`, `X-Frame-Options: DENY` and `frame-ancestors 'none'` (the dashboard cannot be
  embedded elsewhere), `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`.
- **Content-Security-Policy:** scripts, styles, fonts and the map worker load from the service itself only; there is no
  `unsafe-inline` and no `unsafe-eval`, so injected markup cannot run code. `connect-src` and `img-src` also name
  `https://tiles.openfreemap.org`, but only when online tiles are turned on deliberately (`map.online_tiles: true`) and there is
  no local map file (see [map and coverage](map-and-coverage.md)). The map library (MapLibre GL JS, the CSP build) is served from `static/vendor`,
  not from a CDN.
- **Audit:** every sign-in, sign-out, failed attempt and block (name and address, never the password; the name is escaped, so a
  line break cannot forge a record). See [audit log](operations.md#audit-log).

**Limitations.**
- The attempt limit is per client address. Behind NAT or a reverse proxy all clients look like one address (in Docker it is the
  gateway, `172.x.0.1`), so one attacker can block sign-in for everyone. Behind a proxy set `FORWARDED_ALLOW_IPS` (only then
  does `dronewatch-serve` take the address from `X-Forwarded-For`), and the proxy must overwrite that header itself.
- Changing a password or role means running `dronewatch-keygen`, editing the configuration and restarting the service (which
  signs everyone out).
- The IP in the audit log is `request.client.host`. The application does not read `X-Forwarded-For` itself;
  `dronewatch-serve` parses proxy headers only when `FORWARDED_ALLOW_IPS` (trusted proxies) is set. Without it, behind a reverse
  proxy the log shows the proxy address.
- The API schema (`/openapi.json`, `/docs`, `/redoc`) is disabled.
- There is no two-factor authentication. A dashboard exposed to the Internet should sit behind a proxy with SSO or a VPN.
- The `Secure` cookie flag is set when the request arrived over HTTPS; behind a TLS-terminating proxy set `COOKIE_SECURE=1`.
- The emulator signs in by itself (`--dashboard-user NAME`, password in `DRONEWATCH_DASHBOARD_PASSWORD`, not in arguments).
  Real sensors need no dashboard sign-in.

## Dependencies and builds

The service, backup and Patroni images install Python packages only at the exact versions and SHA-256 hashes listed in the
repository (`pip install --require-hashes`), so a new or replaced release does not enter a build by itself. CI actions are
referenced by commit, not by tag. Dependabot proposes updates weekly, for `deploy/ha-cluster` too. It does not propose a
new major version of PostgreSQL or a new minor version of etcd: an existing cluster needs a planned upgrade for those, which
CI, starting from empty data, would not test.

After changing dependencies in `pyproject.toml`, regenerate the lock with [uv](https://docs.astral.sh/uv/); a test
(`tests/test_lock.py`) fails if the lock no longer satisfies `pyproject.toml`:

```sh
uv pip compile --universal --generate-hashes --extra redis --extra postgres pyproject.toml requirements-build.in -o requirements-lock.txt
# the cluster's Patroni image, from deploy/ha-cluster/patroni:
uv pip compile --universal --python-version 3.13 --generate-hashes requirements.in -o requirements.txt
uv pip compile --universal --python-version 3.13 --generate-hashes requirements-build.in -o requirements-build.txt
```

uv keeps the versions already in the output file; add `--upgrade-package NAME` to move one.

Not pinned: development and test tools, the `map` extra, system packages installed with `apt`, and base images (pinned by tag,
not by digest).

## What is not covered

- The sensor key is also in every MQTT message (a second check in the service, independent of the broker settings). The channel
  is encrypted, so it is not visible on the network, but the service sees it, as does anyone with the service's broker
  password. The key in the message could be replaced by a signature (HMAC), but the server would then have to store the key
  itself rather than its hash.
- Client certificates (mutual TLS) are not required: clients are authenticated by user name and password (broker) and by key
  (service). They can be enabled separately (`require_certificate true`), which changes how sensors are provisioned.
- Passwords in `deploy/mosquitto.passwd` are hashed with PBKDF2-SHA512 with 101 iterations (a format fixed by the broker):
  enough for long random keys, not for human-chosen passwords.
- Keys and passwords in `deploy/config.yaml`, `deploy/mosquitto.passwd` and `docker-compose.yml` are public demo values, and the
  single-use demo CA is unsuitable for trust between organisations.

For this reason `docker-compose.yml` publishes ports 8000 and 8883 on `127.0.0.1` only by default. Expose them (`0.0.0.0` or an
interface address) only after replacing all demo secrets (sensor keys, broker passwords, dashboard user), installing your own
certificates, and reviewing the limitations above, especially the attempt limit behind NAT.

## Untrusted events

Events (HTTP, MQTT) are untrusted, so the engine rejects anything that should not reach the filter: infinite and NaN values,
`range_m` outside `(0, 1.5 × max_range]`, `|elevation_deg| > 90`, a `ts` older than 2 s or more than 2 s in the future (clock
skew), a non-string `sensor_id`. The HTTP schema forbids `NaN`/`Infinity` (422 without echoing the values). Rejections are
counted in `stats.events_rejected`.
