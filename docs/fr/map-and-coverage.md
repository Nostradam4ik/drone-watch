# Carte et couverture

[← Retour au README](../../README.fr.md) · [English](../en/map-and-coverage.md)

## Carte hors ligne

Le tableau de bord affiche une vraie carte 3D autour du site (MapLibre). Le réglage `origin: {lat, lon}` indique où se trouve
sur la Terre le point (0, 0) des coordonnées des capteurs (`position` est en mètres : est, nord). Par défaut : la tour Eiffel,
à Paris.

**Les coordonnées sont de vrais mètres.** Les degrés et les mètres sont convertis par une projection locale exacte sur
l'ellipsoïde WGS84 (le même code côté serveur, `dronewatch/geo.py`, et dans le navigateur, `static/app/geo.js` ; un test les
compare). Elle remplace une règle sphérique de 111 320 m par degré, qui à la latitude de Paris étirait l'axe nord de 0,10 % et
raccourcissait l'axe est de 0,19 %, soit jusqu'à environ 6 m à 3 km. Cela compte quand on compare des pistes à un journal GPS
(`dronewatch-gps2truth`) et quand bâtiments et relief doivent s'aligner sur les capteurs. Les positions des capteurs dans la
configuration sont déjà en mètres et ne changent pas. L'erreur d'aller-retour est de quelques millimètres sur 5 km. Les fichiers
de bâtiments, de relief et d'arbres stockent des degrés : ils n'ont pas besoin d'être reconstruits.

La carte tient dans **un seul fichier à vous** au lieu de venir d'un serveur tiers : un serveur de tuiles externe voit quelle
zone l'opérateur observe, et la carte disparaît sans Internet. Générez le fichier une fois, là où Internet est disponible :

```sh
pip install -e ".[map]"
dronewatch-mapbuild --lat 48.8584 --lon 2.2945 --radius-km 12 --out data/map/paris.pmtiles   # ~60 Mo, 3 minutes
```

La commande met les répertoires en cache et télécharge les tuiles par lots de taille limitée. Prévoyez de l’espace temporaire pour la nouvelle archive et les tuiles. Le fichier de sortie est remplacé une fois la construction réussie.

Le service trouve seul `data/map/paris.pmtiles` (le chemin est `map.pmtiles` ; docker-compose monte `./data/map` dans le
conteneur). `/api/config` indique le mode de carte :

- **offline** : votre propre fichier, aucune requête externe (le service sert la carte, les libellés et les polices ; le
  fichier de carte exige une connexion) ;
- **online** : pas de fichier, mais `map.online_tiles: true` est activé volontairement : les tuiles viennent alors
  d'OpenFreeMap, qui voit la zone ;
- **none** (par défaut sans fichier) : pas de fond de carte, seulement les zones, les capteurs et les cibles.

Données : © les contributeurs d'OpenStreetMap (ODbL), build Protomaps. Polices : Noto Sans, Space Grotesk, JetBrains Mono
(SIL OFL).

## Éditeur de disposition des capteurs (démo uniquement)

En `mode: demo`, le bouton « ✎ Placer », à côté du titre des capteurs, ouvre l'éditeur : choisissez
un type et cliquez sur la carte pour ajouter un capteur ; faites-le glisser pour le déplacer ; `×` dans la liste le supprime ;
« Rétablir par défaut » rétablit les capteurs d'origine.

Les zones sont déduites des radars (le mode démo ne lit pas les zones de la configuration) : autour de chaque radar, une zone
tampon (40 % de sa portée, « attention ») et une zone critique (1/6 de sa portée, « menace ») ; pour un radar de 1500 m, soit
600 et 250 m. Ajoutez, déplacez ou supprimez un radar et ses zones suivent. Sans radar (capteurs de relèvement seuls), des
zones de 600 et 250 m sont placées autour du centre des capteurs.

Les capteurs de la palette sont idéaux : sans biais ni retard. Chaque modification est une nouvelle disposition complète
(`PUT /api/layout` ; `DELETE /api/layout` rétablit celle d'origine) : le serveur la valide (12 capteurs au plus, à moins de
5 km du centre, au moins un radar ou deux capteurs de relèvement), relance la simulation et ouvre une nouvelle session de
pistage. En `mode: live`, l'éditeur est indisponible (409) : les capteurs réels ont des clés et des ACL sur le broker et sont
définis dans la configuration.
Les modifications sont enregistrées dans l’ordre. Vous pouvez continuer à modifier les capteurs pendant un enregistrement.

Avec Docker, `docker compose --profile sandbox up -d --build` lance une démo sur https://localhost:8001 (profil `sandbox`,
configuration `deploy/config.demo.yaml`, sans utilisateurs, donc en lecture seule) à côté du service réel sur le port 8000.
Sans Docker : `python -m uvicorn dronewatch.service.app:app --port 8001`.

Quand le fichier des bâtiments (`map.buildings`) est chargé, les drones simulés de la démo volent au moins 5 m au-dessus du toit
qui est sous eux : ils ne traversent pas les bâtiments, et un piqué se termine sur le toit. Le sol de la démo est plat, la hauteur
du toit est donc mesurée à partir de zéro. Sans le fichier, les vols restent inchangés.

## Carte épurée

Seules les cibles hostiles, en piqué ou sélectionnées portent leur modèle et leur altitude ; les autres n'affichent que leur
numéro (et `?` quand l'altitude n'est pas crédible). Les libellés des zones, des portées et des capteurs s'effacent devant
ceux des cibles, sauf pour un capteur dont le contact est perdu : son libellé n'est jamais masqué.

## Couverture de la zone tampon

La couverture reste masquée tant qu'on ne la demande pas : le bouton **Couverture** sur la carte l'affiche, et le navigateur
retient ce choix. Pendant le placement des capteurs, elle est toujours visible. Elle fonctionne en mode démo comme en mode
réel (`GET /api/coverage` pour les capteurs actuels, `POST` pour une disposition en cours de déplacement dans l'éditeur ;
calcul côté serveur) :

| Classe | Signification |
|---|---|
| complète | radar + triangulation par relèvements ou second radar + identification RF |
| bonne | un radar : position et altitude |
| faible | capteurs de relèvement seuls : approximatif, sans altitude |
| aveugle | aucun capteur ne voit |

Les relèvements sont jugés fiables quand ils se croisent à 20° ou plus ; des capteurs alignés avec la cible ne donnent que
« bonne ». Le panneau latéral affiche la part de chaque classe et la part où le RF peut identifier le modèle du drone.

## À partir de quelle hauteur un drone est vu

Une case dans la légende recolore la même zone : pour chaque cellule, la hauteur minimale **au-dessus du sol** à partir de
laquelle (et au-dessus) au moins un radar ou un capteur RF voit le drone, par tranches : jusqu'à 10, 30, 60, 120 m, au-delà,
et « non vu » (jusqu'à 500 m). On voit ainsi où un drone pourrait voler bas sans être remarqué. Le calcul est exact le long de
chaque rayon et n'est fait que sur demande (`/api/coverage?floor=true`).

L'acoustique n'est pas comptée (rien ne la masque), le faisceau vertical du radar est pris en compte (voir [faisceau
vertical](#faisceau-vertical) : au-dessus de son bord supérieur, près du radar, un drone n'est pas vu non plus), le RF ne donne
qu'une direction, et les parties de bâtiments en surplomb sont considérées comme pleines. Sans fichiers de bâtiments et de
relief, la vue ne montre que la portée et le secteur, et le tableau de bord le dit.

## Précision de localisation d'un drone

Une autre case recolore la zone selon l'**erreur de position théorique** (1σ, en mètres) d'une cible à la hauteur de la
couverture (`/api/coverage?accuracy=true`). C'est la borne de Cramér-Rao pour un seul balayage : chaque capteur qui voit la
cellule ajoute son information de Fisher (distance, azimut et site pour un radar, azimut seul pour le RF et l'acoustique), et
l'inverse de la somme donne la meilleure erreur qu'un estimateur puisse atteindre sans historique de mouvement. Tranches :
jusqu'à 5, 10, 25, 50, 100 m, plus de 100 m (pas de position exploitable : par exemple un seul capteur de relèvement, qui ne
donne pas la distance) et non vu. Le panneau affiche aussi la médiane.

Ce qui n'est **pas** inclus : biais des capteurs, latence et coordonnées erronées des capteurs. C'est une borne pour des
capteurs calibrés. `python -m dronewatch.fusion.accuracy_bench` fait tourner toute la chaîne (simulation des capteurs et
pistage) sur une trajectoire connue et compare l'erreur réelle à cette borne. Sur les scénarios intégrés, le pistage reste
sous la borne avec des capteurs idéaux (il moyenne dans le temps). Un décalage non calibré du radar (8 m en distance, 1° en
azimut) pousse l'erreur à environ 1,6 fois la borne, et l'étalonnage par vol de référence la ramène dessous (environ 11,5 m
avant, 4,9 m après, dans le scénario d'essaim). En pratique : se fier à la carte pour des capteurs calibrés, et calibrer par
vol de référence.

## Étalonner les capteurs par un vol de référence

Un capteur n'est jamais installé exactement comme sur le papier. `dronewatch-calibrate` prend les événements enregistrés pendant
que votre propre drone volait, son journal GNSS et la configuration du service, et estime pour chaque capteur **ensemble** : où il
se trouve réellement (est, nord), son décalage d'azimut, pour un radar aussi les décalages de distance et d'élévation, et le
décalage d'horloge au-delà du `latency_s` configuré. Pour les microphones, le temps de trajet du son est pris en compte.

```sh
dronewatch-gps2truth --csv flight.csv --config deploy/config.yaml --alt-col alt --alt-offset 130 --out gps.jsonl
dronewatch-calibrate --events flight.jsonl --truth gps.jsonl --config deploy/config.yaml --json calibration.json
```

La commande **ne modifie jamais la configuration** : elle affiche chaque correction avec son incertitude et un fragment à recopier.
Ce qu'un vol ne permet pas de déterminer est signalé et exclu du fragment. Par exemple, un seul cercle dans un seul sens autour
d'un capteur ne distingue pas une horloge en retard d'un capteur tourné. Volez en cercles de **rayons différents, dans les deux
sens, à deux hauteurs**, et pas seulement autour du capteur. Il faut des événements bruts : le `bias` configuré n'est pas soustrait,
les corrections sont des valeurs complètes.

La position ne vaut que ce que vaut le GNSS : un décalage constant du récepteur passe intégralement dans la position du capteur et
ne se voit pas dans les données. L'outil suppose 2 m (1σ) et l'inclut dans l'incertitude de position ; réglez `--gps-error` (proche
de 0 en RTK). Les horloges du GNSS et des capteurs doivent être communes (NTP ou GPS) : le même décalage sur tous les capteurs
signifie que le journal est décalé.

Résultat du simulateur (30 installations aléatoires : erreur de position 5 m, azimut 3°, distance 8 m, élévation 1°, latence jusqu'à
0,5 s ; deux cercles de 250 et 450 m ; précision ensuite mesurée sur le scénario d'essaim, avec un décalage GNSS de 2 m et un bruit
de 0,7 m) :

| capteurs | RMSE, m | changements d'identifiant par passe |
|---|---|---|
| comme sur le papier | 23,7 | 3,9 |
| décalages médians seuls (ni position, ni horloge) | 10,2 | 2,9 |
| `dronewatch-calibrate` | 5,3 | 1,7 |
| connaissance parfaite | 4,5 | 1,7 |

Le radar et le détecteur RF ont été étalonnés ; le **microphone (bruit 10°, 700 m) n'a pas pu l'être**, et l'outil l'a dit dans les
30 passes. Avec un journal GNSS exact, le résultat était de 4,55 m. C'est de la simulation : rien n'est vérifié avec de vrais
capteurs, et les réflexions, les décalages dépendant de la direction ou une horloge qui dérive ne sont pas modélisés.

## Et si les arbres masquaient la vue

Une case distincte, décochée par défaut (`/api/coverage?trees=true`), recalcule la couverture et les hauteurs comme si les
arbres et les bois étaient opaques. Le fichier est généré à partir de la même carte hors ligne :
En mode précision, si vous cochez les arbres, la légende indique aussi la hauteur supposée ou signale que les données sont indisponibles.

```sh
dronewatch-trees --pmtiles data/map/paris.pmtiles --out data/map/trees.npz   # ~8 Mo pour Paris
```

Si l’extraction des arbres échoue à la lecture de l’archive, le message indique le fichier et, pour une tuile endommagée, ses coordonnées. Le fichier d’arbres existant reste intact.

C'est un **pire cas fondé sur des hypothèses, pas des données d'obstacles**. La carte ne connaît que l'emplacement des arbres
et le contour des bois. Hypothèses : même hauteur `map.tree_height_m` (12 m) pour tous, un arbre isolé occupe environ 5×5 m,
les bois sont pleins (clairières ignorées). Un signal peut traverser en partie le feuillage, ce que le modèle ignore. Les
broussailles ne sont pas comptées, ni les arbres à moins de 10 m d'un capteur (un bois masque tout de même au-delà, même si le
capteur s'y trouve). Le résultat réel se situe en général entre la carte sans arbres et la carte avec, mais des arbres plus
hauts que l'hypothèse pourraient masquer davantage. Le pisteur et les alertes ignorent les arbres. Sans le fichier, le tableau
de bord indique que les arbres NE sont PAS pris en compte.

## Bâtiments

Avec un fichier de contours des bâtiments, le radar et le RF ne voient une cible que si aucun bâtiment plus haut ne se trouve
entre eux et elle (à la hauteur `map.target_alt_m`, 30 m par défaut) ; les cellules derrière des bâtiments deviennent plus
faibles ou aveugles. Le fichier est tiré de la même carte hors ligne, sans nouveau téléchargement :

```sh
dronewatch-buildings --pmtiles data/map/paris.pmtiles --out data/map/buildings.npz   # ~40 Mo, une demi-minute
```

La hauteur du capteur au-dessus du sol est la troisième coordonnée de `position: [est, nord, hauteur]` (champ `height` dans
l'éditeur) ; un radar sur un toit ou un mât voit par-dessus les bâtiments plus bas.

Limites du modèle : les cours intérieures sont ignorées, les arbres ne comptent que via la case optionnelle ci-dessus ;
OpenStreetMap ne connaît pas la hauteur de la plupart des bâtiments, qui reçoivent 10 m par hypothèse (indiqué dans le résumé
de l'outil) : c'est une estimation, pas une garantie ; les capteurs acoustiques ne sont pas masqués (le son contourne les
bâtiments). Sans le fichier, la couverture ignore les bâtiments, la réponse contient `los: false` en l'absence d'autres données
d'obstacles, et l'éditeur le signale. Cela ne concerne que la couverture : la règle du pisteur « le radar aurait dû le voir »
ne dépend pas des bâtiments.

## Relief

Un fichier séparé des altitudes du sol, lui aussi généré une fois (Internet n'est nécessaire que pour le téléchargement) :

```sh
dronewatch-dem --lat 48.8584 --lon 2.2945 --radius-km 12 --out data/map/dem.npz   # ~2,5 Mo, quelques secondes
```

Source : tuiles publiques Terrarium (AWS Open Data, collection Mapzen : SRTM NASA/USGS, GMTED2010, modèles nationaux), environ
25 m par pixel au zoom 12 ; le service (`map.dem`) lit le fichier avec numpy seul. Avec lui, un rayon qui passerait sous le sol
est bloqué : une colline masque ce qui se trouve derrière, et un radar au sommet voit en contrebas. Les bâtiments reposent sur
le sol (hauteur du toit = sol + hauteur du bâtiment). Les hauteurs du capteur et de la cible sont mesurées depuis le sol à leur
emplacement. La précision altimétrique est d'environ ±5 à 10 m (en ville, SRTM capte aussi les toits) ; la courbure terrestre
est ignorée (environ 0,3 m sur 2 km). **Hors du fichier, la hauteur est inconnue et la visibilité y est considérée comme
bloquée** (mieux vaut ne pas promettre de couverture que d'en promettre trop) : un capteur hors du fichier ne couvre rien. Le
rayon du fichier doit englober les zones et les capteurs. À Paris, ville plate, l'effet est faible (environ 100 m de dénivelé
sur 12 km) ; en collines et en montagne, il est déterminant.

### Le relief dans le pisteur

Mode réel uniquement (le simulateur de démo suppose un sol plat). Le même `map.dem` ramène dans un seul référentiel d'altitude
des capteurs posés sur des sols différents. L'altitude d'une cible sur le tableau de bord, dans les alertes et les rejeux est la
hauteur **au-dessus du sol sous la cible** ; le temps avant l'impact et le point d'impact sont calculés jusqu'à l'intersection
avec la pente ; un piqué est détecté d'après la descente réelle, si bien qu'un vol en palier au-dessus d'une colline n'en est
pas un. Là où le fichier ne couvre pas, l'altitude est affichée comme inconnue.

Si le fichier ne couvre pas le point (0, 0) ou l'un des capteurs, ou s'il est illisible, le pisteur considère tout le sol comme
plat, journalise une `ERROR`, et le tableau de bord affiche un bandeau rouge avec la raison (`terrain_error` dans la trame
d'état ; `/api/config` → `terrain: false`). Sans aucun fichier, pas de bandeau : c'est le modèle plat ordinaire. `position[2]`
est la hauteur du capteur au-dessus du sol qui le porte : n'y mettez pas d'altitude absolue, le fichier l'ajoute. Cela n'a été
vérifié que sur un relief artificiel dans les tests, pas sur des enregistrements réels.

## Sol et hauteurs de bâtiments précis en France (IGN)

Facultatif. `dronewatch-ign` remplace les deux fichiers ci-dessus par des données du levé LiDAR HD de l'IGN (France
uniquement, sans clé) :

```sh
dronewatch-ign --lat 48.8584 --lon 2.2945 --radius-km 3   # data/map/dem-ign.npz et data/map/buildings-ign.npz
```

Indiquez ensuite les nouveaux fichiers dans `map.dem` et `map.buildings` de la configuration. Pour revenir en arrière,
remettez les anciens chemins : les fichiers d'origine ne sont pas modifiés. Les contours des bâtiments viennent du fichier
existant `data/map/buildings.npz` (`--buildings` pour un autre).

- Sol : terrain nu, environ 3 m par pixel. Hauteur d'un bâtiment : presque le point le plus haut du toit (90e centile de la
  surface moins le sol à l'intérieur du contour).
- Un bâtiment garde son ancienne hauteur quand l'IGN a des données pour moins de la moitié de son contour, quand il n'est pas entièrement dans la zone, ou quand
  l'IGN y montre moins de 2 m (par exemple construit après le levé). Des arbres au-dessus d'un toit peuvent le faire paraître
  plus haut.
- Un bâtiment qui garde son ancienne hauteur repose désormais sur le sol de l'IGN. Là où celui-ci est plus bas que l'ancien,
  le toit se retrouve plus bas qu'avant, et la couverture derrière lui peut promettre davantage.
- Des données de sol manquantes (par exemple hors de France) arrêtent la commande et rien n'est écrit.
- **La zone est un carré centré sur `--lat`, `--lon`, et `--radius-km` est la moitié de son côté** : la valeur par défaut 3
  donne 6 × 6 km, le maximum 6 donne 12 × 12 km. **Elle doit contenir l'origine de la configuration, le point (0, 0), ainsi
  que tous les capteurs et les zones.** En dehors, la visibilité est considérée comme bloquée, et le pisteur revient à un sol
  plat si l'origine ou un capteur est à l'extérieur. Ajoutez `--config chemin/vers/config.yaml` : la commande vérifie cela
  avant de télécharger, refuse et n'écrit rien si l'origine, un capteur ou une zone (avec son rayon) sort du carré.
- Hauteurs dans le fichier produit : quand chaque bâtiment a reçu sa hauteur IGN, la mention « 10 m supposés » est effacée ;
  sinon elle reste.
- C'est plus petit que le rayon de 12 km du fichier de relief ci-dessus : les endroits couverts au-delà du carré deviennent
  aveugles.
- Le téléchargement indique au serveur de l'IGN quelle zone vous intéresse. Lancez-le là où c'est acceptable.
- Mention : IGN LiDAR HD, Licence Ouverte (Etalab) 2.0.

La vérification a été faite par rapport au même levé IGN, pas par rapport à un vrai capteur sur le terrain.

## Modèles de radars réels

Le groupe « modèles réels » de la palette contient des radars aux caractéristiques publiées : Robin Radar IRIS, Echodyne
EchoGuard, Blighter A422 (180°) et A402 (90°). Leurs fiches techniques sont conservées localement dans `docs/datasheets/`
(exclu de git : les PDF ne sont pas versionnés, les sources sont listées dans `sources`).

Règle du catalogue (`SENSOR_TYPES`, champ `real`, vérifiée par `tests/test_catalog.py`) : chaque paramètre de simulation
(portée, secteur, précision, probabilité de détection, fausses alarmes) est soit confirmé par la fiche technique (`known`), soit
marqué comme hypothèse (`assumed`), et le tableau de bord l'affiche à côté des sources. Ce que la fiche indique sans que la
simulation le modélise (fréquence de rafraîchissement, classification) va dans `extra`. Pour les modèles réels,
`max_range` est la portée de détection d'un petit drone selon la fiche (quand elle existe), et non la portée technique du radar.
C'est souvent une borne basse (« plus de 1 km »), la valeur réelle peut donc différer. Pour ajouter un modèle, placez sa fiche
dans `docs/datasheets/` (localement) et ne saisissez que ce qu'elle contient.

## Secteur de vision

Un capteur peut regarder un secteur plutôt que tout autour : `heading` (degrés de compas, nord = 0) et largeur `fov_deg`. Hors
du secteur, il ne voit rien, ni en simulation ni dans la couverture, et le pisteur n'attend pas de confirmation de sa part. Dans
l'éditeur, un capteur à secteur porte une poignée blanche sur son axe de visée : faites-la glisser pour le tourner. La palette
propose un « radar sectoriel 120° » générique (paramètres du radar moyen ; aucun modèle précis). En `mode: live`, le secteur se
règle avec `heading_deg` et `fov_deg` à côté du capteur (360 par défaut, tout autour) ; l'émulateur les lit dans `/api/config`.

## Probabilité de détection et taille du drone

Un capteur ne voit pas un drone avec la même probabilité à toute distance. Le simulateur, l'émulateur et la couverture
utilisent l'équation radar : le rapport signal sur bruit décroît en R⁴ pour un radar (aller et retour) et en R² pour les
capteurs RF et acoustiques (ils reçoivent ce que le drone émet). Le drone est une cible fluctuante (Swerling I), donc pour une
détection Pd = Pfa^(1/(1+SNR)). Étalonnage : à la `max_range` du capteur, pour le drone de référence, Pd vaut le `pd` du
catalogue. Plus près elle est plus haute, plus loin elle chute : un radar à pd 0,9 à 1500 m a 0,99 à 750 m et 0,22 à 3000 m
(où `max_range` le coupe de toute façon).

La taille du drone change ce que voit un radar (pas le RF ni le son). Les classes et leur visibilité relative viennent de la
fiche IRIS (essais réels) : nano (jusqu'à 250 g) 1,1 km, micro (0,9 kg) 3,1 km, mini (2,9 kg) 3,7 km, petits avions et type
Shahed 7,6 km. Avec R⁴, un nano est environ 63 fois moins visible qu'un micro. La loi en R⁴ elle-même est confirmée par la
fiche Blighter : ses portées pour une SER de 0,01, 0,1, 1 et 10 m² diffèrent exactement de la racine quatrième de la SER.
Chaque drone du catalogue a une classe (hypothèse d'après le type et la taille, pas une SER mesurée ; en cas de doute, la
classe inférieure, pour ne pas surestimer la couverture).

Le bruit de mesure vaut au mieux celui de la fiche (il ne s'améliore pas de près). Quand le signal est plus faible que pour le
drone de référence à `max_range`, l'erreur croît en 1/√SNR : un petit drone lointain est localisé plus grossièrement.

La légende a un choix de taille de drone (`/api/coverage?target=nano|micro|mini|small`, micro par défaut). Une cellule compte
comme vue par un radar s'il détecte ce drone au moins un balayage sur deux (Pd ≥ 0,5). Par exemple, un radar de 1500 m ne voit
un nano aussi souvent que jusqu'à environ 860 m. La carte de précision utilise le même modèle de bruit.

Hypothèses : le drone de référence de chaque `max_range` est un micro (IRIS le dit ; EchoGuard et Blighter citent un DJI
Phantom, proche du micro ; capteurs génériques par hypothèse) ; Pfa = 1e-6 par cellule de résolution (valeur de manuel, aucune
fiche ne la donne) ; le `pd` à `max_range` reste une hypothèse (aucune fiche ne donne de probabilité avec sa portée). Le
pisteur utilise toujours le bruit de la fiche : de vrais radars peuvent fournir le SNR par détection, les nôtres non, donc
pour une cible faible le pisteur est un peu trop confiant.

## Faisceau vertical

Un radar ne voit aussi que dans un faisceau vertical : largeur `vfov_deg` (d'après la fiche technique) et inclinaison
`tilt_deg` (degrés au-dessus de l'horizon, telle qu'installée : aucune fiche ne dit où pointe le faisceau). Au-dessus ou
au-dessous du faisceau, il ne voit rien. Près d'un radar à faisceau étroit, il existe un cône au-dessus de lui où un drone
n'est pas vu : avec un faisceau de 20° pointé sur l'horizon, un drone à 120 m est au-dessus du faisceau à moins d'environ
680 m, à 60 m à moins d'environ 340 m. Incliner le faisceau vers le haut réduit le cône mais ouvre un trou sous le faisceau
pour les drones bas et lointains.
L’émulateur tient compte de la hauteur du capteur pour la distance et l’élévation radar ainsi que pour le temps de propagation du son. Sans hauteur indiquée, il utilise zéro.

D'après les fiches : IRIS 60°, EchoGuard 80°, Blighter A400 20° (antennes W20S, standard ; aussi 30° étendu, ou M10S 10° ou
15° : réglez `vfov_deg` en conséquence). Les radars génériques n'ont pas de limite (180°). Dans l'éditeur, un radar à faisceau
limité a un champ d'inclinaison à côté de sa hauteur ; en `mode: live`, réglez `vfov_deg` et `tilt_deg` à côté du capteur. Le
faisceau est pris en compte dans la simulation, l'émulateur, la couverture, les cartes « à partir de quelle hauteur » et de
précision.

Le pisteur l'utilise dans la règle « le radar doit la voir » (une piste dans la couverture d'un radar que celui-ci ne confirme
pas est supprimée comme fausse, et aucune alerte n'est levée sans radar). Le radar n'est dispensé que lorsqu'il ne peut
physiquement pas voir la cible :

- la hauteur de la cible a été mesurée par un radar : on attend du radar qu'il la voie seulement si la cible est sûrement dans
  le faisceau (deux écarts-types de hauteur et de distance). Au bord ou au-dessus du faisceau, son silence ne prouve rien :
  un drone qui survole le radar garde sa piste, portée par les relèvements ;
- la hauteur n'est connue que par les relèvements (une hypothèse, une centaine de mètres d'incertitude) : on attend toujours du
  radar qu'il la voie, sauf si la cible est sûrement hors du faisceau. Le comportement prudent existant est conservé : un faux
  croisement de relèvements près du radar est toujours supprimé. Le prix : un drone jamais vu par un radar et qui ne vole que
  dans le cône au-dessus de lui est supprimé aussi.

Le bord du faisceau est net dans le modèle ; un vrai radar perd la cible progressivement près du bord.

## Vitesse du son

Un capteur acoustique entend un drone là où il était `distance / 343` secondes plus tôt : 2 s à 700 m, pendant lesquelles un drone
à 20 m/s parcourt environ 40 m ; le relèvement pointe donc derrière lui de plusieurs degrés. Le pisteur en tient compte : il
cherche l'instant où le son a quitté la cible, en supposant une vitesse constante, et le simulateur comme l'émulateur de capteurs
retardent le son de la même façon. La RF et le radar n'ont pas ce retard.

- `latency_s` d'un capteur acoustique ne couvre que **le traitement et la transmission**. S'il incluait déjà le temps de trajet
  du son, diminuez-le, sinon le retard est compté deux fois.
- Seule la distance horizontale est utilisée. Un relèvement ne dit rien de l'altitude, et faire dépendre le retard de celle-ci
  amenait le filtre à « apprendre » l'altitude à partir du bruit d'azimut (en simulation, des pistes dérivaient à des kilomètres
  sous terre). Le coût est d'environ 0,02 s pour un drone à 60 m de haut et à 300 m.
- 343 m/s correspond à l'air sec à 20 °C ; entre -10 et +35 °C la vitesse va de 325 à 352 m/s. Le vent n'est pas modélisé.

En simulation avec quatre microphones et sans radar, le retard de l'estimation le long de la trajectoire est passé de 14 m à 0 m
à 15 m/s et de 29 m à 1 m à 30 m/s. Avec un radar, les résultats ne changent pas : le radar domine. Avec un seul détecteur RF et
un seul microphone, cas où le pistage est déjà faible (environ la moitié du temps de cible manquée), il n'y a pas de gain et les
cibles manquées passent de 52,0 à 53,6 % (40 passes, à la limite de la significativité). Non vérifié sur du matériel réel.

Types : radar longue portée (3000 m, précision grossière), moyen (1500 m), courte portée (800 m, précis), détecteur RF,
acoustique.

## Hauteurs estimées négatives

Un point d’interrogation dans le champ de hauteur signale une estimation à plus de 0,5 m sous le sol. Les écarts plus faibles sont arrondis à zéro au mètre près. La fiche de la piste indique de combien elle est inférieure au niveau du sol. Ce signalement ne modifie ni le suivi ni les alertes.
