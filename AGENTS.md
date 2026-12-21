# AGENTS.md: working on Drone Watch

Instructions for AI coding agents (Codex, Claude Code). Humans: see README.md.

## What this is

Drone Watch (`src/dronewatch`): fuses radar, RF, acoustic and other sensor events into tracks, raises alarms by zone,
and serves a live dashboard. Python 3.12+, FastAPI service, SQLite or PostgreSQL storage, MQTT and HTTP ingest,
optional HA cluster (Patroni + etcd, Redis + Sentinel), optional AI assistant (Mistral + Qdrant).

- `fusion/`: tracker (EKF/IMM), simulator, detection, registration, motion models.
- `service/`: `app.py` (routes, scan loop), `engine.py` + `watch.py` + `intake.py` + `journal.py` (engine split in three),
  `dashboard_auth.py` / `dashboard_web.py` (login, roles, CSRF guards, CSP), `auth.py` (sensor keys), `ha.py` / `pg_lease.py`
  (leader lease), `backup.py` / `basebackup.py` / `walarchive.py` / `offsite.py` (backups, WAL, PITR), `ai/` (assistant).
- `service/static/app/*.js`: dashboard as ES modules; texts live in `lang_en.js`, `lang_fr.js`, `lang_uk.js`.
- `deploy/`: configs, `ha-cluster/` (production-like cluster files, `sim/` = one-machine rehearsal).
- `scripts/`: failover, backup and PITR drills that run against the sim.

## Rules that are not negotiable

1. **Security first, fail closed.** No fail-open fallbacks. Every route declares a role (`require_role`) or a state guard;
   `tests/test_roles.py` fails CI otherwise. State changes are audited before they happen.
2. **Never merge, force-push, or delete branches** unless the human owner says so in that session. Open PRs, report, wait.
3. **No secrets in git.** Demo credentials in `docker-compose.yml` are deliberate and labelled; do not add real ones.
4. **Commits, PR titles and bodies, code identifiers: English.** Code comments in this repo are mostly Ukrainian; keep the
   surrounding style. Public docs (`README*`, `docs/`) exist in **English and French only**, never Ukrainian.
   `docs/superpowers/` is not tracked: do not add it.
5. New dashboard text goes into all three `lang_{en,fr,uk}.js`. New features are described in `docs/en` and `docs/fr`.
6. Do not claim something works until you ran the check and read its output (exit code, not `| tail`).
7. Dependabot PRs: `main` is protected and strict (8 required CI jobs, branch must be up to date). After each merge the
   next PR needs `gh pr update-branch` and a fresh CI run.

## Commands

```
python -m ruff check .          # must print "All checks passed!"
python -m mypy                  # must be clean (ruff and mypy are pinned in pyproject.toml)
python -m pytest -q             # full run is ~40 min locally: run it in the background; CI runs it too
python -m pytest -q tests/test_lock.py     # lock files vs declared requirements
```

Browser tests need `pip install -e .[browser]` and `playwright install chromium`. Tests that need PostgreSQL or `age`
are skipped on Windows; CI runs them on Linux.

Lock files: `requirements-lock.txt` and `deploy/ha-cluster/patroni/requirements*.txt` are generated with `uv pip compile`
(exact command is in each file header). A dependency bump that does not regenerate them fails `tests/test_lock.py`.

## Rehearsing cluster changes (sim)

```
sh deploy/ha-cluster/sim/sim.sh up        # fresh cluster; run `sim.sh down` first for a clean one
sh scripts/ha_failover_drill.sh kill-leader|kill-pg-master|kill-redis-master|kill-witness|isolate-node-a
sh scripts/ha_backup_drill.sh
sh scripts/ha_pitr_drill.sh
sh deploy/ha-cluster/sim/sim.sh down
```

Hard-won lessons:
- `sim.sh up` does NOT rebuild `dw-service:ha` if the image exists. Rebuild it yourself before a drill, or you test old code.
- Start every scenario on a fresh cluster and wait until the replica is `Sync Standby` in `patronictl list`.
- `patronictl switchover` silently fails on the sim (REST needs a client cert). To move the master: stop the master
  container (`docker compose stop -t 60`), wait for the other node, start it again.
- The WAL/backup volume `dw-backup_dw-backups` keeps old sim copies between drills; a stale one makes the backup drill
  fail with "audit rows N, previous copy had M". Archive and empty it first.
- Git Bash on Windows rewrites `/opt/...` paths: set `MSYS_NO_PATHCONV=1`.

## Parallel work between agents

Several agents may work on this repo at once. To avoid collisions:
- One task = one branch = one git worktree (`git worktree add .worktrees/<name> -b <branch>`). Never edit the same
  checkout from two agents. `.worktrees/` is gitignored.
- The handoff folder is local and untracked, so it only exists in the MAIN checkout, not in worktrees. Find it from any
  worktree with `HANDOFF="$(git rev-parse --git-common-dir)/../data/local/handoff"`. It holds `STATE.md` (project state,
  open decisions, task list, claims table), `LOG.md` (append-only journal) and `agents_status.sh`.
- **At the start of every session**, run `sh "$HANDOFF/agents_status.sh"` and read it: worktrees, open PRs with CI state,
  who claimed what, last journal lines. If another agent has a worktree or claim on the same files, stop and tell the owner.
- Claim a task by adding a row to the claims table at the end of `STATE.md` before starting; remove the row when done.
- **At the end of every session** (and after opening or updating a PR) append ONE line to `LOG.md`, never edit old lines:
  `YYYY-MM-DD HH:MM | agent | branch | what was done | what is left / what the other agent should know`.
- For PRs that are already open, put the report and questions in a PR comment too (`gh pr comment`): the owner and the
  other agent both read them there.
- Touch disjoint files when possible. If two tasks need the same file, do them one after the other.
- Do not run two full test runs at the same time on one machine (browser tests fail on load).
- Review each other's PRs: the author does not review their own work.
- **Roles.** Codex is the main author of application code (Python backend, dashboard JS, refactors, bug fixes, tests).
  Claude is the main author of infrastructure (Docker, HA cluster, backups, CI, Dependabot), docs, and reviews code PRs.
  Architecture is shared. Merging is always the owner's decision.
- **Security-sensitive changes** (auth, roles, CSRF, sensor keys, alarm logic, anything fail-closed) are always reviewed
  by the other agent, whoever wrote them.
- Append a `LOG.md` line when you start a step as well as when you finish it, so the other agent sees what is in progress.
- Every PR description states what was checked (commands run, exit codes) and who should review it.
