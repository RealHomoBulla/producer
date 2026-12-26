r"""Rows written before the field existed have no ``inferred`` key and must render as they always did."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

import unanswered

QUESTION = "Which colour should the lesson-close bar use?"


@pytest.fixture
def register(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(unanswered.paths, "owner_language", lambda: "en")
    monkeypatch.setattr(unanswered, "STATE", tmp_path / "state" / "UNANSWERED_STATE.json")
    monkeypatch.setattr(unanswered, "PAGE", tmp_path / "UNANSWERED.md")
    monkeypatch.setattr(unanswered, "PROJECT", project)
    return tmp_path


def _add(question: str = QUESTION) -> None:
    values = dict(question=question, blocks="", cost="", priority="P2", at=None, session=None,
                  supersedes=False, supersedes_reason=None, gate_false_positive=False,
                  gate_false_positive_reason=None)
    assert unanswered.command_add(argparse.Namespace(**values)) == 0


def _row() -> dict:
    return json.loads(unanswered.STATE.read_text(encoding="utf-8"))["rows"][0]


def test_an_answered_close_that_quotes_him_is_recorded(register, capsys):
    _add()
    capsys.readouterr()
    rc = unanswered.main(["close", "--id", "U001", "--reason",
                          "Owner: «делаем тёмную полосу» — that settles it"])
    out = capsys.readouterr().out

    assert rc == 0, out
    assert "U001 -> answered" in out
    row = _row()
    assert row["status"] == "answered"
    assert row["inferred"] is False
    page = unanswered.PAGE.read_text(encoding="utf-8")
    assert "answered" in page
    assert "inferred" not in page


def test_an_answered_close_without_his_words_is_refused_and_writes_nothing(register, capsys):
    """The bug itself: no quote, no answer. Exit 1, the register byte-identical."""
    _add()
    before_state = unanswered.STATE.read_bytes()
    before_page = unanswered.PAGE.read_bytes()
    capsys.readouterr()

    rc = unanswered.main(["close", "--id", "U001", "--reason", "he probably wants the dark bar"])
    out = capsys.readouterr().out

    assert rc == 1, out
    assert "quote" in out and "--stale" in out
    assert len(out.strip().splitlines()) == 1, "one line, telling the caller what to do instead"
    assert unanswered.STATE.read_bytes() == before_state
    assert unanswered.PAGE.read_bytes() == before_page


def test_a_one_character_quote_is_not_his_words(register, capsys):
    _add()
    capsys.readouterr()
    assert unanswered.main(["close", "--id", "U001", "--reason", "he said «»"]) == 1
    assert unanswered.main(["close", "--id", "U001", "--reason", "he said «x»"]) == 1
    assert _row()["status"] == "open"


def test_a_stale_close_without_his_words_is_recorded_as_inferred(register, capsys):
    """Stale is allowed unquoted, but the row must confess that nobody asked him."""
    _add()
    capsys.readouterr()
    assert unanswered.main(["close", "--id", "U001", "--stale", "--reason",
                            "superseded by the new close-bar brief"]) == 0

    row = _row()
    assert row["status"] == "stale"
    assert row["inferred"] is True
    page = unanswered.PAGE.read_text(encoding="utf-8")
    assert "no longer relevant (inferred)" in page
    assert "| answered |" not in page


def test_a_stale_close_that_quotes_him_is_not_inferred(register, capsys):
    """He really did say it stopped mattering: plain stale, no inferred mark."""
    _add()
    capsys.readouterr()
    assert unanswered.main(["close", "--id", "U001", "--stale", "--reason",
                            "Owner: «это уже неважно»"]) == 0

    row = _row()
    assert row["status"] == "stale"
    assert row["inferred"] is False
    page = unanswered.PAGE.read_text(encoding="utf-8")
    assert "no longer relevant (inferred)" not in page
    assert "| no longer relevant |" in page


def test_a_row_closed_before_the_field_existed_still_reads_as_plain_stale(register):
    """Requirement 3: history is not rewritten — no `inferred` key, no new word on his page."""
    _add()
    state = unanswered.load()
    row = state["rows"][0]
    row.update(status="stale", closed_at="2026-11-20T10:00:00+00:00", reason="устарело")
    assert "inferred" not in row
    unanswered.save(state)
    unanswered.render()

    page = unanswered.PAGE.read_text(encoding="utf-8")
    assert "| no longer relevant |" in page
    assert "inferred" not in page


def test_a_one_letter_blitz_answer_counts_as_his_words():
    """A one-letter answer («А») is a quote too."""
    import unanswered as u
    assert u.quotes_him("Owner said «А» in BLITZ3 Q1")
    assert u.quotes_him('he wrote "b"')
    assert not u.quotes_him("Owner said «я»")
    assert not u.quotes_him("no quote at all")
