# Map and coverage

[← Back to the README](../../README.md) · [Français](../fr/map-and-coverage.md)

## Offline map

The dashboard shows a real 3D map around the site (MapLibre). The `origin: {lat, lon}` setting says where on Earth the point
(0, 0) of the sensor coordinates lies (`position` is in metres: east, north). The default is the Eiffel Tower, Paris.

**Coordinates are true metres.** Degrees and metres are converted with an exact local projection on the WGS84 ellipsoid (the
same code on the server, `dronewatch/geo.py`, and in the browser, `static/app/geo.js`; a test compares them). It replaced a
spherical rule of 111,320 m per degree, which at the latitude of Paris stretched the north axis by 0.10 % and shrank the east
axis by 0.19 %, up to about 6 m at 3 km. This matters when you compare tracks with a GPS log (`dronewatch-gps2truth`) and when
buildings and terrain must line up with the sensors. Sensor positions in the configuration are already metres and are not
affected. Round trip error is a few millimetres within 5 km. Building, terrain and tree files store degrees, so they did not
need rebuilding.

The map lives in **one file of your own** instead of coming from someone else's server: a third-party tile server sees which
area the operator is looking at, and the map disappears without Internet. Build the file once, where Internet is available:

```sh
pip install -e ".[map]"
dronewatch-mapbuild --lat 48.8584 --lon 2.2945 --radius-km 12 --out data/map/paris.pmtiles   # ~60 MB, 3 minutes
```

The builder caches directories and downloads tile data in bounded batches. Allow temporary disk space for the new archive and the tile data. It replaces the output only after the build succeeds.

The service picks up `data/map/paris.pmtiles` on its own (the path is `map.pmtiles`; docker-compose mounts `./data/map` into
the container). `/api/config` shows the map mode:

- **offline**: your own file, no external requests (the service serves the map, labels and fonts; the map file needs a sign-in);
- **online**: no file, but `map.online_tiles: true` is set deliberately: tiles then come from OpenFreeMap, which sees the area;
- **none** (default without a file): no base map, only zones, sensors and targets.

Data: © OpenStreetMap contributors (ODbL), Protomaps build. Fonts: Noto Sans, Space Grotesk, JetBrains Mono (SIL OFL).

## Sensor layout editor (demo only)

In `mode: demo`, the "✎ Place sensors" button next to the sensors heading opens the editor: choose a type and
click on the map to add a sensor; drag it to move it; `×` in the list removes it; "Reset to default" restores the built-in set.

Zones are derived from the radars (demo mode does not read zones from the configuration): around each radar there is a buffer
zone (40 % of its range, "warning") and a critical zone (1/6 of its range, "threat"); for a 1500 m radar these are 600 and
250 m. Add, move or remove a radar and its zones follow. Without radars (bearing-only sensors), 600 and 250 m zones are placed
around the centre of the sensors.

Sensors from the palette are ideal: no biases or delays. Every change is a complete new layout (`PUT /api/layout`;
`DELETE /api/layout` restores the built-in one): the server validates it (at most 12 sensors, within 5 km of the centre, at
least one radar or two bearing sensors), restarts the simulation and starts a new tracking session. In `mode: live` the editor
is unavailable (409): live sensors have keys and broker ACLs and are defined in the configuration.
Edits are saved in order. You can continue editing while a save is in progress.

With Docker, `docker compose --profile sandbox up -d --build` starts a demo at https://localhost:8001 (profile `sandbox`,
configuration `deploy/config.demo.yaml`, no users, so view only) next to the main live service on port 8000. Without Docker:
`python -m uvicorn dronewatch.service.app:app --port 8001`.

When the buildings file (`map.buildings`) is loaded, the simulated demo drones fly at least 5 m above the roof under them, so
they do not pass through buildings; a dive ends on the roof. The demo ground is flat, so roof height is measured from zero.
Without the file the flights are unchanged.

## Calm map

Only hostile, diving and selected targets carry their model and altitude; the others show just their number (and `?` when
the altitude is not believable). Zone, range and sensor labels give way to target labels, except a sensor that has lost
contact: its label is never hidden.

## Coverage of the buffer zone

Coverage is off until asked for: the **Coverage** button on the map turns it on, and the browser remembers the choice.
While sensors are being placed it is always shown. It works in demo and live modes (`GET /api/coverage` for the current
sensors, `POST` for a layout still being dragged in the editor; computed by the server):

| Class | Meaning |
|---|---|
| full | radar + triangulation from bearings or a second radar + RF identification |
| good | a radar: position and altitude |
| weak | bearing sensors only: rough, no altitude |
| blind | nobody sees it |

Bearings count as reliable when they cross at 20° or more; sensors in line with the target only give "good". The side panel
shows the share of each class and the share where RF can identify the drone model.

## Visible from what height

A checkbox in the legend recolours the same zone: for each cell, the lowest drone height **above ground** from which (and
above) at least one radar or RF sensor sees it, grouped as up to 10, 30, 60, 120 m, higher, and "not seen" (up to 500 m).
This shows where a drone could fly low and unnoticed. It is computed exactly along each ray, only on request
(`/api/coverage?floor=true`).

Acoustic sensors are not counted (nothing occludes them), RF gives a direction only, the radar's vertical beam is taken into
account (see [vertical beam](#vertical-beam): above its upper edge near the radar a drone is not seen either), and
overhanging parts of buildings are treated as solid. Without building and terrain files the view shows only range and sector,
and the dashboard says so.

## How accurately a drone is located

Another checkbox recolours the zone by the **theoretical position error** (1σ, metres) of a target at the coverage height
(`/api/coverage?accuracy=true`). It is the Cramér-Rao bound for a single scan: every sensor that sees the cell adds its
Fisher information (range, azimuth and elevation for a radar, azimuth only for RF and acoustic), and the inverse of the sum
is the best error any estimator could reach without motion history. Groups: up to 5, 10, 25, 50, 100 m, over 100 m (no usable
fix: for example a single bearing sensor, which gives no distance) and not seen. The panel also shows the median.

What it does **not** include: sensor bias, latency (or the travel time of sound) and wrong sensor coordinates. It is a bound for calibrated sensors.
`python -m dronewatch.fusion.accuracy_bench` runs the whole pipeline (sensor simulation and tracker) against a known
trajectory and compares the real error with this bound. On the built-in scenarios the tracker stays under the bound for
ideal sensors (it averages over time). An uncalibrated radar offset (8 m in range, 1° in azimuth) pushes the error about
1.6 times over it, and the reference-flight calibration brings it back under (about 11.5 m before, 4.9 m after, in the swarm
scenario). In practice: trust the map for calibrated sensors, and calibrate with a reference flight.

## Calibrating sensors with a reference flight

A sensor is never installed exactly as on paper. `dronewatch-calibrate` takes the events recorded while your own drone flew,
its GNSS log and the service config, and estimates for each sensor **together**: where it really stands (east, north), its
azimuth offset, for a radar also range and elevation offsets, and the clock offset beyond the configured `latency_s`. For
microphones the travel time of sound is taken into account.

```sh
dronewatch-gps2truth --csv flight.csv --config deploy/config.yaml --alt-col alt --alt-offset 130 --out gps.jsonl
dronewatch-calibrate --events flight.jsonl --truth gps.jsonl --config deploy/config.yaml --json calibration.json
```

It **never edits the config**: it prints each correction with its uncertainty and a fragment to copy. What a flight cannot
determine is marked as such and left out of the fragment. For example, one circle in one direction around a sensor cannot tell
a late clock from a rotated sensor. Fly circles of **different radius, in both directions, at two heights**, not only around
the sensor itself. Raw events are needed: the configured `bias` is not subtracted, the corrections are complete values.

Position is only as good as the GNSS: a constant offset of the receiver goes into the sensor position one to one and cannot be
seen in the data. The tool assumes 2 m (1σ) and includes it in the position uncertainty; set `--gps-error` (near 0 with RTK).
The GNSS and sensor clocks must be common (NTP or GPS): the same clock offset on every sensor means the log is shifted.

Simulator result (30 random installations: position error 5 m, azimuth 3°, range 8 m, elevation 1°, latency up to 0.5 s; two
circles of 250 and 450 m; accuracy then measured on the swarm scenario, with a GNSS offset of 2 m and 0.7 m noise):

| sensors | RMSE, m | ID switches per run |
|---|---|---|
| as on paper | 23.7 | 3.9 |
| median offsets only (no position, no clock) | 10.2 | 2.9 |
| `dronewatch-calibrate` | 5.3 | 1.7 |
| perfect knowledge | 4.5 | 1.7 |

The radar and the RF detector were calibrated; the **microphone (10° noise, 700 m) could not be**, and the tool said so in all
30 runs. With an exact GNSS log the result was 4.55 m. This is simulation: not checked with real sensors, and it does not
model reflections, offsets that depend on direction, or a drifting clock.

## What if trees block the view

A separate checkbox, off by default (`/api/coverage?trees=true`), recomputes coverage and heights as if trees and woods were
solid. The file is built from the same offline map:
In accuracy mode, selecting trees also shows the assumed height or a warning that tree data are unavailable.

```sh
dronewatch-trees --pmtiles data/map/paris.pmtiles --out data/map/trees.npz   # ~8 MB for Paris
```

If the tree extractor cannot read the archive, it reports the file and, for a damaged tile, its coordinates. A read failure leaves the existing tree file untouched.

This is a **worst case built on assumptions, not obstacle data**. The map only knows where trees stand and the outlines of
woods. Assumed: the same height `map.tree_height_m` (12 m) for all, a single tree occupies about 5×5 m, woods are solid
(clearings ignored). A signal may partly pass through foliage, which the model does not know. Scrub is not counted; neither are
trees closer than 10 m to a sensor (a wood still blocks further out, even if the sensor stands inside it). The real result
usually lies between the maps without and with trees, although trees taller than assumed could block more. The tracker and
alerts ignore trees. Without the file, the dashboard says that trees are NOT counted.

## Buildings

With a building outline file, radar and RF see a target only if no taller building stands between them and the target (at
height `map.target_alt_m`, 30 m by default); cells behind buildings become weaker or blind. The file is built from the same
offline map, with no new downloads:

```sh
dronewatch-buildings --pmtiles data/map/paris.pmtiles --out data/map/buildings.npz   # ~40 MB, half a minute
```

The sensor height above ground is the third coordinate of `position: [east, north, height]` (the `height` field in the
editor); a radar on a roof or mast sees over lower buildings.

Model limits: courtyards are ignored, trees only through the optional checkbox above; OpenStreetMap lacks the height of most
buildings, which get an assumed 10 m (shown in the tool's summary), so this is an estimate, not a guarantee; acoustic sensors
are not occluded (sound goes around buildings). Without the file, coverage ignores buildings, the response has `los: false` if
no other obstacle data is present, and the editor says so. This affects coverage only: the tracker rule "the radar should have
seen it" does not depend on buildings.

## Terrain

A separate ground elevation file, also built once (Internet is needed only for the download):

```sh
dronewatch-dem --lat 48.8584 --lon 2.2945 --radius-km 12 --out data/map/dem.npz   # ~2.5 MB, a few seconds
```

Source: public Terrarium tiles (AWS Open Data, Mapzen collection: SRTM NASA/USGS, GMTED2010, national elevation models),
about 25 m per pixel at zoom 12; the service (`map.dem`) reads the file with numpy alone. With it, a ray that would go below
ground is blocked: a hill hides what lies behind it, and a radar on a summit sees down the slopes. Buildings stand on the
ground (roof height = ground + building height). Sensor and target heights are measured from the ground at their own location.
Elevation accuracy is roughly ±5–10 m (in cities SRTM also picks up roofs); Earth curvature is ignored (about 0.3 m over 2 km).
**Outside the file the height is unknown and visibility there counts as blocked** (better not to promise coverage than to
promise too much): a sensor outside the file covers nothing. The file radius must include the zones and sensors. In flat Paris
the effect is small (about 100 m of elevation difference over 12 km); in hills and mountains it dominates.

### Terrain in the tracker

Live mode only (the demo simulator lives on flat ground). The same `map.dem` brings sensors standing on different ground into
one height system. Target altitude on the dashboard, in alerts and in replays is the height **above the ground under the
target**; time to impact and the impact point are computed to the intersection with the slope; a dive is detected from the
actual descent, so level flight over a hill does not count. Where the file does not cover a location, altitude is shown as
unknown.

If the file does not cover the point (0, 0) or any sensor, or cannot be read, the tracker treats all ground as flat, logs an
`ERROR`, and the dashboard shows a red banner with the reason (`terrain_error` in the state frame; `/api/config` →
`terrain: false`). With no file at all there is no banner: that is the ordinary flat model. A sensor's `position[2]` is its
height above the ground beneath it: do not enter an absolute elevation, the file adds it. This has been verified only on
artificial terrain in tests, not on real recordings.

## Precise ground and building heights in France (IGN)

Optional. `dronewatch-ign` replaces the two files above with data from the IGN LiDAR HD survey (France only, no key):

```sh
dronewatch-ign --lat 48.8584 --lon 2.2945 --radius-km 3   # data/map/dem-ign.npz and data/map/buildings-ign.npz
```

Then point `map.dem` and `map.buildings` in the config at the new files. To go back, restore the old paths: the original files
are not touched. It reads the existing `data/map/buildings.npz` (`--buildings` for another one) for the building outlines.

- Ground: bare terrain, about 3 m per pixel. Building height: nearly the highest point of each roof (90th percentile of
  surface minus ground inside the outline).
- A building keeps its old height when IGN has data for less than half of its outline, when it is not fully inside the area, or when IGN shows less
  than 2 m there (for example it was built after the survey). Trees over a roof can make it look taller.
- A building that keeps its old height now stands on the IGN ground. Where that is lower than the old ground, its roof ends
  up lower than before, and coverage behind it may promise more.
- Missing ground data (for example outside France) stops the command and nothing is written.
- **The area is a square centred on `--lat`, `--lon`, and `--radius-km` is half of its side**: the default 3 gives
  6 × 6 km, the maximum 6 gives 12 × 12 km. **It must contain the config origin, point (0, 0), and all sensors and zones.**
  Outside it visibility counts as blocked, and the tracker falls back to flat ground if the origin or a sensor is outside.
  Add `--config path/to/config.yaml` and the command checks this before downloading: it refuses, and writes nothing, if the origin,
  a sensor, or a zone (with its radius) lies outside the square.
- Heights in the output file: when every building got its IGN height, the "assumed 10 m" note is cleared; otherwise it stays.
- This is smaller than the 12 km radius of the terrain file above: places that were covered beyond the square become blind.
- The download tells the IGN server which area you are interested in. Run it where that is acceptable.
- Attribution: IGN LiDAR HD, Licence Ouverte (Etalab) 2.0.

This was checked against the same IGN survey, not against a real sensor in the field.

## Real radar models

The "real models" group of the palette contains radars with published specifications: Robin Radar IRIS, Echodyne EchoGuard,
Blighter A422 (180°) and A402 (90°). Their datasheets are kept locally in `docs/datasheets/` (excluded from git: the PDFs are
not committed, sources are listed in `sources`).

Catalogue rule (`SENSOR_TYPES`, field `real`, checked by `tests/test_catalog.py`): every simulation parameter (range, sector,
accuracy, detection probability, false alarms) is either confirmed by the datasheet (`known`) or marked as an assumption
(`assumed`), and the dashboard shows this next to the sources. What a datasheet states but the simulation does not model
(update rate, classification) goes into `extra`. For real models, `max_range` is the datasheet range for detecting a
small drone (where given), not the radar's technical range. It is often a lower bound ("over 1 km"), so the true value may
differ. To add a model, put its datasheet in `docs/datasheets/` (locally) and enter only what it states.

## Field of view

A sensor may look at a sector instead of all around: `heading` (compass degrees, north = 0) and width `fov_deg`. Outside the
sector it sees nothing, in the simulation and in coverage, and the tracker does not expect it to confirm a target. In the
editor a sector sensor has a white handle on its viewing axis: drag it to rotate. The palette has a generic "120° sector radar"
(parameters of the medium radar; not a specific model). In `mode: live` the sector is set with `heading_deg` and `fov_deg` next
to the sensor (default 360, all around); the emulator reads them from `/api/config`.

## Detection probability and drone size

A sensor does not see a drone with the same probability at every distance. The simulator, the emulator and coverage use the
radar equation: the signal-to-noise ratio falls as R⁴ for a radar (out and back) and R² for RF and acoustic sensors (they
receive what the drone emits). The drone is a fluctuating target (Swerling I), so for one detection
Pd = Pfa^(1/(1+SNR)). Calibration: at the sensor's `max_range`, for the reference drone, Pd equals the catalogue `pd`. Closer
it is higher, further it falls: a radar with pd 0.9 at 1500 m has 0.99 at 750 m and 0.22 at 3000 m (where `max_range` still
cuts it off).

Drone size changes what a radar sees (not RF or sound). Classes and their relative visibility come from the IRIS datasheet
(field tests): nano (up to 250 g) 1.1 km, micro (0.9 kg) 3.1 km, mini (2.9 kg) 3.7 km, small aircraft and Shahed types 7.6 km.
With R⁴ a nano drone is about 63 times less visible than a micro one. The R⁴ law itself is confirmed by the Blighter datasheet:
its ranges for RCS 0.01, 0.1, 1 and 10 m² differ exactly by the fourth root of the RCS. Each drone in the catalogue has a class
(an assumption by type and size, not a measured RCS; where unsure, the smaller class, so coverage is not overstated).

Measurement noise is the datasheet value at best (it does not improve closer). When the signal is weaker than for the reference
drone at `max_range`, the error grows as 1/√SNR, so a small drone far away is located more coarsely.

The legend has a drone size selector (`/api/coverage?target=nano|micro|mini|small`, micro by default). A cell counts as seen
by a radar when it detects that drone at least every second scan (Pd ≥ 0.5). For example, a 1500 m radar sees a nano drone that
often only up to about 860 m. The accuracy map uses the same noise model.

Assumptions: the reference drone for every `max_range` is micro (IRIS states it; EchoGuard and Blighter quote a DJI Phantom,
close to micro; generic sensors by assumption); Pfa = 1e-6 per resolution cell (a textbook value, no datasheet gives it); `pd`
at `max_range` is still an assumption (no datasheet gives a probability with its range). The tracker still uses the datasheet
noise: real radars may report SNR per detection, ours do not, so for a weak target the tracker is somewhat overconfident.

## Vertical beam

A radar also sees only within a vertical beam: width `vfov_deg` (from the datasheet) and tilt `tilt_deg` (degrees up from the
horizon, as installed: no datasheet says where the beam points). Above or below the beam it sees nothing. Near a radar with a
narrow beam there is a cone above it where a drone is not seen: with a 20° beam pointing at the horizon, a drone at 120 m is
above the beam closer than about 680 m, at 60 m closer than about 340 m. Tilting the beam up shrinks the cone but opens a gap
under the beam for low drones far away.
The emulator uses the sensor mounting height for radar range and elevation and for sound travel time. Missing heights default to zero.

From the datasheets: IRIS 60°, EchoGuard 80°, Blighter A400 20° (W20S antennas, standard; also 30° extended, or M10S 10° or
15°: set `vfov_deg` to match). Generic radars have no limit (180°). In the editor a radar with a limited beam gets a tilt field
next to its height; in `mode: live` set `vfov_deg` and `tilt_deg` next to the sensor. The beam is taken into account in the
simulation, the emulator, coverage, the "from what height" and accuracy maps.

The tracker uses it in the "the radar must see it" rule (a track in radar cover that the radar does not confirm is removed as a
false one, and no alert is raised without radar). The radar is excused only when it physically cannot see the target:

- the target's height was measured by a radar: the radar is expected to see it only when the target is surely inside the beam
  (two standard deviations of height and distance). At the edge or above the beam its silence proves nothing, so a drone
  flying over the radar keeps its track, carried by bearings;
- the height is known only from bearings (an assumption, about a hundred metres of uncertainty): the radar is still expected
  to see it unless the target is surely outside the beam. This keeps the existing fail-closed behaviour: a false crossing of
  bearings near the radar is still removed. The cost: a drone that was never seen by any radar and flies only in the cone
  above it is removed as well.

The edge of the beam is sharp in the model; a real radar loses a target gradually near the edge.

## Speed of sound

An acoustic sensor hears a drone where it was `distance / 343` seconds ago: 2 s at 700 m, during which a drone at 20 m/s moves
about 40 m, so the bearing points behind it by several degrees. The tracker accounts for this: it solves for the moment the sound
left the target, assuming constant velocity, and the simulator and the sensor emulator delay the sound the same way. RF and radar
have no such delay.

- `latency_s` of an acoustic sensor is **processing and transmission only**. If it already included the travel time of sound,
  lower it, otherwise the delay is counted twice.
- Only the horizontal distance is used. A bearing says nothing about altitude, and letting the delay depend on it made the
  filter "learn" altitude from azimuth noise (tracks drifted kilometres underground in simulation). The cost is about 0.02 s for
  a drone 60 m high and 300 m away.
- 343 m/s is dry air at 20 °C; between -10 and +35 °C the speed is 325 to 352 m/s. Wind is not modelled.

In simulation with four microphones and no radar, the along-track lag of the estimate went from 14 m to 0 m at 15 m/s and from
29 m to 1 m at 30 m/s. With a radar present the results do not change: the radar dominates. With only one RF detector and one
microphone, where tracking is already poor (about half of the target time missed), there was no gain, and misses went from
52.0 to 53.6 % (40 runs, on the edge of significance). Not checked on real hardware.

Types: long-range radar (3000 m, coarse accuracy), medium (1500 m), short-range (800 m, accurate), RF detector, acoustic.

## Negative height estimates

A question mark in the height field flags an estimate more than 0.5 m below ground. Smaller deviations round to zero at whole-metre precision. Open the track details to see how far below the ground reference it fell. This display warning leaves tracking and alarms unchanged.
