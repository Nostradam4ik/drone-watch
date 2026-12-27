# Configuration and API

[← Back to the README](../../README.md) · [Français](../fr/api.md)

## Running

The package is installed from the repository root (src layout: without installation `dronewatch` cannot be imported). For a
live or Docker deployment, HTTPS is served by `python -m dronewatch.service.serve` (or `dronewatch-serve`) with
`TLS_CERT_FILE` and `TLS_KEY_FILE`; without them it does not start (see [security](security.md#https-for-the-api-dashboard-and-websocket)).
`docker compose up --build` brings up everything with demo certificates at https://localhost:8000. Dashboard sign-in: user
`demo`, password in `docker-compose.yml` (variable `DRONEWATCH_DASHBOARD_PASSWORD` of the `emulator` service; a public demo
secret).

## Configuration

Everything is set in YAML, with no code changes. The configuration files ship inside the package.

- [config.yaml](../../src/dronewatch/service/config.yaml): the active configuration. Default `mode: demo` (built-in swarm simulator).
- [config.example.yaml](../../src/dronewatch/service/config.example.yaml): a live-mode example with a comment (in Ukrainian) on every field.

Your own file: `CONFIG=path/to/file.yaml python -m uvicorn dronewatch.service.app:app --port 8000`.

In `mode: live` there is no simulator; events arrive at `POST /api/events`. In `mode: demo` the `sensors` and `zones`
blocks are checked but not used: the simulator provides the sensors, and the zones are derived from its radars (see
[map and coverage](map-and-coverage.md)). Alert settings are read from the file in both modes.

The configuration is validated at start-up: an unknown sensor type, duplicate ids, a negative range and, in live mode, missing zones or no
radar (when there are not two bearing sensors either) produce a clear error instead of a silent failure. So do an unknown field (a typo; the
message suggests the closest name), a key (or a YAML merge `<<`) given twice in one block, NaN or infinity, and a zone `center`
that is not exactly two numbers. A file with leftover unknown fields that older versions ignored must be cleaned up before the upgrade.

## Interface languages

The dashboard and the sign-in page are available in English, French and Ukrainian. The first visit follows the browser
language (English if it is none of the three); the switcher in the header is remembered in the browser, and detached panel
windows follow it. Translation happens in the browser: the API and the database keep the original texts (for example, zone
names in the incident log), so one server serves users in different languages. `POST /api/ai/ask` accepts
`lang` (`en`, `fr`, `uk`; default `uk`) and the assistant answers in that language.

## HTTP and WebSocket API

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/events` | a batch of sensor detections (format below) |
| GET | `/api/state` | current tracks and sensor state |
| GET | `/api/sensors` | sensor health: `OK` / `WAITING` / `LOST` |
| GET | `/api/config` | sensors and zones |
| GET | `/api/coverage` | zone coverage; `?floor=true`, `?accuracy=true`, `?trees=true`, `?target=nano|micro|mini|small` (see [map and coverage](map-and-coverage.md)) |
| GET | `/api/incidents` | alert log (SQLite; `DB_PATH`, default `./data/incidents.db`); `?status=new\|confirmed\|dismissed` |
| POST | `/api/incidents/{id}/review` | operator decision `{status, note?}`: confirm or dismiss (author taken from the session, history kept). It only labels the alert: it suppresses no future alerts and changes neither tracker nor zones |
| GET | `/api/incidents/{id}/replay` | replay record (target frames before and after the alert, plus sensor layout and zones at that time); 404 if there is none |
| GET | `/api/audit` | audit log (admin only): `?limit=` 1..1000, default 100, newest first |
| WS | `/ws` | state stream, twice a second |

Which of these require a sign-in or a role: [security](security.md#dashboard-sign-in).

## Event format

Azimuth is a compass bearing: clockwise from north.

```json
{"sensor_id": "radar1", "ts": 1760000000.5, "azimuth_deg": 212.0, "range_m": 640.0, "elevation_deg": 4.5}
```

A radar measurement may include `target_class`. Use the exact strings `drone`, `bird`, `aircraft` (crewed aircraft),
`vehicle` (ground vehicle) or `other` (an explicit different class). Omit the field for an unknown class.
HTTP, MQTT and JSONL evaluation ignore an unsupported, oversized or non-string value without dropping an
otherwise valid measurement or its batch. Only configured radar sensors can supply this hint.

A live track with RF identification carries `rf_current`: the model on which fresh RF data agree right now, `conflict`, or `null`
when there is no steady agreement (at least 3 scans over 1 second, the last one less than 3 seconds old). Unlike `rf_change`, it is not
limited to one change per 30 seconds.

A live track can include `radar_hint` with `sources` (each with `sensor_id` and `class`), the shared `class`
(null if radars disagree), and `conflict`. The hint is absent without stable votes. It never changes alarms.

For bearing sensors (RF, acoustic), `sensor_id`, `ts` and `azimuth_deg` are enough. Events older than 2 s are dropped.

`ts` is the moment the measurement was made (Unix seconds). The tracker uses it to compare the measurement with where the
target was at that instant, correcting at most one `scan_dt`. Keep sensor clocks synchronised with the service (NTP): a
lagging clock shifts positions by up to the distance the target flies in one `scan_dt`.

## Incident replay

The "▶ Replay" button on an alert card shows, on the same map, what every target did during the minute before the
alert and the minute after it: a time slider, pause, ×1/×4, and Esc or "✕ Close" to return to the live view. Live
alerts, notifications and sound stay active during playback. Replay is read-only (viewer role) and is not written to the audit log.

The engine keeps a ring buffer of frames in memory (one every `step_s`, all confirmed targets: position, velocity, level,
affiliation). When an alert fires, the `before_s` snapshot is written to the `incident_replays` table at once (so a crash does
not lose it), then `after_s` more seconds are appended; the sensor layout and zones are stored with the frames. Nothing is
written in quiet periods. Each record is bounded (frames, up to 100 targets per frame), and records older than `retention_days`
are removed. All records together take at most `max_mb`: above that the oldest are removed early, whatever the decision on their
alert, and the log says so once. Alerts, decisions and the audit log are never removed. A SQLite file does not shrink, but the freed
space is reused. A failed write is only logged: tracking is unaffected. Incidents older than this feature have no record.

```yaml
replay:
  enabled: true
  before_s: 60
  after_s: 60
  step_s: 1.0
  retention_days: 30
  max_mb: 5000
```

## Alarm sounds and a frozen screen

Browsers allow sound only after a click on the page; the header button shows the state. Each new alert sounds once, and a repeated
`CRITICAL` alert sounds again. A dive sounds too. Friendly targets are silent. A target with **unknown** affiliation sounds in a
`CRITICAL` zone and in a dive, but not in a `WARNING` zone: there it is usually a bird, so only the card and the notification
appear. A hostile target also sounds as soon as its track is in a zone, before the alert. At most one signal plays per second; a
signal that falls into that second plays with the next frame.

If no frame arrives for 3 seconds (or 6 scans, if that is longer), a red banner says that there is no live data, the map turns
grey, one soft signal plays and the page opens a new connection. An open connection alone does not count as live.

## Alert card

A card shows the level, the model and side, the target number, the time, the zone and the speed, then the two decision buttons.
A click on the card, or "⋯", opens the rest: the evidence, the note field and "▶ Replay". When only one type of sensor confirmed
the target, the evidence is always visible.

After a decision the panel offers "Undo" for 10 seconds. Undo writes the previous decision back; both entries stay in the history
and in the audit log. The second click of a double click is ignored, so it cannot decide the next alert.

Order: undecided `CRITICAL`, undecided `WARNING`, undecided alerts of targets last known as friendly, decided. An undecided friendly
alert is folded into one line at the end only while its live target is confirmed as friendly by fresh RF data that agree. It still
counts as awaiting a decision and still raises a notification. If the RF data conflict, change or are out of date, or if the track
is gone, the card is visible. An alert whose live target contradicted "friendly" even once ranks as an ordinary alert.

## Undecided alerts

The panel shows the 30 newest alerts. An older `CRITICAL` alert stays on screen until an operator confirms or dismisses it, and
undecided `CRITICAL` alerts come first. Up to 50 older ones are shown; the header counts the rest (`alerts_hidden` in `/ws`), and the
next one appears as soon as a decision frees a place. The service keeps at most 200 of them in memory and reads the
rest back from the log as places free up; all alerts stay there
(`GET /api/incidents?status=new`).

After a restart or a change of leader the alerts of the last 24 hours come back from the log, without sound or notification. In
`/ws` such an alert carries `restored: true`: its track number belongs to an earlier session, so it is not linked to live targets.
`quiet: true` marks an older undecided alert that is shown again without a signal.

## Impact prediction

While a target is diving, its card names the zone of the predicted impact point (or says it is outside the zones), with a
radius r; `/ws` and `/api/state` carry this as `impact: {x, y, r, zone, near_edge}`. The prediction assumes the target keeps
its course and descent rate. r combines the spread of the motion forecast (track error plus a moderate manoeuvre) with a
16 m margin. While the target is turning (judged from the last 6 s of its course), r also grows by the distance to where it
would land if it kept turning; the predicted point itself stays on the straight line. If a zone boundary lies within r, the
card says the zone is uncertain. It does not change alerts. Time to ground is shown for diving targets only.

**How far to trust r.** The margin was chosen on simulated dives so that about 68 % of impacts fall inside the circle.
Checked on 1200 other random straight, steepening and turning dives: 77 % in the last 3 s, 73 % at 3-6 s before impact,
85 % earlier. This is an average, not a guarantee for each dive: at 3-6 s turning dives landed inside 66-70 % of the time on
two sets (56-60 % without the widening). When a turn ends before impact the circle is often wider than needed. In the same
simulation the named zone was right about 98 % of the time when the card did not call it uncertain. None of this has been
checked on real drones; wind and free fall are not modelled.

## Sensor health and radar failure

The service watches when each sensor was last heard from. Silent for longer than `sensor_timeout_s` (default 5 s) means
`LOST`: the dashboard shows a banner and a red sensor, and `/api/health` returns `degraded: true` with `lost_sensors`.

When a radar fails, the rule "a target inside radar coverage must have radar confirmation" is switched off, and a track held by
RF and acoustic sensors is not removed. Position then comes from bearings only, so the error grows from a few metres to tens of
metres (visible in the track error column). When the radar returns, the rules are switched on again.

**Do not trust the picture without a radar when there are several targets.** In simulation, with bearing sensors only and one
target, the track was missing 4 % of the time and the position error (RMSE) was 55 m. With three targets or a swarm of eight
(two or three bearing sensors, including the case of a failed radar), targets were missed 25-41 % of the time, 23-41 % of
frames contained a false track, and in the eight-target swarm with three RF detectors tracks changed identity about 37 times
in 110 s. A track counted as matching a target within 150 m. These figures come from 30 runs per scenario with sensor layouts
and trajectories made up for the test: another site will give other numbers, and nothing was checked on real sensors. The
dashboard banner shown for a lost radar says that tracks can be false, missing or change numbers. A layout with no radar at
all keeps a permanent warning with the same advice.

**Shared bearings.** While no radar is alive (every configured radar is lost, or the layout has none), a track no longer takes one
bearing as certainly its own. Targets close to each other as seen from a sensor give almost the same bearing, and a wrong choice
pulls a track onto the neighbour. Instead, each bearing is shared between the nearby tracks by probability, and the doubt about
whose bearing it was stays in the track's error estimate. With a live radar nothing changes. In simulation (three RF detectors
with no radar, eight targets, two scenarios, 80 runs each), targets that entered a 300 m `CRITICAL` zone with no `CRITICAL` alarm
within 150 m of them fell from 199 to 73 of 1280. With one to three targets there was no gain: 6 of 240 instead of 2.

This does not make the picture trustworthy. In another simulation (three RF detectors, 30 runs, a track matched to a target within
60 m), the swarm of eight was still missed 31 % of the time (46 % before), and tracks changed identity more often: 45 times in 110 s
instead of 28. Two close tracks are kept apart only while one sensor gives both of them different bearings in the same scan (the same bearing
sent twice does not count, but two reports of one target that differ slightly would), so one track can still stand for
two targets: do not count drones from the picture without a radar. The figures in the paragraph above were measured before this change.

**Range without a radar.** Two crossing bearings start a track as far as the `max_range` of both sensors, so set `max_range` to what
the sensor really hears. Earlier versions stopped at 2500 m whatever the sensor. The position of a far target is rough: with sensors
1 km apart, hundreds of metres at 5 km.

**Heartbeat.** Without it, "the sky is empty" and "the sensor is dead" look the same. So every sensor should send
`{"sensor_id": "radar1", "heartbeat": true}` on every scan (HTTP or MQTT), even when it sees nothing. A sensor without a
heartbeat also works, but may appear `LOST` in a quiet period, and a scan in which the radar said nothing at all does not count
as "the radar did not see the target". The demo and the emulator send heartbeats themselves (emulator: `--no-heartbeat`
turns them off).
