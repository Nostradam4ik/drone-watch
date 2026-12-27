#!/bin/sh
# Копії за розкладом. Піднімає ОДНОРАЗОВИЙ локальний PostgreSQL для пробного відновлення (лише unix-сокет, дані в /tmp, а це tmpfs:
# відновлені дані й відкритий дамп на диск не потрапляють), далі dronewatch-backup run кожні BACKUP_INTERVAL_S секунд.
#   (без аргументів)                       цикл за розкладом; збій копії не зупиняє цикл: його видно в логу й у healthcheck
#   once [--accept-history-change]         одна копія зараз, код виходу від dronewatch-backup
set -eu

for v in BACKUP_DSN BACKUP_RECIPIENT DRONEWATCH_PG_PASSWORD; do
    eval "[ -n \"\${$v:-}\" ]" || { echo "backup: змінна $v не задана" >&2; exit 2; }
done
for v in DRONEWATCH_PG_PASSWORD DW_WALRECV_PASSWORD; do
    val=""; eval "val=\${$v:-}"
    case "$val" in *CHANGE_ME*) echo "backup: $v це заповнювач CHANGE_ME з env.example, він публічний: задайте свій пароль" >&2; exit 2 ;; esac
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
basebackup() {   # фізична базова копія для PITR (лише з BACKUP_WAL=1: потрібні роль dw_walrecv і слот, README «Безперервний архів WAL»)
    TMPDIR=/tmp dronewatch-backup basebackup --dsn "$BASEBACKUP_DSN" --recipient "$BACKUP_RECIPIENT" --out /backups --keep "$BACKUP_KEEP" "$@"
}

if [ "${1:-}" = base ]; then
    shift
    unset DRONEWATCH_HEARTBEAT_URL   # сигнал «живий» лише з повного циклу: сама базова копія нічого не каже про дамп
    basebackup "$@"
    exit $?
fi
while :; do
    # Сигнал «живий» один на цикл і лише коли вдалось усе ввімкнене: з WAL його шле базова копія, якщо дамп перед нею вдався.
    dumped=1
    (
        [ "${BACKUP_WAL:-0}" != 1 ] || unset DRONEWATCH_HEARTBEAT_URL
        backup
    ) || { dumped=0; echo "backup: копія не вдалась, наступна спроба через ${BACKUP_INTERVAL_S} с" >&2; }
    if [ "${BACKUP_WAL:-0}" = 1 ]; then
        (
            [ "$dumped" = 1 ] || unset DRONEWATCH_HEARTBEAT_URL
            basebackup
        ) || echo "backup: базова копія не вдалась, наступна спроба через ${BACKUP_INTERVAL_S} с" >&2
    fi
    sleep "$BACKUP_INTERVAL_S" &
    wait $!
done
