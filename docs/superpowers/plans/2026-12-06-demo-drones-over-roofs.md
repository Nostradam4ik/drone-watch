# Demo Drones Fly Over Roofs Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** In demo mode, no simulated drone passes through a building: where the map has buildings, a drone stays above the roof under it.

**Architecture:** `DemoSource` (service/demo.py) optionally receives the loaded `Buildings`. Before simulating, each swarm target is resampled and lifted by `lift_over_roofs` so its altitude is at least roof height + margin wherever it is over a footprint, with a bounded climb/descent rate. `swarm_targets` in `fusion/sim.py` is NOT touched: the tracker benchmarks (`run.py`, `evaluate.py`) share it and their reference numbers must not move.

**Tech Stack:** Python, numpy, pytest.

**Spec:** Agreed in conversation 2026-12-06 (no separate document). The user chose option (a): the dive of S0 ends on the roof (roof + margin), not in the ground under it.

## Global Constraints

- Only `DemoSource` changes behaviour. `swarm_targets`, `simulate`, the benchmarks and `evaluate` are untouched.
- No buildings file / no buildings in the line of sight: targets are exactly as before (same waypoints).
- The simulation noise sequence is unchanged: lifting uses no random numbers.
- The demo stays on flat ground (existing behaviour); roof height is measured from that flat zero.
- Code comments in the repo's existing Ukrainian style; PR and commit text in English; docs only in `docs/en` and `docs/fr`.

## Review Focus

- A building file that fails to load or has no building near the flight: targets unchanged (covered in Task 1).
- Drone climbs up to a roof: vertical speed never above the limit, no instant jump (Task 1).
- The dive over a roof ends at roof + margin, and over open ground still ends at 0 (Task 1).
- A thin building between two samples is not skipped (Task 1, 0.25 s step).
- `set_sensors` restarts the simulation: the lift must survive a restart (Task 2).

---

### Task 1: `lift_over_roofs`

**Files:**
- Modify: `src/dronewatch/service/demo.py`
- Create: `tests/test_demo_roofs.py`

**Interfaces:**
- Produces: `ROOF_MARGIN_M = 5.0`, `CLIMB_MPS = 8.0`, `ROOF_STEP_S = 0.25` and
  `lift_over_roofs(target: Target, buildings: Buildings, margin_m: float = ROOF_MARGIN_M, climb_mps: float = CLIMB_MPS, step_s: float = ROOF_STEP_S) -> Target`
  in `service/demo.py`. Returns a new `Target` with the same `name` and `model`, waypoints every `step_s`.

- [ ] **Step 1: Write the failing tests** in `tests/test_demo_roofs.py`. Reuse `box_buildings` from `tests/test_occlusion.py` (import it). Building: `box_buildings((100, -50, 200, 50, 60.0))`, a 100 m square roof at 60 m.
  - `test_target_over_roof_stays_above_it`: target `Target("T", [(0, 0, 0, 40), (20, 300, 0, 40)])` (flies straight over the building at 40 m). For every `t` in `np.arange(0, 20, 0.1)`, if `100 <= x <= 200` then `z >= 65 - 1e-6`.
  - `test_climb_is_gradual`: same target; max of `abs(dz/dt)` between consecutive samples at 0.25 s is `<= 8.0 + 1e-6`.
  - `test_target_away_from_buildings_is_unchanged`: target at y = 500, z = 40 gives the same `pos(t)` as the original at several `t`.
  - `test_dive_over_roof_ends_on_the_roof`: waypoints `[(0, 0, 0, 40), (10, 150, 0, 40), (12, 150, 0, 0.0)]` ends with `z == pytest.approx(65.0)`; the same dive at x = 400 ends with `z == pytest.approx(0.0)`.
  - `test_thin_building_between_samples_is_not_skipped`: building `(150, -50, 152, 50, 30.0)` (2 m wide), target flies along x at 20 m/s and z = 10; some sample has `x` in the footprint or the lifted `z` near x = 151 is `>= 35 - 1e-6` (the interpolated `pos(t)` at the exact time the target is at x = 151).
  - `test_name_and_model_are_kept`: `lift_over_roofs(Target("S4", wp, "anafi-usa"), b)` has `.name == "S4"` and `.model == "anafi-usa"`.

- [ ] **Step 2: Run the tests, expect FAIL** (`ImportError: lift_over_roofs`): `python -m pytest tests/test_demo_roofs.py -q`

- [ ] **Step 3: Implement `lift_over_roofs`** in `src/dronewatch/service/demo.py`. Approach: sample `t` from the first to the last waypoint every `step_s`; `floor[i] = roof + margin_m` where `Buildings.containing(x, y)` is non-empty (roof = max `height` of the returned ids, ids are 1-based), else `-inf`. Take `z = max(original z, floor)`, then smooth with two passes so the climb starts before the roof: backward `z[i] = max(z[i], z[i+1] - climb_mps*step_s)`, forward `z[i] = max(z[i], z[i-1] - climb_mps*step_s)`. Passes only ever raise `z`, so the roof floor holds. Waypoints are `(t, x, y, z)` tuples; keep the last waypoint exactly.

- [ ] **Step 4: Run the tests, expect PASS**; then `python -m ruff check src tests` and `python -m mypy`.

- [ ] **Step 5: Commit** `feat: lift demo drones over roofs (lift_over_roofs)`.

### Task 2: Wire into `DemoSource` and the app

**Files:**
- Modify: `src/dronewatch/service/demo.py` (`DemoSource.__init__`, `restart`)
- Modify: `src/dronewatch/service/app.py:261`
- Test: `tests/test_demo_roofs.py`

**Interfaces:**
- Consumes: `lift_over_roofs` from Task 1.
- Produces: `DemoSource(sensors, seed=1, duration=110.0, dt=0.5, buildings: Buildings | None = None)`; `self.buildings` is kept so `restart()` and `set_sensors()` lift again.

- [ ] **Step 1: Write the failing tests** in `tests/test_demo_roofs.py`:
  - `test_demo_source_without_buildings_is_unchanged`: `DemoSource(make_sensors())` targets have the same `wp` arrays as `swarm_targets(models=True, dive=True)`.
  - `test_demo_source_with_buildings_keeps_all_truth_above_roofs`: `DemoSource(make_sensors(), buildings=big)` where `big = box_buildings((-2000, -2000, 2000, 2000, 30.0))` (a block covering the whole demo area); every `truth` position in `src.steps` has `z >= 35 - 1e-6`.
  - `test_restart_and_set_sensors_keep_the_lift`: after `src.set_sensors(make_sensors())` the same assertion holds.

- [ ] **Step 2: Run, expect FAIL** (`unexpected keyword 'buildings'`).

- [ ] **Step 3: Implement.** `DemoSource.__init__` gains the optional `buildings` argument stored as `self.buildings`; in `restart()` wrap the targets: `[lift_over_roofs(t, self.buildings) for t in targets]` when `self.buildings` is not None. In `app.py` line 261 pass `buildings=los.buildings if los is not None else None` (`los` is already loaded above in `build_runtime`).

- [ ] **Step 4: Run** `python -m pytest tests/test_demo_roofs.py tests/test_dive.py tests/test_layout.py -q`, then the full suite in the background (`python -m pytest -q -m "not browser"`, about 6 minutes), `ruff`, `mypy`. Expect all green.

- [ ] **Step 5: Docs.** One sentence in `docs/en/` and `docs/fr/` (the page that describes demo mode; find it with `grep -ril "demo" docs/en`): with a buildings file the demo drones stay above roofs and a dive ends on the roof. Commit `feat: demo drones stay above roofs`.

- [ ] **Step 6: Check on the real map.** Run the earlier check: sample `DemoSource` truth against `data/map/buildings-ign.npz` (origin 48.8865, 2.3408); expect 0 samples below a roof for all eight drones. Report the number, and say that the dashboard itself was not looked at unless it was.
