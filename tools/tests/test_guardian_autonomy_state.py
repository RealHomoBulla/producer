"""State repair and independent maintenance, with fake Orca only."""
import json

import pytest

import guardian
from test_guardian import harness, make_config, workdir


BAD_SECTIONS = [
    ("rotation", {"phase": "asked", "handle": "term_old"}, None),
    ("rotation", {"phase": "asked", "askedAt": "yesterday"}, None),
    ("rotation", [], None),
    ("queue", {"bad": None}, {}),
    ("queue", {"bad": {"status": "launched", "attempts": "many"}}, {}),
    ("queue", [], {}),
    ("sleeping", {"term_old": {"kind": "worker"}}, {}),
    ("sleeping", {"term_old": {"wakeAt": "later"}}, {}),
    ("sleeping", [], {}),
    ("maintAt", {"refill": "later"}, {}),
    ("maintAt", {"reapPid": {}}, {}),
    ("maintAt", [], {}),
    ("poolState", {"at": "yesterday", "pools": {}}, None),
    ("poolState", {"at": 100, "pools": []}, None),
    ("poolState", [], None),
    ("seatSleep", {"sol": {"until": "later"}}, {}),
    ("seatSleep", {"sol": None}, {}),
    ("seatSleep", [], {}),
]


@pytest.mark.parametrize("section,bad,default", BAD_SECTIONS)
@pytest.mark.parametrize("on_load", [False, True])
def test_malformed_section_repaired_once(workdir, section, bad, default, on_load):
    if on_load:
        (workdir / guardian.STATE_FILE).write_text(json.dumps({section: bad}), encoding="utf-8")
    g, fake, _clock = harness(workdir, make_config(), autonomy=False)
    if not on_load:
        g.state[section] = bad
    # Inventory failure avoids any terminal mutations while still exercising tick-entry repair.
    fake.list_mode = "malformed"
    for now in (100, 101):
        g.tick(now=now)
    assert g.state[section] == default
    repairs = [r for r in g.state["incidents"] if r["kind"] == "state-repaired"]
    assert len(repairs) == 1 and section in repairs[0]["detail"]
    saved = json.loads(g.state_path.read_text(encoding="utf-8"))
    assert saved[section] == default


@pytest.mark.parametrize("broken", ["_flex_refresh", "_report_stale_browsers", "_reconcile_queue"])
def test_maintenance_failure_cannot_skip_reap_or_refill(workdir, monkeypatch, broken):
    g, _fake, _clock = harness(workdir, make_config())
    seen, spawned = [], []

    def fake_spawn(argv, tag, now, line=""):
        """The real signature is `_spawn(argv, tag, now, line="")` (120c8af30); a 3-arg stub made it TypeError."""
        seen.append(tag)
        spawned.append((tag, line, list(argv)))
        return True

    monkeypatch.setattr(g, broken, lambda *a: (_ for _ in ()).throw(RuntimeError("broken maintenance")))
    monkeypatch.setattr(g, "_spawn", fake_spawn)
    monkeypatch.setattr(g, "load_verdict", lambda n: type("Verdict", (), {"busy": False})())
    monkeypatch.setattr(g, "_seat_status", lambda others: seen.append("refill") or [])
    g._maintenance_step([{"handle": "worker"}], 1000)
    assert seen == ["reap", "refill"]
    # the reap really spawned — one `worker.py reap --apply --idle`, no queue line, no second process
    assert [(tag, line) for tag, line, _argv in spawned] == [("reap", "")], spawned
    assert spawned[0][2][2:] == ["reap", "--apply", "--idle"], spawned
    assert any(r["kind"] == "tick-error" for r in g.actions)


def test_rotation_failure_does_not_skip_maintenance_and_reports_last_frame(workdir, monkeypatch):
    g, fake, _clock = harness(workdir, make_config())
    fake.add("Producer", screen="working (esc to interrupt)")
    g.tick(now=100)
    seen = []
    monkeypatch.setattr(g, "_maintenance_step", lambda *a: seen.append("maintenance"))

    def broken_rotation(*args):
        raise RuntimeError("same rotation failure")

    monkeypatch.setattr(g, "_rotation_step", broken_rotation)
    for now in (200, 300, 400, 500):
        g.tick(now=now)
    assert len(seen) == 4
    repeats = [r for r in g.state["incidents"] if r["kind"] == "tick-error-repeat"]
    assert len(repeats) == 1
    assert "broken_rotation" in repeats[0]["detail"]
    beat = json.loads(g.heartbeat_path.read_text(encoding="utf-8"))
    assert beat["degraded"] and "broken_rotation" in beat["lastError"]


def test_supervise_three_identical_errors_record_frame_once(workdir, monkeypatch):
    g, _fake, _clock = harness(workdir, make_config())
    def broken_tick():
        raise ValueError("repeat me")
    monkeypatch.setattr(g, "tick", broken_tick)
    stops = iter([False, False, False, True])
    monkeypatch.setattr(guardian, "_sleep_slices", lambda *a: next(stops))
    assert guardian._supervise_loop(g, 5, once=False) == 0
    incidents = [r for r in g.state["incidents"] if r["kind"] == "tick-error-repeat"]
    assert len(incidents) == 1 and "broken_tick" in incidents[0]["detail"]


def test_unexpected_tick_exception_still_runs_maintenance(workdir, monkeypatch):
    g, fake, _clock = harness(workdir, make_config())
    fake.add("Producer", screen="working (esc to interrupt)")
    seen = []
    monkeypatch.setattr(g, "_resolve_producer", lambda *a: (_ for _ in ()).throw(RuntimeError("resolve failed")))
    monkeypatch.setattr(g, "_maintenance_step", lambda *a: seen.append("maintenance"))
    guardian._supervise_loop(g, 5, once=True)
    assert seen == ["maintenance"]


def test_repeat_incident_keeps_last_frame_for_long_exception(workdir):
    g, _fake, _clock = harness(workdir, make_config())
    def broken_long_error():
        raise RuntimeError("x" * 500)
    for _ in range(3):
        g._step(broken_long_error)
    incident = next(r for r in g.state["incidents"] if r["kind"] == "tick-error-repeat")
    assert "broken_long_error" in incident["detail"]
    assert len(incident["detail"]) <= 200


@pytest.mark.parametrize("section,bad,default", [BAD_SECTIONS[i] for i in (0, 3, 6, 9, 12, 15)])
def test_status_displays_repairs_before_reading_sections(workdir, monkeypatch, capsys, section, bad, default):
    g, _fake, _clock = harness(workdir, make_config(), autonomy=False)
    g.state[section] = bad
    g._save_state()
    monkeypatch.setattr(guardian, "runtime_dir", lambda: g.runtime)
    monkeypatch.setattr(guardian, "load_config", lambda: g.config)
    assert guardian.command_status(guardian.build_parser().parse_args(["status"])) == 0
    assert "state-repaired" in capsys.readouterr().out


def test_queue_view_repairs_malformed_records(workdir, monkeypatch, capsys):
    g, _fake, _clock = harness(workdir, make_config(), autonomy=False)
    g.state["queue"] = {"bad": None}
    g._save_state()
    monkeypatch.setattr(guardian, "runtime_dir", lambda: g.runtime)
    monkeypatch.setattr(guardian.paths, "PROJECT", g.project)
    monkeypatch.setattr(guardian, "load_config", lambda: g.config)
    assert guardian.command_queue(guardian.build_parser().parse_args(["queue"])) == 0
    assert "0 pending" in capsys.readouterr().out
    assert json.loads(g.state_path.read_text())["queue"] == {}


def test_valid_maintenance_state_survives_repair(workdir):
    state = {"poolSpawn": 100.0, "poolPid": None, "browsers": 90.0, "reap": 95.0, "refill": 96.0,
             "nextSeat": "go-deepseek-medium", "refusedAt": 0.0}
    (workdir / guardian.STATE_FILE).write_text(json.dumps({"maintAt": state}), encoding="utf-8")
    g, fake, _clock = harness(workdir, make_config(), autonomy=False)
    fake.list_mode = "malformed"
    for now in (100, 101):
        g.tick(now=now)
    assert g.state["maintAt"].get("nextSeat") == "go-deepseek-medium", g.state["maintAt"]
    assert not [r for r in g.state["incidents"]
                if r["kind"] == "state-repaired" and "maintAt" in r["detail"]], g.state["incidents"]


def test_owner_grants_state_survives_repair(workdir):
    state = {"poolSpawn": 100.0, "poolPid": None, "browsers": 90.0, "reap": 95.0, "refill": 96.0,
             "nextSeat": "agy-gemini", "refusedAt": 0.0,
             "ownerGrants": {"go-deepseek-medium": {"lead-testing": 95.5, "": 96.25}}}
    (workdir / guardian.STATE_FILE).write_text(json.dumps({"maintAt": state}), encoding="utf-8")
    g, fake, _clock = harness(workdir, make_config(), autonomy=False)
    fake.list_mode = "malformed"
    for now in (100, 101):
        g.tick(now=now)
    assert g.state["maintAt"].get("nextSeat") == "agy-gemini", g.state["maintAt"]
    assert g.state["maintAt"].get("ownerGrants") == state["ownerGrants"], g.state["maintAt"]
    assert not [r for r in g.state["incidents"]
                if r["kind"] == "state-repaired" and "maintAt" in r["detail"]], g.state["incidents"]


def test_unknown_maint_key_still_repaired(workdir):
    """The fix above must not turn the validator into a rubber stamp: a shape nobody writes is still malformed."""
    state = {"reap": 95.0, "somethingElse": {"nested": 1.0}}
    (workdir / guardian.STATE_FILE).write_text(json.dumps({"maintAt": state}), encoding="utf-8")
    g, fake, _clock = harness(workdir, make_config(), autonomy=False)
    fake.list_mode = "malformed"
    g.tick(now=100)
    assert g.state["maintAt"] == {}, g.state["maintAt"]
