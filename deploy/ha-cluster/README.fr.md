# Cluster Drone Watch : deux nœuds de données et un témoin

*[English version](README.md)*

Basculement automatique sans split-brain sur **deux VPS (A, B) plus une troisième petite machine témoin (W)**, entièrement
auto-hébergé : PostgreSQL sous Patroni, etcd, Redis avec Sentinel, un broker MQTT sur chaque nœud et une copie du service sur
chaque nœud. Un cluster de deux machines
ne peut pas basculer automatiquement et sans risque : Patroni (etcd) et Sentinel décident à la majorité des voix, ils sont donc
trois. Le témoin ne détient aucune donnée, seulement deux processus de service.

```
 VPS-A (node-a)             VPS-B (node-b)             W (témoin)
 service + mosquitto        service + mosquitto
 Patroni + PostgreSQL <---> Patroni + PostgreSQL        (aucune donnée)
 Redis  <----------------> Redis
 etcd   <----------------> etcd   <----------------->  etcd
 Sentinel <--------------> Sentinel <--------------->  Sentinel
```

## Ce qui écoute où
- **Adresse WireGuard (`NODE_IP`)** : etcd 2379/2380, PostgreSQL 5432, Patroni 8008, Redis 6379, Sentinel 26379. Invisible de
  l'extérieur.
- **Adresse publique (`PUBLIC_BIND`)** : le broker MQTT 8883 (capteurs) et le HTTPS du service 8000 (tableau de bord). Rien
  d'autre.
- Les ports ne sont publiés que par une variable obligatoire (`${NODE_IP:?...}`) : sans elle compose refuse de démarrer au lieu
  d'ouvrir le port à tout le monde.
- TLS partout : etcd avec authentification mutuelle par certificats, PostgreSQL uniquement `hostssl` avec `scram-sha-256`,
  Redis/Sentinel uniquement TLS et mot de passe, l'API REST de Patroni exige un certificat client. Rien ne fonctionne sans TLS.

## Déploiement (une seule fois)
1. **WireGuard** entre les trois machines (mesh) : chacune a une adresse d'un sous-réseau privé, par exemple A `10.10.0.1`,
   B `10.10.0.2`, W `10.10.0.3` ; dans les `AllowedIPs` de chaque pair, seulement les adresses des deux autres. Pare-feu : le port
   WireGuard (UDP) et les ports publics 8883, 8000 ouverts vers l'extérieur, tout le reste uniquement depuis l'interface `wg0`.
   Exemple de `[Interface]` du nœud A : `Address = 10.10.0.1/24`, `ListenPort = 51820`, `PrivateKey = ...` ; `[Peer]` pour B et W :
   `PublicKey`, `Endpoint = <adresse publique>:51820`, `AllowedIPs = 10.10.0.2/32` (respectivement `.3/32`),
   `PersistentKeepalive = 25`.
2. **Certificats** (sur une machine de confiance) : `A_IP=10.10.0.1 B_IP=10.10.0.2 W_IP=10.10.0.3 A_PUBLIC_SAN=DNS:a.example.org
   B_PUBLIC_SAN=DNS:b.example.org sh gen-certs.sh`. On obtient `certs/ca/ca.key` (à garder **hors ligne**), `certs/node-a`,
   `certs/node-b`, `certs/witness`. Copiez sur chaque machine uniquement son propre répertoire, sous le nom `./certs` (à côté du
   fichier compose) ; clés en `0600`. Sur les nœuds de données, le service tourne sous l'uid 10001, pas sous root : donnez-lui sa
   clé avec `sudo chown 10001:10001 certs/http.key` (un cluster installé avant ce changement le fait une fois avant la mise à
   jour).
3. **Variables** : `cp env.example .env`, `chmod 600 .env`, remplissez-le. Générez les mots de passe (`openssl rand -hex 24`),
   identiques sur toutes les machines ; `NODE_NAME`/`NODE_IP`/`MQTT_USER` diffèrent (voir les commentaires de `env.example`) ; sur
   node-b `REDIS_REPLICAOF=<A_IP>`.
4. **Broker** (sur chaque nœud) : `cp mosquitto/acl.example mosquitto/acl` ; dans `mosquitto/passwd`, les identifiants des
   capteurs et du service (`dronewatch-keygen --mosquitto NOM MOTDEPASSE`). Chaque copie du service a son propre identifiant :
   `dronewatch-service` sur node-a, `dronewatch-service-2` sur node-b (le broker prend l'identifiant comme client_id, un
   identifiant commun ferait donc qu'une copie évince l'autre).
5. **Configuration du service** : `config.cluster.yaml` est `deploy/config.yaml` plus les blocs `storage`, `ha` et `redis`.
   Remplacez les adresses `10.10.0.x`, l'utilisateur de démonstration du tableau de bord et les clés des capteurs par les vôtres
   (`dronewatch-keygen`).

## Ordre de démarrage
```sh
# 1. témoin (W) :
docker compose -f docker-compose.witness.yml --env-file .env up -d
# 2. nœud A, puis nœud B (le cluster etcd se forme dès que la majorité est démarrée) :
docker compose -f docker-compose.node.yml --env-file .env up -d --build etcd postgres redis sentinel
# 3. vérification du cluster : un leader PostgreSQL, un master Redis et trois Sentinel
docker compose -f docker-compose.node.yml exec postgres /opt/patroni/bin/patronictl -c /tmp/patroni.yml list
docker compose -f docker-compose.node.yml exec sentinel redis-cli --tls --cacert /certs/ca.crt -p 26379 -a "$REDIS_PASSWORD" sentinel master dw
```
Sur le premier nœud, Patroni crée les rôles `dw_owner` (propriétaire du schéma, DDL) et `dw_app` (rôle de travail du service) et
la base `dronewatch`.

## Schéma et données
Avec **`dw_owner`** (pas `dw_app` : il n'a pas le droit DDL), depuis toute machine qui voit PostgreSQL :
```sh
export DRONEWATCH_PG_PASSWORD="$DW_OWNER_PASSWORD"
DSN='postgresql://dw_owner@10.10.0.1:5432,10.10.0.2:5432/dronewatch?sslmode=verify-full&target_session_attrs=read-write'
dronewatch-db-migrate --dsn "$DSN" --init                       # schéma vide (nouveau déploiement)
dronewatch-db-migrate --dsn "$DSN" --from incidents.db          # ou transférer un journal SQLite existant (au lieu de --init)
psql "$DSN" -f postgres-roles.sql                                # droits de dw_app : ajout au journal d'audit, aucun UPDATE/DELETE
# (définissez le mot de passe de dw_app si les rôles n'ont pas été créés par Patroni : ALTER ROLE dw_app PASSWORD '...';)
```
Ensuite sur les deux nœuds : `docker compose -f docker-compose.node.yml --env-file .env up -d --build service`. Une copie devient
leader (bail et epoch dans PostgreSQL), l'autre secours. Vérification : `/readyz` (leader 200, secours 503), `/api/health` (`ha`,
`storage.ok`), `dronewatch-audit --verify --dsn "$DSN"`. L'équilibreur de charge ou le DNS doit suivre `/readyz`.

## Capteurs
Un capteur publie chaque mesure **vers les deux brokers** (A et B). Ainsi la mort d'un nœud avec son broker ne prive pas le
système d'événements entrants, et le secours voit le flux directement. Les doublons sont sans danger (le moteur les absorbe sans
pistes ni alertes en trop).

## Bon à savoir
- **La réplication n'est pas une sauvegarde.** Un enregistrement supprimé disparaît aussi sur la réplique. Mettez en place des
  sauvegardes séparées : voir « Sauvegardes ».
- **Réplication synchrone sans `strict`** (`synchronous_mode: true`, `synchronous_mode_strict: false`) : si la réplique meurt, le
  master continue d'écrire, mais s'il meurt ensuite à son tour, les derniers enregistrements peuvent être perdus. `strict: true`
  refuserait d'écrire sans réplique (les alertes resteraient à l'écran sans atteindre le journal). Se change dans
  `patroni/patroni.yml.tmpl`.
- **Le basculement PostgreSQL dure environ 20 s** (`ttl: 20`) ; la perte de la réplique synchrone arrête l'écriture environ
  10-25 s de plus, le temps que Patroni la retire ; Redis environ 5-15 s. Redis indisponible : la connexion au tableau de bord
  renvoie 503 (fail-closed), l'enregistrement des alertes n'est pas touché. PostgreSQL indisponible : l'analyse continue, les
  alertes restent à l'écran et sont écrites au retour de la base.
- **Tant que la réplique synchrone est absente**, l'analyse, le tableau de bord et `/readyz` continuent de répondre et le leader ne
  change pas : le renouvellement du bail n'attend pas la réplique (`synchronous_commit = local` pour cette seule requête ; la prise
  du bail reste synchrone, et c'est l'epoch de `ha_epoch` qui écarte un ancien leader). Une alerte levée à ce moment est tout de
  suite à l'écran avec l'id 0 et s'écrit quand la base répond ; si le processus est tué entre-temps, les alertes encore en attente
  sont perdues.
- **Perte du témoin** : le quorum 2 sur 3 demeure, tout fonctionne ; la perte d'un nœud supplémentaire laisse le système sans
  basculement (comme il se doit).
- **`ca.key` hors ligne** : elle ne sert qu'à émettre le certificat d'un nouveau nœud. Réémettre les certificats = nouveaux
  fichiers dans `./certs` et redémarrage.
- Mots de passe uniquement avec `A-Za-z0-9_.-` (ils vont dans les configurations sans guillemets ; l'entrypoint refuse les autres
  caractères).
- `CHANGE_ME` de `env.example` est public : les conteneurs et le service refusent de démarrer avec. Si un cluster en service l'utilise,
  changez les mots de passe avant la mise à jour : `ALTER ROLE ... PASSWORD` pour chaque rôle PostgreSQL et `mosquitto/passwd` pour
  le broker. Redis et Sentinel gardent le mot de passe dans `/data/redis.conf` et `/data/sentinel.conf`, écrits une seule fois, et
  Redis y ajoute son empreinte (`user default`), qui reste valable si vous ne modifiez que `requirepass`. Mettez donc le nouveau mot
  de passe dans chaque `.env`, arrêtez **tous** les conteneurs Redis et Sentinel, supprimez les deux fichiers sur chaque machine,
  puis redémarrez : les fichiers sont recréés avec le premier master de la configuration. Redis ne contient que les sessions et les
  limites de connexion : chacun devra se reconnecter.

## Sauvegardes

Une machine distincte, **hors du cluster** (ni A, ni B, ni le témoin), exécute une fois par jour `pg_dump` sur le master actuel.
Une sauvegarde ne compte que si : elle a pu être **restaurée** dans un PostgreSQL jetable à l'intérieur du conteneur ; la chaîne
du journal d'audit est intacte ; le journal et les tables d'incidents **prolongent** la sauvegarde précédente. Elle est ensuite
chiffrée avec `age` et conservée. Le dump en clair et les données restaurées ne vivent qu'en mémoire (tmpfs). Le dump est
considéré comme **non fiable** : la restauration d'essai et la vérification se connectent avec un rôle jetable sans aucun
privilège, de sorte qu'un code placé dans la base par un cluster compromis n'obtient aucun droit sur la machine de sauvegarde.

**Ce que cela ne fait pas.** Les dumps sont des instantanés planifiés : après un sinistre, tout ce qui a
été écrit depuis le dernier est perdu (typiquement jusqu'à une journée ; pour plus souvent : `BACKUP_INTERVAL_S`), sauf si l'archive WAL continue ci-dessous est activée. À elles seules, les sauvegardes résident sur cette même
machine, et un échec n'est visible que dans le healthcheck et le journal : voir « Seconde copie et notifications » ci-dessous.

### Configuration
1. **Clé** sur une machine de confiance (PAS sur la machine de sauvegarde) : `age-keygen -o dw-backup.key`. Gardez le fichier de
   clé **hors ligne**, à deux endroits : sans lui les sauvegardes ne peuvent pas être restaurées. La clé publique (`age1...`,
   `age-keygen -y dw-backup.key`) va sur la machine de sauvegarde.
2. **Mot de passe du rôle** `DW_BACKUP_PASSWORD` dans le `.env` des nœuds A et B **avant le premier démarrage du cluster** :
   Patroni crée alors le rôle `dw_backup` (lecture seule). Pour un cluster déjà déployé, sur le leader avec `postgres` :
   ```sql
   CREATE ROLE dw_backup LOGIN PASSWORD '...';
   GRANT pg_read_all_data TO dw_backup;
   \c dronewatch
   GRANT CONNECT ON DATABASE dronewatch TO dw_backup;
   ```
   et ajoutez la règle `hostssl dronewatch dw_backup 0.0.0.0/0 scram-sha-256` dans le `pg_hba` des deux nœuds
   (`patronictl edit-config`, clé `postgresql.pg_hba`, liste complète des règles dans `patroni/patroni.yml.tmpl`). Ne donnez pas à
   ce rôle `default_transaction_read_only` : une connexion avec `target_session_attrs=read-write` le rejetterait.
3. **Machine de sauvegarde** : ajoutez-la comme pair WireGuard (A et B l'ont dans leurs `AllowedIPs` ; elle n'a besoin que du port
   5432 des nœuds). Copiez le dépôt et `certs/ca/ca.crt` (le certificat seulement, **pas** `ca.key`) sous `backup/ca.crt`. Dans
   `backup/.env` (`chmod 600`) : `A_IP`, `B_IP`, `DW_BACKUP_PASSWORD`, `BACKUP_RECIPIENT` ; au besoin `BACKUP_INTERVAL_S`
   (86400), `BACKUP_KEEP` (14), `BACKUP_MAX_AGE_H` (26 ; gardez-le un peu plus grand que l'intervalle), `BACKUP_TMPFS_SIZE`
   (1g ; doit contenir environ 2 tailles de base + 50 Mo).
4. Démarrage depuis `deploy/ha-cluster/backup` : `docker compose -f docker-compose.backup.yml --env-file .env up -d --build`.
   La première sauvegarde est faite immédiatement. Vérifiez : `docker compose -f docker-compose.backup.yml logs backup` contient
   une ligne `OK: ...`.

### Archive WAL continue et restauration à un instant donné (facultatif)
La machine de sauvegarde reçoit aussi en continu le journal des écritures (WAL) de PostgreSQL depuis le leader et fait une
sauvegarde physique de base dans le même cycle que le dump. Avec les deux, la base peut être reconstruite **telle qu'elle était à
un instant choisi**. Un segment WAL est fermé au moins une fois par minute (`archive_timeout`) : un sinistre fait perdre environ
la dernière minute. Les segments sont compressés et chiffrés avec la même clé `age`. Une sauvegarde de base ne compte que si elle
démarre dans un serveur jetable, passe les mêmes contrôles des tables et du journal d'audit qu'un dump, et que les WAL dont elle a
besoin sont déjà dans l'archive.

**Seconde copie de `wal/` et `base/`.** Désactivée par défaut : la seconde machine ne prend que les dumps, et si la machine de
sauvegarde est perdue, la restauration à un instant donné l'est aussi. Mettez `PULL_PITR=1` sur la seconde machine (voir
« Seconde copie et notifications ») pour tirer aussi `wal/` et `base/`. Vérifié sur `sim` (`sh scripts/ha_pitr_drill.sh`, qui tire aussi
l'archive dans un volume neuf et restaure depuis celui-ci, à travers le changement de timeline) et dans l'exercice de tirage
(`sh scripts/offsite_backup_drill.sh`), pas sur de vrais serveurs.

**Côté cluster.** Un nouveau cluster reçoit tout des modèles si le `.env` des nœuds A et B contient `DW_WALRECV_PASSWORD` et
`BACKUP_IP` (l'adresse WireGuard de la machine de sauvegarde) **avant le premier démarrage**. Pour un cluster déjà déployé :
1. Sur le leader avec `postgres` : `CREATE ROLE dw_walrecv LOGIN REPLICATION PASSWORD '...';`
2. `patronictl edit-config` :
   - `slots.dw_wal.type: physical` ;
   - `postgresql.parameters.archive_timeout: 60` et `postgresql.parameters.max_slot_wal_keep_size: 10240` (Mo) ;
   - dans `postgresql.pg_hba` (la liste complète des règles), ajoutez `hostssl replication dw_walrecv <BACKUP_IP>/32 scram-sha-256`.
3. `patronictl list` : si un nœud attend un redémarrage, redémarrez-le avec `patronictl restart`.

**Machine de sauvegarde.** Ajoutez à `backup/.env` : `DW_WALRECV_PASSWORD`, `BACKUP_WAL=1`, `COMPOSE_PROFILES=wal`, puis lancez
`docker compose -f docker-compose.backup.yml --env-file .env up -d --build`. `BACKUP_TMPFS_SIZE` doit contenir environ deux fois
tout le répertoire de données PostgreSQL. Première sauvegarde de base à la main :
`docker compose -f docker-compose.backup.yml run --rm backup base`.

**Surveillance.** Le conteneur `walreceiver` est « unhealthy » quand le dernier segment a plus de 5 minutes (`WAL_MAX_AGE_S`), que
la suite des segments a un trou ou qu'un fichier est abîmé. Le conteneur `backup` vérifie aussi que la dernière sauvegarde de base
est récente (`BACKUP_MAX_AGE_H`) et bonne. Après un trou, refaites une sauvegarde de base : les instants postérieurs au trou ne
sont pas atteignables depuis les anciennes. Dès qu'une bonne sauvegarde de base commence après le trou, la vérification repasse au
vert et se contente de le signaler. Après des bascules, la vérification suit le chemin de restauration à travers toutes les timelines : les
segments écrits par l'ancien leader après une bascule ne masquent donc pas un trou (sauf si la dernière bascule a été archivée par
une version antérieure). Une sauvegarde de base prise sur l'ancien leader après la bascule ne peut pas atteindre la nouvelle
timeline : la vérification échoue et demande une nouvelle sauvegarde de base depuis le leader actuel. Pour celles faites
par une version antérieure, la fin exacte est inconnue : une copie terminée dans le segment même de la bascule peut passer inaperçue. Avec `BACKUP_WAL=1`, le signal « vivant » (heartbeat) n'est envoyé que si l'export et la
sauvegarde de base d'un même cycle programmé ont tous deux réussi.

**Ce qu'un redémarrage peut perdre.** Le cluster considère un segment comme livré dès que le récepteur l'a reçu, avant son
chiffrement sur disque. À un arrêt normal, le récepteur chiffre d'abord ce qui reste ; si le chiffrement échoue (disque plein), il
cesse de recevoir et attend. Une coupure de courant ou un arrêt forcé de la machine de sauvegarde peut encore perdre les dernières
secondes : la vérification signale alors un trou.

**Un autre cluster dans le même dossier.** Si le cluster a été réinitialisé, les noms de segments se répètent. Le récepteur garde
les nouvelles données en mémoire et le signale au lieu d'écraser ou de jeter quoi que ce soit : mettez les anciens `wal/` et
`base/` de côté. De même si vous désactivez l'archivage des WAL : supprimez ces deux dossiers, sinon la vérification continue de
les surveiller.

**Disque.** Une machine de sauvegarde morte fait conserver aux nœuds au plus `WAL_SLOT_KEEP_MB` (10 Go) de WAL ; au-delà, le slot
est invalidé et l'archive a un trou. Sur la machine de sauvegarde, les WAL sont gardés à partir de la plus ancienne des
`BACKUP_KEEP` sauvegardes de base : surveillez l'espace libre les premiers jours. Une sauvegarde de base interrompue brutalement
(coupure de courant, arrêt forcé) laisse son fichier chiffré ; une sauvegarde de base ultérieure le supprime dès que rien n'y a
été écrit depuis 12 heures.

**Restaurer à un instant** (sur une machine avec la clé privée, PostgreSQL 16, `age`, `gzip` et `dronewatch` ; l'image
`dw-backup:16` a tout sauf la clé) :
1. Copiez les deux dossiers depuis la machine de sauvegarde :
   `docker compose -f docker-compose.backup.yml cp backup:/backups/wal ./pitr/wal` et de même pour `base`.
2. `dronewatch-backup pitr-restore --out ./pitr --target-time 2026-12-06T16:30:00Z --key-file dw-backup.key --into ./restored`
   (une heure avec fuseau ; des chemins sans espaces).
3. Lancez la commande de démarrage affichée. Le serveur n'écoute que sur un socket local. Si son journal dit
   `recovery ended before configured recovery target was reached`, rien n'a été validé après cet instant dans l'archive :
   choisissez un instant plus tôt.
4. Vérifiez les données, puis faites un `pg_dump -Fc` de la base `dronewatch` par ce socket et chargez-le dans le cluster avec les
   étapes de « Restauration » ci-dessous (à partir de l'étape 2). Supprimez le répertoire restauré et le dump : ils ne sont pas
   chiffrés.

### Surveillance
Conteneur **unhealthy** = il n'y a pas de sauvegarde récente et saine (périmée, suspecte ou fichier endommagé). La même chose à la
main : `docker compose -f docker-compose.backup.yml exec backup dronewatch-backup check --out /backups`.

### Alarme « sauvegarde suspecte »
Si le journal affiche `ЗБІЙ КОПІЇ: ... журнал ...` (les messages du programme sont en ukrainien ; celui-ci signifie « échec de
sauvegarde : ... journal ... »), des enregistrements ont disparu, ont été réécrits ou la chaîne est rompue. **Considérez-le comme
une possible intrusion** tant que le contraire n'est pas prouvé. Cet état est conservé sous `*-suspect.dump.age`, les anciennes
bonnes sauvegardes ne sont pas supprimées, et les suivantes sont elles aussi comparées à la dernière bonne : l'alarme ne
disparaît donc pas d'elle-même. Seulement une fois la cause comprise et légitime (par exemple, la base a été restaurée depuis une
sauvegarde plus ancienne) :
`docker compose -f docker-compose.backup.yml run --rm backup once --accept-history-change`. Une chaîne rompue n'est pas acceptée
ainsi. Les sauvegardes suspectes ne sont pas nettoyées automatiquement : si l'alarme dure, surveillez l'espace disque.

### Seconde copie et notifications
Une seconde machine, de préférence sur un autre site, récupère les copies chiffrées. Ce contre quoi elle protège et ses
limites : [Exploitation](../../docs/fr/operations.md#seconde-copie-sur-une-autre-machine). Testé avec
`sh scripts/offsite_backup_drill.sh`, pas sur de vrais serveurs.

1. **Sur la seconde machine**, créez une paire de clés réservée à la récupération, hors du dépôt :
   `install -d -m 700 /etc/dronewatch`, puis
   `ssh-keygen -t ed25519 -N '' -f /etc/dronewatch/pull_key`, puis `chown 999 /etc/dronewatch/pull_key` et
   `chmod 600 /etc/dronewatch/pull_key` (le conteneur tourne avec l'uid 999).
2. **Sur la machine de sauvegarde**, ajoutez à `backup/.env` : `PULL_PUBLIC_KEY` (la ligne de `pull_key.pub`), `EXPORT_BIND`
   (l'adresse que la seconde machine atteint, par exemple celle de WireGuard), au besoin `EXPORT_PORT` (2222). Démarrez avec
   les deux fichiers, et utilisez les deux dans les commandes suivantes :
   `docker compose -f docker-compose.backup.yml -f docker-compose.export.yml --env-file .env up -d --build`.
   Seule la seconde machine doit atteindre ce port. Les ports publiés par Docker contournent les règles habituelles du
   pare-feu de l'hôte (`ufw`, chaîne `INPUT`) : liez `EXPORT_BIND` à une adresse WireGuard privée dont seule la seconde
   machine est un pair, ou filtrez dans la chaîne `DOCKER-USER`.
3. **Clé d'hôte.** Sur la machine de sauvegarde :
   `docker compose -f docker-compose.backup.yml -f docker-compose.export.yml --env-file .env exec export cat /hostkeys/known_hosts.line`.
   Reportez cette ligne dans un fichier de la seconde machine et remplacez `[АДРЕСА]:ПОРТ` (« adresse:port ») par
   `[10.10.0.4]:2222` (vos valeurs ; pour le port 22, l'adresse seule). Ne récupérez pas la clé avec un `ssh-keyscan` non vérifié.
4. **Sur la seconde machine**, dans `deploy/ha-cluster/backup/.env` : `PULL_SOURCE` (`dwexport@10.10.0.4:`), `PULL_SSH_KEY`,
   `PULL_KNOWN_HOSTS` (les chemins des deux fichiers) ; au besoin `PULL_SSH_PORT` (2222, comme `EXPORT_PORT`),
   `PULL_INTERVAL_S` (3600), `PULL_KEEP_DAYS` (30), `PULL_MAX_AGE_H` (26), `PULL_PITR` (0 ; 1 pour tirer aussi `wal/` et `base/`)
   et `PULL_PITR_KEEP_DAYS` (14 ; pas moins que ce que garde la machine de sauvegarde). Puis :
   `docker compose -f docker-compose.pull.yml --env-file .env up -d --build`. Le journal montre une ligne `OK:`.

**Notifications**, toutes facultatives, URL `http(s)` dans `.env` : sur la machine de sauvegarde `BACKUP_NOTIFY_URL` et
`BACKUP_HEARTBEAT_URL`, sur la seconde `PULL_NOTIFY_URL` et `PULL_HEARTBEAT_URL`. La première de chaque paire reçoit un POST
avec `{"text": "..."}` à chaque tentative échouée, la seconde un GET après chaque succès. Traitez-les comme des secrets.

**Restaurer depuis la seconde copie :** `docker compose -f docker-compose.pull.yml --env-file .env cp pull:/backups/NOM .`,
puis suivez l'étape 1 ci-dessous.
Après une intrusion, choisissez la copie d'après `received` dans son `.json` (l'horloge de la seconde machine). Le nom du
fichier et `created` viennent de la machine de sauvegarde : un attaquant peut envoyer de nouvelles données, chiffrées avec
votre clé publique, sous une date ancienne. Une copie supprimée là-bas pour son âge est notée dans `/backups/pruned.txt` et n'est pas
récupérée de nouveau.

### Restauration
Vérifiée par une répétition sur `sim` (`sh scripts/ha_backup_drill.sh`), pas sur de vrais serveurs.
1. Récupérez le `*.dump.age` voulu (`docker compose ... cp backup:/backups/NOM .`) et, sur la machine qui a la clé privée :
   `age -d -i dw-backup.key -o copy.dump NOM.dump.age`. `copy.dump` n'est pas chiffré : supprimez-le après la restauration.
2. Arrêtez `service` sur les deux nœuds.
3. Sur le nœud leader PostgreSQL (`patronictl list`) ; l'ancienne base n'est **pas supprimée**, elle est renommée.
   **Ne restaurez pas le dump avec `postgres`** (et `--role` n'aide pas : le code contenu dans le dump peut reprendre les droits).
   Si la restauration fait suite à une intrusion, la sauvegarde peut contenir du code étranger : sous le superutilisateur, il
   obtiendrait le serveur. Avec `postgres` on ne fait donc que préparer une base vide, puis on charge le dump et les droits en se
   **connectant** avec `dw_owner` :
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
   Après une intrusion, une sauvegarde prise sur une base déjà compromise peut contenir des déclencheurs ou fonctions étrangers :
   prenez une sauvegarde antérieure à l'intrusion et examinez son contenu (`pg_restore -l copy.dump`) : il ne doit y avoir que les
   tables de l'application et la fonction `audit_log_immutable`.
4. Démarrez `service` sur les deux nœuds. Vérifiez `/readyz`, la connexion au tableau de bord et
   `dronewatch-audit --verify --dsn "$DSN"`.
5. Si la sauvegarde restaurée est **plus ancienne** que la dernière sur la machine de sauvegarde, la sauvegarde suivante déclenche
   l'alarme (comme il se doit) : lancez-la une fois avec `--accept-history-change`. Supprimez l'ancienne base `dronewatch_old`
   quand vous êtes sûr de ne plus en avoir besoin.

**Tous les quelques mois**, restaurez une sauvegarde récente avec votre clé hors ligne sur un banc séparé. La restauration d'essai
quotidienne prouve que le dump est intact, pas que votre clé privée est bien à sa place et ouvre les fichiers.

## Répétition sur une seule machine (sim)
`sim/` démarre les trois « machines » sur un seul hôte, dans le réseau `10.77.0.0/24` (chacune est un conteneur qui porte un
espace réseau, et ses processus vivent dans cet espace, ils voient donc une seule adresse, comme sur un vrai VPS). Les
configurations sont les mêmes que dans un vrai déploiement. Les secrets (mots de passe de la base et de Redis, clés des capteurs,
utilisateur du tableau de bord, identifiants du broker) sont générés aléatoirement au premier démarrage dans `sim/.env` et
`sim/*` ; il n'y a ici aucun secret de démonstration public : le mode cluster les refuserait.

```sh
sh deploy/ha-cluster/sim/sim.sh up       # certificats, secrets, cluster, schéma, services (le premier lancement construit les images)
sh deploy/ha-cluster/sim/sim.sh status   # leader PostgreSQL, master Redis, rôles des copies (https://127.0.0.1:8101 et :8102)
sh scripts/ha_failover_drill.sh kill-leader | kill-pg-master | kill-redis-master | isolate-node-a | kill-witness
sh scripts/ha_backup_drill.sh            # sauvegarde + restauration du cluster à partir d'elle
sh deploy/ha-cluster/sim/sim.sh down
```
Le script mesure les secondes jusqu'au rétablissement du chemin d'écriture COMPLET (une connexion admin réussie écrit une ligne du
journal d'audit dans PostgreSQL), vérifie que les deux copies ne sont jamais leaders en même temps, et contrôle à la fin la chaîne
du journal d'audit dans PostgreSQL et l'absence d'alertes en double. Limite de rétablissement : `lease_ttl_s * 4 + 30` = 54 s.
Code de sortie 0 uniquement en cas de succès.

Mesuré sur le banc (Docker Desktop, 2026-11-24 ; sur de vrais VPS ce sera plus long à cause des latences réseau), en secondes
jusqu'au retour de l'écriture : `kill-leader` 7, `kill-pg-master` 18, `kill-redis-master` 8, `isolate-node-a` 37 (le leader du
service est isolé avec le nœud), `kill-witness` sans interruption (40 s de fonctionnement sans témoin, même leader). Les cinq se
sont terminés avec le code 0 : aucun split-brain observé, chaîne du journal d'audit dans PostgreSQL intacte, aucune alerte en
double. Sur les « 37 » : jusqu'à ~25 s ne sont pas une panne du service mais la réplication synchrone : tant que Patroni n'a pas
retiré la réplique synchrone perdue de `synchronous_standby_names`, le master ne confirme pas les écritures.
