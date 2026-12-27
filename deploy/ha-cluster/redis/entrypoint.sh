#!/bin/sh
# Redis кластера: лише TLS (звичайного порту нема), пароль обов'язковий, реплікація теж по TLS. Конфіг пишеться ОДИН раз у /data
# (том): далі його переписує Sentinel при перемиканні master, і після перезапуску вузол піднімається з уже актуальною роллю.
set -eu

for v in NODE_IP REDIS_PASSWORD; do
    eval "[ -n \"\${$v:-}\" ]" || { echo "redis: змінна $v не задана" >&2; exit 1; }
done
case "$REDIS_PASSWORD" in *CHANGE_ME*) echo "redis: REDIS_PASSWORD це заповнювач CHANGE_ME з env.example, він публічний: задайте свій пароль" >&2; exit 1 ;; esac
case "$REDIS_PASSWORD" in
    *[!A-Za-z0-9_.-]*) echo "redis: пароль лише з символів A-Za-z0-9_.-" >&2; exit 1 ;;
esac

# Файл у томі пишеться один раз, тож новий пароль у .env його не міняє. Redis при перезаписі додає ще й sha256 пароля (рядок
# user default), і він діє навіть після зміни requirepass: шукаємо і заповнювач, і його хеш. Не прочитали файл: теж відмова.
if [ -s /data/redis.conf ]; then
    rc=0
    grep -q -e CHANGE_ME -e 442cbf3fdf0f24777036e660c32d6e4b5f7621231bff2754673c5a188a2f614a /data/redis.conf || rc=$?
    [ "$rc" -eq 1 ] || { echo "redis: у збереженому /data/redis.conf пароль-заповнювач CHANGE_ME (або файл не читається): див. README, зміна паролів" >&2; exit 1; }
fi

install -d -m 0700 -o redis -g redis /tmp/tls /data
for f in redis.crt redis.key ca.crt; do
    install -m 0600 -o redis -g redis "/certs/$f" "/tmp/tls/$f"
done

if [ ! -s /data/redis.conf ]; then
    umask 077
    cat > /data/redis.conf <<EOF
port 0
tls-port 6379
bind 0.0.0.0
protected-mode yes
tls-cert-file /tmp/tls/redis.crt
tls-key-file /tmp/tls/redis.key
tls-ca-cert-file /tmp/tls/ca.crt
tls-auth-clients no
tls-replication yes
requirepass "$REDIS_PASSWORD"
masterauth "$REDIS_PASSWORD"
replica-announce-ip $NODE_IP
replica-announce-port 6379
save ""
appendonly no
dir /data
EOF
    # REDIS_REPLICAOF: адреса початкового master (лише для другого вузла); далі роль веде Sentinel
    [ -z "${REDIS_REPLICAOF:-}" ] || echo "replicaof $REDIS_REPLICAOF 6379" >> /data/redis.conf
    chown redis:redis /data/redis.conf
fi

# gosu в образі redis:8 немає; setpriv (util-linux) скидає привілеї так само
exec setpriv --reuid=redis --regid=redis --init-groups redis-server /data/redis.conf
