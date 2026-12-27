#!/bin/sh
# Приймач безперервного архіву WAL. pg_receivewal тягне WAL з лідера через постійний слот dw_wal (кластер створює його сам, див.
# patroni.yml.tmpl) у tmpfs, а dronewatch-backup wal-ship шифрує кожен закритий сегмент age у /backups/wal. Відкритий сегмент (.partial) і
# відкритий текст існують лише в памʼяті.
# Слот зсувається, щойно сегмент прийнято, тобто ДО шифрування: те, що ще в tmpfs, сервер уже може прибрати. Тому:
#   - зупинка контейнера спершу зупиняє приймання, потім шифрує все, що лишилось;
#   - якщо шифрування не вдається (повний диск), приймання зупиняється (WAL далі тримає слот), а контейнер чекає й не виходить;
#   - раптове вимкнення машини чи SIGKILL усе одно може забрати сегменти за останні секунди: перевірка покаже дірку.
set -eu

for v in WALRECV_DSN DW_WALRECV_PASSWORD BACKUP_RECIPIENT; do
    eval "[ -n \"\${$v:-}\" ]" || { echo "walreceiver: змінна $v не задана" >&2; exit 2; }
done
case "$DW_WALRECV_PASSWORD" in *CHANGE_ME*) echo "walreceiver: DW_WALRECV_PASSWORD це заповнювач CHANGE_ME з env.example, він публічний: задайте свій пароль" >&2; exit 2 ;; esac
: "${WAL_SHIP_INTERVAL_S:=5}" "${WAL_SLOT:=dw_wal}" "${WAL_IN:=/tmp/wal}"
install -d -m 0700 "$WAL_IN"

rx=""
# Слот мусить уже існувати (постійний слот Patroni): без нього pg_receivewal одразу падає, а не створює «звичайний», що зник би
# при перемиканні.
receive() {
    PGPASSWORD="$DW_WALRECV_PASSWORD" pg_receivewal -d "$WALRECV_DSN" --slot="$WAL_SLOT" -D "$WAL_IN" --status-interval=10 &
    rx=$!
}
halt() {
    [ -n "$rx" ] || return 0
    kill "$rx" 2>/dev/null || true
    wait "$rx" 2>/dev/null || true
    rx=""
}
ship() {
    env -u DW_WALRECV_PASSWORD dronewatch-backup wal-ship --in "$WAL_IN" --out /backups/wal --recipient "$BACKUP_RECIPIENT" --once
}

stop=""
trap 'stop=1' INT TERM
receive
while [ -z "$stop" ]; do
    died=""
    if [ -n "$rx" ] && ! kill -0 "$rx" 2>/dev/null; then died=1; rx=""; fi
    if ship; then
        if [ -n "$died" ]; then
            echo "walreceiver: pg_receivewal завершився, все прийняте збережено, контейнер зупиняється" >&2
            exit 1
        fi
        [ -n "$rx" ] || receive
    else
        [ -z "$rx" ] || echo "walreceiver: шифрування не вдається, приймання зупинено, доки не вдасться" >&2
        halt
    fi
    sleep "$WAL_SHIP_INTERVAL_S" &
    wait $! || true
done
halt
ship || echo "walreceiver: при зупинці не все вдалося зберегти: у ряді WAL може бути дірка" >&2
exit 0
