"""Read-only AI-тули над Engine/Runtime і винесений read_incidents (той самий запит, що /api/incidents)."""
import pytest

from dronewatch.fusion.sim import default_sensors
from dronewatch.service import app
from dronewatch.service.ai import tools
from dronewatch.service.ai.errors import AiUnavailable
from dronewatch.service.engine import Engine, Zone


def test_read_incidents_matches_existing_query_shape(tmp_path):
    db_path = str(tmp_path / "incidents.db")
    eng = Engine(default_sensors(), [], db_path=db_path)
    eng.db.execute("INSERT INTO incidents (ts, track_id, level, zone, x, y, z, speed, sensors) VALUES (1,2,'WARNING','A',0,0,0,5,'radar1')")
    eng.db.commit()
    rows = app.read_incidents(db_path, limit=10)
    assert rows[0]["track_id"] == 2 and rows[0]["zone"] == "A"


class _FakeIndex:
    def __init__(self, hits=None, fail=False):
        self.hits, self.fail = hits or [], fail

    def search(self, query, k=3):
        if self.fail:
            raise AiUnavailable("down")
        return self.hits


def _runtime():
    return app.Runtime(engine=Engine(default_sensors(), [Zone("z", 100, "WARNING")]))


def _track(tid, level, x=0.0, **kw):
    t = {"id": tid, "x": x, "y": 0.0, "z": 60.0, "speed": 12.0, "level": level, "coasting": False, "diving": False, "ttg": None,
         "alt_known": True, "kinds": ["radar"], "model_name": None, "side": "unknown", "country": None, "drone_kind": None,
         "forecast": [{"t": 5, "x": 1, "y": 1, "r": 2}]}
    return t | kw


def _scene(monkeypatch):
    """Дев'ять треків у різних зонах: саме на такому списку модель нарахувала 9 при 8 перелічених і назвала всі критичними."""
    from dronewatch.service.catalog import DRONES
    rt = app.Runtime(engine=Engine(default_sensors(), [Zone("Буферна зона radar1", 600, "WARNING"),
                                                       Zone("Критична зона radar1", 250, "CRITICAL")]))
    geran = DRONES["geran-2"]
    tracks = [_track(1, "WARNING", 400), _track(2, "CRITICAL", 100, model_name=geran["name"], side="enemy",
                                                country=geran["country"], drone_kind=geran["kind"]),
              _track(3, "NONE", 900), _track(4, "CRITICAL", 50), _track(5, "WARNING", 500, alt_known=False),
              _track(6, "CRITICAL", 10, coasting=True)]
    state = rt.engine.state() | {"tracks": tracks, "terrain_error": None}
    monkeypatch.setattr(rt.engine, "state", lambda: state)
    return rt


def test_get_state_gives_the_assistant_ready_counts_instead_of_a_list_to_count(monkeypatch):
    out = tools.get_state(_scene(monkeypatch))
    assert out["summary"] == {"tracks": 5, "in_critical_zone": 2, "in_buffer_zone_only": 2, "outside_zones": 1, "hostile": 1,
                              "critical_zone_track_ids": [2, 4], "buffer_zone_only_track_ids": [1, 5]}
    assert [t["id"] for t in out["tracks"]] == [2, 4, 1, 5, 3]   # найнебезпечніші першими
    assert out["not_currently_detected_track_ids"] == [6]   # як на екрані: такі треки в лічильник не входять


def test_get_state_names_zones_and_keeps_only_what_is_true(monkeypatch):
    tracks = {t["id"]: t for t in tools.get_state(_scene(monkeypatch))["tracks"]}
    assert tracks[2]["zone"] == "Критична зона radar1" and tracks[1]["zone"] == "Буферна зона radar1" and tracks[3]["zone"] is None
    assert tracks[5]["altitude_m"] is None   # висоту не виміряно: не віддаємо припущене число
    assert "forecast" not in tracks[2] and "x" not in tracks[2]


@pytest.mark.parametrize(("lang", "name", "zone", "country"), [
    ("en", "Geran-2 (Shahed-136)", "Critical zone radar1", "Russia / Iran"),
    ("fr", "Geran-2 (Shahed-136)", "Zone critique radar1", "Russie / Iran"),
])
def test_tool_data_is_given_in_the_answer_language(monkeypatch, lang, name, zone, country):
    out = tools.call_tool("get_state", {}, rt=_scene(monkeypatch), index=_FakeIndex(), lang=lang)
    track = out["tracks"][0]
    assert (track["model"], track["zone"], track["country"]) == (name, zone, country)


def test_incidents_and_search_hits_are_localised_but_operator_text_is_not(tmp_path):
    db_path = str(tmp_path / "incidents.db")
    rt = app.Runtime(engine=Engine(default_sensors(), [], db_path=db_path), db_path=db_path)
    rt.engine.db.execute("INSERT INTO incidents (ts, track_id, level, zone, x, y, z, speed, sensors, model_name, review_note) VALUES "
                         "(1,2,'CRITICAL','Критична зона radar1',0,0,0,5,'radar1','Орлан-10','Буферна зона перевірена')")
    rt.engine.db.commit()
    row = tools.call_tool("get_incidents", {}, rt=rt, index=_FakeIndex(), lang="en")[0]
    assert row["zone"] == "Critical zone radar1" and row["model_name"] == "Orlan-10"
    assert row["review_note"] == "Буферна зона перевірена"   # те, що написала людина, не переписуємо
    hit = "Інцидент: трек 2, тип Орлан-10 (enemy), зона Критична зона radar1, рівень CRITICAL"
    out = tools.call_tool("search_similar_incidents", {"query": "q"}, rt=rt, index=_FakeIndex(hits=[hit]), lang="fr")
    assert "Orlan-10" in out[0] and "Zone critique radar1" in out[0]


def test_get_sensors_reflects_engine():
    rt = _runtime()
    assert tools.get_sensors(rt) == list(rt.engine.sensor_status().values())


def test_get_incidents_uses_read_incidents(tmp_path):
    db_path = str(tmp_path / "incidents.db")
    rt = app.Runtime(engine=Engine(default_sensors(), [], db_path=db_path), db_path=db_path)
    rt.engine.db.execute("INSERT INTO incidents (ts, track_id, level, zone, x, y, z, speed, sensors) VALUES (1,2,'WARNING','A',0,0,0,5,'radar1')")
    rt.engine.db.commit()
    assert tools.get_incidents(rt, limit=5) == app.read_incidents(db_path, limit=5)


def test_search_similar_incidents_returns_hits():
    assert tools.search_similar_incidents(_FakeIndex(hits=["x"]), "q") == ["x"]


def test_search_similar_incidents_degrades_on_ai_unavailable():
    assert "недоступний" in tools.search_similar_incidents(_FakeIndex(fail=True), "q")


def test_call_tool_dispatches_by_name():
    rt = _runtime()
    assert tools.call_tool("get_state", {}, rt=rt, index=_FakeIndex())["summary"]["tracks"] == 0


def test_call_tool_unknown_name_raises_keyerror():
    rt = _runtime()
    with pytest.raises(KeyError):
        tools.call_tool("delete_everything", {}, rt=rt, index=_FakeIndex())


def test_get_incident_stats_counts_by_zone_and_status(tmp_path):
    db_path = str(tmp_path / "incidents.db")
    rt = app.Runtime(engine=Engine(default_sensors(), [], db_path=db_path), db_path=db_path)
    ids = []
    for zone in ("A", "A", "B"):
        cur = rt.engine.db.execute("INSERT INTO incidents (ts, track_id, level, zone, x, y, z, speed, sensors) "
                                   "VALUES (?,1,'WARNING',?,0,0,0,5,'r')", (rt.engine.clock(), zone))
        ids.append(cur.lastrowid)
    rt.engine.db.commit()
    rt.engine.review_incident(ids[1], "dismissed", "op")
    stats = {(r["zone"], r["status"]): r["count"] for r in tools.get_incident_stats(rt, days=7)}
    assert stats == {("A", "new"): 1, ("A", "dismissed"): 1, ("B", "new"): 1}


@pytest.mark.parametrize("days", ["x", None, -5, 10**9])
def test_get_incident_stats_bad_days_does_not_crash(days):
    assert tools.call_tool("get_incident_stats", {"days": days}, rt=_runtime(), index=_FakeIndex()) == []


def test_tool_schemas_include_stats_and_stay_read_only(tmp_path):
    assert "get_incident_stats" in {t["function"]["name"] for t in tools.TOOL_SCHEMAS}
    db_path = str(tmp_path / "incidents.db")
    rt = app.Runtime(engine=Engine(default_sensors(), [], db_path=db_path), db_path=db_path)
    before = rt.engine.db.total_changes
    tools.call_tool("get_incident_stats", {}, rt=rt, index=_FakeIndex())
    assert rt.engine.db.total_changes == before
