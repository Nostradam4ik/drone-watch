#!/bin/sh
# Сервіс у контейнері працює не під root, а під uid 10001, і стенд, створений старим образом (ключ HTTPS і журнал інцидентів
# належали root), після оновлення стартує сам: ключ переходить до сервісу без перевипуску CA, том incidents теж. Так само не під
# root працюють емулятор датчиків і Qdrant, а дані Qdrant, записані ще образом під root, після оновлення на місці.
# Окремий compose-проєкт без опублікованих портів, тож поруч зі стендом, що вже працює, запускати можна. Потрібен Docker.
#   sh scripts/check_service_user.sh
set -eu
cd "$(dirname "$0")/.."

SERVICE_UID=10001
p="dwuser$$"
OLD_QDRANT=qdrant/qdrant:v1.20.3   # так Qdrant стояв раніше: під root
qold="$p-qdrant-old"
svc="$p-svc"
sandbox="$p-sandbox"
# Git Bash на Windows інакше підміняє шляхи контейнера (/data, /tls/...) на свої
dc() { MSYS_NO_PATHCONV=1 docker compose -p "$p" -f docker-compose.yml "$@"; }
dx() { MSYS_NO_PATHCONV=1 docker exec "$svc" "$@"; }
fail() { echo "check_service_user: ПРОВАЛ: $*" >&2; exit 1; }
ok() { echo "ok: $*"; }
cleanup() {
    docker rm -f "$svc" "$sandbox" "$qold" >/dev/null 2>&1 || true
    dc --profile ai --profile demo-sensors --profile sandbox down -v --rmi local --remove-orphans >/dev/null 2>&1 || true
    docker volume rm "${p}_qdrant-data" >/dev/null 2>&1 || true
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
dc run -d --no-deps --use-aliases --name "$svc" service >/dev/null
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

# 5. Емулятор датчиків: не root, образ лише для читання, а події по HTTPS із перевіркою CA сервіс приймає
dc build -q emulator
who="$(dc run --rm --no-deps --entrypoint sh emulator -c 'id -u; touch /app/probe 2>/dev/null && echo writable || echo readonly' | tr '\n' ' ')"
[ "$who" = "65534 readonly " ] || fail "емулятор: uid і доступ до образу «$who», а треба «65534 readonly »"
ok "емулятор: uid 65534, образ лише для читання"
out="$(dc run --rm --no-deps emulator --url https://service:8000 --ca /certs/ca.crt --dashboard-user demo --scenario cross --duration 5 2>&1)" \
    || fail "емулятор завершився з помилкою: $out"
echo "$out" | grep -q 'надіслано [1-9][0-9]*, відхилено 0' || fail "сервіс не прийняв події емулятора: $out"
ok "події емулятора прийнято"

# 6. Qdrant. Старий стенд: образ під root створив том і записав у нього колекцію. Оновлення: `up` дає том користувачу образу
# (qdrant-owner), і Qdrant під uid 1000 читає старі дані, пише нові й робить знімок на файловій системі лише для читання
QPY='
import json, sys, time, urllib.request

def call(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request("http://127.0.0.1:6333" + path, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        raw = r.read()
    return json.loads(raw) if raw[:1] == b"{" else raw

for _ in range(60):
    try:
        call("GET", "/readyz")
        break
    except OSError:
        time.sleep(1)
else:
    sys.exit("qdrant не готовий за 60 с")
op, name = sys.argv[1], sys.argv[2]
if op == "write":
    call("PUT", f"/collections/{name}", {"vectors": {"size": 4, "distance": "Dot"}})
    points = [{"id": i, "vector": [i, 1, 0, 0], "payload": {"incident": f"inc-{i}"}} for i in (1, 2, 3)]
    call("PUT", f"/collections/{name}/points?wait=true", {"points": points})
if op == "snapshot":
    call("POST", f"/collections/{name}/snapshots?wait=true")
found = call("POST", f"/collections/{name}/points/scroll", {"limit": 10, "with_payload": True})["result"]["points"]
print(",".join(sorted(p["payload"]["incident"] for p in found)))
'
# qpy КОНТЕЙНЕР ДІЯ КОЛЕКЦІЯ: запит до Qdrant з його ж мережевого простору (порт назовні не публікується)
qpy() { MSYS_NO_PATHCONV=1 docker run --rm --network "container:$1" --entrypoint python "$p-service" -c "$QPY" "$2" "$3"; }
all="inc-1,inc-2,inc-3"

docker volume create --label "com.docker.compose.project=$p" --label com.docker.compose.volume=qdrant-data "${p}_qdrant-data" >/dev/null
MSYS_NO_PATHCONV=1 docker run -d --name "$qold" -v "${p}_qdrant-data:/qdrant/storage" "$OLD_QDRANT" >/dev/null
[ "$(qpy "$qold" write legacy)" = "$all" ] || fail "старий Qdrant не записав дані"
[ "$(MSYS_NO_PATHCONV=1 docker exec "$qold" stat -c %u /qdrant/storage)" = "0" ] || fail "том старого стенда мав належати root"
docker stop "$qold" >/dev/null
docker rm "$qold" >/dev/null
ok "старий стенд: колекція в томі root"

dc up -d qdrant >/dev/null
q="$(dc ps -q qdrant)"
[ "$(qpy "$q" read legacy)" = "$all" ] || { docker logs "$q" 2>&1 | tail -30 >&2; fail "після оновлення старих даних Qdrant нема"; }
ok "старі дані Qdrant на місці"
[ "$(qpy "$q" write fresh)" = "$all" ] || fail "Qdrant не пише нові дані"
[ "$(qpy "$q" snapshot legacy)" = "$all" ] || fail "Qdrant не робить знімок"
ok "Qdrant пише нові дані й робить знімок"
[ "$(MSYS_NO_PATHCONV=1 docker exec "$q" id -u)" = "1000" ] || fail "процес Qdrant працює не під uid 1000"
hard="$(docker inspect -f '{{.HostConfig.ReadonlyRootfs}} {{.HostConfig.CapDrop}} {{.HostConfig.SecurityOpt}}' "$q")"
[ "$hard" = "true [ALL] [no-new-privileges:true]" ] || fail "Qdrant без обмежень контейнера: $hard"
ok "Qdrant: uid 1000, лише читання, без можливостей ядра"

dc up -d --force-recreate qdrant >/dev/null
q="$(dc ps -q qdrant)"
[ "$(qpy "$q" read fresh)" = "$all" ] || fail "дані не пережили перестворення Qdrant"
ok "дані переживають перестворення"

# 7. Чиста установка: порожні томи. Qdrant стартує й пише, і в його журналі нема помилок через файлову систему лише для читання
dc --profile ai rm -sf qdrant qdrant-owner >/dev/null
docker volume rm "${p}_qdrant-data" "${p}_qdrant-snapshots" >/dev/null
dc up -d qdrant >/dev/null
q="$(dc ps -q qdrant)"
[ "$(qpy "$q" write first)" = "$all" ] || fail "на чистій установці Qdrant не пише"
[ "$(qpy "$q" snapshot first)" = "$all" ] || fail "на чистій установці Qdrant не робить знімок"
if docker logs "$q" 2>&1 | grep -Ei 'read-only file system|permission denied|panic'; then fail "Qdrant скаржиться в журналі"; fi
ok "чиста установка: Qdrant пише, журнал без відмов доступу"
