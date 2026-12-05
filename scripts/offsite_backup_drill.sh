#!/bin/sh
# Репетиція ДРУГОЇ копії на одній машині, без кластера: бойові compose-файли віддачі й забору, окремі проєкти й тимчасова мережа.
# 1) забір проходить; 2) з ключем забору НЕ можна виконати команду, записати, стерти, прочитати поза копіями чи прокинути порт;
# 3) підмінена на джерелі копія не перезаписує тутешню й дає збій; 4) чужий ключ машини копій відхиляється.
set -eu
export MSYS_NO_PATHCONV=1
cd "$(dirname "$0")/../deploy/ha-cluster/backup"
D="$(pwd)/offsite-drill"
NET=dwoff-drill
fail() { echo "drill: ПРОВАЛ: $*" >&2; exit 1; }
step() { echo "== $*"; }

export A_IP=unused B_IP=unused DW_BACKUP_PASSWORD=unused BACKUP_RECIPIENT=unused
export EXPORT_BIND=127.0.0.1 EXPORT_PORT=12222 PULL_SOURCE=dwexport@export: PULL_SSH_PORT=2222
export PULL_SSH_KEY=./offsite-drill/id PULL_KNOWN_HOSTS=./offsite-drill/known_hosts PULL_PUBLIC_KEY=unset PULL_KEEP_DAYS=30 PULL_MAX_AGE_H=26
export PULL_NOTIFY_URL= PULL_HEARTBEAT_URL=

# порожній --env-file: справжній .env оператора (і його адреси сповіщень) репетиція не читає
src() { docker compose --env-file offsite-drill/empty.env -p dwdrill-src -f docker-compose.backup.yml -f docker-compose.export.yml -f offsite-drill/net.yml "$@"; }
dst() { docker compose --env-file offsite-drill/empty.env -p dwdrill-pull -f docker-compose.pull.yml -f offsite-drill/net.yml "$@"; }
cleanup() {
    dst down -v >/dev/null 2>&1 || true
    src down -v >/dev/null 2>&1 || true
    docker network rm "$NET" >/dev/null 2>&1 || true
    rm -rf "$D"
}

mkdir -p "$D"
: > "$D/empty.env"
: > "$D/id"
: > "$D/known_hosts"
printf 'networks:\n  default:\n    name: %s\n    external: true\n' "$NET" > "$D/net.yml"
cleanup_done() { code=$?; cleanup; exit "$code"; }
dst down -v >/dev/null 2>&1 || true
src down -v >/dev/null 2>&1 || true
docker network rm "$NET" >/dev/null 2>&1 || true
trap cleanup_done EXIT
docker network create "$NET" >/dev/null

step "образи й одноразовий ключ забору"
docker build -q -f Dockerfile -t dw-backup:16 ../../.. >/dev/null
src build -q export >/dev/null
# 0644: у контейнері забору ключ читає uid 999, а власник файла тут інший (на справжній машині: chown 999 і chmod 600)
docker run --rm --user 0 -v "$D:/d" --entrypoint sh dw-backup:16 -c \
    'rm /d/id && ssh-keygen -q -t ed25519 -N "" -C drill -f /d/id && chmod 0644 /d/id /d/id.pub'
PULL_PUBLIC_KEY="$(cat "$D/id.pub")"
export PULL_PUBLIC_KEY

step "віддача з однією копією"
src up -d --no-deps export >/dev/null 2>&1 || fail "віддача не піднялась"
name=dronewatch-20260101T000000000000Z.dump.age
seed() {   # seed ВМІСТ [НАЗВА]: копія й опис, як їх лишає dronewatch-backup run
    docker run --rm -v dwdrill-src_dw-backups:/backups -e BODY="$1" -e NAME="${2:-$name}" --entrypoint python3 dw-backup:16 -c '
import hashlib, json, os, pathlib, time
body, name = os.environ["BODY"].encode(), os.environ["NAME"]
out = pathlib.Path("/backups")
(out / name).write_bytes(body)
(out / (name + ".json")).write_text(json.dumps({"file": name, "created": time.time(), "suspect": False, "size": len(body),
                                                "sha256": hashlib.sha256(body).hexdigest()}))
(out / name).chmod(0o600)'
}
seed "age-encryption.org/v1 drill"
t=0
until line="$(src exec -T export cat /hostkeys/known_hosts.line 2>/dev/null)" && [ -n "$line" ]; do
    t=$((t + 1)); [ "$t" -le 30 ] || fail "віддача не готова: $(src logs export 2>&1 | tail -5)"; sleep 1
done
echo "$line" | tr -d '\r' | sed 's/\[АДРЕСА\]:ПОРТ/[export]:2222/' > "$D/known_hosts"

step "забір"
dst run --rm pull once || { src logs export | tail -20; fail "забір не вдався"; }
dst run --rm --entrypoint dronewatch-backup pull check --pulled --out /backups || fail "check --pulled"
sum() { dst run --rm --entrypoint sha256sum pull "/backups/$name" | cut -d' ' -f1; }
before="$(sum)"
dst run --rm pull once 2>/dev/null | grep -q "нових копій 0" || fail "повторний забір без нових копій"

step "що НЕ можна з ключем забору"
# кожна спроба мусить провалитись; те, що сам ключ і звʼязок робочі, показав забір вище
attack() {
    if dst run --rm --entrypoint sh pull -c '
        set -u
        S="ssh -p 2222 -i /keys/id -o UserKnownHostsFile=/keys/known_hosts -o StrictHostKeyChecking=yes -o BatchMode=yes"
        H=dwexport@export
        echo x > /tmp/x; mkdir -p /tmp/empty
        '"$2" >/dev/null 2>&1; then fail "з ключем забору вдалося: $1"; fi
    echo "   відмовлено: $1"
}
attack "виконати команду" 'timeout 20 $S $H id | grep -q uid='
attack "записати файл" 'timeout 20 rsync -e "$S" /tmp/x $H:'
attack "стерти копії" 'timeout 20 rsync -r --delete -e "$S" /tmp/empty/ $H:'
attack "забрати зі стиранням джерела" 'timeout 20 rsync -r --remove-source-files -e "$S" $H:./ /tmp/got/'
attack "прочитати /etc/passwd" 'timeout 20 rsync -e "$S" $H:/etc/passwd /tmp/p; test -s /tmp/p'
attack "вийти з каталогу через .." 'timeout 20 rsync -e "$S" $H:../etc/passwd /tmp/p; test -s /tmp/p'
attack "прокинути порт" 'echo | timeout 20 $S -W 127.0.0.1:2222 $H | grep -q SSH-'
left="$(src exec -T export ls /backups | tr -d '\r' | sort | tr '\n' ' ')"
[ "$left" = "$name $name.json " ] || fail "вміст джерела змінився: $left"

step "нечитний файл на джерелі не губить решту"
locked=dronewatch-20260101T000001000000Z.dump.age
fresh=dronewatch-20260101T000002000000Z.dump.age
seed "locked" "$locked"
seed "age-encryption.org/v1 fresh" "$fresh"
docker run --rm -v dwdrill-src_dw-backups:/backups --entrypoint chmod dw-backup:16 000 "/backups/$locked"
if dst run --rm pull once >/dev/null 2>&1; then fail "нечитний файл на джерелі, а збою немає"; fi
dst run --rm --entrypoint test pull -f "/backups/$fresh.json" || fail "нова копія не прийнята через сусідній нечитний файл"
docker run --rm -v dwdrill-src_dw-backups:/backups --entrypoint rm dw-backup:16 -f "/backups/$locked" "/backups/$locked.json"

step "підміна копії на джерелі"
seed "ransom: your backups are mine now"
if dst run --rm pull once; then fail "підмінену копію прийнято без збою"; fi
[ "$(sum)" = "$before" ] || fail "тутешню копію перезаписано"

step "чужий ключ машини копій"
docker run --rm --user 0 -v "$D:/d" --entrypoint sh dw-backup:16 -c \
    'ssh-keygen -q -t ed25519 -N "" -f /d/other && awk "{print \"[export]:2222 \" \$1 \" \" \$2}" /d/other.pub > /d/known_hosts'
out="$(dst run --rm pull once 2>&1)" && fail "забір із чужим ключем машини копій пройшов"
echo "$out" | grep -qi "host key" || fail "збій, але не через ключ машини копій: $out"

echo "drill: УСПІХ: забір, заборони ключа, підміна й чужий ключ перевірені"
