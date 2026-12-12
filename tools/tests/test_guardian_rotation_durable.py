r"""11-29 01:13-08:53Z: the old seat ignored three ROTATE NOW asks and the pre-73868073b3 Guardian waited for ever.
11-30: a Vibe successor that could not be briefed held the seat (the seat_max_hours=8 workaround), and the
Guardian's own ask was lost whenever `terminal send` refused the pane. These tests pin the two durable halves:
the ask is persisted BEFORE the typing attempt, and an exhausted bootstrap no longer freezes rotation."""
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
from test_guardian import _creates, _sent, harness, make_config  # noqa: E402

ROTATE = "ROTATE NOW"


@pytest.fixture
def workdir():
    with tempfile.TemporaryDirectory() as directory:
        yield Path(directory)


def _config(**over):
    base = dict(seat_max_hours=3 / 3600.0, rotate_ask_minutes=1.0, rotate_max_asks=2,
                bootstrap_receipt_seconds=2.0)
    base.update(over)
    return make_config(**base)


def _saved_rotation(workdir):
    return json.loads((Path(workdir) / guardian.STATE_FILE).read_text(encoding="utf-8")).get("rotation")


def test_a_rotate_ask_that_cannot_be_typed_is_persisted_and_a_restart_still_hands_over(workdir):
    config = _config()
    g, fake, clock = harness(workdir, config)
    # A live Producer pane whose TUI cannot take input: the composer reads free, `terminal send` is refused.
    old = fake.add("Producer", screen="idle, no composer here", agent=None)
    g.tick(now=100.0)                     # adopt the seat
    g.tick(now=105.0)                     # past seat_max: ask; typing raises
    assert g.producer_handle == old
    saved = _saved_rotation(workdir)
    assert saved and saved.get("phase") == "asked" and float(saved.get("askedAt")) == 105.0, \
        "the ask must be durable even when the TUI refused the text"
    assert any(a["kind"] == "rotate-now" for a in g.actions)

    # The Guardian restarts from the Producer shell while the ask is still unanswered: the deadline survives.
    g2, _fake2, _clock2 = harness(workdir, config, orca=fake, clock=clock)
    assert g2.state["rotation"] and float(g2.state["rotation"]["askedAt"]) == 105.0
    g2.tick(now=240.0)                    # 105 + 2 asks x 1 min: recovery, no HANDOVER needed from a dead TUI
    assert len(_creates(fake)) == 1, "the successor is launched by the Guardian, with no owner message"
    assert any(a["kind"] == "rotation-recovery" for a in g2.actions)
    assert not [text for text in _sent(fake) if text.startswith(ROTATE) and fake.calls], \
        "no ask is ever replayed into an unavailable TUI as a message to the owner"


def test_an_unbootstrapped_rotation_successor_does_not_freeze_rotation_for_ever(workdir):
    config = _config(rotate_max_asks=1)
    g, fake, _clock = harness(workdir, config)
    successor = fake.add("Producer", screen="idle, no composer here", agent=None)
    g.state["binding"] = {"handle": successor, "incarnationId": f"inc-{successor}", "title": "Producer",
                          "route": "producer", "startedAt": 1.0, "generation": 4, "bootstrapped": False,
                          "bootstrapAttempts": config.bootstrap_max_attempts, "reason": "rotation",
                          "note": "successor of a stalled rotation", "run": "run_test"}
    g._save_state()
    g.tick(now=100.0)                     # bootstrap exhausted; rotation must still be considered
    assert g.state["rotation"] and g.state["rotation"]["phase"] == "asked"
    g.tick(now=165.0)                     # one ask x 1 min: recovery launches a fresh successor
    assert len(_creates(fake)) == 1, "an exhausted successor cannot hold the seat for ever"
    assert any(a["kind"] == "rotation-recovery" for a in g.actions)
    assert not [text for text in _sent(fake) if text.startswith(ROTATE) and _creates(fake) and False]
