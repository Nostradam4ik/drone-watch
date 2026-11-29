# Кластер Drone Watch: два вузли даних і свідок

Автоматичне перемикання без split-brain на **двох VPS (A, B) плюс третя крихітна машина-свідок (W)**, усе своє: PostgreSQL під
Patroni, etcd, Redis із Sentinel, MQTT-брокер на кожному вузлі й копія сервісу на кожному вузлі. Дизайн і рішення:
`docs/superpowers/specs/2026-11-24-ha-v2-postgres-design.md`. Кластер з двох машин безпечно перемикатися автоматично не може:
Patroni (etcd) і Sentinel вирішують більшістю голосів, тож їх три. Свідок не тримає даних, лише два службових процеси.

```
 VPS-A (node-a)             VPS-B (node-b)             W (witness)
 service + mosquitto        service + mosquitto
 Patroni + PostgreSQL <---> Patroni + PostgreSQL        (даних нема)
 Redis  <----------------> Redis
 etcd   <----------------> etcd   <----------------->  etcd
 Sentinel <--------------> Sentinel <--------------->  Sentinel
```

## Що де слухає
- **Адреса WireGuard (`NODE_IP`)**: etcd 2379/2380, PostgreSQL 5432, Patroni 8008, Redis 6379, Sentinel 26379. Назовні не видно.
- **Публічна адреса (`PUBLIC_BIND`)**: MQTT-брокер 8883 (датчики) і HTTPS сервісу 8000 (дашборд). Більше нічого.
- Порти публікуються лише за обов'язковою змінною (`${NODE_IP:?...}`): без неї compose відмовляє, а не відкриває порт усім.
- TLS скрізь: etcd із взаємною автентифікацією сертифікатами, PostgreSQL лише `hostssl` із `scram-sha-256`, Redis/Sentinel лише TLS
  і пароль, Patroni REST вимагає клієнтський сертифікат. Нічого не працює без TLS.

## Розгортання (одноразово)
1. **WireGuard** між трьома машинами (mesh): кожна має адресу з приватної підмережі, наприклад A `10.10.0.1`, B `10.10.0.2`,
   W `10.10.0.3`; у `AllowedIPs` кожного піра лише адреси інших двох. Фаєрвол: порт WireGuard (UDP) і публічні 8883, 8000 назовні,
   усе інше лише з інтерфейсу `wg0`. Приклад `[Interface]` вузла A: `Address = 10.10.0.1/24`, `ListenPort = 51820`, `PrivateKey = ...`;
   `[Peer]` для B і W: `PublicKey`, `Endpoint = <публічна адреса>:51820`, `AllowedIPs = 10.10.0.2/32` (відповідно `.3/32`),
   `PersistentKeepalive = 25`.
2. **Сертифікати** (на довіреній машині): `A_IP=10.10.0.1 B_IP=10.10.0.2 W_IP=10.10.0.3 A_PUBLIC_SAN=DNS:a.example.org
   B_PUBLIC_SAN=DNS:b.example.org sh gen-certs.sh`. Це `certs/ca/ca.key` (тримати **офлайн**), `certs/node-a`, `certs/node-b`,
   `certs/witness`. На кожну машину скопіювати лише її каталог як `./certs` (поруч із compose-файлом); ключі `0600`.
3. **Змінні**: `cp env.example .env`, `chmod 600 .env`, заповнити. Паролі згенерувати (`openssl rand -hex 24`), однакові на всіх машинах;
   `NODE_NAME`/`NODE_IP`/`MQTT_USER` різні (див. коментарі в `env.example`); на node-b `REDIS_REPLICAOF=<A_IP>`.
4. **Брокер** (на кожному вузлі): `cp mosquitto/acl.example mosquitto/acl`; у `mosquitto/passwd` логіни датчиків і сервісу
   (`dronewatch-keygen --mosquitto ІМ'Я ПАРОЛЬ`). Власний логін копії сервісу: на node-a `dronewatch-service`, на node-b
   `dronewatch-service-2` (брокер ставить client_id = логін, тож спільний логін вибивав би одну копію іншою).
5. **Конфіг сервісу**: `config.cluster.yaml` це `deploy/config.yaml` плюс блоки `storage`, `ha`, `redis`. Замініть адреси `10.10.0.x`,
   демо-користувача дашборда й ключі датчиків на свої (`dronewatch-keygen`).

## Порядок запуску
```sh
# 1. свідок (W):
docker compose -f docker-compose.witness.yml --env-file .env up -d
# 2. вузол A, далі вузол B (etcd кластер збереться, коли підніметься більшість):
docker compose -f docker-compose.node.yml --env-file .env up -d --build etcd postgres redis sentinel
# 3. перевірка кластера: один лідер PostgreSQL, Redis master і три Sentinel
docker compose -f docker-compose.node.yml exec postgres /opt/patroni/bin/patronictl -c /tmp/patroni.yml list
docker compose -f docker-compose.node.yml exec sentinel redis-cli --tls --cacert /certs/ca.crt -p 26379 -a "$REDIS_PASSWORD" sentinel master dw
```
Patroni на першому вузлі створює ролі `dw_owner` (власник схеми, DDL) і `dw_app` (робоча роль сервісу) та БД `dronewatch`.

## Схема й дані
Під **`dw_owner`** (не `dw_app`: у нього немає права DDL) з будь-якої машини, що бачить PostgreSQL:
```sh
export DRONEWATCH_PG_PASSWORD="$DW_OWNER_PASSWORD"
DSN='postgresql://dw_owner@10.10.0.1:5432,10.10.0.2:5432/dronewatch?sslmode=verify-full&target_session_attrs=read-write'
dronewatch-db-migrate --dsn "$DSN" --init                       # порожня схема (нове розгортання)
dronewatch-db-migrate --dsn "$DSN" --from incidents.db          # або перенести існуючий журнал із SQLite (замість --init)
psql "$DSN" -f postgres-roles.sql                                # права dw_app: дописування в журнал дій, жодного UPDATE/DELETE
# (задайте пароль dw_app, якщо ролі створено не Patroni: ALTER ROLE dw_app PASSWORD '...';)
```
Потім на обох вузлах: `docker compose -f docker-compose.node.yml --env-file .env up -d --build service`. Одна копія стає лідером
(оренда й epoch у PostgreSQL), друга резервом. Перевірка: `/readyz` (лідер 200, резерв 503), `/api/health` (`ha`, `storage.ok`),
`dronewatch-audit --verify --dsn "$DSN"`. Балансувальник чи DNS має дивитися на `/readyz`.

## Датчики
Датчик публікує кожне вимірювання **в обидва брокери** (A і B). Тоді смерть вузла разом із його брокером не лишає систему без
вхідних подій, а резерв бачить потік напряму. Дублі безпечні (рушій їх переживає без зайвих треків і тривог).

## Що варто знати
- **Реплікація не резервна копія.** Видалений запис зникає й на репліці. Налаштуйте окремі копії: розділ «Резервні копії».
- **Синхронна реплікація без `strict`** (`synchronous_mode: true`, `synchronous_mode_strict: false`): при смерті репліки master пише
  далі, але якщо потім помре й він, кілька останніх записів можуть зникнути. `strict: true` відмовляв би у записі без репліки
  (тривоги лишалися б на екрані, у журнал не йшли). Змінюється в `patroni/patroni.yml.tmpl`.
- **Перемикання PostgreSQL ≈ 20 с** (`ttl: 20`); втрата синхронної репліки зупиняє запис ще на ≈ 10-25 с, поки Patroni її не прибере; Redis ≈ 5-15 с. Redis недоступний: вхід у дашборд дає 503 (fail-closed), запис
  тривог не зачеплений. PostgreSQL недоступний: сканування триває, тривоги на екрані й дописуються після повернення БД.
- **Втрата свідка**: кворум 2 з 3 лишається, усе працює; втрата ще одного вузла залишає систему без перемикання (як і мало бути).
- **`ca.key` офлайн**: він потрібен лише для сертифіката новому вузлу. Перевипуск сертифікатів = нові файли в `./certs` і перезапуск.
- Паролі лише з `A-Za-z0-9_.-` (вони йдуть у конфіги без лапок; entrypoint відмовляє на інших символах).

## Резервні копії

Окрема машина **поза кластером** (не A, не B і не свідок) раз на добу робить `pg_dump` з поточного master. Копія зараховується,
лише якщо: її вдалося **відновити** в одноразовий PostgreSQL усередині контейнера; ланцюжок журналу дій цілий; журнал і таблиці
інцидентів **продовжують** попередню копію. Далі вона шифрується `age` і зберігається. Відкритий дамп і відновлені дані живуть
лише в памʼяті (tmpfs). Дамп вважається **недовіреним**: пробне відновлення й перевірка входять під одноразовою роллю без
жодних привілеїв, тож код, покладений у базу зламаним кластером, не отримує прав на машині копій.

**Що це не робить.** Це знімки за розкладом, а не безперервний архів WAL: після аварії втрачається все, записане після останньої
копії (типово до доби; частіше: `BACKUP_INTERVAL_S`). Копії лежать на тій самій машині копій: другу копію деінде (інший
провайдер, офлайн-диск) налаштуйте самі, файли вже зашифровані. Повідомлень нікуди не надсилається: стан видно лише в healthcheck
і логу, тож повісьте на них свій моніторинг.

### Налаштування
1. **Ключ** на довіреній машині (НЕ на машині копій): `age-keygen -o dw-backup.key`. Файл ключа тримайте **офлайн**, у двох
   місцях: без нього копії не відновити. Відкритий ключ (`age1...`, `age-keygen -y dw-backup.key`) піде на машину копій.
2. **Пароль ролі** `DW_BACKUP_PASSWORD` у `.env` вузлів A і B **до першого запуску кластера**: тоді Patroni створить роль
   `dw_backup` (лише читання). Для вже розгорнутого кластера, на лідері під `postgres`:
   ```sql
   CREATE ROLE dw_backup LOGIN PASSWORD '...';
   GRANT pg_read_all_data TO dw_backup;
   \c dronewatch
   GRANT CONNECT ON DATABASE dronewatch TO dw_backup;
   ```
   і додайте правило `hostssl dronewatch dw_backup 0.0.0.0/0 scram-sha-256` в `pg_hba` обох вузлів (`patronictl edit-config`,
   ключ `postgresql.pg_hba`, повний список правил із `patroni/patroni.yml.tmpl`). Не задавайте цій ролі
   `default_transaction_read_only`: підключення з `target_session_attrs=read-write` її тоді відкидає.
3. **Машина копій**: додайте її піром у WireGuard (A і B мають її в `AllowedIPs`; їй потрібен лише порт 5432 вузлів). Скопіюйте
   репозиторій і `certs/ca/ca.crt` (лише сертифікат, **не** `ca.key`) як `backup/ca.crt`. У `backup/.env` (`chmod 600`):
   `A_IP`, `B_IP`, `DW_BACKUP_PASSWORD`, `BACKUP_RECIPIENT`; за потреби `BACKUP_INTERVAL_S` (86400), `BACKUP_KEEP` (14),
   `BACKUP_MAX_AGE_H` (26; тримайте трохи більшим за інтервал), `BACKUP_TMPFS_SIZE` (1g; має вмістити ≈ 2 розміри бази + 50 МБ).
4. Запуск з `deploy/ha-cluster/backup`: `docker compose -f docker-compose.backup.yml --env-file .env up -d --build`.
   Перша копія робиться одразу. Перевірте: `docker compose -f docker-compose.backup.yml logs backup` має рядок `OK: ...`.

### Нагляд
Контейнер **unhealthy** = немає свіжої доброї копії (застаріла, підозріла чи файл пошкоджений). Те саме вручну:
`docker compose -f docker-compose.backup.yml exec backup dronewatch-backup check --out /backups`.

### Тривога «підозріла копія»
Якщо в логу `ЗБІЙ КОПІЇ: ... журнал ...`, то записи зникли, переписані чи ланцюжок зламаний. **Вважайте це можливим втручанням**,
доки не доведено інше. Такий стан збережено як `*-suspect.dump.age`, старі добрі копії не видаляються, і наступні копії теж
порівнюються з останньою доброю, тож тривога не зникає сама. Лише коли причина зʼясована й законна (наприклад, базу відновили зі
старішої копії):
`docker compose -f docker-compose.backup.yml run --rm backup once --accept-history-change`. Зламаний ланцюжок цим не приймається.
Підозрілі копії не прибираються автоматично: якщо тривога триває довго, стежте за місцем на диску.

### Відновлення
Перевірено репетицією на `sim` (`sh scripts/ha_backup_drill.sh`), на справжніх серверах не перевірялось.
1. Заберіть потрібний `*.dump.age` (`docker compose ... cp backup:/backups/ІМʼЯ .`) і на машині з приватним ключем:
   `age -d -i dw-backup.key -o copy.dump ІМʼЯ.dump.age`. `copy.dump` не зашифрований: після відновлення видаліть.
2. Зупиніть `service` на обох вузлах.
3. На вузлі-лідері PostgreSQL (`patronictl list`); стара база **не видаляється**, а перейменовується.
   **Не відновлюйте дамп під `postgres`** (і `--role` не допомагає: код усередині дампа сам повертає собі права). Якщо причина
   відновлення це злам, у копії може бути чужий код: під суперкористувачем він отримав би сервер. Тому під `postgres` лише готуємо
   порожню базу, а дамп і права завантажуємо, **увійшовши** під `dw_owner`:
   ```sh
   set -a; . ./.env; set +a
   dc() { docker compose -f docker-compose.node.yml --env-file .env "$@"; }
   OWNER_CONN="host=$NODE_IP dbname=dronewatch user=dw_owner sslmode=verify-full sslrootcert=/tmp/tls/ca.crt"
   dc exec -T postgres psql -U postgres -h /var/run/postgresql -d postgres -v old=dronewatch_old < backup/restore-prepare.sql
   dc cp copy.dump postgres:/tmp/copy.dump
   dc exec -T -e PGPASSWORD="$DW_OWNER_PASSWORD" postgres pg_restore --exit-on-error --no-owner --no-privileges -d "$OWNER_CONN" /tmp/copy.dump
   dc exec -T -e PGPASSWORD="$DW_OWNER_PASSWORD" postgres psql "$OWNER_CONN" -v ON_ERROR_STOP=1 < postgres-roles.sql
   dc exec -T -u 0 postgres rm /tmp/copy.dump
   ```
   Після зламу копія, зроблена вже зі зламаної бази, може містити чужі тригери чи функції: беріть копію, старішу за злам, і
   перегляньте її зміст (`pg_restore -l copy.dump`): там мають бути лише таблиці застосунку й функція `audit_log_immutable`.
4. Запустіть `service` на обох вузлах. Перевірте `/readyz`, вхід у дашборд і `dronewatch-audit --verify --dsn "$DSN"`.
5. Якщо відновлена копія **старіша** за останню на машині копій, наступна копія здійме тривогу (так і має бути): один раз
   запустіть її з `--accept-history-change`. Стару базу `dronewatch_old` приберіть, коли переконаєтесь, що вона не потрібна.

**Раз на кілька місяців** відновіть свіжу копію зі своїм офлайн-ключем на окремому стенді. Щоденне пробне відновлення доводить,
що дамп цілий, але не те, що ваш приватний ключ на місці й відкриває файли.

## Репетиція на одній машині (sim)
`sim/` піднімає всі три «машини» на одному хості в мережі `10.77.0.0/24` (кожна це контейнер-тримач мережевого простору, а її процеси
живуть у тому ж просторі, тож бачать одну адресу, як на справжньому VPS). Конфіги ті самі, що у справжньому розгортанні. Секрети
(паролі БД і Redis, ключі датчиків, користувач дашборда, логіни брокера) генеруються випадково при першому запуску в `sim/.env`
і `sim/*`; публічних демо-секретів тут нема: кластерний режим відмовив би на них.

```sh
sh deploy/ha-cluster/sim/sim.sh up       # сертифікати, секрети, кластер, схема, сервіси (перший запуск збирає образи)
sh deploy/ha-cluster/sim/sim.sh status   # лідер PostgreSQL, master Redis, ролі копій (https://127.0.0.1:8101 і :8102)
sh scripts/ha_failover_drill.sh kill-leader | kill-pg-master | kill-redis-master | isolate-node-a | kill-witness
sh scripts/ha_backup_drill.sh            # копія + відновлення кластера з неї
sh deploy/ha-cluster/sim/sim.sh down
```
Сценарій міряє секунди до відновлення ПОВНОГО шляху запису (успішний вхід адміна пише рядок журналу дій у PostgreSQL), стежить, щоб
обидві копії ніколи не були лідерами одночасно, і наприкінці перевіряє ланцюжок журналу дій у PostgreSQL та відсутність дублів тривог.
Ліміт відновлення: `lease_ttl_s * 4 + 30` = 54 с. Код виходу 0 лише при успіху.

Виміряно на стенді (Docker Desktop, 2026-11-24; на справжніх VPS буде довше на час мережевих затримок), секунд до відновлення запису:
`kill-leader` 7, `kill-pg-master` 18, `kill-redis-master` 8, `isolate-node-a` 37 (лідер сервісу ізольований разом із вузлом), `kill-witness`
без перерви (40 с роботи без свідка, лідер той самий). Усі п'ять завершилися кодом 0: split-brain не помічено, ланцюжок журналу
дій у PostgreSQL цілий, дублів тривог нема. Де «37»: до ~25 с з них це не збій сервісу, а синхронна реплікація: поки Patroni не
прибере втрачену синхронну репліку зі `synchronous_standby_names`, master не підтверджує записи.
