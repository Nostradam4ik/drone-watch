# IGN Elevation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A one-off command `dronewatch-ign` that writes ground and building-height files from IGN LiDAR HD.

**Architecture:** One new module, `src/dronewatch/service/ign_build.py`. It downloads MNT and MNS rasters on the Web Mercator
tile grid, so the ground file is directly readable by `Terrain.load`, and rewrites the heights of an existing buildings file.
Service code is unchanged.

**Tech Stack:** Python 3.12, numpy, urllib, pytest.

**Spec:** `docs/superpowers/specs/2026-12-04-ign-elevation-design.md`

## Global Constraints

- No new dependencies. Tests run offline.
- Server: `https://data.geopf.fr/wms-r`, WMS 1.3.0 GetMap, `FORMAT=image/x-bil;bits=32`, `CRS=EPSG:3857`, empty `STYLES`.
  Layers `IGNF_LIDAR-HD_MNT_ELEVATION.ELEVATIONGRIDCOVERAGE.WGS84G` and the same with `MNS`.
- Verified 2026-12-04: the answer is raw little-endian float32, north row first; outside France it is `-9999.0` with HTTP 200;
  maximum request size is 5010 px.
- User-Agent: `dronewatch-ign` and nothing else.
- Zoom 15. Default radius 3 km, maximum 6 km. Building height = 90th percentile of MNS minus MNT.
- Missing ground data or a bad answer: error, nothing written. Building height under 2 m: keep the old one.
- Code comments and messages in Ukrainian like the neighbouring tools; docs in `docs/en` and `docs/fr` only.
- Commit only when the user says so. Branch `feat/ign-elevation` before the first commit.

## Review Focus

- The area does not contain the config origin (0,0) or a sensor: the tracker falls back to flat ground and coverage is blind
  there. The command summary and both docs must say so.
- The server answers 200 with an XML error or a short body: clear error, no files (Task 1).
- `--out-buildings` equal to `--buildings`: refused, the input stays intact (Task 3).
- A footprint smaller than one pixel: height taken at its centre, not dropped (Task 2).
- A building with `min_height` above the new height: becomes solid to the ground (Task 2).

---

### Task 1: Grid, download and ground file

**Files:**
- Create: `src/dronewatch/service/ign_build.py`
- Test: `tests/test_ign_build.py`

**Interfaces:**
- Consumes: `mapbuild.bbox(lat, lon, radius_km)`, `mapbuild.tile_xy(lon, lat, z)`.
- Produces:
  - `class IgnError(Exception)`
  - `Grid(NamedTuple)`: `zoom: int, x0: int, y0: int, nx: int, ny: int` (tile units)
  - `grid_for(lat: float, lon: float, radius_km: float, zoom: int = 15) -> Grid`
  - `Fetcher = Callable[[str], bytes]` (takes the URL)
  - `fetch_raster(grid: Grid, kind: str, fetch: Fetcher) -> np.ndarray`: float32 `(ny*256, nx*256)`, `kind` is `"MNT"` or
    `"MNS"`, invalid values (not finite, `<= -500`, `>= 9000`) become NaN
  - `ground_file(grid: Grid, mnt: np.ndarray) -> dict[str, np.ndarray]`: keys `elev`, `zoom`, `tile0`

- [ ] **Step 1: Write the failing tests**

  The fake fetcher parses `BBOX`, `WIDTH`, `HEIGHT`, `LAYERS` from the URL and returns `float32` bytes of a given function of
  mercator x, y.

  - `test_grid_covers_the_requested_square`: for (48.8584, 2.2945, 3.0) the four corners of `bbox(...)` fall in tiles inside
    the grid.
  - `test_raster_is_assembled_from_requests_with_north_on_top`: value = mercator y; `a[0, 0] > a[-1, 0]`; neighbouring rows
    differ by one pixel size (`pytest.approx`, no seams between requests); every `WIDTH` and `HEIGHT` is `<= 1024`.
  - `test_ground_file_is_readable_by_terrain`: save with `np.savez_compressed`, `Terrain.load(path, origin)`; a constant 50 m
    raster gives `elevation(0, 0) == 50`.
  - `test_missing_ground_stops_with_error`: one `-9999` pixel, `ground_file` raises `IgnError`.
  - `test_short_or_xml_answer_stops_with_error`: fetcher returns `b"<ServiceExceptionReport/>"`, `fetch_raster` raises
    `IgnError`.

- [ ] **Step 2: Run** `python -m pytest tests/test_ign_build.py -q`. Expected: FAIL, module not found.
- [ ] **Step 3: Implement.** Mercator half-width `20037508.342789244`; request in blocks of at most 4×4 tiles. The default
  fetcher retries 4 times with a 120 s timeout, like `dem_build.fetch_tile`.
- [ ] **Step 4: Run** the same command. Expected: PASS.

### Task 2: Building heights

**Files:**
- Modify: `src/dronewatch/service/ign_build.py`
- Test: `tests/test_ign_build.py`

**Interfaces:**
- Consumes: `Grid`; `occlusion._inside(ring, px, py)`.
- Produces: `building_heights(data: dict[str, np.ndarray], grid: Grid, mnt: np.ndarray, mns: np.ndarray) ->
  tuple[dict[str, np.ndarray], int, int]`: a copy of the buildings file content with new `height` and `min_height`, then the
  number changed and the number kept. `data` is not modified.

  Footprints are `data["lonlat"]` converted to pixel coordinates relative to the grid's first tile (same projection as
  `Terrain._pixels`).

- [ ] **Step 1: Write the failing tests** (MNT = 100 everywhere, MNS = 100 plus roof blocks):
  - `test_height_is_90th_percentile_of_roof_above_ground`: 80 % of the footprint at +8 m, 20 % at +20 m gives 20.
  - `test_footprint_smaller_than_a_pixel_uses_its_centre`: gets the value at the centre pixel.
  - `test_old_height_is_kept_without_data_outside_area_or_nearly_flat`: three buildings (MNS NaN, partly outside the grid,
    roof +1.5 m) keep 10.0; `changed == 0`, `kept == 3`.
  - `test_min_height_not_below_new_height_becomes_zero`: `min_height` 12, new height 8, result `min_height == 0`.
  - `test_input_is_not_modified`.
- [ ] **Step 2: Run** the tests. Expected: FAIL, `building_heights` not defined.
- [ ] **Step 3: Implement.** Valid pixels are those where both MNT and MNS are finite; clip the difference at 0.
- [ ] **Step 4: Run** the tests. Expected: PASS.

### Task 3: Command and docs

**Files:**
- Modify: `src/dronewatch/service/ign_build.py`, `pyproject.toml` (`dronewatch-ign = "dronewatch.service.ign_build:main"`),
  `docs/en/map-and-coverage.md`, `docs/fr/map-and-coverage.md` (a subsection after "Terrain")
- Test: `tests/test_ign_build.py`

**Interfaces:**
- Produces: `main(argv: list[str] | None = None, fetch: Fetcher | None = None) -> int`. Options `--lat`, `--lon` (required),
  `--radius-km` (3.0), `--buildings` (`data/map/buildings.npz`), `--out-dem` (`data/map/dem-ign.npz`), `--out-buildings`
  (`data/map/buildings-ign.npz`). Returns 0 on success, 2 on any error.

- [ ] **Step 1: Write the failing tests**
  - `test_command_writes_both_files`: returns 0; `Terrain.load` and `Buildings.load` read them; stdout has the changed and
    kept counts and a note that the area must contain the config origin and all sensors.
  - `test_command_writes_nothing_on_error`: ground with a hole, returns 2, neither output exists.
  - `test_command_refuses_to_overwrite_the_input`: `--out-buildings` equal to `--buildings` returns 2, input bytes unchanged.
  - `test_radius_above_6_km_is_refused`, `test_missing_buildings_file_is_refused`: return 2, fetcher never called.
- [ ] **Step 2: Run** the tests. Expected: FAIL, `main` not defined.
- [ ] **Step 3: Implement `main`** (check arguments before downloading; write only after both results are computed), add the
  entry point.
- [ ] **Step 4: Write the docs** (EN and FR): the command; set `map.dem` and `map.buildings`; the area must contain the config
  origin and all sensors, outside it is blind; the download tells IGN which area interests you; France only; attribution.
  Check the licence name and wording on the IGN site before writing it.
- [ ] **Step 5: Run** `python -m ruff check .`, `python -m mypy`, `python -m pytest -q` (in the background, about 5 min).
  Expected: all pass.

### Task 4: Acceptance on real data

**Files:** scratchpad only.

- [ ] **Step 1:** Run the command for Montmartre (48.8865, 2.3408) and Belleville (48.8719, 2.3849), radius 3 km, outputs in
  the scratchpad.
- [ ] **Step 2:** Repeat the visibility measurement (IGN 2 m reference, 1.5 km radius, masts 25 and 50 m, drone 30, 60,
  120 m) with the current files and with the produced files.
- [ ] **Step 3: Pass criteria:** at 30 m false promises are lower than with current files in all four cases; at 60 and 120 m
  they are at most 0.5 points higher. If not, stop and report; do not ship.
- [ ] **Step 4:** Run the command at the config origin (48.8584, 2.2945), load the ground file with
  `GroundFrame(Terrain.load(...))`, and confirm it covers the sensors in `deploy/config.yaml` (`lift` does not raise).
  Report the ground differences at the sensor points against the current file.
