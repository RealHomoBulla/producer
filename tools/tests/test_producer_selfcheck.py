"""Proof that commitments survive a Producer turn and stay separate from questions."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import blitz
import guardian
import producer_selfcheck as promises
import state_io
import unanswered


def test_commitment_lifecycle_and_sweep(tmp_path, monkeypatch):
    state = tmp_path / "promises.json"
    page = tmp_path / "promises.md"
    monkeypatch.setattr(promises, "STATE", state)
    monkeypatch.setattr(promises, "PAGE", page)
    monkeypatch.setattr(promises.paths, "owner_language", lambda: "ru")
    assert promises.due(promises.load(), 0)
    assert promises.main(["add", "--id", "PANEL", "--what", "Unify panels", "--step", "Source"]) == 0
    assert promises.main(["add", "--id", "PANEL", "--what", "Unify panels", "--step", "Browser"]) == 0
    assert len(promises.load()["rows"]) == 1
    assert "| PANEL | Unify panels | Browser |" in page.read_text()
    assert promises.main(["sweep"]) == 0
    stamp = promises.load()["lastSweep"]
    assert not promises.due(promises.load(), stamp + promises.SWEEP_SECONDS - 1)
    assert promises.due(promises.load(), stamp + promises.SWEEP_SECONDS)
    assert promises.main(["close", "--id", "PANEL", "--evidence", "Exact build and browser check"]) == 0
    assert "| PANEL | Выполнено | Exact build and browser check |" in page.read_text()
    assert "0 open" in promises.status()


def test_amend_repoints_closed_evidence_and_keeps_the_old_reading(tmp_path, monkeypatch):
    """A closed row's pointer can be corrected; the reading it replaces stays in the row."""
    state = tmp_path / "promises.json"
    page = tmp_path / "promises.md"
    monkeypatch.setattr(promises, "STATE", state)
    monkeypatch.setattr(promises, "PAGE", page)
    monkeypatch.setattr(promises.paths, "owner_language", lambda: "ru")
    assert promises.main(["add", "--id", "PANEL", "--what", "Unify panels", "--step", "Source"]) == 0
    # open rows are closed, never amended: their evidence is not written yet
    with pytest.raises(SystemExit) as refusal:
        promises.main(["amend", "--id", "PANEL", "--evidence", "a5ed2343d7"])
    assert refusal.value.code == 2
    assert "evidence" not in promises.load()["rows"][0]
    with pytest.raises(SystemExit):
        promises.main(["amend", "--id", "NO-SUCH-ROW", "--evidence", "a5ed2343d7"])
    assert promises.main(["close", "--id", "PANEL", "--evidence", "second read dec3f618bf"]) == 0
    assert promises.main(["amend", "--id", "PANEL", "--evidence", "a5ed2343d7"]) == 0
    row = promises.load()["rows"][0]
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    assert row["status"] == "done"
    assert row["evidence"] == f"a5ed2343d7 · amended {today}: was second read dec3f618bf"
    assert "| PANEL | Выполнено | a5ed2343d7 · amended" in page.read_text()
    # a second correction keeps the whole chain and never re-appends the same pointer
    assert promises.main(["amend", "--id", "PANEL", "--evidence", "1a95829ae7"]) == 0
    assert promises.load()["rows"][0]["evidence"] == (
        f"1a95829ae7 · amended {today}: was a5ed2343d7 · amended {today}: was second read dec3f618bf"
    )
    assert promises.main(["amend", "--id", "PANEL", "--evidence", "1a95829ae7"]) == 0
    assert promises.load()["rows"][0]["evidence"].count("amended") == 2


def test_invalid_state_is_not_replaced(tmp_path, monkeypatch):
    state = tmp_path / "promises.json"
    state.write_text('{"rows":null}')
    monkeypatch.setattr(promises, "STATE", state)
    assert promises.main(["sweep"]) == 2
    assert state.read_text() == '{"rows":null}'


def test_guardian_audits_with_free_composer_and_throttles(tmp_path, monkeypatch):
    state = tmp_path / promises.STATE.relative_to(promises.paths.PROJECT)
    state_io.save_json(state, {"rows": [], "lastSweep": 0})
    sent = []
    g = SimpleNamespace(
        project=tmp_path, promise_nudged_at=None, nudged_at={},
        _can_nudge=lambda *_: True, _composer_free=lambda *_: False,
        _type_checked=lambda _, text: sent.append(text) or True, _action=lambda *args, **kwargs: None,
    )
    now = promises.SWEEP_SECONDS
    assert not guardian.Guardian._promise_nudge(g, "producer", now)
    g._composer_free = lambda *_: True
    assert guardian.Guardian._promise_nudge(g, "producer", now)
    assert not guardian.Guardian._promise_nudge(g, "producer", now + 1)
    assert len(sent) == 1 and "producer_selfcheck.py sweep" in sent[0]
    state_io.save_json(state, {"rows": [], "lastSweep": now + 1})
    assert not guardian.Guardian._promise_nudge(g, "producer", now * 2)


def test_guardian_does_not_count_an_unconfirmed_nudge(tmp_path):
    state = tmp_path / promises.STATE.relative_to(promises.paths.PROJECT)
    state_io.save_json(state, {"rows": [], "lastSweep": 0})
    sent = []
    g = SimpleNamespace(
        project=tmp_path, promise_nudged_at=None, nudged_at={},
        _can_nudge=lambda *_: True, _composer_free=lambda *_: True,
        _type_checked=lambda _, text: sent.append(text) or False, _action=lambda *args, **kwargs: None,
    )
    now = promises.SWEEP_SECONDS
    assert not guardian.Guardian._promise_nudge(g, "producer", now)
    assert len(sent) == 1
    assert g.promise_nudged_at is None
    assert g.nudged_at == {}


def test_blitz_ready_carries_only_open_owner_questions(tmp_path, monkeypatch):
    monkeypatch.setattr(blitz, "REGISTERS", tmp_path)
    monkeypatch.setattr(unanswered, "load", lambda: {"rows": [
        {"id": "U100", "status": "open", "priority": "P1", "question": "Which route?", "blocks": "Release"},
        {"id": "U101", "status": "answered", "priority": "P0", "question": "Already decided", "blocks": ""},
    ]})
    template = tmp_path / "BLITZ_READY_TEMPLATE.md"
    template.write_text("# Blitz <N>\n")
    assert blitz.main(["--registers", str(tmp_path), "new"]) == 0
    ready = (tmp_path / "BLITZ1_READY.md").read_text()
    assert "| U100 | Which route? | Release |" in ready
    assert "U101" not in ready
