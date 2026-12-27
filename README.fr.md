# Drone Watch

[English](README.md) · **Français**

[![CI](https://github.com/Nostradam4ik/drone-watch/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Nostradam4ik/drone-watch/actions/workflows/ci.yml)

Détection de drones multicapteurs. Un radar, un détecteur RF et un capteur acoustique ne voient chacun qu'une partie de la
situation ; Drone Watch fusionne leurs mesures en **une piste par drone**, situe chaque piste par rapport aux zones protégées
et déclenche des alertes que l'opérateur confirme ou rejette.

![Tableau de bord en direct : pistes sur une carte 3D hors ligne de Paris, zones protégées et couverture des capteurs](docs/images/dashboard-live.fr.png)

*Mode démo avec un essaim simulé.*

## Points forts

**Pistage**
- Filtres de Kalman étendus à modèles multiples interactifs (IMM), fenêtrage de Mahalanobis, affectation hongroise,
  triangulation à partir des seuls relèvements.
- La panne d'un radar est détectée : les règles concernées sont désactivées et les capteurs RF et acoustique continuent le
  pistage à partir des seuls relèvements. Cela fonctionne bien moins bien avec plusieurs cibles : voir
  [santé des capteurs](docs/fr/api.md#santé-des-capteurs-et-panne-de-radar).
- En terrain accidenté, l'altitude est donnée **au-dessus du sol sous la cible**, et le temps avant l'impact tient compte de la pente.

**Carte et couverture**
- Une carte 3D servie depuis un seul fichier local : aucun serveur de tuiles tiers n'apprend quelle zone est surveillée.
- La couverture de la zone protégée, avec les bâtiments et le relief qui masquent la ligne de visée.
- Une vue « à partir de quelle hauteur » qui montre où un drone peut voler bas sans être vu, et un pire cas optionnel avec
  les arbres.

**Exploitation**
- Le tableau de bord et la page de connexion existent en anglais, français et ukrainien : la langue du navigateur est
  utilisée d'abord, un sélecteur figure dans l'en-tête, et l'assistant répond dans la même langue.
- Décision de l'opérateur sur chaque alerte, rejeu des incidents (une minute avant et après), état des capteurs.
- Sauvegardes chiffrées de [SQLite](docs/fr/operations.md#sauvegardes-sqlite) (service en marche) et de
  [PostgreSQL](docs/fr/operations.md#sauvegardes-postgresql) : chaque copie est ouverte, contrôlée et
  comparée au journal d'audit précédent. Une seconde machine peut en récupérer sa propre copie,
  et les échecs peuvent envoyer un message.
- Secours à chaud sur un nœud, ou deux nœuds de données plus un témoin avec PostgreSQL (Patroni) et Redis Sentinel.
- Un assistant optionnel qui répond aux questions sur les données en direct et les incidents passés (RAG sur Qdrant, appels
  d'outils sur Mistral).

**Sécurité**
- Une clé par capteur, MQTT uniquement en TLS avec des ACL par capteur, HTTPS pour l'API, le tableau de bord et WebSocket.
- Rôles (viewer, operator, admin), mots de passe hachés avec scrypt, journal d'audit en ajout seul chaîné par hachage.
- Refus par défaut (*fail-closed*) : le mode réel ne démarre pas sans clés de capteurs ni utilisateurs du tableau de bord.

![Hauteur de visibilité : la hauteur minimale à laquelle le radar ou le RF voit un drone, pour chaque cellule de la zone](docs/images/visibility-floor.fr.png)

## Démarrage rapide

Python 3.12+.

```sh
pip install -e ".[dev]"
python -m uvicorn dronewatch.service.app:app --port 8000
```

Ouvrez http://127.0.0.1:8000 : mode démo avec un simulateur d'essaim intégré, en HTTP simple, pour localhost uniquement.

La plateforme complète en HTTPS avec des certificats de démonstration : `docker compose up --build`, puis
https://localhost:8000 (détails de connexion : [sécurité](docs/fr/security.md)).

Pour la carte 3D, générez le fichier de carte une fois, sur une machine connectée à Internet :

```sh
pip install -e ".[map]"
dronewatch-mapbuild --lat 48.8584 --lon 2.2945 --radius-km 12 --out data/map/paris.pmtiles
```

Les bâtiments, le relief et les arbres sont des fichiers séparés : voir [carte et couverture](docs/fr/map-and-coverage.md).

## Documentation

| Sujet | Contenu |
|---|---|
| [Carte et couverture](docs/fr/map-and-coverage.md) | carte hors ligne, éditeur de disposition des capteurs, couverture, hauteur de visibilité, arbres, bâtiments, relief, radars réels |
| [Configuration et API](docs/fr/api.md) | configuration YAML, API HTTP et WebSocket, format des événements, rejeu des incidents, état des capteurs |
| [Sécurité](docs/fr/security.md) | clés des capteurs, ACL MQTT, TLS, HTTPS, connexion au tableau de bord et rôles |
| [Exploitation](docs/fr/operations.md) | journal d'audit, haute disponibilité, sauvegardes, évaluation du pistage, limites de charge, assistant IA |
| [Déploiement du cluster HA](deploy/ha-cluster/README.fr.md) | deux nœuds de données et un témoin |

## Développement

```sh
pytest              # tests (certains nécessitent PostgreSQL et sont ignorés sans lui)
ruff check .        # linter
mypy                # vérification des types de src/
```

Tests du tableau de bord dans un navigateur : `pip install -e ".[dev,browser]" && python -m playwright install chromium`, puis
`pytest -m browser`.

```
src/dronewatch/
    fusion/       modèles, pisteur, simulateur, visualisation (python -m dronewatch.fusion.run)
    service/      service FastAPI : moteur, authentification, tableau de bord, MQTT, configuration, static/
    service/ai/   assistant de l'opérateur : client Mistral, index Qdrant, outils, agent
    emulator/     émulateur de capteurs, bibliothèque standard uniquement (dronewatch-emulate)
tests/            pytest
docker/           Dockerfiles du service et de l'émulateur
deploy/           configuration de démo, broker MQTT, générateur de certificats, cluster HA
scripts/          vérifications du cluster et exercices de panne
```

Le code du tableau de bord se compose de `service/static/index.html` (balisage seul) et de `service/static/app/` (modules ES ;
`index.html` ne charge que `main.js`). Les textes de l'interface sont dans `lang_en.js`, `lang_fr.js` et `lang_uk.js` ; un
nouveau texte va dans les trois, et `tests/test_i18n.py` échoue s'il manque une traduction ou si un texte est écrit en dur. L'état partagé se trouve dans l'objet `S` de `core.js`. Un nouveau fichier doit aussi
figurer dans `APP_FILES` (`app.py`), sinon le serveur ne le sert pas ; un test le vérifie.

## Limites, en toute franchise

- **Toutes les mesures des capteurs sont simulées.** Une [comparaison appariée](docs/fr/operations.md#trajectoires-enregistrées-et-capteurs-simulés) utilise les trajectoires enregistrées de 30 vols de drone et de 43 oiseaux. Le dépôt ne contient aucun enregistrement de capteurs réels.
  [`dronewatch-eval`](docs/fr/operations.md#évaluer-la-qualité-du-pistage) (OSPA, RMSE, pistes manquées et fausses,
  changements d'identifiant, fausses alertes par heure) fait tourner le vrai moteur sur un enregistrement et est prêt pour des
  données réelles, mais **aucune précision sur du matériel réel n'est revendiquée**.
- **Aucune défense contre les oiseaux pour l'instant.** Le radar voit un oiseau comme un petit drone et les capteurs RF et
  acoustiques ne l'entendent pas : en simulation, presque chaque oiseau déclenche une alerte, soit
  [environ 400 fausses alertes par heure](docs/fr/operations.md#oiseaux-et-fausses-alertes-par-heure) pour une densité supposée de
  60 groupes d'oiseaux par heure. Les fausses détections aléatoires seules n'en ont déclenché aucune en 3 heures simulées.
- **Un second drone peut arriver sans nouvelle alerte.** Si un drone disparaît et qu'un autre apparaît dans les 3 s environ près
  de la trajectoire du premier, l'ancienne piste le reprend : il reste à l'écran et ne redéclenche une alerte que s'il entre dans
  une zone de niveau supérieur, ou s'il revient dans une zone `CRITICAL` après s'en être éloigné de plus de 50 m. En simulation, cela s'est produit dans 95-100 % des essais lorsqu'il apparaissait 0 à 30 m devant
  après 0,5 à 3 s (jusqu'à 90 m devant ou 50 m sur le côté dans une partie des essais à 3 s), et jamais à partir de 4 s. Un radar
  seul ne peut pas distinguer ce cas d'un même drone qui manœuvre pendant quelques détections manquées.
- La visibilité liée au relief, aux bâtiments et aux arbres n'a pas été vérifiée sur un site réel. La hauteur des arbres est
  une hypothèse.
- Cibles rapides (à réaction), en simulation seulement : une cible qui passe en ligne droite devant un radar à 450-1000 km/h
  est détectée, en général en 1,5 à 2 s et, dans le pire de 100 essais, en 13 s. Elle ne reste que 10 à 45 s dans la portée
  d'un radar de 1,5 à 3 km. Plusieurs cibles rapides, de fortes manœuvres à grande vitesse et la vitesse maximale d'un radar
  réel n'ont pas été vérifiées.
- Ces chiffres supposent des horloges de capteurs synchronisées (NTP) : le pisteur utilise le `ts` de chaque événement pour
  savoir à quel instant du balayage la mesure a été faite. Une horloge de capteur en retard de 0,5 s ou plus sur le service
  double à peu près l'erreur de position dans l'essaim simulé (de 4,3 à 9,8 m) et provoque plus de changements d'identifiant.
- Un radar qui envoie moins souvent que `scan_dt` doit le déclarer : `period_s: 1.0` sur ce capteur dans la configuration.
  Sans cela, une piste vue par le seul radar n'est jamais confirmée. En simulation, un radar à 1 Hz confirme une cible après
  quatre balayages (en général 3 s, 95 % des essais en moins de 9 s), contre 1,5 à 2 s à 2 Hz. Le radar le
  plus lent accepté balaie une fois en 4 s : voir [radar lent](docs/fr/operations.md#radar-lent-avec-capteurs-rf-ou-acoustiques).
- Le cluster à deux nœuds et ses sauvegardes n'ont été testés que sur une seule machine, pas sur de vrais serveurs.
- Les noms de drones affichés dans la démo sont des profils de simulation.
- Les mots de passe et clés de `docker-compose.yml` et `deploy/` sont des **secrets de démonstration publics**. Remplacez-les
  pour tout usage au-delà d'une démo locale.
- Les outils en ligne de commande, les journaux, les messages d'erreur bruts de l'API et les commentaires du code sont en
  ukrainien. Les noms de zones personnalisés de votre configuration sont affichés tels quels.

## Licence et données

[MIT](LICENSE). Données cartographiques © les contributeurs d'OpenStreetMap (ODbL), build Protomaps. Polices : Noto Sans,
Space Grotesk, JetBrains Mono (SIL OFL).
