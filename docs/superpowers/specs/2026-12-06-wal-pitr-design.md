# Continuous WAL archive and point-in-time recovery (PITR)

## Intent
Today the cluster is backed up by encrypted `pg_dump` snapshots (once a day, plus a second copy on another machine). After a
disaster everything written since the last snapshot is lost, up to a day. A second need: go back to a chosen moment (for example
just before an operator's mistake). Goal: loss window of seconds, and restore to any time inside the retention period.

## Goals / non-goals / anti-goals
- Goals: continuous encrypted WAL archive; daily physical base backup; restore to a chosen time; every base backup is verified by
  a trial restore (same bar as the existing dump copies); freshness and gaps visible in the healthcheck and notifications.
- Non-goals: cloud storage; automatic restore; replacing the dump copies (they stay as a readable fallback); synchronous
  replication to the backup machine (it would stop writes while that machine is down).
- Anti-goals: a slow or dead backup machine must never stop writes or fill the node disks; no plaintext WAL or base backup at rest
  on the backup machine; no new inbound port on the nodes; no private key on the backup machine.

## Approaches
- A. `archive_command` on the nodes into a spool, pulled over SSH. New channel into the nodes; a stuck pull fills the node disk.
- B. **Chosen.** The backup machine streams WAL with `pg_receivewal` over the existing PostgreSQL port (WireGuard only), using a
  permanent physical slot, and encrypts completed segments with `age`. Base backups by `pg_basebackup` over the same connection.
- C. pgBackRest or WAL-G. Mature, but a large new dependency with its own repository format; encryption is passphrase-based, so
  the "public key only on the backup machine" property and our trial-restore checks would not carry over.

## Design (B)
1. **Cluster side.** New role `dw_walrecv` (LOGIN REPLICATION, own password in `.env`), rule `hostssl replication dw_walrecv
   ${BACKUP_IP}/32 scram-sha-256` in `pg_hba`. Patroni permanent physical slot `dw_wal` (kept on all nodes, so it survives a
   failover). `archive_timeout = 60` so a segment closes at least once a minute; `max_slot_wal_keep_size` (default 10 GB, env)
   bounds what a dead receiver can make the nodes keep. If it is exceeded the slot is dropped, the archive has a gap, the check
   fails, and the operator takes a new base backup.
2. **Backup machine.** New service `walreceiver`: `pg_receivewal` into tmpfs, a loop that encrypts every closed segment (and
   timeline `.history` files) to `/backups/wal/<timeline>/<segment>.age` with a sha256 manifest, atomically, then deletes the
   plaintext. The open (`.partial`) segment exists only in tmpfs. Multi-host connection to A and B with
   `target_session_attrs=read-write`, so the receiver follows the leader.
3. **Base backup.** The existing daily cycle also runs `pg_basebackup` (tar, WAL not included) to tmpfs, encrypts it to
   `/backups/base/<label>/`, and records start LSN, timeline and time. It counts only if a trial restore (base plus the archived
   WAL up to the end of the backup) in the one-off scratch server reaches consistency and passes the existing audit-chain and
   table checks.
4. **Restore.** `dronewatch-backup pitr-restore --base LABEL --target-time ISO --key-file F --into DIR`, run by whoever holds the
   private key (offline machine). It decrypts the base and the WAL, writes `recovery.signal` and recovery settings
   (`recovery_target_time`, `recovery_target_action = promote`), and prints the next steps. It never touches a running cluster.
5. **Monitoring.** `dronewatch-backup check` also fails when the newest segment is older than 5 minutes, when the segment
   sequence has a gap, or when the newest verified base backup is too old; the existing notify and heartbeat apply.
6. **Second copy and retention.** The existing `pull` also takes `wal/` and `base/` (already encrypted). Retention keeps every
   base backup of the last `BACKUP_KEEP` days and the WAL from the oldest kept base onward.
7. **Drill.** `scripts/ha_pitr_drill.sh` on the sim stand: write rows, base backup, write more, note a time T, write more, kill
   the cluster, restore to T on a fresh server, assert rows before T are present and rows after T are absent; also a leader
   failover while the receiver runs.

## Left to the builder (my calls, adjustable)
Segment size (16 MB default), file naming, the 5-minute threshold, how `pg_receivewal` resumes after a restart of the
backup machine (its input directory is tmpfs: prototype first), and whether `pg_receivewal` accepts the multi-host
`read-write` connection on a replication session; if not, a small leader lookup replaces it.

## Risks
Slot retention vs. disk on the nodes (bounded as above); a backup machine reboot loses at most the open segment, less than
a minute of data, but the live cluster is unaffected; the new role and `pg_hba` rule are the only new attack surface (WireGuard
address of the backup machine only, TLS, scram).

## Rollout
Existing clusters need the role, the `pg_hba` rule, the slot and two parameters via `patronictl edit-config`; the README gets the
exact steps and a way back. New clusters get everything from the templates.
