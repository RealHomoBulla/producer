"""worker.py: launch with proof of receipt, load backoff, close only settled Workers, reap. Against a fake Orca."""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import drain_mailbox  # noqa: E402
import guardian  # noqa: E402
import worker  # noqa: E402
from guardian import Limits, Machine, Seat  # noqa: E402
from test_guardian import FakeOrca, NL, _closes, _creates, _flag, harness, make_config  # noqa: E402

RUN = "run_test"
BUSY = "\u2736 Working\u2026 (esc to interrupt)"
PASTE = "[Pasted Content 900 chars]"
# An idle launch tab: our dispatch preamble on screen, an empty prompt, nothing running (reap --idle must keep it).
IDLE_LAUNCH = "=== TASK ===" + NL + "Read the brief your Task spec names COMPLETELY first and execute it exactly." + NL + "\u276f "


class WorkerOrca(FakeOrca):
    """FakeOrca plus the two orchestration calls worker.py makes.

    ``dispatch_mode`` is what `dispatch --inject` leaves in the new tab:
      works          the brief was submitted and the Worker is busy
      paste-stalls   the paste sits in the composer (inject's own Enter was lost); OUR Enter submits it
      never-arrives  nothing at all reaches the tab; a short typed re-injection does
    """

    def __init__(self) -> None:
        super().__init__()
        self.tasks: list[dict] = []
        self.supervised_workers: list[dict] = []
        self.dispatch_mode = "works"
        self.ignore_text = False        # a tab that swallows typed text too
        self.dispatch_error = ""
        # Orca returns worker-list newest-first in pages (max 100 in production). A small page here makes the
        # pagination visible without building 100+ rows; existing tests fit in one page and see no cursor.
        self.worker_page = 1000

    def task(self, task_id: str, status: str = "pending", assignee: str = "", created_by: str = "term_boss",
             title: str = "T") -> dict:
        row = {"id": task_id, "status": status, "assignee_handle": assignee,
               "created_by_terminal_handle": created_by, "task_title": title}
        self.tasks.append(row)
        return row

    def __call__(self, *args, timeout=45, allow_error=False):
        if args[:2] == ("orchestration", "task-list"):
            self.calls.append(list(args))
            return {"ok": True, "result": {"runId": RUN, "tasks": [dict(t) for t in self.tasks]}}
        if args[:2] == ("orchestration", "worker-list"):
            self.calls.append(list(args))
            offset = int(_flag(args, "--cursor") or 0)
            batch = self.supervised_workers[offset:offset + self.worker_page]
            page = {"limit": self.worker_page, "total": len(self.supervised_workers),
                    "hasMore": offset + self.worker_page < len(self.supervised_workers)}
            if page["hasMore"]:
                page["nextCursor"] = str(offset + self.worker_page)
            return {"ok": True, "result": {"workers": [dict(w) for w in batch], "page": page}}
        if args[:2] == ("orchestration", "dispatch"):
            self.calls.append(list(args))
            if self.dispatch_error:
                raise guardian.orca_cli.OrcaCliError(self.dispatch_error)
            handle = _flag(args, "--to")
            if self.dispatch_mode == "works":
                self.screens[handle] = "banner" + NL + BUSY
            elif self.dispatch_mode == "paste-stalls":
                self.drafts[handle] = PASTE
            for t in self.tasks:
                if t["id"] == _flag(args, "--task"):
                    t["status"], t["assignee_handle"] = "dispatched", handle
            return {"ok": True, "result": {}}
        if args[:2] == ("terminal", "send"):
            handle = _flag(args, "--terminal")
            if "--text" in args and self.ignore_text:
                self.calls.append(list(args))
                return {"ok": True, "result": {}}
            had = self.drafts.get(handle, "")
            out = super().__call__(*args, timeout=timeout, allow_error=allow_error)
            if "--enter" in args and had and not self.swallow_enter:
                self.screens[handle] = self.screens.get(handle, "") + NL + BUSY
            return out
        return super().__call__(*args, timeout=timeout, allow_error=allow_error)


@pytest.fixture
def workdir():
    with tempfile.TemporaryDirectory() as directory:
        yield Path(directory)


class GitStub:
    def __init__(self) -> None:
        self.committed: dict[str, str] = {}   # path -> sha
        self.dirty: set[str] = set()

    def __call__(self, project, args):
        path = args[-1]
        if args[0] == "log":
            return 0, (self.committed.get(path, "") + NL if path in self.committed else ""), ""
        if args[0] == "status":
            return 0, (f" M {path}" + NL if path in self.dirty else ""), ""
        return 0, "", ""


def make(workdir, *, limits=None, machine=None, seats=None, **over):
    config = make_config(
        roster=seats if seats is not None else [Seat("sonnet", "Sonnet", 1, "claude --model sonnet")],
        limits=limits or Limits(), **over)
    fake = WorkerOrca()
    git = GitStub()
    extra = dict(orca=fake, git_runner=git)
    if machine:
        extra["machine"] = machine
    g, _unused, clock = harness(workdir, config, **extra)
    bench = worker.Bench(guardian=g, own_handle="term_me", transcript_dirs=[workdir / "claude-projects"],
                         supervisor=workdir / "producer-supervisor.json", wall=lambda: 0.0)
    bench.actionable = workdir / "actionable.jsonl"   # this test's own mailbox, never the live one
    bench.heavy_dir = workdir / "heavy-slots"          # this test's own heavy slots, never the machine's
    return bench, fake, clock, git


def create_calls(fake):
    return _creates(fake)


def deliver(bench, task_id, outcome="succeeded", *, handle="term_x"):
    """Put a worker_done in the mailbox exactly as the drainer does (drain_mailbox.append_actionable)."""
    message = {"id": f"msg_{uuid.uuid4().hex}", "type": "worker_done", "from": handle,
               "subject": f"{task_id} done", "body": "done",
               "payload": {"taskId": task_id, "dispatchId": "ctx_test", "outcome": outcome}}
    drain_mailbox.append_actionable(bench.actionable, None, [message], run=RUN)


def seed_idle_seen(workdir, handles, monkeypatch):
    """The reap --idle settle rule: a tab must have looked idle on an earlier sweep. Seed that as long ago.

    The seen state is the Guardian runtime's reap-idle.json. HEAD read a module global (IDLE_STATE) instead, so that
    name is pointed at the same file as well; the code under test reads the runtime folder and never the global."""
    seen = workdir / "reap-idle.json"
    seen.write_text(json.dumps({h: 0.0 for h in handles}), encoding="utf-8")
    monkeypatch.setattr(worker, "IDLE_STATE", seen, raising=False)


# ------------------------------------------------------------------ launch: receipt
def test_launch_proves_receipt_when_the_worker_is_busy(workdir):
    bench, fake, _clock, _git = make(workdir)
    fake.task("task_1", title="Build the thing")
    code, result = worker.launch(bench, "task_1", "sonnet", run=RUN)
    assert code == 0 and result["ok"] and result["signal"] == "busy"
    created = create_calls(fake)[0]
    assert _flag(created, "--command").endswith("claude --model sonnet"), \
        "the seat's own command is kept verbatim (the TMPDIR/CLAUDE_CODE_TMPDIR prefix is asserted in test_tmp_off_ramdisk.py)"
    assert _flag(created, "--title").startswith("Sonnet") and "Build the thing" in _flag(created, "--title")
    dispatch = [c for c in fake.calls if c[:2] == ["orchestration", "dispatch"]][0]
    assert "--inject" in dispatch and _flag(dispatch, "--task") == "task_1" and _flag(dispatch, "--run") == RUN
    assert not result["enterSent"] and not result["reinjected"]
    ledger = (bench.guardian.runtime / worker.LEDGER).read_text(encoding="utf-8").splitlines()
    assert json.loads(ledger[0])["ok"] is True


def test_launch_renices_the_worker_tab_so_8080_stays_quick(workdir):
    bench, fake, _clock, _git = make(workdir)
    fake.task("task_1", title="Build the thing")
    code, _result = worker.launch(bench, "task_1", "sonnet", run=RUN)
    assert code == 0
    command = _flag(create_calls(fake)[0], "--command")
    assert command.startswith(worker.NICE_PREFIX), command
    assert command.endswith("claude --model sonnet")


def test_the_nice_prefix_renices_the_shell_that_runs_the_seat_command():
    """The prefix is plain POSIX and works in front of a compound seat line (`set -a; . keys; set +a; cd x && cli`)."""
    if os.name == "nt":
        pytest.skip("POSIX shell only")
    assert worker.nice_prefix("x", windows=True) == "x", "a PowerShell tab gets no POSIX prefix"
    assert worker.nice_prefix(worker.nice_prefix("x")) == worker.nice_prefix("x"), "never doubled"
    line = worker.nice_prefix('set -a; true; set +a; cd / && ps -o ni= -p $$')
    out = subprocess.run(["bash", "-c", line], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0 and out.stdout.strip() == str(worker.WORKER_NICE), (out.stdout, out.stderr)


def test_the_run_full_record_supplies_the_coordinator_handle(workdir):
    bench, fake, _clock, _git = make(workdir)
    asked: list[list[str]] = []

    def run_show(args, timeout=45, allow_error=False):
        asked.append(list(args))
        if "--full" not in args:
            return {"ok": True, "result": {"runId": RUN, "objective": "x", "removedWork": {}}}
        return {"ok": True, "result": {"run": {"id": RUN, "coordinator_handle": "term_coord"}}}

    orig = fake.__call__

    def call(*args, timeout=45, allow_error=False):
        if args[:2] == ("orchestration", "run-show"):
            return run_show(list(args), timeout=timeout, allow_error=allow_error)
        return orig(*args, timeout=timeout, allow_error=allow_error)

    bench.orca = call
    fake.task("task_1", title="Build the thing")
    code, result = worker.launch(bench, "task_1", "sonnet", run=RUN)
    assert code == 0 and result["ok"]
    assert asked and "--full" in asked[0], "the full record is the only place coordinator_handle lives"
    dispatch = [c for c in fake.calls if c[:2] == ["orchestration", "dispatch"]][0]
    assert _flag(dispatch, "--from") == "term_coord", "the dispatch must come from the Run's coordinator"


def test_a_missing_coordinator_handle_falls_back_to_the_producer(workdir):
    bench, fake, _clock, _git = make(workdir)
    bench.supervisor.write_text(json.dumps({"activeHandle": "term_me"}), encoding="utf-8")

    def run_show(args, timeout=45, allow_error=False):
        return {"ok": True, "result": {"run": {"id": RUN}}}

    orig = fake.__call__

    def call(*args, timeout=45, allow_error=False):
        if args[:2] == ("orchestration", "run-show"):
            return run_show(list(args))
        return orig(*args, timeout=timeout, allow_error=allow_error)

    bench.orca = call
    assert worker._coordinator_handle(bench, RUN) == "term_me"
    fake.task("task_1", title="Build the thing")
    assert worker.launch(bench, "task_1", "sonnet", run=RUN)[0] == 0
    dispatch = [c for c in fake.calls if c[:2] == ["orchestration", "dispatch"]][0]
    assert _flag(dispatch, "--from") == "term_me"


def test_stalled_paste_is_resubmitted_once_and_then_proved(workdir):
    bench, fake, _clock, _git = make(workdir)
    fake.dispatch_mode = "paste-stalls"
    fake.task("task_1")
    code, result = worker.launch(bench, "task_1", "sonnet", run=RUN)
    assert code == 0 and result["ok"] and result["enterSent"] and not result["reinjected"]
    enters = [c for c in fake.calls if c[:2] == ["terminal", "send"] and "--enter" in c and "--text" not in c]
    assert len(enters) == 1, "exactly one Enter for a stalled paste"


def test_a_paste_that_never_arrived_gets_one_short_reinjection(workdir):
    bench, fake, _clock, _git = make(workdir)
    fake.dispatch_mode = "never-arrives"
    fake.task("task_1")
    code, result = worker.launch(bench, "task_1", "sonnet", run=RUN)
    assert code == 0 and result["reinjected"] and not result["enterSent"]
    typed = [_flag(c, "--text") for c in fake.calls if c[:2] == ["terminal", "send"] and "--text" in c]
    assert worker.reinject_text("task_1") in typed
    assert len([t for t in typed if "Orca task is task_1" in t]) == 1, "one reinjection, not a loop"


def test_launch_fails_with_the_reason_when_the_paste_stays_in_the_composer(workdir):
    bench, fake, _clock, _git = make(workdir)
    fake.dispatch_mode = "paste-stalls"
    fake.swallow_enter = True       # the Enter never submits
    fake.task("task_1")
    code, result = worker.launch(bench, "task_1", "sonnet", run=RUN)
    assert code == worker.EXIT_FAILED and not result["ok"]
    assert "still in the composer after Enter" in result["reason"]
    assert result["enterSent"] and not _closes(fake), "a failed launch leaves the tab open for inspection"


def test_launch_fails_when_there_is_no_sign_of_work(workdir):
    bench, fake, _clock, _git = make(workdir)
    fake.dispatch_mode = "never-arrives"
    fake.ignore_text = True
    fake.task("task_1")
    code, result = worker.launch(bench, "task_1", "sonnet", run=RUN)
    assert code == worker.EXIT_FAILED and "no sign of work" in result["reason"] and result["reinjected"]
    row = json.loads((bench.guardian.runtime / worker.LEDGER).read_text(encoding="utf-8").splitlines()[-1])
    assert row["ok"] is False and row["handle"] == result["handle"]


def test_a_fresh_transcript_that_names_the_task_is_proof(workdir):
    bench, fake, _clock, _git = make(workdir)
    fake.dispatch_mode = "never-arrives"
    transcripts = workdir / "claude-projects" / "proj"
    transcripts.mkdir(parents=True)
    (transcripts / "session.jsonl").write_text('{"text": "Your task ID is: task_1"}', encoding="utf-8")
    fake.task("task_1")
    code, result = worker.launch(bench, "task_1", "sonnet", run=RUN)
    assert code == 0 and result["signal"] == "transcript"


def test_a_changed_product_file_is_proof(workdir):
    bench, fake, _clock, _git = make(workdir)
    fake.dispatch_mode = "never-arrives"
    product = bench.guardian.project / "report.md"
    product.write_text("old", encoding="utf-8")
    fake.task("task_1")
    orig_dispatch = fake.__call__

    def touching(*args, **kw):
        out = orig_dispatch(*args, **kw)
        if args[:2] == ("orchestration", "dispatch"):
            import os
            os.utime(product, (product.stat().st_mtime + 50, product.stat().st_mtime + 50))
        return out

    bench.guardian.orca = touching
    code, result = worker.launch(bench, "task_1", "sonnet", run=RUN, product="report.md")
    assert code == 0 and result["signal"] == "product"


def test_dispatch_failure_is_reported_with_the_tab_handle(workdir):
    bench, fake, _clock, _git = make(workdir)
    fake.dispatch_error = "capability missing"
    fake.task("task_1")
    code, result = worker.launch(bench, "task_1", "sonnet", run=RUN)
    assert code == worker.EXIT_FAILED and "dispatch --inject failed" in result["reason"] and result["handle"]
    # the empty tab is closed, not left holding the seat.
    assert result.get("closed") is True
    assert any(c[:2] == ["terminal", "close"] and result["handle"] in c for c in fake.calls)


@pytest.mark.parametrize("exit_when", ["create", "inject-error", "inject-success"])
def test_shell_never_receives_worker_input_or_counts_as_receipt(workdir, exit_when):
    bench, fake, _clock, _git = make(workdir)
    fake.task("task_1")
    call = fake.__call__

    def cli_exits(*args, **kwargs):
        event = args[:2]
        if event == ("terminal", "wait") and exit_when == "create":
            raise guardian.orca_cli.OrcaCliError("timeout")
        result = call(*args, **kwargs)
        injecting = event == ("orchestration", "dispatch") and "--inject" in args
        startup_exit = event == ("terminal", "create") and exit_when == "create"
        if startup_exit or (injecting and exit_when != "create"):
            row = fake.terminals[-1]
            row.pop("agentIdentity")
            row["title"] = "owner@host:~/project"
            fake.screens[row["handle"]] = "Error: No space left on device\nowner@host:~/project$"
        if injecting and exit_when == "inject-error":
            raise guardian.orca_cli.OrcaCliError("no_agent_detected")
        return result

    bench.orca = bench.guardian.orca = cli_exits
    code, result = worker.launch(bench, "task_1", "sonnet", run=RUN)
    assert code == worker.EXIT_FAILED and not result["ok"]
    assert not any(c[:2] == ["terminal", "send"] for c in fake.calls)
    dispatches = [c for c in fake.calls if c[:2] == ["orchestration", "dispatch"]]
    assert len(dispatches) == (0 if exit_when == "create" else 1)


# ------------------------------------------------------------------ launch: refusals
def test_unknown_route_task_and_settled_task_are_refused_before_any_tab_opens(workdir):
    bench, fake, _clock, _git = make(workdir)
    fake.task("task_1")
    fake.task("task_done", status="completed")
    for call, text in (
        (lambda: worker.launch(bench, "task_1", "nope", run=RUN), "unknown route"),
        (lambda: worker.launch(bench, "task_missing", "sonnet", run=RUN), "not in Run"),
        (lambda: worker.launch(bench, "task_done", "sonnet", run=RUN), "already completed"),
    ):
        with pytest.raises(worker.Refused, match=text):
            call()
    assert create_calls(fake) == []


def test_a_task_that_already_has_a_live_tab_is_not_launched_twice(workdir):
    bench, fake, _clock, _git = make(workdir)
    live = fake.add("Sonnet · T", screen=BUSY)
    fake.task("task_1", status="dispatched", assignee=live)
    with pytest.raises(worker.Refused, match="already has a live Worker"):
        worker.launch(bench, "task_1", "sonnet", run=RUN)
    assert create_calls(fake) == []


def test_load_above_the_limit_launches_nothing(workdir):
    bench, fake, _clock, _git = make(workdir, limits=Limits(min_free_ram_gb=2.0), machine=lambda: Machine(1.0, 10.0))
    fake.task("task_1")
    with pytest.raises(worker.Refused) as refused:
        worker.launch(bench, "task_1", "sonnet", run=RUN)
    assert "Machine busy (free RAM 1 GB < 2 GB) \u2014 close finished tabs, do not open new." in str(refused.value)
    assert create_calls(fake) == [] and not [c for c in fake.calls if c[:2] == ["orchestration", "dispatch"]]


def test_worker_cap_counts_only_unprotected_agent_tabs(workdir):
    bench, fake, _clock, _git = make(workdir, limits=Limits(max_workers=2))
    fake.add("Producer Claude Opus", screen=BUSY)
    fake.add("Blitz #2", screen=BUSY)
    fake.add("DS worker 1", screen=BUSY)
    fake.task("task_1")
    code, _result = worker.launch(bench, "task_1", "sonnet", run=RUN)   # 1 worker + 2 protected < cap 2: allowed
    assert code == 0
    fake.task("task_2")
    with pytest.raises(worker.Refused, match=r"workers 2/2"):          # DS worker + the one just launched
        worker.launch(bench, "task_2", "sonnet", run=RUN)


def test_settled_supervised_workers_are_mapped_but_tabs_still_count_and_user_owned_stays_open(workdir):
    bench, fake, _clock, _git = make(workdir, limits=Limits(max_workers=2))
    finished = fake.add("DeepSeek finished", screen="idle")
    other = fake.add("Claude session", screen=BUSY)
    fake.task("task_old", status="failed")
    fake.supervised_workers.append({
        "taskId": "task_old", "workerState": "failed", "agentTerminalHandle": finished,
        "resource": {"ownershipState": "user_owned"},
    })

    tasks = worker.run_tasks(bench, RUN)
    assert tasks[0].assignee == finished and tasks[0].user_owned
    assert [r["handle"] for r in worker.worker_rows(bench, fake.terminals, tasks)] == [finished, other]
    row = {r["handle"]: r for r in worker.reap(bench, run=RUN)}[finished]
    assert row["action"] == "keep" and "user-owned" in row["why"]
    assert not _closes(fake)


def test_cli_load_reports_busy_with_exit_3(workdir, capsys):
    bench, fake, _clock, _git = make(workdir, limits=Limits(max_load=50.0), machine=lambda: Machine(9.0, 91.0))
    assert worker.main(["load"], bench=bench) == worker.EXIT_REFUSED
    out = capsys.readouterr().out
    assert "BUSY" in out and "CPU 91% > 50%" in out
    bench2, _fake2, _c, _g = make(workdir, limits=Limits(max_load=50.0), machine=lambda: Machine(9.0, 10.0))
    assert worker.main(["load"], bench=bench2) == 0


# ------------------------------------------------------------------ close / reap
def test_close_refuses_the_producer_blitz_own_tab_and_a_coordinator(workdir):
    bench, fake, _clock, _git = make(workdir)
    producer = fake.add("Producer Claude Opus", screen="idle")
    blitz = fake.add("Blitz #4", screen="idle")
    own = fake.add("Anything", screen="idle", handle="term_me")
    boss = fake.add("Planner", screen="idle", handle="term_boss")
    bound = fake.add("Renamed by the owner", screen="idle")
    bench.guardian.state["binding"] = {"handle": bound}
    supervised = fake.add("Elsewhere", screen="idle")
    bench.supervisor.write_text(json.dumps({"activeHandle": supervised}), encoding="utf-8")
    for handle in (producer, blitz, own, boss, bound, supervised):
        fake.task(f"t_{handle}", status="completed", assignee=handle)   # even with a completed task
    for handle in (producer, blitz, own, boss, bound, supervised):
        with pytest.raises(worker.Refused, match="never closed"):
            worker.close(bench, handle, run=RUN)
    assert _closes(fake) == []


def test_close_refuses_unsettled_unregistered_and_foreign_tabs(workdir):
    bench, fake, _clock, _git = make(workdir)
    working = fake.add("Sonnet 1", screen=BUSY)
    fake.task("t_work", status="dispatched", assignee=working)
    nameless = fake.add("DS 1", screen="idle")
    foreign = fake.add("Other project", screen="idle", worktree="C:/elsewhere")
    with pytest.raises(worker.Refused, match="is dispatched"):
        worker.close(bench, working, run=RUN)
    with pytest.raises(worker.Refused, match="no Orca task is assigned"):
        worker.close(bench, nameless, run=RUN)
    with pytest.raises(worker.Refused, match="not a tab of this project"):
        worker.close(bench, foreign, run=RUN)
    assert _closes(fake) == []


def test_close_closes_the_whole_tab_of_a_settled_worker(workdir):
    bench, fake, _clock, _git = make(workdir)
    done = fake.add("Sonnet 1", screen="idle")
    fake.task("t_done", status="completed", assignee=done)
    deliver(bench, "t_done")
    why = worker.close(bench, done, run=RUN)
    assert "t_done is completed" in why
    closed = _closes(fake)
    assert len(closed) == 1 and "--tab" in closed[0] and _flag(closed[0], "--terminal") == done


def test_a_failed_task_is_kept_for_the_owner_never_closed(workdir):
    bench, fake, _clock, _git = make(workdir)
    dead = fake.add("DS 1", screen="idle")
    fake.task("t_dead", status="failed", assignee=dead)
    deliver(bench, "t_dead", outcome="failed")          # even with its worker_done delivered
    with pytest.raises(worker.Refused, match=r"kept for the owner: task t_dead is failed"):
        worker.close(bench, dead, run=RUN)
    row = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}[dead]
    assert row["action"] == "keep" and row["why"] == "kept for the owner: task t_dead is failed"
    assert _closes(fake) == []


# Rule 2: a cancelled (or canceled) task is kept for the owner, whatever its mailbox row says.
def test_a_cancelled_task_is_kept_for_the_owner(workdir):
    bench, fake, _clock, _git = make(workdir)
    tabs = {}
    for status in ("cancelled", "canceled"):
        tabs[status] = fake.add(f"DS {status}", screen="idle")
        fake.task(f"t_{status}", status=status, assignee=tabs[status])
        deliver(bench, f"t_{status}")
    rows = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}
    for status, handle in tabs.items():
        assert rows[handle]["action"] == "keep"
        assert rows[handle]["why"] == f"kept for the owner: task t_{status} is {status}"
    assert _closes(fake) == []


# Rule 3: a completed task whose worker_done never reached the mailbox is kept (a row for ANOTHER task does not count).
def test_a_completed_task_whose_worker_done_was_never_delivered_is_kept(workdir):
    bench, fake, _clock, _git = make(workdir)
    quiet = fake.add("Sonnet 1", screen="idle")
    fake.task("t_quiet", status="completed", assignee=quiet)
    deliver(bench, "t_someone_else")
    row = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}[quiet]
    assert row["action"] == "keep"
    assert row["why"] == "kept for the owner: task t_quiet is completed but its worker_done was never delivered"
    assert _closes(fake) == []


# Rule 4: a delivered worker_done whose outcome is not succeeded keeps the tab, even though the task is completed.
def test_a_completed_task_whose_delivered_worker_done_failed_is_kept(workdir):
    bench, fake, _clock, _git = make(workdir)
    report = fake.add("Sonnet 2", screen="idle")
    fake.task("t_report", status="completed", assignee=report)
    deliver(bench, "t_report", outcome="failed")
    row = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}[report]
    assert row["action"] == "keep"
    assert row["why"] == "kept for the owner: task t_report is completed but its worker_done outcome is failed"
    assert _closes(fake) == []


# Rule 5: completed + a delivered succeeded worker_done closes the tab, and the reason says the delivery is the proof.
def test_a_completed_task_with_a_delivered_succeeded_worker_done_is_closed(workdir):
    bench, fake, _clock, _git = make(workdir)
    done = fake.add("Sonnet 3", screen="idle")
    fake.task("t_ok", status="completed", assignee=done)
    deliver(bench, "t_ok")
    row = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}[done]
    assert row["action"] == "close" and row["closed"] is True
    assert row["why"] == ("task t_ok is completed; worker_done delivered (outcome succeeded); "
                            "the exact tab is idle and has no draft")
    assert [_flag(c, "--terminal") for c in _closes(fake)] == [done]


# Rule 6: when a task has several worker_done rows, the LATEST one decides (a retry that succeeded closes the tab).
def test_the_latest_delivered_worker_done_decides_the_outcome(workdir):
    bench, fake, _clock, _git = make(workdir)
    retried = fake.add("Sonnet 4", screen="idle")
    fake.task("t_retry", status="completed", assignee=retried)
    deliver(bench, "t_retry", outcome="failed")
    deliver(bench, "t_retry", outcome="succeeded")
    row = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}[retried]
    assert row["action"] == "close" and row["closed"] is True
    assert row["why"] == ("task t_retry is completed; worker_done delivered (outcome succeeded); "
                            "the exact tab is idle and has no draft")
    assert [_flag(c, "--terminal") for c in _closes(fake)] == [retried]
    # the other way round: a later failed worker_done keeps a tab that once reported success
    regressed = fake.add("Sonnet 5", screen="idle")
    fake.task("t_regressed", status="completed", assignee=regressed)
    deliver(bench, "t_regressed", outcome="succeeded")
    deliver(bench, "t_regressed", outcome="failed")
    row = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}[regressed]
    assert row["action"] == "keep"
    assert row["why"] == "kept for the owner: task t_regressed is completed but its worker_done outcome is failed"
    assert [_flag(c, "--terminal") for c in _closes(fake)] == [retried], "the kept tab is never closed"


# Rule 7: an idle launch tab (preamble on screen, no task, not working) is KEPT, never closed, by the Guardian's own call.


# Rule 8: a kept idle tab is not a busy seat (not in worker_rows, not in the Guardian's _others, the seat reads empty)
# until its screen works again; then it counts again.
def test_a_kept_idle_tab_is_not_a_busy_seat_until_its_screen_works(workdir, monkeypatch):
    bench, fake, _clock, _git = make(workdir)
    idle = fake.add("Sonnet · launch", screen=IDLE_LAUNCH)
    seed_idle_seen(workdir, [idle], monkeypatch)
    worker.reap(bench, run=RUN, apply=True, idle=True)
    tasks = worker.run_tasks(bench, RUN)
    rows = worker.inventory(bench)
    assert idle not in {r["handle"] for r in worker.worker_rows(bench, rows, tasks)}
    others = bench.guardian._others(rows, None)
    assert idle not in {r["handle"] for r in others}
    seats = {seat.name: live for seat, live in bench.guardian._seat_status(others)}
    assert seats["sonnet"] == 0, "the seat reads empty, so a refill may launch into it"
    fake.screens[idle] = BUSY                             # the owner (or a dispatch) makes it work
    rows = worker.inventory(bench)
    assert idle in {r["handle"] for r in worker.worker_rows(bench, rows, tasks)}
    assert idle in {r["handle"] for r in bench.guardian._others(rows, None)}


def test_close_by_committed_product_for_a_worker_without_capability(workdir):
    bench, fake, _clock, git = make(workdir)
    tab = fake.add("Free seat", screen="idle")
    fake.task("t_free", status="dispatched", assignee=tab)
    with pytest.raises(worker.Refused, match="no commit touches it|is dispatched"):
        worker.close(bench, tab, run=RUN, product="work/agents/reports/x.md")
    git.committed["work/agents/reports/x.md"] = "abc1234"
    git.dirty.add("work/agents/reports/x.md")
    with pytest.raises(worker.Refused, match="uncommitted"):
        worker.close(bench, tab, run=RUN, product="work/agents/reports/x.md")
    git.dirty.clear()
    fake.screens[tab] = BUSY
    with pytest.raises(worker.Refused, match="still working"):
        worker.close(bench, tab, run=RUN, product="work/agents/reports/x.md")
    fake.screens[tab] = "idle"
    assert "abc1234" in worker.close(bench, tab, run=RUN, product="work/agents/reports/x.md")


def test_reap_is_dry_by_default_and_apply_closes_only_settled_unprotected_tabs(workdir):
    bench, fake, _clock, _git = make(workdir)
    producer = fake.add("Producer", screen="idle")
    blitz = fake.add("Blitz", screen="idle")
    done = fake.add("Sonnet 1", screen="idle")
    working = fake.add("Sonnet 2", screen=BUSY)
    stray = fake.add("DS 3", screen="idle")
    fake.task("t_done", status="completed", assignee=done)
    fake.task("t_work", status="dispatched", assignee=working)
    fake.task("t_producer_done", status="completed", assignee=producer)
    deliver(bench, "t_done")
    deliver(bench, "t_producer_done")
    dry = {row["handle"]: row for row in worker.reap(bench, run=RUN)}
    assert dry[done]["action"] == "close" and _closes(fake) == []
    assert dry[producer]["action"] == "keep" and dry[blitz]["action"] == "keep"
    assert dry[working]["action"] == "keep" and dry[stray]["action"] == "keep"
    applied = {row["handle"]: row for row in worker.reap(bench, run=RUN, apply=True)}
    assert applied[done]["closed"] is True
    assert [_flag(c, "--terminal") for c in _closes(fake)] == [done]


def test_reap_closes_a_worker_that_once_made_a_task_when_all_of_it_is_over(workdir):
    """Used to be red: one task of its own made a delivered Worker a «coordinator» for ever."""
    bench, fake, _clock, _git = make(workdir)
    over = fake.add("Sonnet 1", screen="idle")
    fake.task("t_over", status="completed", assignee=over)
    fake.task("t_over_child", status="completed", created_by=over)
    waits = fake.add("Sonnet 2", screen="idle")
    fake.task("t_waits", status="completed", assignee=waits)
    fake.task("t_waits_child", status="dispatched", created_by=waits)
    chief = fake.add("Chief", screen="idle")
    fake.task("t_chief_child", status="completed", created_by=chief)
    for task in ("t_over", "t_waits"):
        deliver(bench, task)
    rows = {row["handle"]: row for row in worker.reap(bench, run=RUN, apply=True)}
    assert rows[over].get("closed") is True, rows[over]
    assert rows[waits]["action"] == "keep" and "coordinator" in rows[waits]["why"], "its own task still runs"
    assert rows[chief]["action"] == "keep" and "coordinator" in rows[chief]["why"], "no Worker task: never proven a Worker"
    assert [_flag(c, "--terminal") for c in _closes(fake)] == [over]


def test_cli_close_and_reap_report_refusals_with_exit_3(workdir, capsys):
    bench, fake, _clock, _git = make(workdir)
    producer = fake.add("Producer", screen="idle")
    assert worker.main(["close", "--terminal", producer, "--run", RUN], bench=bench) == worker.EXIT_REFUSED
    assert "REFUSED" in capsys.readouterr().out and _closes(fake) == []
    done = fake.add("Sonnet 1", screen="idle")
    fake.task("t_done", status="completed", assignee=done)
    deliver(bench, "t_done")
    assert worker.main(["reap", "--run", RUN], bench=bench) == 0
    assert "would close" in capsys.readouterr().out and _closes(fake) == []




# ------------------------------------------------------------------ launch: commit attribution
def _typed(fake):
    return [_flag(c, "--text") for c in fake.calls
            if c[:2] == ["terminal", "send"] and "--text" in c]


def test_launch_tells_a_non_claude_worker_its_real_trailer(workdir):
    seat = Seat("go-spare", "GoS", 1,
                "claude --model deepseek-v4.1-flash --effort high --dangerously-skip-permissions")
    bench, fake, _clock, _git = make(workdir, seats=[seat])
    fake.task("task_1")
    code, result = worker.launch(bench, "task_1", "go-spare", run=RUN)
    assert code == 0 and result["ok"]
    assert worker.seat_model(seat) == "deepseek-v4.1-flash"
    assert worker.model_display("deepseek-v4.1-flash") == "DeepSeek V4.1 Flash"
    assert result["trailer"] == "Co-Authored-By: DeepSeek V4.1 Flash <noreply@opencode.ai>"
    notes = _typed(fake)
    assert any("Co-Authored-By: DeepSeek V4.1 Flash" in text for text in notes), notes
    assert not any("Co-Authored-By: Claude" in text for text in notes), "never hand a non-Claude seat a Claude trailer"
    assert result["trailerSent"] is True


def test_a_claude_seat_is_told_its_own_family_and_model(workdir):
    seat = Seat("sonnet-sub-medium", "SonMed", 1, "claude --model claude-sonnet-5-5 --effort medium")
    assert worker.trailer_for(seat) == "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
    assert "claude-sonnet-5-5" in worker.trailer_note(seat)


def test_a_codex_seat_takes_its_model_from_minus_m():
    seat = Seat("sol", "Sol", 1, "codex -m gpt-6.1-sol -c model_reasoning_effort=high")
    assert worker.seat_model(seat) == "gpt-6.1-sol"
    assert worker.trailer_for(seat) == "Co-Authored-By: GPT-6.1 Sol <noreply@openai.com>"
    assert "GPT-6.1 Sol" in worker.trailer_note(seat)


def test_a_seat_that_pins_its_model_elsewhere_is_told_not_to_guess():
    seat = Seat("opencode-go", "OCG", 1, "opencode --auto")
    assert worker.seat_model(seat) == ""
    assert worker.trailer_for(seat) == ""
    assert "outside its command" in worker.trailer_note(seat)


# ------------------------------------------------------------------ OpenCode seats: model from the seat folder
def _seat_dir(root: Path, name: str, config) -> Seat:
    folder = root / "tools" / "opencode_seats" / name
    folder.mkdir(parents=True, exist_ok=True)
    if config is not None:
        text = config if isinstance(config, str) else json.dumps(config)
        (folder / "opencode.json").write_text(text, encoding="utf-8")
    return Seat(name, "Mi", 1, f"cd tools/opencode_seats/{name} && opencode --standalone --auto")




def test_a_free_mimo_seat_names_its_bare_model_and_exact_trailer(tmp_path, monkeypatch):
    monkeypatch.setattr(worker.paths, "PROJECT", tmp_path)
    config = {"model": "opencode/mimo-v2.6-flash-free", "permission": "allow"}
    _seat_dir(tmp_path, "free-mimo", config)
    seat = Seat("free-mimo", "Mi", 1, "cd tools/opencode_seats/free-mimo && opencode --auto")
    assert worker.seat_model(seat) == "mimo-v2.6-flash-free"
    assert worker.trailer_for(seat) == (
        "Co-Authored-By: MiMo-V2.6-Flash (mimo-v2.6-flash-free) <noreply@opencode.ai>"
    )
    config["provider"] = {}
    _seat_dir(tmp_path, "free-mimo", config)
    assert worker.seat_model(seat) == "", "a present provider key keeps the strict lookup"


def test_an_opencode_seat_reads_id_then_name_from_its_provider_block(tmp_path, monkeypatch):
    monkeypatch.setattr(worker.paths, "PROJECT", tmp_path)
    config = {"model": "prov/alias-a",
              "provider": {"prov": {"models": {"alias-a": {"id": "vendor-model-1", "name": "Vendor One"},
                                               "alias-b": {"name": "Vendor Two"}}}}}
    assert worker.seat_model(_seat_dir(tmp_path, "seat-a", config)) == "vendor-model-1"
    config["model"] = "prov/alias-b"
    assert worker.seat_model(_seat_dir(tmp_path, "seat-b", config)) == "Vendor Two", "no id -> name"

@pytest.mark.parametrize("config", [
    None,                                                        # no opencode.json at all
    "{not json",                                                 # unreadable file
    {"provider": {"prov": {"models": {"a": {"id": "x"}}}}},      # no `model`
    {"model": "no-slash", "provider": {"no-slash": {"models": {}}}},
    {"model": "prov/missing", "provider": {"prov": {"models": {}}}},   # alias not in the provider block
    {"model": "other/alias", "provider": {"prov": {"models": {"alias": {"id": "x"}}}}},
    {"model": "prov/alias", "provider": {"prov": {"models": {"alias": {"limit": {}}}}}},  # no id, no name
    {"model": "prov/alias", "provider": "nonsense"},
])
def test_a_missing_or_invalid_opencode_json_returns_empty_never_a_guess(tmp_path, config):
    seat = _seat_dir(tmp_path, "seat-bad", config)
    assert worker.seat_model(seat) == ""
    assert worker.trailer_for(seat) == ""


def test_a_command_that_only_mentions_the_seat_folder_is_not_read(tmp_path):
    """The folder is read only for the `cd tools/opencode_seats/<dir> && opencode` shape."""
    _seat_dir(tmp_path, "seat-x", {"model": "prov/a", "provider": {"prov": {"models": {"a": {"id": "m"}}}}})
    assert worker.opencode_seat_model("opencode --auto", tmp_path) == ""
    assert worker.opencode_seat_model("cd tools/opencode_seats/seat-x && echo hi", tmp_path) == ""
    assert worker.opencode_seat_model("cd tools/opencode_seats/seat-x && opencode --auto", tmp_path) == "m"
    assert worker.opencode_seat_model("cd tools/opencode_seats/../../x && opencode", tmp_path) == "", "no traversal"


def test_a_prefixed_seat_command_still_resolves_its_folder_model(tmp_path):
    """`python3 tools/opencode_variant.py set medium && cd tools/opencode_seats/<dir> && opencode`."""
    _seat_dir(tmp_path, "seat-x", {"model": "prov/a", "provider": {"prov": {"models": {"a": {"id": "m"}}}}})
    prefixed = "python3 tools/opencode_variant.py set medium && cd tools/opencode_seats/seat-x && opencode --auto"
    assert worker.opencode_seat_model(prefixed, tmp_path) == "m"
    assert worker.opencode_seat_model("echo cd tools/opencode_seats/seat-x && opencode", tmp_path) == "", "not a cd"
    assert worker.opencode_seat_model("x; cd tools/opencode_seats/seat-x; opencode", tmp_path) == "m"



def test_a_vibe_seat_reports_the_model_its_environment_pins():
    glm = Seat("vibe-glmflash", "VbGF", 1, "VIBE_ACTIVE_MODEL=zai-glm-5-3-flash vibe --trust --auto-approve")
    large = Seat("vibe-large", "VbLg", 1, "VIBE_ACTIVE_MODEL=mistral-large-4-0-3 vibe --trust --auto-approve")
    assert worker.seat_model(glm) == "zai-glm-5-3-flash"
    assert worker.model_display(worker.seat_model(glm)) == "GLM 5.3 Flash"
    assert worker.seat_model(large) == "mistral-large-4-0-3"
    assert worker.model_display(worker.seat_model(large)) == "Mistral Large 4"
    # the variable alone, without the vibe command, names nothing
    assert worker.seat_model(Seat("x", "X", 1, "VIBE_ACTIVE_MODEL=zai-glm-5-3-flash echo hi")) == ""
    assert worker.seat_model(Seat("y", "Y", 1, "vibe --trust")) == ""

def test_launch_calls_the_module_level_windows_shell_problem():
    source = (Path(worker.__file__).resolve().parent / "worker.py").read_text(encoding="utf-8")
    assert "g.windows_shell_problem" not in source
    assert "guardian.windows_shell_problem(command, seat.keys, seat.shell_windows)" in source


def _lead_bench(workdir, own_handle: str, ledger_rows: list[dict]):
    lead = guardian.Lead(name="content", seat="lead-content", share={"sonnet": 1}, zones=["docs/content/"])
    seats = [Seat("sonnet", "Sonnet", 1, "claude --model sonnet"),
             Seat("lead-content", "LeadC", 0, "claude --model sonnet")]
    bench, fake, _clock, _git = make(workdir, seats=seats, leads=[lead])
    bench.own_handle = own_handle
    path = bench.guardian.runtime / worker.LEDGER
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in ledger_rows), encoding="utf-8")
    fake.task("task_1")
    return bench, fake


def test_launch_from_a_lead_tab_is_refused_before_any_tab_exists(workdir):
    r"""leads only append queue rows; the one launcher is the Guardian."""
    bench, fake = _lead_bench(workdir, "term_lead", [{"handle": "term_lead", "route": "lead-content", "ok": True,
                                                       "task": "t0", "title": "LeadC"}])
    code, result = worker.launch(bench, "task_1", "sonnet", run=RUN)
    assert code == worker.EXIT_FAILED == 2 and not result["ok"]
    assert "lead" in result["reason"].lower() and "queue --add" in result["reason"]
    assert "\n" not in result["reason"], "one line"
    assert not create_calls(fake), "no tab is created"
    assert not [c for c in fake.calls if c[:2] == ["orchestration", "dispatch"]], "nothing is dispatched"


def test_launch_from_a_non_lead_tab_still_works_with_leads_configured(workdir):
    bench, fake = _lead_bench(workdir, "term_me", [{"handle": "term_lead", "route": "lead-content", "ok": True,
                                                     "task": "t0", "title": "LeadC"}])
    code, result = worker.launch(bench, "task_1", "sonnet", run=RUN)
    assert code == 0 and result["ok"] and create_calls(fake)


def test_main_exit_code_is_2_from_a_lead_tab(workdir, capsys):
    bench, fake = _lead_bench(workdir, "term_lead", [{"handle": "term_lead", "route": "lead-content", "ok": True,
                                                       "task": "t0", "title": "LeadC"}])
    assert worker.main(["launch", "--task", "task_1", "--route", "sonnet", "--run", RUN], bench=bench) == 2
    assert not create_calls(fake)


def test_two_heavy_jobs_run_and_a_running_one_never_holds_the_launch_gate(workdir, monkeypatch):
    r"""two slots machine-wide."""
    bench, fake, _clock, _git = make(workdir)
    fake.task("task_1")
    others = [worker.slots.acquire("someone else", directory=bench.heavy_dir, pid=999_999_990 + i,
                                   owner=f"task:other{i}") for i in range(2)]
    with pytest.raises(worker.Refused, match="both heavy slots"):
        worker.heavy(bench, ["third"], False)
    os.close(others.pop())

    def during_job(argv):
        assert len(worker.slots.holders(bench.heavy_dir)) == 2, "this run took the free slot"
        assert worker.launch(bench, "task_1", "sonnet", run=RUN)[0] == 0
        assert create_calls(fake)
        return 7

    monkeypatch.setattr(worker.slots.Held, "call", lambda _held, argv: during_job(argv))
    assert worker.heavy(bench, ["fixture"], False) == 7
    assert len(worker.slots.holders(bench.heavy_dir)) == 1, "the slot is released after the run"
    os.close(others.pop())


def test_heavy_detach_starts_its_own_session_with_a_log_and_returns(workdir, monkeypatch, capsys):
    r"""an agent CLI can end its own shell (exit 143) while the run waits; a detached run is not in it."""
    bench, *_ = make(workdir)
    seen = {}

    class Started:
        pid = 4321

        def __init__(self, argv, **kw):
            seen.update(kw, argv=argv)

    monkeypatch.setattr(worker.subprocess, "Popen", Started)
    log = workdir / "run.log"
    assert worker.main(["heavy", "--detach", "--log", str(log), "--", "npx", "tsc"], bench=bench) == 0
    assert seen["start_new_session"] is True and seen["stdin"] == worker.subprocess.DEVNULL
    assert seen["argv"][1:] == [str(Path(worker.__file__).resolve()), "heavy", "--report-exit", "--", "npx", "tsc"]
    assert seen["stdout"].name == str(log)
    assert "4321" in capsys.readouterr().out
    assert worker.main(["heavy", "--detach", "--", "npx", "tsc"], bench=bench) == worker.EXIT_REFUSED, "no log"


def test_heavy_report_exit_ends_the_log_with_the_exit_code(workdir, monkeypatch, capsys):
    bench, *_ = make(workdir)
    monkeypatch.setattr(worker.slots.Held, "call", lambda _held, argv: 7)
    assert worker.main(["heavy", "--no-wait", "--report-exit", "--", "fixture"], bench=bench) == 7
    assert capsys.readouterr().out.rstrip().endswith("heavy: exit=7")
    assert worker.main(["heavy", "--report-exit", "--"], bench=bench) == worker.EXIT_REFUSED
    assert capsys.readouterr().out.rstrip().endswith(f"heavy: exit={worker.EXIT_REFUSED}")



TRIAGE_BY = "producer:term_boss"


def test_an_untriaged_failed_task_is_kept_and_a_triaged_one_closes_only_when_proven_idle(workdir):
    bench, fake, _clock, _git = make(workdir)
    dead = fake.add("DS 1", screen=IDLE_LAUNCH)
    fake.task("t_dead", status="failed", assignee=dead)

    rows = {r["handle"]: r for r in worker.reap(bench, run=RUN)}
    assert rows[dead]["action"] == "keep", "no marker: HEAD's keep rule is unchanged"
    assert rows[dead]["why"] == "kept for the owner: task t_dead is failed"
    assert _closes(fake) == []

    record = worker.triage(bench, dead, by=TRIAGE_BY, note="re-queued as 20261128-x", run=RUN)
    assert record["task"] == "t_dead" and record["state"] == "task:failed"
    assert record["handle"] == dead and record["by"] == TRIAGE_BY
    assert record["incarnation"] == f"inc-{dead}", "the marker names the exact tab, not just its handle"
    assert record["note"] == "re-queued as 20261128-x" and record["at"]

    dry = {r["handle"]: r for r in worker.reap(bench, run=RUN)}
    assert dry[dead]["action"] == "close" and _closes(fake) == [], "a dry reap still closes nothing"
    applied = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}
    assert applied[dead]["action"] == "close" and applied[dead]["closed"] is True
    assert "triaged as task:failed" in applied[dead]["why"] and TRIAGE_BY in applied[dead]["why"]
    assert [_flag(c, "--terminal") for c in _closes(fake)] == [dead]


def test_close_by_hand_accepts_a_triaged_failed_tab_once_it_reads_idle(workdir):
    bench, fake, _clock, _git = make(workdir)
    dead = fake.add("DS 1", screen=IDLE_LAUNCH)
    fake.task("t_dead", status="failed", assignee=dead)
    worker.triage(bench, dead, by=TRIAGE_BY, note="no work to re-route", run=RUN)
    assert "triaged as task:failed" in worker.close(bench, dead, run=RUN)
    assert [_flag(c, "--terminal") for c in _closes(fake)] == [dead]


def test_the_marker_names_the_exact_tab_task_and_outcome(workdir):
    # another tab's marker never closes this one
    bench, fake, _clock, _git = make(workdir)
    dead = fake.add("DS 1", screen=IDLE_LAUNCH)
    other = fake.add("DS 2", screen=IDLE_LAUNCH)
    fake.task("t_dead", status="failed", assignee=dead)
    fake.task("t_other", status="failed", assignee=other)
    worker.triage(bench, other, by=TRIAGE_BY, note="re-run", run=RUN)
    rows = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}
    assert rows[dead]["action"] == "keep", "a marker for another tab never closes this one"
    assert rows[other]["action"] == "close"

    # a marker naming a state the tab is not in (a cancelled record for a failed task) never closes it
    bench, fake, _clock, _git = make(workdir)
    dead = fake.add("DS 1", screen=IDLE_LAUNCH)
    fake.task("t_dead", status="failed", assignee=dead)
    worker.record_triage(bench, "t_dead", dead, "task:cancelled", by=TRIAGE_BY, note="stale", incarnation="")
    row = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}[dead]
    assert row["action"] == "keep" and "task:cancelled" in row["why"]
    assert _closes(fake) == []


def test_a_triaged_tab_that_works_or_does_not_prove_a_worker_stays_open(workdir):
    bench, fake, _clock, _git = make(workdir)
    tab = fake.add("DS 1", screen=BUSY)
    fake.task("t_dead", status="failed", assignee=tab)
    worker.triage(bench, tab, by=TRIAGE_BY, note="re-run", run=RUN)

    row = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}[tab]
    assert row["action"] == "keep" and "still working" in row["why"]
    assert _closes(fake) == []

    fake.screens[tab] = "❯ ls"                 # idle, but an owner's shell: no proof it is a Worker
    row = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}[tab]
    assert row["action"] == "keep" and "does not prove" in row["why"]
    assert _closes(fake) == []

    fake.screens[tab] = IDLE_LAUNCH
    fake.drafts[tab] = PASTE                        # a paste still waiting in the composer
    row = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}[tab]
    assert row["action"] == "keep" and "composer" in row["why"]
    assert _closes(fake) == []

    fake.drafts.pop(tab)
    row = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}[tab]
    assert row["action"] == "close" and row["closed"] is True
    assert [_flag(c, "--terminal") for c in _closes(fake)] == [tab]


def test_a_marker_never_closes_a_different_incarnation_of_the_same_handle(workdir):
    bench, fake, _clock, _git = make(workdir)
    tab = fake.add("DS 1", screen=IDLE_LAUNCH)
    fake.task("t_dead", status="failed", assignee=tab)
    worker.triage(bench, tab, by=TRIAGE_BY, note="re-run", run=RUN)
    fake.terminals[0]["incarnationId"] = "inc-a-newer-tab"
    row = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}[tab]
    assert row["action"] == "keep" and "incarnation" in row["why"]
    assert _closes(fake) == []


def test_triaged_tab_without_a_current_incarnation_stays_open(workdir):
    bench, fake, _clock, _git = make(workdir)
    tab = fake.add("DS 1", screen=IDLE_LAUNCH)
    fake.task("t_dead", status="failed", assignee=tab)
    worker.triage(bench, tab, by=TRIAGE_BY, note="re-run", run=RUN)
    del fake.terminals[0]["incarnationId"]
    row = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}[tab]
    assert row["action"] == "keep" and "incarnation" in row["why"]
    assert _closes(fake) == []


def test_triage_refuses_protected_owner_owned_and_unsettled_tabs(workdir):
    bench, fake, _clock, _git = make(workdir)
    producer = fake.add("Producer", screen=IDLE_LAUNCH)
    fake.task("t_prod", status="failed", assignee=producer)
    with pytest.raises(worker.Refused, match="never triaged"):
        worker.triage(bench, producer, by=TRIAGE_BY, note="x", run=RUN)

    owned = fake.add("DS 2", screen=IDLE_LAUNCH)
    fake.task("t_owned", status="failed", assignee=owned)
    fake.supervised_workers = [{"taskId": "t_owned", "agentTerminalHandle": owned,
                                "resource": {"ownershipState": "user_owned"}}]
    with pytest.raises(worker.Refused, match="user-owned"):
        worker.triage(bench, owned, by=TRIAGE_BY, note="x", run=RUN)

    open_tab = fake.add("DS 3", screen=BUSY)
    fake.task("t_open", status="dispatched", assignee=open_tab)
    with pytest.raises(worker.Refused, match="still dispatched"):
        worker.triage(bench, open_tab, by=TRIAGE_BY, note="x", run=RUN)

    done = fake.add("DS 4", screen=IDLE_LAUNCH)
    fake.task("t_done", status="completed", assignee=done)
    deliver(bench, "t_done")
    with pytest.raises(worker.Refused, match="settles by itself"):
        worker.triage(bench, done, by=TRIAGE_BY, note="x", run=RUN)

    assert worker.read_triaged(bench) == {}, "a refused triage writes nothing"
    assert _closes(fake) == []


def test_triage_cli_refuses_an_anonymous_operator_and_prints_its_identity(workdir, capsys):
    bench, fake, _clock, _git = make(workdir)
    dead = fake.add("DS 1", screen=IDLE_LAUNCH)
    fake.task("t_dead", status="failed", assignee=dead)
    assert worker.main(["triage", "--terminal", dead, "--run", RUN], bench=bench) == worker.EXIT_REFUSED
    assert "REFUSED" in capsys.readouterr().out and worker.read_triaged(bench) == {}
    assert worker.main(["triage", "--terminal", dead, "--by", TRIAGE_BY, "--note", "re-queued as 20261128-x",
                        "--run", RUN], bench=bench) == worker.EXIT_OK
    out = capsys.readouterr().out
    for text in (dead, "t_dead", "task:failed", TRIAGE_BY, "idle"):
        assert text in out, out
    assert worker.main(["triage", "--list"], bench=bench) == worker.EXIT_OK
    listed = capsys.readouterr().out
    assert dead in listed and "t_dead" in listed and TRIAGE_BY in listed
    assert _closes(fake) == []


def test_triage_covers_the_undelivered_and_delivered_failed_outcomes(workdir):
    bench, fake, _clock, _git = make(workdir)
    quiet = fake.add("DS 1", screen=IDLE_LAUNCH)
    fake.task("t_quiet", status="completed", assignee=quiet)
    report = fake.add("DS 2", screen=IDLE_LAUNCH)
    fake.task("t_report", status="completed", assignee=report)
    deliver(bench, "t_report", outcome="failed")
    assert worker.triage(bench, quiet, by=TRIAGE_BY, note="no delivery", run=RUN)["state"] == "undelivered"
    assert worker.triage(bench, report, by=TRIAGE_BY, note="re-run", run=RUN)["state"] == "outcome:failed"
    rows = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}
    assert rows[quiet]["action"] == "close" and rows[report]["action"] == "close"
    assert "triaged as undelivered" in rows[quiet]["why"]
    assert "triaged as outcome:failed" in rows[report]["why"]


def test_the_triage_log_is_append_only_and_a_later_record_wins(workdir):
    bench, fake, _clock, _git = make(workdir)
    dead = fake.add("DS 1", screen=IDLE_LAUNCH)
    fake.task("t_dead", status="failed", assignee=dead)
    worker.triage(bench, dead, by=TRIAGE_BY, note="first", run=RUN)
    path = worker.triage_path(bench)
    assert path == workdir / worker.TRIAGE_NAME and path.exists()
    with path.open("a", encoding="utf-8") as stream:
        stream.write("{not json\n")             # a torn line never breaks the read
    worker.record_triage(bench, "t_dead", dead, "task:cancelled", by=TRIAGE_BY, note="second", incarnation=f"inc-{dead}")
    row = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}[dead]
    assert row["action"] == "keep" and "task:cancelled" in row["why"], "the LATEST record decides"
    worker.record_triage(bench, "t_dead", dead, "task:failed", by=TRIAGE_BY, note="third", incarnation=f"inc-{dead}")
    row = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}[dead]
    assert row["action"] == "close" and row["closed"] is True
    assert "{not json" in path.read_text(encoding="utf-8"), "the torn line stays: the marker is append-only"


def _worker_record(task, handle, dispatch="completed"):
    return {"taskId": task, "agentTerminalHandle": handle, "dispatchStatus": dispatch,
            "terminalState": "retained"}


def test_a_settled_tab_older_than_the_first_worker_page_is_still_mapped_and_closed(workdir):
    bench, fake, _clock, _git = make(workdir)
    fake.worker_page = 2
    old = fake.add("Vibe", screen="idle")
    # newest first: two dispatches with no tab of their own, then the tab this sweep must close
    fake.supervised_workers = [
        _worker_record("t_new_1", "term_new_1"),
        _worker_record("t_new_2", "term_new_2"),
        _worker_record("t_old", old),
    ]
    fake.task("t_old", status="completed")          # no assignee_handle: only worker-list can map it
    deliver(bench, "t_old")
    row = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}[old]
    assert row["action"] == "close" and row["closed"] is True
    assert row["why"] == ("task t_old is completed; worker_done delivered (outcome succeeded); "
                            "the exact tab is idle and has no draft")
    assert [_flag(c, "--terminal") for c in _closes(fake)] == [old]
    assert len([c for c in fake.calls if c[:2] == ["orchestration", "worker-list"]]) > 1, "the page cursor was followed"


def test_a_failed_own_dispatch_is_not_settled_by_a_successor_on_the_same_task(workdir):
    bench, fake, _clock, _git = make(workdir)
    old = fake.add("Vibe", screen="idle")
    # The same task id was re-dispatched: the successor completed it; this tab's own dispatch failed.
    fake.supervised_workers = [
        _worker_record("t_shared", "term_successor", "completed"),
        _worker_record("t_shared", old, "failed"),
    ]
    fake.task("t_shared", status="completed")
    deliver(bench, "t_shared")
    row = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}[old]
    assert row["action"] == "keep", "a failed tab is never closed by a later success of the same task id"
    assert "dispatch is failed" in row["why"]
    assert _closes(fake) == []


def test_a_settled_worker_tab_that_left_a_shell_prompt_is_reaped(workdir):
    bench, fake, _clock, _git = make(workdir)
    title = "user@host:/srv/work/project"
    old = fake.add(title, screen=title + "$", agent=None)   # the Vibe CLI exited; the tab is a shell now
    fake.supervised_workers = [_worker_record("t_shell", old)]
    fake.task("t_shell", status="completed")
    deliver(bench, "t_shell")
    row = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}[old]
    assert row["action"] == "close" and row["closed"] is True
    assert row["why"] == ("task t_shell is completed; worker_done delivered (outcome succeeded); "
                            "the exact tab is idle and has no draft")


def test_a_triaged_failed_worker_that_left_a_shell_prompt_closes(workdir):
    bench, fake, _clock, _git = make(workdir)
    title = "user@host:/srv/work/project"
    dead = fake.add(title, screen=title + "$", agent=None)
    fake.supervised_workers = [_worker_record("t_dead", dead, "failed")]
    fake.task("t_dead", status="failed")
    deliver(bench, "t_dead", outcome="failed")
    record = worker.triage(bench, dead, by=TRIAGE_BY, note="routed", run=RUN)
    assert record["state"] == "task:failed" and record["handle"] == dead
    row = {r["handle"]: r for r in worker.reap(bench, run=RUN, apply=True)}[dead]
    assert row["action"] == "close" and row["closed"] is True
    assert "triaged as task:failed" in row["why"]
    assert "proves a Worker" in row["why"], "the shell is the proof the agent CLI is gone"


# -------------------------------------------------
OWN_BRIEF = ".runtime/briefs/2026-01-14/batch-a/LANE_ONE.md"
OWN_PRODUCT = "work/agents/reports/qa/2026_01_14_LANE_ONE.md"


def test_the_launch_line_carries_its_own_brief_verbatim_and_forbids_the_search():
    line = worker.landing_text("ctx_1", "task_1", "term_1", brief=OWN_BRIEF, product=OWN_PRODUCT, note="Commit attribution: seat note")
    assert OWN_BRIEF in line
    assert OWN_PRODUCT in line and "Commit attribution: seat note" in line
    assert "Read the brief your Task spec names" not in line, "the sentence that sent the Worker looking"
    assert worker.NO_LOOKUP_TEXT in line and "WORKER_QUEUE.jsonl" in line
    assert worker.NO_LOOKUP_TEXT not in worker.landing_text("ctx", "task", "term"), (
        "a brief-less row still names where its own Task block lives")


def test_a_brief_less_line_points_at_its_own_task_block_and_never_at_a_folder():
    line = worker.landing_text("ctx_x", "task_x", "term_x")
    assert "orca orchestration brief --dispatch ctx_x" in line, "the one command that prints its own Task block"
    assert "Read the brief your Task spec names" not in line
    assert "WORKER_QUEUE.jsonl" in line and "never adopt a brief" in line


def test_the_reinjection_names_the_same_brief_and_never_a_search():
    assert OWN_BRIEF in worker.reinject_text("task_1", OWN_BRIEF)
    assert "Task block of this dispatch" in worker.reinject_text("task_7")


def test_the_fallback_types_the_brief_when_inject_is_not_recognised(workdir):
    """The path the incident took: `dispatch --inject` is not recognised (no_agent_detected), so the tab is typed into.
    That typed text is the ONLY thing the Worker sees, and it must carry the brief it was launched for."""
    bench, fake, _clock, _git = make(workdir)
    fake.task("task_1", title="Apply the 3 reads")
    plain = fake.__call__

    def inject_fails(*args, **kwargs):
        if args[:2] == ("orchestration", "dispatch") and "--inject" in args:
            raise guardian.orca_cli.OrcaCliError("no_agent_detected")
        out = plain(*args, **kwargs)
        if args[:2] == ("orchestration", "dispatch"):        # real Orca answers with the dispatch it made
            out = {"ok": True, "result": {"dispatch": {"id": "ctx_test"}}}
        if args[:2] == ("terminal", "send") and "--text" in args:   # a real TUI submits what it is handed
            fake.screens[_flag(args, "--terminal")] = "banner" + NL + BUSY
        return out

    bench.orca = bench.guardian.orca = inject_fails
    code, result = worker.launch(bench, "task_1", "sonnet", run=RUN, brief=OWN_BRIEF, product=OWN_PRODUCT)
    assert code == 0 and result["fallback"].startswith("dispatch+terminal send"), result
    typed = [_flag(call, "--text") for call in fake.calls if call[:2] == ["terminal", "send"] and "--text" in call]
    assert typed, "the fallback typed nothing into the tab"
    assert OWN_BRIEF in typed[0] and OWN_PRODUCT in typed[0], typed[0]
    assert "Read the brief your Task spec names" not in typed[0]


def test_the_cli_carries_brief_from_the_queue_row_to_the_text():
    """`worker.py launch --brief <path>` is the seam the Guardian fills from the queue row (worker argv)."""
    parser = worker.build_parser()
    args = parser.parse_args(["launch", "--task", "t", "--route", "r", "--brief", OWN_BRIEF])
    assert args.brief == OWN_BRIEF
    assert parser.parse_args(["launch", "--task", "t", "--route", "r"]).brief is None


def test_an_adopted_task_is_typed_its_own_brief_instead_of_its_stale_task_block(workdir):
    """when Orca's `--inject` IS recognised, the tab reads the Orca Task
    block — the `--spec` the task was CREATED with. The Guardian ADOPTS an in-flight task instead of minting a
    duplicate, and an adopted task keeps its spec (`task-update` writes notes and status only), while the register
    holds 39 title keys with more than one brief. On that path `--brief` was dead, so an adopted Worker could read
    another brief with nothing to contradict it. A launch that knows its task was adopted must type the brief."""
    bench, fake, _clock, _git = make(workdir)
    fake.task("task_1", title="Apply the 3 reads", status="ready")
    plain = fake.__call__

    def inject_works(*args, **kwargs):
        out = plain(*args, **kwargs)
        if args[:2] == ("orchestration", "dispatch"):
            out = {"ok": True, "result": {"dispatch": {"id": "ctx_test"}}}
        if args[:2] == ("terminal", "send") and "--text" in args:   # a real TUI submits what it is handed
            fake.screens[_flag(args, "--terminal")] = "banner" + NL + BUSY
        return out

    bench.orca = bench.guardian.orca = inject_works
    code, result = worker.launch(bench, "task_1", "sonnet", run=RUN, brief=OWN_BRIEF, product=OWN_PRODUCT,
                                 adopted=True)
    assert code == 0, result
    dispatches = [call for call in fake.calls if call[:2] == ["orchestration", "dispatch"]]
    assert dispatches, "the adopted launch did not dispatch at all"
    assert all("--inject" not in call for call in dispatches), (
        "an adopted task carries the spec it was created with; --inject would hand the tab that stale Task block")
    typed = [_flag(call, "--text") for call in fake.calls if call[:2] == ["terminal", "send"] and "--text" in call]
    assert typed, "the brief never reached the adopted tab"
    assert OWN_BRIEF in typed[0] and OWN_PRODUCT in typed[0], typed[0]
    assert "Read the brief your Task spec names" not in typed[0]


def test_the_cli_carries_the_adoption_flag():
    """`--adopted` is the seam the Guardian fills when it reuses an in-flight task for its queue line."""
    parser = worker.build_parser()
    assert parser.parse_args(["launch", "--task", "t", "--route", "r", "--adopted"]).adopted is True
    assert parser.parse_args(["launch", "--task", "t", "--route", "r"]).adopted is False

# ---------------------------------------------------------------
# A run can wait two hours for a slot; the lane that queued it ends and deletes its scratch, and the turn then names a
# script that is gone, so the wait was for nothing. Every test here uses this test's own slot folder (bench.heavy_dir).


def _script(folder, name, text, mode=0o700):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def _lane_ends(monkeypatch, meanwhile):
    """The lane's scratch goes once the ticket is taken and the run waits; `meanwhile` is what that does."""
    real = worker.slots.slot

    @contextlib.contextmanager
    def waiting_while_the_lane_ends(*args, **kw):
        with real(*args, **kw) as held:
            meanwhile()                       # this is the two hours in line
            yield held

    monkeypatch.setattr(worker.slots, "slot", waiting_while_the_lane_ends)


def test_a_waiting_run_keeps_the_script_it_was_given(workdir, monkeypatch, capfd):
    """The lane ends while the run waits: the copy kept beside the ticket runs, and the log says which one ran."""
    bench, *_ = make(workdir)
    script = _script(workdir / "lane-scratch", "tsc.sh", "#!/bin/sh\necho kept-script-ran\n")
    real = worker.slots.Held.call
    seen = {}

    def record_the_turn(held, argv):
        seen["argv"] = list(argv)
        seen["copy_mode"] = Path(argv[1]).stat().st_mode & 0o777
        seen["keep_mode"] = Path(argv[1]).parent.parent.stat().st_mode & 0o777
        return real(held, argv)

    monkeypatch.setattr(worker.slots.Held, "call", record_the_turn)
    _lane_ends(monkeypatch, lambda: shutil.rmtree(script.parent))
    assert worker.heavy(bench, ["sh", str(script)], False) == 0
    out = capfd.readouterr().out
    assert "kept-script-ran" in out, "the run that waited two hours had nothing to run"
    assert seen["argv"][1] != str(script) and "keep" in seen["argv"][1], seen["argv"]
    assert f"ran the copy kept for the wait ({seen['argv'][1]})" in out, "the log must say which one ran"
    assert seen["copy_mode"] == 0o700 and seen["keep_mode"] == 0o700, "the copy is private"
    assert not list((bench.heavy_dir / "keep").glob("*/tsc.sh")), "the copy goes when the run ends"


def test_a_script_edited_while_it_waited_runs_its_new_text(workdir, monkeypatch, capfd):
    """The file itself is what runs while it stands there: a waiting run never runs the older text."""
    bench, *_ = make(workdir)
    script = _script(workdir / "lane", "ci.sh", "#!/bin/sh\necho old-text\n")
    _lane_ends(monkeypatch, lambda: script.write_text("#!/bin/sh\necho new-text\n", encoding="utf-8"))
    assert worker.heavy(bench, ["sh", str(script)], False) == 0
    out = capfd.readouterr().out
    assert "new-text" in out and "old-text" not in out, "the older text ran"
    assert f"ran {script}, the file itself" in out, "the log must say which one ran"


def test_a_script_that_asks_for_its_own_folder_runs_from_where_it_lies(workdir, capfd):
    """It worked before copies existed, so it is not refused: no copy is kept and the log says its folder must stay."""
    bench, *_ = make(workdir)
    script = _script(workdir / "lane", "run.sh", '#!/bin/sh\ncd "$(dirname "$0")" && exec sh ./build.sh\n')
    _script(workdir / "lane", "build.sh", "#!/bin/sh\necho neighbour-ran\n")
    assert worker.heavy(bench, ["sh", str(script)], False) == 0
    said = capfd.readouterr().out
    assert "neighbour-ran" in said and "no copy is kept" in said, said
    assert not list((bench.heavy_dir / "keep").glob("*")) if bench.heavy_dir else True


def test_a_working_folder_gone_at_the_turn_is_said_at_once_and_the_slot_freed(workdir, monkeypatch):
    """The folder this run waited in was deleted too: one plain line, nothing started, the slot is free again."""
    bench, *_ = make(workdir)
    here = workdir / "lane"
    here.mkdir()
    monkeypatch.setattr(worker, "working_folder", lambda: here)
    _lane_ends(monkeypatch, lambda: shutil.rmtree(here))
    monkeypatch.setattr(worker.slots.Held, "call", lambda *_a: pytest.fail("nothing may start in a folder that is gone"))
    with pytest.raises(worker.Refused) as caught:
        worker.heavy(bench, ["fixture"], False)
    said = str(caught.value)
    assert f"working folder {here} is gone" in said and "\n" not in said, said
    assert worker.slots.holders(bench.heavy_dir) == [], "a run that cannot start must not hold the slot"


def test_a_script_gone_with_no_copy_left_is_refused_at_the_turn(workdir, monkeypatch):
    """The copy itself was removed (a killed run, a swept folder): one plain line, and the slot goes back."""
    bench, *_ = make(workdir)
    script = _script(workdir / "lane", "tsc.sh", "#!/bin/sh\ntrue\n")

    def both_gone():
        shutil.rmtree(bench.heavy_dir / "keep", ignore_errors=True)
        shutil.rmtree(script.parent)

    _lane_ends(monkeypatch, both_gone)
    monkeypatch.setattr(worker.slots.Held, "call", lambda *_a: pytest.fail("nothing to run"))
    with pytest.raises(worker.Refused) as caught:
        worker.heavy(bench, ["sh", str(script)], False)
    said = str(caught.value)
    assert f"the script {script} is gone" in said and "\n" not in said, said
    assert worker.slots.holders(bench.heavy_dir) == [], "the slot is freed, not held by a run that cannot start"


def test_a_copy_left_by_a_killed_run_is_swept_and_a_living_run_keeps_its_own(workdir):
    """A run killed with SIGKILL cannot remove its own copy; the next run takes it, and never a living run's."""
    bench, *_ = make(workdir)
    keep = bench.heavy_dir / "keep"
    dead = keep / f"{999_999_960}-1"
    living = keep / f"{os.getpid()}-2"
    for folder in (dead, living):
        folder.mkdir(parents=True)
        (folder / "x.sh").write_text("true\n", encoding="utf-8")
    worker._sweep_keep(keep)
    assert not dead.exists(), "a dead run's copy is taken by the next run"
    assert living.exists(), "a living run's copy stays"


# ---------------------------------------------------------------
# One owner holds at most one heavy slot; its second run waits in the line, keeps its place and others pass it;
# `worker.py heavy --line` prints the line; and the CPU brake cannot starve the line for ever while no heavy run is
# live. Every test uses this test's own slot folder (bench.heavy_dir), never the machine's line.

HEAVY_CHILD = r'''
import os, sys, time
from pathlib import Path
sys.path.insert(0, os.environ["PRODUCER_TEST_TOOLS"])
import worker, guardian

KIND = os.environ.get("PRODUCER_TEST_VERDICT", "open")
BLOCK = {"open": [], "cpu": ["CPU 98.1% > 90%"], "ram": ["free RAM 1 GB < 3 GB"]}[KIND]
CPU = BLOCK[0] if KIND == "cpu" else ""

class Guard:
    runtime = Path(os.environ["PRODUCER_TEST_RUNTIME"])
    def _launch_gate(self, *a, **k):
        return guardian.LoadVerdict(block=list(BLOCK), cpu_reason=CPU)

class Bench:
    guardian = Guard()
    own_handle = ""
    heavy_dir = Path(os.environ["PRODUCER_TEST_HEAVY"])

def call(held, argv):
    Path(os.environ["PRODUCER_TEST_MARK"]).write_text("started", encoding="utf-8")
    hold = float(os.environ.get("PRODUCER_TEST_HOLD_SECONDS", "0"))
    if hold:
        time.sleep(hold)
    return 0
worker.slots.Held.call = call
sys.exit(worker.heavy(Bench(), ["fixture"], True))
'''


class _StillWaiting(Exception):
    """The waiting run was still blocked when the test stopped the clock."""


def _heavy_child(workdir, bench, owner, mark, verdict="open", hold=0.0):
    env = {k: v for k, v in os.environ.items()
           if k not in ("PRODUCER_HEAVY_PRIORITY", worker.slots.HELD_ENV, "ORCA_TASK_ID")}
    env.update(PRODUCER_TEST_TOOLS=str(TOOLS), PRODUCER_TEST_RUNTIME=str(bench.guardian.runtime),
               PRODUCER_TEST_HEAVY=str(bench.heavy_dir), PRODUCER_TEST_MARK=str(mark), PRODUCER_TEST_VERDICT=verdict,
               PRODUCER_TEST_HOLD_SECONDS=str(hold), ORCA_TASK_ID=owner, PRODUCER_HEAVY_GATE="off")
    return subprocess.Popen([sys.executable, "-c", HEAVY_CHILD], cwd=str(workdir), env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)


def _stop_child(proc):
    if proc is None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.kill(proc.pid, signal.SIGCONT)
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(Exception):
        proc.communicate(timeout=5)


def _wait_for(condition, what, seconds=10.0):
    end = time.time() + seconds
    while time.time() < end:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def _sidecar(bench, proc):
    path = bench.heavy_dir / "line" / f"{proc.pid}.json"
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def test_a_second_run_of_one_owner_waits_in_the_line_and_another_owner_passes(workdir, monkeypatch):
    """Rule 1: the same owner's second run does not take the free slot; another owner's run does."""
    bench, *_ = make(workdir)
    monkeypatch.setattr(bench.guardian, "_launch_gate", lambda *a, **k: guardian.LoadVerdict())
    seen = []
    monkeypatch.setattr(worker.slots.Held, "call", lambda _held, argv: seen.append(list(argv)) or 0)
    monkeypatch.setenv("ORCA_TASK_ID", "task_alpha")
    first = worker.slots.acquire("npx", directory=bench.heavy_dir, pid=999_999_970)
    try:
        with pytest.raises(worker.Refused, match="same owner"):
            worker.heavy(bench, ["fixture"], False)
        assert seen == [], "the second run of the same owner must not take a free slot"
        monkeypatch.setenv("ORCA_TASK_ID", "task_beta")
        assert worker.heavy(bench, ["fixture"], False) == 0
        assert seen == [["fixture"]], "another owner passes the waiting run"
    finally:
        os.close(first)


def test_a_second_run_waits_while_others_pass_and_keeps_its_place(workdir, monkeypatch):
    """Rule 1: blocked by its own owner, another owner starts first; when the owner's slot ends the old place holds."""
    bench, *_ = make(workdir)
    monkeypatch.setattr(bench.guardian, "_launch_gate", lambda *a, **k: guardian.LoadVerdict())
    monkeypatch.setenv("ORCA_TASK_ID", "task_alpha")
    alpha = worker.slots.acquire("npx", directory=bench.heavy_dir, pid=999_999_971)
    monkeypatch.setenv("ORCA_TASK_ID", "task_other")
    other = worker.slots.acquire("tsc", directory=bench.heavy_dir, pid=999_999_972)
    procs = []
    try:
        mark_a, mark_b, mark_c = workdir / "a.started", workdir / "b.started", workdir / "c.started"
        a2 = _heavy_child(workdir, bench, "task_alpha", mark_a)
        procs.append(a2)
        _wait_for(lambda: _sidecar(bench, a2).get("state") == "same_owner", "the second alpha run to wait")
        b = _heavy_child(workdir, bench, "task_beta", mark_b, hold=60.0)
        procs.append(b)
        os.close(other)                                      # a slot frees: another owner passes alpha's second run
        _wait_for(lambda: mark_b.exists(), "the other owner to pass the waiting run")
        assert not mark_a.exists(), "the same owner's second run must wait while its owner holds a slot"
        c = _heavy_child(workdir, bench, "task_gamma", mark_c)
        procs.append(c)
        _wait_for(lambda: len(worker.slots.waiting(bench.heavy_dir)) == 2, "the later owner to queue")
        line = "\n".join(worker.heavy_line(bench))
        assert "place 1: owner task:task_alpha" in line and "reason same owner" in line, line
        assert "place 2: owner task:task_gamma" in line and "reason slots" in line, line
        os.kill(c.pid, signal.SIGSTOP)                       # freeze the later waiter so the race is not a race
        os.close(alpha)                                      # the owner's slot ends: alpha's second run keeps its place
        _wait_for(lambda: mark_a.exists(), "the waiting run to keep its place after its owner's slot ended")
        assert not mark_c.exists(), "the later waiter did not jump over the kept place"
        a2.wait(timeout=10)
        assert a2.returncode == 0
    finally:
        for proc in procs:
            _stop_child(proc)


def test_a_heavy_run_inside_a_heavy_run_of_the_same_owner_goes_on_under_its_parent_slot(workdir, monkeypatch):
    """Rule 1: never a deadlock; an inner run of the same owner goes on under the slot its parent holds."""
    bench, *_ = make(workdir)
    monkeypatch.setenv("ORCA_TASK_ID", "task_alpha")
    monkeypatch.setattr(bench.guardian, "_launch_gate", lambda *a, **k: guardian.LoadVerdict())
    seen = []

    def call(_held, argv):
        if argv == ["outer"]:
            assert worker.heavy(bench, ["inner"], False) == 0, "the inner heavy run of the same owner deadlocked"
            seen.append("outer")
        else:
            seen.append("inner")
        return 0

    monkeypatch.setattr(worker.slots.Held, "call", call)
    assert worker.heavy(bench, ["outer"], False) == 0
    assert seen == ["inner", "outer"]
    assert worker.slots.holders(bench.heavy_dir) == []


def test_a_heavy_run_inside_a_held_place_does_not_wait_for_memory(workdir, monkeypatch):
    """Two places stood still for an hour: each held its slot while the run inside it stood in line again."""
    bench, *_ = make(workdir)
    verdicts = [guardian.LoadVerdict()]
    monkeypatch.setattr(bench.guardian, "_launch_gate",
                        lambda *a, **k: verdicts.pop() if verdicts else pytest.fail("the inner run asked for memory again"))
    monkeypatch.setattr(worker.slots.Held, "call",
                        lambda _held, argv: worker.heavy(bench, ["inner"], False) if argv == ["outer"] else 6)
    assert worker.heavy(bench, ["outer"], False) == 6


def test_heavy_line_prints_place_owner_command_waiting_since_and_reason(workdir, monkeypatch, capfd):
    """Rule 2: `worker.py heavy --line` names each waiter's place, owner, command, since and why it waits."""
    bench, *_ = make(workdir)
    monkeypatch.setattr(bench.guardian, "_launch_gate", lambda *a, **k: guardian.LoadVerdict())
    monkeypatch.setenv("ORCA_TASK_ID", "task_alpha")
    alpha = worker.slots.acquire("npx", directory=bench.heavy_dir, pid=999_999_973)
    procs = []
    try:
        mark_a, mark_b = workdir / "a.started", workdir / "b.started"
        a2 = _heavy_child(workdir, bench, "task_alpha", mark_a)
        procs.append(a2)
        _wait_for(lambda: _sidecar(bench, a2).get("state") == "same_owner", "the same owner waiter")
        assert worker.main(["heavy", "--line"], bench=bench) == 0
        out = capfd.readouterr().out
        assert "place 1: owner task:task_alpha" in out, out
        assert "command fixture" in out and "waiting since " in out, out
        assert "reason same owner" in out, out
    finally:
        for proc in procs:
            _stop_child(proc)
        os.close(alpha)
    monkeypatch.setattr(bench.guardian, "_launch_gate",
                        lambda *a, **k: guardian.LoadVerdict(block=["CPU 98.1% > 90%"], cpu_reason="CPU 98.1% > 90%"))
    cpu = _heavy_child(workdir, bench, "task_cpu", workdir / "cpu.started", verdict="cpu")
    try:
        _wait_for(lambda: _sidecar(bench, cpu).get("state") == "capacity", "the CPU-blocked waiter")
        assert worker.main(["heavy", "--line"], bench=bench) == 0
        out = capfd.readouterr().out
        assert "place 1: owner task:task_cpu" in out and "reason CPU" in out, out
    finally:
        _stop_child(cpu)
    monkeypatch.setattr(bench.guardian, "_launch_gate",
                        lambda *a, **k: guardian.LoadVerdict(block=["free RAM 1 GB < 3 GB"], cpu_reason=""))
    ram = _heavy_child(workdir, bench, "task_ram", workdir / "ram.started", verdict="ram")
    try:
        _wait_for(lambda: _sidecar(bench, ram).get("state") == "capacity", "the memory-blocked waiter")
        assert worker.main(["heavy", "--line"], bench=bench) == 0
        out = capfd.readouterr().out
        assert "place 1: owner task:task_ram" in out and "reason memory" in out, out
    finally:
        _stop_child(ram)


def test_a_waiting_run_repeats_its_reason_every_five_minutes_with_its_place(workdir, monkeypatch, capfd):
    """Rule 2: a waiting run prints its place and reason, then every five minutes, never every minute."""
    bench, *_ = make(workdir)
    cpu = "CPU 98.1% > 90%"
    monkeypatch.setattr(bench.guardian, "_launch_gate",
                        lambda *a, **k: guardian.LoadVerdict(block=[cpu], cpu_reason=cpu))
    monkeypatch.setattr(worker.slots.Held, "call", lambda _held, argv: 0)
    monkeypatch.setattr(worker, "CPU_STARVATION_SECONDS", 10_000.0)
    monkeypatch.setenv("ORCA_TASK_ID", "task_wait")
    clock = {"now": 1_700_000_000_000_000_000}
    monkeypatch.setattr(worker, "_now_ns", lambda: clock["now"])
    sleeps = {"n": 0}

    def sleep(_seconds):
        sleeps["n"] += 1
        clock["now"] += 60_000_000_000                       # one minute per pass of the wait loop
        if sleeps["n"] > 10:
            raise _StillWaiting()

    monkeypatch.setattr(worker.time, "sleep", sleep)
    with pytest.raises(_StillWaiting):
        worker.heavy(bench, ["fixture"], True)
    lines = [line for line in capfd.readouterr().out.splitlines() if line.startswith("heavy: line:")]
    assert len(lines) == 3, lines                       # at 0, 5 and 10 minutes of waiting
    for line in lines:
        assert "place 1" in line and "owner task:task_wait" in line and "command fixture" in line, line
        assert "waiting since " in line and "reason CPU" in line, line


def test_the_first_in_line_starts_after_ten_minutes_when_no_heavy_run_at_all_is_live(workdir, monkeypatch, capfd):
    """Rule 3: light lanes keep the CPU high for hours; the first in line starts after ten minutes with no heavy live."""
    bench, *_ = make(workdir)
    cpu = "CPU 98.1% > 90%"
    monkeypatch.setattr(bench.guardian, "_launch_gate",
                        lambda *a, **k: guardian.LoadVerdict(block=[cpu], cpu_reason=cpu))
    monkeypatch.setattr(worker.slots.Held, "call", lambda _held, argv: 0)
    clock = {"now": 1_700_000_000_000_000_000}
    monkeypatch.setattr(worker, "_now_ns", lambda: clock["now"])
    sleeps = {"n": 0}

    def sleep(_seconds):
        sleeps["n"] += 1
        clock["now"] += 61_000_000_000                       # one minute and a second per pass
        if sleeps["n"] > 12:
            raise AssertionError("the first in line never started after ten minutes with no heavy run live")

    monkeypatch.setattr(worker.time, "sleep", sleep)
    assert worker.heavy(bench, ["fixture"], True) == 0
    assert 9 <= sleeps["n"] <= 11, sleeps["n"]


def test_the_ten_minute_cpu_rule_keeps_the_memory_rule_hard(workdir, monkeypatch):
    """Rule 3: a memory block stays hard after ten minutes, whatever the CPU says."""
    bench, *_ = make(workdir)
    cpu = "CPU 98.1% > 90%"
    monkeypatch.setattr(
        bench.guardian, "_launch_gate",
        lambda *a, **k: guardian.LoadVerdict(block=[cpu, "free RAM 1 GB < 3 GB"], cpu_reason=cpu))
    clock = {"now": 1_700_000_000_000_000_000}
    monkeypatch.setattr(worker, "_now_ns", lambda: clock["now"])
    sleeps = {"n": 0}

    def sleep(_seconds):
        sleeps["n"] += 1
        clock["now"] += 61_000_000_000
        if sleeps["n"] > 12:
            raise _StillWaiting()

    monkeypatch.setattr(worker.time, "sleep", sleep)
    with pytest.raises(_StillWaiting):
        worker.heavy(bench, ["fixture"], True)


def test_the_ten_minute_cpu_rule_does_not_start_beside_a_live_heavy_run(workdir, monkeypatch):
    """Rule 3: the waiver is only for no heavy run at all; one live heavy run keeps the CPU brake."""
    bench, *_ = make(workdir)
    cpu = "CPU 98.1% > 90%"
    monkeypatch.setattr(bench.guardian, "_launch_gate",
                        lambda *a, **k: guardian.LoadVerdict(block=[cpu], cpu_reason=cpu))
    monkeypatch.setenv("ORCA_TASK_ID", "task_other")
    other = worker.slots.acquire("tsc", directory=bench.heavy_dir, pid=999_999_974)
    monkeypatch.setenv("ORCA_TASK_ID", "task_me")
    clock = {"now": 1_700_000_000_000_000_000}
    monkeypatch.setattr(worker, "_now_ns", lambda: clock["now"])
    sleeps = {"n": 0}

    def sleep(_seconds):
        sleeps["n"] += 1
        clock["now"] += 61_000_000_000
        if sleeps["n"] > 12:
            raise _StillWaiting()

    monkeypatch.setattr(worker.time, "sleep", sleep)
    try:
        with pytest.raises(_StillWaiting):
            worker.heavy(bench, ["fixture"], True)
    finally:
        os.close(other)
