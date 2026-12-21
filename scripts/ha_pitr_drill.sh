#!/bin/sh
# Репетиція безперервного архіву WAL і відновлення на мить (PITR) на стенді (спершу: sh deploy/ha-cluster/sim/sim.sh up).
# 1) бойовий compose копій: приймач WAL і базова копія з пробним відновленням; 2) відновлення на мить T: записи до T є, пізніших нема;
# 3) вбитий лідер: архів іде далі на новій часовій лінії, відновлення на мить після перемикання; 4) приймач із порожнім tmpfs
# продовжує з позиції слота без дірки; 5) друга копія: wal/ і base/ забираються (pull --pitr) на іншу «машину» і відновлення на мить
# робиться з забраного каталогу. Приватний ключ age тут одноразовий (на справжньому розгортанні він ОФЛАЙН).
# Репетиція лишає один вузол PostgreSQL вбитим лише на свій час: наприкінці піднімає його назад.
set -eu
export MSYS_NO_PATHCONV=1
cd "$(dirname "$0")/../deploy/ha-cluster/sim"
HERE="$(pwd)"
set -a; . ./.env; set +a
[ -n "${DW_WALRECV_PASSWORD:-}" ] || { echo "drill: у sim/.env немає DW_WALRECV_PASSWORD: sh sim.sh down, видаліть sim/.env і sim up" >&2; exit 1; }
fail() { echo "drill: ПРОВАЛ: $*" >&2; exit 1; }
step() { echo "== $*"; }

mkdir -p backup-drill
step "образ копій і одноразовий ключ age"
docker build -q -f ../backup/Dockerfile -t dw-backup:16 ../../.. >/dev/null
[ -s backup-drill/key.txt ] || docker run --rm --entrypoint age-keygen dw-backup:16 2>/dev/null > backup-drill/key.txt
BACKUP_RECIPIENT="$(sed -n 's/^# public key: //p' backup-drill/key.txt)"
export BACKUP_RECIPIENT CA_CERT="$HERE/certs/node-a/ca.crt"
# На справжній машині копій обидва сервіси виходять з однієї адреси (WireGuard). Тут її тримає контейнер net, а решта сидить у його мережі.
cat > backup-drill/pitr.yml <<'EOF'
networks:
  default:
    name: dwsim_dwsim
    external: true
services:
  net:
    image: dw-backup:16
    entrypoint: ["sleep", "infinity"]
    networks: {default: {ipv4_address: 10.77.0.14}}
  backup:
    network_mode: "service:net"
  walreceiver:
    network_mode: "service:net"
EOF
PROJECT=dw-pitr-drill
RESTORE=dw-pitr-restore
PULLED="${PROJECT}_pulled"
bc() { docker compose -p "$PROJECT" --profile wal -f ../backup/docker-compose.backup.yml -f backup-drill/pitr.yml "$@"; }
killed=""
cleanup() {
    docker rm -f "$RESTORE" >/dev/null 2>&1 || true
    docker volume rm "$PULLED" >/dev/null 2>&1 || true
    bc down -v >/dev/null 2>&1 || true
    [ -z "$killed" ] || docker compose start "$killed" >/dev/null 2>&1 || true
}
trap cleanup EXIT
cleanup

leader() {
    for n in pg-a pg-b; do
        if docker compose exec -T "$n" psql -U postgres -h /var/run/postgresql -d postgres -tAc "SELECT NOT pg_is_in_recovery()" 2>/dev/null | grep -q t; then
            echo "$n"; return 0
        fi
    done
    return 1
}
q() { docker compose exec -T "$L" psql -U postgres -h /var/run/postgresql -d dronewatch -v ON_ERROR_STOP=1 -tAc "$1" | tr -d '\r'; }
now_utc() { q "SELECT to_char(now() AT TIME ZONE 'utc', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"')"; }
tag() { q "INSERT INTO drill_tags VALUES ($1)" >/dev/null; }
in_backups() { bc run --rm --no-deps -T --entrypoint sh backup -c "$1"; }
wait_until() {   # wait_until СЕКУНД ОПИС КОМАНДА...
    limit="$1"; what="$2"; shift 2
    t=0
    until "$@" >/dev/null 2>&1; do t=$((t + 3)); [ "$t" -le "$limit" ] || fail "не дочекались: $what"; sleep 3; done
}
ship() {   # закрити поточний сегмент і дочекатися його в архіві
    seg="$(q "SELECT pg_walfile_name(pg_current_wal_lsn())")"
    q "SELECT pg_switch_wal()" >/dev/null
    wait_until 120 "сегмент $seg в архіві" in_backups "ls /backups/wal/*/$seg.age"
}

ready_port() {   # порт копії-лідера сервісу
    for p in 8101 8102; do
        if curl --ssl-no-revoke -sf --max-time 5 --cacert certs/ca/ca.crt "https://127.0.0.1:$p/readyz" >/dev/null 2>&1; then echo "$p"; return 0; fi
    done
    return 1
}
login() {   # успішний вхід адміна пише рядок у журнал дій
    # Одна спроба тут була б гонкою: після вбитого лідера PostgreSQL стара копія сервісу ще кілька секунд «готова», а тоді (оренда в
    # недоступному сховищі) переходить у DEGRADED і чесно відмовляє у змінах (503). Тому повторюємо, доки вхід не пройде.
    # Бюджет рахуємо за годинником, а не за паузами: кожна спроба сама може тривати до 30 с (curl --max-time).
    deadline=$(( $(date +%s) + 180 ))
    while :; do
        port="$(ready_port)" || port=""
        if [ -n "$port" ]; then
            code="$(curl --ssl-no-revoke -s --max-time 20 -o /dev/null -w '%{http_code}' --cacert certs/ca/ca.crt -H "Origin: https://127.0.0.1:$port" \
                -H 'Content-Type: application/json' -d "{\"username\":\"admin\",\"password\":\"$SIM_DASH_PASSWORD\"}" "https://127.0.0.1:$port/api/login" || true)"
            [ "$code" = 200 ] && return 0
        fi
        [ "$(date +%s)" -lt "$deadline" ] || fail "вхід адміна через копію-лідера не вдався за 180 с (останній HTTP ${code:-нема})"
        sleep 3
    done
}
two_members() { [ "$(docker compose exec -T "$(leader)" psql -U postgres -h /var/run/postgresql -d postgres -tAc "SELECT count(*) FROM pg_stat_replication WHERE state = 'streaming' AND application_name LIKE 'node-%'" | tr -d '\r')" = 1 ]; }

wait_until 120 "репліка в кластері (після попередньої репетиції теж)" two_members
L="$(leader)" || fail "немає лідера PostgreSQL"
step "кластер: роль, слот, обмеження"
[ "$(q "SELECT rolreplication FROM pg_roles WHERE rolname = 'dw_walrecv'")" = t ] || fail "немає ролі dw_walrecv з REPLICATION"
[ "$(q "SELECT slot_type FROM pg_replication_slots WHERE slot_name = 'dw_wal'")" = physical ] || fail "немає слота dw_wal (стенд піднімати з нуля)"
[ "$(q "SHOW archive_timeout")" = 1min ] || fail "archive_timeout"
[ "$(q "SHOW max_slot_wal_keep_size")" = 10GB ] || fail "max_slot_wal_keep_size"

step "приймач WAL і перший дамп"
login
bc up -d --no-deps net >/dev/null 2>&1 || fail "контейнер мережі"
bc run --rm --no-deps -T backup once || fail "дамп (потрібен, щоб том копій і звичайна перевірка були як на бойовій машині)"
bc up -d --no-deps walreceiver >/dev/null 2>&1 || fail "приймач"
q "DROP TABLE IF EXISTS drill_tags" >/dev/null
q "CREATE TABLE drill_tags (tag int NOT NULL)" >/dev/null
ship

step "записи 1, базова копія з пробним відновленням, записи 2, мить T, записи 3"
tag 1
login
bc run --rm --no-deps -T backup base --wal-wait-s 150 || fail "базова копія"
tag 2
sleep 3
T1="$(now_utc)"
sleep 3
tag 3
ship
bc run --rm --no-deps -T --entrypoint dronewatch-backup backup check --out /backups --max-age-hours 1 --base-max-age-hours 1 || fail "check"

step "лідер $L убитий: нова часова лінія, записи 4, мить T2, записи 5"
killed="$L"
docker compose kill "$L" >/dev/null 2>&1
other=pg-a; [ "$L" = pg-a ] && other=pg-b
new_leader_ready() { [ "$(leader)" = "$other" ]; }
wait_until 180 "новий лідер" new_leader_ready
L="$other"
tag 4
login
sleep 3
T2="$(now_utc)"
sleep 3
tag 5
ship
tl="$(q "SELECT substr(pg_walfile_name(pg_current_wal_lsn()), 1, 8)")"
wait_until 60 "файл історії лінії $tl" in_backups "ls /backups/wal/$tl/$tl.history.age"
bc run --rm --no-deps -T --entrypoint dronewatch-backup backup check --out /backups --wal-only || fail "архів після перемикання"

restore() {   # restore МИТЬ ОЧІКУВАНІ_МІТКИ
    docker rm -f "$RESTORE" >/dev/null 2>&1 || true
    docker run -d --name "$RESTORE" --network none -v "${RVOL:-${PROJECT}_dw-backups}:/backups:ro" -v "$HERE/backup-drill:/key:ro" \
        --entrypoint sleep dw-backup:16 infinity >/dev/null
    x() { docker exec "$RESTORE" "$@"; }
    x sh -c 'cd /tmp && dronewatch-backup pitr-restore --out /backups --target-time "$1" --key-file /key/key.txt --into ./restore' sh "$1" \n        || fail "pitr-restore $1"   # відносний шлях, як у README
    x pg_ctl -D /tmp/restore -w -t 120 -l /tmp/restore.log start >/dev/null || { x tail -n 30 /tmp/restore.log >&2; fail "сервер із відновленого не стартував"; }
    rq() { x psql -h /tmp/restore.sock -U postgres -d dronewatch -tAc "$1" | tr -d '\r'; }
    t=0
    until [ "$(rq "SELECT pg_is_in_recovery()" 2>/dev/null)" = f ]; do
        t=$((t + 2)); [ "$t" -le 120 ] || { x tail -n 30 /tmp/restore.log >&2; fail "відновлення на $1 не завершилось"; }; sleep 2
    done
    tags="$(rq "SELECT string_agg(tag::text, ',' ORDER BY tag) FROM drill_tags")"
    [ "$tags" = "$2" ] || fail "на мить $1 мітки '$tags', а мали бути '$2'"
    # dronewatch-audit приймає лише TLS-адреси, а тут тільки локальний сокет: той самий код перевірки, що для копій
    chain="$(x python -c 'from dronewatch.service.backup import _verify_restored
info, _, db = _verify_restored("host=/tmp/restore.sock dbname=dronewatch user=postgres", "")
db.close()
print(info["audit_rows"] if info["chain_ok"] else "broken")' | tr -d '\r')"
    case "$chain" in ""|0|broken) fail "ланцюжок журналу у відновленій базі: '$chain'" ;; esac
    echo "drill: на $1 мітки $tags, ланцюжок журналу цілий ($chain записів)"
    docker rm -f "$RESTORE" >/dev/null
}

step "відновлення на мить T (до перемикання) і на мить T2 (після)"
restore "$T1" "1,2"
restore "$T2" "1,2,3,4"   # мітка 4 записана вже новим лідером: відновлення пройшло через перемикання

step "друга копія: pull --pitr з архіву машини копій, відновлення з забраного каталогу"
# Передача справжнім rsync із каталогу (на бойовій машині це ssh). Том забору новий, як на другій машині; образ створює /backups під uid 999.
if docker volume inspect "$PULLED" >/dev/null 2>&1; then
    docker volume rm "$PULLED" >/dev/null || fail "том $PULLED не вдалося прибрати (його тримає контейнер?): забір не був би чистим"
fi
docker run --rm -v "${PROJECT}_dw-backups:/src:ro" -v "$PULLED:/backups" --entrypoint dronewatch-backup dw-backup:16 \
    pull --from /src --out /backups --pitr --pitr-keep-days 30 --max-age-hours 1 --base-max-age-hours 1 || fail "pull --pitr"
docker run --rm -v "$PULLED:/backups:ro" --entrypoint dronewatch-backup dw-backup:16 \
    check --pulled --out /backups --max-age-hours 1 --base-max-age-hours 1 || fail "check --pulled після забору"
RVOL="$PULLED" restore "$T1" "1,2"
RVOL="$PULLED" restore "$T2" "1,2,3,4"   # з забраного каталогу, через перемикання часової лінії

step "приймач із порожнім tmpfs продовжує з позиції слота"
bc rm -sf walreceiver >/dev/null 2>&1
for _ in 1 2 3; do
    tag 6
    q "SELECT pg_switch_wal()" >/dev/null
done
bc up -d --no-deps walreceiver >/dev/null 2>&1 || fail "приймач удруге"
tag 7
ship
bc run --rm --no-deps -T --entrypoint dronewatch-backup backup check --out /backups --wal-only || fail "дірка після перезапуску приймача"

q "DROP TABLE drill_tags" >/dev/null
echo "drill: OK"
