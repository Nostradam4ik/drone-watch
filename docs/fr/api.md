# Configuration et API

[← Retour au README](../../README.fr.md) · [English](../en/api.md)

## Lancement

Le paquet s'installe depuis la racine du dépôt (disposition `src` : sans installation, `dronewatch` ne s'importe pas). En
exploitation réelle ou avec Docker, le HTTPS est servi par `python -m dronewatch.service.serve` (ou `dronewatch-serve`) avec
`TLS_CERT_FILE` et `TLS_KEY_FILE` ; sans eux, il ne démarre pas (voir [sécurité](security.md#https-pour-lapi-le-tableau-de-bord-et-websocket)).
`docker compose up --build` lance l'ensemble avec des certificats de démonstration sur https://localhost:8000. Connexion au
tableau de bord : utilisateur `demo`, mot de passe dans `docker-compose.yml` (variable `DRONEWATCH_DASHBOARD_PASSWORD` du
service `emulator` ; secret de démonstration public).

## Configuration

Tout se règle en YAML, sans toucher au code. Les fichiers de configuration sont livrés dans le paquet.

- [config.yaml](../../src/dronewatch/service/config.yaml) : la configuration active. Par défaut `mode: demo` (simulateur d'essaim intégré).
- [config.example.yaml](../../src/dronewatch/service/config.example.yaml) : exemple du mode réel avec un commentaire (en ukrainien) pour chaque champ.

Votre propre fichier : `CONFIG=chemin/vers/fichier.yaml python -m uvicorn dronewatch.service.app:app --port 8000`.

En `mode: live`, il n'y a pas de simulateur ; les événements arrivent sur `POST /api/events`. En `mode: demo`, les blocs
`sensors` et `zones` sont vérifiés mais pas utilisés : le simulateur fournit les capteurs, et les zones sont déduites de ses
radars (voir [carte et couverture](map-and-coverage.md)). Les réglages d'alerte sont lus dans le fichier dans les deux modes.

La configuration est validée au démarrage : un type de capteur inconnu, des identifiants en double, une portée négative et, en mode réel,
des zones manquantes ou l'absence de radar (sans deux capteurs de relèvement) produisent une erreur claire plutôt qu'une panne
silencieuse. Il en va de même pour un champ inconnu (faute de frappe ; le message propose le nom le plus proche), une clé (ou une
fusion YAML `<<`) répétée dans un même bloc, NaN ou l'infini, et un `center` de zone qui n'a pas exactement deux nombres. Un fichier contenant des champs
inconnus, que les versions précédentes ignoraient, doit être nettoyé avant la mise à jour.

## Langues de l'interface

Le tableau de bord et la page de connexion existent en anglais, français et ukrainien. La première visite suit la langue du
navigateur (anglais si ce n'est aucune des trois) ; le choix du sélecteur de l'en-tête est mémorisé dans le navigateur, et les
fenêtres de panneaux détachées le suivent. La traduction se fait dans le navigateur : l'API et la base gardent les textes
d'origine (par exemple les noms de zones dans le journal des incidents), un même serveur sert donc des utilisateurs de langues
différentes. `POST /api/ai/ask` accepte `lang` (`en`, `fr`, `uk` ; `uk` par défaut) et l'assistant répond dans cette langue.

## API HTTP et WebSocket

| Méthode | Chemin | Description |
|---|---|---|
| POST | `/api/events` | un lot de détections de capteurs (format ci-dessous) |
| GET | `/api/state` | pistes actuelles et état des capteurs |
| GET | `/api/sensors` | santé des capteurs : `OK` / `WAITING` / `LOST` |
| GET | `/api/config` | capteurs et zones |
| GET | `/api/coverage` | couverture de la zone ; `?floor=true`, `?accuracy=true`, `?trees=true`, `?target=nano|micro|mini|small` (voir [carte et couverture](map-and-coverage.md)) |
| GET | `/api/incidents` | journal des alertes (SQLite ; `DB_PATH`, par défaut `./data/incidents.db`) ; `?status=new\|confirmed\|dismissed` |
| POST | `/api/incidents/{id}/review` | décision de l'opérateur `{status, note?}` : confirmer ou rejeter (auteur tiré de la session, historique conservé). Elle ne fait qu'étiqueter l'alerte : elle ne supprime aucune alerte future et ne modifie ni le pisteur ni les zones |
| GET | `/api/incidents/{id}/replay` | enregistrement de rejeu (images des cibles avant et après l'alerte, disposition des capteurs et zones à ce moment) ; 404 s'il n'y en a pas |
| GET | `/api/audit` | journal d'audit (admin uniquement) : `?limit=` 1..1000, 100 par défaut, les plus récents d'abord |
| WS | `/ws` | flux d'état, deux fois par seconde |

Quelles routes exigent une connexion ou un rôle : [sécurité](security.md#connexion-au-tableau-de-bord).

## Format des événements

L'azimut est un relèvement au compas : dans le sens horaire depuis le nord.

```json
{"sensor_id": "radar1", "ts": 1760000000.5, "azimuth_deg": 212.0, "range_m": 640.0, "elevation_deg": 4.5}
```

Une mesure radar peut inclure `target_class`. Les valeurs exactes sont `drone`, `bird` (oiseau),
`aircraft` (aéronef habité), `vehicle` (véhicule terrestre) et `other` (autre classe explicite).
Si la classe est inconnue, omettez le champ. En HTTP, en MQTT et dans les fichiers JSONL d’évaluation,
une valeur inconnue, trop longue ou d’un autre type est ignorée sans perdre la mesure valide ni le lot.
Seuls les capteurs configurés comme radars peuvent fournir cette indication.

Une piste active avec identification RF porte `rf_current` : le modèle sur lequel les données RF récentes concordent en ce moment,
`conflict`, ou `null` sans accord stable (au moins 3 balayages sur 1 seconde, le dernier datant de moins de 3 secondes).
Contrairement à `rf_change`, ce champ n'est pas limité à un changement toutes les 30 secondes.

Une piste active peut inclure `radar_hint` avec `sources` (chaque entrée contient `sensor_id` et `class`),
la `class` commune (null si les radars divergent) et `conflict`. Sans vote stable, le champ est absent.
Cette indication ne modifie jamais les alertes.

Pour les capteurs de relèvement (RF, acoustique), `sensor_id`, `ts` et `azimuth_deg` suffisent. Les événements de plus de 2 s
sont rejetés.

`ts` est l'instant où la mesure a été faite (secondes Unix). Le pisteur l'utilise pour comparer la mesure avec la position de
la cible à cet instant, en corrigeant au plus d'un `scan_dt`. Gardez les horloges des capteurs synchronisées avec le service
(NTP) : une horloge en retard décale les positions d'au plus la distance que la cible parcourt en un `scan_dt`.

## Rejeu des incidents

Le bouton « ▶ Rejouer » d'une carte d'alerte montre, sur la même carte, ce que faisaient toutes les cibles durant
la minute précédant l'alerte et la minute suivante : curseur de temps, pause, ×1/×4, Échap ou « ✕ Fermer » pour revenir
au direct. Les alertes en direct, les notifications et le son restent actifs pendant le rejeu. Le rejeu est en lecture seule
(rôle viewer) et n'est pas inscrit au journal d'audit.

Le moteur garde en mémoire un tampon circulaire d'images (une tous les `step_s`, toutes les cibles confirmées : position,
vitesse, niveau, appartenance). Quand une alerte se déclenche, l'instantané des `before_s` secondes est écrit aussitôt dans la
table `incident_replays` (pour qu'une panne ne le fasse pas perdre), puis `after_s` secondes sont ajoutées ; la disposition des
capteurs et les zones sont enregistrées avec les images. Rien n'est écrit en période calme. Chaque enregistrement est borné
(images, 100 cibles au plus par image) et ceux de plus de `retention_days` jours sont supprimés. L'ensemble des enregistrements
occupe au plus `max_mb` : au-delà, les plus anciens sont supprimés plus tôt, quelle que soit la décision sur leur alerte, et le
journal du service le signale une fois. Les alertes, les décisions et le journal d'audit ne sont jamais supprimés. Un fichier
SQLite ne rétrécit pas, mais la place libérée est réutilisée. Un échec d'écriture est
seulement journalisé : le pistage n'en souffre pas. Les incidents antérieurs à cette fonction n'ont pas d'enregistrement.

```yaml
replay:
  enabled: true
  before_s: 60
  after_s: 60
  step_s: 1.0
  retention_days: 30
  max_mb: 5000
```

## Sons d'alarme et écran figé

Le navigateur n'autorise le son qu'après un clic sur la page ; le bouton de l'en-tête en montre l'état. Chaque nouvelle alerte
sonne une fois, et une alerte `CRITICAL` répétée sonne de nouveau. Un piqué sonne aussi. Les cibles amies restent muettes. Une
cible d'appartenance **inconnue** sonne dans une zone `CRITICAL` et en piqué, mais pas dans une zone `WARNING` : c'est le plus
souvent un oiseau, seules la carte d'alerte et la notification apparaissent. Une cible hostile sonne aussi dès que sa piste est
dans une zone, avant l'alerte. Un seul signal par seconde au plus ; celui qui tombe dans cette seconde sonne à l'image suivante.

Si aucune image n'arrive pendant 3 secondes (ou 6 balayages, si c'est plus long), une bannière rouge indique qu'il n'y a plus de
données en direct, la carte devient grise, un signal doux retentit et la page ouvre une nouvelle connexion. Une connexion ouverte
ne suffit pas à prouver que les données sont en direct.

## Carte d'alerte

Une carte montre le niveau, le modèle et le camp, le numéro de la cible, l'heure, la zone et la vitesse, puis les deux boutons de
décision. Un clic sur la carte, ou sur « ⋯ », ouvre le reste : les preuves, le commentaire et « ▶ Rejouer ». Si un seul type de
capteur a confirmé la cible, les preuves sont toujours visibles.

Après une décision, le panneau propose « Annuler » pendant 10 secondes. L'annulation réécrit la décision précédente ; les deux
entrées restent dans l'historique et dans le journal d'audit. Le second clic d'un double-clic est ignoré : il ne peut pas décider
de l'alerte suivante.

Ordre : `CRITICAL` sans décision, `WARNING` sans décision, alertes sans décision de cibles connues en dernier comme amies, alertes
décidées. Une alerte amie sans décision n'est repliée dans la ligne finale que tant que des données RF récentes et concordantes
confirment que sa cible en direct est amie. Elle compte toujours comme sans décision et déclenche toujours une notification. Si les
données RF se contredisent, changent ou ne sont plus à jour, ou si la piste a disparu, la carte est visible. Une alerte dont la
cible en direct a contredit « amie » ne serait-ce qu'une fois est classée comme une alerte ordinaire.

## Alertes sans décision

Le panneau affiche les 30 alertes les plus récentes. Une alerte `CRITICAL` plus ancienne reste à l'écran tant qu'un opérateur ne l'a
pas confirmée ou écartée, et les alertes `CRITICAL` sans décision passent en premier. Jusqu'à 50 anciennes sont affichées ; l'en-tête
compte les autres (`alerts_hidden` dans `/ws`), et la suivante apparaît dès qu'une décision libère une place. Le service en garde au
plus 200 en mémoire et relit les autres dans le journal à mesure que des places se libèrent ; toutes les alertes y restent (`GET /api/incidents?status=new`).

Après un redémarrage ou un changement de leader, les alertes des dernières 24 heures reviennent du journal, sans son ni notification.
Dans `/ws`, une telle alerte porte `restored: true` : son numéro de piste vient d'une session précédente, elle n'est donc pas liée aux
cibles en direct. `quiet: true` marque une alerte plus ancienne sans décision, réaffichée sans signal.

## Prévision d'impact

Tant qu'une cible est en piqué, sa fiche nomme la zone du point d'impact prévu (ou indique qu'il est hors des zones), avec un
rayon r ; `/ws` et `/api/state` le transmettent sous la forme `impact: {x, y, r, zone, near_edge}`. La prévision suppose que
la cible garde son cap et sa vitesse de descente. r combine la dispersion de la prévision de trajectoire (erreur de la piste
et manœuvre modérée) avec une marge de 16 m. Tant que la cible vire (d'après son cap des 6 dernières secondes), r grandit
aussi de la distance jusqu'au point où elle tomberait si elle continuait à virer ; le point prévu reste sur la ligne droite.
Si une limite de zone se trouve à moins de r, la fiche signale que la zone est incertaine. Les alertes n'en dépendent pas. Le
temps avant le sol n'est affiché que pour les cibles en piqué.

**Quelle confiance accorder à r.** La marge a été choisie sur des piqués simulés pour qu'environ 68 % des impacts tombent
dans le cercle. Vérification sur 1200 autres piqués aléatoires droits, de plus en plus raides et en virage : 77 % dans les 3
dernières secondes, 73 % entre 3 et 6 s avant l'impact, 85 % plus tôt. C'est une moyenne et non une garantie pour chaque
piqué : entre 3 et 6 s, les piqués en virage tombaient dans le cercle dans 66 à 70 % des cas sur deux séries (56 à 60 % sans
l'élargissement). Quand le virage s'achève avant l'impact, le cercle est souvent plus large que nécessaire. Dans la même
simulation, la zone annoncée était juste environ 98 % du temps quand la fiche ne la disait pas incertaine. Rien de tout cela
n'a été vérifié sur de vrais drones ; le vent et la chute libre ne sont pas modélisés.

## Santé des capteurs et panne de radar

Le service surveille la dernière fois que chaque capteur s'est manifesté. Un silence plus long que `sensor_timeout_s` (5 s par
défaut) donne l'état `LOST` : le tableau de bord affiche un bandeau et un capteur en rouge, et `/api/health` renvoie
`degraded: true` avec `lost_sensors`.

Quand un radar tombe en panne, la règle « une cible dans la couverture radar doit être confirmée par le radar » est désactivée,
et une piste tenue par le RF et l'acoustique n'est pas supprimée. La position vient alors des seuls relèvements : l'erreur passe
de quelques mètres à des dizaines de mètres (visible dans la colonne d'erreur de la piste). Au retour du radar, les règles sont
réactivées.

**Sans radar, ne vous fiez pas à l'image quand il y a plusieurs cibles.** En simulation, avec des capteurs de relèvement
seuls et une cible, la piste manquait 4 % du temps et l'erreur de position (RMSE) était de 55 m. Avec trois cibles ou un essaim
de huit (deux ou trois capteurs de relèvement, y compris le cas d'un radar en panne), les cibles manquaient 25 à 41 % du temps,
23 à 41 % des images contenaient une fausse piste, et dans l'essaim de huit cibles avec trois détecteurs RF les pistes
changeaient d'identité environ 37 fois en 110 s. Une piste était associée à une cible à moins de 150 m. Ces chiffres viennent
de 30 exécutions par scénario, avec des dispositions de capteurs et des trajectoires créées pour le test : un autre site
donnera d'autres chiffres, et rien n'a été vérifié sur de vrais capteurs. Le bandeau affiché quand un radar est perdu indique
que des pistes peuvent être fausses, manquer ou changer de numéro. Une disposition sans aucun radar affiche en permanence un
avertissement avec le même conseil.

**Relèvements partagés.** Tant qu'aucun radar n'est actif (tous les radars configurés sont perdus, ou la disposition n'en a pas),
une piste ne prend plus un relèvement comme étant sûrement le sien. Des cibles proches l'une de l'autre vues d'un capteur donnent
presque le même relèvement, et un mauvais choix attire la piste vers la cible voisine. Chaque relèvement est donc partagé entre les
pistes proches selon sa probabilité, et le doute sur son origine reste dans l'erreur estimée de la piste. Avec un radar actif, rien
ne change. En simulation (trois détecteurs RF sans radar, huit cibles, deux scénarios, 80 exécutions chacun), les cibles entrées
dans une zone `CRITICAL` de 300 m sans alarme `CRITICAL` à moins de 150 m d'elles sont passées de 199 à 73 sur 1280.
Avec une à trois cibles, il n'y a pas de gain : 6 sur 240 au lieu de 2.

L'image n'en devient pas fiable pour autant. Dans une autre simulation (trois détecteurs RF, 30 exécutions, piste associée à une
cible à moins de 60 m), l'essaim de huit manquait encore 31 % du temps (46 % avant), et les pistes changeaient plus souvent
d'identité : 45 fois en 110 s au lieu de 28. Deux pistes proches ne restent séparées que si un même capteur donne à chacune un relèvement différent au
même balayage (le même relèvement envoyé deux fois ne compte pas, mais deux rapports légèrement différents d'une seule cible
compteraient), donc une seule piste peut encore représenter deux cibles : sans radar, ne comptez pas les drones d'après
l'image. Les chiffres du paragraphe précédent ont été mesurés avant ce changement.

**Portée sans radar.** Deux relèvements qui se croisent créent une piste jusqu'à la `max_range` des deux capteurs : indiquez donc dans
`max_range` ce que le capteur entend réellement. Les versions précédentes s'arrêtaient à 2500 m quel que soit le capteur. La position
d'une cible lointaine reste approximative : avec des capteurs distants de 1 km, des centaines de mètres à 5 km.

**Heartbeat.** Sans lui, « le ciel est vide » et « le capteur est mort » se ressemblent. Chaque capteur doit donc envoyer
`{"sensor_id": "radar1", "heartbeat": true}` à chaque balayage (HTTP ou MQTT), même s'il ne voit rien. Un capteur sans
heartbeat fonctionne aussi, mais peut apparaître `LOST` en période calme, et un balayage où le radar n'a rien dit du tout ne
compte pas comme « le radar n'a pas vu la cible ». La démo et l'émulateur envoient eux-mêmes des heartbeats (émulateur :
`--no-heartbeat` les désactive).
