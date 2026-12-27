#!/bin/sh
# Старт Patroni: приватні ключі копіюються з read-only монтування в каталог, який читає лише postgres (ключі на хості лишаються
# 0600 власника-оператора), конфіг збирається з шаблону змінними оточення (паролі в образ і в compose-файл не потрапляють).
set -eu

for v in CLUSTER_SCOPE NODE_NAME NODE_IP A_IP B_IP W_IP PG_SUPERUSER_PASSWORD PG_REPLICATION_PASSWORD DW_OWNER_PASSWORD DW_APP_PASSWORD; do
    eval "[ -n \"\${$v:-}\" ]" || { echo "patroni: змінна $v не задана" >&2; exit 1; }
done
for v in PG_SUPERUSER_PASSWORD PG_REPLICATION_PASSWORD DW_OWNER_PASSWORD DW_APP_PASSWORD DW_BACKUP_PASSWORD DW_WALRECV_PASSWORD; do
    val=""; eval "val=\${$v:-}"
    case "$val" in *CHANGE_ME*) echo "patroni: $v це заповнювач CHANGE_ME з env.example, він публічний: задайте свій пароль" >&2; exit 1 ;; esac
done
case "$PG_SUPERUSER_PASSWORD$PG_REPLICATION_PASSWORD" in
    *[!A-Za-z0-9_.-]*) echo "patroni: паролі лише з символів A-Za-z0-9_.- (вони йдуть у YAML без лапок)" >&2; exit 1 ;;
esac

# Машина копій: без BACKUP_IP правило pg_hba для dw_walrecv вказує на 127.0.0.1, тобто ззовні недосяжне.
: "${BACKUP_IP:=127.0.0.1}" "${WAL_SLOT_KEEP_MB:=10240}"
case "$BACKUP_IP" in *[!0-9.]*|"") echo "patroni: BACKUP_IP має бути адресою IPv4" >&2; exit 1 ;; esac
case "$WAL_SLOT_KEEP_MB" in *[!0-9]*|"") echo "patroni: WAL_SLOT_KEEP_MB має бути числом (МБ)" >&2; exit 1 ;; esac

install -d -m 0700 -o postgres -g postgres /tmp/tls
for f in pg.crt pg.key etcd.crt etcd.key ca.crt; do
    install -m 0600 -o postgres -g postgres "/certs/$f" "/tmp/tls/$f"
done
install -d -m 0700 -o postgres -g postgres /var/lib/postgresql/data

install -m 0600 -o postgres -g postgres /dev/null /tmp/patroni.yml
# Одинарні лапки навмисно: це перелік змінних для envsubst, а не підстановка оболонки.
# shellcheck disable=SC2016
envsubst '${CLUSTER_SCOPE} ${NODE_NAME} ${NODE_IP} ${A_IP} ${B_IP} ${W_IP} ${PG_SUPERUSER_PASSWORD} ${PG_REPLICATION_PASSWORD} ${BACKUP_IP} ${WAL_SLOT_KEEP_MB}' \
    < /opt/dw/patroni.yml.tmpl > /tmp/patroni.yml

exec gosu postgres /opt/patroni/bin/patroni /tmp/patroni.yml
