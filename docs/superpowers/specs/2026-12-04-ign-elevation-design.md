# IGN LiDAR HD ground and building heights for coverage

## Intent
The coverage map sometimes promises "visible" where a building actually blocks the view. This matters most for low drones.
Cause: buildings without a height in OpenStreetMap get an assumed 10 m, and the ground (SRTM-based) is a median 9 m higher
than IGN LiDAR HD at Montmartre (cities include roofs). The two errors partly cancel, so fixing only the ground makes false
promises worse (9.6 % to 16.5 %).

Measured (Montmartre and Belleville, 1.5 km radius, drone at 30 m): IGN ground plus a 90th-percentile building height cut
false promises from 4-10 % to 1-4 %. At 60 and 120 m they were at most 0.3 points worse. Missed visibility was mostly lower
(one case rose from 7 to 9 %). Limit: the reference and the heights come from the same IGN surface model, so this is not an
independent check.

## Goals
- An optional one-off command that produces better ground and building files for an area in France.
- Fewer false "visible" cells for low targets.

## Non-goals
Other countries, downloads while the service runs, dashboard changes, changes to coverage or tracker logic.

## Anti-goals
A file that silently promises more than before: no guessed ground, no building lowered to nothing.

## Approaches
- **A (chosen): new command writing new ground and building files.** Service code unchanged, easy to revert. The area is
  limited by download size, and everything outside it counts as blocked.
- **B: take only building heights from IGN.** Keeps the 12 km ground file, but removes far fewer misses (Belleville, mast
  25 m: 24 % against 10 %, measured at the 75th percentile).
- Rejected: fetching IGN from the running service (needs internet at run time).

## Design
Command `dronewatch-ign`:

    dronewatch-ign --lat 48.8865 --lon 2.3408 --radius-km 3 \
        --buildings data/map/buildings.npz \
        --out-dem data/map/dem-ign.npz --out-buildings data/map/buildings-ign.npz

- Source: IGN Géoplateforme WMS (`https://data.geopf.fr/wms-r`), LiDAR HD layers MNT (ground) and MNS (surface). No key.
  The User-Agent is only the tool name.
- Ground file: same format as `dronewatch-dem` (Web Mercator tile grid, zoom 15, about 3 m per pixel at Paris), from MNT.
- Buildings file: same format as `dronewatch-buildings`. For each footprint fully inside the area, height = 90th percentile
  of MNS minus MNT over the footprint (the centre pixel if the footprint is smaller than a pixel).
- The old height is kept when less than half of the footprint has data, when the building is not fully inside the area, or when IGN gives less than
  2 m (for example a building newer than the survey).
- If `min_height` is not below the new height, it becomes 0 (solid down to the ground).
- Any missing ground data, a bad server answer, or an area outside coverage: stop with an error and write nothing.
- Default radius 3 km, maximum 6 km. Existing files are never overwritten by the defaults.
- The summary prints how many buildings changed and how many kept the old height.
- The operator switches by setting `map.dem` and `map.buildings` in the config.

## Constraints
- No new dependencies (numpy and the standard library).
- Tests run offline with a fake server answer.
- Docs in `docs/en` and `docs/fr`, covering: outside the area is blind; the download tells IGN which area you are interested
  in; attribution under IGN's licence (check the exact wording).
- The tracker also uses the ground file (height above ground, impact point): check it with the new file.

## Acceptance
Rerun the two-site measurement with the files the command produced (3 m grid; the numbers above used 2 m). With a 30 m drone
false promises must be lower than today; at 60 and 120 m not worse by more than 0.5 points. If this fails, report it and do
not ship.

## Left to the builder
Request tiling, retries, module layout.
