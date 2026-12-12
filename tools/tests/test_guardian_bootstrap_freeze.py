r"""Live incident (.runtime/guardian.log 02:16-06:28Z): the Guardian re-bound Producer term_ee8c9ef8 after a rotation,
typed the brief while the seat was busy, never saw the receipt, and `tick()` returned early on every tick for 4 h —
no queue launch (an owner P0 row stayed pending), no mailbox nudge (6 worker_done unread), no reaping. The seat was
working as the Producer the whole time. Stub Orca only (FakeOrca from test_guardian); no real worker launches."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from _gitenv import clean_git_env

import guardian
from test_guardian import NL, harness, make_config, Seat, workdir  # noqa: F401 - workdir is a fixture

IDLE = "Claude Code" + NL + "> "
BUSY = "Thinking..." + NL + "esc to interrupt"


def _fixture(workdir, monkeypatch, *, attempts: int, screen: str = IDLE):
    """A bound, NOT bootstrapped Producer seat + one pending queue row + a lagging mailbox."""
    g, fake, clock = harness(workdir, make_config(roster=[Seat("sol", "Sol", 1)], bootstrap_max_attempts=3,
                                                  mailbox_lag_minutes=1.0))
    monkeypatch.setattr(guardian.paths, "resolve_run", lambda: "fixture-run")
    for name in ("_report_stale_browsers", "_flex_refresh"):
        monkeypatch.setattr(g, name, lambda now: None)   # no subprocess, no real process table
    monkeypatch.setattr(g, "load_verdict", lambda n: guardian.LoadVerdict())
    monkeypatch.setattr(g, "wait_agent_ready", lambda handle, seconds: False)  # the receipt is never seen
    monkeypatch.setattr(g, "_check_producer_limit", lambda row, now: None)
    spawned: list[tuple[str, str]] = []
    monkeypatch.setattr(g, "_spawn", lambda argv, tag, now, line="": spawned.append((tag, line)) or True)
    orca = fake.__call__
    tasks: list[str] = []

    def orca_with_tasks(*args, **kw):
        if args[:2] == ("orchestration", "task-create"):
            title = args[args.index("--task-title") + 1]
            tasks.append(title)
            return {"result": {"task": {"id": "task-" + title}}}
        if args[:2] == ("orchestration", "task-list"):
            return {"result": {"tasks": [{"id": "task-" + t, "title": t, "status": "ready"} for t in tasks]}}
        return orca(*args, **kw)
    g.orca = orca_with_tasks

    handle = fake.add("Producer", screen=screen)
    g.state["binding"] = {"handle": handle, "incarnationId": f"inc-{handle}", "title": "Producer",
                          "route": g.config.effective_routes()[0].name, "startedAt": 0.0, "generation": 2,
                          "bootstrapped": False, "bootstrapAttempts": attempts, "reason": "rotation"}
    queue = g.project / guardian.WORKER_QUEUE
    queue.parent.mkdir(parents=True, exist_ok=True)
    queue.write_text(json.dumps({"id": "owner-p0", "seat": "sol", "title": "owner-p0"}) + NL, encoding="utf-8")
    mailbox = g.runtime / "mailbox"
    mailbox.mkdir(exist_ok=True)
    (mailbox / "actionable.jsonl").write_text("".join('{"type": "worker_done"}' + NL for _ in range(6)),
                                              encoding="utf-8")
    cursor = g.runtime / "actionable.cursor"
    cursor.write_text("0 msg_x" + NL, encoding="utf-8")
    os.utime(cursor, (1.0, 1.0))  # acked long before this seat started: not activity
    return g, fake, clock, handle, spawned


def _kinds(g) -> list[str]:
    return [a["kind"] for a in g.actions]


def _typed(fake, handle) -> list[str]:
    return [c[c.index("--text") + 1] for c in fake.calls
            if c[:2] == ["terminal", "send"] and "--text" in c and c[c.index("--terminal") + 1] == handle]


def test_exhausted_bootstrap_still_launches_queue_and_nudges_mailbox(workdir, monkeypatch):
    """The incident state: 3 attempts spent, receipt never seen, idle seat. Ticks must keep the roster alive."""
    g, fake, clock, handle, spawned = _fixture(workdir, monkeypatch, attempts=3)
    for step in range(5):                       # 5 ticks, 60 s apart: past the 1-min mailbox lag on both clocks
        clock.now = 1000.0 + 60.0 * step
        g.tick(now=clock.now)
    assert ("launch", "owner-p0") in spawned, spawned               # the owner P0 row launched
    assert "mailbox-nudge" in _kinds(g), _kinds(g)                  # the 6 unread worker_done were nudged
    assert any("6 actionable mailbox entries" in t for t in _typed(fake, handle))
    incident = [a for a in g.actions if a["kind"] == "incident-bootstrap-failed"]
    assert incident and "maintenance continues" in incident[0]["detail"], incident
    assert not any(t.startswith("BOOTSTRAP-PROMPT") for t in _typed(fake, handle))  # no 4th brief
    assert g.binding["bootstrapped"] is False                       # honest: still unconfirmed, status says so


def test_attempts_left_still_run_worker_maintenance_but_never_type_into_the_seat(workdir, monkeypatch):
    g, fake, clock, handle, spawned = _fixture(workdir, monkeypatch, attempts=0)
    clock.now = 1000.0
    g.tick(now=clock.now)
    assert "bootstrap-unverified" in _kinds(g)
    assert ("launch", "owner-p0") in spawned, spawned               # queue launches during the retries too
    assert _typed(fake, handle) == []                                # wait_agent_ready failed: nothing typed
    assert "mailbox-nudge" not in _kinds(g)


def test_busy_seat_counts_as_bootstrapped_and_gets_no_brief(workdir, monkeypatch):
    g, fake, clock, handle, spawned = _fixture(workdir, monkeypatch, attempts=1, screen=BUSY)
    clock.now = 1000.0
    g.tick(now=clock.now)
    inferred = [a for a in g.actions if a["kind"] == "bootstrap-inferred"]
    assert inferred and inferred[0]["detail"].startswith("busy TUI"), _kinds(g)
    assert g.binding["bootstrapped"] is True and g.binding["bootstrapInferred"] == "busy TUI"
    assert "bootstrap-unverified" not in _kinds(g)
    assert not any(t.startswith("BOOTSTRAP-PROMPT") for t in _typed(fake, handle))
    assert ("launch", "owner-p0") in spawned



import producer  # noqa: E402 - the real writer of the seat records


def _log_runner(lines: list[str]):
    """git_runner stand-in: `git log` prints `<commit time>\t<Orca-Terminal trailer values>` per commit, newest first."""
    def run(project, args):
        if args[:1] == ["log"]:
            if any("%(trailers" in a for a in args):
                return 0, "".join(line + NL for line in lines), ""
            return 0, (lines[0].split("\t")[0] + NL) if lines else "", ""   # plain `--format=%ct`: what real git prints
        return 0, "", ""
    return run


def _run_producer(monkeypatch, g, command: str, seat_handle: str, when: float) -> None:
    """Run the real `producer.py checkpoint` / `bind-run` with the seat's env, its files redirected into the fixture."""
    monkeypatch.setattr(producer, "RUNTIME", g.runtime)
    monkeypatch.setattr(producer, "CHECKPOINT", g.runtime / "producer-checkpoint.json")
    monkeypatch.setattr(producer, "SUPERVISOR", g.runtime / "producer-supervisor.json")
    monkeypatch.setattr(producer, "PROJECT", g.runtime)
    monkeypatch.setattr(producer, "bound_run", lambda: None)
    monkeypatch.setattr(producer, "_git_lines", lambda *a: [])
    monkeypatch.setattr(producer.paths, "run_conflicts", lambda: [])
    monkeypatch.setenv("ORCA_TERMINAL_HANDLE", seat_handle)

    class Frozen(producer.datetime):
        @classmethod
        def now(cls, tz=None):
            return producer.datetime.fromtimestamp(when, tz=tz)
    monkeypatch.setattr(producer, "datetime", Frozen)
    if command == "checkpoint":
        assert producer.command_checkpoint(None) == 0
    else:
        assert producer.command_bind_run(producer.argparse.Namespace(run_id="run_fixture")) == 0


def test_drainer_ack_never_confirms_the_seat(workdir, monkeypatch):
    """A cursor written after the seat started, no predecessor open: still not this seat's evidence."""
    g, fake, clock, handle, spawned = _fixture(workdir, monkeypatch, attempts=1)
    os.utime(g.runtime / "actionable.cursor", (500.0, 500.0))       # acked after startedAt (0) + grace (120)
    assert g.state["pendingClose"] == []
    assert g._infer_bootstrapped(g._inventory() or [], handle, 1000.0) is False
    assert g.binding["bootstrapped"] is False


def test_worker_commit_never_confirms_an_unverified_seat_through_tick(workdir, monkeypatch):
    """The review's probe: no agentIdentity, Producer title, idle screen, a live Worker, HEAD committed at 900 s."""
    g, fake, clock, handle, spawned = _fixture(workdir, monkeypatch, attempts=3)
    for row in fake.terminals:
        row.pop("agentIdentity", None)
    worker = fake.add("Worker sol", screen=BUSY)
    g.binding["startedAt"] = 1.0
    g.git_runner = _log_runner(["900\t" + worker])               # the worker's commit (even naming its own handle)
    clock.now = 1000.0
    g.tick(now=clock.now)
    assert "bootstrap-inferred" not in _kinds(g), [a for a in g.actions if a["kind"] == "bootstrap-inferred"]
    assert g.binding["bootstrapped"] is False
    g.git_runner = _log_runner(["900\t"])                          # a plain commit with no trailer at all
    assert g._infer_bootstrapped(g._inventory() or [], handle, 1000.0) is False


def test_commit_with_this_seats_handle_trailer_confirms(workdir, monkeypatch):
    g, fake, clock, handle, spawned = _fixture(workdir, monkeypatch, attempts=1)
    g.binding["startedAt"] = 100.0
    g.git_runner = _log_runner(["900\tterm_other", "50\t" + handle])
    assert g._infer_bootstrapped([], handle, 1000.0) is False       # its trailer predates this binding's start
    g.git_runner = _log_runner(["900\tterm_other," + handle])
    assert g._infer_bootstrapped([], handle, 1000.0) is True
    assert g.binding["bootstrapInferred"].startswith("commit by this seat at")


def test_seat_checkpoint_confirms_and_a_worker_checkpoint_does_not(workdir, monkeypatch):
    g, fake, clock, handle, spawned = _fixture(workdir, monkeypatch, attempts=1)
    _run_producer(monkeypatch, g, "checkpoint", "term_worker", 900.0)        # a worker ran checkpoint
    assert g._infer_bootstrapped([], handle, 1000.0) is False
    _run_producer(monkeypatch, g, "checkpoint", handle, -500.0)              # this handle, before the binding started
    assert g._infer_bootstrapped([], handle, 1000.0) is False
    _run_producer(monkeypatch, g, "checkpoint", handle, 900.0)               # the seat's own checkpoint
    data = json.loads((g.runtime / "producer-checkpoint.json").read_text(encoding="utf-8"))
    assert data["handle"] == handle
    assert g._infer_bootstrapped([], handle, 1000.0) is True
    assert g.binding["bootstrapInferred"].startswith("checkpoint by this seat at")


def test_seat_checkpoint_confirms_through_tick_without_a_brief(workdir, monkeypatch):
    g, fake, clock, handle, spawned = _fixture(workdir, monkeypatch, attempts=1)
    _run_producer(monkeypatch, g, "checkpoint", handle, 900.0)
    clock.now = 1000.0
    g.tick(now=clock.now)
    inferred = [a for a in g.actions if a["kind"] == "bootstrap-inferred"]
    assert inferred and inferred[0]["detail"].startswith("checkpoint by this seat"), _kinds(g)
    assert g.binding["bootstrapped"] is True
    assert not any(t.startswith("BOOTSTRAP-PROMPT") for t in _typed(fake, handle))


def test_seat_bind_run_confirms_and_a_worker_bind_does_not(workdir, monkeypatch):
    g, fake, clock, handle, spawned = _fixture(workdir, monkeypatch, attempts=1)
    _run_producer(monkeypatch, g, "bind-run", "term_worker", 900.0)
    assert g._infer_bootstrapped([], handle, 1000.0) is False
    _run_producer(monkeypatch, g, "bind-run", handle, -500.0)
    assert g._infer_bootstrapped([], handle, 1000.0) is False
    _run_producer(monkeypatch, g, "bind-run", handle, 900.0)
    assert g._infer_bootstrapped([], handle, 1000.0) is True
    assert g.binding["bootstrapInferred"].startswith("bind-run by this seat at")


def test_commit_trailer_is_read_by_real_git(workdir, monkeypatch):
    """The `%(trailers:key=Orca-Terminal,…)` format against a real scratch repo (no GIT_* env, own config)."""
    import subprocess
    repo = workdir / "trailer-repo"
    repo.mkdir()
    def git(*args):
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "-c", "commit.gpgsign=false", *args], check=True, capture_output=True,
                       env=clean_git_env())
    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "seat commit\n\nOrca-Terminal: term_seat\nCo-Authored-By: x <x@y>")
    git("commit", "-q", "--allow-empty", "-m", "worker commit\n\nClaude-Session: https://example.invalid/s")
    g, fake, clock, handle, spawned = _fixture(workdir, monkeypatch, attempts=1)
    g.project = repo
    g.git_runner = guardian.default_git_runner
    assert g._seat_commit_evidence("term_worker", 0.0) == ""         # HEAD is newer but names no handle
    assert g._seat_commit_evidence("term_seat", 0.0).startswith("commit by this seat at")
