"""Machine text never joins the owner's half-written message.

One submitted message held the owner's text, cut inside a word, followed by a Guardian nudge. The box is read from the
screen right before each paste, and the Guardian stays away from a conversation: 10 minutes after an owner message,
stamped by the `UserPromptSubmit` hook.
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import guardian  # noqa: E402
import hooks  # noqa: E402
from test_guardian import CODEX_FREE, _codex_seat, _flag, _nudges, harness, make_config  # noqa: E402

RULE = "─" * 60
FOOTER = "  ⏵⏵ bypass permissions on (shift+tab to cycle)"
DRAFT = "and the second thing I wanted to ask is why the bu"


def claude(prompt: str = "❯\u00a0") -> str:
    """An idle Claude Code tab with `prompt` as its composer row(s)."""
    return "\n".join(["❯ an older message", "● An older answer.", "✻ Brewed for 20s · done 1:16 AM", RULE, prompt, RULE, FOOTER])


@pytest.fixture
def workdir():
    with tempfile.TemporaryDirectory() as directory:
        yield Path(directory)


def sends(fake) -> list[list[str]]:
    return [call for call in fake.calls if call[:2] == ["terminal", "send"]]


def seat(workdir, screen: str):
    """A bound, bootstrapped Producer whose idle nudge (10 s) is due at now=200."""
    g, fake, clock = harness(workdir, make_config())
    handle = fake.add("Producer", screen=screen)
    g.state["binding"] = {"handle": handle, "route": "", "startedAt": 90.0, "bootstrapped": True}
    g.tick(now=100.0)
    assert sends(fake) == []
    return g, fake, clock, handle


def late_draft(fake, handle: str, *, field: bool, row: bool) -> None:
    """The owner starts typing right after the free check, while the Guardian asks Orca whether an agent is there."""
    real = fake.__class__.__call__

    class Typing(fake.__class__):
        def __call__(self, *args, **kwargs):
            answer = real(self, *args, **kwargs)
            if args[:2] == ("terminal", "show") and _flag(args, "--terminal") == handle:
                if field:
                    self.drafts[handle] = DRAFT
                if row:
                    self.screens[handle] = claude("❯\u00a0" + DRAFT)
            return answer

    fake.__class__ = Typing


# ------------------------------------------------------------------ the control
def test_an_empty_composer_still_gets_the_nudge(workdir):
    g, fake, _clock, _handle = seat(workdir, claude())
    g.tick(now=200.0)
    assert len(_nudges(fake)) == 1, "the control: with nothing typed the idle nudge goes out"


# ------------------------------------------------------------------ typed between the check and the paste
@pytest.mark.parametrize("field,row", [(True, False), (False, True), (True, True)])
def test_r6a_a_draft_typed_after_the_check_is_never_joined(workdir, field, row):
    g, fake, _clock, handle = seat(workdir, claude())
    late_draft(fake, handle, field=field, row=row)
    g.tick(now=200.0)
    assert sends(fake) == [], "text or Enter went into the owner's half-written message"
    assert any(action["kind"] == "draft-preserved" for action in g.actions)


@pytest.mark.parametrize("typed", ["wake", "rc", "dialog", "lead"])
def test_r6a_holds_for_every_text_the_guardian_types(workdir, typed):
    g, fake, _clock, handle = seat(workdir, claude())
    late_draft(fake, handle, field=False, row=True)
    row = fake.terminals[0]
    if typed == "wake":
        g.state["sleeping"][handle] = {"kind": "worker", "wakeAt": 1.0}
        assert g._wake(handle, "worker", 200.0) is False
        assert handle in g.state["sleeping"], "a wake that was not typed is still owed"
    elif typed == "rc":
        g._rc_type(handle, row, "producer", 200.0)
        assert handle not in g.state["remoteControl"], "a line that was not typed is not recorded as typed"
    elif typed == "dialog":
        fake.screens[handle] = "connection lost\n" + claude()
        g._view_cache.clear()
        g._fix_dialogs([row], handle, 200.0)
    else:
        assert g._lead_say(handle, "content", "2 deliveries waiting", "delivery", 200.0) is False
        assert g.lead_nudged == {}
    assert sends(fake) == []


# ------------------------------------------------------------------ Orca without a draft field
def test_r6b_a_draft_only_the_screen_shows_stops_every_nudge_and_the_rotation_ask(workdir):
    g, fake, _clock, handle = seat(workdir, claude("❯\u00a0" + DRAFT))
    assert fake.drafts == {}, "Orca reports no draft: the screen is the only witness"
    assert g._composer_free(handle) is False
    for now in (200.0, 900.0, 1800.0):
        g.tick(now=now)
    assert g._ask_rotate(handle) is False
    assert sends(fake) == []
    fake.screens[handle] = claude()
    g.tick(now=2700.0)
    g.tick(now=2800.0)
    assert len(_nudges(fake)) == 1, "the nudge comes once the owner has sent or cleared the line"


@pytest.mark.parametrize("prompt,free", [
    ("❯", True),
    ("❯\u00a0", True),
    ("❯ Try \"how does <filepath> work?\"", True),           # Claude Code's own placeholder on a new session
    ("❯ half a word", False),
    ("❯\u00a0\n  the first line is still empty", False),       # Shift+Enter first, text below
    ("! ls", False),                                            # shell mode: a nudge would run as a command
    ("!", False),
    ("❯ Try \"it\" yourself", False),
])
def test_the_prompt_row_decides_when_orca_reports_no_draft(workdir, prompt, free):
    g, _fake, _clock, handle = seat(workdir, claude(prompt))
    assert g._composer_free(handle) is free


def test_the_brief_waits_for_the_owner_in_a_fresh_tab_and_then_goes_out(workdir):
    g, fake, _clock = harness(workdir, make_config())
    handle = fake.add("Producer", screen=claude("❯ " + DRAFT))
    g.state["binding"] = {"handle": handle, "route": "", "startedAt": 90.0, "bootstrapped": False}
    for now in (100.0, 160.0, 220.0, 280.0, 340.0):
        assert g._ensure_bootstrapped(now) is False
    assert sends(fake) == [], "the brief was pasted onto, or Enter pressed over, the owner's text"
    assert g.binding["bootstrapAttempts"] == 0, "waiting for the owner spends no attempt"
    fake.screens[handle] = claude()
    assert g._ensure_bootstrapped(400.0) is True


def test_a_brief_stuck_in_the_composer_is_submitted_not_pasted_twice(workdir):
    g, fake, _clock = harness(workdir, make_config())
    handle = fake.add("Producer", screen=claude())
    g.state["binding"] = {"handle": handle, "route": "", "startedAt": 90.0, "bootstrapped": False}
    fake.swallow_enter = True
    assert g._ensure_bootstrapped(100.0) is False
    fake.swallow_enter = False
    assert g._ensure_bootstrapped(200.0) is True
    assert len([call for call in sends(fake) if "--text" in call]) == 1


def test_the_codex_path_keeps_its_own_receipts(workdir):
    g, fake, handle = _codex_seat(workdir)
    fake.screens[handle] = CODEX_FREE
    g._type_checked(handle, "GUARDIAN: check")
    assert [call[-3:] for call in sends(fake)] == [["--enter", "--wait-submit", "5"]], "one atomic prompt, as before"


# ------------------------------------------------------------------ 10 minutes after an owner message
@pytest.fixture
def prompt_hook(workdir, monkeypatch):
    """Submit a prompt the way Claude Code does: `hooks.py owner-message` inside the bound Producer tab."""
    monkeypatch.setattr(hooks, "OWNER_PAGE", workdir / "OWNER_LAST_MESSAGES.md")
    monkeypatch.setattr(hooks, "STATUS_FILE", workdir / "hooks-status.json")
    monkeypatch.setattr(hooks.paths, "RUNTIME", workdir)
    monkeypatch.setattr(hooks.paths, "SUPERVISOR", workdir / "producer-supervisor.json")

    def submit(handle: str, prompt: str, at: float, session: str = "s1") -> None:
        monkeypatch.setenv("ORCA_TERMINAL_HANDLE", handle)
        monkeypatch.setattr(hooks, "read_payload", lambda: {"prompt": prompt, "session_id": session})
        monkeypatch.setattr(hooks, "epoch", lambda: at)
        assert hooks.command_owner_message() == 0

    return submit


def test_nudges_wait_ten_minutes_after_an_owner_message(workdir, prompt_hook):
    g, fake, _clock, handle = seat(workdir, claude())
    prompt_hook(handle, "why is the button green?", 150.0)
    for now in (200.0, 500.0, 749.0):
        g.tick(now=now)
        assert sends(fake) == [], f"a nudge went out {now - 150.0:.0f} s after the owner's message"
    g.tick(now=751.0)
    assert len(_nudges(fake)) == 1


@pytest.mark.parametrize("prompt", [
    "GUARDIAN: autonomy ON and you look idle. Check the mailbox.",
    '<pasted_content id="1f">\nGUARDIAN: 3 actionable mailbox entries unhandled for 4 min\n</pasted_content>',
    "[Guardian] BACKUP: extreme failed", "ROTATE NOW: commit HANDOVER", "continue — the limit reset; resume",
    "You have 2 orchestration messages. Run `orca-ide orchestration check`", "<task-notification>done</task-notification>",
])
def test_a_machine_prompt_is_not_an_owner_message(workdir, prompt_hook, prompt):
    g, fake, _clock, handle = seat(workdir, claude())
    prompt_hook(handle, prompt, 150.0)
    g.tick(now=200.0)
    assert len(_nudges(fake)) == 1, "the Guardian's own text must not silence the Guardian"


def test_a_message_in_a_worker_tab_or_a_broken_stamp_holds_nothing(workdir, prompt_hook):
    g, fake, _clock, handle = seat(workdir, claude())
    prompt_hook("term_worker", "a launch note", 150.0)
    assert not hooks.turn_stamp_file(workdir, "term_worker").exists()
    assert hooks.turn_stamp_file(workdir, "../escape") is None
    stamp = hooks.turn_stamp_file(workdir, handle)
    stamp.parent.mkdir(parents=True, exist_ok=True)
    for text in ("{", "[]", json.dumps({"ownerAt": "soon"}), json.dumps({"ownerAt": 9e9})):
        stamp.write_text(text, encoding="utf-8")
        assert g._can_nudge(handle, 200.0, 60.0) is True, text
    g.tick(now=200.0)
    assert len(_nudges(fake)) == 1
