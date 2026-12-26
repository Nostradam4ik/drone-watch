#!/bin/sh
# Репетиція копій SQLite в docker compose: сервіс працює й пише, копія робиться, перевіряється, розшифровується і відновлюється
# командами з docs/en/operations.md («SQLite backups»); далі сервіс стартує на відновленій базі, а журнал дій цілий.
# Окремий compose-проєкт без опублікованих портів: поруч зі стендом, що працює, запускати можна. Потрібен Docker.
#   sh scripts/sqlite_backup_drill.sh
set -eu
cd "$(dirname "$0")/.."
export MSYS_NO_PATHCONV=1   # Git Bash на Windows інакше підміняє шляхи контейнера

p="dwsqlite$$"
svc="$p-svc"
loop="$p-loop"
BACKUP_RECIPIENT=""
export BACKUP_RECIPIENT
dc() { docker compose -p "$p" -f docker-compose.yml --profile backup "$@"; }
fail() { echo "sqlite_backup_drill: ПРОВАЛ: $*" >&2; exit 1; }
ok() { echo "ok: $*"; }
cleanup() {
    docker rm -f "$svc" "$loop" >/dev/null 2>&1 || true
    dc down -v --rmi local --remove-orphans >/dev/null 2>&1 || true
    docker volume rm "${p}-key" "${p}-empty" >/dev/null 2>&1 || true
}
trap cleanup EXIT
wait_healthy() {
    tries=0
    until [ "$(docker inspect -f '{{.State.Health.Status}}' "$1")" = healthy ]; do
        tries=$((tries + 1))
        [ "$tries" -lt 60 ] || { docker logs "$1" 2>&1 | tail -30 >&2; fail "$1 не став healthy"; }
        sleep 2
    done
}
start_service() {
    docker rm -f "$svc" >/dev/null 2>&1 || true
    dc run -d --no-deps --name "$svc" service >/dev/null
    wait_healthy "$svc"
}
tool() { dc run --rm --no-deps -T -v "${p}-key:/key" --entrypoint sh "$@"; }
count() { docker exec "$svc" python -c "import sqlite3; print(sqlite3.connect('/data/incidents.db').execute('SELECT count(*) FROM incidents').fetchone()[0])"; }

dc build -q service db-backup
if dc run --rm --no-deps -T db-backup once >/dev/null 2>&1; then fail "без відкритого ключа копія не мала запуститись"; fi
ok "без BACKUP_RECIPIENT контейнер не стартує"

docker volume create "${p}-key" >/dev/null
tool -u 0 db-backup -c 'age-keygen -o /key/k 2>/dev/null && chmod 0644 /key/k && chmod 0777 /key'   # лише для репетиції: справжній ключ тут не лежить
BACKUP_RECIPIENT="$(tool db-backup -c 'age-keygen -y /key/k' | tr -d '\r\n')"

dc run --rm certs >/dev/null
dc run --rm data-owner
start_service
# записи відтворення на ~100 МБ і процес, що пише в базу весь час, як сервіс під час нальоту
docker exec "$svc" python -c "
import os, sqlite3
c = sqlite3.connect('/data/incidents.db')
c.execute('CREATE TABLE IF NOT EXISTS incident_replays (incident_id BIGINT PRIMARY KEY, ts REAL, complete INTEGER, data BLOB)')
for i in range(1, 8001):
    c.execute(\"INSERT INTO incidents (ts, level, zone) VALUES (1, 'CRITICAL', 'drill')\")
    c.execute('INSERT INTO incident_replays VALUES (?, 1, 1, ?)', (i, os.urandom(12000)))
c.commit()
import threading
from dronewatch.service.audit import AuditEntry, AuditLog
log = AuditLog(c, threading.Lock())
for _ in range(5):
    log.append(AuditEntry(user='drill', role='admin', action='layout_save', target='t', result='ok', ip='127.0.0.1'))"
docker exec -d "$svc" python -c "
import os, sqlite3, time
c, worst = sqlite3.connect('/data/incidents.db'), 0.0
while not os.path.exists('/tmp/stop'):
    t = time.monotonic()
    c.execute(\"INSERT INTO incidents (ts, level, zone) VALUES (2, 'WARNING', 'live')\"); c.commit()
    worst = max(worst, time.monotonic() - t)
    open('/tmp/worst', 'w').write(f'{worst:.2f}')
    time.sleep(0.05)
open('/tmp/done', 'w').close()"
before="$(count)"
dc run --rm --no-deps -T db-backup once
docker exec "$svc" sh -c 'touch /tmp/stop; n=0; until [ -e /tmp/done ]; do n=$((n+1)); [ $n -lt 50 ] || exit 1; sleep 0.2; done' \
    || fail "запис у базу під час копії впав"
after="$(count)"
[ "$after" -gt "$before" ] || fail "під час копії в базу ніхто не писав: перевірка нічого не варта"
worst="$(docker exec "$svc" cat /tmp/worst)"
[ "$(echo "$worst" | cut -d. -f1)" -lt 3 ] || fail "запис чекав $worst с"
ok "копію зроблено під час запису: рядків $before -> $after, найдовше чекання запису $worst с"
tool db-backup -c '[ -z "$(ls -A /work/dronewatch-sqlite-backup)" ] && ! touch /data/x 2>/dev/null' || fail "лишилась незашифрована копія, або контейнер копій може писати в /data"
ok "незашифрованого не лишилось, база для контейнера копій лише для читання"

tool db-backup -c 'r=/work/dronewatch-sqlite-backup/run-0123456789abcdef; mkdir $r && echo secret > $r/copy.db && echo "dronewatch-backup run --db" > $r.lock'   # залишок убитого запуску
dc run -d --no-deps --name "$loop" -e BACKUP_INTERVAL_S=3600 db-backup >/dev/null
tries=0
until docker exec "$loop" sh -c '[ "$(ls /backups/*.json | wc -l)" = 2 ] && [ -z "$(ls -A /work/dronewatch-sqlite-backup)" ] && dronewatch-backup check --out /backups' 2>/dev/null; do
    tries=$((tries + 1)); [ "$tries" -lt 60 ] || { docker logs "$loop" >&2; fail "цикл не зробив копії або не прибрав незашифрований залишок убитого запуску"; }
    sleep 1
done
docker rm -f "$loop" >/dev/null
ok "копія за розкладом зроблена, check проходить, залишок убитого запуску прибрано"

# --- відновлення: ті самі команди, що в документації ---
docker rm -f "$svc" >/dev/null
tool db-backup -c 'set -e; f=$(ls /backups/*.dump.age | tail -n 1); [ -n "$f" ]; age -d -i /key/k -o /key/restored.db "$f"' \
    || fail "копія не розшифровується"
swap() {   # swap [ТОМ]: без аргументу в базу стенда
    set -- "${1:-${p}_incidents}"
    docker run --rm -v "${p}-key:/in:ro" -v "$1:/data" alpine sh -c '
  set -e; cd /data; cp /in/restored.db new.db; chown 10001:10001 new.db; chmod 600 new.db
  old=before-restore-$(date +%s); mkdir $old
  for f in incidents.db incidents.db-journal; do [ ! -e $f ] || mv $f $old/; done
  mv new.db incidents.db; echo "old database: /data/$old"'
}
swap "${p}-empty" >/dev/null || fail "на новому порожньому томі відновлення не працює"
swap
start_service
verified="$(docker exec "$svc" dronewatch-audit --verify)" || fail "журнал дій відновленої бази не сходиться"
case "$verified" in "OK: 5 записів"*) ;; *) fail "у журналі дій не ті записи: $verified" ;; esac
[ "$(count)" = "$after" ] || fail "у відновленій базі $(count) тривог, а було $after"
dc run --rm --no-deps -T db-backup once || fail "наступна копія після відновлення не продовжує попередню"
ok "відновлено: сервіс працює, тривог $after, наступна копія добра"
echo "sqlite_backup_drill: УСПІХ"
