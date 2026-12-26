#!/bin/sh
# Копії бази SQLite за розкладом: dronewatch-backup run --db кожні BACKUP_INTERVAL_S секунд.
#   (без аргументів)                       цикл; збій копії його не зупиняє: видно в логу й у healthcheck
#   once [--accept-history-change]         одна копія зараз, код виходу від dronewatch-backup
set -eu

[ -n "${BACKUP_RECIPIENT:-}" ] || { echo "backup: змінна BACKUP_RECIPIENT не задана (відкритий ключ age1...)" >&2; exit 2; }
: "${BACKUP_INTERVAL_S:=86400}" "${BACKUP_KEEP:=14}" "${BACKUP_REPLAYS:=1}" "${DB_PATH:=/data/incidents.db}"
case "$BACKUP_REPLAYS" in 0|1) ;; *) echo "backup: BACKUP_REPLAYS має бути 0 або 1" >&2; exit 2 ;; esac

backup() {   # кожен запуск має свій підкаталог: разова копія поруч із циклом не стирає його роботу
    [ "$BACKUP_REPLAYS" = 1 ] || set -- --without-replays "$@"
    dronewatch-backup run --db "$DB_PATH" --recipient "$BACKUP_RECIPIENT" --out /backups --work-dir /work --keep "$BACKUP_KEEP" "$@"
}

if [ "${1:-}" = once ]; then
    shift
    backup "$@"
    exit $?
fi
trap 'exit 0' INT TERM
rm -rf /work/dw-backup-*   # незашифрований залишок, якщо минулого разу контейнер убили посеред копії
while :; do
    backup &
    wait $! || echo "backup: копія не вдалась, наступна спроба через ${BACKUP_INTERVAL_S} с" >&2
    sleep "$BACKUP_INTERVAL_S" &
    wait $!
done
