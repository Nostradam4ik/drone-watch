#!/bin/sh
# Репетиція резервної копії Й ВІДНОВЛЕННЯ на стенді (спершу: sh deploy/ha-cluster/sim/sim.sh up).
# 1) бойовий compose копій (backup/docker-compose.backup.yml) робить копію зі стенда: TLS, роль dw_backup, пробне відновлення;
# 2) роль dw_backup не може писати; 3) журнал і сервіси: зупинка, restore-prepare.sql, pg_restore, postgres-roles.sql;
# 4) ланцюжок журналу дій у відновленій БД цілий і той самий, що в копії; сервіс знову готовий і пише в неї.
# Приватний ключ age тут одноразовий і живе в sim/ (на справжньому розгортанні він ОФЛАЙН і на машину копій не потрапляє).
set -eu
export MSYS_NO_PATHCONV=1
cd "$(dirname "$0")/../deploy/ha-cluster/sim"
HERE="$(pwd)"
set -a; . ./.env; set +a
[ -n "${DW_BACKUP_PASSWORD:-}" ] || { echo "drill: у sim/.env немає DW_BACKUP_PASSWORD: sh sim.sh down, видаліть sim/.env і sim up" >&2; exit 1; }
fail() { echo "drill: ПРОВАЛ: $*" >&2; exit 1; }
step() { echo "== $*"; }

ready_port() {   # порт копії-лідера; код 1, якщо жодна не готова
    for p in 8101 8102; do
        if curl --ssl-no-revoke -sf --max-time 5 --cacert certs/ca/ca.crt "https://127.0.0.1:$p/readyz" >/dev/null 2>&1; then echo "$p"; return 0; fi
    done
    return 1
}
wait_ready() {
    t=0
    until port="$(ready_port)"; do t=$((t + 2)); [ "$t" -le 120 ] || fail "жодна копія сервісу не готова"; sleep 2; done
}
login() {   # успішний вхід адміна пише рядок у журнал дій; друкує HTTP-код
    curl --ssl-no-revoke -s --max-time 20 -o /dev/null -w '%{http_code}' --cacert certs/ca/ca.crt -H "Origin: https://127.0.0.1:$port"         -H 'Content-Type: application/json' -d "{\"username\":\"admin\",\"password\":\"$SIM_DASH_PASSWORD\"}" "https://127.0.0.1:$port/api/login" || true
}

mkdir -p backup-drill
step "образ копій і одноразовий ключ age"
docker build -q -f ../backup/Dockerfile -t dw-backup:16 ../../.. >/dev/null
[ -s backup-drill/key.txt ] || docker run --rm --entrypoint age-keygen dw-backup:16 2>/dev/null > backup-drill/key.txt
BACKUP_RECIPIENT="$(sed -n 's/^# public key: //p' backup-drill/key.txt)"
export BACKUP_RECIPIENT CA_CERT="$HERE/certs/node-a/ca.crt"
printf 'networks:\n  default:\n    name: dwsim_dwsim\n    external: true\n' > backup-drill/override.yml
bc() { docker compose -f ../backup/docker-compose.backup.yml -f backup-drill/override.yml "$@"; }
bc down -v >/dev/null 2>&1 || true

step "записи в журнал дій, щоб було що звіряти після відновлення"
wait_ready
for _ in 1 2 3; do [ "$(login)" = 200 ] || fail "вхід перед копією"; done

step "копія з працюючого кластера"
bc run --rm --no-deps backup once || fail "копія не вдалась"
bc run --rm --no-deps --entrypoint dronewatch-backup backup check --out /backups --max-age-hours 1 || fail "check"

leader() {
    for n in pg-a pg-b; do
        if docker compose exec -T "$n" psql -U postgres -h /var/run/postgresql -d postgres -tAc "SELECT NOT pg_is_in_recovery()" 2>/dev/null | grep -q t; then
            echo "$n"; return 0
        fi
    done
    return 1
}
L="$(leader)" || fail "немає лідера PostgreSQL"
lpsql() { docker compose exec -T "$L" psql -U postgres -h /var/run/postgresql -v ON_ERROR_STOP=1 "$@"; }

step "роль dw_backup лише читає"
NODE_IP_L="$A_IP"; [ "$L" = pg-b ] && NODE_IP_L="$B_IP"
as_backup() {
    docker compose exec -T -e PGPASSWORD="$DW_BACKUP_PASSWORD" "$L" psql "host=$NODE_IP_L dbname=dronewatch user=dw_backup sslmode=require" -tAc "$1"
}
as_backup "SELECT count(*) FROM audit_log" >/dev/null || fail "dw_backup не читає журнал"
for sql in "DELETE FROM incidents" "SET default_transaction_read_only = off; DELETE FROM incidents" \
           "SET default_transaction_read_only = off; CREATE TABLE public.x (i int)"; do
    if as_backup "$sql" >/dev/null 2>&1; then fail "dw_backup зміг виконати: $sql"; fi
done

step "розшифрування (цей крок на справжньому розгортанні робить власник приватного ключа)"
name="$(bc run --rm --no-deps --entrypoint sh backup -c 'ls /backups/*.dump.age | tail -1' | tr -d '\r')"
bc run --rm --no-deps --entrypoint cat backup "$name" > backup-drill/copy.dump.age
bc run --rm --no-deps --entrypoint cat backup "$name.json" > backup-drill/copy.json
docker run --rm -v "$HERE/backup-drill:/d" --user 0 --entrypoint age dw-backup:16 -d -i /d/key.txt -o /d/copy.dump /d/copy.dump.age
want_rows="$(sed -n 's/.*"audit_rows": \([0-9]*\).*/\1/p' backup-drill/copy.json)"
want_head="$(sed -n 's/.*"audit_head": "\([0-9a-f]*\)".*/\1/p' backup-drill/copy.json)"

step "відновлення: сервіси зупинені, стара БД перейменована"
docker compose stop service-a service-b >/dev/null
old="dronewatch_old_$(date +%H%M%S)"
lpsql -d postgres -v old="$old" < ../backup/restore-prepare.sql >/dev/null || fail "restore-prepare.sql"
docker compose cp backup-drill/copy.dump "$L:/tmp/copy.dump" >/dev/null
# дамп і права завантажує dw_owner своїм входом, а не суперкористувач (у дампі зі зламаного кластера може бути чужий код)
OWNER_CONN="host=$NODE_IP_L dbname=dronewatch user=dw_owner sslmode=verify-full sslrootcert=/tmp/tls/ca.crt"
as_owner() { docker compose exec -T -e PGPASSWORD="$DW_OWNER_PASSWORD" "$L" "$@"; }
as_owner pg_restore --exit-on-error --no-owner --no-privileges -d "$OWNER_CONN" /tmp/copy.dump || fail "pg_restore"
docker compose exec -T -u 0 "$L" rm -f /tmp/copy.dump
rm -f backup-drill/copy.dump
as_owner psql "$OWNER_CONN" -v ON_ERROR_STOP=1 < ../postgres-roles.sql >/dev/null || fail "postgres-roles.sql"
owner="$(lpsql -d dronewatch -tAc "SELECT string_agg(DISTINCT tableowner, ',') FROM pg_tables WHERE schemaname = 'public'" | tr -d '\r')"
[ "$owner" = dw_owner ] || fail "власник таблиць після відновлення: $owner"
rows="$(lpsql -d dronewatch -tAc "SELECT count(*) FROM audit_log" | tr -d '\r')"
head="$(lpsql -d dronewatch -tAc "SELECT head_hash FROM audit_head WHERE id = 1" | tr -d '\r')"
[ "$want_rows" -ge 3 ] || fail "у копії лише $want_rows записів журналу"
[ "$rows" = "$want_rows" ] && [ "$head" = "$want_head" ] || fail "журнал після відновлення не той: $rows/$want_rows"

step "сервіси назад; перевірка ланцюжка під dw_app"
docker compose start service-a service-b >/dev/null
wait_ready
code="$(login)"
[ "$code" = 200 ] || fail "вхід після відновлення: HTTP $code"
after="$(lpsql -d dronewatch -tAc "SELECT count(*) FROM audit_log" | tr -d '\r')"
[ "$after" -gt "$rows" ] || fail "сервіс не пише в журнал відновленої БД ($rows -> $after)"
DSN="postgresql://dw_app@$A_IP:5432,$B_IP:5432/dronewatch?sslmode=verify-full&target_session_attrs=read-write"
docker compose run --rm --no-deps -e PGSSLROOTCERT=/certs/ca.crt --entrypoint dronewatch-audit service-a --verify --dsn "$DSN" \
    || fail "ланцюжок журналу після відновлення"

step "наступна копія після відновлення з цієї ж копії проходить без --accept-history-change"
bc run --rm --no-deps backup once || fail "копія після відновлення"
bc down -v >/dev/null 2>&1 || true
rm -f backup-drill/copy.dump.age backup-drill/copy.json
echo "drill: УСПІХ: копія, права dw_backup, відновлення ($rows записів журналу) і повторна копія перевірені"
