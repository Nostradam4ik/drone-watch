# Drone Watch

**English** · [Français](README.fr.md)

[![CI](https://github.com/Nostradam4ik/drone-watch/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Nostradam4ik/drone-watch/actions/workflows/ci.yml)

Multi-sensor drone detection. A radar, an RF detector and an acoustic sensor each see only part of the picture; Drone Watch
fuses their measurements into **one track per drone**, places every track against protected zones and raises alerts that an
operator confirms or dismisses.

![Live dashboard: tracks over an offline 3D map of Paris, protected zones and sensor coverage](docs/images/dashboard-live.en.png)

*Demo mode with a simulated swarm.*

## Highlights

**Tracking**
- Extended Kalman filters with interacting multiple models (IMM), Mahalanobis gating, Hungarian assignment, triangulation
  from bearings alone.
- A radar going silent is detected: the affected rules switch off, and RF and acoustic sensors keep tracking from bearings
  alone. That works far worse with several targets: see [sensor health](docs/en/api.md#sensor-health-and-radar-failure).
- Over uneven ground, altitude is reported **above the ground under the target**, and the time to impact follows the slope.

**Map and coverage**
- A 3D map served from a single local file: no third-party tile server learns which area is being watched.
- Coverage of the protected zone, with buildings and terrain blocking the line of sight.
- A "visible from what height" view that shows where a drone can fly low and stay unseen, and an optional worst case
  with trees.

**Operations**
- The dashboard and sign-in page speak English, French and Ukrainian: the browser language is used first, a switcher is
  in the header, and the assistant answers in the same language.
- Operator review of every alert, incident replay (a minute before and after), sensor health.
- Encrypted backups of [SQLite](docs/en/operations.md#sqlite-backups) (while the service runs) and
  [PostgreSQL](docs/en/operations.md#postgresql-backups): each copy is opened and checked against the
  previous audit log. A second machine can pull its own copy, and failures can send a message.
- Hot standby on one node, or two data nodes plus a witness with PostgreSQL (Patroni) and Redis Sentinel.
- An optional assistant that answers questions about live data and past incidents (RAG on Qdrant, tool calling on Mistral).

**Security**
- A key per sensor, MQTT over TLS only with per-sensor ACLs, HTTPS for the API, dashboard and WebSocket.
- Roles (viewer, operator, admin), scrypt password hashes, and a hash-chained, append-only audit log.
- Fail-closed by default: the live mode refuses to start without sensor keys and dashboard users.

![Visibility floor: the lowest height at which radar or RF sees a drone, for each cell of the zone](docs/images/visibility-floor.en.png)

## Quick start

Python 3.12+.

```sh
pip install -e ".[dev]"
python -m uvicorn dronewatch.service.app:app --port 8000
```

Open http://127.0.0.1:8000: demo mode with a built-in swarm simulator, plain HTTP, for localhost only.

The whole stand over HTTPS with demo certificates: `docker compose up --build`, then https://localhost:8000
(sign-in details: [security](docs/en/security.md)).

For the 3D map, build the map file once, on a machine with Internet access:

```sh
pip install -e ".[map]"
dronewatch-mapbuild --lat 48.8584 --lon 2.2945 --radius-km 12 --out data/map/paris.pmtiles
```

Buildings, terrain and trees are separate files: see [map and coverage](docs/en/map-and-coverage.md).

## Documentation

| Topic | Contents |
|---|---|
| [Map and coverage](docs/en/map-and-coverage.md) | offline map, sensor layout editor, coverage, visibility floor, trees, buildings, terrain, real radar models |
| [Configuration and API](docs/en/api.md) | YAML configuration, HTTP and WebSocket API, event format, incident replay, sensor health |
| [Security](docs/en/security.md) | sensor keys, MQTT ACLs, TLS, HTTPS, dashboard sign-in and roles |
| [Operations](docs/en/operations.md) | audit log, high availability, backups, evaluating tracking quality, load limits, AI assistant |
| [HA cluster deployment](deploy/ha-cluster/README.md) | two data nodes and a witness |

## Development

```sh
pytest              # tests (some need PostgreSQL and are skipped without it)
ruff check .        # linter
mypy                # type check of src/
```

Browser tests of the dashboard: `pip install -e ".[dev,browser]" && python -m playwright install chromium`, then `pytest -m browser`.

```
src/dronewatch/
    fusion/       models, tracker, simulator, visualisation (python -m dronewatch.fusion.run)
    service/      FastAPI service: engine, authentication, dashboard, MQTT, configuration, static/
    service/ai/   operator assistant: Mistral client, Qdrant index, tools, agent
    emulator/     sensor emulator, standard library only (dronewatch-emulate)
tests/            pytest
docker/           service and emulator Dockerfiles
deploy/           demo configuration, MQTT broker, certificate generator, HA cluster
scripts/          cluster checks and failure drills
```

The dashboard code is `service/static/index.html` (markup only) and `service/static/app/` (ES modules; `index.html` loads
only `main.js`). Interface texts live in `lang_en.js`, `lang_fr.js` and `lang_uk.js`; a new text goes into all three, and
`tests/test_i18n.py` fails on a missing translation or a hard-coded string. Shared state lives in the object `S` in `core.js`. A new file must also be listed in `APP_FILES`
(`app.py`), otherwise the server does not serve it; a test checks this.

## Limits, stated plainly

- **All sensor measurements are simulated.** A [paired experiment](docs/en/operations.md#recorded-trajectories-with-simulated-sensors) used recorded paths from 30 drone flights and 43 birds. The repository contains no real sensor recordings.
  [`dronewatch-eval`](docs/en/operations.md#evaluating-tracking-quality) (OSPA, RMSE, missed and false tracks, ID switches,
  false alarms per hour) runs the real engine on a recording and is ready for real data, but **no accuracy on real hardware is
  claimed**.
- **No defence against birds yet.** The radar sees a bird like a small drone and RF and acoustic sensors do not hear it, so in
  simulation almost every bird raises an alarm: [about 400 false alarms per hour](docs/en/operations.md#birds-and-false-alarms-per-hour)
  at an assumed 60 bird groups per hour. Random false detections alone raised none in 3 simulated hours.
- **A second drone can arrive without a new alarm.** If a drone disappears and another one shows up within about 3 s close to
  where the first was heading, the old track takes it over: it stays on the screen and alarms again only if it enters a
  higher-level zone, or re-enters a `CRITICAL` zone after going more than 50 m past its edge. In simulation this happened in 95-100 % of runs when it appeared 0-30 m ahead after 0.5-3 s (up to 90 m
  ahead or 50 m to the side in part of the runs at 3 s), and never from 4 s on. A radar alone cannot tell this from one drone
  manoeuvring through a few missed detections.
- Terrain, building and tree visibility has not been checked against a real site. Tree heights are an assumption.
- Fast (jet) targets, in simulation only: one target flying straight past one radar at 450-1000 km/h is picked up, typically
  within 1.5-2 s and in the worst of 100 runs within 13 s. It spends only 10-45 s inside a 1.5-3 km radar. Several fast
  targets, hard manoeuvres at speed and a real radar's own maximum speed have not been checked.
- Those figures rely on sensor clocks being synchronised (NTP): the tracker uses each event's `ts` to know when inside the
  scan it was measured. A sensor clock that lags the service by 0.5 s or more roughly doubles the position error in the
  simulated swarm (4.3 to 9.8 m) and causes more track ID changes.
- A radar that reports less often than `scan_dt` must declare it: `period_s: 1.0` on that sensor in the config. Without it a
  radar-only track is never confirmed. In simulation a 1 Hz radar confirms a target after four sweeps (typically 3 s, 95 % of
  runs within 9 s), against 1.5-2 s at 2 Hz. The slowest radar accepted is one look in 4 s: see
  [slow radar](docs/en/operations.md#slow-radar-with-rf-or-acoustic-sensors).
- The two-node cluster and its backups have been rehearsed on one machine, not on real servers.
- The drone names shown in the demo are simulation profiles.
- Passwords and keys in `docker-compose.yml` and `deploy/` are **public demo secrets**. Replace them for anything beyond a
  local demo.
- Command-line tools, log messages, raw API error messages and code comments are in Ukrainian. So are custom zone names
  from your configuration, which are shown as written.

## License and data

[MIT](LICENSE). Map data © OpenStreetMap contributors (ODbL), Protomaps build. Fonts: Noto Sans, Space Grotesk,
JetBrains Mono (SIL OFL).
