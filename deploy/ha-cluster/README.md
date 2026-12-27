# Drone Watch cluster: two data nodes and a witness

*[Version française](README.fr.md)*

Automatic failover without split-brain on **two VPS (A, B) plus a third tiny witness machine (W)**, all self-hosted: PostgreSQL
under Patroni, etcd, Redis with Sentinel, an MQTT broker on each node and a copy of the service on each node. A two-machine
cluster cannot fail over automatically and safely: Patroni (etcd) and Sentinel decide by majority vote, so there are three of them. The witness holds no data, only two
service processes.

```
 VPS-A (node-a)             VPS-B (node-b)             W (witness)
 service + mosquitto        service + mosquitto
 Patroni + PostgreSQL <---> Patroni + PostgreSQL        (no data)
 Redis  <----------------> Redis
 etcd   <----------------> etcd   <----------------->  etcd
 Sentinel <--------------> Sentinel <--------------->  Sentinel
```

## What listens where
- **WireGuard address (`NODE_IP`)**: etcd 2379/2380, PostgreSQL 5432, Patroni 8008, Redis 6379, Sentinel 26379. Not visible from
  outside.
- **Public address (`PUBLIC_BIND`)**: the MQTT broker 8883 (sensors) and the service HTTPS 8000 (dashboard). Nothing else.
- Ports are published only through a mandatory variable (`${NODE_IP:?...}`): without it compose refuses to start instead of
  opening the port to everyone.
- TLS everywhere: etcd with mutual certificate authentication, PostgreSQL only `hostssl` with `scram-sha-256`, Redis/Sentinel only
  TLS plus a password, the Patroni REST API requires a client certificate. Nothing works without TLS.

## Deployment (once)
1. **WireGuard** between the three machines (mesh): each has an address in a private subnet, for example A `10.10.0.1`,
   B `10.10.0.2`, W `10.10.0.3`; in each peer's `AllowedIPs` put only the addresses of the other two. Firewall: the WireGuard port
   (UDP) and the public 8883, 8000 open to the outside, everything else only from the `wg0` interface. Example `[Interface]` of
   node A: `Address = 10.10.0.1/24`, `ListenPort = 51820`, `PrivateKey = ...`; `[Peer]` for B and W: `PublicKey`,
   `Endpoint = <public address>:51820`, `AllowedIPs = 10.10.0.2/32` (and `.3/32` respectively), `PersistentKeepalive = 25`.
2. **Certificates** (on a trusted machine): `A_IP=10.10.0.1 B_IP=10.10.0.2 W_IP=10.10.0.3 A_PUBLIC_SAN=DNS:a.example.org
   B_PUBLIC_SAN=DNS:b.example.org sh gen-certs.sh`. This produces `certs/ca/ca.key` (keep it **offline**), `certs/node-a`,
   `certs/node-b`, `certs/witness`. Copy to each machine only its own directory, as `./certs` (next to the compose file); keys
   `0600`. On the data nodes the service runs as uid 10001, not root, so give it its key: `sudo chown 10001:10001
   certs/http.key` (a cluster set up before this change needs this once before the update).
3. **Variables**: `cp env.example .env`, `chmod 600 .env`, fill it in. Generate the passwords (`openssl rand -hex 24`), the same
   on all machines; `NODE_NAME`/`NODE_IP`/`MQTT_USER` differ (see the comments in `env.example`); on node-b
   `REDIS_REPLICAOF=<A_IP>`.
4. **Broker** (on each node): `cp mosquitto/acl.example mosquitto/acl`; put the sensor and service logins in `mosquitto/passwd`
   (`dronewatch-keygen --mosquitto NAME PASSWORD`). Each service copy has its own login: `dronewatch-service` on node-a,
   `dronewatch-service-2` on node-b (the broker uses the login as client_id, so a shared login would let one copy knock the other
   off).
5. **Service config**: `config.cluster.yaml` is `deploy/config.yaml` plus the `storage`, `ha` and `redis` blocks. Replace the
   `10.10.0.x` addresses, the demo dashboard user and the sensor keys with your own (`dronewatch-keygen`).

## Start order
```sh
# 1. witness (W):
docker compose -f docker-compose.witness.yml --env-file .env up -d
# 2. node A, then node B (the etcd cluster forms once a majority is up):
docker compose -f docker-compose.node.yml --env-file .env up -d --build etcd postgres redis sentinel
# 3. check the cluster: one PostgreSQL leader, a Redis master and three Sentinels
docker compose -f docker-compose.node.yml exec postgres /opt/patroni/bin/patronictl -c /tmp/patroni.yml list
docker compose -f docker-compose.node.yml exec sentinel redis-cli --tls --cacert /certs/ca.crt -p 26379 -a "$REDIS_PASSWORD" sentinel master dw
```
On the first node Patroni creates the roles `dw_owner` (schema owner, DDL) and `dw_app` (the service's working role) and the
`dronewatch` database.

## Schema and data
As **`dw_owner`** (not `dw_app`: it has no DDL rights), from any machine that can reach PostgreSQL:
```sh
export DRONEWATCH_PG_PASSWORD="$DW_OWNER_PASSWORD"
DSN='postgresql://dw_owner@10.10.0.1:5432,10.10.0.2:5432/dronewatch?sslmode=verify-full&target_session_attrs=read-write'
dronewatch-db-migrate --dsn "$DSN" --init                       # empty schema (new deployment)
dronewatch-db-migrate --dsn "$DSN" --from incidents.db          # or move an existing journal from SQLite (instead of --init)
psql "$DSN" -f postgres-roles.sql                                # dw_app rights: append to the audit log, no UPDATE/DELETE
# (set the dw_app password if the roles were not created by Patroni: ALTER ROLE dw_app PASSWORD '...';)
```
Then on both nodes: `docker compose -f docker-compose.node.yml --env-file .env up -d --build service`. One copy becomes the leader
(lease and epoch in PostgreSQL), the other the standby. Check: `/readyz` (leader 200, standby 503), `/api/health` (`ha`,
`storage.ok`), `dronewatch-audit --verify --dsn "$DSN"`. The load balancer or DNS must follow `/readyz`.

## Sensors
A sensor publishes every measurement **to both brokers** (A and B). Then the death of a node together with its broker does not
leave the system without incoming events, and the standby sees the stream directly. Duplicates are safe (the engine handles them
without extra tracks or alerts).

## Worth knowing
- **Replication is not a backup.** A deleted record also disappears on the replica. Set up separate backups: see "Backups".
- **Synchronous replication without `strict`** (`synchronous_mode: true`, `synchronous_mode_strict: false`): when the replica
  dies the master keeps writing, but if it then dies too, the last few records may be lost. `strict: true` would refuse writes
  without a replica (alerts would stay on screen but not reach the journal). Changed in `patroni/patroni.yml.tmpl`.
- **PostgreSQL failover takes about 20 s** (`ttl: 20`); losing the synchronous replica stops writes for about another 10-25 s,
  until Patroni removes it; Redis about 5-15 s. Redis unavailable: dashboard login returns 503 (fail-closed), alert recording is
  not affected. PostgreSQL unavailable: scanning continues, alerts stay on screen and are written once the database is back.
- **While the synchronous replica is gone**, scanning, the dashboard and `/readyz` keep answering, and the leader does not change:
  the lease renewal does not wait for the replica (`synchronous_commit = local` for that one statement; taking the lease stays
  synchronous, and the epoch in `ha_epoch` is what fences an old leader). An alert raised in that time is on screen at once with
  id 0 and is written when the database answers; if the process is killed meanwhile, the alerts still waiting are lost.
- **Losing the witness**: the 2 of 3 quorum remains and everything works; losing one more node leaves the system without failover
  (as it should).
- **`ca.key` offline**: it is only needed to issue a certificate for a new node. Reissuing certificates = new files in `./certs`
  and a restart.
- Passwords may only use `A-Za-z0-9_.-` (they go into configs unquoted; the entrypoint refuses other characters).
- `CHANGE_ME` from `env.example` is public: the containers and the service refuse to start with it. If a running cluster was set up
  with it, change the passwords before the update: `ALTER ROLE ... PASSWORD` for each PostgreSQL role and `mosquitto/passwd` for the
  broker. Redis and Sentinel keep the password in `/data/redis.conf` and `/data/sentinel.conf`, written only once, and Redis adds a
  hash of it (`user default`) that stays valid if you only edit `requirepass`. So set the new password in every `.env`, stop **all**
  Redis and Sentinel containers, delete both files on every machine and start them again: the files are rebuilt with the first
  master from the configuration. Redis holds only sessions and login limits, so everyone signs in again.

## Backups

A separate machine **outside the cluster** (not A, not B and not the witness) runs `pg_dump` against the current master once a
day. A backup only counts if: it could be **restored** into a throwaway PostgreSQL inside the container; the audit log chain is
intact; the audit log and incident tables **continue** the previous backup. It is then encrypted with `age` and stored. The
unencrypted dump and the restored data live only in memory (tmpfs). The dump is treated as **untrusted**: the trial restore and
the verification log in as a throwaway role with no privileges, so code planted in the database by a compromised cluster gets no
rights on the backup machine.

**What this does not do.** The dumps are scheduled snapshots: after a disaster everything written since the last one is lost
(typically up to a day; for more often: `BACKUP_INTERVAL_S`), unless the continuous WAL archive below is enabled. On their own, the backups sit on that same backup
machine, and a failure is visible only in the healthcheck and the log: see "Second copy and notifications" below.

### Setup
1. **Key** on a trusted machine (NOT on the backup machine): `age-keygen -o dw-backup.key`. Keep the key file **offline**, in two
   places: without it the backups cannot be restored. The public key (`age1...`, `age-keygen -y dw-backup.key`) goes to the backup
   machine.
2. **Role password** `DW_BACKUP_PASSWORD` in `.env` of nodes A and B **before the cluster is first started**: Patroni then creates
   the `dw_backup` role (read-only). For an already deployed cluster, on the leader as `postgres`:
   ```sql
   CREATE ROLE dw_backup LOGIN PASSWORD '...';
   GRANT pg_read_all_data TO dw_backup;
   \c dronewatch
   GRANT CONNECT ON DATABASE dronewatch TO dw_backup;
   ```
   and add the rule `hostssl dronewatch dw_backup 0.0.0.0/0 scram-sha-256` to `pg_hba` of both nodes (`patronictl edit-config`,
   key `postgresql.pg_hba`, the full list of rules from `patroni/patroni.yml.tmpl`). Do not set
   `default_transaction_read_only` on this role: a connection with `target_session_attrs=read-write` would then reject it.
3. **Backup machine**: add it as a WireGuard peer (A and B have it in `AllowedIPs`; it only needs port 5432 of the nodes). Copy
   the repository and `certs/ca/ca.crt` (the certificate only, **not** `ca.key`) as `backup/ca.crt`. In `backup/.env`
   (`chmod 600`): `A_IP`, `B_IP`, `DW_BACKUP_PASSWORD`, `BACKUP_RECIPIENT`; optionally `BACKUP_INTERVAL_S` (86400),
   `BACKUP_KEEP` (14), `BACKUP_MAX_AGE_H` (26; keep it a little longer than the interval), `BACKUP_TMPFS_SIZE` (1g; must hold
   about 2 database sizes + 50 MB).
4. Start from `deploy/ha-cluster/backup`: `docker compose -f docker-compose.backup.yml --env-file .env up -d --build`.
   The first backup is made immediately. Check: `docker compose -f docker-compose.backup.yml logs backup` has an `OK: ...` line.

### Continuous WAL archive and point-in-time restore (optional)
The backup machine also streams the PostgreSQL write-ahead log (WAL) from the leader and takes a physical base backup in the
same cycle as the dump. With both, the database can be rebuilt **as it was at a chosen moment**. A WAL segment is closed at
least once a minute (`archive_timeout`), so a disaster loses about the last minute. Segments are compressed and encrypted with
the same `age` key. A base backup only counts if it starts in a throwaway server, passes the same table and audit log checks as
a dump, and the WAL it needs is already in the archive.

**Second copy of `wal/` and `base/`.** Off by default: the second machine takes the dumps only, and if the backup machine is
lost, point-in-time restore is lost with it. Set `PULL_PITR=1` on the second machine (see "Second copy and notifications")
to pull `wal/` and `base/` too. Verified on `sim` (`sh scripts/ha_pitr_drill.sh`, which also pulls the archive into a
fresh volume and restores from it, across the timeline switch) and in the pull rehearsal (`sh scripts/offsite_backup_drill.sh`),
not on real servers.

**Cluster side.** A new cluster gets everything from the templates if `.env` of nodes A and B has `DW_WALRECV_PASSWORD` and
`BACKUP_IP` (the WireGuard address of the backup machine) **before the first start**. For an already deployed cluster:
1. On the leader as `postgres`: `CREATE ROLE dw_walrecv LOGIN REPLICATION PASSWORD '...';`
2. `patronictl edit-config`:
   - `slots.dw_wal.type: physical`;
   - `postgresql.parameters.archive_timeout: 60` and `postgresql.parameters.max_slot_wal_keep_size: 10240` (MB);
   - in `postgresql.pg_hba` (the full list of rules) add `hostssl replication dw_walrecv <BACKUP_IP>/32 scram-sha-256`.
3. `patronictl list`: if a node shows a pending restart, restart it with `patronictl restart`.

**Backup machine.** Add to `backup/.env`: `DW_WALRECV_PASSWORD`, `BACKUP_WAL=1`, `COMPOSE_PROFILES=wal`, then run
`docker compose -f docker-compose.backup.yml --env-file .env up -d --build`. Make `BACKUP_TMPFS_SIZE` hold about twice the
whole PostgreSQL data directory. First base backup by hand: `docker compose -f docker-compose.backup.yml run --rm backup base`.

**Monitoring.** The `walreceiver` container is unhealthy when the newest segment is older than 5 minutes (`WAL_MAX_AGE_S`),
the segment sequence has a hole, or a file is damaged. The `backup` container also checks that the newest base backup is fresh
(`BACKUP_MAX_AGE_H`) and good. After a hole, take a new base backup: moments after the hole cannot be reached from older ones.
Once a good base backup starts past the hole, the check passes again and only warns about it. After failovers the check
follows the recovery path through every timeline, so segments the old leader wrote past a switch do not hide a hole (unless the
latest switch was archived by an older version). A base backup taken from an old leader after the switch cannot reach the new
timeline: the check fails and asks for a new base backup from the current leader. For base backups made by an older version the exact end is unknown, so one
that ended in the very segment of the switch may pass unnoticed. With `BACKUP_WAL=1` the heartbeat is
sent only when both the dump and the base backup of one scheduled cycle succeed.

**What a restart can lose.** The cluster considers a segment delivered as soon as the receiver has it, before it is encrypted to
disk. On a normal stop the receiver encrypts what is left first, and if encrypting fails (full disk) it stops receiving and waits.
A power cut or a forced kill of the backup machine can still lose the last few seconds: the check then reports a hole.

**Another cluster in the same folder.** If the cluster was initialised again, the segment names repeat. The receiver keeps the new
data in memory and reports it instead of overwriting or dropping it: move the old `wal/` and `base/` aside. The same applies when
you turn WAL archiving off: remove those two folders, or the check keeps watching them.

**Disk.** A dead backup machine makes the nodes keep at most `WAL_SLOT_KEEP_MB` (10 GB) of WAL; beyond that the slot is
invalidated and the archive gets a hole. On the backup machine the WAL is kept from the oldest of the `BACKUP_KEEP` base backups
onward: watch the free space during the first days. A base backup killed halfway (power cut, forced stop) leaves its encrypted file
behind; a later base backup removes it once nothing has been written to it for 12 hours.

**Restore to a moment** (on a machine with the private key, with PostgreSQL 16, `age`, `gzip` and `dronewatch`; the `dw-backup:16`
image has all but the key):
1. Copy the two folders from the backup machine:
   `docker compose -f docker-compose.backup.yml cp backup:/backups/wal ./pitr/wal` and the same for `base`.
2. `dronewatch-backup pitr-restore --out ./pitr --target-time 2026-12-06T16:30:00Z --key-file dw-backup.key --into ./restored`
   (a time with a time zone; paths without spaces).
3. Run the start command it prints. The server listens only on a local socket. If its log says
   `recovery ended before configured recovery target was reached`, nothing was committed after that moment in the archive:
   choose an earlier one.
4. Check the data, then `pg_dump -Fc` the `dronewatch` database from that socket and load it into the cluster with the steps
   of "Restore" below (from step 2). Delete the restored directory and the dump: they are not encrypted.

### Monitoring
The container is **unhealthy** = there is no fresh good backup (stale, suspicious, or the file is damaged). The same by hand:
`docker compose -f docker-compose.backup.yml exec backup dronewatch-backup check --out /backups`.

### "Suspicious backup" alarm
If the log shows `ЗБІЙ КОПІЇ: ... журнал ...` (the program's messages are in Ukrainian; this one means "backup failure: ...
journal ..."), then records have disappeared, been rewritten, or the chain is broken. **Treat it as possible tampering** until
proven otherwise. Such a state is saved as `*-suspect.dump.age`, old good backups are not deleted, and later backups are also
compared with the last good one, so the alarm does not clear by itself. Only once the cause is understood and legitimate (for
example, the database was restored from an older backup):
`docker compose -f docker-compose.backup.yml run --rm backup once --accept-history-change`. A broken chain is not accepted this
way. Suspicious backups are not removed automatically: if the alarm lasts long, watch the disk space.

### Second copy and notifications
A second machine, ideally at another site, pulls the encrypted copies. What it protects against and its limits:
[Operations](../../docs/en/operations.md#second-copy-on-another-machine). Rehearsed with `sh scripts/offsite_backup_drill.sh`,
not on real servers.

1. **On the second machine**, make a key pair for pulling only, outside the repository:
   `install -d -m 700 /etc/dronewatch`, then
   `ssh-keygen -t ed25519 -N '' -f /etc/dronewatch/pull_key`, then `chown 999 /etc/dronewatch/pull_key` and
   `chmod 600 /etc/dronewatch/pull_key` (the container runs as uid 999).
2. **On the backup machine**, add to `backup/.env`: `PULL_PUBLIC_KEY` (the line from `pull_key.pub`), `EXPORT_BIND` (the
   address the second machine reaches, for example the WireGuard one), optionally `EXPORT_PORT` (2222). Start with both files,
   and use both in later commands too:
   `docker compose -f docker-compose.backup.yml -f docker-compose.export.yml --env-file .env up -d --build`.
   Only the second machine should reach that port. Ports published by Docker bypass ordinary host firewall rules
   (`ufw`, the `INPUT` chain): bind `EXPORT_BIND` to a private WireGuard address that only the second machine is a peer
   of, or filter in the `DOCKER-USER` chain.
3. **Host key.** On the backup machine:
   `docker compose -f docker-compose.backup.yml -f docker-compose.export.yml --env-file .env exec export cat /hostkeys/known_hosts.line`.
   Carry that line to a file on the second machine and replace `[АДРЕСА]:ПОРТ` ("address:port") with `[10.10.0.4]:2222`
   (your values; for port 22 write the address alone). Do not take the key with an unverified `ssh-keyscan`.
4. **On the second machine**, in `deploy/ha-cluster/backup/.env`: `PULL_SOURCE` (`dwexport@10.10.0.4:`), `PULL_SSH_KEY`,
   `PULL_KNOWN_HOSTS` (the two file paths); optionally `PULL_SSH_PORT` (2222, same as `EXPORT_PORT`), `PULL_INTERVAL_S`
   (3600), `PULL_KEEP_DAYS` (30), `PULL_MAX_AGE_H` (26), `PULL_PITR` (0; set 1 to also pull `wal/` and `base/`) and
   `PULL_PITR_KEEP_DAYS` (14; not less than the backup machine keeps). Then:
   `docker compose -f docker-compose.pull.yml --env-file .env up -d --build`. The log shows an `OK:` line.

**Notifications**, all optional, `http(s)` URLs in `.env`: on the backup machine `BACKUP_NOTIFY_URL` and
`BACKUP_HEARTBEAT_URL`, on the second one `PULL_NOTIFY_URL` and `PULL_HEARTBEAT_URL`. The first of each pair receives a POST
with `{"text": "..."}` on every failed attempt, the second a GET after every success. Treat them as secrets.

**Restoring from the second copy:** `docker compose -f docker-compose.pull.yml --env-file .env cp pull:/backups/NAME .`, then continue with step 1 below.
After a break-in, choose the copy by `received` in its `.json` (the second machine's own clock). The file name and
`created` come from the backup machine: an attacker can send new data, encrypted to your public key, under an old date. A copy removed there for age is listed in `/backups/pruned.txt` and is not fetched again.

### Restore
Verified by a rehearsal on `sim` (`sh scripts/ha_backup_drill.sh`), not verified on real servers.
1. Take the `*.dump.age` you need (`docker compose ... cp backup:/backups/NAME .`) and on the machine with the private key:
   `age -d -i dw-backup.key -o copy.dump NAME.dump.age`. `copy.dump` is not encrypted: delete it after the restore.
2. Stop `service` on both nodes.
3. On the PostgreSQL leader node (`patronictl list`); the old database is **not deleted**, it is renamed.
   **Do not restore the dump as `postgres`** (and `--role` does not help: code inside the dump can give itself the rights back). If
   the reason for restoring is a break-in, the backup may contain someone else's code: under the superuser it would get the server.
   So as `postgres` we only prepare an empty database, and load the dump and the rights **logged in** as `dw_owner`:
   ```sh
   set -a; . ./.env; set +a
   dc() { docker compose -f docker-compose.node.yml --env-file .env "$@"; }
   OWNER_CONN="host=$NODE_IP dbname=dronewatch user=dw_owner sslmode=verify-full sslrootcert=/tmp/tls/ca.crt"
   dc exec -T postgres psql -U postgres -h /var/run/postgresql -d postgres -v old=dronewatch_old < backup/restore-prepare.sql
   dc cp copy.dump postgres:/tmp/copy.dump
   dc exec -T -e PGPASSWORD="$DW_OWNER_PASSWORD" postgres pg_restore --exit-on-error --no-owner --no-privileges -d "$OWNER_CONN" /tmp/copy.dump
   dc exec -T -e PGPASSWORD="$DW_OWNER_PASSWORD" postgres psql "$OWNER_CONN" -v ON_ERROR_STOP=1 < postgres-roles.sql
   dc exec -T -u 0 postgres rm /tmp/copy.dump
   ```
   After a break-in, a backup taken from an already compromised database may contain foreign triggers or functions: take a backup
   older than the break-in and review its contents (`pg_restore -l copy.dump`): it should contain only the application tables and
   the `audit_log_immutable` function.
4. Start `service` on both nodes. Check `/readyz`, dashboard login and `dronewatch-audit --verify --dsn "$DSN"`.
5. If the restored backup is **older** than the latest one on the backup machine, the next backup raises the alarm (as it should):
   run it once with `--accept-history-change`. Remove the old database `dronewatch_old` once you are sure it is not needed.

**Every few months** restore a fresh backup with your offline key on a separate test setup. The daily trial restore proves that
the dump is intact, not that your private key is where you think and opens the files.

## Single-machine rehearsal (sim)
`sim/` brings up all three "machines" on one host in the `10.77.0.0/24` network (each is a container that holds a network
namespace, and its processes live in that namespace, so they see one address, as on a real VPS). The configs are the same as in a
real deployment. Secrets (database and Redis passwords, sensor keys, the dashboard user, broker logins) are generated randomly on
first start into `sim/.env` and `sim/*`; there are no public demo secrets here: cluster mode would refuse them.

```sh
sh deploy/ha-cluster/sim/sim.sh up       # certificates, secrets, cluster, schema, services (the first run builds the images)
sh deploy/ha-cluster/sim/sim.sh status   # PostgreSQL leader, Redis master, service copy roles (https://127.0.0.1:8101 and :8102)
sh scripts/ha_failover_drill.sh kill-leader | kill-pg-master | kill-redis-master | isolate-node-a | kill-witness
sh scripts/ha_backup_drill.sh            # backup + restoring the cluster from it
sh deploy/ha-cluster/sim/sim.sh down
```
The drill script measures the seconds until the FULL write path is back (a successful admin login writes an audit log row to
PostgreSQL), checks that both copies are never leaders at the same time, and at the end verifies the audit log chain in PostgreSQL
and the absence of duplicate alerts. Recovery limit: `lease_ttl_s * 4 + 30` = 54 s. Exit code 0 only on success.

Measured on the rehearsal setup (Docker Desktop, 2026-11-24; on real VPS it will be longer by the network latency), seconds until
writes are back: `kill-leader` 7, `kill-pg-master` 18, `kill-redis-master` 8, `isolate-node-a` 37 (the service leader is isolated
together with the node), `kill-witness` no interruption (40 s of running without the witness, same leader). All five exited with
code 0: no split-brain observed, the audit log chain in PostgreSQL intact, no duplicate alerts. About the "37": up to ~25 s of it
is not a service failure but synchronous replication: until Patroni removes the lost synchronous replica from
`synchronous_standby_names`, the master does not confirm writes.
