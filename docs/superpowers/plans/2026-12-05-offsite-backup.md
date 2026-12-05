# Second Copy of Backups and Failure Notifications Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A second machine pulls its own copy of the encrypted backups over SSH, and failures send a message.

**Architecture:** An optional export container on the backup machine serves the backup volume read-only through `rrsync -ro`. A pull container on the second machine fetches into a staging directory and accepts files under strict rules, treating the source as hostile. A small notification module is shared by `run` and `pull`.

**Tech Stack:** Python 3.12 standard library only, rsync, OpenSSH, Docker Compose.

**Spec:** [docs/superpowers/specs/2026-12-05-offsite-backup-design.md](../specs/2026-12-05-offsite-backup-design.md)

## Global Constraints

- No new Python dependencies.
- Code comments, program messages and CLI help are Ukrainian (repo convention). `README` and `docs/` outside `docs/superpowers` are English and French only. Commit and PR texts are English.
- URLs and passwords never appear in logs or notification messages.
- A failure to notify never changes the exit code of `run` or `pull`.
- Exit codes stay: 0 success, 1 failure, 2 configuration error.
- `docker-compose.backup.yml` keeps one service and publishes no port; export is a separate override file (this replaces the spec's "compose profile": a required variable would break users who do not export).
- Default retention on the second machine: 30 days since received; the two newest good copies are always kept.
- Work on branch `feat/offsite-backup`. Commit only after the user has allowed it.
- Checks: `python -m ruff check .`, `python -m mypy`, `python -m pytest -q` (never judge success through a pipe).

## Review Focus

- Source is empty on the first pull: failure, not silent success (Task 2).
- Source unreachable: failure and notification; nothing pruned (Task 3).
- Crash between moving the data file and writing its manifest: the next pull repairs it (Task 2).
- Clock on the second machine jumps far ahead: two good copies still survive (Task 2).
- Webhook down, slow or with a token in its URL: exit code unchanged, token never printed (Task 1).

---

### Task 1: Notifications

**Files:**
- Create: `src/dronewatch/service/notify.py`, `tests/test_notify.py`
- Modify: `src/dronewatch/service/backup.py` (`main`)

**Interfaces:**
- Produces: `notify.failed(command: str, code: int) -> None`, `notify.succeeded() -> None`. They read `DRONEWATCH_NOTIFY_URL` and `DRONEWATCH_HEARTBEAT_URL`; unset means do nothing.

- [ ] **Step 1: Write the failing tests** against a local `http.server` thread:
  - `test_failure_posts_json_text`: body is exactly `{"text": "Drone Watch backup: run FAILED (exit 1). See the log."}`, `Content-Type: application/json`.
  - `test_success_requests_the_heartbeat`: one GET, no POST.
  - `test_unset_urls_do_nothing`.
  - `test_unreachable_webhook_is_logged_without_the_url`: URL `http://127.0.0.1:1/hook/SECRETTOKEN`; no exception; stderr non-empty and has no `SECRETTOKEN`.
  - `test_non_http_scheme_is_refused`: `file:///etc/passwd` is not opened; a warning is printed.
  - `test_main_reports_the_result_and_keeps_the_exit_code`: monkeypatch `backup.run_backup` to raise `BackupError` (result 1, `failed("run", 1)` called), to return a manifest (0, `succeeded()`), and to raise `RuntimeError` (`failed("run", 1)` called, exception propagates). A bad `--dsn` gives `failed("run", 2)`.
  - `check` calls neither function (a healthcheck every 5 minutes must not send).
- [ ] **Step 2:** `python -m pytest tests/test_notify.py -q` → fails on import.
- [ ] **Step 3:** Implement with `urllib.request`, timeout 10 s, catching all `Exception` inside `notify`, printing only the exception type name. Wire into `main` for `run`.
- [ ] **Step 4:** `python -m pytest tests/test_notify.py tests/test_backup.py -q` → passes (database tests skip without PostgreSQL).
- [ ] **Step 5:** Commit `feat: notify on backup failure and send a success heartbeat`.

### Task 2: Acceptance and retention rules

**Files:**
- Create: `src/dronewatch/service/offsite.py`, `tests/test_offsite.py`

**Interfaces:**
- Consumes: `backup.BackupError`, `backup.read_manifests`, `backup.sha256_of`, `backup.Manifest`.
- Produces:
  - `pull(fetch: Callable[[Path], None], out: Path, *, keep_days: float = 30, max_age_hours: float = 26, max_size: int = 10 * 2**30, now: float | None = None) -> list[str]` (names newly accepted). `fetch` fills the given empty staging directory (`out / ".staging"`, removed afterwards).
  - `check_pulled(out: Path, max_age_hours: float, now: float | None = None) -> Manifest`.

Rules:
- A manifest is `dronewatch-\d{8}T\d{6,12}Z(-suspect)?\.dump\.age` + `.json`. Its `file` equals its own name without `.json`; `suspect` agrees with the name; `created` is a finite number; `size` and `sha256` match the data file; `size <= max_size`. Other files and non-regular files are ignored.
- The data file may be in staging, or already in `out` without a manifest (crash, or skipped by the transfer): then it is verified there and adopted. A data file without a manifest is ignored.
- The local manifest is the source one with `received` set to the local `now` (a `received` sent by the source is discarded). Data is moved first, then the manifest is written via a temporary file.
- A name already held with a different `sha256` is never overwritten and is a problem.
- A bad entry does not stop the others. After processing: prune, then `check_pulled`, then raise `BackupError` listing all problems, if any.
- Prune: delete good copies with `received < now - keep_days * 86400`, except the two newest by `(received, created)`; suspect ones are never deleted. If `fetch` raises, nothing is pruned.
- `check_pulled`: fails if there are no copies; if the copy with the greatest `(received, created)` is suspect; if the newest good one was received more than `max_age_hours` ago; or if its file is missing or its hash differs.

- [ ] **Step 1: Write the failing tests** with a fake `fetch` copying from a `source` directory:
  - `test_a_good_copy_is_accepted_with_a_local_received_time` (source sends `received: 9e12`; stored value equals `now`).
  - `test_an_empty_source_on_the_first_pull_fails` (`match="немає"`).
  - parametrized `test_a_hostile_manifest_is_rejected`: `file` = `../x`, `file` naming another copy, wrong `sha256`, wrong `size`, `created` = `"nan"`, suspect flag disagreeing with the name, over `max_size`, invalid JSON, data file that is a symlink (skip on Windows). Each: `BackupError`, nothing new in `out`, and a good sibling in the same batch is still accepted.
  - `test_an_existing_copy_is_never_overwritten` (bytes unchanged, error raised).
  - `test_an_orphan_data_file_is_adopted`.
  - `test_retention_is_by_age_since_received_not_by_count`: 3 copies received at day 0, then 20 new ones at day 1, `keep_days=30`: all 23 remain; at day 40 only the two newest good ones remain, and a suspect one.
  - `test_a_clock_far_ahead_still_leaves_two_good_copies`.
  - `test_a_failed_fetch_prunes_nothing`.
  - `test_stale_when_the_source_stops_producing` (second pull 27 h later with the same files: `match="застаріла"`).
  - `test_a_newer_suspect_copy_is_kept_and_reported`.
- [ ] **Step 2:** `python -m pytest tests/test_offsite.py -q` → fails on import.
- [ ] **Step 3:** Implement `offsite.py`.
- [ ] **Step 4:** Same command → passes on Windows and Linux.
- [ ] **Step 5:** Commit `feat: rules for accepting and keeping pulled backups`.

### Task 3: rsync transfer and command line

**Files:**
- Modify: `src/dronewatch/service/offsite.py`, `src/dronewatch/service/backup.py` (`main`, module docstring), `tests/test_offsite.py`

**Interfaces:**
- Produces:
  - `offsite.rsync_args(source: str, staging: Path, held: Path, *, ssh_key: Path | None, known_hosts: Path | None, ssh_port: int, max_size: int) -> list[str]`
  - `offsite.rsync_fetch(source, held, **same options) -> Callable[[Path], None]`, raising `BackupError` on a non-zero exit.
  - CLI: `dronewatch-backup pull --from SRC --out DIR [--ssh-key F --known-hosts F] [--ssh-port 2222] [--keep-days 30] [--max-age-hours 26] [--max-size-mb 10240]`; `check` gains `--pulled`.

Transfer: `rsync --recursive --times --compare-dest=<held, absolute> --max-size=<bytes> --timeout=300 --include=dronewatch-*.dump.age --include=dronewatch-*.dump.age.json --exclude=*`. No `--links`, no `--delete`. With a key: `-e "ssh -p P -i KEY -o UserKnownHostsFile=F -o StrictHostKeyChecking=yes -o BatchMode=yes -o IdentitiesOnly=yes"`; `--ssh-key` and `--known-hosts` are required together.

- [ ] **Step 1: Write the failing tests:**
  - `test_rsync_never_deletes_follows_links_or_trusts_unknown_hosts` (assert the options above; `--delete`, `-a`, `--links` absent).
  - `test_a_source_starting_with_a_dash_is_refused` → exit 2.
  - `test_key_without_known_hosts_is_a_configuration_error` → exit 2.
  - `test_unreachable_source_fails_notifies_and_prunes_nothing` (monkeypatch `subprocess.run` to return code 255; exit 1, `failed("pull", 1)`, old copies present).
  - `test_pull_between_two_local_directories` (real rsync; skip if absent): two runs, second accepts nothing.
- [ ] **Step 2:** Run → new tests fail.
- [ ] **Step 3:** Implement; `pull` calls `notify.failed("pull", code)` / `notify.succeeded()` as `run` does.
- [ ] **Step 4:** `python -m pytest tests/test_offsite.py tests/test_notify.py tests/test_backup.py -q`, then `ruff check .` and `mypy` → clean.
- [ ] **Step 5:** Commit `feat: dronewatch-backup pull`.

### Task 4: Containers

**Files:**
- Create: `deploy/ha-cluster/backup/export/Dockerfile`, `export/entrypoint.sh`, `export/sshd_config`, `docker-compose.export.yml`, `docker-compose.pull.yml`, `pull-entrypoint.sh`
- Modify: `deploy/ha-cluster/backup/Dockerfile` (add `rsync openssh-client`, copy `pull-entrypoint.sh`), `docker-compose.backup.yml` (notification variables), `tests/test_ha_cluster_files.py`

**Interfaces:**
- Export variables: `PULL_PUBLIC_KEY` (one `ssh-ed25519` line, required), `EXPORT_BIND` (required, an interface address), `EXPORT_PORT` (2222).
- Pull variables: `PULL_SOURCE` (`dwexport@HOST:`), `PULL_SSH_KEY`, `PULL_KNOWN_HOSTS` (host paths), `PULL_SSH_PORT` 2222, `PULL_INTERVAL_S` 3600, `PULL_KEEP_DAYS` 30, `PULL_MAX_AGE_H` 26, `PULL_NOTIFY_URL`, `PULL_HEARTBEAT_URL`.
- Backup variables: `BACKUP_NOTIFY_URL`, `BACKUP_HEARTBEAT_URL` (both optional).

Export: `debian:bookworm-slim`, `openssh-server rsync`, build fails unless `/usr/bin/rrsync` is executable. User `dwexport` with uid and gid 999 (owner of the backup files), password field `*`. `sshd` runs as that user on 2222; keys only; no PAM, forwarding, PTY or sftp subsystem. The host key persists in its own volume. The entrypoint writes `restrict,command="/usr/bin/rrsync -ro /backups" <key>` and refuses a value that is not a single `ssh-ed25519` line. `dw-backups` is mounted `:ro`.

Both compose services: `read_only`, `cap_drop: [ALL]`, `no-new-privileges`. The pull compose publishes no port, has its own volume, and its healthcheck is `dronewatch-backup check --pulled --out /backups`. `pull-entrypoint.sh` mirrors `entrypoint.sh` (loop, or `once`).

- [ ] **Step 1: Write the failing static tests:** export port is `${EXPORT_BIND:?...}`-bound; volume ends with `:ro`; the forced command contains `restrict` and `rrsync -ro`; both services are hardened; pull compose has no `ports`, no `BACKUP_RECIPIENT`, no database password; the existing "no ports" test of the backup compose stays unchanged.
- [ ] **Step 2:** `python -m pytest tests/test_ha_cluster_files.py -q` → new ones fail.
- [ ] **Step 3:** Write the files.
- [ ] **Step 4:** Tests pass; both images build with `docker build`.
- [ ] **Step 5:** Commit `feat: export and pull containers`.

### Task 5: Drill

**Files:**
- Create: `scripts/offsite_backup_drill.sh`
- Modify: `.github/workflows/ci.yml` (step after the backup image build), `.gitignore` if the drill writes files into the repo

Standalone (no cluster): a temporary network and volumes, a throwaway key, a source volume seeded with one valid copy and manifest, the two real compose files with an override for the network. Always cleans up.

- [ ] **Step 1:** Write the script. It must prove, failing with a message otherwise: pull succeeds and `check --pulled` passes; with the pull key a shell command, an upload, `rsync --delete` from an empty directory, reading `/etc/passwd` and port forwarding all fail, and the source still holds the copy; after the copy is changed at the source the pull exits 1 and the local file is unchanged; a wrong `known_hosts` makes the pull fail.
- [ ] **Step 2:** `sh scripts/offsite_backup_drill.sh` → `drill: УСПІХ`, exit 0.
- [ ] **Step 3:** Break it once on purpose (drop `-ro`), see the drill fail, restore.
- [ ] **Step 4:** Commit `test: off-site backup drill in CI`.

### Task 6: Documentation

**Files:**
- Modify: `docs/en/operations.md`, `docs/fr/operations.md` ("PostgreSQL backups"), `deploy/ha-cluster/README.md`, `README.fr.md` ("Backups"), `README.md` (the backups bullet)

- [ ] **Step 1:** Document setup (key pair on the second machine, `known_hosts` taken from the export container's own log or file rather than a blind `ssh-keyscan`, key file readable by uid 999, firewall: port reachable only from the second machine), the variables, restore from the second copy, and the four limits from the spec plus: a broken-into source that keeps sending fake copies for longer than the retention, with alarms ignored, lets the real ones expire. Remove the now false sentences "No notifications are sent" and "Arrange a second copy yourself".
- [ ] **Step 2:** `python -m ruff check .`, `python -m mypy`, `python -m pytest -q` → all pass.
- [ ] **Step 3:** Commit `docs: off-site copy and notifications`.
