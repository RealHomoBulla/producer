"""A launch called dead that lived is not launched a second time.

A launch can be written to `.runtime/worker-launches.jsonl` as `"ok": false` while the Worker behind it lives, commits
and is accepted. The queue row then went back to `pending`, and a second seat did the same work again. The fixtures are
two such sequences: the queue row, the failed ledger row, the first Worker's `worker_done`, and the commit times.
"""
from __future__ import annotations

import json

import pytest

import guardian
from test_guardian import Seat, harness, load_verdict, make_config, workdir  # noqa: F401 - `workdir` is a fixture

# ------------------------------------------------------------------ the two sequences
ONE = "20260119-051228-demo-max"
TWO = "20260119-052615-demo-flash"

ONE_ROW = {
    "id": ONE, "seat": "demo-max",
    "title": "LANE-ONE: the first job of this pair, with a long title that Orca will cut at eighty characters",
    "brief": ".runtime/briefs/2026-01-19/lane-one.md",
    "product": "work/agents/reports/engineering/2026_01_19_LANE_ONE.md",
}
TWO_ROW = {
    "id": TWO, "seat": "demo-flash",
    "title": "LANE-TWO: the second job of this pair, with a long title that Orca will cut at eighty characters",
    "brief": ".runtime/briefs/2026-01-19/lane-two.md",
    "product": "work/agents/reports/qa/2026_01_19_LANE_TWO.md",
}

# The ledger rows exactly as worker.py wrote them: after the dispatch (a dispatch id, a handle, a typed
# fallback), and with the receipt's own failure. `_launch_ledger` skips both (ok is false).
ONE_FAILED = {
    "at": "2026-01-19T04:17:48+00:00", "task": "task_000000000001", "route": "demo-max",
    "run": "run_000000000001", "handle": "term_00000000-0000-4000-8000-000000000001",
    "title": "VbDSx \u00b7 LANE-ONE: the first job of this pair, with a long ti",
    "trailer": "Co-Authored-By: Example Model <noreply@example.com>", "dispatch": "ctx_000000000001",
    "ok": False, "signal": "", "reason": "agent TUI unavailable after dispatch",
    "enterSent": False, "reinjected": False,
    "fallback": "dispatch+terminal send (agent not recognised by --inject)",
}
TWO_FAILED = {
    "at": "2026-01-19T05:16:08+00:00", "task": "task_000000000002", "route": "demo-flash",
    "run": "run_000000000001", "handle": "term_00000000-0000-4000-8000-000000000002",
    "title": "VbDS \u00b7 LANE-TWO: the second job of this pair, with a long ti",
    "trailer": "Co-Authored-By: Example Model <noreply@example.com>", "dispatch": "ctx_000000000002",
    "ok": False, "signal": "", "reason": "agent TUI unavailable after dispatch",
    "enterSent": False, "reinjected": False,
    "fallback": "dispatch+terminal send (agent not recognised by --inject)",
}

# The first TWO worker's own report of its work, delivered 06:26:37Z — before the duplicate launch at 06:29:03Z.
TWO_DONE = {
    "line": 1, "at": "2026-01-19T06:26:37+00:00", "type": "worker_done",
    "subject": "LANE-TWO landed: 53 passed",
    "message": {
        "from": "term_00000000-0000-4000-8000-000000000002", "type": "worker_done",
        "subject": "LANE-TWO landed: 53 passed",
        "payload": {"taskId": "task_000000000002", "dispatchId": "ctx_000000000002", "outcome": "succeeded"},
    },
}

SECOND_LAUNCH = "2026-01-19T06:20:34+00:00"      # the duplicate of LANE-ONE, ledger ok:true
SECOND_LAUNCH_TWO = "2026-01-19T06:29:03+00:00"  # the duplicate of LANE-TWO
ONE_COMMIT = "2026-01-19T06:09:15+00:00"
TWO_COMMIT = "2026-01-19T06:22:54+00:00"


def when(iso: str) -> float:
    return guardian._epoch(iso)


class CommitAt:
    """git stand-in: a product path carries the commit time a fixture names, everything else is clean."""

    def __init__(self, commits: dict[str, str] | None = None) -> None:
        self.commits = dict(commits or {})

    def __call__(self, project, args):
        if args[:1] == ["rev-parse"]:
            return 0, "true\n", ""
        if args[:1] == ["status"]:
            return 0, "", ""
        if args[:1] == ["log"]:
            stamp = self.commits.get(str(args[-1]))
            return 0, (f"{int(when(stamp))}\n" if stamp else ""), ""
        return 0, "", ""


def false_dead(workdir, monkeypatch, row, failed, *, live=(), done=None, commits=None,
               first_status="completed", status="pending", attempts=1):
    """A queue row exactly as `.runtime/guardian-state.json` held it when the duplicate launch happened."""
    g, _fake, _clock = harness(workdir, make_config(roster=[Seat(row["seat"], "VbDSx", 1)]),
                               git_runner=CommitAt(commits))
    monkeypatch.setattr(guardian.paths, "resolve_run", lambda: "run_000000000001")
    monkeypatch.setattr(g, "load_verdict", load_verdict)          # the real LoadVerdict: an open gate
    monkeypatch.setattr(g, "_report_stale_browsers", lambda now: None)
    created: list[str] = []

    def orca(*args, **kw):
        if args[:2] == ("orchestration", "task-list"):
            tasks = [{"id": failed["task"], "status": first_status, "task_title": row["title"]}]
            tasks += [{"id": task, "status": "ready", "task_title": row["title"]} for task in created]
            return {"result": {"tasks": tasks}}
        if args[:2] == ("orchestration", "task-create"):
            created.append("task-second-" + str(len(created)))
            return {"result": {"task": {"id": created[-1]}}}
        return {"result": {}}
    g.orca = orca

    queue = g.project / guardian.WORKER_QUEUE
    queue.parent.mkdir(parents=True, exist_ok=True)
    queue.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    (g.runtime / "worker-launches.jsonl").write_text(json.dumps(failed, ensure_ascii=False) + "\n",
                                                     encoding="utf-8")
    if done:
        mailbox = g.project / ".runtime" / "mailbox"
        mailbox.mkdir(parents=True, exist_ok=True)
        (mailbox / "actionable.jsonl").write_text(json.dumps(done, ensure_ascii=False) + "\n", encoding="utf-8")
    g.state["queue"][row["id"]] = {"attempts": attempts, "status": status, "task": failed["task"],
                                   "seat": row["seat"], "at": failed["at"], "title": row["title"]}

    spawned: list[tuple[str, str, list[str]]] = []
    monkeypatch.setattr(g, "_spawn",
                        lambda argv, tag, now, line="": spawned.append((tag, line, list(argv))) or True)
    return g, spawned, created


def launches(spawned) -> list[str]:
    return [line for tag, line, _argv in spawned if tag == "launch"]


def reload_row(g, row) -> dict:
    return g.state["queue"][row["id"]]


def tick(g, spawned, now_iso: str, live=()):
    """The pair `_maintenance_step` runs, in order: reconcile, then refill — one Guardian pass."""
    others = [{"handle": handle, "connected": True} for handle in live]
    g._reconcile_queue(others, when(now_iso))
    g._refill_step(others, when(now_iso))
    return others


# ------------------------------------------------------------------ guard (b): the work is already proved
def test_review_k_fixes_is_closed_by_its_own_product_commit(workdir, monkeypatch):
    """the first Worker committed the product at 06:09:15Z; the duplicate went out at 06:20:34Z."""
    g, spawned, created = false_dead(workdir, monkeypatch, ONE_ROW, ONE_FAILED,
                                     commits={ONE_ROW["product"]: ONE_COMMIT})
    tick(g, spawned, SECOND_LAUNCH)
    rec = reload_row(g, ONE_ROW)
    assert rec["status"] == "closed", rec
    assert "committed" in str(rec.get("lastFailure") or ""), rec
    assert launches(spawned) == [], spawned
    assert created == [], created
    assert any(a["kind"] == "launch-closed-by-first" for a in g.actions), g.actions


def test_speak_bench_fixture_closes_on_its_first_workers_done(workdir, monkeypatch):
    """the first Worker's worker_done arrived 06:26:37Z; the duplicate went out at 06:29:03Z."""
    g, spawned, created = false_dead(workdir, monkeypatch, TWO_ROW, TWO_FAILED, done=TWO_DONE)
    tick(g, spawned, SECOND_LAUNCH_TWO)
    rec = reload_row(g, TWO_ROW)
    assert rec["status"] == "closed", rec
    assert "task_000000000002" in str(rec.get("lastFailure") or ""), rec
    assert launches(spawned) == [], spawned
    assert created == [], created


# ------------------------------------------------------------------ guard (a): the first tab is alive
def test_a_live_first_tab_is_adopted_and_never_launched_twice(workdir, monkeypatch):
    """The pass right after the failed launch: the tab it named is still open, so it IS this row's Worker."""
    g, spawned, created = false_dead(workdir, monkeypatch, ONE_ROW, ONE_FAILED,
                                     first_status="dispatched", status="launching", attempts=0)
    live = (ONE_FAILED["handle"],)
    tick(g, spawned, "2026-01-19T04:18:48+00:00", live=live)
    rec = reload_row(g, ONE_ROW)
    assert (rec["status"], rec["handle"]) == ("launched", ONE_FAILED["handle"]), rec
    assert int(rec.get("attempts") or 0) == 0, rec
    assert launches(spawned) == [], spawned
    # it stays adopted while the tab lives, and closes when the tab leaves — never a second launch
    tick(g, spawned, SECOND_LAUNCH, live=live)
    assert reload_row(g, ONE_ROW)["status"] == "launched", reload_row(g, ONE_ROW)
    tick(g, spawned, SECOND_LAUNCH)
    assert reload_row(g, ONE_ROW)["status"] == "closed", reload_row(g, ONE_ROW)
    assert launches(spawned) == [], spawned
    assert created == [], created


# ------------------------------------------------------------------ a launch that really died is launched again
def test_a_really_dead_tab_is_launched_again(workdir, monkeypatch):
    """No tab of that handle, no worker_done, no commit of the product: this launch died, so retry it."""
    g, spawned, created = false_dead(workdir, monkeypatch, ONE_ROW, ONE_FAILED)
    tick(g, spawned, SECOND_LAUNCH)
    rec = reload_row(g, ONE_ROW)
    assert launches(spawned) == [ONE], spawned
    assert created == ["task-second-0"], created
    assert rec["status"] == "launching" and rec["task"] == "task-second-0", rec


def test_a_product_file_older_than_the_launch_does_not_close_the_row(workdir, monkeypatch):
    """A commit of the product BEFORE the launch is the previous lane's work, not this Worker's."""
    g, spawned, created = false_dead(workdir, monkeypatch, ONE_ROW, ONE_FAILED,
                                     commits={ONE_ROW["product"]: "2026-01-19T03:00:00+00:00"})
    tick(g, spawned, SECOND_LAUNCH)
    assert launches(spawned) == [ONE], spawned
    assert reload_row(g, ONE_ROW)["status"] == "launching", reload_row(g, ONE_ROW)


def test_a_launch_that_died_before_its_dispatch_is_not_adopted(workdir, monkeypatch):
    """A tab whose TUI never took a brief is an orphan, not this row's Worker: the row is launched again."""
    failed = dict(ONE_FAILED, dispatch="", dispatched=False, fallback="",
                  reason="agent TUI unavailable before dispatch")
    g, spawned, created = false_dead(workdir, monkeypatch, ONE_ROW, failed, status="launching",
                                     attempts=0)
    tick(g, spawned, "2026-01-19T04:18:48+00:00", live=(ONE_FAILED["handle"],))
    rec = reload_row(g, ONE_ROW)
    assert rec.get("handle") != ONE_FAILED["handle"], rec        # the orphan is never adopted
    assert launches(spawned) == [ONE] and created == ["task-second-0"], (spawned, created)
    assert rec["status"] == "launching" and rec["task"] == "task-second-0", rec


def test_the_failed_launch_row_is_read_with_its_handle(workdir, monkeypatch):
    """`_launch_failures` must hand the whole failed row over: the reason alone loses the handle and the time."""
    g, _spawned, _created = false_dead(workdir, monkeypatch, ONE_ROW, ONE_FAILED)
    failures = g._launch_failures()
    row = failures[ONE_FAILED["task"]]
    assert isinstance(row, dict), row
    assert row["handle"] == ONE_FAILED["handle"] and row["reason"] == ONE_FAILED["reason"], row


# ------------------------------------------------------------------ the ledger says a dispatch happened
def test_worker_marks_a_launch_that_failed_after_its_dispatch(workdir):
    """The Guardian cannot adopt a tab for a brief nobody typed: worker.py says which failure this was."""
    import test_worker
    import worker

    bench, fake, _clock, _git = test_worker.make(workdir)
    fake.dispatch_mode = "never-arrives"
    fake.ignore_text = True                  # nothing reaches the tab: the receipt never proves itself
    fake.task("task_1")
    code, result = worker.launch(bench, "task_1", "sonnet", run=test_worker.RUN)
    assert code == worker.EXIT_FAILED and not result["ok"], result
    ledger = json.loads((bench.guardian.runtime / worker.LEDGER).read_text(encoding="utf-8").splitlines()[-1])
    assert ledger["ok"] is False and ledger["dispatched"] is True, ledger
    assert ledger["handle"] == result["handle"] and ledger["task"] == "task_1", ledger


def test_worker_marks_a_failed_dispatch_as_not_dispatched(workdir):
    import test_worker
    import worker

    bench, fake, _clock, _git = test_worker.make(workdir)
    fake.dispatch_error = "capability missing"
    fake.task("task_1")
    code, result = worker.launch(bench, "task_1", "sonnet", run=test_worker.RUN)
    assert code == worker.EXIT_FAILED and not result["ok"], result
    ledger = json.loads((bench.guardian.runtime / worker.LEDGER).read_text(encoding="utf-8").splitlines()[-1])
    assert ledger["ok"] is False and not ledger.get("dispatched"), ledger
