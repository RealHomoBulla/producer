r"""`--gate-false-positive`: a dismissed gate is not a supersede (port of the Minecraft tool's U090 fix)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import ruling_gate
import unanswered

RULED_ROW = "| | 1.10 | ✅ РЕШЕНО 2026-09-07: делаем так |\n"
OPEN_ROW = "| | 1.20 | 🔴 открыто, ждёт владельца |\n"
FOUND_TOPIC = "Что делаем по §1.10?"
NOT_FOUND_TOPIC = "Что делаем по §1.20?"


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    register = project / "work" / "agents" / "registers" / "OPEN.md"
    register.parent.mkdir(parents=True)
    register.write_text("# OPEN\n\n| # | row | what it is |\n|---|---|---|\n" + RULED_ROW + OPEN_ROW,
                        encoding="utf-8")
    state = tmp_path / "UNANSWERED_STATE.json"
    page = tmp_path / "БЕЗ_ОТВЕТА.md"
    monkeypatch.setattr(unanswered.paths, "owner_language", lambda: "ru")
    monkeypatch.setattr(unanswered, "STATE", state)
    monkeypatch.setattr(unanswered, "PAGE", page)
    monkeypatch.setattr(unanswered, "PROJECT", project)
    return state, page


def read_state(state: Path) -> dict:
    return json.loads(state.read_text(encoding="utf-8"))


def test_the_fixture_really_produces_a_found_and_a_not_found_gate(sandbox):
    """Without this the four refusals below could pass for the wrong reason."""
    assert ruling_gate.check_ruling(text=FOUND_TOPIC, repo_path=unanswered.PROJECT).status == "FOUND"
    assert ruling_gate.check_ruling(text=NOT_FOUND_TOPIC, repo_path=unanswered.PROJECT).status == "NOT_FOUND"


def test_gate_false_positive_requires_its_own_reason(sandbox, capsys):
    """The flag without a reason records nothing (rc 2), exactly as `--supersedes` does."""
    state, _page = sandbox
    rc = unanswered.main(["add", "--question", FOUND_TOPIC, "--gate-false-positive"])
    assert rc == 2
    assert not state.exists(), "a validation failure must not append a row"
    assert "requires a non-empty --gate-false-positive-reason" in capsys.readouterr().out


def test_gate_false_positive_reason_requires_the_flag(sandbox, capsys):
    state, _page = sandbox
    rc = unanswered.main(["add", "--question", FOUND_TOPIC,
                          "--gate-false-positive-reason", "prose match"])
    assert rc == 2
    assert not state.exists()
    assert "requires --gate-false-positive" in capsys.readouterr().out


def test_gate_false_positive_is_mutually_exclusive_with_supersedes(sandbox, capsys):
    """A dismissed gate and a revisited ruling are different records; the tool refuses to guess."""
    state, _page = sandbox
    rc = unanswered.main(["add", "--question", FOUND_TOPIC,
                          "--supersedes", "--reason", "владелец передумал",
                          "--gate-false-positive", "--gate-false-positive-reason", "это проза"])
    assert rc == 2
    assert not state.exists()
    assert "mutually exclusive" in capsys.readouterr().out


def test_gate_false_positive_applies_only_to_a_found_gate(sandbox, capsys):
    """With the gate NOT_FOUND there is nothing to dismiss; the override is refused (rc 2)."""
    state, _page = sandbox
    rc = unanswered.main(["add", "--question", NOT_FOUND_TOPIC,
                          "--gate-false-positive", "--gate-false-positive-reason", "это проза"])
    assert rc == 2
    assert not state.exists()
    assert "applies only when the ruling gate returned FOUND" in capsys.readouterr().out


def test_gate_false_positive_dismisses_a_found_gate_and_records_its_reason(sandbox, capsys):
    """The fixed state: rc 0, its own field, its own warning line, no supersedes marking anywhere."""
    state, page = sandbox
    reason = "гейт поймал прозу, цитирующую открытый вопрос; рулинга по нему нет"

    rc = unanswered.main(["add", "--question", FOUND_TOPIC,
                          "--gate-false-positive", "--gate-false-positive-reason", reason])
    out = capsys.readouterr().out

    assert rc == 0, out
    row = read_state(state)["rows"][0]
    assert row["ruling_gate"] == "FOUND"
    assert row["gate_false_positive"] is True
    assert row["gate_false_positive_reason"] == reason
    assert row["supersedes"] is False
    assert row["supersedes_reason"] == ""
    assert "dismissed by --gate-false-positive" in out

    page_text = page.read_text(encoding="utf-8")
    assert f"Ложное срабатывание гейта: {reason}" in page_text
    assert "Supersedes" not in page_text, "a dismissed gate must not read as a revisited ruling"


def test_a_dismissed_gate_renders_on_the_owner_page_in_his_language(sandbox, monkeypatch):
    """The owner-facing line follows `owner_language` like every other cell on that page."""
    _state, page = sandbox
    monkeypatch.setattr(unanswered.paths, "owner_language", lambda: "en")
    assert unanswered.main(["add", "--question", FOUND_TOPIC, "--gate-false-positive",
                            "--gate-false-positive-reason", "prose quoting the open question"]) == 0
    assert "Gate false positive: prose quoting the open question" in page.read_text(encoding="utf-8")

    monkeypatch.setattr(unanswered.paths, "owner_language", lambda: "ru")
    unanswered.render()
    assert ("Ложное срабатывание гейта: prose quoting the open question"
            in page.read_text(encoding="utf-8"))


def test_an_open_row_carries_no_false_positive_fields(sandbox):
    """An ordinary NOT_FOUND row stays exactly as it was — the new keys default to off."""
    state, _page = sandbox
    assert unanswered.main(["add", "--question", NOT_FOUND_TOPIC]) == 0
    row = read_state(state)["rows"][0]
    assert row["gate_false_positive"] is False
    assert row["gate_false_positive_reason"] == ""
