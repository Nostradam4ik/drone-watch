# Sécurité

[← Retour au README](../../README.fr.md) · [English](../en/security.md)

- [Authentification des capteurs](#authentification-des-capteurs)
- [Broker Mosquitto : comptes et ACL](#broker-mosquitto--comptes-et-acl)
- [TLS entre le broker et ses clients](#tls-entre-le-broker-et-ses-clients)
- [HTTPS pour l'API, le tableau de bord et WebSocket](#https-pour-lapi-le-tableau-de-bord-et-websocket)
- [Connexion au tableau de bord](#connexion-au-tableau-de-bord)
- [Dépendances et builds](#dépendances-et-builds)
- [Ce qui n'est pas couvert](#ce-qui-nest-pas-couvert)
- [Événements non fiables](#événements-non-fiables)

## Authentification des capteurs

En mode `live`, chaque événement doit porter une clé valide de **son propre** capteur, sinon il est rejeté
(`stats.events_unauthorized` ; le tableau de bord affiche un badge « sans clé valide »). Cela vaut aussi pour les heartbeats :
un faux « je suis vivant » masquerait la panne du vrai capteur, un événement sans clé ne compte donc même pas comme signe de vie.

```sh
dronewatch-keygen radar1 rf1 ac1       # la clé (à montrer au seul capteur) et la ligne key_sha256 pour la configuration
```

```yaml
sensors:
  - id: radar1
    key_sha256: "86c5..."             # entre guillemets ; le serveur ne garde que le haché et ne peut pas retrouver la clé
```

- **HTTP :** en-tête `X-API-Key: <clé>`. Une clé appartient à un seul capteur : les événements d'autres capteurs dans la requête
  sont rejetés, et si aucun n'est accepté à cause de la clé, la réponse est 401. Une requête vaut donc pour un capteur.
- **MQTT :** un champ `"key"` dans chaque événement : `{"sensor_id": "rf1", "key": "...", "ts": ..., "azimuth_deg": ...}`, et un
  événement du sujet `dronewatch/events/<id>` doit appartenir au capteur `<id>`, sinon il est écarté (`events_unauthorized`).
- **Fail-closed :** en mode `live`, le service ne démarre pas si un capteur n'a pas de `key_sha256`. On ne peut le désactiver que
  volontairement : `auth: {mode: disabled}` (avec un avertissement dans le journal). Le mode démo n'a pas d'authentification.
- **Rotation :** nouvelle clé → remplacer `key_sha256` et la ligne dans `deploy/mosquitto.passwd` → redémarrer le service et le
  broker → mettre à jour le capteur.
- Les clés et leurs valeurs ne sont ni journalisées ni renvoyées dans les erreurs.

## Broker Mosquitto : comptes et ACL

Le broker de `docker-compose.yml` est fermé : `allow_anonymous false`, identifiant et mot de passe
(`deploy/mosquitto.passwd`), droits définis par une ACL (`deploy/mosquitto.acl`).

| Utilisateur | Mot de passe | Droits |
|---|---|---|
| `radar1`, `rf1`, `ac1` (un par capteur) | la clé du capteur, la même que dans `X-API-Key` | **écrire** uniquement dans `dronewatch/events/<son id>`, ne rien lire |
| `dronewatch-service` | le `MQTT_PASSWORD` du service | lire `dronewatch/events/#`, ne rien écrire |
| `healthcheck` | distinct | lire uniquement `$SYS/broker/uptime` |

Ainsi, un capteur ne peut ni écrire dans le sujet d'un autre, ni lire les événements (donc les clés) des autres capteurs ou les
sujets `#`/`$SYS`, et un inconnu sans compte ne peut pas se connecter du tout. `use_username_as_clientid true` empêche de se
connecter avec le `client_id` d'autrui (par exemple `dronewatch-service`) pour évincer ce client : selon la spécification MQTT,
le broker déconnecte le client existant, mais ici le nom du client est toujours égal à l'identifiant, qu'on ne peut pas
falsifier.

Nouveau capteur : `dronewatch-keygen sensor9` donne la clé, la ligne `key_sha256` pour le service et la ligne pour
`mosquitto.passwd` ; l'ACL ne change pas (`pattern write dronewatch/events/%u` couvre tous les capteurs par leur identifiant).
Après modification de `passwd` ou `acl` : `docker compose restart mosquitto` (au démarrage, le broker copie les fichiers avec
les droits 0700 requis, sinon « les futures versions refuseront de les charger »).

Le service se connecte avec `MQTT_USER` / `MQTT_PASSWORD` (ou `mqtt: {username, password}` dans la configuration ; les variables
d'environnement priment). Un mauvais mot de passe est journalisé une fois (sans le mot de passe). **Attention :** Mosquitto
accepte en silence un abonnement interdit par l'ACL et ne délivre simplement rien : une ACL erronée ne se voit pas dans la
réponse du broker. Le symptôme sur le tableau de bord est le badge MQTT « aucun événement depuis N s (vérifiez l'ACL) » avec une
connexion fonctionnelle (`mqtt.idle_s` dans `/api/health`).

**Un mauvais message ne bloque pas les autres.** Tous les capteurs partagent une seule connexion : un message que le service ne
peut pas traiter (pas du JSON, trop imbriqué, plus de 1 Mio) est rejeté et compté dans `events_rejected`, et la lecture continue.
Le broker lui-même ne délivre pas les messages de plus de 1 Mio (`message_size_limit` dans `mosquitto.conf`). Si la boucle réseau
tombe malgré tout, le badge MQTT indique « déconnecté » et le service relance la boucle en quelques secondes.

## TLS entre le broker et ses clients

Le broker n'écoute **qu'en TLS** (port 8883) ; il n'y a aucun écouteur en clair sur 1883. Identifiants, mots de passe, clés des
capteurs et événements circulent chiffrés (TLS 1.2 ou 1.3 ; le broker refuse 1.0 et 1.1, vérifié).

Le service et l'émulateur ne font confiance **qu'à** la CA du broker, et non à toutes les CA du système, et vérifient toujours le
certificat et le nom d'hôte : le code n'a pas de mode « ne pas vérifier ». Une CA étrangère ou un nom absent du SAN est refusé à
la poignée de main, avant l'envoi de tout identifiant ou mot de passe. La version minimale côté client est TLS 1.2.

**Certificats de démonstration.** Le service `certs` (`deploy/gen-certs.sh`) les crée dans des volumes Docker au premier
`docker compose up` ; le dépôt ne contient aucune clé privée (un test le vérifie). Les volumes sont séparés : `certs-ca` (le
seul `ca.crt` public) est visible du broker, du service et de l'émulateur ; `certs-server` (`server.crt`, `server.key`) du seul
broker. La clé de la CA n'est conservée nulle part : la CA est à usage unique, signe un certificat et disparaît, personne ne
peut donc en émettre un autre que les clients accepteraient. Les certificats sont réémis automatiquement quand il reste moins de
30 jours, quand les SAN changent ou quand des fichiers manquent (ou de force : `docker volume rm saasfor_certs-ca
saasfor_certs-server`). Cela crée une nouvelle CA : le service et l'émulateur doivent relire `ca.crt` ; `certs` démarre en premier
à chaque `docker compose up`, mais les clients déjà lancés doivent être redémarrés. Le certificat est émis pour `mosquitto`,
`localhost` et `127.0.0.1` ; d'autres noms viennent de la variable `CERT_SANS` du service `certs`.

**Vos propres certificats (production).** La CA de démonstration à usage unique ne convient pas à une confiance entre
organisations. Utilisez un certificat de broker issu de votre CA, avec le nom d'hôte du broker dans le SAN (le mode X.509 strict
de Python 3.13+ exige aussi `authorityKeyIdentifier`). Placez `server.crt` et `server.key` là où le broker les lit
(`certfile`/`keyfile` dans `mosquitto.conf` ; clé lisible par le seul propriétaire `mosquitto`), et donnez `ca.crt` au service et
aux capteurs.

Réglages des clients :
- **Service :** `MQTT_CA_CERT=/chemin/ca.crt` (ou `mqtt.ca_cert`) active TLS en ne faisant confiance qu'à cette CA ;
  `MQTT_TLS=1` (ou `mqtt.tls: true`) sans `ca_cert` fait confiance au magasin du système. Le port est `MQTT_PORT` (8883). Avec un
  identifiant mais sans TLS, le service journalise un avertissement et le badge indique une liaison non chiffrée.
- **Émulateur :** `--mqtt-ca CA.PEM` ou `--mqtt-tls` ; `--mqtt` doit utiliser un nom du SAN (par exemple `localhost:8883`).
- **Depuis l'hôte :** `docker compose cp mosquitto:/mosquitto/certs-ca/ca.crt ./ca.crt`.
- Une erreur TLS du service (CA non fiable, nom hors SAN, broker sans TLS) est journalisée une fois avec une indication, sans le
  mot de passe.

## HTTPS pour l'API, le tableau de bord et WebSocket

Avec Docker, le service ne sert **qu'en HTTPS** (port 8000) : tableau de bord, API REST (`X-API-Key` pour `POST /api/events`,
état, alertes) et WebSocket (`wss://`, choisi par le front-end sous `https:`). Aucun écouteur en clair. TLS 1.2 et 1.3 sont
acceptés (1.0 et 1.1 refusés, vérifié).

Le point d'entrée de l'image, `serve.py`, est **fail-closed** : sans `TLS_CERT_FILE` et `TLS_KEY_FILE`, le service ne démarre
pas, pour que les clés des capteurs ne partent pas par mégarde en HTTP clair. Pour fonctionner volontairement sans chiffrement
(localhost seul, ou derrière votre proxy TLS) : `ALLOW_INSECURE_HTTP=1` (avertissement sur stderr ; seule la valeur `1`
fonctionne). L'image évite à dessein de lancer `uvicorn` directement, ce qui contournerait ce contrôle.

Le même service `certs` crée le certificat du service, mais **distinct** (SAN `service`, `localhost`, `127.0.0.1`) et dans un
**volume séparé** `certs-http` : seul le service voit sa clé, et seul le broker voit la sienne. Le certificat du service n'est pas
valable pour le nom du broker, et inversement (vérifié). La même CA à usage unique signe les deux. Le healthcheck du conteneur
(`healthcheck.py`) passe en HTTPS et vérifie le certificat aussi strictement que les clients.

**Conteneur.** L'image du service tourne sous l'uid 10001, pas sous root. Dans `docker-compose.yml`, son système de fichiers est
en lecture seule (il n'écrit que dans le volume `incidents` et dans `/tmp`), toutes les capacités du noyau sont retirées et
`no-new-privileges` est activé ; le nœud du cluster (`deploy/ha-cluster`) fait de même. La clé HTTPS et le volume `incidents`
appartiennent à cet uid : `certs` lui attribue la clé et, sur un stand créé avant ce changement, n'en change que le propriétaire
(les certificats ne sont pas réémis, la CA reste donc de confiance) ; le service ponctuel `data-owner` lui remet le volume
`incidents` avant le démarrage du service. Sur un nœud du cluster, exécutez une fois `chown 10001:10001 certs/http.key`.

L'émulateur de capteurs (uid 65534) et Qdrant (image `-unprivileged`, uid 1000) tournent avec les mêmes restrictions ; Qdrant
n'écrit que dans ses volumes `qdrant-data` et `qdrant-snapshots` et dans `/tmp`. Sur un stand dont le volume `qdrant-data` a été
écrit par l'ancienne image sous root, le service ponctuel `qdrant-owner` en change le propriétaire avant le démarrage de Qdrant,
et les données restent. Tout cela est vérifié en CI par `sh scripts/check_service_user.sh`.

**Clients.**
- **Émulateur :** `--url https://service:8000 --ca CA.PEM` (adresse par défaut : `https://127.0.0.1:8000`). Pour un service de
  développement sans TLS : `--url http://127.0.0.1:8000` (avec l'avertissement que les clés circuleront en clair).
- **Navigateur :** il ne connaît pas la CA de démonstration et affiche un avertissement. Ajoutez `ca.crt` aux certificats de
  confiance (`docker compose cp service:/certs/ca.crt ./ca.crt`) ou acceptez une exception pour la page. Le certificat de démo est
  émis pour `localhost` et `127.0.0.1` : ouvrez `https://localhost:8000` ou `https://127.0.0.1:8000`.
- **curl :** `curl --cacert ca.crt https://localhost:8000/api/health`. Sous Windows (schannel), ajoutez `--ssl-no-revoke` : curl y
  exige un contrôle de révocation, or la CA de démo n'a ni CRL ni OCSP. Seul le contrôle de révocation est désactivé ; la chaîne
  et le nom d'hôte sont vérifiés comme d'habitude.
- Sous Windows, un client essaie d'abord `localhost` en IPv6 `::1`, où le service n'écoute pas, et peut attendre environ 2 s avant
  de passer en IPv4. Le moteur rejette les événements dont le `ts` date de plus de 2 s : les capteurs devraient utiliser
  `127.0.0.1` ou un nom DNS.

**Vos propres certificats (production).** Placez le certificat et la clé du service là où le conteneur les lit (`/tls/http.crt`
et `/tls/http.key`) ou changez `TLS_CERT_FILE`/`TLS_KEY_FILE` ; le nom d'hôte doit figurer dans le SAN et le certificat doit avoir
`authorityKeyIdentifier`. Donnez aux clients la CA signataire. Vous pouvez aussi placer un reverse proxy (nginx, Caddy, Traefik)
devant, avec `ALLOW_INSECURE_HTTP=1` uniquement sur l'interface interne entre proxy et service : le proxy doit alors transmettre
WebSocket (`Upgrade`) et assume le TLS.

**HSTS n'est volontairement pas activé.** Il s'applique à un nom d'hôte quel que soit le port et, pour `localhost`, il casserait
tous vos autres services `localhost` en clair dans le navigateur. Pour un vrai nom de domaine, activez-le sur le proxy.

## Connexion au tableau de bord

Seuls les utilisateurs connectés voient l'état, les alertes et le WebSocket. Ce sont des **identifiants distincts de ceux des
capteurs** : un opérateur ne peut pas envoyer d'événements, et une clé de capteur n'ouvre pas le tableau de bord (couvert par un
test).

| Sans connexion | Après connexion |
|---|---|
| `GET /` → 303 vers `/login` ; `/login` (formulaire) | `/`, `/api/state`, `/api/config`, `/api/sensors`, `/api/incidents`, `/api/me` |
| `/api/state` et autres lectures → 401 ; `/ws` → 403 | `/ws` (WebSocket) ; `/api/health` détaillé |
| `/api/health` → seulement `{"ok": true}` (pour les healthchecks) | `POST /api/logout` |

`POST /api/events` n'en fait pas partie : il est protégé par la clé du capteur.

**Utilisateurs.** La configuration ne contient qu'un haché scrypt, jamais le mot de passe :

```sh
dronewatch-keygen --dashboard-user operator --role operator            # demande le mot de passe deux fois, affiche la ligne de configuration
dronewatch-keygen --dashboard-user operator --role operator --generate # mot de passe aléatoire, affiché une seule fois
```

```yaml
dashboard:
  auth: required          # par défaut en mode réel ; disabled uniquement de façon délibérée (avertissement au journal)
  session_ttl_s: 28800    # durée d'une session (8 heures)
  users:
    - {name: operator, role: operator, password_hash: "scrypt$16384$8$5$..."}
```

Les nouveaux hachés utilisent scrypt avec N=2^14, r=8, p=5, l'un des réglages recommandés par
l'[OWASP Password Storage Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html#scrypt)
(environ 16 Mo par vérification). Les anciens hachés (`scrypt$16384$8$1$...`) restent valables et le service nomme leurs
utilisateurs dans un avertissement au démarrage : relancez `dronewatch-keygen` et remplacez la ligne, car un haché enregistré ne
peut pas être renforcé sans le mot de passe. Pour chaque requête qui atteint la vérification du mot de passe, le service calcule
scrypt une fois par jeu (N, r, p) distinct présent dans la configuration, quel que soit le nom d'utilisateur. Tant que les
anciens et les nouveaux hachés coexistent, chaque vérification coûte donc les deux. **Avant de revenir** à une version qui
n'accepte que p jusqu'à 4, remettez les anciens hachés : elle refuse de démarrer avec les nouveaux.

**Plusieurs processus (sessions partagées).** Par défaut, les sessions et la limite de connexion vivent dans un seul processus.
Pour les partager, ajoutez Redis : `pip install 'dronewatch[redis]'` et

```yaml
dashboard:
  session_store: redis
  redis_url: rediss://redis.internal:6380/0   # TLS ; redis:// simple seulement sur localhost. Mot de passe de préférence dans DRONEWATCH_REDIS_URL
```

Fail-closed : un Redis injoignable au démarrage empêche le service de démarrer ; en cours d'exécution, la connexion, la
vérification de session et le WebSocket renvoient 503 (la diffusion d'état se tait) plutôt que « pas de session » ou « limite non
atteinte ». Aucun repli en mémoire. Redis ne stocke que le SHA-256 du jeton ; son TTL fait respecter la durée de session.
**Portée :** seules les sessions et la limite de connexion sont partagées. Le moteur (pistes, alertes, MQTT, base des incidents et
journal d'audit) reste propre à chaque processus : plusieurs processus sans moteur commun voient des situations différentes. Les
limites de l'IA et de l'audit sont aussi par processus. Pour la redondance, voir
[haute disponibilité](operations.md#haute-disponibilité).

**Rôles.** `role` est obligatoire (la configuration ne se charge pas sans lui, et `dronewatch-keygen` exige `--role`). Chaque rôle
inclut les droits du précédent :

| Rôle | Peut |
|---|---|
| `viewer` | lire l'état, les alertes, les capteurs, les incidents, le WebSocket ; voir le résumé de la décision sur une alerte |
| `operator` | + confirmer et rejeter les alertes, interroger l'assistant IA |
| `admin` | + modifier la disposition des capteurs et prévisualiser la couverture (démo), lire le journal d'audit |

Le serveur vérifie le rôle sur chaque route (un test de garde fait échouer la CI si une route n'en a pas) ; l'interface se
contente de masquer ce qui n'est pas permis. Un rôle insuffisant donne 403 et une entrée `denied` au journal. Sans connexion
(démo sans utilisateurs, ou `dashboard.auth: disabled` délibéré), l'anonyme n'est **que viewer** : il lit sans rien modifier. Un
rôle inconnu dans une session n'accorde rien.

**Fail-closed :** en mode `live`, le service ne démarre pas sans au moins un utilisateur (le message renvoie à
`dronewatch-keygen`). En mode `demo` avec des utilisateurs configurés, la connexion est aussi obligatoire. Les mots de passe font
au moins 12 caractères (`dronewatch-keygen` refuse les plus courts).

**Protections.**
- **Session :** un long jeton aléatoire dans le cookie `dw_session` (`HttpOnly`, `SameSite=Strict`, `Secure` sous HTTPS). Le
  serveur ne garde que le SHA-256 du jeton. Avec le stockage en mémoire par défaut, un redémarrage déconnecte tout le monde. La
  déconnexion détruit la session côté serveur ; le WebSocket se ferme en un balayage (≤0,5 s). À l'expiration d'une session, son
  WebSocket est aussi fermé.
- **Force brute :** 8 tentatives au plus en 5 minutes depuis une adresse (une connexion réussie remet le compteur à zéro), puis
  429 avec `Retry-After` ; même le bon mot de passe est refusé pendant le blocage. Une tentative est comptée de façon atomique
  AVANT la vérification, une rafale parallèle ne contourne donc pas la limite (vérifié : 30 requêtes simultanées donnent
  exactement 8 vérifications et 22 refus). La vérification coûte autant pour un nom existant ou inexistant (le temps ne révèle pas
  quels noms existent) et la réponse d'erreur est identique. Les mots de passe trop longs sont rejetés avant hachage.
- **Requêtes intersites forgées :** connexion et déconnexion n'acceptent que `application/json` (le formulaire d'un autre site ne
  peut pas l'envoyer) ; `Origin`, s'il est présent, doit correspondre à l'hôte (WebSocket compris). Cookie `SameSite=Strict`.
- **En-têtes :** `Cache-Control: no-store`, `X-Frame-Options: DENY` et `frame-ancestors 'none'` (le tableau de bord ne peut pas
  être intégré ailleurs), `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`.
- **Content-Security-Policy :** les scripts, les styles, les polices et le worker de la carte ne viennent que du service
  lui-même ; ni `unsafe-inline` ni `unsafe-eval`, un balisage injecté ne peut donc pas exécuter de code. `connect-src` et
  `img-src` nomment aussi `https://tiles.openfreemap.org`, mais seulement quand les tuiles en ligne sont activées délibérément
  (`map.online_tiles: true`) et qu'il n'y a pas de fichier de carte local (voir [carte et couverture](map-and-coverage.md)). La bibliothèque de cartographie (MapLibre GL JS, build CSP) est
  servie depuis `static/vendor`, pas depuis un CDN.
- **Audit :** les connexions, déconnexions, échecs et blocages sont tous journalisés (nom et adresse, jamais le mot de passe ;
  le nom est échappé, un saut de ligne ne peut pas forger une entrée). Voir [journal d'audit](operations.md#journal-daudit).

**Limites.**
- La limite de tentatives est par adresse de client. Derrière un NAT ou un reverse proxy, tous les clients ont la même adresse
  (avec Docker, la passerelle `172.x.0.1`) : un attaquant peut bloquer la connexion de tous. Derrière un proxy, définissez
  `FORWARDED_ALLOW_IPS` (alors seulement `dronewatch-serve` prend l'adresse dans `X-Forwarded-For`), et le proxy doit réécrire
  lui-même cet en-tête.
- Changer un mot de passe ou un rôle : relancer `dronewatch-keygen`, modifier la configuration et redémarrer le service (ce qui
  déconnecte tout le monde).
- L'IP du journal est `request.client.host`. L'application ne lit pas elle-même `X-Forwarded-For` ; `dronewatch-serve` n'analyse
  les en-têtes de proxy que si `FORWARDED_ALLOW_IPS` (proxys de confiance) est défini. Sinon, derrière un reverse proxy, le journal
  montre l'adresse du proxy.
- Le schéma de l'API (`/openapi.json`, `/docs`, `/redoc`) est désactivé.
- Pas d'authentification à deux facteurs. Un tableau de bord exposé à Internet devrait se trouver derrière un proxy avec SSO ou
  VPN.
- L'attribut `Secure` du cookie est posé quand la requête arrive en HTTPS ; derrière un proxy qui termine le TLS, définissez
  `COOKIE_SECURE=1`.
- L'émulateur se connecte lui-même (`--dashboard-user NOM`, mot de passe dans `DRONEWATCH_DASHBOARD_PASSWORD`, pas dans les
  arguments). Les vrais capteurs n'ont pas besoin de se connecter au tableau de bord.

## Dépendances et builds

Les images du service, des sauvegardes et de Patroni n'installent les paquets Python qu'aux versions exactes et avec les hachés
SHA-256 inscrits dans le dépôt (`pip install --require-hashes`) : une version nouvelle ou remplacée n'entre pas d'elle-même
dans un build. Les actions de la CI sont désignées par commit, pas par tag. Dependabot propose des mises à jour chaque semaine,
y compris pour `deploy/ha-cluster`. Il ne propose ni nouvelle version majeure de PostgreSQL ni nouvelle version mineure
d'etcd : pour celles-ci, un cluster existant demande une mise à niveau planifiée, que la CI, partant de données vides, ne
testerait pas.

Après un changement de dépendances dans `pyproject.toml`, régénérez le fichier de verrouillage avec
[uv](https://docs.astral.sh/uv/) ; un test (`tests/test_lock.py`) échoue s'il ne satisfait plus `pyproject.toml` :

```sh
uv pip compile --universal --generate-hashes --extra redis --extra postgres pyproject.toml requirements-build.in -o requirements-lock.txt
# l'image Patroni du cluster, depuis deploy/ha-cluster/patroni :
uv pip compile --universal --python-version 3.13 --generate-hashes requirements.in -o requirements.txt
uv pip compile --universal --python-version 3.13 --generate-hashes requirements-build.in -o requirements-build.txt
```

uv conserve les versions déjà présentes dans le fichier de sortie ; ajoutez `--upgrade-package NOM` pour en faire avancer une.

Ne sont pas fixés : les outils de développement et de test, l'extra `map`, les paquets système installés par `apt` et les images
de base (fixées par tag, pas par empreinte).

## Ce qui n'est pas couvert

- La clé du capteur figure aussi dans chaque message MQTT (second contrôle dans le service, indépendant des réglages du broker).
  Le canal est chiffré, elle n'est donc pas visible sur le réseau, mais le service la voit, de même que quiconque possède le mot
  de passe du service sur le broker. On pourrait remplacer la clé par une signature (HMAC), mais le serveur devrait alors garder
  la clé elle-même au lieu de son haché.
- Les certificats clients (TLS mutuel) ne sont pas exigés : les clients sont authentifiés par identifiant et mot de passe
  (broker) et par clé (service). On peut les activer à part (`require_certificate true`), ce qui change la distribution des accès
  aux capteurs.
- Les mots de passe de `deploy/mosquitto.passwd` sont hachés en PBKDF2-SHA512 avec 101 itérations (format imposé par le broker) :
  suffisant pour de longues clés aléatoires, pas pour des mots de passe choisis par un humain.
- Les clés et mots de passe de `deploy/config.yaml`, `deploy/mosquitto.passwd` et `docker-compose.yml` sont des valeurs de
  démonstration publiques, et la CA à usage unique ne convient pas à une confiance entre organisations.

C'est pourquoi `docker-compose.yml` ne publie par défaut les ports 8000 et 8883 que sur `127.0.0.1`. Ne les exposez (`0.0.0.0` ou
adresse d'une interface) qu'après avoir remplacé tous les secrets de démonstration (clés des capteurs, mots de passe du broker,
utilisateur du tableau de bord), installé vos certificats et examiné les limites ci-dessus, en particulier la limite de tentatives
derrière un NAT.

## Événements non fiables

Les événements (HTTP, MQTT) ne sont pas fiables : le moteur rejette tout ce qui ne doit pas atteindre le filtre : valeurs
infinies et NaN, `range_m` hors de `(0, 1,5 × max_range]`, `|elevation_deg| > 90`, `ts` de plus de 2 s ou à plus de 2 s dans le
futur (décalage d'horloge), `sensor_id` qui n'est pas une chaîne. Le schéma HTTP interdit `NaN`/`Infinity` (422 sans renvoyer les
valeurs). Les rejets sont comptés dans `stats.events_rejected`.
