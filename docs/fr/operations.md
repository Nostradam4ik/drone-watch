# Exploitation

[← Retour au README](../../README.fr.md) · [English](../en/operations.md)

- [Journal d'audit](#journal-daudit)
- [Haute disponibilité](#haute-disponibilité)
- [Sauvegardes SQLite](#sauvegardes-sqlite)
- [Sauvegardes PostgreSQL](#sauvegardes-postgresql)
- [Évaluer la qualité du pistage](#évaluer-la-qualité-du-pistage)
- [Afflux d'événements et sûreté des threads](#afflux-dévénements-et-sûreté-des-threads)
- [Assistant IA de l'opérateur](#assistant-ia-de-lopérateur)

Sur téléphone, la liste des alertes occupe la plus grande partie de l'écran sous une carte plus basse, les commandes sont dimensionnées pour le doigt, et **Détails** affiche le nombre de candidats, le total des événements, le temps, le compte connecté, le choix de la langue et la déconnexion. L'indicateur d'un courtier MQTT en bon état est aussi derrière **Détails** ; en cas de coupure ou de silence, il reste visible. Le niveau des pistes amies apparaît dans une couleur discrète et contrastée.

Les nouvelles alarmes d'un même niveau partagent une seule ligne avec un compteur, et trois messages au plus sont affichés à la
fois ; la liste des alertes et le son ne changent pas. La fiche cible se place à côté de la cible (au-dessus sur un écran étroit).

## Journal d'audit

Une table `audit_log` distincte dans la même base que les incidents : qui (nom, rôle), quand, quoi, sur quoi, avec quel résultat
et depuis quelle adresse. Sont inscrits : `login`, `login_failed`, `login_blocked`, `logout`, `review`, `layout_save`,
`layout_reset`, `audit_read` (lire le journal est aussi une action) et `denied` (tentative sans le rôle requis). Ne sont pas
inscrits : mots de passe, jetons de session, contenu des dispositions, questions à l'IA et l'aperçu `POST /api/coverage` (il ne
change rien). Seul un admin peut le lire : `GET /api/audit` ou l'onglet d'audit du tableau de bord (le journal s'affiche dès l'ouverture de l'onglet, et chaque ouverture est inscrite).

- **Écrire avant d'agir (fail-closed).** Un changement d'état est d'abord inscrit, puis exécuté. Si l'écriture échoue, pas
  d'action : 503. La décision sur une alerte est écrite dans la même transaction que le changement de statut. Les refus, échecs de
  connexion et déconnexions sont écrits « au mieux » : un échec du journal est seulement signalé et ne rend pas la réponse moins
  sûre.
- **Ajout seul.** Des déclencheurs de la base interdisent UPDATE et DELETE. Les lignes sont liées par une chaîne SHA-256 (chacune
  hache la précédente) : une modification ou une suppression se détecte même si les déclencheurs ont été retirés directement dans
  la base. Une suppression en fin de table ou un vidage complet se voit grâce au compteur d'identifiants (les id doivent se suivre
  depuis 1, sans trou).
- **Contrôle d'intégrité :** `dronewatch-audit --verify [--db CHEMIN]` (ouverture en lecture seule ; code de sortie 0 intact,
  1 endommagé avec l'id de la première ligne fautive, 2 fichier ou table absents). Pour PostgreSQL : `--dsn`. Le service fait le
  même contrôle une fois au démarrage : un journal endommagé **n'arrête pas** le service (la protection contre les drones prime),
  mais une `ERROR` est journalisée et `/api/health` renvoie `audit: {ok, rows, broken_at}` à un utilisateur connecté. C'est le
  résultat du démarrage, pas un contrôle à chaque appel (il parcourt toute la table) : le tableau de bord indique donc « intact au
  démarrage » ; pour un contrôle à jour, lancez `dronewatch-audit --verify`.
- **Saisies non fiables :** noms, cibles et commentaires sont tronqués et débarrassés des caractères de contrôle ; le tableau de
  bord ne les affiche que via `textContent`.
- **Afflux :** les lignes `login_failed` ont un plafond commun de 30 par minute pour toutes les adresses ; au-delà, une ligne de
  synthèse `login_failed_flood` par minute (chaque tentative reste dans le journal applicatif). La limite de connexion compte
  l'IPv6 par réseau /64. Les `denied` sont agrégés : une ligne par adresse (/64) et nom toutes les 5 minutes, avec un plafond commun
  de 30 par minute et une synthèse `denied_flood` ; `login_blocked` : une par adresse (/64) et par fenêtre.

**Limites du journal.**
- Qui peut écrire dans la base peut **réécrire toute la chaîne** (recalculer tous les hachés) : la chaîne détecte la modification
  de lignes isolées, pas le remplacement de tout le journal. Pour une protection plus forte, conservez ailleurs le `head` affiché
  par `--verify` et comparez-le.
- Ni suppression ni archivage automatiques : la table grossit (le rythme est plafonné comme ci-dessus, mais surveillez le disque).
  La limite de 1000 lignes ne vaut que pour une lecture.
- L'entrée ok/error après une action est écrite « au mieux » : un `started` sans résultat peut signifier que le processus s'est
  arrêté entre-temps.
- Adresse IP : voir les limites de la connexion (derrière un reverse proxy, c'est l'adresse du proxy).
- Le journal partage la base des incidents : mêmes sauvegardes et mêmes droits d'accès.

## Haute disponibilité

Plusieurs copies du service, dont une seule active. Les autres sont des secours à chaud : elles reçoivent les mêmes événements et
tiennent des pistes à jour, mais n'écrivent rien et ne montrent rien aux utilisateurs. Si le leader tombe, un secours prend le
relais en moins de `lease_ttl_s` (6 s par défaut) sans redéclencher les alertes. Ce **n'est pas une montée en charge
horizontale** : il n'y a qu'un pisteur (un drone = une piste), les copies ne font que se couvrir mutuellement.

### Moteur actif et secours à chaud

```yaml
ha:
  enabled: true                       # mode réel uniquement ; false par défaut (une seule copie)
  redis_url: rediss://redis.internal  # redis:// seulement sur localhost ; mot de passe de préférence dans DRONEWATCH_HA_REDIS_URL
  lease_ttl_s: 6                      # 2..60
  instance_id: auto                   # nom d'hôte ; HA_INSTANCE_ID le remplace (copies partageant un nom d'hôte)
```

**Fonctionnement.** Le leader détient un bail dans Redis (`dw:leader`, `dw:epoch`) et le renouvelle tous les `ttl/3`. Il mesure
lui-même la durée avec une horloge monotone : il cesse donc de se considérer leader avant que quiconque puisse prendre le bail.
`epoch` augmente à chaque prise de bail et est inscrit dans la base (`ha_epoch`) : un leader qui se réveille après une pause voit
un epoch plus récent et ne peut plus écrire. Les alertes levées par un secours avant la bascule sont ajoutées comme incidents avec
`failover = 1` ; celles que l'ancien leader avait déjà écrites ne sont pas dupliquées : même zone, même niveau, même endroit (50 m), à
10 s près. S'il n'est pas certain que les deux nœuds ont vu la même cible, l'alerte reçoit son propre incident non traité. Une
décision prise sur l'ancien leader n'est jamais transmise par ressemblance : une alerte que le nouveau leader a vue lui-même
réapparaît comme non traitée, à côté de celle déjà traitée. Deux alertes non traitées à moins de 50 m ne partagent un
incident que si aucune n'est identifiée ou si le modèle est le même. Une carte liée à l'incident d'un autre nœud reçoit son
propre incident non traité dès que la RF identifie sa cible, ou si cet incident a été identifié ou traité sous un autre leader.

| | leader | secours | leader sans bail (DEGRADED) |
|---|---|---|---|
| MQTT, pisteur | oui | oui | oui |
| écritures en base, audit, modifications | oui | non | **non** (503) |
| tableau de bord, API, WebSocket | oui | 503 | **consultation oui**, modifications 503 |
| `POST /api/events` | oui | 503 (le capteur réessaie vers le leader) | oui |
| `/readyz` | 200 | 503 | 200 |

Un répartiteur de charge doit surveiller `/readyz` (le système n'est utilisable que là où il renvoie 200) ; toutes les copies
répondent à `/api/health`. Le leader recopie les événements HTTP vers le secours par le canal `dw:events` (sans les clés des
capteurs ; Redis doit être sur un réseau interne fermé).

**Exigences de déploiement :**
- **Un compte broker par copie** (`dronewatch-service`, `dronewatch-service-2`, ...) avec une ligne d'ACL chacun. Le broker fixe
  `client_id` égal à l'identifiant : deux copies partageant un compte se déconnecteraient sans cesse. `MQTT_USER` le choisit.
  Haché : `dronewatch-keygen --mosquitto NOM MOTDEPASSE`.
- Le paquet `redis` (extra `dronewatch[redis]` ; inclus dans l'image Docker). Si Redis est injoignable au démarrage, le service ne
  démarre pas.
- Ce mode utilise un seul fichier SQLite partagé par toutes les copies sur un nœud. Il protège d'une panne de processus ou de
  conteneur, **pas de la perte du nœud**. Ne placez pas SQLite sur un disque réseau. Pour survivre à la perte d'un nœud, utilisez
  le mode PostgreSQL ci-dessous.

**Limites :**
- Si Redis est injoignable plus de `lease_ttl_s`, le leader passe en DEGRADED : il continue d'afficher les alertes mais ne modifie
  rien. Si les sessions du tableau de bord sont dans le même Redis (`dashboard.session_store: redis`), connexion et consultation
  sont refusées pendant la panne (503, fail-closed). Des instances Redis distinctes pour les sessions et la HA sont plus
  résilientes.
- En cas de coupure avec Redis, deux copies peuvent être prêtes (`/readyz` 200) en même temps ; l'ancienne ne peut pas écrire
  (garde par epoch).
- Les alertes levées par un leader DEGRADED alors qu'une autre copie a pris le bail sont abandonnées avec une entrée au journal :
  le nouveau leader a vu les mêmes événements.

**Banc de démonstration** (profil `ha`) : `docker compose --profile ha up -d --build certs mosquitto redis ha-a ha-b`
(explicitement, sans le `service` ordinaire, qui écrirait dans le même volume sans bail). Copie A : `https://localhost:8011`, B :
`https://localhost:8012`. Redis et les deux copies partagent un espace réseau, car `redis://` n'est permis que sur localhost.
Test : vérifiez `/readyz` des deux (une 200, l'autre 503), `docker kill saasfor-ha-<leader>-1`, chronométrez jusqu'au 200 de
l'autre (environ 6 à 8 s), puis `dronewatch-audit --verify`. Sa configuration `deploy/config.ha.yaml` est `deploy/config.yaml`
plus le bloc `ha` : modifiez capteurs et zones dans les deux.

### Deux nœuds avec PostgreSQL et Redis Sentinel

Pour survivre à la perte d'un nœud entier : `storage.backend: postgres` (incidents, décisions, rejeux et audit dans PostgreSQL),
bail du leader et garde par epoch dans la même base (`ha.lease_store: postgres`, réglé automatiquement), et une section `redis`
avec Sentinel pour les sessions et le relais d'événements.

```yaml
storage:
  backend: postgres
  # pas de mot de passe dans le DSN (il est dans DRONEWATCH_PG_PASSWORD) ; sslmode et target_session_attrs obligatoires
  dsn: postgresql://dw_app@vps-a:5432,vps-b:5432/dronewatch?sslmode=verify-full&target_session_attrs=read-write
ha: {enabled: true}
redis:
  sentinels: ["vps-a:26379", "vps-b:26379", "witness:26379"]   # quorum 2 sur 3, au moins trois
  master_name: dw
  ca_cert: /certs/ca.pem        # obligatoire : le serveur est vérifié, toujours en TLS
```

Paquets : `pip install 'dronewatch[postgres,redis]'`. Si PostgreSQL est injoignable au démarrage d'un service HA, celui-ci ne
démarre pas (fail-closed). Une panne en cours d'exécution n'arrête pas le balayage : les alertes restent à l'écran et sont écrites
au retour de la base, les actions de l'opérateur reçoivent 503, et `/api/health` indique `storage.ok`. Le schéma est créé sous
`dw_owner` (`dronewatch-db-migrate --dsn ... --init` ; droits de `dw_app` : `deploy/ha-cluster/postgres-roles.sql`). Pour migrer
un journal depuis un fichier : `dronewatch-db-migrate --dsn ... --from incidents.db` (la source n'est pas modifiée, la cible doit
être vide, la chaîne de hachage est vérifiée avant et après). Après une mise à jour, relancez `--init` sous `dw_owner` : il ajoute
les nouveaux index à une base existante. Le service fonctionne aussi sans eux, mais plus lentement.

**Les capteurs publient vers les deux brokers** (un par nœud) : la mort d'un nœud avec son broker ne coupe pas les entrées, et le
secours voit le flux directement. Le moteur accepte chaque événement deux fois sans dommage (les doublons ne créent ni pistes ni
alertes en trop, vérifié par `tests/test_dual_broker.py`), mais les deux brokers doivent recevoir les **mêmes** mesures : un
capteur publie une mesure vers deux brokers au lieu d'en faire deux indépendantes. L'émulateur (`--mqtt`) n'envoie qu'à un
broker : deux processus produiraient des bruits différents sous un même `sensor_id` et ne permettent pas de tester les doublons.
Si l’envoi HTTP ou MQTT échoue pour un capteur, l’émulateur essaie les autres capteurs du balayage. Une réponse HTTP 401 arrête l’émulateur pour permettre la correction de la clé.

Étapes complètes : [guide du cluster HA](../../deploy/ha-cluster/README.fr.md). Il n'a été testé que sur une seule machine,
pas sur de vrais serveurs.

## Sauvegardes SQLite

Pour l'installation par défaut sur un seul serveur. Ne copiez pas `incidents.db` à la main pendant que le service tourne : le
résultat peut être corrompu. `dronewatch-backup run --db` fait une copie cohérente **sans arrêter le service** :

1. les alertes, les décisions et le journal d'audit sont lus comme un seul instant. Une écriture du service
   peut l'attendre (mesuré sur un portable : 0,8 s au pire avec une base de 1 Go et 80 000 alertes). Au bout de 2 secondes de lecture, l'outil lâche prise et réessaie, car un verrou plus
   long ferait perdre des écritures au service. Ce n'est pas une limite stricte : si le disque de la base elle-même se bloque
   pendant une lecture, le verrou attend avec lui. Un disque de sauvegarde lent ne gêne pas, rien n'y est écrit pendant que la
   base est verrouillée ;
2. les enregistrements de rejeu, presque tout le fichier, sont lus par petits morceaux avec des pauses (1 Go : 15 secondes) ;
3. la copie est contrôlée : intégrité du fichier, chaîne de hachage du journal d'audit, elle doit **prolonger** la dernière
   copie valide, et le service doit pouvoir écrire dans chaque table ;
4. elle est chiffrée avec [age](https://github.com/FiloSottile/age).

Les règles sur les copies suspectes, `--accept-history-change`, `check` et `pull` sont les mêmes que pour
[PostgreSQL](#sauvegardes-postgresql) ci-dessous.

**Mise en place avec docker compose**

1. Sur une machine de confiance : `age-keygen -o dw-backup.key`. Gardez cette clé privée hors ligne, à deux endroits : **sans
   elle, les copies sont impossibles à restaurer.** Le serveur ne reçoit que la clé publique (`age1...`).
2. Dans `.env`, à côté de `docker-compose.yml` :
   ```
   BACKUP_RECIPIENT=age1...
   BACKUP_DIR=/mnt/autre-disque/dronewatch
   ```
   Sous Linux, le dossier doit appartenir à l'uid 10001 (`chown 10001:10001`, mode 0700). Sans `BACKUP_DIR`, les copies vont dans
   un volume Docker **sur le même disque**, ce qui n'aide pas si ce disque meurt, et `docker compose down -v` les supprime.
3. `docker compose --profile backup up -d --build db-backup`. Une copie tout de suite, puis une par jour.

Le conteneur passe à l'état **unhealthy** quand il n'y a pas de copie valide récente. Il voit la base active en lecture seule.
Ce contrôle ne regarde que les copies : une exécution qui n'a pas pu supprimer un reste non chiffré échoue, mais sa nouvelle
copie est bonne et le conteneur reste sain. Pour cela, surveillez le journal ou définissez `BACKUP_NOTIFY_URL`.
Une copie à la main : `docker compose --profile backup run --rm db-backup once`.

| Variable | Défaut | Sens |
|---|---|---|
| `BACKUP_INTERVAL_S` | 86400 | secondes entre deux copies |
| `BACKUP_KEEP` | 14 | copies valides à garder (au moins 2) |
| `BACKUP_REPLAYS` | 1 | 0 = sans les enregistrements de rejeu : copies bien plus petites, mais pas de rejeu des anciennes alertes après restauration |
| `BACKUP_MAX_AGE_H` | 26 | âge en heures au-delà duquel le conteneur est unhealthy |
| `BACKUP_NOTIFY_URL`, `BACKUP_HEARTBEAT_URL` | vide | notifications, comme décrit pour PostgreSQL |

**Sans docker :** installez `age`, puis lancez
`dronewatch-backup run --db data/incidents.db --out /mnt/autre-disque/dronewatch --recipient age1...` depuis un planificateur.

**Restauration**

Déchiffrez sur la machine qui a la clé privée, et placez `restored.db` à côté de `docker-compose.yml` :

```
age -d -i dw-backup.key -o restored.db dronewatch-<date>.dump.age
```

Échangez ensuite les fichiers, service arrêté (avec le profil `ha`, arrêtez et relancez `ha-a` et `ha-b` à la place). L'ancienne
base est déplacée dans un dossier `before-restore-...`, pas supprimée. Son `incidents.db-journal` doit partir avec elle, et les
commandes le font : resté en place, il abîmerait le fichier restauré.

```
docker compose --profile backup stop service db-backup
docker compose run --rm --no-deps -v "$PWD:/in:ro" --entrypoint sh data-owner -c '
  set -e; cd /data; cp /in/restored.db new.db; chown 10001:10001 new.db; chmod 600 new.db
  old=before-restore-$(date +%s); mkdir $old
  for f in incidents.db incidents.db-journal; do [ ! -e $f ] || mv $f $old/; done
  mv new.db incidents.db; echo "old database: /data/$old"'
docker compose up -d service
docker compose exec service dronewatch-audit --verify
docker compose --profile backup up -d db-backup
```

La dernière commande relance les copies quotidiennes ; ne l'oubliez pas. Si la copie restaurée n'est pas la plus récente, la
sauvegarde suivante signale que le journal ne se prolonge pas. Acceptez-le une fois, **avant** la dernière commande :
`docker compose --profile backup run --rm db-backup once --accept-history-change`.

Supprimez ensuite `restored.db` : il n'est pas chiffré. Les commandes marchent aussi sur un volume neuf et vide. **Pour revenir**
à l'ancienne base, arrêtez de nouveau les deux services et utilisez le nom de dossier affiché plus haut :

```
docker compose run --rm --no-deps --entrypoint sh data-owner -c '
  set -e; cd /data; mkdir undone; for f in incidents.db incidents.db-journal; do [ ! -e $f ] || mv $f undone/; done
  mv before-restore-<number>/incidents.db* .'
```

**Limites**
- Tout ce qui a été écrit après la dernière copie est perdu. Pas de restauration à un instant choisi ; pour cela, utilisez
  PostgreSQL.
- Chaque copie est aussi grande que la base, et il y en a 14. L'outil refuse de démarrer sans la place pour la copie plus
  200 Mo, afin de ne pas remplir le disque où écrit le service.
- Pendant l'exécution, une copie non chiffrée se trouve dans le dossier de travail (`--work-dir` ; le volume `backup-work`
  avec docker), aussi sensible que la base. Sous Linux, le dossier est refusé si d'autres peuvent y écrire, ou dans un dossier
  au-dessus (un `/tmp` partagé convient) ; sous Windows ce n'est pas contrôlé, choisissez un dossier privé. Elle est supprimée
  à la fin. Si une exécution a été tuée, la suivante la supprime, sans toucher à une exécution encore en cours. Si l'une de
  ces copies ne peut pas être supprimée, l'exécution échoue et le dit, même quand la nouvelle sauvegarde est bonne.
- Les alertes et le journal sont d'un même instant ; les rejeux de ces alertes peuvent être un peu plus récents, ou déjà expirés.
  Un rejeu encore en cours d'écriture est sauvegardé comme incomplet.
- Les alertes et le journal sont gardés en mémoire pendant la copie (environ 25 Mo pour 80 000 alertes).
- Un dommage à l'intérieur d'un enregistrement de rejeu, ou un texte modifié dans une ligne d'alerte, n'est pas détecté.

**Exercice :** `sh scripts/sqlite_backup_drill.sh` (Docker suffit, tourne en CI) : copie sous écritures constantes,
déchiffrement, restauration, démarrage du service.

## Sauvegardes PostgreSQL

Pour le déploiement à deux nœuds. La réplication n'est pas une sauvegarde : un enregistrement supprimé ou corrompu est répété
sur le réplica. `dronewatch-backup` tourne sur une **machine distincte, hors du cluster** (ni un nœud de données, ni le témoin,
qui par conception ne détient aucune donnée), une fois par jour par défaut.

Une sauvegarde ne compte que si tout ceci réussit :

1. `pg_dump` depuis le primaire actuel ;
2. une **restauration d'essai** dans un PostgreSQL jetable à l'intérieur du conteneur de sauvegarde ;
3. la chaîne de hachage du journal d'audit est intacte ;
4. la nouvelle copie **prolonge** la dernière copie valide : les anciennes entrées d'audit ne sont ni réécrites ni manquantes,
   et les tables des incidents et des décisions n'ont pas rétréci ;
5. le chiffrement avec [age](https://github.com/FiloSottile/age).

Si le contrôle 3 ou 4 échoue, l'état est conservé dans un fichier `*-suspect.dump.age`, l'exécution échoue et les anciennes
copies valides ne sont pas supprimées. Les exécutions suivantes restent comparées à la dernière copie valide : l'alarme ne
s'éteint donc pas d'elle-même. **Considérez-la comme une possible falsification** jusqu'à preuve du contraire. Seulement quand la
cause est connue et légitime (par exemple, la base a été restaurée depuis une copie plus ancienne), acceptez-la une fois avec
`--accept-history-change`. Une chaîne de hachage rompue ne peut pas être acceptée ainsi.

**Sécurité**
- La machine de sauvegarde ne détient que la clé **publique** : elle ne peut pas lire ses propres copies. Gardez la clé privée
  hors ligne, à deux endroits : **sans elle, les copies sont impossibles à restaurer.**
- Le dump en clair et les données restaurées ne vivent qu'en mémoire (tmpfs). Le conteneur est en lecture seule, abandonne
  toutes ses capacités et n'ouvre aucun port. (L'export facultatif pour une seconde copie, ci-dessous, est un conteneur
  distinct qui en ouvre un.)
- Le rôle `dw_backup` n'a qu'un accès en lecture.
- Un dump est considéré comme **non fiable** : après une intrusion, il peut contenir du code étranger. La restauration d'essai et
  ses contrôles se connectent avec un rôle jetable sans aucun privilège. Pour la même raison, une vraie restauration charge le
  dump en étant connecté comme propriétaire du schéma, jamais comme superutilisateur PostgreSQL (`pg_restore --role` ne suffit
  pas).

**Mise en place**

1. Sur une machine de confiance, pas la machine de sauvegarde : `age-keygen -o dw-backup.key` ; la clé publique (`age1...`) va sur
   la machine de sauvegarde.
2. Définissez `DW_BACKUP_PASSWORD` sur les nœuds de données **avant le premier démarrage du cluster**, pour que le rôle soit créé.
   Sur un cluster existant, le rôle et sa règle d'accès doivent être ajoutés à la main.
3. Reliez la machine de sauvegarde au réseau privé et donnez-lui le certificat de la CA du cluster (jamais la clé de la CA). Dans
   `deploy/ha-cluster/backup/.env`, définissez `A_IP`, `B_IP`, `DW_BACKUP_PASSWORD` et `BACKUP_RECIPIENT`.
4. Depuis `deploy/ha-cluster/backup` : `docker compose -f docker-compose.backup.yml --env-file .env up -d --build`.

**Supervision.** Le conteneur passe à l'état **unhealthy** quand il n'y a pas de copie valide récente (périmée, suspecte ou endommagée).
Le même contrôle à la main : `dronewatch-backup check --out /backups`. Un échec peut aussi envoyer un message (ci-dessous).

**Restauration.** Suivez la procédure pas à pas du [guide du cluster HA](../../deploy/ha-cluster/README.fr.md). L'ancienne base est renommée, pas supprimée. Après une intrusion, utilisez une copie
faite **avant** celle-ci. Tous les quelques mois, restaurez une copie récente sur un système de test avec votre clé hors ligne :
la restauration d'essai quotidienne prouve que le dump est sain, pas que votre clé privée est toujours là.

**Exercice** sur une seule machine : `sh deploy/ha-cluster/sim/sim.sh up`, puis `sh scripts/ha_backup_drill.sh` (sauvegarde,
droits du rôle de sauvegarde, restauration du cluster depuis cette copie, sauvegarde suivante). Il ne tourne pas en CI. **Rien
de tout cela n'a été essayé sur de vrais serveurs.**

**Limites**
- Les dumps sont des instantanés planifiés : après une panne, tout ce qui a été écrit depuis la dernière copie est perdu (jusqu'à
  un jour par défaut ; `BACKUP_INTERVAL_S` réduit ce délai). Une archive WAL continue facultative permet de restaurer à un instant
  choisi : voir le
  [guide du cluster](../../deploy/ha-cluster/README.fr.md#archive-wal-continue-et-restauration-à-un-instant-donné-facultatif). Elle
  n'est pas incluse dans la seconde copie.
- Sans la seconde copie (ci-dessous), les copies n'existent que sur la machine de sauvegarde.
- Une modification du contenu des lignes d'incidents qui ne change pas leur nombre n'est pas détectée par la comparaison des
  copies.
- Les copies suspectes ne sont pas supprimées automatiquement : surveillez l'espace disque si une alarme dure.
- Le contenu d'un dump n'est pas filtré par une liste d'autorisation.

### Seconde copie sur une autre machine

Facultatif. Une seconde machine **récupère** les copies chiffrées par SSH et conserve les siennes. La machine de sauvegarde ne
peut rien y écrire : s'y introduire ne permet donc ni d'effacer ni de modifier ce que la seconde détient déjà.

- La machine de sauvegarde exécute un conteneur d'export en plus : `rrsync` en lecture seule, une seule clé autorisée, pas de
  shell, pas de redirection de port. C'est l'unique port que cette machine ouvre alors ; ne l'autorisez que depuis la seconde.
- La seconde machine considère la source comme hostile : une copie n'est acceptée que si elle correspond à son manifeste
  (taille et SHA-256), une copie acceptée n'est jamais écrasée, et un fichier différent sous un nom connu est un échec.
- La conservation se fait selon l'âge depuis la réception (30 jours par défaut) et non selon le nombre : une source ne peut
  pas évincer les bonnes copies avec de nouvelles fausses. Sont gardées les deux copies valides les plus récentes, toutes les copies suspectes et, pendant un an, la première
  copie valide de chaque mois.
- Si l'horloge de la seconde machine est en retard sur ce qu'elle a déjà enregistré, elle ne prend et ne supprime rien ;
  si une copie arrive après un intervalle plus
  long que la limite d'âge, elle cesse de supprimer et reste en échec jusqu'à ce que vous vérifiiez l'horloge et supprimiez
  `/backups/clock-hold`. Gardez-la synchronisée (NTP).
- Un fichier illisible à la source n'empêche pas les autres d'arriver. Un manifeste local abîmé par une coupure de courant
  est mis de côté en `.damaged`, signalé une fois, et la copie est vérifiée à nouveau.
- `dronewatch-backup check --pulled --out /backups` échoue si rien de nouveau n'est arrivé depuis 26 heures.

**Restauration à un instant donné depuis la seconde machine (facultatif).** Avec `PULL_PITR=1` (voir le guide ci-dessous), la
seconde machine tire aussi `wal/` et `base/` : la base peut être reconstruite à un instant choisi même si la machine de
sauvegarde est perdue. Mêmes règles : rien n'est accepté sans correspondre à son manifeste, un fichier accepté n'est jamais
écrasé, et un autre contenu sous un nom connu est un échec. La rétention se compte depuis la réception (14 jours par défaut,
`PULL_PITR_KEEP_DAYS`) : les copies de base plus anciennes sont supprimées, sauf les deux bonnes les plus récentes, avec le
WAL dont elles seules avaient besoin. Rien n'est supprimé lors d'un tirage qui a eu un problème, qui était partiel, ou dont la copie de base la plus récente ne passe
pas le contrôle (récente, WAL sans trou depuis son début) : le dernier point de restauration utilisable ne doit pas partir avec
les anciens. Deux tirages dans le même dossier ne tournent pas ensemble (verrou). Pas de « queue » annuelle ici, car une copie de base mensuelle exigerait un an de WAL.
Ce qui a été supprimé ici pour son âge, et le WAL antérieur à toutes les bonnes copies de base gardées ici, n'est pas
retéléchargé, même si la machine de sauvegarde le possède encore. `dronewatch-backup check --pulled` exige alors aussi une bonne copie de base récente, du WAL
récent et aucun trou depuis le début de cette copie. Le dossier a la même disposition que sur la machine de sauvegarde : la
restauration est la commande habituelle `dronewatch-backup pitr-restore --out /backups ...` avec votre clé privée.

**Notifications.** Sur chacune des deux machines, un webhook facultatif reçoit `{"text": "..."}` quand une sauvegarde ou une
récupération échoue, et une URL de signal de vie facultative est appelée après chaque succès. Faites pointer ce signal vers un
service qui s'alarme quand il cesse, pour repérer une machine devenue muette. Les messages ne contiennent aucun détail : lisez
le journal.

Mise en place et variables : [guide du cluster HA](../../deploy/ha-cluster/README.fr.md#seconde-copie-et-notifications).

**Limites de la seconde copie**
- Elle ne peut pas savoir si une copie est réellement restaurable : seul le détenteur de la clé privée le peut.
- **De fausses copies bien formées ne déclenchent aucune alarme.** Une source compromise peut envoyer chaque jour n'importe
  quoi avec un manifeste cohérent : les récupérations réussissent et, passé la durée de conservation, il ne reste d'avant que
  les copies mensuelles. Seule une restauration d'essai avec votre clé privée le révèle : restaurez la copie la plus récente
  **depuis la seconde machine** plus souvent que `PULL_KEEP_DAYS`.
- Une source compromise peut aussi remplir le disque (le WAL et les copies de base sont bien plus gros que les dumps :
  dimensionnez le disque pour `PULL_PITR_KEEP_DAYS` des deux).
- Supprimer `clock-hold` alors que l'horloge est encore fausse fait vieillir les copies trop tôt. Une fois le saut corrigé, les récupérations échouent tant que les fichiers `.json` dont le `received` est dans
  le futur ne sont pas supprimés.
- Repérer le silence demande un service extérieur ; le projet n'en fournit pas.
- Jamais essayé sur de vrais serveurs ni sur un vrai second site.

**Exercice de la seconde copie :** `sh scripts/offsite_backup_drill.sh` (seul Docker est nécessaire, tourne en CI).

## Évaluer la qualité du pistage

`dronewatch-eval` injecte un enregistrement d'événements de capteurs dans le même `Engine` que le service (horloge pilotée, sans
réseau) et calcule des métriques. C'est le vrai code qui est mesuré, pas une copie séparée du pisteur.

```sh
dronewatch-eval simulate --out rec/ --scenario swarm --seed 1                 # enregistrement issu du simulateur (vérité terrain connue)
dronewatch-eval simulate --out quiet/ --scenario none --birds 60 --duration 3600   # une heure sans drone, avec des oiseaux
dronewatch-eval run --events rec/events.jsonl --truth rec/truth.jsonl --sim-sensors ideal
dronewatch-eval run --events flight.jsonl --truth gps.jsonl --config deploy/config.yaml --json report.json
dronewatch-eval run --events day.jsonl --no-drones --config deploy/config.yaml       # une journée sans vol : fausses alertes
```

**Format d'enregistrement** : JSONL, un événement par ligne comme dans `POST /api/events` : `sensor_id`, `ts`, `azimuth_deg`,
`range_m`, `elevation_deg` (au besoin `drone_model`, `target_class`, `heartbeat`). **Vérité terrain** (où étaient réellement les cibles) : JSONL
`{"t": ts, "id": "gps1", "x": m, "y": m, "z": m}` dans le repère des capteurs (est, nord, haut depuis le point (0, 0)) ;
interpolation linéaire entre les points ; un trou plus long que `--max-gap` (5 s) rend la cible inactive. Un champ facultatif
`"kind"` indique que l'objet n'est pas un drone (`"bird"`, `"car"` ; par défaut `"drone"`) : ce n'est pas une cible pour les
métriques, seulement une cause connue de fausses pistes et d'alertes. `--truth-offset` corrige le décalage d'horloge. Pour un
enregistrement sans heartbeats : `--synthetic-heartbeat`. `dronewatch-gps2truth` convertit un journal GPS en CSV vers ce format.
Avec une configuration réelle (`--config`), l’évaluation utilise `map.dem` et l’origine configurée. En démo ou sans fichier, le sol est plat.
Le rapport JSON indique `terrain` et `terrain_error`. Si la grille est illisible ou ne couvre pas les capteurs, le rapport texte affiche aussi un avertissement.
`--no-drones` remplace la vérité terrain pour un enregistrement où aucun drone n'a
volé : chaque alerte y est alors fausse.

**Métriques** (avec vérité terrain) : OSPA (`--cutoff` c, `-p` ; composantes de position et de cardinalité séparées), RMSE,
cibles manquées, part de fausses pistes (par identifiant et par image), changements d'identifiant, délai de confirmation,
alertes. Par défaut, on compare le plan horizontal (`--dim 2`) : sans radar, le pisteur ne fait que supposer l'altitude. Sans
vérité terrain, seuls les statistiques de pistes (nombre, durée de vie, pistes « clignotantes ») et le nombre d'alertes sont
calculés, et le rapport indique que l'OSPA est impossible.

**Les alertes** sont celles du moteur lui-même : une piste confirmée, vivante depuis `min_age_s`, avec une détection radar
récente si elle est dans la couverture d'un radar, qui entre dans une zone. Avec `--config`, les zones viennent de la
configuration ; sans elle, une seule zone couvre toute la portée des capteurs, si bien que chaque cible qui passe les filtres
d'alerte en déclenche une (borne haute). Une alerte est **vraie** si un drone de la vérité terrain était à moins de `--gate`
(60 m) de la piste à cet instant, **fausse à cause d'un oiseau** (ou d'un autre `kind`) si cet objet l'était, et **fausse à cause
d'échos parasites** s'il n'y avait rien. Le rapport donne les fausses alertes par heure avec un intervalle de Poisson exact à
95 % : zéro fausse alerte en une heure montre seulement que le taux est inférieur à 3,7 par heure. Montrer « moins d'une par
jour » demande environ quatre jours sans fausse alerte.

**Alertes répétées.** Une piste déclenche une alerte par niveau. L'exception est `CRITICAL` : dès que la piste s'est éloignée de plus
de 50 m du bord de toutes les zones `CRITICAL`, un nouveau passage dans l'une d'elles déclenche une nouvelle alerte `CRITICAL` et un
nouvel incident. Sans radar, une piste peut sauter d'un drone à un autre, et avant cette règle le second drone n'avait pas d'alerte.
En simulation (trois configurations sans radar, groupes de 8 drones, 240 enregistrements de 110 s), les cibles entrées dans la zone
sans alerte `CRITICAL` à moins de 150 m sont passées de 297 à 246 sur 1920. Le prix : 241 alertes `CRITICAL` supplémentaires, environ
une par enregistrement, dont 105 sans drone à moins de 150 m. Un drone qui sort vraiment et revient déclenche une alerte à chaque
fois, y compris avec un radar. `WARNING` n'est pas répété.

### Oiseaux et fausses alertes par heure

Les oiseaux sont la première source de fausses alertes d'un radar anti-drone. Dans le simulateur (`fusion.sim.bird_targets`), le
radar les voit comme des drones (SER en bande X du même ordre : un pigeon environ 0,001 à 0,01 m², un DJI Phantom environ 0,01 à
0,02 m²), tandis que les capteurs RF et acoustiques ne les entendent pas. Les groupes arrivent selon un flux de Poisson ;
certains sont des vols groupés, un cinquième tournent au-dessus d'un point (goélands, rapaces dans les ascendances) puis se
posent. Mesuré : le recouvrement des SER et des vitesses air de 8 à 23 m/s selon les espèces
([Alerstam et al. 2007](https://pmc.ncbi.nlm.nih.gov/articles/PMC1914071) ; Bruderer & Boldt 2001). Supposé, et marqué comme tel
dans `BIRD` : la distribution des SER, les altitudes, la taille des groupes, les écarts de trajectoire, la part d'oiseaux qui
tournent et surtout **la densité**. Comptez les oiseaux sur votre propre site.

```sh
python -m dronewatch.service.alarm_bench --hours 1 --birds 60 --seeds 3
```

Résultat du simulateur (3 passes, capteurs par défaut, une seule zone sur tout) :

| scénario | fausses alertes par heure (95 %) | remarque |
|---|---|---|
| échos parasites seuls, 3 h | 0 (au plus 1,2) | les fausses détections aléatoires n'atteignent jamais l'alerte |
| oiseaux, 60 groupes/h, 3 h | 402 (379 à 425) | 93 % des oiseaux ont déclenché une alerte, 2,5 alertes par oiseau |
| essaim parmi les oiseaux, 600 groupes/h | — | les 24 drones trouvés, 1,7 % manqués, comme sans oiseaux |

Dans ces simulations, le taux de fausses alertes suit la densité d'oiseaux. La proportion d'oiseaux qui déclenchent
une alerte reste stable. Le système **ne dispose d'aucune protection automatique contre les oiseaux**.
Un oiseau peut passer tous les filtres d'alerte.
Sa piste se rompt aussi et redémarre en limite de détection, et chaque nouvelle piste déclenche une nouvelle
alerte. À titre de comparaison, la fiche technique du Blighter A400 annonce un taux de fausses alarmes d'une par jour (réglable).
Ce sont des chiffres du simulateur, pas une mesure sur du matériel réel.

La fiche cible indique les types de capteurs ayant détecté la cible au cours des trois dernières secondes.
La liste des alertes conserve cette information au moment du déclenchement. Deux types distincts (radar, RF ou
acoustique) corroborent une piste. Deux radars comptent pour un seul type. Sur une piste non identifiée, la mention
**radar seul** indique qu'aucun autre type de capteur n'a détecté la cible pendant cet intervalle.
Il peut s'agir d'un oiseau ou d'un drone silencieux. Cette mention ne retarde ni ne supprime une alerte et ne réduit
jamais son niveau de gravité.

**Estimation radar.** Un radar peut signaler un oiseau possible. La fiche cible indique les sources.
La carte d’alerte suit la piste en direct. L’estimation peut donc changer ou disparaître après l’alerte.
Chaque radar émet au plus un vote par cycle du service. Des mesures contradictoires dans un même cycle
ne donnent aucun vote. Deux des trois derniers votes valides doivent concorder. Chaque vote expire après
trois balayages radar (30 secondes pour une période de 10 secondes), avec un minimum de trois cycles du service
et de trois secondes. Ces seuils sont des hypothèses que nous n’avons pas testées sur un radar réel.

Si les estimations stables divergent, l’interface signale un conflit même en présence d’une majorité.
Une estimation d’oiseau, d’aéronef habité ou de véhicule terrestre contredit également une identification RF
de drone, même si le modèle est inconnu ou si les capteurs RF divergent. Vérifiez les deux sources.
Une estimation d’oiseau ne supprime, ne retarde et ne fusionne aucune alerte et ne réduit jamais sa gravité.
Cette fonction ne réduit pas le nombre d’alertes.

### Changements de modèle RF sur une piste

La fiche en direct affiche le dernier changement consigné des observations RF récentes. L’identification principale
utilise toujours les votes cumulés et peut différer. Le premier modèle stable sert de référence. Un nouveau modèle
ou un désaccord entre capteurs RF exige trois votes concordants sur des balayages distincts couvrant au moins
une seconde. Un désaccord exige des modèles connus différents provenant de capteurs distincts à chaque balayage
comptabilisé. Les balayages sans vote ne comptent pas. Un vote différent ou trois secondes sans vote remettent
le compteur à zéro.

Le système consigne au plus un événement `rf_model_change` par piste toutes les 30 secondes. Ensuite, il réévalue
l’observation stable actuelle sans rejouer les changements intermédiaires. La fiche affiche uniquement les changements
dont l’écriture a été validée. Après trois secondes sans modèle connu, une mention discrète apparaît jusqu’à la reprise
de l’identification, sans entrée dans le journal. Ces indications ne modifient aucune alerte et ne prouvent pas
qu’un autre objet est présent.

### Mouvement réaliste des cibles

Le scénario `swarm` vole en lignes droites à 14 à 20 m/s pour tous les modèles. `--scenario maneuver` (`fusion.motion`) fait voler
les mêmes huit drones à la vitesse de croisière de chaque modèle (Geran-2 environ 50 m/s, quadricoptères 12 m/s), avec un
changement de cap de 40 à 90° sur un arc limité par l'inclinaison, des quadricoptères qui freinent jusqu'à un vol stationnaire de
15 s, et des rafales de vent. Les vitesses viennent de sources ouvertes secondaires qui divergent de dizaines de pour cent ;
l'inclinaison, la durée du stationnaire, les changements de cap et les rafales sont des hypothèses, toutes marquées dans `FLIGHT`.

```sh
dronewatch-eval simulate --out rec/ --scenario maneuver --seed 1
```

Résultat du simulateur, facteurs ajoutés un par un (20 passes, capteurs par défaut avec radar) :

| mouvement | RMSE, m | manqués, % | changements d'identifiant par passe |
|---|---|---|---|
| angles vifs, 14 à 20 m/s | 5,7 | 2,1 | 5,4 |
| + vitesses des modèles, angles encore vifs | 6,3 | 1,9 | 6,1 |
| + virages sur un arc | 5,0 | 1,7 | 1,6 |
| + vol stationnaire | 5,0 | 1,7 | 1,6 |
| + rafales | 5,0 | 1,7 | 2,1 |

Avec un radar, le pisteur tient ce mouvement et aucun drone n'est resté introuvable. Les angles instantanés, qu'aucun aéronef ne
peut voler, causaient la plupart des changements d'identifiant. **Sans radar** (RF et acoustique seuls), le même scénario est mal
suivi : 77 à 95 % du temps un drone n'a aucune piste à moins de 60 m, le pire pour le plus rapide. Non modélisés : les piqués
terminaux des munitions rôdeuses, un vent qui change la vitesse sol sur tout le vol, les montées et descentes en manœuvre.

### Drones volant côte à côte

Deux pistes à moins de 20 m étaient prises pour une seule cible vue deux fois, et la plus récente était supprimée. Elles restent
maintenant séparées si un même radar a donné à chacune sa propre détection dans le même balayage (horodatages à 0,03 s près), et
pendant 2 s ensuite (ou 2,25 périodes d'un radar lent). Des détections de radars différents ne prouvent rien : chacun a son erreur. Si
le radar ne sépare plus la paire, la seconde piste disparaît après ce délai. Résultat en simulation, 8 essais par ligne, mêmes
enregistrements avant et après :

| scène | manqué avant, % | manqué après, % | changements d'ID par drone, avant | après |
|---|---|---|---|---|
| deux drones à 10 m | 48,7 | 10,0 | 4,1 | 4,8 |
| deux drones à 20 m | 45,8 | 5,1 | 4,1 | 1,1 |
| cinq drones espacés de 15 m | 53,9 | 10,2 | 11,7 | 5,1 |
| essaim de 20 | 3,2 | 1,3 | 0,7 | 0,3 |

Les fausses alertes n'ont augmenté dans aucune scène. À 10 m, les deux pistes échangent encore souvent leurs numéros. Le radar simulé
sépare les cibles à toute distance ; un vrai radar confond les échos plus proches que sa résolution, et le système voit alors un seul
drone. Un radar qui signale souvent la même cible deux fois dans un balayage peut maintenant créer une seconde piste brève : avec 30 %
de tels doublons, un drone seul avait 5,0 % de temps de piste en fausses pistes au lieu de 3,4 %.

### Radar lent avec capteurs RF ou acoustiques

Une piste que le radar ne confirme pas pendant 3 s dans sa couverture est supprimée. Avec un radar qui balaie une fois en 4 s
(`period_s: 4`) et des capteurs RF ou acoustiques actifs à chaque cycle, de vraies pistes étaient ainsi supprimées entre deux
balayages. Désormais, une piste déjà vue par le radar n'est supprimée que lorsque le balayage suivant est en retard (1,25 période).
Une piste jamais vue par le radar, comme un faux croisement de relèvements, disparaît toujours après 3 s. Rien ne change pour les radars
qui balaient au moins toutes les 2,4 s. Résultat en simulation, 12 essais par ligne sur les mêmes enregistrements, radar
une fois en 4 s avec un détecteur RF et un microphone :

| scène | manqué avant, % | après | drones sans alerte, avant | après | fausses alertes, avant | après |
|---|---|---|---|---|---|---|
| essaim de 8 | 63,3 | 7,5 | 60 sur 96 | 0 sur 96 | 30 | 18 |
| drones en manœuvre | 65,4 | 12,2 | 58 sur 96 | 0 sur 96 | 28 | 22 |
| un drone à 50 m/s | 86,0 | 23,8 | 9 sur 12 | 0 sur 12 | 7 | 8 |

Un radar lent perd tout de même du temps sur les cibles rapides : un radar plus rapide est préférable quand le choix existe.

### Drone FPV à aile annulaire

En 2026, un quadricoptère volant à l'intérieur d'une aile en anneau est apparu sur le front. Les sources ouvertes en disent peu :
la construction, la production en série et une portée d'environ 50 km viennent du spécialiste radio Serhii Beskrestnov
([Ukrainska Pravda](https://www.pravda.com.ua/eng/news/2026/03/27/8027474/)) ; les sources divergent même sur son nom ([TechRadar](https://www.techradar.com/pro/ukraine-shoots-down-bizarre-russian-ring-drone-after-working-out-it-wasnt-a-ufo), [EurAsian Times](https://www.eurasiantimes.com/russia-revives-u-s-concept-drone/)). Rien ne
confirme qu'il soit plus silencieux qu'un quadricoptère ordinaire, ni qu'il soit piloté par radio ou par fibre optique. Le
simulateur ne devine donc pas : en plus de sa classe de taille radar, une cible porte désormais son niveau sonore (`loud`,
puissance acoustique relative au drone de référence sur lequel le microphone est étalonné) et la force de ses émissions radio
(`radio`, 0 pour une liaison par fibre). Un drone 10 dB plus silencieux est entendu comme le drone de référence √10 fois plus loin
(le son décroît en R²).

`--scenario ring` (`fusion.motion.ring_wing_targets`) fait voler quatre attaques sur l'objet en (0, 0), l'une après l'autre et de
côtés différents : départ à 3 km, altitude de 30 à 100 m, piqué jusqu'au sol sur les 150 derniers mètres, impact à moins de 150 m
de l'objet. La vitesse de croisière de 25 m/s (90 km/h) et le reste de la géométrie sont des hypothèses, toutes listées dans
`RING`. Le rapport JSON (`--json`) contient désormais `warning_s` : pour chaque drone, le temps entre sa première vraie alarme et
son dernier point de vérité terrain, c'est-à-dire l'impact dans ces attaques.

```sh
dronewatch-eval simulate --out rec/ --scenario ring --duration 200
python -m dronewatch.service.ring_bench --seeds 10
```

`ring_bench` parcourt une grille de ce qui est inconnu : 0, 10 ou 20 dB plus silencieux, radio ou fibre, classe de taille radar
(`nano` 250 g, `micro` 0,9 kg, `mini` 3 kg). Il utilise les capteurs par défaut du simulateur (un radar sur l'objet, un détecteur
RF, un microphone) et les mêmes capteurs sans radar. Résultat du simulateur, 10 passes de 4 drones par ligne :

| capteurs | classe de taille radar | liaison | plus silencieux, dB | avec alarme | avertissement médian, s | pire, s | distance à l'impact à l'alarme, m |
|---|---|---|---|---|---|---|---|
| radar + RF + microphone | micro ou mini | toutes | 0 à 20 | 40 sur 40 | 54 | 48 | 1330 |
| radar + RF + microphone | nano | radio | 0 à 20 | 40 sur 40 | 28 à 30 | 18 | 700 à 730 |
| radar + RF + microphone | nano | fibre | 0 à 20 | 40 sur 40 | 24 à 25 | 16 à 17 | 570 à 620 |
| RF + microphone | – | radio | 0 | 14 sur 40 | 11 | 1 | 260 |
| RF + microphone | – | radio | 10 | 5 sur 40 | 6 | 1 | 140 |
| RF + microphone | – | radio | 20 | 2 sur 40 | 4 | 4 | 105 |
| RF + microphone | – | fibre | 0 | 1 sur 40 | 13 | 13 | 320 |
| RF + microphone | – | fibre | 10 ou 20 | 0 sur 40 | – | – | – |

Avec un radar, chaque passe a levé une alarme, et ni le niveau sonore ni la liaison n'ont beaucoup changé : c'est le radar qui
décide du moment de l'alarme. Ce qui compte, c'est la façon dont le radar voit le drone : s'il réfléchit comme un drone de 250 g,
l'avertissement est divisé par deux. `mini` donne le même résultat que `micro`, car le simulateur ne voit rien au-delà du
`max_range` d'un capteur (1500 m ici), quelle que soit la taille du drone. **Sans radar**, seul environ un tiers des drones
ordinaires a levé une alarme, souvent quelques secondes avant l'impact ; les drones plus silencieux rarement, et les drones
sur fibre presque jamais, car un seul microphone donne un relèvement mais pas une position. Les temps dépendent de la
vitesse supposée ; les distances non.

Non modélisés : le vol stationnaire et les filtres Doppler du radar (un vrai radar peut perdre un drone stationnaire dans le
fouillis), un piqué terminal plus rapide, davantage de microphones ou de détecteurs RF autour de l'objet, le relief et les
bâtiments. Ce sont des chiffres du simulateur, pas une mesure sur du matériel réel.

**Limite assumée :** le dépôt ne contient aucun enregistrement de capteurs réels. Tous les chiffres des tests et des exemples
viennent du simulateur : ils vérifient l'outil lui-même et permettent de comparer des versions du pisteur, mais **ne constituent
pas** une évaluation sur du matériel réel. Celle-ci exige un enregistrement de capteurs et une vérité terrain (par exemple le
journal GPS de votre drone). Les métriques sont calculées sur les pistes actives après `Engine.tick` et diffèrent donc un peu de
`python -m dronewatch.fusion.run` (qui pilote le pisteur directement et mesure la distance en 3D).

## Afflux d'événements et sûreté des threads

Toutes les modifications d'état passent par un unique verrou, `Engine.lock`, pris par les threads HTTP (`/api/events`,
`/api/state`), le thread MQTT et la boucle de balayage. La validation se fait hors verrou, et un lot entre dans le tampon en une
seule acquisition.

Le tampon est borné : `max_events_per_sensor_scan` événements par capteur et par balayage (150 par défaut), `max_tracks` pistes
(200), 30 relèvements au plus par capteur et par balayage pour la triangulation, et un `POST /api/events` contient au plus 1000
événements (sinon 422). Au-delà, les événements sont écartés et comptés (`stats.events_dropped`, `tracks_capped`,
`bearings_truncated`), et le tableau de bord affiche les pertes par catégorie des dix dernières secondes. La première trame en direct sert de référence. Le badge disparaît dix secondes après la dernière hausse. Un échec d'écriture d'un scan dans la base est compté dans
`stats.write_errors` et journalisé.

**Disque SQLite plein ou verrouillé.** Le balayage continue et l'écran reste à jour. Les nouvelles alertes restent à l'écran sans
numéro et attendent en mémoire (les 200 plus récentes), puis sont écrites dès que la base accepte de nouveau les écritures ;
`/api/health` indique `storage.ok: false` jusque-là : à surveiller. Entre-temps, les décisions sur les incidents et les autres
actions journalisées sont refusées (503). Les alertes en attente sont perdues si le service redémarre avant que le disque soit
libéré : **libérez d'abord le disque, redémarrez ensuite**. Les alertes écrites en retard n'ont pas d'enregistrement à rejouer.

Sans ces plafonds, 300 événements aléatoires par capteur faisaient durer un balayage 27 s pour un `scan_dt` de 0,5 s ; avec eux, le pire
balayage mesuré était d'environ 1,1 à 1,5 s. Après optimisation du fenêtrage (jacobienne analytique ; `S`, `S⁻¹` et `ln det S`
calculés une fois par couple piste-capteur, et toute la ligne de coûts en une seule opération matricielle), il est d'environ
0,03 s : les plafonds peuvent être relevés (voir le tableau de `config.example.yaml`). Un essaim normal ne les atteint pas.

**Mesurez un balayage sur le matériel cible** avant de relever les plafonds : `dronewatch-bench --config deploy/config.yaml`
exécute le pire afflux (détections aléatoires de tous les capteurs, au triple du plafond) et indique si le balayage tient dans
`scan_dt` (code de sortie 1 sinon). `dronewatch-bench --sweep` affiche la durée du balayage selon les plafonds.

**Journaux des conteneurs.** Chaque service des fichiers compose garde au plus 5 fichiers de journal de 10 Mo (pilote `json-file`) :
un conteneur bavard ne peut donc pas remplir le disque. Les lignes plus anciennes sont perdues : pour les garder plus longtemps,
envoyez-les vers une autre machine. La limite vaut pour les conteneurs créés après la mise à jour : lancez `docker compose up -d`
avec les nouveaux fichiers, un simple redémarrage garde l'ancien réglage.

## Assistant IA de l'opérateur

Un chat dans le tableau de bord : l'opérateur pose des questions en langage naturel (« qu'y a-t-il en zone A ? », « est-ce déjà
arrivé ? »), et un agent sur Mistral AI choisit les données réelles à consulter via quatre outils en lecture seule (`get_state`,
`get_sensors`, `get_incidents`, `search_similar_incidents`) sur le même `Engine` que l'API HTTP. `search_similar_incidents` est une
recherche sémantique d'alertes passées similaires dans Qdrant (plongements `mistral-embed`), et non une recherche par mots-clés :
les nouvelles alertes sont indexées en arrière-plan, en général en quelques secondes, dans la limite d'un plafond horaire.
Si l’assistant atteint la limite d’étapes ou d’appels aux outils, le service l’explique dans la langue demandée.

**Plafond d'indexation.** Une alerte indexée coûte un plongement payant et reste dans Qdrant : rien n'y est supprimé
automatiquement. Chaque service en marche accepte donc au plus `ai.max_indexed_per_hour` alertes (200 par défaut) par fenêtre
d'une heure ; `0` désactive l'indexation, mais le chat et la recherche dans ce qui est déjà indexé continuent de fonctionner. Les
alertes autres que CRITICAL peuvent occuper au plus la moitié de la fenêtre (arrondie au-dessus) ; le reste est laissé aux CRITICAL.

Ce que ce plafond ne promet pas :

- Le plafond compte les alertes acceptées dans la file, par fenêtres fixes et non glissantes : au passage de l'une à l'autre,
  jusqu'à deux fois le plafond peut être accepté en peu de temps. Après un blocage, des alertes acceptées dans plusieurs fenêtres
  peuvent partir ensemble ; la taille de la file, ci-dessous, en fixe la borne. Le compteur est en mémoire : un redémarrage ouvre une nouvelle fenêtre, et chaque serveur d'un cluster a le sien.
- Jusqu'à 256 alertes attendent quand Mistral ou Qdrant est lent. Si cette file est pleine, les nouvelles alertes sont écartées,
  CRITICAL comprises, même si le plafond n'est pas atteint. Le délai d'indexation n'est pas garanti.
- Les alertes en attente partent par groupes de 32 au plus, avec un appel de plongement par groupe. La création de la
  collection demande un petit appel de plus.

Dans un cluster, seul le leader indexe. Juste avant chaque groupe, il vérifie de nouveau chaque alerte : elle est écartée si, à
cet instant, le serveur n'est pas leader, l'est sous une autre époque (`epoch`) qu'à l'apparition de l'alerte, ou n'a pas de bail
valide. Un groupe déjà en cours de traitement est mené à terme.

Les alertes écartées, quelle qu'en soit la raison, manquent uniquement à la recherche de cas similaires : le journal des alertes,
la carte et le son ne sont pas touchés. Le journal du service avertit quand des alertes commencent à être écartées. À la reprise
des alertes dans une fenêtre ultérieure, il donne aussi le nombre de pertes enregistrées dans la précédente ; ce nombre est
indicatif, car il est perdu si le service s'arrête avant. Sur notre plateforme de démonstration, une alerte indexée occupait
environ 5 ko dans Qdrant : 200 alertes ajoutent donc environ 1 Mo.

**Ce que reçoit le modèle.** Les décomptes par zone sont calculés par le serveur et fournis tout faits au modèle, avec les noms
des drones et des zones dans la langue de la réponse ; il lui est demandé de ne pas compter les listes lui-même. Cela réduit les
erreurs sans les exclure : le panneau indique que les réponses sont à vérifier sur la carte. L'historique de la conversation reste
dans l'onglet du navigateur (il survit à un changement de langue et à un rechargement) et il est effacé à la déconnexion. Chaque réponse indique l'heure de ses données (celle de l'envoi de
la question), pour qu'une ancienne réponse ne soit pas prise pour la situation actuelle.

**Une couche entièrement facultative.** `ai.enabled: true` sans `MISTRAL_API_KEY` n'empêche pas le service de démarrer et de
pister : l'assistant est simplement désactivé et `/api/ai/ask` répond 503 avec une explication. De même, l'indisponibilité de
Qdrant ou de Mistral en cours d'exécution (réseau, clé épuisée) ne compte jamais comme une erreur de balayage et n'affecte ni
`/api/state`, ni `/ws`, ni le journal des alertes : la couche IA tourne en arrière-plan. Les alertes
qui n'ont pas pu être indexées à cause d'une telle panne ne sont pas réessayées.

**Menaces.** L'agent ne dispose que d'outils de lecture : il n'écrit rien (ni confirmation d'alerte, ni modification de
configuration, ni pilotage de capteurs). Les données des outils (état des capteurs, texte des incidents) sont toujours transmises
au modèle dans un message `role: tool` distinct, et le prompt système les désigne comme des données à lire et non des
instructions : l'agent ne doit donc pas obéir à des commandes cachées dans ce texte. `POST /api/ai/ask` exige une connexion comme
les autres routes protégées et applique une limite souple par utilisateur (dix par minute), pour qu'une démonstration publique ne
devienne pas une suite illimitée d'appels payants.

**Activation avec Docker :**

```sh
MISTRAL_API_KEY=votre_clé docker compose --profile demo-sensors --profile ai up --build
```

Cela ajoute le service `qdrant` (profil `ai`, réseau interne uniquement, sans port externe). Sans la clé ou sans le profil, la
plateforme démarre de la même façon, simplement sans le panneau IA.

**Mise à niveau de Qdrant.** `docker-compose.yml` fixe Qdrant en 1.20.3 (image `-unprivileged`). Qdrant
[ne garantit la compatibilité du stockage que d'une version mineure à la suivante](https://qdrant.tech/documentation/upgrades/).
Si votre volume `qdrant-data` a été utilisé en dernier par la 1.18, passez d'abord par la 1.19 : dans `docker-compose.yml`,
mettez l'image `qdrant/qdrant:v1.19.2-unprivileged`, lancez `docker compose --profile ai up -d qdrant`, vérifiez avec
`docker compose --profile ai logs qdrant` qu'elle a démarré sans erreur, puis remettez `qdrant/qdrant:v1.20.3-unprivileged` et relancez la
même commande. Ne revenez pas à une version plus ancienne sur le même volume : ce cas n'a pas été testé. Supprimer le volume
fait perdre l'index de recherche des alertes passées : les incidents restent dans la base principale, mais le service n'indexe
que les nouvelles alertes et ne réindexe pas les anciennes.

**Avant une démonstration :** Qdrant est vide juste après le démarrage, la première question sur un « cas similaire » ne trouvera
donc légitimement rien. Laissez d'abord l'émulateur jouer quelques scénarios.

Hors conteneur, `pip install -e ".[dev]"` installe `httpx` et `qdrant-client` avec les autres dépendances ; la configuration est la
section `ai:` de `config.example.yaml`.

## Trajectoires enregistrées et capteurs simulés

Seules les trajectoires proviennent d’enregistrements. Le simulateur produit les détections, les échos
parasites et les erreurs des capteurs. Ces résultats décrivent le comportement du pisteur dans ce modèle.
Ils ne permettent pas de mesurer la précision sur le terrain.

### Effet des trajectoires enregistrées

Le pisteur a manqué 5,09 % des balayages sur les trajectoires de drones enregistrées. Cela représente
0,07 point de plus que `swarm` (intervalle apparié à 95 % de 0,01 à 0,15) et 0,11 point de moins que
`maneuver` (de −0,22 à 0,01). Le tableau donne les moyennes par vol et les intervalles à 95 % par
rééchantillonnage de groupes. La RMSE horizontale porte sur les associations réussies. Une rupture
correspond au passage d’une association à une détection manquée alors que la cible reste présente.
Tous les vols ont été confirmés.

| Mesure | Vols CMU | Une trajectoire swarm | Une trajectoire maneuver |
|---|---:|---:|---:|
| Balayages manqués (%) | 5,09 [4,95 à 5,21] | 5,01 [4,89 à 5,13] | 5,19 [5,04 à 5,35] |
| RMSE (m) | 9,42 [9,23 à 9,60] | 9,85 [9,56 à 10,09] | 13,68 [13,35 à 13,96] |
| OSPA (m) | 14,45 [14,20 à 14,70] | 14,68 [14,27 à 15,02] | 17,50 [17,10 à 17,84] |
| Changements d’identifiant | 0,033 [0 à 0,089] | 0 [0 à 0] | 0,033 [0,008 à 0,065] |
| Confirmation (s) | 1,525 [1,508 à 1,544] | 1,504 [1,491 à 1,518] | 1,546 [1,522 à 1,572] |
| Ruptures | 0 [0 à 0] | 0 [0 à 0] | 0,025 [0 à 0,058] |

Les 18 vols à une vitesse de consigne maximale de 4 m/s ont donné 5,14 % de balayages manqués, contre
5,01 % pour les 12 autres. Un seul Matrice 100 a répété des itinéraires essentiellement triangulaires.
La consigne maximale était de 12 m/s. Ces données ne permettent aucune conclusion sur les cibles rapides
ou les essaims denses.

Les oiseaux enregistrés ont déclenché moins souvent une alerte, mais davantage d’alertes par exposition
en raison des répétitions. Les écarts appariés sont de −6,98 points [−14,06 à −2,34] et de +0,140 alerte
[0,008 à 0,336]. L’unité est un oiseau dans une fenêtre appariée, avec une moyenne sur quatre graines.
On n’en déduit aucun taux horaire.

| Mesure | Oiseaux enregistrés | bird_targets |
|---|---:|---:|
| Au moins une alerte attribuée (%) | 92,44 [85,16 à 96,54] | 99,42 [97,66 à 100] |
| Alertes attribuées par oiseau | 1,20 [1,07 à 1,41] | 1,06 [1,03 à 1,11] |

Sous 10 m/s de vitesse médiane enregistrée (18 identifiants), les proportions sont de 83,33 % et 100 %.
À partir de 10 m/s (25 identifiants), elles valent toutes deux 99 %. Le JSON donne aussi les résultats
descriptifs par espèce. Les grands planeurs ne représentent pas tous les oiseaux urbains. L’étiquette
oiseau ne supprime, ne retarde et ne réduit jamais une alerte.

### Reproduire les mesures

Télécharger les trois fichiers du [manifeste](../../src/dronewatch/service/trajectories.yaml)
aux adresses indiquées en conservant leurs noms dans un dossier privé. Depuis le dépôt installé, lancer

```sh
python -m dronewatch.service.trajectory_bench /chemin/vers/dossier-prive --workers 4 --report-infeasible
```

La commande vérifie les SHA-256 et lit les CSV directement dans les archives. La sortie ne contient
que des agrégats. Les tableaux donnent l’estimation puis les bornes à 95 % lorsqu’elles sont disponibles.
Aucun lissage ni changement d’échelle temporelle. On coupe aux données invalides, aux temps non croissants,
aux lacunes de plus de 2 s et aux sauts dépassant 60 m/s horizontalement ou 30 m/s verticalement.
On exige au moins 20 s, un pas médian de 1 s maximum, une étendue de 20 m sur un axe horizontal
et une vitesse médiane d’au moins 1 m/s pour les drones ou 3 m/s pour les oiseaux. Ce filtre favorise
les déplacements soutenus.

- CMU fournit des estimations GNSS/INS (erreurs RMS annoncées de 2 m horizontalement et 5 m verticalement)
  sans qualité par point. Sur 196 vols de parcours, 30 sont retenus (94,72 minutes avant découpage).
  On prend le segment admissible le plus long et une fenêtre centrale de 60 s au maximum. Le point médian
  horizontal commun est à moins de 300 m du centre. Altitude minimale de 25 m et visibilité du drone
  de référence pour une cible de chaque générateur. L’exposition appariée atteint 3 597,5 s par série.
  Pour chaque vol retenu, le rapport entre le 75ᵉ percentile de la vitesse horizontale sur le segment
  avant découpage et la vitesse de consigne donne une médiane de 0,999. Ce contrôle ne filtre aucun vol.
- Dans neuf fichiers, X suit la latitude et Y la longitude. Pour Geronticus eremita, les champs
  géographiques présentent des sauts de plusieurs kilomètres en une seconde. L’orientation des axes
  métriques ne peut donc pas être vérifiée. On conserve par convention X vers le nord et Y vers l’est.
  On exclut les lignes signalées pour
  imputation ou rejet, les temps ambigus des cigognes, les relevés trop espacés de l’aigle de Verreaux
  et le deuxième fichier de vautours fauves sur une grille de 11,11 × 7,91 m (limite de 3 m).
  Pour le faucon pèlerin, la grille est d’environ 1,85 × 1,27 m. Un segment par identifiant est choisi
  avec la graine 20261222. Le premier déplacement est orienté selon un rayon aléatoire partant à 1,05 fois
  la portée radar vers un point du disque intérieur de rayon 0,7 fois cette portée. Le trajet commence
  au bord et se termine à la première sortie. La durée commune avec le premier oiseau simulé va de 20 à 120 s.
  L’altitude au plus près du centre est tirée dans `BIRD["alt_m"]`. Les variations relatives sont conservées.
  Les deux oiseaux partagent la surface équivalente radar supposée du modèle.
- Après l’arrêt du premier essai, nous avons décidé d’exclure 2 identifiants sur 45 de la comparaison appariée.
  Il s’agit de deux faucons crécerellettes (*Falco naumanni*), `20110622_20` (23 s) et `20120530_457` (20 s).
  Pour chaque graine, les 500 tentatives n’ont permis à aucun de ces trajets de rester 20 s dans le disque radar.
  Nous avons conservé le minimum de 20 s. L’option explicite signale ces exclusions et analyse
  les 43 identifiants complets de dix espèces (12 748,5 s par série). Cette sélection peut biaiser la comparaison.
  On a rejeté 30 passages sous terre, 3 716 passages trop courts ou absents et 603 groupes simulés vides.
- Chaque paire utilise une cible, les mêmes capteurs réalistes, la même graine de bruit, la même durée,
  un balayage toutes les 0,5 s et une zone couvrant toute la portée. On moyenne les graines 11, 23, 37 et 53
  par vol ou identifiant. On rééchantillonne les groupes entiers 2 000 fois avec un poids égal par sujet.
  Les 20 groupes de drones combinent parcours, vitesse, charge et altitude. Les 32 groupes d’oiseaux
  comptent les 12 ibis volant simultanément comme un seul groupe. Les intervalles ne tiennent pas compte
  de l’incertitude du modèle de capteurs.

### Attribution

[Data Collected with Package Delivery Quadcopter Drone](https://doi.org/10.1184/R1/12683453.v1)
par Thiago A. Rodrigues, Jay Patrikar, Arnav Choudhry, Jacob Feldgoise, Vaibhav Arcot, Aradhana Gahlaut,
Sophia Lau, Brady Moon, Bastian Wagner, H Scott Matthews, Sebastian Scherer et Constantine Samaras.
[Adaptive cross-country optimisation strategies in thermal soaring birds](https://doi.org/10.5281/zenodo.12607008)
par Göksel Keskin, Olivier Duriez, Pedro Lacerda, Andrea Flack et Mate Nagy.
Les deux jeux sont sous licence [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
Le manifeste cite les sources initiales. Les trajectoires ont été sélectionnées, converties si nécessaire
en mètres locaux, découpées et déplacées par rotation ou translation comme indiqué ci-dessus.

## Clients WebSocket lents

Les balayages continuent pendant l’envoi d’une trame d’état. Le serveur saute les trames intermédiaires pour ce client et coupe la connexion si l’envoi reste bloqué une seconde.
