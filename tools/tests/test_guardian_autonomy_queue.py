"""Queue dependencies/zone fixtures; no live worker processes."""
import errno
import json

import pytest

import guardian
from test_guardian import harness, load_verdict, make_config, Seat, workdir


def queue_fixture(workdir, monkeypatch):
    g, fake, clock = harness(workdir, make_config(roster=[Seat("sol", "Sol", 2), Seat("terra", "Terra", 1)]))
    monkeypatch.setattr(guardian.paths, "resolve_run", lambda: "fixture-run")
    monkeypatch.setattr(g, "_report_stale_browsers", lambda now: None)
    monkeypatch.setattr(g, "load_verdict", load_verdict)  # the real LoadVerdict: an open gate
    tasks = []
    def orca(*args, **kw):
        if args[:2] == ("orchestration", "task-create"):
            title = args[args.index("--task-title") + 1]
            tasks.append(title)
            return {"result": {"task": {"id": "task-" + title}}}
        if args[:2] == ("orchestration", "task-list"):
            return {"result": {"tasks": [{"id": "task-" + title, "title": title, "status": "ready"}
                                         for title in tasks]}}
        return {"result": {}}
    g.orca = orca
    spawned: list[tuple[str, str, list[str]]] = []
    # The real signature is `_spawn(argv, tag, now, line="")` (120c8af30): a launch passes its queue line, a reap
    # does not. A 3-arg stub raised TypeError on every launch and `_step` swallowed it, so nothing spawned at all.
    monkeypatch.setattr(g, "_spawn", lambda argv, tag, now, line="": spawned.append((tag, line, list(argv))) or True)
    return g, tasks, spawned


def launched(spawned):
    """The queue lines whose launch `_refill_step` really spawned, in order."""
    return [line for tag, line, _argv in spawned if tag == "launch"]


def write_rows(g, rows):
    path = g.project / guardian.WORKER_QUEUE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


@pytest.mark.parametrize("fail_write", [1, 2])
def test_refill_waits_for_durable_queue_state(workdir, monkeypatch, fail_write):
    g, tasks, spawned = queue_fixture(workdir, monkeypatch)
    write_rows(g, [{"id": "next", "seat": "sol", "title": "next"}])
    write_json = guardian._write_json
    writes = 0

    def disk_fills(path, value):
        nonlocal writes
        if path == g.state_path:
            writes += 1
            if writes == fail_write:
                raise OSError(errno.ENOSPC, "No space left on device")
        return write_json(path, value)

    monkeypatch.setattr(guardian, "_write_json", disk_fills)
    with pytest.raises(OSError, match="No space left"):
        g._refill_step([], 100)
    assert not launched(spawned)
    assert "next" not in g.state["queue"]
    assert tasks == ([] if fail_write == 1 else ["next"])
    # Orca still knows about a task created before a failed save. Adopt it on the next refill.
    g._refill_step([], 200)
    assert tasks == ["next"]
    assert launched(spawned) == ["next"]


def test_refill_does_not_create_a_task_if_existing_tasks_cannot_be_read(workdir, monkeypatch):
    g, tasks, spawned = queue_fixture(workdir, monkeypatch)
    write_rows(g, [{"id": "next", "seat": "sol", "title": "next"}])
    orca = g.orca
    g.orca = lambda *args, **kw: {} if args[:2] == ("orchestration", "task-list") else orca(*args, **kw)
    with pytest.raises(guardian.orca_cli.OrcaCliError, match="task-list is unverifiable"):
        g._refill_step([], 100)
    assert not tasks and not launched(spawned)


@pytest.mark.parametrize("status", [None, "pending", "launching", "launched", "failed"])
def test_after_requires_closed_predecessor(workdir, monkeypatch, status):
    g, tasks, spawned = queue_fixture(workdir, monkeypatch)
    write_rows(g, [{"id": "second", "seat": "sol", "title": "second", "after": "first"}])
    if status:
        g.state["queue"]["first"] = {"status": status, "at": guardian._iso(100)}
    assert not g._queue_pending("sol")
    g._maintenance_step([], 100)
    assert tasks == []
    assert launched(spawned) == []          # a waiting-on-predecessor line is never spawned
    g.state["queue"]["first"] = {"status": "closed"}
    assert [r["id"] for r in g._queue_pending("sol")] == ["second"]


@pytest.mark.parametrize("zone", ["src/app.js", ["js/engine.js", "src/app.js"]])
def test_zone_blocks_live_holder_and_releases_on_close(workdir, monkeypatch, zone):
    g, tasks, spawned = queue_fixture(workdir, monkeypatch)
    write_rows(g, [{"id": "holder", "seat": "terra", "zone": zone},
                   {"id": "next", "seat": "sol", "title": "next", "zone": ["src/app.js"]}])
    g.state["queue"]["holder"] = {"status": "launched", "handle": "term_holder", "zone": zone}
    g._maintenance_step([{"handle": "term_holder", "title": "Terra"}], 100)
    assert tasks == []
    assert launched(spawned) == []          # the zone is held: no launch at all
    g._maintenance_step([], 200)
    assert tasks == ["next"]
    assert launched(spawned) == ["next"]    # the launcher really ran for the released line
    # The launch is not `spawned[0]`: since 9eb2d90a09 a tick also spawns `worker.py reap --apply --idle` once a
    # minute even when no tab is counted (tools/tests/test_tabs_auto_close.py pins exactly that). Find the launch
    # by its tag instead, and let only the IDLE reaper stand ahead of it — a bare `reap --apply` may close a tab
    # that is still working, so it may never be the chore that runs first.
    chores = [entry for entry in spawned if entry[0] != "launch"]
    assert len(spawned) - len(chores) == 1, spawned
    assert [(tag, argv[2:]) for tag, _line, argv in chores] == [("reap", ["reap", "--apply", "--idle"])] * len(chores), spawned
    tag, line, argv = next(entry for entry in spawned if entry[0] == "launch")
    assert (tag, line) == ("launch", "next") and argv[2:5] == ["launch", "--task", "task-next"], argv   # `worker.py launch --task task-next`


def test_same_tick_reserves_zone_before_second_seat_launches(workdir, monkeypatch):
    g, tasks, spawned = queue_fixture(workdir, monkeypatch)
    write_rows(g, [{"id": "one", "seat": "sol", "title": "one", "zone": "src/app.js"},
                   {"id": "two", "seat": "terra", "title": "two", "zone": "src/app.js"}])
    g._maintenance_step([], 100)
    assert tasks == ["one"]
    assert launched(spawned) == ["one"]     # one launch, for the line that won the zone
    assert g.state["queue"]["one"]["zone"] == ["src/app.js"]


def test_blocked_row_does_not_hide_independent_work(workdir, monkeypatch):
    g, tasks, spawned = queue_fixture(workdir, monkeypatch)
    write_rows(g, [{"id": "wait", "seat": "sol", "title": "wait", "after": "absent"},
                   {"id": "ready", "seat": "sol", "title": "ready"}])
    g._maintenance_step([], 100)
    assert tasks == ["ready"]
    assert launched(spawned) == ["ready"]


def test_queue_cli_roundtrip_and_wait_reasons(workdir, monkeypatch, capsys):
    g, _tasks, _spawn = queue_fixture(workdir, monkeypatch)
    monkeypatch.setattr(guardian.paths, "PROJECT", g.project)
    monkeypatch.setattr(guardian, "runtime_dir", lambda: g.runtime)
    monkeypatch.setattr(guardian, "load_config", lambda: g.config)
    args = guardian.build_parser().parse_args(["queue", "--add", "--id", "next", "--seat", "sol",
                                              "--after", "first", "--zone", "src/app.js", "--zone", "js/srs.js"])
    assert guardian.command_queue(args) == 0
    row = g._queue_items()[0]
    assert row["after"] == "first" and row["zone"] == ["src/app.js", "js/srs.js"]
    view = guardian.build_parser().parse_args(["queue"])
    guardian.command_queue(view)
    assert "waiting on first" in capsys.readouterr().out
    g.state["queue"] = {"first": {"status": "closed"},
                        "holder": {"status": "launched", "zone": ["src/app.js"], "handle": "worker"}}
    g._save_state()
    guardian.command_queue(view)
    assert "zone busy: src/app.js" in capsys.readouterr().out


def test_queue_line_splits_pending_from_tombstones(workdir, monkeypatch, capsys):
    r"""A tombstone is a retirement record: `_queue_pending` never picks it (it matches a roster seat name) and the row
    still never launches — only the printed count changed, and it now says both numbers."""
    g, _tasks, _spawn = queue_fixture(workdir, monkeypatch)
    monkeypatch.setattr(guardian.paths, "PROJECT", g.project)
    monkeypatch.setattr(guardian, "runtime_dir", lambda: g.runtime)
    monkeypatch.setattr(guardian, "load_config", lambda: g.config)
    write_rows(g, [{"id": "live", "seat": "sol", "title": "live"},
                   {"id": "gone", "seat": "retired", "title": "gone"},
                   {"id": "gone2", "seat": "retired", "title": "gone2"}])
    guardian.command_queue(guardian.build_parser().parse_args(["queue"]))
    out = capsys.readouterr().out
    assert "1 pending, 2 tombstones" in out, out
    assert [row["id"] for row in g._queue_pending("sol")] == ["live"]


def refused_line(workdir, monkeypatch, reason: str):
    r"""That is exactly the state `worker.py launch` leaves behind on a `Refused` (exit 3, before `terminal create`),
    so `_reconcile_queue` reads the log to tell one refusal class from another."""
    g, _tasks, _spawned = queue_fixture(workdir, monkeypatch)
    (g.runtime / "launch-row1.log").write_text(f"REFUSED: {reason}\n", encoding="utf-8")
    g.state["queue"]["row1"] = {"status": "launching", "task": "t_1", "seat": "sol", "at": guardian._iso(100.0),
                                "log": "launch-row1.log"}
    return g


@pytest.mark.parametrize("reason", [
    "Machine busy (CPU 86.7% > 65%) — close finished tabs, do not open new.",
    "Machine busy (free RAM 3.1 GB < 4 GB) — close finished tabs, do not open new.",
    "Machine busy (workers 8/8) — close finished tabs, do not open new.",
])
def test_a_machine_gate_refusal_goes_back_to_pending_at_once_without_an_attempt(workdir, monkeypatch, reason):
    g = refused_line(workdir, monkeypatch, reason)
    g._reconcile_queue([], 200.0)
    rec = g.state["queue"]["row1"]
    assert rec["status"] == "pending", rec
    assert int(rec.get("attempts") or 0) == 0, rec
    assert rec["lastFailure"].startswith("refused: "), rec
    assert any(a["kind"] == "launch-refused" for a in g.actions), g.actions


def test_a_machine_gate_refusal_leaves_an_existing_attempt_count_alone(workdir, monkeypatch):
    g = refused_line(workdir, monkeypatch, "Machine busy (CPU 91% > 65%) — close finished tabs, do not open new.")
    g.state["queue"]["row1"]["attempts"] = 1
    g._reconcile_queue([], 200.0)
    rec = g.state["queue"]["row1"]
    assert (rec["status"], rec["attempts"]) == ("pending", 1), rec


@pytest.mark.parametrize("reason", [
    "roster seat 'sol' has no command",                  # worker.py:505
    "unknown route 'sol'; roster seats: none",           # worker.py:502
    "orca is not running",                               # worker.py:168/174/200 and :913
])
def test_every_other_refusal_counts_an_attempt_and_ends_failed_at_the_cap(workdir, monkeypatch, reason):
    r"""These refuse again on every retry, so retrying them every 60 s is a loop for ever."""
    g = refused_line(workdir, monkeypatch, reason)
    g._reconcile_queue([], 200.0)
    rec = g.state["queue"]["row1"]
    assert (rec["status"], rec["attempts"]) == ("pending", 1), rec
    assert rec["lastFailure"].startswith("refused: "), rec
    g.state["queue"]["row1"]["status"] = "launching"     # the refill step picks a pending line up again
    g._reconcile_queue([], 200.0 + guardian.REFILL_SECONDS)
    rec = g.state["queue"]["row1"]
    assert (rec["status"], rec["attempts"]) == ("failed", guardian.QUEUE_LAUNCH_TRIES), rec
    assert [incident["kind"] for incident in g.state["incidents"]] == ["queue-launch-failed"], g.state["incidents"]
    assert rec["lastFailure"] == f"refused: {reason}"[:200], rec


def test_a_live_tab_refusal_adopts_that_tab_and_closes_with_it(workdir, monkeypatch):
    g = refused_line(workdir, monkeypatch, "task t_1 already has a live Worker tab (term_9a-1)")
    g._reconcile_queue([{"handle": "term_9a-1"}], 200.0)
    rec = g.state["queue"]["row1"]
    assert (rec["status"], rec["handle"]) == ("launched", "term_9a-1"), rec
    assert int(rec.get("attempts") or 0) == 0, rec
    g._reconcile_queue([], 300.0)
    assert g.state["queue"]["row1"]["status"] == "closed", g.state["queue"]["row1"]


def test_an_already_done_refusal_closes_the_line(workdir, monkeypatch):
    g = refused_line(workdir, monkeypatch, "task t_1 is already done")
    g._reconcile_queue([], 200.0)
    rec = g.state["queue"]["row1"]
    assert rec["status"] == "closed", rec
    assert int(rec.get("attempts") or 0) == 0, rec


def test_a_refused_line_never_waits_out_the_stale_window_first(workdir, monkeypatch):
    g = refused_line(workdir, monkeypatch, "orca is not running")
    g._reconcile_queue([], 100.0 + guardian.STALE_LAUNCH_SECONDS / 2)
    assert g.state["queue"]["row1"]["attempts"] == 1, g.state["queue"]["row1"]
    assert not any(a["kind"] == "queue-stale-launch" for a in g.actions), g.actions


def test_dry_fixture_sequence(workdir, monkeypatch):
    g, tasks, spawned = queue_fixture(workdir, monkeypatch)
    write_rows(g, [{"id": "first", "seat": "sol", "title": "first", "zone": "src/app.js"},
                   {"id": "second", "seat": "terra", "title": "second", "after": "first", "zone": "src/app.js"}])
    g._maintenance_step([], 100)
    assert tasks == ["first"]
    assert launched(spawned) == ["first"]
    print("fixture t=100: first launching; second waiting on first")
    g.state["queue"]["first"].update(status="launched", handle="term_first")
    g._maintenance_step([{"handle": "term_first", "title": "Sol"}], 200)
    assert tasks == ["first"]
    assert launched(spawned) == ["first"]
    print("fixture t=200: first live; second remains blocked")
    g._maintenance_step([], 300)
    assert tasks == ["first", "second"]
    assert launched(spawned) == ["first", "second"]     # one launch per line, no duplicate spawn
    assert g.state["queue"]["first"]["status"] == "closed"
    print("fixture t=300: first closed; second launching; 2 task creations, 2 launches, 0 conflicting launches")


def test_fresh_capacity_before_each_seat_and_reservation_after_restart(workdir, monkeypatch):
    g, tasks, spawned = queue_fixture(workdir, monkeypatch)
    write_rows(g, [{"id": seat, "seat": seat, "title": seat} for seat in ("sol", "terra")])
    counts = []
    def gate(n):
        counts.append(n)
        return guardian.assess_load(guardian.Limits(max_workers=1), None, n)
    monkeypatch.setattr(g, "_launch_gate", gate)
    g._refill_step([], 100)
    assert launched(spawned) == ["sol"]
    assert counts == [0, 1]
    # No terminal is visible yet; the persisted reservation survives a Guardian restart.
    g.state = json.loads(g.state_path.read_text())
    g._refill_step([], 200)
    assert launched(spawned) == ["sol"]
    g.state["queue"]["sol"]["status"] = "closed"
    g._refill_step([], 300)
    assert launched(spawned) == ["sol", "terra"]


def test_mixed_owners_retain_review_and_successor_after_restart(workdir, monkeypatch):
    from types import SimpleNamespace
    import lead_batch

    g, tasks, spawned = queue_fixture(workdir, monkeypatch)
    rows = [{"id": name, "seat": "sol", "title": name} for name in ("producer", "producer2", "review")]
    write_rows(g, rows)
    by_id = {r["id"]: r for r in rows}
    claim = SimpleNamespace(command="claim", task="batch", session="s1", row=["review"])
    lead_batch.record(g.runtime, g.project, by_id, claim)
    with pytest.raises(ValueError, match="already has a lead"):
        lead_batch.record(g.runtime, g.project, by_id, SimpleNamespace(**{**vars(claim), "task": "other"}))
    monkeypatch.setattr(g, "_structured_leads", lambda batches: {"batch": {"dispatchId": "ctx1"}})
    g._refill_step([], 100)
    g._refill_step([], 200)
    assert launched(spawned) == ["producer", "review"]
    g.state["queue"]["review"].update(status="closed")
    g._save_state(required=True)
    successor = SimpleNamespace(command="handoff", task="batch", session="s2", lead_task="new", note="Replay first")
    lead_batch.record(g.runtime, g.project, by_id, successor)
    batches = lead_batch.ownership(g.runtime)
    assert batches["batch"]["lead_task"] == "new"
    assert "Replay first" in "\n".join(lead_batch.status_lines(batches, by_id, g.state, {}))
    calls = []
    def resumed(*args, **kwargs):
        calls.append(args)
        if "worker-list" in args:
            return {"result": {"workers": [{"taskId": "new", "agentTerminalHandle": "structworker_s2",
                                            "dispatchId": "ctx2"}]}}
        return {"ok": True}
    monkeypatch.undo()
    g.orca = resumed
    monkeypatch.setattr(guardian.paths, "resolve_run", lambda: "run-fixture")
    g._batch_deliveries(201)
    g.state = json.loads(g.state_path.read_text())
    g._batch_deliveries(301)
    sends = [args for args in calls if "send" in args]
    assert len(sends) == 1 and "dispatch:ctx2" in sends[0]


def test_blocked_directory_protects_nested_file_but_not_adjacent_prefix(workdir, monkeypatch):
    g, tasks, spawned = queue_fixture(workdir, monkeypatch)
    write_rows(g, [{"id": "conflict", "seat": "sol", "zone": "app/ui/a"},
                   {"id": "independent", "seat": "sol", "zone": "app/ui2/a"}])
    g.state["queue"]["holder"] = {"status": "launching", "zone": "app/ui/"}
    assert [row["id"] for row in g._queue_pending("sol")] == ["independent"]


def _retitle_fixture(workdir, title, handle="term_00000001"):
    g, fake, clock = harness(workdir, make_config(roster=[Seat("sol", "Sol", 1)]))
    fake.add(title, handle=handle, agent="claude")
    g.state["queue"]["row1"] = {"status": "launched", "task": "t_1", "seat": "sol", "handle": handle,
                                "at": guardian._iso(100.0)}
    g.runtime.mkdir(parents=True, exist_ok=True)
    (g.runtime / "worker-launches.jsonl").write_text(json.dumps(
        {"handle": handle, "ok": True, "route": "sol", "task": "t_1", "title": "Sol · copy brief"}) + "\n")
    others = g._others(g._inventory(), None)
    return g, others


def test_a_launched_worker_retitled_with_the_blitz_token_stays_live(workdir):
    g, others = _retitle_fixture(workdir, "NIGHT7 BLITZ3 copy brief")
    g._reconcile_queue(others, 200.0)
    assert g.state["queue"]["row1"]["status"] == "launched", g.state["queue"]["row1"]
    assert [seat.name for seat, n in g._seat_status(others) if n] == ["sol"]  # roster n/m counts it too


def test_a_truly_gone_launched_tab_is_still_closed(workdir):
    g, others = _retitle_fixture(workdir, "Sol · copy brief")
    g.state["queue"]["row1"]["handle"] = "term_gone"
    g._reconcile_queue(g._others(g._inventory(), None), 200.0)
    assert g.state["queue"]["row1"]["status"] == "closed"


def test_an_owner_blitz_tab_without_a_queue_line_is_still_ignored(workdir):
    g, fake, clock = harness(workdir, make_config(roster=[Seat("sol", "Sol", 1)]))
    fake.add("Hai · BLITZ39", handle="term_owner", agent="claude")
    assert g._others(g._inventory(), None) == []


def test_a_launch_row_hands_its_own_brief_to_the_tab(workdir, monkeypatch):
    """A tab was launched for
    lane-one and executed LANE-FIVE, the row of the seat that shares its MODEL name. The
    Guardian knows the row's brief before it starts worker.py, so it passes it: the tab is told its own path even when
    Orca's `--inject` is not recognised and worker.py has to type the line itself."""
    g, tasks, spawned = queue_fixture(workdir, monkeypatch)
    write_rows(g, [{"id": "row-1", "seat": "sol", "title": "LANE-ONE",
                    "brief": ".runtime/briefs/2026-01-14/batch-a/LANE_ONE.md",
                    "product": "work/agents/reports/content/2026_12_14_LANE_ONE.md"}])
    g._refill_step([], 100)
    argv = [entry[2] for entry in spawned if entry[0] == "launch"][0]
    assert "--brief" in argv, argv
    assert argv[argv.index("--brief") + 1] == ".runtime/briefs/2026-01-14/batch-a/LANE_ONE.md"
    assert argv[argv.index("--product") + 1] == "work/agents/reports/content/2026_12_14_LANE_ONE.md"


def test_the_orca_task_spec_forbids_looking_the_task_up(workdir, monkeypatch):
    """The same rule on the `--inject` path, where the tab DOES receive the Task block: the spec must say the brief is
    its own, so a Worker never resolves «my task» out of the register or a briefs folder."""
    g, tasks, spawned = queue_fixture(workdir, monkeypatch)
    write_rows(g, [{"id": "row-1", "seat": "sol", "title": "APPLY", "brief": ".runtime/briefs/x/APPLY.md",
                    "product": "work/agents/reports/ops/APPLY.md"}])
    specs = []
    orca = g.orca

    def capture(*args, **kw):
        if args[:2] == ("orchestration", "task-create"):
            specs.append(args[args.index("--spec") + 1])
        return orca(*args, **kw)

    g.orca = capture
    g._refill_step([], 100)
    assert specs, "no task was created"
    spec = specs[0]
    assert "Execute the brief in .runtime/briefs/x/APPLY.md exactly as written" in spec
    assert "never look your task up in work/agents/registers/WORKER_QUEUE.jsonl" in spec


def test_an_adopted_task_is_launched_as_adopted_so_its_own_brief_still_reaches_the_tab(workdir, monkeypatch):
    """an in-flight task with the same title is ADOPTED instead of minted
    twice, and an adopted task keeps the `--spec` it was created with — `orca orchestration task-update` writes a
    status or a note and cannot rewrite it. The register holds 39 title keys with more than one brief, so the adopted
    tab can read a Task block that names another brief while `--brief` sits in argv doing nothing. The Guardian must
    tell the launch it adopted the task, so the brief is typed into the tab instead."""
    g, tasks, spawned = queue_fixture(workdir, monkeypatch)
    orca = g.orca

    def with_in_flight(*args, **kw):
        if args[:2] == ("orchestration", "task-list"):
            return {"result": {"tasks": [{"id": "task-LANE-ONE", "title": "LANE-ONE",
                                          "status": "ready"}]}}
        return orca(*args, **kw)

    g.orca = with_in_flight
    write_rows(g, [{"id": "row-1", "seat": "sol", "title": "LANE-ONE",
                    "brief": ".runtime/briefs/2026-01-14/batch-a/LANE_ONE.md",
                    "product": "work/agents/reports/content/2026_12_14_LANE_ONE.md"}])
    g._refill_step([], 100)
    assert tasks == [], "a live task with this title is adopted, never minted a second time"
    argv = [entry[2] for entry in spawned if entry[0] == "launch"][0]
    assert "--adopted" in argv, argv
    assert argv[argv.index("--brief") + 1] == ".runtime/briefs/2026-01-14/batch-a/LANE_ONE.md"


def _in_flight(g, rows):
    orca = g.orca

    def with_in_flight(*args, **kw):
        if args[:2] == ("orchestration", "task-list"):
            return {"result": {"tasks": rows}}
        return orca(*args, **kw)

    g.orca = with_in_flight


def test_a_briefless_adopted_row_is_launched_as_adopted_with_its_own_spec(workdir, monkeypatch):
    """`if adopted and brief` withheld `--adopted` from a
    brief-less row, so worker.py took `--inject` and the tab read the Task block the adopted task was CREATED with —
    another row's spec, possibly naming another row's brief. A brief-less adopted row must launch `--adopted`, and its
    own spec must reach the tab as a file the typed line names (the typed brief-less line would only point the tab at
    the same stale Task block)."""
    g, tasks, spawned = queue_fixture(workdir, monkeypatch)
    _in_flight(g, [{"id": "task-A-original", "title": "SHARED-TITLE-LANE: do the thing", "status": "ready"}])
    write_rows(g, [{"id": "row-B", "seat": "sol", "title": "SHARED-TITLE-LANE: do the thing",
                    "spec": "Row B own spec: fix tools/b_only.py and stop."}])
    g._refill_step([], 100)
    assert tasks == [], "the live task is adopted, never minted twice"
    argv = [entry[2] for entry in spawned if entry[0] == "launch"][0]
    assert "--adopted" in argv, argv
    assert "--brief" in argv, argv
    own = g.project / argv[argv.index("--brief") + 1]
    text = own.read_text(encoding="utf-8")
    assert "Row B own spec: fix tools/b_only.py and stop." in text, text
    assert "SHARED-TITLE-LANE: do the thing" in text, text


def test_a_task_filed_under_another_line_is_never_adopted_by_this_line(workdir, monkeypatch):
    """adoption was keyed by the 77-char title alone, so row B adopted row A's in-flight task and
    was then filed in state under A's task id — B's worker_done was attributed through A's task. A task the state
    already files under ANOTHER line is that line's; this line mints its own."""
    g, tasks, spawned = queue_fixture(workdir, monkeypatch)
    title = "[RETIRED superseded] " + "x" * 60 + " shared prefix"
    _in_flight(g, [{"id": "task-A-trunc", "title": guardian.task_title_key(title), "status": "ready"}])
    g.state["queue"]["row-A"] = {"status": "closed", "task": "task-A-trunc", "seat": "sol", "title": title + " A"}
    write_rows(g, [{"id": "row-B", "seat": "sol", "title": title + " B", "brief": ".runtime/briefs/x/B.md"}])
    g._refill_step([], 100)
    argv = [entry[2] for entry in spawned if entry[0] == "launch"][0]
    assert argv[argv.index("--task") + 1] != "task-A-trunc", argv
    assert "--adopted" not in argv, argv
    assert g.state["queue"]["row-B"]["task"] != "task-A-trunc"


def test_a_line_readopts_its_own_task_first(workdir, monkeypatch):
    """The line's own task in state is adopted before any title match, so a relaunch of the same line keeps its
    task even when another in-flight task carries the same title key."""
    g, tasks, spawned = queue_fixture(workdir, monkeypatch)
    _in_flight(g, [{"id": "task-other", "title": "SAME-KEY-LANE: work", "status": "ready"},
                   {"id": "task-own", "title": "SAME-KEY-LANE: work", "status": "ready"}])
    g.state["queue"]["row-B"] = {"status": "failed-retry", "task": "task-own", "seat": "sol", "title": "SAME-KEY-LANE: work"}
    write_rows(g, [{"id": "row-B", "seat": "sol", "title": "SAME-KEY-LANE: work", "brief": ".runtime/briefs/x/B.md"}])
    g._refill_step([], 100)
    argv = [entry[2] for entry in spawned if entry[0] == "launch"][0]
    assert argv[argv.index("--task") + 1] == "task-own", argv
    assert "--adopted" in argv, argv


# these bytes are PASTED from LIVE refusals of the real CLI on this machine, not
# built to fit the parser. `orca orchestration task-create --run <run> --from <handle> --task-title … --spec … --json`
# on a refused call exits 1, writes the JSON body to STDOUT and the prose mirror to STDERR, and `orca_cli.run_json`
# raises from STDERR ALONE (`tools/orca_cli.py:101-102`) — so the text `_orca_error_code` sees is the STDERR line
# prefixed by `Orca orchestration task-create: `. The old fixture handed the function a hand-written exit-0 body from
# the seam's other branch, which is exactly why the broken parse passed: the shape was invented, not measured.
LIVE_CONSUMER_FENCED_STDOUT = (
    '{"ok":false,"error":{"code":"consumer_fenced","message":"This caller is not bound to Run '
    'run_000000000001, which is bound to term_00000000-0000-4000-8000-00000000000a. Nothing changed. '
    'Orchestration mutation request ID: 00000000-0000-4000-8000-000000000001.","data":{"orchestrationRequestId":'
    '"00000000-0000-4000-8000-000000000001","originalCommand":["/opt/orca/orca",'
    '"orchestration","task-create","--run","run_000000000001","--from",'
    '"term_00000000-0000-4000-8000-00000000000b","--task-title","probe-never-created","--spec",'
    '"probe; must not create","--json"]}}}\n')
LIVE_CONSUMER_FENCED_STDERR = (
    "error: consumer_fenced: This caller is not bound to Run run_000000000001, which is bound to "
    "term_00000000-0000-4000-8000-00000000000a. Nothing changed. Orchestration mutation request ID: "
    "00000000-0000-4000-8000-000000000001.\n")
LIVE_RUN_NOT_FOUND_STDOUT = (
    '{"ok":false,"error":{"code":"run_not_found","message":"Run run_0000doesnotexist was not found. '
    'Orchestration mutation request ID: 00000000-0000-4000-8000-000000000002.","data":{"orchestrationRequestId":'
    '"00000000-0000-4000-8000-000000000002","originalCommand":["/opt/orca/orca",'
    '"orchestration","task-create","--run","run_0000doesnotexist","--from","term_bogus000","--task-title",'
    '"probe","--spec","probe","--json"]}}}\n')
LIVE_RUN_NOT_FOUND_STDERR = (
    "error: run_not_found: Run run_0000doesnotexist was not found. Orchestration mutation request ID: "
    "00000000-0000-4000-8000-000000000002.\n")
LIVE_REFUSALS = {"consumer_fenced": (LIVE_CONSUMER_FENCED_STDOUT, LIVE_CONSUMER_FENCED_STDERR),
                 "run_not_found": (LIVE_RUN_NOT_FOUND_STDOUT, LIVE_RUN_NOT_FOUND_STDERR)}


def fenced_fixture(workdir, monkeypatch, *, code="consumer_fenced", fail_run_use=False):
    """A Run that answers the REAL `consumer_fenced` transport until `run-use` rebinds it.

    Nothing here is raised by hand: the fake `orca` process is fed to the real seam (`guardian._run_orca` ->
    `orca_cli.run_json`, `resolve_cli`/`subprocess.run` patched), so the exception the Guardian catches is built by
    production code from the captured STDERR bytes. The bytes name the live probe's handles, not `term_producer`.
    """
    g, _tasks, spawned = queue_fixture(workdir, monkeypatch)
    write_rows(g, [{"id": "next", "seat": "sol", "title": "next"}])
    g.state["binding"] = {"handle": "term_producer"}
    bound = {"handle": ""}
    calls: list[tuple[str, str]] = []
    import subprocess

    import orca_cli

    def run(argv, **_kwargs):
        verb = tuple(argv[1:3])
        if verb == ("orchestration", "task-create"):
            calls.append(("task-create", argv[argv.index("--from") + 1]))
            if not bound["handle"]:
                stdout, stderr = LIVE_REFUSALS[code]
                return subprocess.CompletedProcess(argv, 1, stdout, stderr)
            return subprocess.CompletedProcess(argv, 0, '{"ok":true,"result":{"taskId":"task-next"}}', "")
        if verb == ("orchestration", "run-use"):
            calls.append(("run-use", argv[argv.index("--from") + 1]))
            if fail_run_use:
                return subprocess.CompletedProcess(argv, 1, LIVE_RUN_NOT_FOUND_STDOUT, LIVE_RUN_NOT_FOUND_STDERR)
            bound["handle"] = argv[argv.index("--from") + 1]
            return subprocess.CompletedProcess(argv, 0, '{"ok":true,"result":{}}', "")
        return subprocess.CompletedProcess(argv, 0, '{"ok":true,"result":{"tasks":[]}}', "")

    monkeypatch.setattr(orca_cli, "resolve_cli", lambda: "/fake/orca")
    monkeypatch.setattr(orca_cli.subprocess, "run", run)
    g.orca = guardian._run_orca
    return g, calls, spawned, bound


def test_the_captured_refusal_yields_its_code_through_the_real_seam(monkeypatch):
    """the parse reads the shape the CLI actually produces.

    Every code below was measured live (`task-create` on a Run that refuses; nothing was created).
    The seam raises `OrcaCliError("Orca orchestration task-create: " + stderr)`, so this is the exact text in hand.
    """
    import subprocess

    import orca_cli

    def run(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 1, LIVE_CONSUMER_FENCED_STDOUT, LIVE_CONSUMER_FENCED_STDERR)

    monkeypatch.setattr(orca_cli, "resolve_cli", lambda: "/fake/orca")
    monkeypatch.setattr(orca_cli.subprocess, "run", run)
    with pytest.raises(orca_cli.OrcaCliError) as caught:
        guardian._run_orca("orchestration", "task-create", "--run", "run_000000000001",
                           "--from", "term_00000000-0000-4000-8000-00000000000b")
    assert str(caught.value).startswith("Orca orchestration task-create: error: consumer_fenced: ")
    assert guardian._orca_error_code(caught.value) == "consumer_fenced"
    # the same function, on the other measured codes and on a non-refusal, must not guess
    assert guardian._orca_error_code(RuntimeError("Orca orchestration task-create: " + LIVE_RUN_NOT_FOUND_STDERR)) \
        == "run_not_found"
    assert guardian._orca_error_code(RuntimeError(
        "Orca orchestration task-create: error: stable_pane_required: no stable pane\n")) \
        == "stable_pane_required"
    assert guardian._orca_error_code(RuntimeError(
        "Orca orchestration task-create: error: worker_cannot_coordinate_own_run: you work a dispatch\n")) \
        == "worker_cannot_coordinate_own_run"
    assert guardian._orca_error_code(RuntimeError(
        "Orca orchestration task-create: Orca IDE CLI is unavailable\n")) == ""
    # LOW-1 of the critique. An extra colon BEFORE the code and a
    # capitalised `Error:` both measured "", and "" closes the selfbind gate silently — the
    # incident then reads «returned no task id», which is HIGH-1's symptom, not a diagnosis. Same real seam:
    # the exception is built by production code from the captured STDOUT body and a re-spelled STDERR line.
    for spelling in (
            LIVE_CONSUMER_FENCED_STDERR.replace("error:", "error::", 1),
            LIVE_CONSUMER_FENCED_STDERR.replace("error:", "Error:", 1)):

        def run_variant(argv, _stderr=spelling, **_kwargs):
            return subprocess.CompletedProcess(argv, 1, LIVE_CONSUMER_FENCED_STDOUT, _stderr)

        monkeypatch.setattr(orca_cli.subprocess, "run", run_variant)
        with pytest.raises(orca_cli.OrcaCliError) as variant:
            guardian._run_orca("orchestration", "task-create", "--run", "run_000000000001",
                               "--from", "term_00000000-0000-4000-8000-00000000000b")
        assert guardian._orca_error_code(variant.value) == "consumer_fenced", spelling
        # the same bytes handed in directly (the string-only route) must read the same way
        assert guardian._orca_error_code(RuntimeError(str(variant.value))) == "consumer_fenced", spelling


def test_a_consumer_fenced_task_create_rebinds_the_run_and_retries_once(workdir, monkeypatch):
    """after the 12:29Z rotation every `task-create` answered `consumer_fenced`
    and the Guardian logged `task-create returned no task id` eight times while nothing launched between 12:19:34
    and 12:43:33. The cure was one documented command nobody ran. The Guardian now runs it itself, retries ONCE in
    the same tick, and reports the recovery as an action — not as an incident.

    the refusal is no longer hand-raised — `fenced_fixture` feeds the CAPTURED
    exit-1 stdout+stderr through the real seam, so this is the end-to-end count: 2 `task-create`, 1 `run-use`, one
    `queue-selfbind` line and zero incidents."""
    g, calls, spawned, _bound = fenced_fixture(workdir, monkeypatch)
    g._refill_step([], 100)
    assert calls == [("task-create", "term_producer"), ("run-use", "term_producer"),
                     ("task-create", "term_producer")], calls
    assert launched(spawned) == ["next"]
    assert [row["kind"] for row in g.actions] == ["queue-selfbind", "auto-launch"], g.actions
    assert "rebound the Run, launched" in g.actions[0]["detail"]
    assert g.state["incidents"] == [], g.state["incidents"]


def test_a_refusal_that_is_not_consumer_fenced_is_never_rebound_and_names_its_code(workdir, monkeypatch):
    """Only the fence rebinds: a Run that cannot be created for any other reason keeps today's incident — now
    carrying Orca's own code, so the next human reads the cause instead of «returned no task id» — and the queue
    line stays pending with no launch and no rebind."""
    g, calls, spawned, _bound = fenced_fixture(workdir, monkeypatch, code="run_not_found")
    g._refill_step([], 100)
    assert calls == [("task-create", "term_producer")], calls
    assert launched(spawned) == []
    assert [row["kind"] for row in g.actions] == ["incident-queue-task-create-failed"], g.actions
    assert "run_not_found" in g.actions[0]["detail"], g.actions[0]["detail"]
    # one report per 1800 s per line, unchanged: the next tick says nothing new
    g._refill_step([], 200)
    assert [row["kind"] for row in g.actions] == ["incident-queue-task-create-failed"], g.actions


def test_a_failed_rebind_still_reports_the_cause_and_does_not_launch(workdir, monkeypatch):
    """A rebind that Orca itself refuses is not a fix: the tick reports the run-use failure with its own code and
    launches nothing (`every=1800.0` still holds for the follow-up report)."""
    g, calls, spawned, _bound = fenced_fixture(workdir, monkeypatch, fail_run_use=True)
    g._refill_step([], 100)
    assert calls == [("task-create", "term_producer"), ("run-use", "term_producer")], calls
    assert launched(spawned) == []
    assert [row["kind"] for row in g.actions] == ["incident-queue-task-create-failed"], g.actions
    assert "run-use --from term_producer failed" in g.actions[0]["detail"], g.actions[0]["detail"]


def test_launch_hold_file_stops_new_launches_not_heavy_runs(workdir, monkeypatch):
    """`.runtime/launch_hold` refuses every NEW launch even at 0 live; heavy (launch=False) passes."""
    g, tasks, spawned = queue_fixture(workdir, monkeypatch)
    write_rows(g, [{"id": "sol", "seat": "sol", "title": "sol"}])
    monkeypatch.setattr(g, "load_verdict", lambda n: guardian.assess_load(guardian.Limits(max_workers=1), None, n))
    (g.runtime / guardian.LAUNCH_HOLD_FILE).write_text("owner HOLD\n")
    assert g._launch_gate(0).busy
    assert not g._launch_gate(0, launch=False).busy
    g._refill_step([], 100)
    assert launched(spawned) == []
    (g.runtime / guardian.LAUNCH_HOLD_FILE).unlink()
    g._refill_step([], 100 + guardian.REFILL_SECONDS + 1)
    assert launched(spawned) == ["sol"]
