r"""1. the sleeping branch never asks ``pick_route()`` whether a higher route has recovered;
2. a sleeping/limited Producer returned from ``tick()`` before the worker-side maintenance (queue refill, reap, flex
refresh, worker limits);
3. a limit with an unparsable reset was accepted from screen text alone (no probe), although the screen may only
QUOTE a limit message.

Scenarios are plain functions of ``(guardian module, workdir)`` so the mutant tests can run the very same scenario
against a source copy with one line broken and demand that it goes red."""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import guardian  # noqa: E402
from guardian import Route, Seat  # noqa: E402
from test_guardian import (  # noqa: E402
    Clock, FakeOrca, NoGit, PROJECT, _creates, _flag, _nudges, make_config,
)

GUARDIAN_SRC = TOOLS / "guardian.py"
WEEK = 9 * 86400.0
QUOTED = "You've hit your usage limit"  # no reset time: the "unknown" path of the incident


@pytest.fixture
def workdir():
    with tempfile.TemporaryDirectory() as directory:
        yield Path(directory)


def _check_lane_root(actual, reaper_root):
    # Compare lexically. Even resolving a bad path would touch the host.
    if Path(actual) != reaper_root / "lanes":
        pytest.fail(f"sleep recovery escaped the fixture lane root: {actual}")


def _no_process(*args, **kwargs):
    pytest.fail("sleep recovery tried to start a real process")


@pytest.fixture(autouse=True)
def _sleep_host(monkeypatch, _reaper_temp_root, workdir):
    """Keep the real maintenance decisions, with no host inventory, Git or reaper effects."""
    project = workdir / "proj"
    suite = _reaper_temp_root / "suite"

    def empty_pass(repo, runtime, *, cache_root=suite, **kwargs):
        if (repo, runtime, cache_root) != (project, workdir, suite):
            pytest.fail("sleep recovery passed a non-fixture project, runtime or cache to maintenance")
        return {}

    def disk_tick(cache, repo, runtime, cfg, *, lane_root, **kwargs):
        _check_lane_root(lane_root, _reaper_temp_root)
        empty_pass(repo, runtime, cache_root=cache)
        return {"free": 200, "warn": False, "block": "", "removed": []}

    def lane_pass(repo, runtime, *, root, cache_root, **kwargs):
        _check_lane_root(root, _reaper_temp_root)
        return empty_pass(repo, runtime, cache_root=cache_root)

    def fake_reap(self, argv, tag, now, line=""):
        if tag != "reap" or Path(argv[1]) != project / "tools" / "worker.py":
            pytest.fail("unexpected worker process in sleep recovery")
        return True

    # The file imports share these dependencies, but each has its own globals and Guardian class.
    disk = guardian.disk_guard
    monkeypatch.setattr(disk, "guard_tick", disk_tick)
    monkeypatch.setattr(disk, "orca_worktrees_pass", lane_pass)
    monkeypatch.setattr(disk, "stray_worktrees_pass",
                        lambda cache, repo, runtime, cfg, **kw: empty_pass(repo, runtime, cache_root=cache))
    monkeypatch.setattr(disk, "merged_branches_pass", empty_pass)
    monkeypatch.setattr(guardian.paths, "resolve_run", lambda: "fixture-run")
    monkeypatch.setattr(guardian.subprocess, "Popen", _no_process)
    monkeypatch.delenv("PRODUCER_MAILBOX_DIR", raising=False)

    def isolate(mod):
        monkeypatch.setattr(mod, "AGENT_TMP_DIR", str(_reaper_temp_root / "agent-tmp"))
        monkeypatch.setattr(mod, "headless_browser_rows", lambda **kw: [])
        monkeypatch.setattr(mod, "_pid_alive", lambda pid: False)
        monkeypatch.setattr(mod, "_process_cwd_inside", lambda path: False)
        monkeypatch.setattr(mod, "reap_stale_index_lock", lambda repo, now: None)
        monkeypatch.setattr(mod.Guardian, "_spawn", fake_reap)

    isolate(guardian)
    return isolate


class Probes:
    def __init__(self) -> None:
        self.failing: set[str] = set()
        self.calls: list[str] = []

    def __call__(self, command, env, timeout):
        self.calls.append(command)
        return 1 if command in self.failing else 0


def build(mod, workdir: Path, *, roster=None):
    """A Guardian of module ``mod`` on routes A (best) and B, autonomy ON, fake Orca, scripted probes."""
    config = make_config(roster=roster or [], keys_file_raw=str(workdir / "empty.env"))
    config.routes = [
        Route("A", "cmd-A", title="Producer A", agent="claude", probe="probe-A", limit_patterns=["usage limit"]),
        Route("B", "cmd-B", title="Producer B", agent="claude", probe="probe-B", limit_patterns=["usage limit"]),
    ]
    runtime = Path(workdir)
    (runtime / "autonomy.json").write_text(
        json.dumps({"enabled": True, "since": "2026-10-04T00:00:00+00:00", "by": "test", "objective": "test"}),
        encoding="utf-8")
    project = runtime / "proj"
    (project / "work/agents/state").mkdir(parents=True, exist_ok=True)
    fake, clock, probes = FakeOrca(), Clock(100.0), Probes()
    g = mod.Guardian(
        config, orca=fake, clock=clock, runtime=runtime, project=project, sleep=clock.advance, git_runner=NoGit(),
        probe_runner=probes, popen=_no_process, machine=lambda: mod.Machine(free_ram_gb=16, cpu_percent=10),
        temp_probe=lambda: mod.TempProbe(ok=True, directory=str(runtime)),
        tmp_usage_probe=lambda: guardian.TmpUsage(ok=True, used=10, size=100, quota=0, limit=100, pct=10.0))
    g.project_posix = PROJECT
    return g, fake, probes


def sleeping_on_b(mod, workdir, *, a_mark=None):
    """The Producer seat sleeps on route B until day 9; route A carries ``a_mark`` (None = no mark = recovered)."""
    g, fake, probes = build(mod, workdir)
    handle = fake.add("Producer B", screen="idle composer")
    g.tick(now=100.0)  # adopt the seat
    g.state["binding"]["route"] = "B"
    g.mark_limited("B", 100.0, WEEK)
    g.state["sleeping"][handle] = {"kind": "producer", "route": "B", "since": 100.0, "wakeAt": WEEK + 120.0,
                                   "wakeAtIso": guardian._iso(WEEK + 120.0), "parsed": True}
    if a_mark == "no-until":
        g.mark_limited("A", 100.0, None)
    elif a_mark == "future-until":
        g.mark_limited("A", 100.0, 100.0 + 6 * 3600)
    elif a_mark == "dead":
        g.mark_limited("A", 100.0, None, dead=True)
    fake.screens[handle] = QUOTED
    g._save_state()
    return g, fake, probes, handle


def count_recover(g) -> list[str]:
    """Wrap ``pick_route`` and return the list that records every ``recover`` ask."""
    asks: list[str] = []
    real = g.pick_route

    def spy(reason, now, current=None):
        if reason == "recover":
            asks.append(str(current))
        return real(reason, now, current)

    g.pick_route = spy
    return asks


# ============================================================ defect 1: the sleeping branch re-asks pick_route
def check_recovered_route_is_returned_to(mod, workdir):
    g, fake, _probes, old = sleeping_on_b(mod, workdir)
    g.tick(now=1000.0)
    creates = _creates(fake)
    assert len(creates) == 1 and (_flag(creates[0], "--command") or "").find("cmd-A") >= 0, creates
    assert old not in g.state["sleeping"], "the sleeping record of the old seat must be removed"
    assert g.binding["route"] == "A" and g.binding["handle"] != old
    hops = [a for a in g.actions if a["kind"] == "producer-recover"]
    assert len(hops) == 1 and "A" in hops[0]["detail"] and "B" in hops[0]["detail"], hops
    typed_into_old = [c for c in fake.calls if c[:2] == ["terminal", "send"] and _flag(c, "--terminal") == old]
    assert not typed_into_old, "never type into a sleeping seat"
    assert any(item["handle"] == old for item in g.state["pendingClose"]), "the old seat is closed after the hand-over"


def check_a_still_limited_with_future_until_does_not_hop(mod, workdir):
    g, fake, _probes, old = sleeping_on_b(mod, workdir, a_mark="future-until")
    for moment in (1000.0, 1100.0, 5000.0):
        g.tick(now=moment)
    assert not _creates(fake)
    assert old in g.state["sleeping"] and g.binding["route"] == "B"


def check_a_dead_does_not_hop(mod, workdir):
    g, fake, _probes, old = sleeping_on_b(mod, workdir, a_mark="dead")
    g.tick(now=1000.0)
    g.tick(now=5000.0)
    assert not _creates(fake) and old in g.state["sleeping"]


def check_limit_without_until_is_reprobed_and_hops(mod, workdir):
    g, fake, probes, old = sleeping_on_b(mod, workdir, a_mark="no-until")
    g.tick(now=500.0)  # 400 s after the mark: inside recover_minutes (30), nothing happens
    assert not _creates(fake) and "probe-A" not in probes.calls
    g.tick(now=100.0 + 31 * 60)  # recovery window over: probe A -> ok -> hop
    assert "probe-A" in probes.calls
    creates = _creates(fake)
    assert len(creates) == 1 and "cmd-A" in (_flag(creates[0], "--command") or "")
    assert old not in g.state["sleeping"]
    assert "limitedAt" not in g._route_state("A"), "the stale mark is cleared once the probe passes"


def check_limit_without_until_and_failing_probe_does_not_hop(mod, workdir):
    g, fake, probes, old = sleeping_on_b(mod, workdir, a_mark="no-until")
    probes.failing.add("probe-A")
    g.tick(now=100.0 + 31 * 60)
    assert "probe-A" in probes.calls and not _creates(fake) and old in g.state["sleeping"]


def check_healthy_seat_is_untouched(mod, workdir):
    g, fake, _probes = build(mod, workdir)
    fake.add("Producer B", screen="idle composer")
    g.tick(now=100.0)
    g.state["binding"]["route"] = "B"
    g.mark_limited("B", 100.0, WEEK)  # B marked, A free: a healthy (not sleeping) seat must still be left alone
    asks = count_recover(g)
    for moment in (1000.0, 1100.0, 1200.0):
        g.tick(now=moment)
    assert asks == [] and not _creates(fake) and g.binding["route"] == "B"
    assert not [a for a in g.actions if a["kind"] == "producer-recover"]


def check_recover_check_is_rate_limited(mod, workdir):
    g, fake, probes, old = sleeping_on_b(mod, workdir, a_mark="future-until")
    asks = count_recover(g)
    for moment in (1000.0, 1005.0, 1010.0, 1030.0, 1055.0):  # a 5 s tick must not ask every time
        g.tick(now=moment)
    assert len(asks) == 1, asks
    g.tick(now=1000.0 + mod.REFILL_SECONDS + 1)
    assert len(asks) == 2, asks
    assert not _creates(fake)


# ============================================================ defect 2: maintenance continues while the seat sleeps
def check_sleeping_producer_does_not_freeze_the_roster(mod, workdir, monkeypatch):
    g, fake, _probes = build(mod, workdir, roster=[Seat("sol", "Sol", 1)])
    producer = fake.add("Producer A", screen="idle composer")
    g.tick(now=100.0)
    g.state["sleeping"][producer] = {"kind": "producer", "route": "A", "since": 100.0, "wakeAt": WEEK + 120.0,
                                     "wakeAtIso": guardian._iso(WEEK + 120.0), "parsed": True}
    g.mark_limited("A", 100.0, WEEK)
    g.mark_limited("B", 100.0, WEEK)  # nothing to recover to: the seat stays asleep
    queue = g.project / mod.WORKER_QUEUE
    queue.parent.mkdir(parents=True, exist_ok=True)
    queue.write_text(json.dumps({"id": "row1", "seat": "sol", "title": "row1", "brief": "b.md"}) + "\n",
                     encoding="utf-8")
    monkeypatch.setattr(mod.paths, "resolve_run", lambda: "fixture-run")
    monkeypatch.setattr(g, "load_verdict", lambda n: mod.LoadVerdict())
    monkeypatch.setattr(g, "_report_stale_browsers", lambda now: None)
    spawned: list[list[str]] = []
    monkeypatch.setattr(g, "_spawn", lambda argv, tag, now, line="": spawned.append(argv) or True)
    calls = {"flex": 0, "limits": 0}
    monkeypatch.setattr(g, "_flex_refresh", lambda now: calls.__setitem__("flex", calls["flex"] + 1))
    real_limits = g._check_workers_for_limits
    monkeypatch.setattr(g, "_check_workers_for_limits",
                        lambda others, now: (calls.__setitem__("limits", calls["limits"] + 1), real_limits(others, now))[1])
    real_orca = g.orca

    def orca(*args, **kw):
        if args[:2] == ("orchestration", "task-create"):
            return {"result": {"task": {"id": "task-row1"}}}
        return real_orca(*args, **kw)

    g.orca = orca
    before = len(fake.calls)
    g.tick(now=200.0)
    assert producer in g.state["sleeping"], "the Producer stays asleep"
    assert any("launch" in argv and "--route" in argv and argv[argv.index("--route") + 1] == "sol" for argv in spawned), spawned
    assert calls["flex"] >= 1 and calls["limits"] >= 1, calls
    typed = [c for c in fake.calls[before:] if c[:2] == ["terminal", "send"] and _flag(c, "--terminal") == producer]
    assert not typed, "nothing is typed into the sleeping Producer"


# ============================================================ defect 3: an unreadable reset is verified by the probe
def check_quoted_limit_text_with_alive_probe_is_ignored(mod, workdir):
    g, fake, probes = build(mod, workdir)
    fake.add("Producer A", screen=QUOTED)
    g.tick(now=100.0)
    g.tick(now=160.0)
    g.tick(now=220.0)
    assert not _creates(fake), "an alive route must not be abandoned over quoted text"
    assert "limitedAt" not in g._route_state("A") and not g.state["sleeping"]
    assert "probe-A" in probes.calls
    assert any(a["kind"] == "limit-quote-ignored" for a in g.actions)


def check_unreadable_limit_with_failing_probe_still_hops(mod, workdir):
    g, fake, probes = build(mod, workdir)
    probes.failing.add("probe-A")
    fake.add("Producer A", screen=QUOTED)
    g.tick(now=100.0)
    g.tick(now=160.0)
    creates = _creates(fake)
    assert len(creates) == 1 and "cmd-B" in (_flag(creates[0], "--command") or "")
    assert g._route_state("A").get("limitedAt") is not None


def check_quote_check_does_not_probe_every_tick(mod, workdir):
    g, fake, probes = build(mod, workdir)
    fake.add("Producer A", screen=QUOTED)
    for moment in (100.0, 105.0, 110.0, 115.0, 120.0, 125.0):  # the 5 s daemon tick
        g.tick(now=moment)
    assert probes.calls.count("probe-A") <= 2, probes.calls


def _quote_ticks(g, start, count):
    """Run ``count`` 5 s ticks from ``start``; returns the next free moment."""
    moment = start
    for _ in range(count):
        g.tick(now=moment)
        moment += 5.0
    return moment


def _ignores(g) -> int:
    return sum(1 for a in g.actions if a["kind"] == "limit-quote-ignored")


def check_quote_ignore_below_n_stays(mod, workdir):
    g, fake, _probes = build(mod, workdir)
    fake.add("Producer A", screen=QUOTED)
    _quote_ticks(g, 100.0, mod.QUOTE_IGNORE_LIMIT_TICKS - 1 + g.config.limit_confirm_ticks - 1)
    assert not _creates(fake) and not g.state["sleeping"] and "limitedAt" not in g._route_state("A")
    assert _ignores(g) >= 1


def check_quote_ignore_at_n_is_limited_unknown_reset(mod, workdir):
    g, fake, _probes = build(mod, workdir)
    fake.add("Producer A", screen=QUOTED)
    _quote_ticks(g, 100.0, mod.QUOTE_IGNORE_LIMIT_TICKS + g.config.limit_confirm_ticks - 1)  # exactly the Nth counted ignore
    assert g._route_state("A").get("limitedAt") is not None, "N identical idle ticks = a real limit"
    assert any(a["kind"] == "limit" and "reset=unknown" in a["detail"] for a in g.actions)
    assert _creates(fake) or g.state["sleeping"], "the Producer must be replaced or put to sleep"


def check_quote_ignore_busy_pane_resets_counter(mod, workdir):
    g, fake, _probes = build(mod, workdir)
    handle = fake.add("Producer A", screen=QUOTED)
    n = mod.QUOTE_IGNORE_LIMIT_TICKS
    moment = _quote_ticks(g, 100.0, n - 1 + g.config.limit_confirm_ticks - 1)
    fake.screens[handle] = "esc to interrupt\n" + QUOTED  # busy
    moment = _quote_ticks(g, moment, 1)
    fake.screens[handle] = QUOTED
    _quote_ticks(g, moment, n - 1 + g.config.limit_confirm_ticks - 1)
    assert not _creates(fake) and "limitedAt" not in g._route_state("A")


def check_quote_ignore_different_text_resets_counter(mod, workdir):
    g, fake, _probes = build(mod, workdir)
    handle = fake.add("Producer A", screen=QUOTED)
    n = mod.QUOTE_IGNORE_LIMIT_TICKS
    moment = _quote_ticks(g, 100.0, n - 1 + g.config.limit_confirm_ticks - 1)
    fake.screens[handle] = "You have hit your usage limit, other words"
    moment = _quote_ticks(g, moment, 1)
    fake.screens[handle] = QUOTED
    _quote_ticks(g, moment, n - 1)  # the hit counter stays primed: every tick reaches the quote branch
    assert not _creates(fake) and "limitedAt" not in g._route_state("A")


def check_quote_that_disappears_is_never_counted(mod, workdir):
    g, fake, _probes = build(mod, workdir)
    handle = fake.add("Producer A", screen=QUOTED)
    n = mod.QUOTE_IGNORE_LIMIT_TICKS
    moment = 100.0
    for _ in range(3):
        fake.screens[handle] = QUOTED
        moment = _quote_ticks(g, moment, n - 1 + g.config.limit_confirm_ticks - 1)
        fake.screens[handle] = "idle composer"
        moment = _quote_ticks(g, moment, 1)
    assert not _creates(fake) and "limitedAt" not in g._route_state("A")


def check_a_quoted_limit_does_not_stop_producer_supervision(mod, workdir):
    """The quote branch must return ``clear``: with a merely quoted limit on screen the Producer is
    still supervised (idle nudges, rotation) — ``handled`` would end every tick early, forever."""
    g, fake, probes = build(mod, workdir)
    fake.add("Producer A", screen=QUOTED)
    g.tick(now=100.0)  # adopt; one unconfirmed limit hit
    g.tick(now=160.0)  # confirmed hit, probe alive -> the quoted text is ignored
    g.tick(now=700.0)  # idle far past the nudge window: the full supervision path must run
    assert not _creates(fake), "an alive route must not be abandoned over quoted text"
    assert "probe-A" in probes.calls
    assert _nudges(fake), "a quoted limit message must not stop the supervision of the Producer"


def check_a_failed_recover_launch_keeps_the_seat_asleep(mod, workdir, monkeypatch):
    """A ``_launch`` that returns None (no successor was started) must leave the sleeping record:
    dropping the guard would declare the seat recovered while nothing took its place."""
    g, fake, _probes, old = sleeping_on_b(mod, workdir)
    monkeypatch.setattr(g, "_launch", lambda *a, **k: None)
    g.tick(now=1000.0)
    assert old in g.state["sleeping"], "no successor was launched; the seat must stay asleep"
    assert not [a for a in g.actions if a["kind"] == "producer-recover"], g.actions
    assert g.binding["route"] == "B" and g.binding["handle"] == old


def check_recover_never_hops_to_the_same_route(mod, workdir):
    """The seat sleeps ON route B: when B itself is the only route available again, a recover hop to
    B would close and relaunch the very seat that is already there."""
    g, fake, _probes, old = sleeping_on_b(mod, workdir, a_mark="future-until")
    g._route_state("B").update({"limitedAt": 100.0, "until": 160.0})  # B's mark expires long before the wake alarm
    g._save_state()
    g.tick(now=1000.0)
    assert not _creates(fake), "the seat already sleeps on B; a same-route hop relaunches it for nothing"
    assert old in g.state["sleeping"] and g.binding["route"] == "B"


def check_recover_respects_the_launch_retry_hold(mod, workdir):
    """After a failed launch the ``launchRetryAt`` hold must silence the recover branch too."""
    g, fake, _probes, old = sleeping_on_b(mod, workdir)
    g.state["launchRetryAt"] = 1000.0 + 500.0
    g._save_state()
    g.tick(now=1000.0)
    assert not _creates(fake), "the launch hold must stop the recover hop"
    assert old in g.state["sleeping"] and g.binding["route"] == "B"


def check_recover_launch_note_names_the_sleep_over(mod, workdir):
    """The successor's note must say the previous seat was asleep on a limit (reason ``recover``)."""
    g, fake, _probes, old = sleeping_on_b(mod, workdir)
    g.tick(now=1000.0)
    assert len(_creates(fake)) == 1
    assert "asleep on a limit" in str(g.binding.get("note") or ""), g.binding.get("note")


def check_recover_without_a_fresh_handover_says_so(mod, workdir):
    """A recover launch without a fresh committed HANDOVER must carry the reconcile warning: the
    proof request (``handover_proof``) and the warning both key on ``recover``."""
    g, fake, _probes, old = sleeping_on_b(mod, workdir)
    g.tick(now=1000.0)
    assert len(_creates(fake)) == 1
    assert "No fresh committed HANDOVER" in str(g.binding.get("note") or ""), g.binding.get("note")


def check_a_raised_limited_tick_does_not_re_run_maintenance(mod, workdir, monkeypatch):
    """The supervise-loop's error path re-runs maintenance only when the tick did NOT already run it:
    a limited-branch tick that raises after ``_maintain_while_seat_limited`` must not get a second one."""
    g, fake, _probes = build(mod, workdir)
    producer = fake.add("Producer A", screen="idle composer")
    g.tick(now=100.0)
    g.state["sleeping"][producer] = {"kind": "producer", "route": "A", "since": 100.0, "wakeAt": WEEK + 120.0,
                                     "wakeAtIso": guardian._iso(WEEK + 120.0), "parsed": True}
    g.mark_limited("A", 100.0, WEEK)
    g.mark_limited("B", 100.0, WEEK)  # nothing to recover to: every tick takes the limited branch
    real_step = g._maintenance_step
    steps: list[float] = []

    def counting_step(others, now):
        steps.append(now)
        real_step(others, now)

    monkeypatch.setattr(g, "_maintenance_step", counting_step)

    def boom(autonomy, last_tick):
        raise OSError("heartbeat disk full")

    monkeypatch.setattr(g, "_write_heartbeat", boom)  # the tick raises AFTER maintenance ran
    mod._supervise_loop(g, 60.0, once=True)
    assert len(steps) == 1, steps  # the error path must not repeat the maintenance of this tick


def check_recover_hold_is_persisted_for_the_next_run(mod, workdir):
    """The 60 s recover hold lives in the persisted state: a fresh Guardian (restart) must inherit it,
    otherwise every restart asks ``pick_route`` (and probes) again immediately."""
    g, fake, _probes, old = sleeping_on_b(mod, workdir, a_mark="future-until")
    asks = count_recover(g)
    g._recover_producer({"handle": old}, g.state["sleeping"][old], 1000.0)
    assert len(asks) == 1, asks
    g2, _fake2, _probes2 = build(mod, workdir)  # a fresh process: state reloaded from guardian-state.json
    asks2 = count_recover(g2)
    assert g2.state["sleeping"].get(old) is not None
    g2._recover_producer({"handle": old}, g2.state["sleeping"][old], 1005.0)
    assert asks2 == [], asks2  # 5 s after the persisted ask: still inside the 60 s hold


# ------------------------------------------------------------------ the tests (real module)
def test_a_recovered_higher_route_takes_the_sleeping_seat_back(workdir):
    check_recovered_route_is_returned_to(guardian, workdir)


def test_route_still_limited_with_a_future_until_is_not_hopped_to(workdir):
    check_a_still_limited_with_future_until_does_not_hop(guardian, workdir)


def test_dead_route_is_not_hopped_to(workdir):
    check_a_dead_does_not_hop(guardian, workdir)


def test_limit_without_until_is_reprobed_after_the_recover_window_and_hops(workdir):
    check_limit_without_until_is_reprobed_and_hops(guardian, workdir)


def test_limit_without_until_whose_probe_fails_stays_asleep(workdir):
    check_limit_without_until_and_failing_probe_does_not_hop(guardian, workdir)


def test_healthy_seat_never_asks_for_a_recover_route(workdir):
    check_healthy_seat_is_untouched(guardian, workdir)


def test_recover_check_is_rate_limited(workdir):
    check_recover_check_is_rate_limited(guardian, workdir)


def test_a_sleeping_producer_does_not_freeze_the_roster(workdir, monkeypatch):
    check_sleeping_producer_does_not_freeze_the_roster(guardian, workdir, monkeypatch)


def test_quoted_limit_text_with_an_alive_probe_is_ignored(workdir):
    check_quoted_limit_text_with_alive_probe_is_ignored(guardian, workdir)


def test_unreadable_limit_with_a_failing_probe_still_hops(workdir):
    check_unreadable_limit_with_failing_probe_still_hops(guardian, workdir)


def test_quote_check_does_not_probe_on_every_tick(workdir):
    check_quote_check_does_not_probe_every_tick(guardian, workdir)



def test_quote_ignore_below_n_stays(workdir):
    check_quote_ignore_below_n_stays(guardian, workdir)


def test_quote_ignore_at_n_is_limited_unknown_reset(workdir):
    check_quote_ignore_at_n_is_limited_unknown_reset(guardian, workdir)


def test_quote_ignore_busy_pane_resets_counter(workdir):
    check_quote_ignore_busy_pane_resets_counter(guardian, workdir)


def test_quote_ignore_different_text_resets_counter(workdir):
    check_quote_ignore_different_text_resets_counter(guardian, workdir)


def test_quote_that_disappears_is_never_counted(workdir):
    check_quote_that_disappears_is_never_counted(guardian, workdir)


def test_a_quoted_limit_does_not_stop_producer_supervision(workdir):
    check_a_quoted_limit_does_not_stop_producer_supervision(guardian, workdir)


def test_a_failed_recover_launch_keeps_the_seat_asleep(workdir, monkeypatch):
    check_a_failed_recover_launch_keeps_the_seat_asleep(guardian, workdir, monkeypatch)


def test_recover_never_hops_to_the_same_route(workdir):
    check_recover_never_hops_to_the_same_route(guardian, workdir)


def test_recover_respects_the_launch_retry_hold(workdir):
    check_recover_respects_the_launch_retry_hold(guardian, workdir)


def test_recover_launch_note_names_the_sleep_over(workdir):
    check_recover_launch_note_names_the_sleep_over(guardian, workdir)


def test_recover_without_a_fresh_handover_says_so(workdir):
    check_recover_without_a_fresh_handover_says_so(guardian, workdir)


def test_a_raised_limited_tick_does_not_re_run_maintenance(workdir, monkeypatch):
    check_a_raised_limited_tick_does_not_re_run_maintenance(guardian, workdir, monkeypatch)


def test_recover_hold_is_persisted_for_the_next_run(workdir):
    check_recover_hold_is_persisted_for_the_next_run(guardian, workdir)


# ------------------------------------------------------------------ mutants: one broken line each, scenario must go red
def _mutant(tmp_path: Path, old: str, new: str, monkeypatch):
    source = GUARDIAN_SRC.read_text(encoding="utf-8")
    assert source.count(old) == 1, f"mutation anchor must occur exactly once: {old!r} ({source.count(old)})"
    path = tmp_path / "guardian_mutant.py"
    path.write_text(source.replace(old, new), encoding="utf-8")
    name = f"guardian_mutant_{abs(hash(old)) % 10**8}"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    # A fresh import reinitializes this constant independently of conftest's patched guardian.
    module.CHILD_WT_ROOT = guardian.CHILD_WT_ROOT
    return module


MUTANTS = [
    # (id, anchor, replacement, scenario that must catch it)
    ("skip-pick-route", "successor = self.pick_route(\"recover\", now, current or None)",
     "successor = None", check_recovered_route_is_returned_to),
    ("ignore-until", "            if now < ready:\n                return False\n",
     "            if False:\n                return False\n",
     check_a_still_limited_with_future_until_does_not_hop),
    ("recover-never-rate-limited", "if now - float(maint.get(\"recover\") or 0.0) < REFILL_SECONDS:",
     "if False:", check_recover_check_is_rate_limited),
    ("hop-while-healthy", "        if self._recently_woken(handle, now):\n            return \"clear\"\n        screen = self._read_screen(handle)\n        text = self._limit_text(screen, self._limit_patterns(route))\n        reset = parse_reset_time(text, now, self.config.timezone_name)\n        permanent = bool(text and reset is None and NO_RESET_RE.search(text))\n        if permanent:\n            # Re-read",
     "        self._recover_producer(row, {\"route\": route_name}, now)\n        if self._recently_woken(handle, now):\n            return \"clear\"\n        screen = self._read_screen(handle)\n        text = self._limit_text(screen, self._limit_patterns(route))\n        reset = parse_reset_time(text, now, self.config.timezone_name)\n        permanent = bool(text and reset is None and NO_RESET_RE.search(text))\n        if permanent:\n            # Re-read",
     check_healthy_seat_is_untouched),
    ("frozen-roster", "            self._maintain_while_seat_limited(others, now)\n            self._write_heartbeat(True, now)",
     "            self._write_heartbeat(True, now)", check_sleeping_producer_does_not_freeze_the_roster),
    ("trust-screen-text", "ignore_quote = reset is None and route is not None and route.probe and self.probe(route, now)", "ignore_quote = False", check_quoted_limit_text_with_alive_probe_is_ignored),
    ("quote-ignore-gt-not-ge", "            if seen >= QUOTE_IGNORE_LIMIT_TICKS:", "            if seen > QUOTE_IGNORE_LIMIT_TICKS:",
     check_quote_ignore_at_n_is_limited_unknown_reset),
    ("quote-ignore-busy-no-reset",
     "            self.limit_hits.pop(handle, None)\n            self.quote_ignores.pop(handle, None)\n            return \"clear\"\n",
     "            self.limit_hits.pop(handle, None)\n            return \"clear\"\n",
     check_quote_ignore_busy_pane_resets_counter),
    ("quote-clear-handled",
     '                         detail=f"route={route.name} probe alive; reset unreadable; matched text taken as quoted content")\n'
     '            self._save_state()\n'
     '            return "clear"\n',
     '                         detail=f"route={route.name} probe alive; reset unreadable; matched text taken as quoted content")\n'
     '            self._save_state()\n'
     '            return "handled"\n',
     check_a_quoted_limit_does_not_stop_producer_supervision),
    ("recover-launch-fail-ignored",
     '        if self._launch(successor, "recover", now, old=row,\n'
     '                        need_proof_since=float(binding.get("startedAt") or 0.0)) is None:\n'
     '            return False\n',
     '        if self._launch(successor, "recover", now, old=row,\n'
     '                        need_proof_since=float(binding.get("startedAt") or 0.0)) is None:\n'
     '            pass\n',
     check_a_failed_recover_launch_keeps_the_seat_asleep),
    ("recover-same-route-hop",
     "        if successor is None or successor.name == current:\n",
     "        if successor is None:\n",
     check_recover_never_hops_to_the_same_route),
    ("recover-retry-hold-dropped",
     '        if now < float(self.state.get("launchRetryAt") or 0.0):\n            return False\n',
     "        if False:\n            return False\n",
     check_recover_respects_the_launch_retry_hold),
    ("recover-note-dropped",
     '            "recover": "Previous seat was asleep on a limit; this route is available again; resume from HANDOVER.",\n',
     "",
     check_recover_launch_note_names_the_sleep_over),
    ("recover-proof-set-dropped",
     '        if reason in ("death", "limit", "wake", "recover"):\n',
     '        if reason in ("death", "limit", "wake"):\n',
     check_recover_without_a_fresh_handover_says_so),
    ("recover-proof-note-dropped",
     '        if reason in ("death", "limit", "wake", "recover") and proof is not None and not proof[0]:\n',
     '        if reason in ("death", "limit", "wake") and proof is not None and not proof[0]:\n',
     check_recover_without_a_fresh_handover_says_so),
    ("maintenance-ran-dropped",
     '        self._step(self._check_workers_for_limits, others, now)\n'
     '        self._maintenance_ran = True\n'
     '        self._maintenance_step(others, now)\n'
     '\n'
     '    def _tick_autonomy_off(self, inventory: list[dict], now: float) -> None:\n',
     '        self._step(self._check_workers_for_limits, others, now)\n'
     '        self._maintenance_step(others, now)\n'
     '\n'
     '    def _tick_autonomy_off(self, inventory: list[dict], now: float) -> None:\n',
     check_a_raised_limited_tick_does_not_re_run_maintenance),
    ("recover-hold-not-persisted",
     '        maint["recover"] = now\n        self._save_state()\n',
     '        maint["recover"] = now\n',
     check_recover_hold_is_persisted_for_the_next_run),
]


@pytest.mark.parametrize("ident, old, new, scenario", MUTANTS, ids=[m[0] for m in MUTANTS])
def test_mutant_goes_red(tmp_path, monkeypatch, _reaper_temp_root, _sleep_host, workdir, ident, old, new, scenario):
    mutant = _mutant(tmp_path, old, new, monkeypatch)
    _check_lane_root(mutant.CHILD_WT_ROOT, _reaper_temp_root)
    _sleep_host(mutant)
    # scenarios that take (mod, workdir, monkeypatch) get the fixture; the rest run without it
    args = (mutant, workdir, monkeypatch) if scenario.__code__.co_argcount == 3 else (mutant, workdir)
    with pytest.raises(AssertionError):
        scenario(*args)
