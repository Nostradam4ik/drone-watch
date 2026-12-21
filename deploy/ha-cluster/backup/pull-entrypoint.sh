#!/bin/sh
# Друга машина: dronewatch-backup pull кожні PULL_INTERVAL_S секунд.
#   (без аргументів)   цикл; збій не зупиняє його: видно в логу, healthcheck і повідомленні
#   once               один забір зараз, код виходу від dronewatch-backup
set -eu

[ -n "${PULL_SOURCE:-}" ] || { echo "pull: змінна PULL_SOURCE не задана" >&2; exit 2; }
: "${PULL_INTERVAL_S:=3600}" "${PULL_SSH_PORT:=2222}" "${PULL_KEEP_DAYS:=30}" "${PULL_MAX_AGE_H:=26}"
: "${PULL_PITR:=0}" "${PULL_PITR_KEEP_DAYS:=14}"   # PULL_PITR=1: забирати ще wal/ і base/ (відновлення на мить)
case "$PULL_PITR" in 0|1) ;; *) echo "pull: PULL_PITR має бути 0 або 1" >&2; exit 2 ;; esac
trap 'exit 0' INT TERM

fetch() {
    if [ "$PULL_PITR" = 1 ]; then
        set -- --pitr --pitr-keep-days "$PULL_PITR_KEEP_DAYS"
    else
        set --
    fi
    dronewatch-backup pull --from "$PULL_SOURCE" --out /backups --ssh-key /keys/id --known-hosts /keys/known_hosts \
        --ssh-port "$PULL_SSH_PORT" --keep-days "$PULL_KEEP_DAYS" --max-age-hours "$PULL_MAX_AGE_H" "$@"
}

if [ "${1:-}" = once ]; then
    fetch
    exit $?
fi
while :; do
    fetch || echo "pull: не вдалось, наступна спроба через ${PULL_INTERVAL_S} с" >&2
    sleep "$PULL_INTERVAL_S" &
    wait $!
done
