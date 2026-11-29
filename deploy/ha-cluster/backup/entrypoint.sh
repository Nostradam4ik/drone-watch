#!/bin/sh
# Копії за розкладом. Піднімає ОДНОРАЗОВИЙ локальний PostgreSQL для пробного відновлення (лише unix-сокет, дані в /tmp, а це tmpfs:
# відновлені дані й відкритий дамп на диск не потрапляють), далі dronewatch-backup run кожні BACKUP_INTERVAL_S секунд.
#   (без аргументів)                       цикл за розкладом; збій копії не зупиняє цикл: його видно в логу й у healthcheck
#   once [--accept-history-change]         одна копія зараз, код виходу від dronewatch-backup
set -eu

for v in BACKUP_DSN BACKUP_RECIPIENT DRONEWATCH_PG_PASSWORD; do
    eval "[ -n \"\${$v:-}\" ]" || { echo "backup: змінна $v не задана" >&2; exit 2; }
done
: "${BACKUP_INTERVAL_S:=86400}" "${BACKUP_KEEP:=14}"

work="$(mktemp -d /tmp/dw-scratch.XXXXXX)"
initdb -D "$work/data" -U postgres --auth=trust -E UTF8 >/dev/null
env -u DRONEWATCH_PG_PASSWORD pg_ctl -D "$work/data" -l "$work/log" -w -o "-k $work -c listen_addresses=''" start >/dev/null
trap 'pg_ctl -D "$work/data" -m immediate stop >/dev/null 2>&1 || true; rm -rf "$work"' EXIT
trap 'exit 0' INT TERM

backup() {
    TMPDIR=/tmp dronewatch-backup run --dsn "$BACKUP_DSN" --recipient "$BACKUP_RECIPIENT" --out /backups \
        --scratch-dsn "host=$work user=postgres dbname=postgres" --keep "$BACKUP_KEEP" "$@"
}

if [ "${1:-}" = once ]; then
    shift
    backup "$@"
    exit $?
fi
while :; do
    backup || echo "backup: копія не вдалась, наступна спроба через ${BACKUP_INTERVAL_S} с" >&2
    sleep "$BACKUP_INTERVAL_S" &
    wait $!
done
