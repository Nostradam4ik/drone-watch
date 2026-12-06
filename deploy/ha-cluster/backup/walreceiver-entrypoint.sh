#!/bin/sh
# Приймач безперервного архіву WAL. pg_receivewal тягне WAL з лідера через постійний слот dw_wal (кластер створює його сам, див.
# patroni.yml.tmpl) у tmpfs, а dronewatch-backup wal-ship шифрує кожен закритий сегмент age у /backups/wal. Відкритий сегмент (.partial) і
# відкритий текст існують лише в памʼяті. Після перезапуску з порожнім tmpfs pg_receivewal продовжує з позиції слота: дірки нема.
# pg_receivewal сам перепідключається (на нового лідера теж); тут контейнер завершується лише коли помер один із двох процесів.
set -eu

for v in WALRECV_DSN DW_WALRECV_PASSWORD BACKUP_RECIPIENT; do
    eval "[ -n \"\${$v:-}\" ]" || { echo "walreceiver: змінна $v не задана" >&2; exit 2; }
done
: "${WAL_SHIP_INTERVAL_S:=5}" "${WAL_SLOT:=dw_wal}"
in=/tmp/wal
install -d -m 0700 "$in"

# Слот мусить уже існувати (постійний слот Patroni): без нього pg_receivewal одразу падає, а не створює «звичайний», що зник би
# при перемиканні.
PGPASSWORD="$DW_WALRECV_PASSWORD" pg_receivewal -d "$WALRECV_DSN" --slot="$WAL_SLOT" -D "$in" --status-interval=10 &
rx=$!
env -u DW_WALRECV_PASSWORD dronewatch-backup wal-ship --in "$in" --out /backups/wal --recipient "$BACKUP_RECIPIENT" \
    --interval "$WAL_SHIP_INTERVAL_S" &
sh_pid=$!
trap 'kill "$rx" "$sh_pid" 2>/dev/null || true; exit 0' INT TERM

while kill -0 "$rx" 2>/dev/null && kill -0 "$sh_pid" 2>/dev/null; do
    sleep 2
done
echo "walreceiver: один із процесів завершився (pg_receivewal чи wal-ship), контейнер зупиняється" >&2
kill "$rx" "$sh_pid" 2>/dev/null || true
exit 1
