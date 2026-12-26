"""A session Orca resumed by itself must close, every other seat is kept.

A ghost is a tab whose process is `claude --resume <id>`, which this Guardian never launched, and which is not the
bound Producer, Blitz/the owner's tab, a live Dispatch, a lead or a queue line, whose last message is not the owner's
own and whose composer is empty. Seen on two sweeps in a row it is closed (at most ten a sweep), one log line each.
Unreadable inventory = no action; anything unverifiable = kept and logged only.

The process (not the screen) says `claude --resume <id>` — found through the
terminal's ORCA_TERMINAL_HANDLE in /proc/<pid>/environ — and the transcript must prove the session is ours: its
first prompt was written by the Guardian or Orca and no person wrote in it since the tab opened. Fixtures copy the
real form of /proc and of a transcript (metadata record + user/assistant records), with the text replaced.
"""
from __future__ import annotations

import itertools
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import guardian
from test_guardian import harness, make_config, workdir  # noqa: F401

NL = "\n"
RESUME_ID = "00000000-0000-4000-8000-000000000001"
RESUMED = "claude --resume " + RESUME_ID + NL + "\u276f "
START_EPOCH = datetime(2026, 12, 18, 16, 0, 0, tzinfo=timezone.utc).timestamp()
BTIME = 1797600000
AUTHORED = ("Please carry out this task from my Orca coordinator by following the brief I pasted below."
            + NL + NL + "<pasted_content id=\"e81a\">" + NL + "brief" + NL + "</pasted_content id=\"e81a\">")
ASSISTANT = "\u25cf Last answer of this session." + NL + "\u276f "
_COUNTER = itertools.count()


def row(handle, **over):
    base = {"handle": handle, "incarnationId": "inc-" + handle, "connected": True, "agentIdentity": "claude",
            "title": "VbDSh \u00b7 LANE-ONE: a job", "worktreePath": None}
    base.update(over)
    return base


def user_record(text, ts):
    """One real-form transcript user prompt record (a string prompt, no tool result)."""
    return {"type": "user", "sessionId": RESUME_ID, "isSidechain": False, "timestamp": ts,
            "message": {"role": "user", "content": text}}


def assistant_record(ts, text="Done."):
    return {"type": "assistant", "sessionId": RESUME_ID, "timestamp": ts,
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def _proc_stat_line(pid, ticks):
    # /proc/<pid>/stat: field 3 (state) onward; field 22 (starttime) lands at index 19 after the comm.
    rest = ["S", "1"] + ["0"] * 17 + [str(ticks)] + ["0"] * 30
    return f"{pid} (claude) " + " ".join(rest) + NL


def _proc_root(workdir, rows, cmdlines=None, *, start=START_EPOCH):
    """A real-form /proc tree: <pid>/{comm,cmdline,environ,stat} and /proc/stat with btime."""
    root = Path(workdir) / f"proc-{next(_COUNTER)}"
    root.mkdir(parents=True, exist_ok=True)
    hz = float(os.sysconf("SC_CLK_TCK")) if hasattr(os, "sysconf") else 100.0
    ticks = int(round((start - BTIME) * hz))
    (root / "stat").write_text(f"cpu  0 0 0 0 0 0 0 0 0 0" + NL + f"btime {BTIME}" + NL, encoding="utf-8")
    for index, r in enumerate(rows):
        handle = r["handle"]
        pid = 4000 + index
        argv = (cmdlines or {}).get(handle, ["claude", "--resume", RESUME_ID])
        pdir = root / str(pid)
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "comm").write_text("claude" + NL, encoding="utf-8")
        (pdir / "cmdline").write_bytes(b"\0".join(a.encode("utf-8") for a in argv) + b"\0")
        environ = [f"ORCA_TERMINAL_HANDLE={handle}".encode("utf-8"),
                   b"FAKE_API_KEY=never-print-this-value", b"PATH=/usr/bin"]
        (pdir / "environ").write_bytes(b"\0".join(environ) + b"\0")
        (pdir / "stat").write_text(_proc_stat_line(pid, ticks), encoding="utf-8")
    return root


def _projects_root(workdir, rows, transcripts=None):
    """Real-form transcripts at <root>/-fake-project/<id>.jsonl (mode record first, as Claude writes them)."""
    root = Path(workdir) / f"claude-projects-{next(_COUNTER)}"
    project = root / "-fake-project"
    project.mkdir(parents=True, exist_ok=True)
    default = [user_record(AUTHORED, "2026-12-18T10:00:00.000Z"),
               assistant_record("2026-12-18T10:00:05.000Z")]
    for r in rows:
        records = (transcripts or {}).get(r["handle"], default)
        if records is None:
            continue  # missing transcript fixture
        lines = [{"type": "mode", "mode": "default", "sessionId": RESUME_ID}] + list(records)
        (project / f"{RESUME_ID}.jsonl").write_text(
            NL.join(json.dumps(record) for record in lines) + NL, encoding="utf-8")
    return root


def ghost(workdir, monkeypatch, rows, *, screen=ASSISTANT, draft="", dispatches=(), ledger=None, config=None,
          cmdlines=None, transcripts=None):
    g, fake, clock = harness(workdir, config or make_config())
    fake.terminals = list(rows)
    monkeypatch.setattr(guardian, "PROC_FS_ROOT", _proc_root(workdir, rows, cmdlines), raising=False)
    monkeypatch.setattr(guardian, "CLAUDE_PROJECTS_ROOT", _projects_root(workdir, rows, transcripts),
                        raising=False)
    monkeypatch.setattr(g, "_view", lambda h, fresh=False: (screen, draft))
    monkeypatch.setattr(g, "_launch_ledger", lambda limit=400: dict(ledger or {}))
    monkeypatch.setattr(g, "_queue_handles", lambda: set())
    monkeypatch.setattr(g, "_live_dispatch_handles", lambda: None if dispatches is None else set(dispatches))
    shut = []
    monkeypatch.setattr(g, "_close", lambda h: shut.append(h) or True)
    return g, shut


def sweeps(g, rows, times):
    for now in times:
        g._close_ghost_seats(rows, now)


def test_a_resumed_seat_no_task_owns_closes_on_the_second_sweep(workdir, monkeypatch):  # noqa: F811
    r = row("ghost")
    g, shut = ghost(workdir, monkeypatch, [r])
    g._close_ghost_seats([r], 1000)
    assert shut == [], "one sweep is never enough"
    g._close_ghost_seats([r], 1030)
    assert shut == ["ghost"], "a resumed seat no task owns is closed on the second sweep"
    lines = g.log_path.read_text(encoding="utf-8").splitlines()
    assert len([ln for ln in lines if " ghost-seat-closed ghost " in ln]) == 1, "one line goes to the log"


def test_a_ghost_is_known_by_its_process_when_the_screen_scrolled_the_startup_line_away(workdir, monkeypatch):
    r = row("ghost")
    scrolled = NL.join([
        "\u273b Cogitated for 12s",
        "\u25cf The full report is above; the last message is Claude's.",
        "\u25cf another assistant line",
        "\u273b Worked for 3m",
        "\u276f ",
    ])
    assert "--resume" not in scrolled, "the fixture's screen no longer shows the startup line"
    g, shut = ghost(workdir, monkeypatch, [r], screen=scrolled)
    g._close_ghost_seats([r], 1000)
    assert shut == []
    g._close_ghost_seats([r], 1060)
    assert shut == ["ghost"], "the process is claude --resume <id>; a scrolled screen must not hide that"
    log = g.log_path.read_text(encoding="utf-8")
    assert " ghost-seat-closed ghost " in log
    assert "never-print-this-value" not in log, "no other environment value may be read into the log"


def test_an_owner_resumed_session_is_kept_and_logged_by_its_transcript(workdir, monkeypatch):
    r = row("ghost")
    # a resumed tab whose screen shows the startup line, with Claude's last message and an empty composer
    resumed_screen = RESUMED.split(NL)[0] + NL + "\u25cf Last answer of this old chat." + NL + "\u276f "
    # the owner resumed an old chat by hand: its transcript starts with a prompt a person wrote
    human_start = [user_record("Please explain what we did in this old chat.", "2026-12-18T10:00:00.000Z"),
                   assistant_record("2026-12-18T10:00:05.000Z")]
    g, shut = ghost(workdir, monkeypatch, [r], screen=resumed_screen, transcripts={"ghost": human_start})
    sweeps(g, [r], (1000, 1060))
    assert shut == [], "a transcript beginning with a person's prompt is not provably ours"
    assert "ghost-seat-kept" in g.log_path.read_text(encoding="utf-8")

    # Guardian/Orca start, but the owner typed in the resumed tab after it opened (START_EPOCH)
    typed_since_open = [user_record(AUTHORED, "2026-12-18T10:00:00.000Z"),
                        assistant_record("2026-12-18T10:00:05.000Z"),
                        user_record("Why did this session come back?", "2026-12-18T16:05:00.000Z")]
    g, shut = ghost(workdir, monkeypatch, [r], screen=resumed_screen, transcripts={"ghost": typed_since_open})
    sweeps(g, [r], (1000, 1060))
    assert shut == []
    assert "ghost-seat-kept" in g.log_path.read_text(encoding="utf-8")

    # ...while a person's message from before the tab opened does not disqualify the session
    old_human = [user_record(AUTHORED, "2026-12-18T10:00:00.000Z"),
                 user_record("the owner's old line", "2026-12-18T10:01:00.000Z"),
                 assistant_record("2026-12-18T10:02:00.000Z")]
    g, shut = ghost(workdir, monkeypatch, [r], screen=resumed_screen, transcripts={"ghost": old_human})
    sweeps(g, [r], (1000, 1060))
    assert shut == ["ghost"]

    # a missing transcript is not certain: kept and logged only
    g, shut = ghost(workdir, monkeypatch, [r], screen=resumed_screen, transcripts={"ghost": None})
    sweeps(g, [r], (1000, 1060))
    assert shut == []
    assert "ghost-seat-kept" in g.log_path.read_text(encoding="utf-8")


def test_process_that_is_not_claude_resume_is_kept(workdir, monkeypatch):  # noqa: F811
    r = row("ghost")
    for argv in (["claude", "--model", "claude-opus-5-5", "--dangerously-skip-permissions"],
                 ["codex", "--resume", "abcdef12"]):
        g, shut = ghost(workdir, monkeypatch, [r], cmdlines={"ghost": argv})
        sweeps(g, [r], (1000, 1060))
        assert shut == []


def test_a_terminal_this_guardian_launched_is_kept(workdir, monkeypatch):  # noqa: F811
    r = row("ghost")
    g, shut = ghost(workdir, monkeypatch, [r], ledger={"ghost": {"seat": "sol", "task": "t", "title": "x"}})
    sweeps(g, [r], (1000, 1060))
    assert shut == []


def test_the_bound_producer_is_kept(workdir, monkeypatch):  # noqa: F811
    r = row("ghost")
    g, shut = ghost(workdir, monkeypatch, [r])
    g.state["binding"] = {"handle": "ghost", "bootstrapped": True}
    sweeps(g, [r], (1000, 1060))
    assert shut == []


def test_blitz_and_the_owners_tab_are_kept(workdir, monkeypatch):  # noqa: F811
    for title in ("Blitz", "Blitz 47", "Blitz session"):
        r = row("ghost", title=title)
        g, shut = ghost(workdir, monkeypatch, [r])
        sweeps(g, [r], (1000, 1060))
        assert shut == [], title


def test_a_live_dispatch_is_kept(workdir, monkeypatch):  # noqa: F811
    r = row("ghost")
    g, shut = ghost(workdir, monkeypatch, [r], dispatches={"ghost"})
    sweeps(g, [r], (1000, 1060))
    assert shut == []


def test_a_lead_tab_is_kept(workdir, monkeypatch):  # noqa: F811
    config = make_config(roster=[guardian.Seat(name="lead-design", title_prefix="LeadAstra", count=1)],
                         leads=[guardian.Lead(name="design", seat="lead-design")])
    r = row("ghost", title="LeadAstra \u00b7 LEAD: design")
    g, shut = ghost(workdir, monkeypatch, [r], config=config)
    sweeps(g, [r], (1000, 1060))
    assert shut == []


def test_a_queue_line_is_kept(workdir, monkeypatch):  # noqa: F811
    r = row("ghost")
    g, shut = ghost(workdir, monkeypatch, [r])
    g.state["queue"] = {"20261218-q": {"status": "closed", "seat": "sol", "handle": "ghost"}}
    sweeps(g, [r], (1000, 1060))
    assert shut == []


def test_the_owners_last_message_is_kept(workdir, monkeypatch):  # noqa: F811
    r = row("ghost")
    screen = RESUMED.split(NL)[0] + NL + "> please check why this came back" + NL + "\u276f "
    g, shut = ghost(workdir, monkeypatch, [r], screen=screen)
    sweeps(g, [r], (1000, 1060))
    assert shut == []


def test_a_non_empty_composer_is_kept(workdir, monkeypatch):  # noqa: F811
    r = row("ghost")
    g, shut = ghost(workdir, monkeypatch, [r], draft="half a question")
    sweeps(g, [r], (1000, 1060))
    assert shut == []
    g, shut = ghost(workdir, monkeypatch, [r], screen=RESUMED.split(NL)[0] + NL + "\u276f please wait")
    sweeps(g, [r], (1000, 1060))
    assert shut == []


def test_a_busy_screen_is_kept(workdir, monkeypatch):  # noqa: F811
    r = row("ghost")
    screen = RESUMED.split(NL)[0] + NL + "\u273b Working\u2026 (esc to interrupt)" + NL + "\u276f "
    g, shut = ghost(workdir, monkeypatch, [r], screen=screen)
    sweeps(g, [r], (1000, 1060))
    assert shut == []


def test_seven_ghosts_close_on_the_second_sweep(workdir, monkeypatch):  # noqa: F811
    rows = [row(f"ghost{i}") for i in range(7)]
    g, shut = ghost(workdir, monkeypatch, rows)
    g._close_ghost_seats(rows, 1000)
    assert shut == []
    g._close_ghost_seats(rows, 1060)
    assert shut == [f"ghost{i}" for i in range(7)]


def test_at_most_ten_closes_a_sweep(workdir, monkeypatch):  # noqa: F811
    rows = [row(f"ghost{i}") for i in range(12)]
    g, shut = ghost(workdir, monkeypatch, rows)
    g._close_ghost_seats(rows, 1000)
    assert shut == []
    g._close_ghost_seats(rows, 1060)
    assert shut == [f"ghost{i}" for i in range(10)]
    g._close_ghost_seats(rows, 1120)
    assert shut == [f"ghost{i}" for i in range(12)]


def test_an_unreadable_inventory_closes_none(workdir, monkeypatch):  # noqa: F811
    rows = [row("ghost")]
    g, shut = ghost(workdir, monkeypatch, rows)
    for now in (1000, 1060, 1120):
        assert g._close_ghost_seats(None, now) == []
    assert shut == [] and g._ghost_seen == {}
    # the tick's own unreadable inventory (terminal list raises) is equally no action
    g2, fake, _ = harness(workdir, make_config())
    fake.add("x", handle="ghost", screen=RESUMED)
    fake.list_mode = "raise"
    closed = []
    monkeypatch.setattr(g2, "_close", lambda h: closed.append(h) or True)
    for now in (1000, 1060):
        g2.tick(now=now)
    assert closed == []


def test_two_sweeps_must_be_consecutive(workdir, monkeypatch):  # noqa: F811
    r = row("ghost")
    g, shut = ghost(workdir, monkeypatch, [r])
    g._close_ghost_seats([r], 1000)
    monkeypatch.setattr(g, "_view", lambda h, fresh=False: (RESUMED.split(NL)[0] + NL + "\u273b Working\u2026 (esc to interrupt)" + NL + "\u276f ", ""))
    g._close_ghost_seats([r], 1030)
    monkeypatch.setattr(g, "_view", lambda h, fresh=False: (RESUMED, ""))
    g._close_ghost_seats([r], 1060)
    assert shut == [], "the pair restarted after the busy sweep"
    g._close_ghost_seats([r], 1120)
    assert shut == ["ghost"]


def test_a_new_incarnation_starts_again(workdir, monkeypatch):  # noqa: F811
    r = row("ghost")
    g, shut = ghost(workdir, monkeypatch, [r])
    g._close_ghost_seats([r], 1000)
    r2 = dict(r, incarnationId="inc-other")
    g._close_ghost_seats([r2], 1060)
    assert shut == []


def test_unverifiable_screen_or_dispatch_list_is_kept_and_logged_only(workdir, monkeypatch):  # noqa: F811
    r = row("ghost")
    g, shut = ghost(workdir, monkeypatch, [r], dispatches=None)
    sweeps(g, [r], (1000, 1060))
    assert shut == [] and "ghost-seat-kept" in g.log_path.read_text(encoding="utf-8")
    g, shut = ghost(workdir, monkeypatch, [r], screen="")
    sweeps(g, [r], (1000, 1060))
    assert shut == [] and "ghost-seat-kept" in g.log_path.read_text(encoding="utf-8")


def test_the_switch_is_on_by_default_and_off_keeps_every_tab(workdir, monkeypatch):  # noqa: F811
    r = row("ghost")
    g, shut = ghost(workdir, monkeypatch, [r], config=make_config(ghost_seats_close=False))
    sweeps(g, [r], (1000, 1060))
    assert shut == []
    # read live from producer.toml: default on, explicit false off
    root = workdir / "proj"
    (root / "producer.toml").write_text("[guardian]\ninterval_seconds = 60\n", encoding="utf-8")
    assert guardian.load_config(root).ghost_seats_close is True
    (root / "producer.toml").write_text("[guardian]\nghost_seats_close = false\n", encoding="utf-8")
    assert guardian.load_config(root).ghost_seats_close is False


def test_reap_step_runs_the_pass_once_a_minute_only_with_autonomy_on(workdir, monkeypatch):  # noqa: F811
    g, _, _ = harness(workdir, make_config())
    for name in ("_reap_child_worktrees", "_prune_orca_worktrees", "_prune_merged_branches", "_prune_stray_worktrees",
                 "_close_lane_shells"):
        monkeypatch.setattr(g, name, lambda now: None)
    monkeypatch.setattr(g, "_proc_alive", lambda pid: False)
    monkeypatch.setattr(g, "_spawn", lambda argv, tag, now: True)
    calls = []
    monkeypatch.setattr(g, "_close_ghost_seats", lambda inventory, now: calls.append(now) or [])
    g._last_inventory = [row("ghost")]
    for now in (1000, 1059, 1060):
        g._reap_step([], now)
    assert calls == [1000, 1060]
    (g.runtime / "autonomy.json").write_text(json.dumps({"enabled": False}), encoding="utf-8")
    g._reap_step([], 1120)
    assert calls == [1000, 1060]
