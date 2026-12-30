# Operations

[← Back to the README](../../README.md) · [Français](../fr/operations.md)

- [Audit log](#audit-log)
- [High availability](#high-availability)
- [SQLite backups](#sqlite-backups)
- [PostgreSQL backups](#postgresql-backups)
- [Evaluating tracking quality](#evaluating-tracking-quality)
- [Event floods and thread safety](#event-floods-and-thread-safety)
- [AI operator assistant](#ai-operator-assistant)

On phones the alert list gets most of the screen under a shorter map, controls are sized for a finger, and **Details** shows the candidate count, event total, time, signed-in user, language choice and sign-out. A healthy MQTT broker chip is also behind **Details**; a broken or silent one stays visible. Friendly track levels use a muted, high-contrast color.

New alarms of the same level share one pop-up line with a count, and at most three pop-ups are on screen; the alert list and the
sound are unchanged. The target card stands beside its target (above it on a narrow screen).

## Audit log

A separate `audit_log` table in the same database as the incidents: who (name, role), when, what, on what, with what result and
from which address. Recorded: `login`, `login_failed`, `login_blocked`, `logout`, `review`, `layout_save`, `layout_reset`,
`audit_read` (reading the log is an action too) and `denied` (an attempt without the required role). Not recorded: passwords,
session tokens, layout bodies, questions to the AI, and the `POST /api/coverage` preview (it changes nothing). Only an admin can
read it: `GET /api/audit` or the audit tab of the dashboard (the log shows as soon as the tab opens, and each opening is recorded).

- **Record before acting (fail-closed).** A state change is written to the log first, then performed. If the write fails there
  is no action: 503. An alert decision is written in the same transaction as the status change. Refusals, failed sign-ins and
  sign-outs are written on a best-effort basis: a log failure is only logged and does not make the reply less safe.
- **Append-only.** Database triggers forbid UPDATE and DELETE. Rows are linked by a SHA-256 chain (each hashes the previous
  one), so changing or deleting a row is detectable even if the triggers were removed directly in the database. Deleting from
  the end or wiping the table shows up against the id counter (ids must run from 1 without gaps).
- **Integrity check:** `dronewatch-audit --verify [--db PATH]` (opens read-only; exit code 0 intact, 1 damaged with the id of the
  first bad record, 2 no file or table). For PostgreSQL: `--dsn`. The service runs the same check once at start-up: a damaged log
  **does not stop** the service (drone protection matters more), but an `ERROR` is logged and `/api/health` returns
  `audit: {ok, rows, broken_at}` to a signed-in user. That is the start-up result, not a check on every call (it scans the whole
  table), so the dashboard says "intact at start-up"; for a current check run `dronewatch-audit --verify`.
- **Untrusted input:** names, targets and notes are truncated and stripped of control characters; the dashboard renders them
  only through `textContent`.
- **Floods:** `login_failed` rows share a cap of 30 per minute across all addresses; beyond it there is one
  `login_failed_flood` summary per minute (every attempt still reaches the application log). The sign-in limiter counts IPv6 per
  /64 network. `denied` is aggregated: one row per address (/64) and name per 5 minutes, with a shared cap of 30 per minute and a
  `denied_flood` summary; `login_blocked` is one per address (/64) per window.

**Limits of the log.**
- Whoever can write to the database can **rewrite the whole chain** (recompute every hash): the chain detects changes to
  individual rows, not the replacement of the entire log. For stronger protection, keep the `head` printed by `--verify`
  somewhere else and compare.
- There is no automatic deletion or archiving: the table grows (the rate is capped as above, but watch the disk yourself). The
  1000-row limit applies to a single read only.
- The ok/error record after an action is best-effort: a `started` without an outcome may mean the process died in between.
- IP address: see the sign-in limitations (behind a reverse proxy it is the proxy's address).
- The log shares the database with the incidents: same backups and access rights.

## High availability

Several copies of the service, only one of them active. The others are hot standbys: they receive the same events and keep
live tracks, but write nothing and show nothing to people. If the leader fails, a standby takes over within `lease_ttl_s`
(6 s by default) without raising duplicate alerts. This is **not horizontal scaling**: there is one tracker (one drone = one
track), and the copies only back each other up.

### Active engine and hot standby

```yaml
ha:
  enabled: true                       # live mode only; default false (a single copy)
  redis_url: rediss://redis.internal  # redis:// only on localhost; better put the password in DRONEWATCH_HA_REDIS_URL
  lease_ttl_s: 6                      # 2..60
  instance_id: auto                   # hostname; HA_INSTANCE_ID overrides it (copies sharing a hostname)
```

**How it works.** The leader holds a lease in Redis (`dw:leader`, `dw:epoch`) and renews it every `ttl/3`. It measures the term
itself with a monotonic clock, so it stops considering itself leader before anyone else can take the lease. `epoch` grows with
every acquisition and is stored in the database (`ha_epoch`): a leader that wakes after a pause sees a newer epoch and cannot
write. Alerts raised by a standby before takeover are added as incidents with `failover = 1`; those the old leader had already
written are not duplicated: same zone, level and place (50 m), within 10 s. If it is not certain that both nodes saw the same target,
the alert gets its own undecided incident. A decision made on the old leader is never passed on by similarity: an alert the
new leader saw itself is shown again as undecided, next to the decided one. Two undecided alerts within 50 m
share one incident only while both are unidentified or carry the same model. A card linked to another node's incident gets its own
undecided incident as soon as RF identifies its target, or if that incident was identified or decided while another node led.

| | leader | standby | leader without a lease (DEGRADED) |
|---|---|---|---|
| MQTT, tracker | yes | yes | yes |
| database writes, audit log, changes | yes | no | **no** (503) |
| dashboard, API, WebSocket | yes | 503 | **viewing yes**, changes 503 |
| `POST /api/events` | yes | 503 (the sensor retries on the leader) | yes |
| `/readyz` | 200 | 503 | 200 |

A load balancer should watch `/readyz` (people can use the system only where it returns 200); every copy answers `/api/health`.
The leader mirrors HTTP events to the standby over the `dw:events` channel (without sensor keys; Redis must be on a closed
internal network).

**Deployment requirements:**
- **A broker account per copy** (`dronewatch-service`, `dronewatch-service-2`, ...) with an ACL line each. The broker sets
  `client_id` to the user name, so two copies sharing one would keep disconnecting each other. `MQTT_USER` selects it. Hash:
  `dronewatch-keygen --mosquitto NAME PASSWORD`.
- The `redis` package (extra `dronewatch[redis]`; included in the Docker image). If Redis is unreachable at start-up, the service
  does not start.
- This mode uses one SQLite file shared by all copies on one node. It protects against a process or container crash, **not the
  loss of the node**. Do not put SQLite on a network drive. To survive the loss of a node use the PostgreSQL mode below.

**Limitations:**
- If Redis is unreachable for longer than `lease_ttl_s`, the leader becomes DEGRADED: it keeps showing alerts but makes no
  changes. If dashboard sessions are in the same Redis (`dashboard.session_store: redis`), sign-in and viewing are refused during
  the outage (503, fail-closed). Separate Redis instances for sessions and HA are more resilient.
- If the link to Redis breaks, two copies may be ready (`/readyz` 200) at once; the old one cannot write (the epoch guard).
- Alerts raised by a DEGRADED leader while another copy took the lease are discarded with a log entry: the new leader saw the
  same events.

**Demo stand** (profile `ha`): `docker compose --profile ha up -d --build certs mosquitto redis ha-a ha-b` (listed explicitly,
without the ordinary `service`, which would write to the same volume without a lease). Copy A: `https://localhost:8011`, B:
`https://localhost:8012`. Redis and both copies share one network namespace because `redis://` is allowed on localhost only. To
test: check `/readyz` on both (one 200, one 503), `docker kill saasfor-ha-<leader>-1`, time until the other returns 200
(about 6–8 s), then `dronewatch-audit --verify`. Its configuration `deploy/config.ha.yaml` is `deploy/config.yaml` plus the `ha`
block: edit sensors and zones in both.

### Two nodes with PostgreSQL and Redis Sentinel

To survive the loss of a whole node: `storage.backend: postgres` (incidents, decisions, replays and audit log in PostgreSQL),
the leader lease and epoch guard in the same database (`ha.lease_store: postgres`, set automatically), and a `redis` section with
Sentinel for sessions and event relay.

```yaml
storage:
  backend: postgres
  # no password in the DSN (it is in DRONEWATCH_PG_PASSWORD); sslmode and target_session_attrs are mandatory
  dsn: postgresql://dw_app@vps-a:5432,vps-b:5432/dronewatch?sslmode=verify-full&target_session_attrs=read-write
ha: {enabled: true}
redis:
  sentinels: ["vps-a:26379", "vps-b:26379", "witness:26379"]   # quorum 2 of 3, at least three
  master_name: dw
  ca_cert: /certs/ca.pem        # mandatory: the server is verified, always TLS
```

Packages: `pip install 'dronewatch[postgres,redis]'`. If PostgreSQL is unreachable when an HA service starts, it does not start
(fail-closed). A failure at run time does not stop scanning: alerts stay on screen and are written when the database returns,
operator actions get 503, and `/api/health` reports `storage.ok`. The schema is created as `dw_owner`
(`dronewatch-db-migrate --dsn ... --init`; rights for `dw_app`: `deploy/ha-cluster/postgres-roles.sql`). To move a log from a
file: `dronewatch-db-migrate --dsn ... --from incidents.db` (the source is not modified, the target must be empty, the hash chain
is verified before and after). After an upgrade run `--init` again as `dw_owner`: it adds new indexes to an existing database. The
service also works without them, only slower.

**Sensors publish to both brokers** (one per node), so the death of a node with its broker does not cut off input, and the
standby sees the stream directly. The engine accepts every event twice without harm (duplicates create no extra tracks or alerts,
covered by `tests/test_dual_broker.py`), but both brokers must receive the **same** measurements: a sensor publishes one
measurement to two brokers rather than making two independent ones. The emulator (`--mqtt`) sends to a single broker, so two
emulator processes would produce different noise under one `sensor_id` and cannot be used to test duplicates.
If a sensor batch fails to send over HTTP or MQTT, the emulator still tries the other sensors in the scan. HTTP 401 stops the emulator so the operator can correct the key.

Full deployment steps: [HA cluster guide](../../deploy/ha-cluster/README.md). It has been rehearsed on one
machine, not on real servers.

## SQLite backups

For the default single-server setup. Do not copy `incidents.db` by hand while the service runs: the result can be corrupt.
`dronewatch-backup run --db` makes a consistent copy **without stopping the service**:

1. alerts, decisions and the audit log are read as one moment in time. A write by the service can wait
   for it (measured on a laptop: 0.8 s at worst with a 1 GB database and 80,000 alerts). After 2 seconds of reading the tool lets go and tries again, because a longer lock would make the service
   lose writes. This is not a hard limit: if the disk with the database itself hangs during a read, the lock waits with it.
   A slow backup disk does not matter, nothing is written there while the database is locked;
2. replay recordings, nearly all of the file, are read in small pieces with pauses (1 GB took 15 seconds);
3. the copy is checked: file integrity, the hash chain of the audit log, that it **continues** the last good copy, and that the
   service could write to every table;
4. it is encrypted with [age](https://github.com/FiloSottile/age).

The rules for suspect copies, `--accept-history-change`, `check` and `pull` are the same as for [PostgreSQL](#postgresql-backups)
below.

**Setup with docker compose**

1. On a trusted machine: `age-keygen -o dw-backup.key`. Keep this private key offline, in two places: **without it the copies
   cannot be restored.** The server only gets the public key (`age1...`).
2. In `.env` next to `docker-compose.yml`:
   ```
   BACKUP_RECIPIENT=age1...
   BACKUP_DIR=/mnt/other-disk/dronewatch
   ```
   On Linux the folder must belong to uid 10001 (`chown 10001:10001`, mode 0700). Without `BACKUP_DIR` the copies go to a Docker
   volume **on the same disk**, which does not help if that disk dies, and `docker compose down -v` deletes them.
3. `docker compose --profile backup up -d --build db-backup`. One copy now, then one a day.

The container becomes **unhealthy** when there is no fresh good copy. It sees the live database read-only. The health check
only looks at the copies: a run that could not remove an unencrypted leftover fails, but its new copy is good, so the container
stays healthy. Watch the log or set `BACKUP_NOTIFY_URL` for that. One copy by hand:
`docker compose --profile backup run --rm db-backup once`.

| Variable | Default | Meaning |
|---|---|---|
| `BACKUP_INTERVAL_S` | 86400 | seconds between copies |
| `BACKUP_KEEP` | 14 | good copies to keep (at least 2) |
| `BACKUP_REPLAYS` | 1 | 0 = leave out replay recordings: far smaller copies, but no replay of old alerts after a restore |
| `BACKUP_MAX_AGE_H` | 26 | age in hours after which the container is unhealthy |
| `BACKUP_NOTIFY_URL`, `BACKUP_HEARTBEAT_URL` | empty | notifications, as described for PostgreSQL |

**Without docker:** install `age`, then
`dronewatch-backup run --db data/incidents.db --out /mnt/other-disk/dronewatch --recipient age1...` from a scheduler.

**Restore**

Decrypt on the machine that has the private key, and put `restored.db` next to `docker-compose.yml`:

```
age -d -i dw-backup.key -o restored.db dronewatch-<time>.dump.age
```

Then swap the files while the service is stopped (with the `ha` profile, stop and start `ha-a` and `ha-b` instead). The old
database is moved to a `before-restore-...` folder, not deleted. Its `incidents.db-journal` must move with it, and the commands
do that: left behind, it would damage the restored file.

```
docker compose --profile backup stop service db-backup
docker compose run --rm --no-deps -v "$PWD:/in:ro" --entrypoint sh data-owner -c '
  set -e; cd /data; cp /in/restored.db new.db; chown 10001:10001 new.db; chmod 600 new.db
  old=before-restore-$(date +%s); mkdir $old
  for f in incidents.db incidents.db-journal; do [ ! -e $f ] || mv $f $old/; done
  mv new.db incidents.db; echo "old database: /data/$old"'
docker compose up -d service
docker compose exec service dronewatch-audit --verify
docker compose --profile backup up -d db-backup
```

The last command restarts the daily copies; do not leave it out. If the restored copy is not the newest one, the next backup
reports that the log does not continue. Accept that once, **before** the last command:
`docker compose --profile backup run --rm db-backup once --accept-history-change`.

Delete `restored.db` afterwards: it is not encrypted. The commands also work on a new, empty volume. **To go back** to the old
database, stop both services again and use the folder name printed above:

```
docker compose run --rm --no-deps --entrypoint sh data-owner -c '
  set -e; cd /data; mkdir undone; for f in incidents.db incidents.db-journal; do [ ! -e $f ] || mv $f undone/; done
  mv before-restore-<number>/incidents.db* .'
```

**Limits**
- Everything written after the last copy is lost. There is no restore to a chosen moment; use PostgreSQL for that.
- Each copy is as large as the database, and there are 14 of them. The tool refuses to start without room for the copy plus
  200 MB, so that it does not fill the disk the service writes to.
- While it runs, an unencrypted copy lies in the working folder (`--work-dir`; the `backup-work` volume in docker), which is
  as sensitive as the database. On Linux the folder is refused if others can write to it or to any folder above it (a shared
  `/tmp` is fine); on Windows this is not checked, so choose a private one. It is removed at the end. If a run was killed, the
  next run removes it, and leaves alone a run that is still going. If one of these copies cannot be removed, the run fails and
  says so, even when the new backup itself is good.
- Alerts and the log are of one moment; replay recordings of those alerts may be a little newer, or already expired. One still
  being written is saved as incomplete.
- The alerts and the log are held in memory during the copy (about 25 MB for 80,000 alerts).
- Damage inside a replay recording, or changed text in an alert row, is not noticed.

**Rehearsal:** `sh scripts/sqlite_backup_drill.sh` (needs only Docker, runs in CI): copy under constant writes, decryption,
restore, service start.

## PostgreSQL backups

For the two-node deployment. Replication is not a backup: a deleted or corrupted record is repeated on the replica.
`dronewatch-backup` runs on a **separate machine outside the cluster** (not a data node, and not the witness, which holds no
data by design), once a day by default.

A backup counts only if all of this succeeds:

1. `pg_dump` from the current primary;
2. a **trial restore** into a throwaway PostgreSQL inside the backup container;
3. the audit log hash chain is intact;
4. the new copy **continues** the previous good one: old audit records are not rewritten or missing, and the incident and
   review tables have not shrunk;
5. encryption with [age](https://github.com/FiloSottile/age).

If check 3 or 4 fails, the state is kept as a `*-suspect.dump.age` file, the run fails and older good copies are not deleted.
Later runs are still compared with the last good copy, so the alarm does not clear itself. **Treat it as possible tampering**
until shown otherwise. Only when the cause is known and legitimate (for example, the database was restored from an older copy),
accept it once with `--accept-history-change`. A broken hash chain cannot be accepted this way.

**Security**
- The backup machine holds only the **public** key, so it cannot read its own copies. Keep the private key offline, in two
  places: **without it the copies cannot be restored.**
- The plain dump and the restored data live in memory only (tmpfs). The container is read-only, drops all capabilities and
  opens no ports. (The optional export for a second copy, below, is a separate container that does open one.)
- The role `dw_backup` has read access only.
- A dump is treated as **untrusted**: after a break-in it may contain someone else's code. The trial restore and its checks log
  in as a throwaway role with no privileges. For the same reason, a real restore loads the dump while logged in as the schema
  owner, never as the PostgreSQL superuser (`pg_restore --role` is not enough).

**Setting it up**

1. On a trusted machine, not the backup machine: `age-keygen -o dw-backup.key`; the public key (`age1...`) goes to the backup
   machine.
2. Set `DW_BACKUP_PASSWORD` on the data nodes **before the cluster is first started**, so that the role is created. An existing
   cluster needs the role and its access rule added by hand.
3. Connect the backup machine to the private network and give it the cluster CA certificate (never the CA key). In
   `deploy/ha-cluster/backup/.env` set `A_IP`, `B_IP`, `DW_BACKUP_PASSWORD` and `BACKUP_RECIPIENT`.
4. From `deploy/ha-cluster/backup`: `docker compose -f docker-compose.backup.yml --env-file .env up -d --build`.

**Monitoring.** The container becomes **unhealthy** when there is no fresh good copy (stale, suspect or damaged). The same check by
hand: `dronewatch-backup check --out /backups`. A failure can also send a message (below).

**Restoring.** Follow the step-by-step procedure in the [HA cluster guide](../../deploy/ha-cluster/README.md). The old database is renamed, not deleted. After a break-in, use a copy made **before** it.
Every few months, restore a recent copy on a test system with your offline key: the daily trial restore proves the dump is sound,
not that your private key is still there.

**Rehearsal** on one machine: `sh deploy/ha-cluster/sim/sim.sh up`, then `sh scripts/ha_backup_drill.sh` (backup, rights of the
backup role, restore of the cluster from that copy, next backup). It does not run in CI. **None of this has been tried on real
servers.**

**Limits**
- The dumps are scheduled snapshots: after a failure, everything written since the last copy is lost (up to a day by default;
  `BACKUP_INTERVAL_S` shortens it). An optional continuous WAL archive allows restoring to a chosen moment: see the
  [cluster guide](../../deploy/ha-cluster/README.md#continuous-wal-archive-and-point-in-time-restore-optional). It is not
  included in the second copy.
- Without the second copy (below), the copies exist only on the backup machine.
- A change to the contents of incident rows that leaves their number unchanged is not detected by comparing copies.
- Suspect copies are not removed automatically: watch the disk space if an alarm lasts.
- The contents of a dump are not filtered against an allow list.

### Second copy on another machine

Optional. A second machine **pulls** the encrypted copies over SSH and keeps its own. The backup machine cannot write to it,
so breaking into the backup machine does not let anyone delete or change what the second one already holds.

- The backup machine runs an extra export container: `rrsync` read-only, one allowed key, no shell, no port forwarding. This
  is the one port that machine then opens; allow it only from the second machine.
- The second machine treats the source as hostile: a copy is accepted only if it matches its manifest (size and SHA-256), an
  accepted copy is never overwritten, and a different file under a known name is a failure.
- Retention is by age since received (30 days by default), not by count, so a source cannot push good copies out with new
  fake ones. The two newest good copies, all suspect ones, and for a year the first good copy of each month are kept.
- If the second machine's clock is behind what it has already recorded, it takes and removes nothing; if a copy arrives after a gap longer
  than the age limit, it stops removing anything and keeps failing until you check the clock and delete
  `/backups/clock-hold`. Keep it synchronised (NTP).
- An unreadable file at the source does not stop the others from arriving. A local manifest damaged by a power loss is set
  aside as `.damaged`, reported once, and the copy is checked again.
- `dronewatch-backup check --pulled --out /backups` fails when nothing new has arrived for 26 hours.

**Point-in-time restore from the second machine (optional).** With `PULL_PITR=1` (see the guide below) the second machine
also pulls `wal/` and `base/`, so the database can be rebuilt at a chosen moment even if the backup machine is lost. The same
rules apply: nothing is accepted unless it matches its manifest, an accepted file is never overwritten, and a different file
under a known name is a failure. Retention is by age since received (14 days by default, `PULL_PITR_KEEP_DAYS`): base copies
older than that are removed except the two newest good ones, together with the WAL only they needed. Nothing is removed in a pull that had any problem, was partial, or whose newest base copy does not pass the check (fresh, WAL
without gaps since it started): the last usable recovery point must not go together with the old ones. Two pulls into one
directory cannot run together (a lock). There is no yearly
tail for these, because a monthly base copy would need a year of WAL. What was removed here for age, and WAL older than every good
base copy kept here, is not fetched again even if the backup machine still holds it. `dronewatch-backup check --pulled` then also
requires a fresh good base copy, fresh WAL and no gaps since that copy started. The directory has the same layout as on the
backup machine, so the restore is the usual `dronewatch-backup pitr-restore --out /backups ...` with your private key.

**Notifications.** On either machine, an optional webhook receives `{"text": "..."}` when a backup or pull fails, and an
optional heartbeat URL is requested after each success. Point the heartbeat at a service that complains when it stops, to
notice a machine that has gone silent. Messages carry no details: read the log.

Setup and variables: [HA cluster guide](../../deploy/ha-cluster/README.md#second-copy-and-notifications).

**Limits of the second copy**
- It cannot tell whether a copy can really be restored: only the holder of the private key can.
- **Well-formed fake copies raise no alarm.** A broken-into source can send rubbish with matching manifests every day: pulls
  succeed, and after the retention period only the monthly copies from before remain. Only a trial restore with your private
  key can tell, so restore the newest copy **from the second machine** more often than `PULL_KEEP_DAYS`.
- A broken-into source can also fill the disk (WAL and base copies are far larger than dumps: size the disk for
  `PULL_PITR_KEEP_DAYS` of both).
- Deleting `clock-hold` while the clock is still wrong ages copies early. After a jump is corrected, pulls fail until the `.json` files with a future `received` are removed.
- Noticing silence needs an outside service; the project does not provide one.
- Not tried on real servers or a real second site.

**Rehearsal of the second copy:** `sh scripts/offsite_backup_drill.sh` (needs only Docker, runs in CI).

## Evaluating tracking quality

`dronewatch-eval` feeds a recording of sensor events to the same `Engine` the service runs (controlled clock, no network) and
computes metrics. It measures the real code, not a separate copy of the tracker.

```sh
dronewatch-eval simulate --out rec/ --scenario swarm --seed 1                 # a recording from the simulator (ground truth known)
dronewatch-eval simulate --out quiet/ --scenario none --birds 60 --duration 3600   # an hour with no drones, with birds
dronewatch-eval run --events rec/events.jsonl --truth rec/truth.jsonl --sim-sensors ideal
dronewatch-eval run --events flight.jsonl --truth gps.jsonl --config deploy/config.yaml --json report.json
dronewatch-eval run --events day.jsonl --no-drones --config deploy/config.yaml       # a day with no flights: false alarms
```

**Recording format**: JSONL, one event per line as in `POST /api/events`: `sensor_id`, `ts`, `azimuth_deg`, `range_m`,
`elevation_deg` (optionally `drone_model`, `target_class`, `heartbeat`). **Ground truth** (where the targets really were): JSONL
`{"t": ts, "id": "gps1", "x": m, "y": m, "z": m}` in sensor coordinates (east, north, up from the point (0, 0)); linear
interpolation between samples; a gap longer than `--max-gap` (5 s) makes the target inactive. An optional `"kind"` says the
object is not a drone (`"bird"`, `"car"`; default `"drone"`): it is not a target for the metrics, only a known cause of false
tracks and alarms. `--truth-offset` corrects clock offset. For recordings without heartbeats: `--synthetic-heartbeat`.
`dronewatch-gps2truth` converts a CSV GPS log into the ground-truth format. With a live `--config`, evaluation uses `map.dem` and the configured origin. Demo and missing files use flat ground.
The JSON report records `terrain` and `terrain_error`. An unreadable or out-of-coverage grid also produces a warning in the text report.
`--no-drones` replaces ground truth for a recording in which no drone flew: then every alarm is false.

**Metrics** (with ground truth): OSPA (`--cutoff` c, `-p`; position and cardinality parts separately), RMSE, missed targets,
share of false tracks (by id and by frame), ID switches, time to confirmation, alarms. By default the horizontal plane is compared
(`--dim 2`): without a radar the tracker only assumes the altitude. Without ground truth only track statistics and the alarm
count are computed (how many tracks, how long they lived, "flickering" ones), and the report states that OSPA is impossible.

**Alarms** are the engine's own: a confirmed track that lived `min_age_s`, inside the radar's cover only with a fresh radar
detection, entering a zone. With `--config` the zones come from the config; without it there is one zone over the whole sensor
coverage, so every target that passes the alarm filters raises one (an upper bound). An alarm is **true** if a drone of the
ground truth was within `--gate` (60 m) of the track at that moment, **false because of a bird** (or another `kind`) if that
object was, and **false because of clutter** if nothing was. The report gives false alarms per hour with an exact 95 % Poisson
interval: zero false alarms in one hour only shows the rate is below 3.7 per hour. Showing "under one per day" needs about four
days without a false alarm.

**Repeated alarms.** A track raises one alarm per level. The exception is `CRITICAL`: once the track has gone more than 50 m past
the edge of every `CRITICAL` zone, entering one again raises a new `CRITICAL` alarm and a new incident. Without a radar a track can
jump from one drone to another, and before this rule the second drone got no alarm. In simulation (three layouts without a radar,
groups of 8 drones, 240 recordings of 110 s) targets that entered the zone with no `CRITICAL` alarm within 150 m fell from 297 to
246 of 1920. The price was 241 extra `CRITICAL` alarms, about one per recording, and 105 of them had no drone within 150 m. A drone
that really leaves and comes back alarms every time, with a radar too. `WARNING` is not repeated.

### Birds and false alarms per hour

Birds are the main source of false alarms for a counter-drone radar. In the simulator (`fusion.sim.bird_targets`) the radar sees
them like drones (X-band RCS of the same order: a pigeon about 0.001 to 0.01 m², a DJI Phantom about 0.01 to 0.02 m²), while RF
and acoustic sensors do not hear them. Groups arrive as a Poisson flow; some are flocks, a fifth circle over one point (gulls,
raptors in thermals) and then land. Measured: the RCS overlap and airspeeds of 8 to 23 m/s across species
([Alerstam et al. 2007](https://pmc.ncbi.nlm.nih.gov/articles/PMC1914071); Bruderer & Boldt 2001). Assumed and marked as such in
`BIRD`: the RCS distribution, altitudes, flock sizes, path wander, share of circling birds and, above all, **density**. Count
birds at your own site.

```sh
python -m dronewatch.service.alarm_bench --hours 1 --birds 60 --seeds 3
```

Simulator result (3 runs, default sensors, one zone over everything):

| scenario | false alarms per hour (95 %) | note |
|---|---|---|
| clutter only, 3 h | 0 (at most 1.2) | random false detections never reach an alarm |
| birds, 60 groups/h, 3 h | 402 (379 to 425) | 93 % of birds raised an alarm, 2.5 alarms per bird |
| swarm among birds, 600 groups/h | — | all 24 drones found, 1.7 % missed, as without birds |

In these simulations the false alarm rate scales with bird density. The share of birds that raise an alarm does not.
The system **has no automatic defence against birds**.
Birds can pass every alarm filter. A bird track also breaks and restarts
at the edge of detection, and each new track raises a new alarm. For comparison, the Blighter A400 datasheet states a false alarm
rate of one per day (adjustable). These are simulator numbers, not a measurement on real hardware.

The target card shows sensor types seen in the last three seconds. The alarm list preserves the same information
at alarm time. Two distinct types (radar, RF or acoustic) corroborate a track. Two radars count as one type.
On an unidentified track, **radar only** means no other sensor type reported the track in that window.
Both birds and silent drones can produce this pattern. The hint never delays, suppresses or downgrades an alarm.

**Radar estimate.** A radar can suggest a class such as a possible bird. The dossier lists the sources.
The alert card follows the live track, so the estimate can change or disappear after the alarm. Each radar gets
one vote per scan at most. Inconsistent readings in one scan give no vote. Two of its last three valid votes
must agree. Votes expire after three radar sweeps (30 seconds for a 10-second radar), with a minimum window
of three service scans and three seconds. These thresholds are assumptions. We have not tested them on real radar.

Different stable radar estimates trigger a conflict even when a majority agrees. A bird, crewed aircraft or
ground vehicle estimate also conflicts with RF drone evidence, including an unknown model or disagreement
between RF sensors. Check both sources. A bird estimate never suppresses, delays, merges or lowers an alarm.
This feature does not reduce the number of alarms.

### RF model changes on a track

The live target card shows the last audited change in fresh RF reports. The main identification still uses
accumulated votes and may differ. The first stable model sets a baseline. A different model or a disagreement
between RF sensors requires three matching votes across distinct scans spanning at least one second.
A disagreement requires different known models from separate sensors in each counted scan. Scans without a vote
do not count. A different vote or three seconds without a vote resets the sequence.

The system records at most one `rf_model_change` per track every 30 seconds. After that interval it checks the
current stable observation again. Intermediate changes are not queued. Only committed changes appear on the card.
After three seconds without a known model, a quiet note appears until fresh identification resumes. This absence
creates no audit entry. None of these indications changes an alarm or establishes that a different object is present.

### Realistic target motion

The `swarm` scenario flies straight lines at 14 to 20 m/s for every model. `--scenario maneuver` (`fusion.motion`) flies the
same eight drones with the cruise speed of each model (Geran-2 about 50 m/s, quadcopters 12 m/s), a 40 to 90° change of course
along an arc limited by bank angle, quadcopters braking to a 15 s hover, and wind gusts. Speeds come from secondary open
sources that disagree by tens of percent; bank angles, hover time, course changes and gusts are assumptions, all marked in
`FLIGHT`.

```sh
dronewatch-eval simulate --out rec/ --scenario maneuver --seed 1
```

Simulator result, factors added one at a time (20 runs, default sensors with a radar):

| motion | RMSE, m | missed, % | ID switches per run |
|---|---|---|---|
| sharp corners, 14 to 20 m/s | 5.7 | 2.1 | 5.4 |
| + model speeds, still sharp corners | 6.3 | 1.9 | 6.1 |
| + turns along an arc | 5.0 | 1.7 | 1.6 |
| + hover | 5.0 | 1.7 | 1.6 |
| + gusts | 5.0 | 1.7 | 2.1 |

With a radar the tracker holds this motion, and no drone was left unfound. Instant corners, which no aircraft can fly, caused
most of the ID switches. **Without a radar** (RF and acoustic only) the same scenario is poorly tracked: 77 to 95 % of the time a
drone has no track within 60 m, worst for the fastest one. Not modelled: terminal dives of loitering munitions, wind that
changes ground speed for a whole flight, climbs and descents in manoeuvres.

### Drones flying close together

Two tracks closer than 20 m used to be treated as one target seen twice, and the newer one was removed. Now they stay separate if one
radar gave each of them its own detection in the same look (time stamps within 0.03 s), and for 2 s after that (or 2.25 periods
of a slow radar). Detections from different radars prove nothing: each has its own error. If the radar stops separating the pair, the
second track disappears after that time. Simulator result, 8 runs per row, the same recordings before and after:

| scene | missed before, % | missed after, % | ID switches per drone, before | after |
|---|---|---|---|---|
| two drones 10 m apart | 48.7 | 10.0 | 4.1 | 4.8 |
| two drones 20 m apart | 45.8 | 5.1 | 4.1 | 1.1 |
| five drones 15 m apart | 53.9 | 10.2 | 11.7 | 5.1 |
| swarm of 20 | 3.2 | 1.3 | 0.7 | 0.3 |

False alarms did not grow in any scene. At 10 m the two tracks still swap numbers often. The simulated radar separates targets at any
distance; a real one merges echoes closer than its own resolution, and then the system sees one drone. A radar that often
reports one target twice in the same look can now produce a short-lived second track: with 30 % such doubles one drone had
5.0 % of its track time in false tracks instead of 3.4 %.

### Slow radar with RF or acoustic sensors

A track the radar does not confirm for 3 s inside its cover is removed. With a radar that looks once in 4 s (`period_s: 4`) and RF or
acoustic sensors reporting every scan, this removed real tracks between two looks. Now a track the radar has already seen is
removed only when the next look is overdue (1.25 periods). A track the radar has never seen, such as a false crossing of bearings,
still goes after 3 s. Radars looking every 2.4 s or more often behave as before. Simulator result, 12 runs per row on
the same recordings, radar once in 4 s with one RF detector and one microphone:

| scene | missed before, % | after | drones with no alarm, before | after | false alarms, before | after |
|---|---|---|---|---|---|---|
| swarm of 8 | 63.3 | 7.5 | 60 of 96 | 0 of 96 | 30 | 18 |
| manoeuvring drones | 65.4 | 12.2 | 58 of 96 | 0 of 96 | 28 | 22 |
| one drone at 50 m/s | 86.0 | 23.8 | 9 of 12 | 0 of 12 | 7 | 8 |

A slow radar still loses time on fast targets: a faster radar is better where the choice exists.

### Ring-wing FPV drone

In 2026 a quadcopter flying inside a ring-shaped wing appeared at the front. Open sources say little: the construction, serial
production and a range of up to about 50 km come from the radio specialist Serhii Beskrestnov ([Ukrainska Pravda](https://www.pravda.com.ua/eng/news/2026/03/27/8027474/));
sources disagree even on its name ([TechRadar](https://www.techradar.com/pro/ukraine-shoots-down-bizarre-russian-ring-drone-after-working-out-it-wasnt-a-ufo), [EurAsian Times](https://www.eurasiantimes.com/russia-revives-u-s-concept-drone/)). Whether it is quieter than an ordinary
quadcopter, and whether it is flown by radio or over optical fibre, is not confirmed. The simulator therefore does not guess: besides
its radar size class, a target now carries how loud it is (`loud`, sound power relative to the reference drone the microphone is
calibrated for) and how strongly it transmits (`radio`, 0 for a fibre link). A drone 10 dB quieter is heard like the reference
drone √10 times farther away (sound falls off as R²).

`--scenario ring` (`fusion.motion.ring_wing_targets`) flies four attack runs on the object at (0, 0), one after another from
different sides: from 3 km away at 30 to 100 m altitude, a dive to the ground over the last 150 m, impact within 150 m of the
object. The cruise speed of 25 m/s (90 km/h) and the rest of the geometry are assumptions, all listed in `RING`. The JSON report
(`--json`) now has `warning_s`: for each drone, the time from its first true alarm to its last ground-truth point, which in these
runs is the impact.

```sh
dronewatch-eval simulate --out rec/ --scenario ring --duration 200
python -m dronewatch.service.ring_bench --seeds 10
```

`ring_bench` runs a grid over what is unknown: 0, 10 or 20 dB quieter, radio or fibre, radar size class (`nano` 250 g, `micro`
0.9 kg, `mini` 3 kg). It uses the simulator's default sensors (one radar at the object, one RF detector, one microphone) and the
same sensors without the radar. Simulator result, 10 runs of 4 drones per row:

| sensors | radar size class | link | quieter, dB | with an alarm | median warning, s | worst, s | distance to impact at alarm, m |
|---|---|---|---|---|---|---|---|
| radar + RF + microphone | micro or mini | any | 0 to 20 | 40 of 40 | 54 | 48 | 1330 |
| radar + RF + microphone | nano | radio | 0 to 20 | 40 of 40 | 28 to 30 | 18 | 700 to 730 |
| radar + RF + microphone | nano | fibre | 0 to 20 | 40 of 40 | 24 to 25 | 16 to 17 | 570 to 620 |
| RF + microphone | – | radio | 0 | 14 of 40 | 11 | 1 | 260 |
| RF + microphone | – | radio | 10 | 5 of 40 | 6 | 1 | 140 |
| RF + microphone | – | radio | 20 | 2 of 40 | 4 | 4 | 105 |
| RF + microphone | – | fibre | 0 | 1 of 40 | 13 | 13 | 320 |
| RF + microphone | – | fibre | 10 or 20 | 0 of 40 | – | – | – |

With a radar every run raised an alarm, and neither loudness nor the link changed much: the radar decides when the alarm comes.
What matters is how well the radar sees the drone: if it reflects like a 250 g drone, the warning is halved. `mini` gives the same
result as `micro` because the simulator sees nothing beyond a sensor's `max_range` (1500 m here), however large the drone.
**Without a radar** only about a third of ordinary drones raised an alarm, often seconds before impact; quieter ones rarely,
and ones on fibre almost never, because a single microphone gives a bearing but no position. Times scale with the
assumed speed; distances do not.

Not modelled: hovering and the radar's Doppler filters (a real radar can lose a hovering drone in clutter), a faster terminal
dive, more microphones or RF detectors around the object, terrain and buildings. These are simulator numbers, not a measurement
on real hardware.

**Honest limitation:** the repository contains no real sensor recordings. All numbers in tests and examples come from the
simulator: they check the tool itself and allow tracker versions to be compared, but are **not** an assessment on real hardware.
That needs a sensor recording and ground truth (for example the GPS log of your own drone). The metrics are computed on live
tracks after `Engine.tick`, so they differ slightly from `python -m dronewatch.fusion.run` (which drives the tracker directly and
measures distance in 3D).

## Event floods and thread safety

All state changes happen under a single lock, `Engine.lock`, taken by HTTP threads (`/api/events`, `/api/state`), the MQTT
thread and the scan loop. Events are validated outside the lock, and a batch enters the buffer in one acquisition.

The buffer is bounded: `max_events_per_sensor_scan` events per sensor per scan (default 150), `max_tracks` tracks (200), at most
30 bearings per sensor per scan go into triangulation, and one `POST /api/events` holds at most 1000 events (otherwise 422).
Events above the caps are dropped and counted (`stats.events_dropped`, `tracks_capped`, `bearings_truncated`), and the dashboard
shows losses by category over the last ten seconds. The first live frame sets the baseline. The badge clears ten seconds after the last increase. A failed write of a scan to the database is counted in `stats.write_errors` and logged.

**Full or locked SQLite disk.** Scanning goes on and the screen keeps updating. New alerts stay on screen without a number and wait
in memory (the newest 200), then are written once the database accepts writes again; `/api/health` reports `storage.ok: false`
until that happens, so monitor it. Decisions on incidents and other audited actions are refused with 503 in the meantime. Alerts
waiting in memory are lost if the service is restarted before the disk is freed: **free the disk first, restart later**.
Alerts written late have no replay.

Without the caps, 300 random events per sensor made a scan take up to 27 s with a `scan_dt` of 0.5 s; with them the worst
measured scan was about 1.1–1.5 s. After optimising the gating (analytic Jacobian; `S`, `S⁻¹` and `ln det S` computed once per
track–sensor pair, and the whole cost row in one matrix operation) it is about 0.03 s, so the caps can be raised (see the table
in `config.example.yaml`). A normal swarm never hits them.

**Measure a scan on the target hardware** before raising the caps: `dronewatch-bench --config deploy/config.yaml` runs the worst
flood (random detections from every sensor, three times the cap) and says whether a scan fits within `scan_dt` (exit code 1 if
not). `dronewatch-bench --sweep` prints scan time against the caps.

**Container logs.** Every service in the compose files keeps at most 5 log files of 10 MB (`json-file` driver), so a noisy container
cannot fill the disk. Older lines are lost: if you must keep logs longer, ship them to another machine. The limit applies to
containers created after the update: run `docker compose up -d` with the new files, a plain restart keeps the old setting.

## AI operator assistant

A chat in the dashboard: the operator asks in natural language ("what is in zone A now?", "has this happened before?"), and an
agent on Mistral AI decides which real data to look at, through four read-only tools (`get_state`, `get_sensors`,
`get_incidents`, `search_similar_incidents`) over the same `Engine` as the HTTP API. `search_similar_incidents` is a semantic
search for similar past alerts in Qdrant (`mistral-embed` embeddings), not a keyword search: new alerts are indexed in
the background, usually within seconds, up to an hourly limit.
If the assistant reaches its step or tool-call limit, the service explains the limit in the requested language.

**Indexing limit.** An indexed alert costs a paid embedding and stays in Qdrant: nothing is deleted there automatically. Each
running service therefore accepts at most `ai.max_indexed_per_hour` alerts (200 by default) in a one-hour window; `0` turns
indexing off, while the chat and the search over what is already indexed keep working. Alerts other than CRITICAL may take at
most half of the window (rounded up), so the rest is left for CRITICAL ones.

What the limit does not promise:

- The limit counts alerts accepted into the queue, in fixed windows, not sliding ones: around the change from one window to the
  next, up to twice the limit can be accepted within a short time. After a stall, alerts accepted in several windows can be
  sent together; the queue size below bounds that. The count is kept in memory, so a restart begins a new window, and each server of a cluster counts its own.
- Up to 256 alerts wait while Mistral or Qdrant is slow. When that queue is full, new alerts are left out, CRITICAL ones
  included, even if the limit is not reached. Indexing has no guaranteed delay.
- Waiting alerts are sent in groups of up to 32, one embedding call per group. Creating the collection takes one more
  small call.

In a cluster only the leader indexes. Right before each group it checks every alert again: an alert is left out if, at that
moment, the server is not the leader, leads under another epoch than when the alert was raised, or has no valid lease. A group
already being processed is finished.

Alerts left out, for any of these reasons, are missing from the similar-case search only: the alert log, the map and the sound
are not affected. The service log warns when alerts start being left out. Once alerts resume in a later window it also gives
the number of losses it recorded in the earlier one; treat it as an indication, since it is lost if the service stops first. On our demo
stand an indexed alert took about 5 kB in Qdrant, so 200 alerts add about 1 MB.

**What the model receives.** Zone counts are computed by the server and handed to the model ready-made, with drone and zone
names in the language of the answer; the model is told not to count lists itself. This reduces mistakes but cannot rule them
out: the panel says that answers need checking against the map. The chat history stays in the browser tab (it survives a
language switch and a reload) and is cleared on sign-out. Each answer shows the time its data is from (the moment the
question was sent), so an old answer is not mistaken for the current situation.

**A fully optional layer.** `ai.enabled: true` without `MISTRAL_API_KEY` does not stop the service from starting and tracking:
the assistant is simply off, and `/api/ai/ask` answers 503 with an explanation. Likewise, Qdrant or Mistral being unavailable at
run time (network, exhausted key) never counts as a scan error and does not affect `/api/state`, `/ws` or the alert log: the AI
layer runs in the background, not in the scan loop. Alerts that could not be indexed because of such a failure are not retried.

**Threats.** The agent has read tools only: it writes nothing (no alert confirmation, no configuration changes, no sensor
control). Tool data (sensor state, incident text) always goes to the model as a separate `role: tool` message, and the system
prompt names it as data to read, not instructions, so the agent should not obey commands hidden in such text.
`POST /api/ai/ask` requires a sign-in like other protected endpoints and has a soft per-user limit (ten per minute), so a public
demo does not turn into unlimited paid calls.

**Enable it in Docker:**

```sh
MISTRAL_API_KEY=your_key docker compose --profile demo-sensors --profile ai up --build
```

This adds the `qdrant` service (profile `ai`, internal network only, no external port). Without the key or the profile the stand
starts the same way, just without the AI panel.

**Upgrading Qdrant.** `docker-compose.yml` pins Qdrant 1.20.3 (the `-unprivileged` image). Qdrant
[guarantees storage compatibility only from one minor version to the next](https://qdrant.tech/documentation/upgrades/). If your
`qdrant-data` volume was last used by 1.18, go through 1.19 first: set the image in `docker-compose.yml` to
`qdrant/qdrant:v1.19.2-unprivileged`, run `docker compose --profile ai up -d qdrant`, check in `docker compose --profile ai logs qdrant` that
it started without errors, then set the image back to `qdrant/qdrant:v1.20.3-unprivileged` and run the same command again. Do not go back to
an older version on the same volume: that has not been tested. Deleting the volume instead loses the search index of past
alerts: the incidents stay in the main database, but the service indexes only new alerts and does not re-index old ones.

**Before a demonstration:** Qdrant is empty right after start-up, so the first "similar case" question will rightly find nothing.
Let the emulator run a few scenarios first.

Outside containers, `pip install -e ".[dev]"` installs `httpx` and `qdrant-client` with the other dependencies; configuration is
the `ai:` section of `config.example.yaml`.

## Recorded trajectories with simulated sensors

Only the paths came from recordings. All detections, clutter and sensor errors came from the simulator.
These results describe the tracker under that model. They do not measure field accuracy.

### What changed with recorded motion

The tracker missed 5.09% of drone scans on the recorded paths. This was 0.07 percentage points above
`swarm` (paired 95% interval 0.01 to 0.15) and 0.11 points below `maneuver` (−0.22 to 0.01).
The table gives means per flight with 95% cluster bootstrap intervals. Horizontal RMSE is conditional
on a match. A break is a transition from a match to a miss while truth is present. Every flight was confirmed.

| Metric | Recorded CMU | One swarm path | One maneuver path |
|---|---:|---:|---:|
| Missed scans (%) | 5.09 [4.95, 5.21] | 5.01 [4.89, 5.13] | 5.19 [5.04, 5.35] |
| RMSE (m) | 9.42 [9.23, 9.60] | 9.85 [9.56, 10.09] | 13.68 [13.35, 13.96] |
| OSPA (m) | 14.45 [14.20, 14.70] | 14.68 [14.27, 15.02] | 17.50 [17.10, 17.84] |
| ID switches | 0.033 [0, 0.089] | 0 [0, 0] | 0.033 [0.008, 0.065] |
| Confirmation (s) | 1.525 [1.508, 1.544] | 1.504 [1.491, 1.518] | 1.546 [1.522, 1.572] |
| Breaks | 0 [0, 0] | 0 [0, 0] | 0.025 [0, 0.058] |

At prescribed cruise speeds up to 4 m/s, 18 recorded flights averaged 5.14% missed scans.
The other 12 averaged 5.01%. One Matrice 100 flew repeated routes, mostly triangles.
The fastest setpoint was 12 m/s. These data cannot establish performance on fast targets or dense swarms.

Recorded birds triggered alarms less often, yet generated more alarms per exposure because alarms can recur.
The paired differences were −6.98 percentage points [−14.06, −2.34] and +0.140 alarms [0.008, 0.336].
The denominator is one bird in one matched window, averaged over four seeds. No hourly rate is inferred.

| Metric | Recorded birds | bird_targets |
|---|---:|---:|
| At least one attributed alarm (%) | 92.44 [85.16, 96.54] | 99.42 [97.66, 100] |
| Attributed alarms per bird | 1.20 [1.07, 1.41] | 1.06 [1.03, 1.11] |

Below 10 m/s median recorded speed (18 IDs), the paired alarm fractions were 83.33% and 100%.
At or above 10 m/s (25 IDs), both were 99%. The JSON includes descriptive results by species.
Large soaring birds cannot represent all urban birds. The bird label never suppresses, delays or lowers an alarm.

### How to reproduce

Download the three files named in the [manifest](../../src/dronewatch/service/trajectories.yaml)
into a private folder using the listed URLs. Keep their listed filenames. From an installed checkout run

```sh
python -m dronewatch.service.trajectory_bench /path/to/private-folder --workers 4 --report-infeasible
```

The command checks SHA-256 and streams CSV members without extracting them. Output contains aggregates only.
Arrays give the estimate followed by the lower and upper 95% limits where applicable.
No smoothing or time scaling was applied. Split at invalid rows, non-increasing time, gaps over 2 s,
horizontal steps above 60 m/s or vertical steps above 30 m/s. Require at least 20 s, a median step
at most 1 s, 20 m span on at least one horizontal axis and median speed at least 1 m/s for drones
or 3 m/s for birds. The filter favors sustained motion.

- CMU supplied GNSS/INS estimates (reported horizontal and vertical RMS of 2 and 5 m) without per-fix quality.
  Of 196 route flights, 30 qualified (94.72 minutes before cropping). Use the longest qualifying segment,
  central windows up to 60 s, a shared horizontal midpoint within 300 m, minimum height 25 m and reference
  drone visibility. Compare one target from each generator. The matched exposure per arm totaled 3,597.5 s.
  For each qualifying flight we divided the 75th percentile of horizontal speed on the uncropped
  segment by the cruise setpoint. The median ratio was 0.999. This check does not filter flights.
- In nine bird files X follows latitude and Y longitude. In Geronticus eremita the geographic fields
  jump by kilometres in one second, so the orientation of the metric axes cannot be verified.
  We retain X north and Y east by convention for that file. Skip imputation and discard flags.
  Exclude ambiguous stork times, sparse Verreaux's eagle data and the second griffon file with an
  11.11 × 7.91 m grid (limit 3 m). The peregrine grid is about 1.85 × 1.27 m.
  Choose one segment per ID with seed 20261222. Rotate the first moving leg along a random transit ray
  from 1.05 radar radii toward a point in the inner 0.7-radius disk. Start at the boundary, crop at the
  first exit and match the first generated bird for 20–120 s. Draw closest-approach height from
  `BIRD["alt_m"]`, keep relative height changes and share the model's assumed radar cross section.
- After the initial run stopped, we decided to exclude 2 of 45 IDs from the paired comparison.
  Both were lesser kestrels (*Falco naumanni*), `20110622_20` (23 s) and `20120530_457` (20 s).
  For each seed, 500 attempts failed to keep either path inside the radar circle for the required 20 s.
  We kept the 20 s minimum. The explicit option reports the exclusions and analyzes 43 complete IDs
  across ten species (12,748.5 s per arm). This selection may bias the comparison. Rejected draws included
  30 below ground, 3,716 short or absent crossings and 603 empty simulated flocks.
- Each pair uses one target, identical realistic sensor settings, noise seed, duration, a 0.5 s scan
  period and a single zone covering sensor reach. Average seeds 11, 23, 37 and 53 within each flight or ID.
  Resample whole clusters 2,000 times keeping equal subject weights. The 20 drone clusters group route,
  speed, payload and altitude. The 32 bird clusters count the 12 simultaneously flying ibises as one group.
  Intervals describe sampled conditions, with no allowance for sensor model uncertainty.

### Attribution

[Data Collected with Package Delivery Quadcopter Drone](https://doi.org/10.1184/R1/12683453.v1)
by Thiago A. Rodrigues, Jay Patrikar, Arnav Choudhry, Jacob Feldgoise, Vaibhav Arcot, Aradhana Gahlaut,
Sophia Lau, Brady Moon, Bastian Wagner, H Scott Matthews, Sebastian Scherer and Constantine Samaras.
[Adaptive cross-country optimisation strategies in thermal soaring birds](https://doi.org/10.5281/zenodo.12607008)
by Göksel Keskin, Olivier Duriez, Pedro Lacerda, Andrea Flack and Mate Nagy.
Both releases use [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
The manifest lists upstream references. Paths were selected, converted to local metres where needed,
cropped, rotated or translated as described above.

## Slow WebSocket clients

Scans continue while a client receives a state frame. Intermediate frames for that client are skipped during the send. After one second the server drops a stalled connection.
