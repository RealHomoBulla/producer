"""The space switch: with it off nothing changes for us, with it on the three owned paths move.

A collaborator's own Producer must not append to the owner's
queue, TODO or question list. The switch is local and never committed — `PRODUCER_SPACE`, then
`.runtime/space`, then `[project] space` in producer.toml; unset means the owner's own space.
Only the queue, the TODO and the questions move: everything else stays where it was.
"""
from __future__ import annotations

import json

import pytest

import guardian
import paths
import unanswered


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A throwaway project root: no producer.toml, no `.runtime/space`, switch unset."""
    root = tmp_path / "project"
    (root / "work").mkdir(parents=True)
    monkeypatch.setattr(paths, "PROJECT", root)
    monkeypatch.setattr(paths, "RUNTIME", root / ".runtime")
    monkeypatch.setattr(paths, "WORK", root / "work")
    monkeypatch.setattr(paths, "AGENTS", root / "work" / "agents")
    monkeypatch.setattr(paths, "AGENT_REGISTERS", root / "work" / "agents" / "registers")
    monkeypatch.setattr(paths, "AGENT_STATE", root / "work" / "agents" / "state")
    monkeypatch.setattr(paths, "SPACE_FILE", root / ".runtime" / "space")
    monkeypatch.setattr(paths, "UNANSWERED_STATE", root / "work" / "agents" / "state" / "UNANSWERED_STATE.json")
    monkeypatch.setattr(paths, "UNANSWERED_PAGE", root / "work" / "UNANSWERED.md")
    monkeypatch.delenv(paths.SPACE_ENV, raising=False)
    return root


def test_with_the_switch_off_every_path_is_the_owners_own(project):
    assert paths.active_space() == "owner"
    assert paths.space_root() is None
    assert paths.todo_register() == project / "work/agents/registers/TODO.md"
    assert paths.open_register() == project / "work/agents/registers/OPEN.md"
    assert paths.worker_queue() == project / "work/agents/registers/WORKER_QUEUE.jsonl"
    assert paths.unanswered_state() == project / "work/agents/state/UNANSWERED_STATE.json"
    assert paths.unanswered_page() == project / "work/UNANSWERED.md"


def test_a_local_file_switch_moves_the_queue_the_todo_and_the_questions(project):
    space_file = project / ".runtime" / "space"
    space_file.parent.mkdir(parents=True)
    space_file.write_text("guest\n", encoding="utf-8")
    assert paths.active_space() == "guest"
    assert paths.space_root() == project / "work/guest"
    assert paths.todo_register() == project / "work/guest/TODO.md"
    assert paths.open_register() == project / "work/guest/OPEN.md"
    assert paths.worker_queue() == project / "work/guest/WORKER_QUEUE.jsonl"
    assert paths.unanswered_state() == project / "work/guest/UNANSWERED_STATE.json"
    assert paths.unanswered_page() == project / "work/guest/UNANSWERED.md"


def test_the_environment_wins_over_the_file(project, monkeypatch):
    space_file = project / ".runtime" / "space"
    space_file.parent.mkdir(parents=True)
    space_file.write_text("guest", encoding="utf-8")
    monkeypatch.setenv(paths.SPACE_ENV, "owner")
    assert paths.active_space() == "owner"
    assert paths.space_root() is None


def test_a_value_that_is_a_path_is_refused(project, monkeypatch):
    for junk in ("..", "guest/../../x", "a b", ""):
        monkeypatch.setenv(paths.SPACE_ENV, junk)
        assert paths.active_space() == "owner", junk


def test_producer_toml_can_carry_the_switch_too(project, monkeypatch):
    (project / "producer.toml").write_text('[project]\nname = "demo"\nspace = "guest"\n',
                                           encoding="utf-8")
    assert paths.active_space() == "guest"
    # ... and the environment still wins over it
    monkeypatch.setenv(paths.SPACE_ENV, "owner")
    assert paths.active_space() == "owner"


def test_guardian_reads_the_queue_from_the_active_space(project, monkeypatch):
    assert guardian.worker_queue_path(project) == project / "work/agents/registers/WORKER_QUEUE.jsonl"
    monkeypatch.setenv(paths.SPACE_ENV, "guest")
    assert guardian.worker_queue_path(project) == project / "work/guest/WORKER_QUEUE.jsonl"


def test_unanswered_writes_its_state_and_page_into_the_guest_space(project, monkeypatch):
    monkeypatch.setenv(paths.SPACE_ENV, "guest")
    monkeypatch.setattr(unanswered, "PROJECT", project)
    assert unanswered.STATE == project / "work/guest/UNANSWERED_STATE.json"
    assert unanswered.PAGE == project / "work/guest/UNANSWERED.md"
    unanswered.save({"rows": [{"id": "U001", "question": "where do I write?", "status": "open",
                               "priority": "P2", "asked_at": "2026-12-19T00:00:00+00:00",
                               "blocks": "", "cost": "", "session": "", "supersedes": False}]})
    assert json.loads((project / "work/guest/UNANSWERED_STATE.json").read_text(encoding="utf-8"))
    unanswered.render()
    page = (project / "work/guest/UNANSWERED.md").read_text(encoding="utf-8")
    assert "where do I write?" in page
    assert not (project / "work/agents/state/UNANSWERED_STATE.json").exists()
