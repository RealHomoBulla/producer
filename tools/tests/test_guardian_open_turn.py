"""Rotation does not close the old Producer while it is answering.

An old seat ran a command 13 s after the owner's message and was closed 10 s later; one close in nine hit an open turn.
«Open» comes from the prompt and stop hooks of that very tab, never from its screen. The stamps here are written by the
real hook commands; FakeOrca and scratch files only.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import guardian  # noqa: E402
import hooks  # noqa: E402
from test_guardian import _closes, harness, make_config, write_handover  # noqa: E402

SCREEN = "● Earlier answer.\n" + "─" * 40 + "\n❯\u00a0\n" + "─" * 40 + "\n  ⏵⏵ bypass permissions on (shift+tab to cycle)"
T0 = 1000.0


@pytest.fixture
def workdir():
    with tempfile.TemporaryDirectory() as directory:
        yield Path(directory)


@pytest.fixture
def rotated(workdir, monkeypatch):
    """The successor is up, HANDOVER is committed, the old tab waits to be closed. Returns (guardian, fake, old, hook)."""
    g, fake, _clock = harness(workdir, make_config(), start=T0)
    old, new = fake.add("Producer", screen=SCREEN), fake.add("Producer", screen=SCREEN)
    write_handover(g, T0 - 50.0)
    monkeypatch.setattr(hooks, "OWNER_PAGE", workdir / "OWNER_LAST_MESSAGES.md")
    monkeypatch.setattr(hooks, "STATUS_FILE", workdir / "hooks-status.json")
    monkeypatch.setattr(hooks.paths, "RUNTIME", workdir)
    monkeypatch.setattr(hooks.paths, "SUPERVISOR", workdir / "producer-supervisor.json")

    def bind(handle: str) -> None:
        g.state["binding"] = {"handle": handle, "route": "", "startedAt": T0 - 40.0, "bootstrapped": True, "generation": 2}
        g._save_state()

    def hook(event: str, at: float, *, handle: str = old, session: str = "s1", prompt: str = "why is it green?") -> None:
        monkeypatch.setenv("ORCA_TERMINAL_HANDLE", handle)
        monkeypatch.setattr(hooks, "epoch", lambda: at)
        monkeypatch.setattr(hooks, "read_payload", lambda: {"prompt": prompt, "session_id": session})
        assert (hooks.command_owner_message if event == "prompt" else hooks.command_stop_guard)() == 0

    bind(old)
    hook("prompt", T0 - 600.0, prompt="ROTATE NOW: commit HANDOVER")  # the seat's own turns, while it was the bound one
    hook("stop", T0 - 60.0)
    bind(new)
    g.state["pendingClose"] = [{"handle": old, "since": T0 - 100.0, "needProof": True}]
    return g, fake, old, hook


def closed(fake) -> int:
    return len(_closes(fake))


def test_the_tab_stays_while_its_turn_is_open_and_closes_once_after_the_stop(rotated):
    g, fake, old, hook = rotated
    hook("prompt", T0 - 23.0)
    g.tick(now=T0)
    g.tick(now=T0 + 300.0)
    assert closed(fake) == 0, "the old Producer was closed while it was answering the owner"
    assert g.state["pendingClose"][0]["handle"] == old, "the close is still owed"
    hook("stop", T0 + 310.0)
    g.tick(now=T0 + 320.0)
    assert closed(fake) == 1
    assert sum(action["kind"] == "rotate-close" for action in g.actions) == 1
    g.tick(now=T0 + 330.0)
    assert g.state["pendingClose"] == []
    assert not hooks.turn_stamp_file(g.runtime, old).exists(), "the stamp goes with the tab"


def test_a_closed_turn_does_not_hold_the_tab(rotated):
    g, fake, _old, _hook = rotated
    g.tick(now=T0)
    assert closed(fake) == 1


def test_a_missing_stamp_closes_as_before(rotated):
    g, fake, old, _hook = rotated
    hooks.turn_stamp_file(g.runtime, old).unlink()
    g.tick(now=T0)
    assert closed(fake) == 1


@pytest.mark.parametrize("text", ["{", "[]", '{"open": 5}', '{"open": {"s1": "soon"}}', '{"open": {"s1": 9e9}}'])
def test_an_unreadable_stamp_closes_as_before(rotated, text):
    g, fake, old, _hook = rotated
    hooks.turn_stamp_file(g.runtime, old).write_text(text, encoding="utf-8")
    g.tick(now=T0)
    assert closed(fake) == 1


def test_a_stale_stamp_closes_as_before(rotated):
    """Esc ends a turn without a Stop hook: an old open stamp proves nothing."""
    g, fake, _old, hook = rotated
    hook("prompt", T0 - 3601.0)  # an hour, by number: the mutant moves the constant
    g.tick(now=T0)
    assert closed(fake) == 1


def test_an_open_turn_holds_the_tab_for_twenty_minutes_at_most(rotated):
    g, fake, _old, hook = rotated
    hook("prompt", T0 - 5.0)
    g.tick(now=T0)
    g.tick(now=T0 + 1199.0)
    assert closed(fake) == 0
    g.tick(now=T0 + 1201.0)
    assert closed(fake) == 1
    assert any(action["kind"] == "incident-close-turn-cap" for action in g.actions)


def test_the_twenty_minutes_survive_a_guardian_restart(rotated, workdir):
    g, fake, _old, hook = rotated
    hook("prompt", T0 - 5.0)
    g.tick(now=T0)
    again, _fake, _clock = harness(workdir, make_config(), orca=fake, start=T0 + 600.0)
    again.tick(now=T0 + 600.0)
    assert closed(fake) == 0
    again.tick(now=T0 + 1201.0)
    assert closed(fake) == 1


def test_a_side_session_of_the_same_tab_does_not_end_the_owners_turn(rotated):
    """A command run by the seat can start its own `claude -p` with the same terminal handle."""
    g, fake, _old, hook = rotated
    hook("prompt", T0 - 20.0, session="s1")
    hook("prompt", T0 - 15.0, session="side")
    hook("stop", T0 - 10.0, session="side")
    g.tick(now=T0)
    assert closed(fake) == 0
    hook("stop", T0 + 5.0, session="s1")
    g.tick(now=T0 + 10.0)
    assert closed(fake) == 1
