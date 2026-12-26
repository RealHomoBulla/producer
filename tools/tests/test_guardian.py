"""Tests for the small generic Guardian (`tools/guardian.py`).

FakeOrca supplies terminal lists and screens and records every call. A fake clock
makes the idle / seat-age windows deterministic. The shared harness reports a
running watcher and rejects attempts to start one.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))

import guardian  # noqa: E402
from guardian import Guardian, GuardianConfig, Route, Seat  # noqa: E402


@pytest.fixture
def workdir():
    """A throwaway dir via `tempfile`, not pytest's `workdir`.

    The machine's pytest basetemp (`%TEMP%\\pytest-of-<user>`) can carry an ACL this user
    cannot enumerate; `tempfile` uses the plain writable `%TEMP%`, so the suite runs anywhere.
    """
    with tempfile.TemporaryDirectory() as directory:
        yield Path(directory)


@pytest.fixture(autouse=True)
def host_tmp_denied(monkeypatch, workdir):
    """no test here may touch the host's temp or agent-scratch directory.

    Call-denial spies: the Guardian's temp probe (``probe_temp_writable`` asking ``tempfile.gettempdir``) and the
    host's agent scratch directory (``mkdir`` / ``chmod`` of ``~/.cache/producer-suite/tmp``). A hit fails the
    test on the spot (``pytest.fail`` is not an ``Exception``, so ``tick`` cannot swallow it) and is recorded.
    """
    host_agent = Path(guardian.agent_tmp_dir())
    hits: list[str] = []
    real_gettempdir, real_chmod, real_mkdir = tempfile.gettempdir, os.chmod, Path.mkdir

    def deny(what: str) -> None:
        hits.append(what)
        pytest.fail(f"host temp operation in a Guardian test: {what}")

    def gettempdir(*args, **kwargs):
        if sys._getframe(1).f_code.co_name == "probe_temp_writable":
            deny("temp probe via tempfile.gettempdir")
        return real_gettempdir(*args, **kwargs)

    def chmod(path, *args, **kwargs):
        if Path(os.fspath(path)) == host_agent:
            deny(f"os.chmod {host_agent}")
        return real_chmod(path, *args, **kwargs)

    def mkdir(self, *args, **kwargs):
        if self == host_agent:
            deny(f"Path.mkdir {host_agent}")
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(tempfile, "gettempdir", gettempdir)
    monkeypatch.setattr(os, "chmod", chmod)
    monkeypatch.setattr(Path, "mkdir", mkdir)
    yield hits
    assert hits == []


@pytest.fixture(autouse=True)
def agent_tmp_redirected(monkeypatch, workdir, host_tmp_denied):
    """A launch makes the agent scratch directory (``ensure_agent_tmp_dir``, guardian.py:4178); here it is test-owned.

    The call is kept (the launch path still runs it) and only its target moves into the throwaway ``workdir``.
    """
    real = guardian.ensure_agent_tmp_dir
    calls: list[object] = []

    def ensure(path=None):
        calls.append(path)
        return real(Path(workdir) / "agent-tmp")

    monkeypatch.setattr(guardian, "ensure_agent_tmp_dir", ensure)
    return calls


# ------------------------------------------------------------------ fakes
NL = chr(10)
PROJECT = "C:/fake/project" if sys.platform == "win32" else "/fake/project"


class FakeOrca:
    """A stand-in for `_run_orca`: terminal list/read/create/send/close/wait.

    Models what the real CLI does that the Guardian depends on: rows carry ``worktreePath`` and
    ``incarnationId``; ``send --text`` fills the composer *draft* and ``send --enter`` moves it into
    the transcript (so a bootstrap receipt can be observed); a list can fail or be malformed.
    """

    def __init__(self) -> None:
        self.terminals: list[dict] = []
        self.screens: dict[str, str] = {}
        self.drafts: dict[str, str] = {}
        self.calls: list[list[str]] = []
        self.list_mode = "ok"          # ok | raise | malformed
        self.swallow_enter = False     # an Enter that never submits (stalled paste)
        self.refuse_close = False
        self._next = 0

    def add(self, title: str, *, handle: str | None = None, connected: bool = True, screen: str = "",
            worktree: str | None = None, agent: str | None = "claude") -> str:
        handle = handle or f"term_{self._next:04d}"
        self._next += 1
        row = {"handle": handle, "title": title, "connected": connected,
               "worktreePath": PROJECT if worktree is None else worktree,
               "incarnationId": f"inc-{handle}"}
        if agent is not None:
            row["agentIdentity"] = agent
        self.terminals.append(row)
        self.screens[handle] = screen
        return handle

    def remove(self, handle: str) -> None:
        self.terminals = [row for row in self.terminals if row["handle"] != handle]

    def __call__(self, *args: str, timeout: int = 45, allow_error: bool = False) -> dict:
        self.calls.append(list(args))
        if args[:2] == ("orchestration", "task-list"):
            return {"ok": True, "result": {"tasks": []}}
        if len(args) >= 2 and args[0] == "terminal":
            action = args[1]
            if action == "list":
                if self.list_mode == "raise":
                    raise guardian.orca_cli.OrcaCliError("orca is not running")
                if self.list_mode == "malformed":
                    return {"ok": True, "result": {"oops": 1}}
                return {"ok": True, "result": {"terminals": [dict(row) for row in self.terminals]}}
            if action == "show":
                handle = _flag(args, "--terminal")
                row = next((row for row in self.terminals if row["handle"] == handle), {})
                return {"ok": True, "result": {"terminal": dict(row)}}
            if action == "read":
                handle = _flag(args, "--terminal")
                text = self.screens.get(handle, "")
                return {"ok": True, "result": {"terminal": {"tail": text.split(NL), "draft": self.drafts.get(handle, "")}}}
            if action == "create":
                handle = self.add(_flag(args, "--title") or "Producer", screen="")
                row = next(r for r in self.terminals if r["handle"] == handle)
                return {"ok": True, "result": {"terminal": {"handle": handle, "incarnationId": row["incarnationId"]}}}
            if action == "send":
                handle = _flag(args, "--terminal")
                if "--text" in args:
                    self.drafts[handle] = (self.drafts.get(handle, "") + _flag(args, "--text"))
                if "--enter" in args and not self.swallow_enter:
                    draft = self.drafts.pop(handle, "")
                    if draft:
                        self.screens[handle] = (self.screens.get(handle, "") + NL + "> " + draft).strip(NL)
                return {"ok": True, "result": {}}
            if action == "close":
                if self.refuse_close:
                    raise guardian.orca_cli.OrcaCliError("close refused")
                self.remove(_flag(args, "--terminal"))
                return {"ok": True, "result": {}}
            if action == "wait":
                return {"ok": True, "result": {"wait": {"condition": "tui-idle", "satisfied": True,
                                                         "status": "running"}}}
        return {"ok": True, "result": {}}


class Clock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _flag(args, name):
    return args[args.index(name) + 1] if name in args else None


def _send_text(call) -> str:
    return _flag(call, "--text") or ""


def _nudges(fake: FakeOrca) -> list[str]:
    return [
        _send_text(call)
        for call in fake.calls
        if call[:2] == ["terminal", "send"] and "GUARDIAN" in _send_text(call)
    ]


def _sent(fake: FakeOrca) -> list[str]:
    return [_send_text(call) for call in fake.calls if call[:2] == ["terminal", "send"] and "--text" in call]


def _creates(fake: FakeOrca) -> list[list[str]]:
    return [call for call in fake.calls if call[:2] == ["terminal", "create"]]


def _closes(fake: FakeOrca) -> list[list[str]]:
    return [call for call in fake.calls if call[:2] == ["terminal", "close"]]


# ------------------------------------------------------------------ harness
def make_config(**over) -> GuardianConfig:
    base = dict(
        interval_seconds=60.0,
        idle_nudge_minutes=10 / 60.0,  # 10 s
        worker_idle_minutes=15 / 60.0,  # 15 s
        seat_max_hours=3.0,  # real value; the rotation test overrides it
        producer_title="Producer",
        producer_command="claude --dangerously-skip-permissions",
        bootstrap_prompt="BOOTSTRAP-PROMPT",
        roster=[],
        absent_confirm_ticks=1,  # most tests do not exercise the confirmation window
        limits=guardian.Limits(max_workers=99),
    )
    base.update(over)
    return GuardianConfig(**base)


class NoGit:
    """git_runner stand-in: HANDOVER committed (clean) unless a test says otherwise."""

    def __init__(self) -> None:
        self.dirty = False
        self.repo = True

    def __call__(self, project, args):
        if args[:1] == ["rev-parse"]:
            return (0, "true" + NL, "") if self.repo else (128, "", "fatal: not a git repository")
        if args[:1] == ["status"]:
            return 0, (" M work/agents/state/HANDOVER.md" + NL if self.dirty else ""), ""
        return 0, "", ""


def _deny_popen(argv, **kwargs):
    # Guardian._step catches ordinary exceptions and would hide an AssertionError.
    pytest.fail(f"unexpected Guardian subprocess: {argv!r}")


def harness(workdir: Path, config: GuardianConfig, *, autonomy: bool = True, start: float = 100.0, **extra):
    fake = FakeOrca()
    clock = Clock(start)
    runtime = Path(workdir)
    if autonomy:
        (runtime / "autonomy.json").write_text(
            json.dumps({"enabled": True, "since": "2026-10-04T00:00:00+00:00",
                        "by": "test", "objective": "test"}), encoding="utf-8")
    project = runtime / "proj"
    (project / "work/agents/state").mkdir(parents=True, exist_ok=True)
    kwargs = dict(orca=fake, clock=clock, runtime=runtime, project=project, sleep=clock.advance,
                  popen=_deny_popen,
                  # hermetic temp probe: the real one writes, fsyncs and unlinks a file in the host's temp dir every tick
                  temp_probe=lambda: guardian.TempProbe(ok=True),
                  git_runner=NoGit(), probe_runner=lambda command, env, timeout: 0,
                  tmp_usage_probe=lambda: guardian.TmpUsage(ok=True, used=10, size=100, quota=0, limit=100, pct=10.0))
    kwargs.update(extra)
    guardian_obj = Guardian(config, **kwargs)
    guardian_obj.project_posix = PROJECT  # the fake's rows carry this worktreePath
    return guardian_obj, fake, clock


def write_handover(guardian_obj: Guardian, when: float, *, checkpoint: bool = True) -> None:
    import os
    guardian_obj.handover_path.write_text("# NOW" + NL, encoding="utf-8")
    os.utime(guardian_obj.handover_path, (when, when))
    if checkpoint:
        guardian_obj.checkpoint_path.write_text("{}", encoding="utf-8")
        os.utime(guardian_obj.checkpoint_path, (when, when))


# ------------------------------------------------------------------ tests
def test_config_parsed_from_toml(workdir):
    (workdir / "producer.toml").write_text(
        '[guardian]\n'
        'interval_seconds = 30\n'
        'idle_nudge_minutes = 5\n'
        'worker_idle_minutes = 8\n'
        'seat_max_hours = 2\n'
        'producer_title = "Boss"\n'
        'producer_command = "claude --x"\n'
        'bootstrap_prompt = "go"\n'
        '\n'
        '[[roster]]\n'
        'name = "sonnet"\n'
        'title_prefix = "Sonnet"\n'
        'count = 1\n'
        'command = "claude --sonnet"\n'
        '\n'
        '[[roster]]\n'
        'name = "deepseek"\n'
        'title_prefix = "DS"\n'
        'count = 2\n'
        'command = "opencode --model ds"\n',
        encoding="utf-8",
    )
    config = guardian.load_config(workdir)
    assert config.interval_seconds == 30
    assert config.producer_title == "Boss"
    assert config.bootstrap_prompt == "go"
    assert [seat.name for seat in config.roster] == ["sonnet", "deepseek"]
    assert config.roster[1].count == 2
    assert config.roster[1].title_prefix == "DS"


def test_a_disabled_leads_row_never_reports_its_share_against_a_zero_seat(workdir):
    toml = (
        '[guardian]\n'
        'producer_command = "claude --x"\n'
        '\n'
        '[[roster]]\n'
        'name = "sonnet-sub-medium"\n'
        'title_prefix = "S"\n'
        'count = 0\n'
        'command = "claude --sonnet"\n'
        '\n'
        '[[roster]]\n'
        'name = "go-deepseek-high"\n'
        'title_prefix = "DS"\n'
        'count = 9\n'
        'command = "claude --ds"\n'
        '\n'
        '[[roster]]\n'
        'name = "lead-content"\n'
        'title_prefix = "LeadC"\n'
        'count = 0\n'
        'command = "claude --lead"\n'
        '\n'
        '[[leads]]\n'
        'name = "content"\n'
        'seat = "lead-content"\n'
        'share = { "sonnet-sub-medium" = 1, "go-deepseek-high" = 3 }\n'
        'zones = ["docs/content/"]\n'
        'enabled = %s\n'
    )
    (workdir / "producer.toml").write_text(toml % "false", encoding="utf-8")
    off = guardian.load_config(workdir)
    assert off.problems == []
    assert [lead.name for lead in off.leads] == ["content"], "the disabled row is kept, share table and all"
    assert off.leads[0].enabled is False
    assert off.leads[0].share == {"sonnet-sub-medium": 1, "go-deepseek-high": 3}

    (workdir / "producer.toml").write_text(toml % "true", encoding="utf-8")
    on = guardian.load_config(workdir)
    assert on.problems == [], on.problems
    assert [lead.name for lead in on.leads] == ["content"]
    assert on.leads[0].share == {"sonnet-sub-medium": 0, "go-deepseek-high": 3}
    (workdir / "producer.toml").write_text((toml % "true").replace('"go-deepseek-high" = 3', '"go-deepseek-high" = 10'),
                                           encoding="utf-8")
    over = guardian.load_config(workdir)
    assert any("share 'go-deepseek-high' = 10 is above the seat count 9" in problem
               for problem in over.problems), over.problems
    assert over.leads == []


def test_autonomy_flag_roundtrip(workdir, monkeypatch, capsys):
    monkeypatch.setenv("GUARDIAN_RUNTIME", str(workdir))
    assert guardian.main(["autonomy", "on", "--objective", "build site"]) == 0
    state = json.loads((workdir / "autonomy.json").read_text(encoding="utf-8"))
    assert state["enabled"] is True and state["objective"] == "build site"
    capsys.readouterr()
    assert guardian.main(["autonomy", "status"]) == 0
    assert "ON" in capsys.readouterr().out
    assert guardian.main(["autonomy", "off"]) == 0
    state = json.loads((workdir / "autonomy.json").read_text(encoding="utf-8"))
    assert state["enabled"] is False


def test_missing_producer_launches_and_bootstraps(workdir):
    guardian_obj, fake, _clock = harness(workdir, make_config())
    guardian_obj.tick(now=100.0)
    assert any(call[:2] == ["terminal", "create"] for call in fake.calls)
    assert guardian_obj.producer_handle
    assert any(_send_text(call).startswith("BOOTSTRAP-PROMPT") for call in fake.calls)
    assert guardian_obj.binding["bootstrapped"] is True  # the receipt was seen on a fresh screen


CODEX_FREE = "› Ask Codex to do anything\n  GPT-6.3-Astra high · /project\n  ← for agents · ? for shortcuts"
CODEX_QUEUE = ("• Working (2m 52s • esc to interrupt) · 2 background terminals running\n"
               "• Queued follow-up inputs\n  ↳ GUARDIAN: autonomy ON\n    roster\n    more seats\n"
               "    …\n    shift+← edit last queued message\n" + CODEX_FREE)


def _codex_seat(workdir):
    g, fake, clock = harness(workdir, make_config(routes=[guardian.Route("astra", "codex")]))
    handle = fake.add("Producer", agent="codex", screen=CODEX_FREE)
    g.state["binding"] = {"handle": handle, "route": "astra", "startedAt": 1, "bootstrapped": True}
    return g, fake, handle


def test_codex_queue_does_not_hide_busy_or_allow_duplicate_input(workdir):
    g, fake, handle = _codex_seat(workdir)
    fake.screens[handle] = CODEX_QUEUE
    assert guardian._is_busy(CODEX_QUEUE)
    assert not g._composer_free(handle)
    assert not guardian._is_busy(CODEX_QUEUE.replace("• Working (", "Earlier output ("))


def test_codex_composer_is_rendered_even_without_a_draft_field(workdir):
    g, fake, handle = _codex_seat(workdir)
    for text in ("owner draft", "[Pasted Content 1140 chars]", "GUARDIAN: partial text"):
        fake.screens[handle] = CODEX_FREE.replace("Ask Codex to do anything", text)
        assert not g._composer_free(handle)
    fake.screens[handle] = "Earlier: [Pasted Content 1140 chars]\n" + CODEX_FREE
    assert g._composer_free(handle)
    fake.drafts[handle] = "live edit"
    assert not g._composer_free(handle)


def test_codex_mailbox_needs_turn_receipt_and_never_blind_enter(workdir):
    g, fake, handle = _codex_seat(workdir)
    g._mailbox_lag = lambda: (12, 10)
    g._producer_backlog = lambda lines, cursor: lines - cursor
    g.mailbox_since = (10, 1)
    stage = "input_accepted"
    def observe(*args, **kwargs):
        if args[:2] == ("terminal", "send"):
            fake.calls.append(list(args))
            return {"result": {"accepted": True, "requestId": "request-1", "stage": stage}}
        return fake(*args, **kwargs)
    g.orca = observe
    assert not g._mailbox_nudge(handle, 900, 1000)
    assert not any(a["kind"] == "mailbox-nudge" for a in g.actions)
    assert not g._mailbox_nudge(handle, 900, 1060)
    stage = "turn_started"
    assert g._mailbox_nudge(handle, 900, 1310)
    calls = [c for c in fake.calls if c[:2] == ["terminal", "send"]]
    assert len(calls) == 2
    assert all("--text" in c and "--enter" in c and "--wait-submit" in c for c in calls)
    assert _flag(calls[-1], "--retry-request") == "request-1"
    assert _send_text(calls[0]) == _send_text(calls[1])


def test_codex_roster_prompt_stays_short_and_owner_draft_wins_race(workdir):
    g, fake, handle = _codex_seat(workdir)
    text = g._nudge_text([(Seat("long-seat-name-" + str(i), "test", 4), 0) for i in range(20)], [])
    assert len(text) < 300 and "queue" in text.lower()
    fake.screens[handle] = CODEX_FREE.replace("Ask Codex to do anything", "owner typing")
    assert not g._type_checked(handle, text)
    assert not _sent(fake)


def test_codex_no_steering_a_quoted_vibe_hint_or_unknown_paste(workdir):
    g, fake, handle = _codex_seat(workdir)
    fake.screens[handle] = "Enter to steer\n" + CODEX_FREE + "\n[Pasted Content 1140 chars]"
    assert not g._composer_free(handle)
    assert not g._release_queue(handle, fake.screens[handle], 1000)
    assert not any(c[:2] == ["terminal", "send"] for c in fake.calls)


def test_codex_only_turn_started_proves_submission():
    assert guardian._turn_started({"submission": {"stages": ["input_accepted", "turn_started"]}})
    assert guardian._turn_started({"stages": [{"stage": "input_accepted"}, {"stage": "turn_started"}]})
    assert not guardian._turn_started({"accepted": True, "warnings": ["turn_started"]})
    assert not guardian._turn_started({"stage": "input_accepted"})


def test_codex_queued_rotate_preserves_draft_and_recovers_on_deadline(workdir):
    g, fake, handle = _codex_seat(workdir)
    fake.screens[handle] = CODEX_FREE.replace("Ask Codex to do anything", "[Pasted Content 1140 chars]")
    row = fake.terminals[0]
    now = g.config.seat_max_seconds + 2
    assert g._rotation_step(row, fake.screens[handle], now)
    assert g.state["rotation"]["asks"] == 0
    assert not _sent(fake)
    g.pick_route = lambda *args: g.config.routes[0]
    launches = []
    g._launch = lambda route, reason, now: launches.append(reason)
    assert g._rotation_step(row, fake.screens[handle],
                            now + g.config.rotate_ask_minutes * 60 * g.config.rotate_max_asks + 1)
    assert launches == ["rotation-recovery"]
    assert not _sent(fake) and not _closes(fake)


def test_idle_producer_nudged_once(workdir, monkeypatch):
    guardian_obj, fake, _clock = harness(workdir, make_config())
    assert guardian_obj.runtime == workdir and guardian_obj.project == workdir / "proj"
    assert guardian_obj.popen is _deny_popen
    monkeypatch.setattr(guardian, "headless_browser_rows", lambda **kwargs: [])
    monkeypatch.setattr(guardian_obj, "_spawn", lambda argv, tag, now, line="": tag == "reap")
    fake.add("Producer", screen="idle composer")
    guardian_obj.tick(now=100.0)  # first sight: not yet idle
    assert _nudges(fake) == []
    guardian_obj.tick(now=111.0)  # 11 s idle -> one nudge
    assert len(_nudges(fake)) == 1
    guardian_obj.tick(now=112.0)  # inside the window -> no second
    assert len(_nudges(fake)) == 1


def test_busy_producer_not_nudged(workdir):
    guardian_obj, fake, _clock = harness(workdir, make_config())
    fake.add("Producer", screen="Working... esc to interrupt")
    guardian_obj.tick(now=100.0)
    guardian_obj.tick(now=111.0)
    assert _nudges(fake) == []


def test_roster_short_nudge_names_seat(workdir):
    config = make_config(roster=[Seat("deepseek", "DS", 2)])
    guardian_obj, fake, _clock = harness(workdir, config)
    fake.add("Producer", screen="idle composer")
    fake.add("DS worker 1", screen="busy")
    guardian_obj.tick(now=100.0)
    nudges = _nudges(fake)
    assert nudges and "deepseek" in nudges[0]


def test_worker_idle_nudge_names_handle(workdir):
    guardian_obj, fake, _clock = harness(workdir, make_config())
    fake.add("Producer", screen="idle composer")
    worker = fake.add("Worker-1", screen="waiting")
    guardian_obj.tick(now=100.0)
    guardian_obj.tick(now=116.0)
    nudges = _nudges(fake)
    assert nudges and worker in nudges[0]


def test_connection_lost_dialog_fixed(workdir):
    guardian_obj, fake, _clock = harness(workdir, make_config())
    fake.add("Producer", screen="idle composer")
    fake.add("DS worker", screen="Connection lost, reconnecting...")
    guardian_obj.tick(now=100.0)
    assert any(_send_text(call).strip().lower() == "continue" for call in fake.calls)


def test_seat_age_rotate_then_relaunch(workdir):
    """Rotation is two-phase: ROTATE NOW, then (HANDOVER committed) successor up, THEN the old tab closes."""
    guardian_obj, fake, _clock = harness(workdir, make_config(seat_max_hours=3 / 3600.0))
    old = fake.add("Producer", screen="idle composer")
    guardian_obj.tick(now=100.0)
    assert not any("ROTATE NOW" in _send_text(call) for call in fake.calls)
    guardian_obj.tick(now=105.0)  # age 5 s > 3.6 s
    assert any("ROTATE NOW" in _send_text(call) for call in fake.calls)
    write_handover(guardian_obj, 110.0)
    guardian_obj.config.seat_max_hours = 3.0  # do not rotate the successor at once
    guardian_obj.tick(now=120.0)  # HANDOVER rewritten + committed -> successor launched
    assert _creates(fake) and guardian_obj.producer_handle != old
    assert not _closes(fake), "the old seat must not close in the same tick as the successor launch"
    guardian_obj.tick(now=130.0)  # successor is up and bootstrapped -> now the old tab closes
    assert [call[call.index("--terminal") + 1] for call in _closes(fake)] == [old]


@pytest.mark.parametrize("fail", [False, True])
def test_rotate_archives_only_after_proof_before_successor(workdir, monkeypatch, fail):
    import handover_rotate
    seat, fake, _ = harness(workdir, make_config(seat_max_hours=3 / 3600.0))
    fake.add("Producer", screen="idle composer")
    calls = []

    def archive(repo):
        calls.append((repo, len(_creates(fake))))
        if fail:
            raise RuntimeError("archive dirty")
        return "rotated"

    monkeypatch.setattr(handover_rotate, "auto_rotate", archive)
    seat.tick(now=100.0)
    seat.tick(now=105.0)
    seat.tick(now=107.0)
    assert calls == []
    write_handover(seat, 110.0)
    seat.tick(now=120.0)
    assert calls == [(seat.project, 0)]
    assert _creates(fake)


def test_autonomy_off_with_a_producer_present_does_nothing(workdir):
    guardian_obj, fake, _clock = harness(workdir, make_config(), autonomy=False)
    fake.add("Producer", screen="idle composer")
    guardian_obj.tick(now=100.0)
    guardian_obj.tick(now=500.0)
    # `task-list` is the disk guard's read of who owns which worktree (it runs with autonomy off too): a read, not an act.
    reads = (["terminal", "list"], ["terminal", "read"], ["orchestration", "task-list"])
    assert not [c for c in fake.calls if c[:2] not in reads]


def test_autonomy_off_no_producer_opens_exactly_one_then_no_duplicate(workdir):
    """The friend flow: `guardian.py start` with autonomy OFF and no Producer tab opens ONE, immediately."""
    guardian_obj, fake, _clock = harness(workdir, make_config(), autonomy=False)
    guardian_obj.tick(now=100.0)
    assert len(_creates(fake)) == 1
    assert any(_send_text(call).startswith("BOOTSTRAP-PROMPT") for call in fake.calls)
    guardian_obj.tick(now=160.0)
    guardian_obj.tick(now=220.0)
    assert len(_creates(fake)) == 1, "the second tick must adopt the tab it opened, not open another"
    assert not _nudges(fake) and not _closes(fake)


def test_autonomy_off_launch_carries_no_unattended_flags(workdir):
    config = make_config()
    config.routes = [Route(name="c", command="claude --model x", args_unattended="--dangerously-skip-permissions")]
    guardian_obj, fake, _clock = harness(workdir, config, autonomy=False)
    guardian_obj.tick(now=100.0)
    assert "--dangerously" not in _flag(_creates(fake)[0], "--command")


def test_autonomy_off_does_not_relaunch_a_producer_the_owner_closed(workdir):
    guardian_obj, fake, _clock = harness(workdir, make_config(), autonomy=False)
    guardian_obj.tick(now=100.0)
    fake.remove(guardian_obj.producer_handle)
    guardian_obj.tick(now=200.0)
    assert len(_creates(fake)) == 1


def test_empty_brief_bootstrap_says_run_the_kickoff(workdir):
    guardian_obj, fake, _clock = harness(workdir, make_config(), autonomy=False)
    guardian_obj.tick(now=100.0)
    sent = next(t for t in _sent(fake) if t.startswith("BOOTSTRAP-PROMPT"))
    assert "START_PROMPT" in sent and "FIRST_RUN.md" in sent and "\u00a70a" in sent and "\u00a70 " in sent


def test_filled_brief_bootstrap_has_no_kickoff_note(workdir):
    guardian_obj, fake, _clock = harness(workdir, make_config(), autonomy=False)
    brief = guardian_obj.project / "work" / "\u0411\u0420\u0418\u0424.md"
    brief.parent.mkdir(parents=True, exist_ok=True)
    brief.write_text("# brief\n\nstatus: filled.\nA shop for bread.\n", encoding="utf-8")
    guardian_obj.tick(now=100.0)
    sent = next(t for t in _sent(fake) if t.startswith("BOOTSTRAP-PROMPT"))
    assert "kickoff" not in sent


def test_brief_is_empty_reads_the_owners_language_name_and_only_the_status_line(workdir):
    """C1/C2: an English owner's `BRIEF.md`, and a "not filled" phrase outside the status line."""
    guardian_obj, _fake, _clock = harness(workdir, make_config(), autonomy=False)
    (guardian_obj.project / "producer.toml").write_text(
        '[project]\nowner_language = "en"\n', encoding="utf-8")
    brief = guardian_obj.project / "work" / "BRIEF.md"
    brief.parent.mkdir(parents=True, exist_ok=True)
    brief.write_text("# Brief\n\nStatus: not filled in.\n\n## 8. Materials: not filled yet.\n", encoding="utf-8")
    assert guardian_obj.brief_is_empty() is True
    brief.write_text("# Brief\n\nStatus: filled. A bread shop.\n\n## 8. Materials: not filled yet.\n", encoding="utf-8")
    assert guardian_obj.brief_is_empty() is False  # the phrase outside the status line does not trigger it


def test_idle_producer_not_nudged_every_window_while_all_workers_sleep_on_a_pool_limit(workdir):
    guardian_obj, fake, _clock = harness(workdir, make_config())
    fake.add("Producer", screen="idle composer")
    worker = fake.add("Worker-1", screen="limit reached")
    guardian_obj.state["seatSleep"]["go"] = {"until": 2e9}
    guardian_obj.state["sleeping"][worker] = {"kind": "worker", "until": 1e12}
    guardian_obj.tick(now=100.0)
    acts = guardian_obj.tick(now=111.0)  # past the 10 s idle window: the pool hold stretches it
    assert _nudges(fake) == [], acts
    guardian_obj.tick(now=100.0 + guardian.POOL_HOLD_NUDGE_SECONDS + 20)
    assert len(_nudges(fake)) == 1


def test_pool_hold_also_covers_one_busy_worker_next_to_sleeping_ones(workdir):
    guardian_obj, fake, _clock = harness(workdir, make_config())
    fake.add("Producer", screen="idle composer")
    worker = fake.add("Worker-1", screen="limit reached")
    fake.add("Worker-2", screen="* Elucidating… (51m 14s · esc to interrupt)")
    guardian_obj.state["seatSleep"]["go"] = {"until": 2e9}
    guardian_obj.state["sleeping"][worker] = {"kind": "worker", "until": 1e12}
    guardian_obj.tick(now=100.0)
    acts = guardian_obj.tick(now=111.0)  # past the 10 s idle window: the busy Worker keeps the pool hold
    assert _nudges(fake) == [], acts
    guardian_obj.tick(now=100.0 + guardian.POOL_HOLD_NUDGE_SECONDS + 20)
    assert len(_nudges(fake)) == 1


def test_pool_hold_does_not_hide_an_idle_awake_worker(workdir):
    """Control: a non-sleeping Worker that is NOT busy breaks the hold (idle Workers must still be named)."""
    guardian_obj, fake, _clock = harness(workdir, make_config())
    fake.add("Producer", screen="idle composer")
    worker = fake.add("Worker-1", screen="limit reached")
    fake.add("Worker-2", screen="idle prompt")
    guardian_obj.state["seatSleep"]["go"] = {"until": 2e9}
    guardian_obj.state["sleeping"][worker] = {"kind": "worker", "until": 1e12}
    guardian_obj.tick(now=100.0)
    guardian_obj.tick(now=100.0 + 3 * max(guardian_obj.config.worker_idle_seconds, guardian_obj.config.idle_nudge_seconds))
    assert len(_nudges(fake)) == 1


def load_verdict(live=None, block=(), pressure=False):
    """The real `guardian.LoadVerdict`, open unless a test shuts it: the one place a fake verdict is built."""
    return guardian.LoadVerdict(block=list(block), pressure=pressure)



def Verdict(busy: bool, block=None):
    """A real LoadVerdict: busy exactly when it has a reason."""
    return guardian.LoadVerdict(block=list(block or (["busy"] if busy else [])))


def _queue_rows(guardian_obj, rows) -> None:
    path = guardian_obj.project / guardian.WORKER_QUEUE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + NL for row in rows), encoding="utf-8")


def _queue_harness(workdir, monkeypatch, **over):
    """A Guardian whose queue launches are recorded instead of spawned, and whose Orca mints/keeps task ids."""
    config = make_config(**over)
    guardian_obj, fake, clock = harness(workdir, config)
    monkeypatch.setattr(guardian.paths, "resolve_run", lambda: "fixture-run")
    monkeypatch.setattr(guardian_obj, "_report_stale_browsers", lambda now: None)
    tasks: list[str] = []

    def orca(*args, **kwargs):
        if args[:2] == ("orchestration", "task-create"):
            title = args[args.index("--task-title") + 1]
            tasks.append(title)
            return {"result": {"task": {"id": "task-%d" % len(tasks)}}}
        if args[:2] == ("orchestration", "task-list"):
            return {"result": {"tasks": [{"id": "task-%d" % (i + 1), "title": title, "status": "ready"}
                                         for i, title in enumerate(tasks)]}}
        return fake(*args, **kwargs)

    guardian_obj.orca = orca
    spawns: list[tuple[str, str, list[str]]] = []

    def spawn(argv, tag, now, line=""):
        spawns.append((tag, line, list(argv)))
        return True

    monkeypatch.setattr(guardian_obj, "_spawn", spawn)
    launched = lambda: [line for tag, line, _argv in spawns if tag == "launch"]  # noqa: E731
    return guardian_obj, fake, tasks, launched


def test_a_ready_row_launches_while_the_producer_rotates(workdir, monkeypatch):
    guardian_obj, fake, tasks, launched = _queue_harness(
        workdir, monkeypatch, roster=[Seat("terra", "Terra", 1)], seat_max_hours=3 / 3600.0)
    fake.add("Producer", screen="idle composer")
    guardian_obj.load_verdict = lambda live: load_verdict()
    _queue_rows(guardian_obj, [{"id": "next", "seat": "terra", "title": "Continuity after rotation"}])
    guardian_obj.tick(now=100.0)
    guardian_obj.tick(now=105.0)                     # seat age > 3.6 s -> ROTATE NOW
    assert guardian_obj.state.get("rotation"), "the replay needs the rotation phase to be open"
    write_handover(guardian_obj, 110.0)
    guardian_obj.config.seat_max_hours = 3.0         # do not rotate the successor at once
    guardian_obj.tick(now=120.0)                     # HANDOVER committed -> successor launched
    guardian_obj.tick(now=180.0)
    assert launched() == ["next"], "one launch for the row, around the rotation"
    assert tasks == ["Continuity after rotation"], "and exactly one task for it"


def test_a_lane_row_is_eligible_with_unread_mail_and_a_live_lead(workdir, monkeypatch):
    r"""A lead exists to read its mail, so unread lane deliveries never hold the lead-seat row itself; a lane worker
    row is eligible while the lead is live and the lane is under `max_unaccepted`."""
    lead = guardian.Lead("design", "lead-design", share={"terra": 1}, zones=["docs/ux/"], max_unaccepted=2)
    guardian_obj, fake, tasks, launched = _queue_harness(
        workdir, monkeypatch, roster=[Seat("terra", "Terra", 1), Seat("lead-design", "LeadD", 1)], leads=[lead])
    fake.add("Producer", screen="idle composer")
    guardian_obj.load_verdict = lambda live: load_verdict()
    runtime = guardian_obj.runtime
    (runtime / "mailbox").mkdir(parents=True, exist_ok=True)
    (runtime / "mailbox" / "actionable.jsonl").write_text(
        "".join(json.dumps({"lead": "design", "id": "m%d" % i}) + NL for i in (1, 2, 3)), encoding="utf-8")
    _queue_rows(guardian_obj, [{"id": "ui-remainder", "seat": "lead-design", "title": "UI successor remainder"}])
    guardian_obj.tick(now=100.0)
    assert launched() == ["ui-remainder"], "3 unread deliveries must not hold the lead's own successor row"

    # the lead is up (launch ledger says lead-design) and one delivery is unread: its worker row is eligible
    handle = fake.add("LeadD · design", screen="idle")
    (runtime / "worker-launches.jsonl").write_text(json.dumps(
        {"ok": True, "handle": handle, "route": "lead-design", "task": "task-lead",
         "at": "1970-01-01T00:01:00+00:00"}) + NL, encoding="utf-8")
    guardian_obj.state["queue"]["ui-remainder"] = {
        "attempts": 0, "status": "launched", "task": "task-lead", "seat": "lead-design", "handle": handle,
        "at": "1970-01-01T00:01:00+00:00", "title": "UI successor remainder", "lead": "design"}
    (runtime / "mailbox" / "actionable.jsonl").write_text(
        json.dumps({"lead": "design", "id": "m1"}) + NL, encoding="utf-8")
    _queue_rows(guardian_obj, [{"id": "ui-card", "seat": "terra", "title": "UI card", "lead": "design",
                                "zone": ["docs/ux/card.md"]}])
    guardian_obj.state["maintAt"].pop("refill", None)
    guardian_obj.tick(now=200.0)
    assert launched() == ["ui-remainder", "ui-card"]


def test_the_lane_off_switch_holds_the_lead_row_and_passes_lane_rows_to_the_producer(workdir, monkeypatch):
    lead = guardian.Lead("design", "lead-design", share={"terra": 1}, zones=["docs/ux/"])
    guardian_obj, fake, tasks, launched = _queue_harness(
        workdir, monkeypatch, roster=[Seat("terra", "Terra", 1), Seat("lead-design", "LeadD", 1)], leads=[lead])
    fake.add("Producer", screen="idle composer")
    guardian_obj.load_verdict = lambda live: load_verdict()
    (guardian_obj.runtime / "leads.json").write_text(
        json.dumps({"enabled": True, "lanes": {"design": False}}), encoding="utf-8")
    _queue_rows(guardian_obj, [
        {"id": "ui-remainder", "seat": "lead-design", "title": "UI successor remainder"},
        {"id": "ui-card", "seat": "terra", "title": "UI card", "lead": "design", "zone": ["docs/ux/card.md"]},
    ])
    guardian_obj.tick(now=100.0)
    assert launched() == ["ui-card"], "the lead-seat row is held; the lane row goes on as a Producer row"
    assert guardian_obj.state["queue"]["ui-card"]["lead"] == "", "an OFF lane leaves no lead on the launch record"


def test_a_successor_lead_row_adopts_the_live_task_instead_of_minting_a_duplicate(workdir, monkeypatch):
    lead = guardian.Lead("design", "lead-design", share={}, zones=["docs/ux/"])
    guardian_obj, fake, tasks, launched = _queue_harness(
        workdir, monkeypatch, roster=[Seat("lead-design", "LeadD", 1)], leads=[lead])
    fake.add("Producer", screen="idle composer")
    guardian_obj.load_verdict = lambda live: load_verdict()
    _queue_rows(guardian_obj, [{"id": "ui-remainder", "seat": "lead-design",
                                "title": "UI successor remainder"}])
    inherited = "task-inherited"
    guardian_obj.orca = lambda *args, **kwargs: (
        {"result": {"tasks": [{"id": inherited, "title": "UI successor remainder", "status": "ready"}]}}
        if args[:2] == ("orchestration", "task-list") else fake(*args, **kwargs))
    guardian_obj.tick(now=100.0)
    assert launched() == ["ui-remainder"]
    assert guardian_obj.state["queue"]["ui-remainder"]["task"] == inherited, "the live task is adopted, not re-minted"
    assert not [c for c in fake.calls if c[:2] == ["orchestration", "task-create"]]


def test_a_mid_pass_admission_refusal_names_the_waiting_row_and_retries_it(workdir, monkeypatch):
    r"""The pass launches the first row, then the lock is gone: the second row must stay pending with NO attempt spent,
    carry a VISIBLE refusal reason (not just one anonymous log line), and start on the next open pass — one task."""
    guardian_obj, fake, tasks, launched = _queue_harness(
        workdir, monkeypatch, roster=[Seat("terra", "Terra", 1), Seat("sol", "Sol", 1)])
    fake.add("Producer", screen="idle composer")
    gates = [load_verdict(), load_verdict(block=["workers 14/14"])]
    guardian_obj.load_verdict = lambda live: gates.pop(0) if gates else load_verdict()
    _queue_rows(guardian_obj, [{"id": "first", "seat": "terra", "title": "First launch"},
                               {"id": "second", "seat": "sol", "title": "Second launch"}])
    guardian_obj.tick(now=100.0)
    assert launched() == ["first"], "the first row starts; the lock refuses the second"
    rec = guardian_obj.state["queue"].get("second") or {}
    assert rec.get("status") in (None, "pending") and not rec.get("attempts"), "a machine-gate refusal spends no attempt"
    wait = (guardian_obj.state.get("queueWait") or {}).get("second", "")
    assert wait.startswith("admission refused at "), "the waiting row carries the refusal reason"
    assert "workers 14/14" in wait, "and the gate's own words"
    lines = guardian.queue_wait_lines(guardian_obj.state, guardian_obj._queue_items())
    assert any("second" in line and "admission refused" in line for line in lines), "status shows it"
    assert any(action.get("kind") == "launch-refused" and "second" in str(action.get("detail"))
               for action in guardian_obj.actions), "the log line names the row too"

    guardian_obj.state["maintAt"].pop("refill", None)
    guardian_obj.tick(now=170.0)
    assert launched() == ["first", "second"], "the next open pass starts the row that waited"
    assert tasks == ["First launch", "Second launch"], "one task per queue row, both reused, none duplicated"
    assert "second" not in (guardian_obj.state.get("queueWait") or {}), "the reason goes when the row starts"
    assert guardian.queue_wait_lines(guardian_obj.state, guardian_obj._queue_items()) == []


def test_an_idle_nudge_names_a_seat_whose_queue_is_empty(workdir):
    guardian_obj, fake, _clock = harness(workdir, make_config(roster=[Seat("terra", "Terra", 1)]))
    fake.add("Producer", screen="idle composer")
    guardian_obj.load_verdict = lambda live: load_verdict()
    guardian_obj.tick(now=100.0)
    guardian_obj.tick(now=111.0)
    nudges = _nudges(fake)
    assert nudges and "Queue EMPTY for: terra" in nudges[0]


def test_rotation_on_clock_falls_on_local_boundaries(workdir):
    import datetime as dt
    seat, _fake, _ = harness(workdir, make_config(seat_max_hours=1.0))
    def at(h, m):
        return dt.datetime(2026, 12, 21, h, m).timestamp()
    seat.config.rotate_on_clock = False
    assert seat.rotation_due_at(at(9, 52)) == at(10, 52)
    seat.config.rotate_on_clock = True
    assert seat.rotation_due_at(at(9, 52)) == at(11, 0)
    assert seat.rotation_due_at(at(10, 1)) == at(11, 0)
    assert seat.rotation_due_at(at(10, 31)) == at(12, 0)
    seat.config.seat_max_hours = 0.5
    assert seat.rotation_due_at(at(10, 1)) == at(10, 30)
    assert seat.rotation_due_at(at(10, 20)) == at(11, 0)
    assert not seat.rotation_due(at(10, 1), at(10, 29))
    assert seat.rotation_due(at(10, 1), at(10, 30))
