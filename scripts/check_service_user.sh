#!/bin/sh
# Сервіс у контейнері працює не під root, а під uid 10001, і стенд, створений старим образом (ключ HTTPS і журнал інцидентів
# належали root), після оновлення стартує сам: ключ переходить до сервісу без перевипуску CA, том incidents теж.
# Окремий compose-проєкт без опублікованих портів, тож поруч зі стендом, що вже працює, запускати можна. Потрібен Docker.
#   sh scripts/check_service_user.sh
set -eu
cd "$(dirname "$0")/.."

SERVICE_UID=10001
p="dwuser$$"
svc="$p-svc"
sandbox="$p-sandbox"
# Git Bash на Windows інакше підміняє шляхи контейнера (/data, /tls/...) на свої
dc() { MSYS_NO_PATHCONV=1 docker compose -p "$p" -f docker-compose.yml "$@"; }
dx() { MSYS_NO_PATHCONV=1 docker exec "$svc" "$@"; }
fail() { echo "check_service_user: ПРОВАЛ: $*" >&2; exit 1; }
ok() { echo "ok: $*"; }
cleanup() {
    docker rm -f "$svc" "$sandbox" >/dev/null 2>&1 || true
    dc down -v --rmi local --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

wait_healthy() {   # wait_healthy КОНТЕЙНЕР: healthcheck образу (HTTPS /api/health) пройшов; зупинився чи 120 с без успіху: провал
    tries=0
    while :; do
        state="$(docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' "$1")"
        case "$state" in
            "running healthy") return 0 ;;
            running*) ;;
            *) docker logs "$1" 2>&1 | tail -30 >&2; fail "$1 зупинився: $state" ;;
        esac
        tries=$((tries + 1))
        [ "$tries" -lt 60 ] || { docker logs "$1" 2>&1 | tail -30 >&2; fail "$1 не став healthy за 120 с ($state)"; }
        sleep 2
    done
}

dc build -q service

# 1. Старий стенд: ключ сервісу видано root (так генератор робив раніше), файли журналу теж належать root
dc run --rm -e HTTP_UID=0 certs >/dev/null
# через образ data-owner: у самого сервісу навіть root без можливостей ядра (cap_drop) не пише в чужу теку
dc run --rm --entrypoint sh data-owner -c 'touch /data/incidents.db && chown -R 0:0 /data'
ca_sum() { dc run --rm --no-deps --entrypoint sha256sum service /certs/ca.crt; }
before="$(ca_sum)"

# 2. Оновлення: на кожен `docker compose up` генератор і data-owner відпрацьовують раніше за сервіс
dc run --rm certs >/dev/null
dc run --rm data-owner
[ "$(ca_sum)" = "$before" ] || fail "генератор перевипустив CA (клієнти перестали б йому довіряти), а мав лише змінити власника"
ok "CA той самий"
key="$(dc run --rm --no-deps --entrypoint stat service -c %u:%a /tls/http.key)"
[ "$key" = "$SERVICE_UID:600" ] || fail "ключ HTTPS: власник і права $key, а треба $SERVICE_UID:600"
ok "ключ HTTPS належить сервісу ($key)"

# 3. Сервіс: читає ключ, відкриває журнал у /data, healthcheck по HTTPS проходить; процес не root
dc run -d --no-deps --name "$svc" service >/dev/null
wait_healthy "$svc"
ok "сервіс healthy"
[ "$(dx id -u)" = "$SERVICE_UID" ] || fail "процес сервісу працює не під uid $SERVICE_UID"
ok "процес сервісу: uid $SERVICE_UID"
db="$(dx stat -c %u /data /data/incidents.db | tr '\n' ' ')"
[ "$db" = "$SERVICE_UID $SERVICE_UID " ] || fail "том incidents: власники $db, а треба $SERVICE_UID"
ok "том incidents належить сервісу"

# 4. Пісочниця (demo-режим): файлова система лише для читання, журнал сеансу в /tmp (tmpfs)
dc run -d --no-deps --name "$sandbox" sandbox >/dev/null
wait_healthy "$sandbox"
ok "пісочниця healthy, журнал у /tmp"
