"""The order tools on small invented repositories: each rule is broken once and must be named."""
from __future__ import annotations

import datetime as dt
import subprocess
import sys
from pathlib import Path

import pytest

import doc_check
import join_inputs
import order_check
import report_form_check
import report_life
import report_read
from _gitenv import clean_git_env

TODAY = dt.date(2026, 6, 30)
OLD = "work/agents/reports/ops/2026_05_01_LAMP.md"
NEW = "work/agents/reports/ops/2026_06_30_LAMP.md"
AREA = "work/agents/knowledge/lamp.md"
INDEX = "work/agents/knowledge/INDEX.md"
ROWS = "work/agents/registers/REPORTS.md"
GOOD = """# LAMP-1: the lamp answers in 0.2 s instead of 3
VERDICT: DONE. Nothing to do.
Task: LAMP-1, 2026-06-30, branch lamp from abc1234, asked by LAMP-SLOW

## Changed
The driver keeps the line open.
## Why
It opened a new line for each command.
## Proof
`python lamp.py --time`: 3.0 before, 0.2 now.
## Left
Nothing.
## Not tested
The old bulb.
"""


def git(root: Path, *args: str, day: str = "2026-06-30") -> str:
    env = clean_git_env() | {"GIT_AUTHOR_DATE": f"{day}T12:00:00", "GIT_COMMITTER_DATE": f"{day}T12:00:00"}
    done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(root), *args],
                          capture_output=True, text=True, env=env, check=True)
    return done.stdout.strip()


def put(root: Path, files: dict[str, str], day: str = "2026-06-30") -> None:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    git(root, "add", "--", *files)
    git(root, "commit", "-q", "-m", "files", day=day)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repository in order: one area, one old placed report."""
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    (tmp_path / "gitconfig").write_text("[user]\nname = t\nemail = t@example.invalid\n")
    monkeypatch.setattr(order_check.paths, "_section", lambda name: {})
    monkeypatch.setattr(join_inputs.paths, "archive_dir", lambda: tmp_path / "archive")
    put(root, {INDEX: "[lamp](lamp.md)\n", AREA: f"Answers in 0.2 s (`{OLD}`)\n", OLD: GOOD}, day="2026-05-01")
    return root


def kinds(root: Path) -> list[str]:
    return [line.split(":")[0] for line in order_check.check(root, TODAY, {})]


def test_a_repository_in_order_says_nothing(repo):
    assert order_check.check(repo, TODAY, {}) == []


@pytest.mark.parametrize("files, kind, words", [
    ({"AGENTS.md": "[gone](work/nowhere.md)\n"}, "dead", "work/nowhere.md"),
    ({"work/agents/reports/ops/2026_06_20_HEATER.md": GOOD}, "unplaced", "2026_06_20_HEATER.md"),
    ({"work/agents/reports/ops/NO_DATE.md": GOOD}, "unplaced", "NO_DATE.md"),
    ({"work/agents/knowledge/heater.md": "[me](heater.md)\n"}, "orphan", "heater.md"),
    ({AREA: f"`{OLD}`\n" * 301}, "heavy", "301 lines, cap 300"),
    ({OLD: "x\n" * 121}, "heavy", "121 lines, cap 120"),
    ({"AGENTS.md": "x" * (32 * 1024 + 1)}, "heavy", "every seat reads it whole"),
    ({"work/agents/reports/ops/LAMP/shot.png": "x" * (400 * 1024 + 1)}, "heavy", "shot.png: 400 KB"),
    ({"work/agents/registers/TODO.md": "x" * (64 * 1024 + 1)}, "register", "TODO.md: 64 KB"),
])
def test_each_disorder_is_named_once(repo, files, kind, words):
    put(repo, files)
    found = order_check.check(repo, TODAY, {})
    assert len(found) == 1 and found[0].startswith(kind + ":") and words in found[0]


def test_what_stands_exactly_at_its_cap_is_in_order(repo):
    put(repo, {AREA: f"`{OLD}`\n" * 300, OLD: "x\n" * 120, "AGENTS.md": "x" * (32 * 1024),
               "work/agents/reports/ops/LAMP/shot.png": "x" * (400 * 1024), "work/agents/registers/TODO.md": "x" * (64 * 1024)})
    assert kinds(repo) == []


def test_a_cap_comes_from_the_settings_and_an_odd_one_does_not_count(repo):
    put(repo, {AREA: f"`{OLD}`\n" * 11})
    assert len(order_check.check(repo, TODAY, {"page_lines": 10})) == 1
    assert order_check.check(repo, TODAY, {"page_lines": "ten"}) == order_check.check(repo, TODAY, {"page_lines": 0}) == []


@pytest.mark.parametrize("row, placed", [("routed-TODO", True), ("needs-triage", False)])
def test_a_row_of_the_register_places_a_report_unless_it_still_waits(repo, row, placed):
    report = "work/agents/reports/ops/2026_06_20_HEATER.md"
    put(repo, {report: GOOD, ROWS: f"| {report} | 2026-06-20 | hot | {row} | HEATER-2 |\n"})
    assert kinds(repo) == ([] if placed else ["unplaced"])


def test_a_young_report_and_one_nobody_committed_do_not_ring(repo):
    put(repo, {NEW: GOOD, "work/agents/reports/ops/2026_06_29_HEATER.md": GOOD})
    (repo / "work/agents/reports/ops/2026_06_01_DRAFT.md").write_text(GOOD)
    assert kinds(repo) == []


# ------------------------------------------------------------------ the form
@pytest.mark.parametrize("old, new, missing", [
    ("# LAMP-1: the lamp answers in 0.2 s instead of 3", "# Work on the lamp", "line 1"),
    ("VERDICT: DONE. Nothing", "VERDICT: GOOD. Nothing", "line 2"),
    ("Task: LAMP-1, 2026-06-30,", "Task: LAMP-1,", "line 3"),
    ("## Why\n", "", "`## Why`"),
    ("## Left\nNothing.", "## Left\n", "`## Left` is empty"),
    ("## Not tested\nThe old bulb.\n", "```\n## Not tested\nx\n```\n", "`## Not tested`"),
])
def test_the_form_names_the_line_that_is_missing(old, new, missing):
    assert report_form_check.judge(GOOD) == []
    found = report_form_check.judge(GOOD.replace(old, new))
    assert len(found) == 1 and missing in found[0]


def test_only_reports_from_the_first_day_of_the_form_are_judged(repo, monkeypatch, capsys):
    monkeypatch.setattr(order_check.paths, "_section", lambda name: {"form_since": "2026-06-01"})
    put(repo, {OLD: "old and shapeless\n", NEW: "new and shapeless\n", "work/agents/reports/ops/NO_DATE.md": GOOD})
    assert report_form_check.recent(repo) == [NEW, "work/agents/reports/ops/NO_DATE.md"]
    assert report_form_check.main([], repo) == 1
    assert report_form_check.main(["work/agents/reports/ops/NO_DATE.md"], repo) == 0
    assert report_form_check.main(["gone.md"], repo) == 2


# ------------------------------------------------------------------ the life of a report
def test_a_placed_old_report_leaves_and_every_page_still_opens_it(repo):
    assert report_life.may_leave(repo, TODAY) == [OLD]
    assert report_life.leave(repo, [OLD], "Authored-By: human") == 1
    assert not (repo / OLD).exists() and git(repo, "status", "--porcelain") == ""
    where, text = report_read.read(OLD, repo)
    assert where.startswith("history, commit") and text.decode() == GOOD
    assert doc_check.check(repo) == [] and kinds(repo) == []
    assert "Authored-By: human" in git(repo, "log", "-1", "--format=%B")


@pytest.mark.parametrize("files, why", [
    ({AREA: "Answers in 0.2 s\n"}, "no page names it"),
    ({AREA: f"[proof](../reports/ops/{Path(OLD).name})\n"}, "a link would die"),
    ({"work/agents/registers/TODO.md": f"- LAMP-2, see `{OLD}`\n"}, "an open row reads it"),
    ({"tools/tests/test_lamp.py": f"OPEN = '{Path(OLD).name}'\n"}, "a test reads it"),
    ({OLD.removesuffix(".md") + "/log.txt": "raw\n"}, "its evidence would be left alone"),
])
def test_a_report_somebody_needs_stays(repo, files, why):
    put(repo, files)
    assert report_life.may_leave(repo, TODAY) == [], why


def test_a_young_a_changed_and_an_uncopied_report_stay(repo, tmp_path):
    assert report_life.may_leave(repo, dt.date(2026, 5, 30)) == []
    assert report_life.may_leave(repo, dt.date(2026, 5, 31)) == [OLD]
    second = tmp_path / "second"
    assert report_life.may_leave(repo, TODAY, second) == []
    (second / OLD).parent.mkdir(parents=True)
    (second / OLD).write_text(GOOD + "other\n")
    assert report_life.may_leave(repo, TODAY, second) == []
    (second / OLD).write_text(GOOD)
    assert report_life.may_leave(repo, TODAY, second) == [OLD]
    (repo / OLD).write_text("edited\n")
    assert report_life.may_leave(repo, TODAY) == []


def test_a_refused_commit_puts_the_files_back(repo):
    hook = repo / ".git/hooks/commit-msg"
    hook.write_text("#!/bin/sh\necho no >&2\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(RuntimeError, match="the files are back") as raised:
        report_life.leave(repo, [OLD], "x")
    assert "nothing was removed" in str(raised.value)
    assert (repo / OLD).read_text() == GOOD and git(repo, "status", "--porcelain") == ""


def test_reading_never_leaves_the_reports_folder(repo):
    put(repo, {"secret.md": "key"})
    assert report_read.read("work/agents/reports/../../../secret.md", repo) is None
    assert report_read.read("secret.md", repo) is None
    assert report_read.read(OLD, repo) == ("tree", GOOD.encode())


def test_a_report_that_never_was_is_still_a_dead_reference(repo):
    put(repo, {AREA: f"`{OLD}` and `work/agents/reports/ops/2026_01_01_NEVER.md`\n"})
    assert [line for line in doc_check.check(repo) if "NEVER" in line] and len(doc_check.check(repo)) == 1


# ------------------------------------------------------------------ finished branches
def branch(root: Path, name: str, day: str = "2026-06-01") -> None:
    git(root, "switch", "-q", "-c", name)
    put(root, {f"{name}.txt": name}, day=day)
    git(root, "switch", "-q", "main")


def test_a_branch_nobody_named_is_named(repo):
    branch(repo, "lamp-fast")
    branch(repo, "lamp-young", day="2026-06-29")
    found = join_inputs.check(repo, TODAY)
    assert len(found) == 1 and "lamp-fast" in found[0] and "in no row" in found[0]
    assert kinds(repo) == ["branch"]


def test_the_rows_are_held_against_git(repo):
    branch(repo, "lamp-fast")
    assert join_inputs.main(["add", "lamp-fast", "--note", "read | joined next"], repo) == 0
    assert "is still not on main" in join_inputs.check(repo, TODAY)[0]
    assert join_inputs.check(repo, dt.date(2026, 6, 2)) == []
    assert join_inputs.main(["set", "lamp-fast", "WAITS"], repo) == 0      # the note stays
    assert join_inputs.check(repo, TODAY) == []
    git(repo, "switch", "-q", "lamp-fast")
    put(repo, {"more.txt": "more"}, day="2026-06-29")
    git(repo, "switch", "-q", "main")
    assert "its tip moved" in join_inputs.check(repo, TODAY)[0]
    git(repo, "merge", "-q", "lamp-fast")
    assert join_inputs.check(repo, TODAY) == []


def test_a_final_word_that_git_does_not_see_is_said(repo):
    branch(repo, "lamp-fast")
    join_inputs.main(["add", "lamp-fast"], repo)
    assert join_inputs.main(["set", "lamp-fast", "IN"], repo) == 0
    assert "says IN, but Git does not find" in join_inputs.check(repo, TODAY)[0]


@pytest.mark.parametrize("args", [["set", "lamp-fast", "JOIN"], ["add", "gone"], ["set", "main", "IN"]])
def test_a_row_is_not_invented(repo, args):
    branch(repo, "lamp-fast")
    assert join_inputs.main(args, repo) == 2


def test_a_refusal_needs_its_reason(repo):
    branch(repo, "lamp-fast")
    join_inputs.main(["add", "lamp-fast"], repo)
    assert join_inputs.main(["set", "lamp-fast", "NOT"], repo) == 2
    assert join_inputs.main(["set", "lamp-fast", "NOT", "--note", "slower than before"], repo) == 0


def test_a_branch_goes_only_after_its_bundle_gave_it_back(repo, tmp_path, monkeypatch):
    branch(repo, "lamp-fast")
    tip = git(repo, "rev-parse", "lamp-fast")
    join_inputs.main(["add", "lamp-fast"], repo)
    assert join_inputs.main(["retire", "lamp-fast", "--apply"], repo) == 2          # still says JOIN
    join_inputs.main(["set", "lamp-fast", "NOT", "--note", "slower"], repo)
    assert "would bundle" in join_inputs.retire(repo, "lamp-fast", False)
    real = join_inputs.git
    monkeypatch.setattr(join_inputs, "git", lambda root, *a: "" if a[0] == "bundle" else real(root, *a))
    assert join_inputs.main(["retire", "lamp-fast", "--apply"], repo) == 2          # no bundle: the branch stays
    assert git(repo, "rev-parse", "lamp-fast") == tip
    monkeypatch.setattr(join_inputs, "git", real)
    assert join_inputs.main(["retire", "lamp-fast", "--apply"], repo) == 0
    assert "lamp-fast" not in git(repo, "branch")
    bundle = next((tmp_path / "archive/branches").iterdir())
    git(repo, "fetch", "-q", str(bundle), "refs/heads/lamp-fast:refs/heads/back")
    assert git(repo, "rev-parse", "back") == tip


# ------------------------------------------------------------------ who hears it
@pytest.fixture
def guarded(tmp_path):
    from test_guardian import harness, make_config
    g, fake, _clock = harness(tmp_path, make_config(), popen=subprocess.Popen)
    tool = g.project / "tools/order_check.py"
    tool.parent.mkdir(parents=True)

    def day(now: float, code: str) -> dict:
        tool.write_text(code)
        g._order_step(now)
        if g._order_child is not None:
            g._order_child.wait(20)
            g._order_step(now + 60)
        import json
        return json.loads((tmp_path / "order.json").read_text())
    return g, fake, day


BAD = "print('orphan: a.md: no page leads here'); print('order: 1 thing(s) out of order'); raise SystemExit(1)"


def test_the_guardian_asks_once_a_day_and_tells_the_producer_once(guarded):
    g, fake, day = guarded
    seat = fake.add("Producer", screen="❯ \n")
    assert day(1000.0, BAD) == {"at": 1000.0, "found": ["orphan: a.md: no page leads here"], "told": False}
    assert [i for i in g.state["incidents"] if i["kind"] == "order"]
    assert g._order_nudge(seat, 1100.0)
    assert '"told": true' in (g.runtime / "order.json").read_text()
    assert not g._order_nudge(seat, 9999.0)
    assert sum("GUARDIAN ORDER: 1 thing(s)" in str(call) for call in fake.calls) == 1
    assert day(1000.0 + 24 * 3600 - 1, "raise SystemExit(0)")["at"] == 1000.0          # not yet a day
    assert day(1000.0 + 24 * 3600, "print('order: in order')")["found"] == []
    assert not g._order_nudge(seat, 200000.0)


@pytest.mark.parametrize("code", ["raise SystemExit(2)", "import nothing_like_this"])
def test_a_check_that_cannot_run_is_not_taken_for_order(guarded, code):
    _g, _fake, day = guarded
    assert "failed" in day(1000.0, code)["found"][0]


def test_the_doctor_names_each_disorder(repo, monkeypatch):
    import producer
    monkeypatch.setattr(producer, "PROJECT", repo)
    (repo / "producer.toml").write_text("")
    put(repo, {"work/agents/knowledge/heater.md": "hot\n"})
    rows = [row for row in producer.doctor_checks() if row[1].startswith("orphan:")]
    assert len(rows) == 1 and rows[0][0] == "WARN" and rows[0][2]


@pytest.mark.parametrize("tool", ["order_check", "join_inputs", "report_form_check", "report_read", "report_life"])
def test_help_answers(tool):
    done = subprocess.run([sys.executable, str(Path(order_check.__file__).parent / f"{tool}.py"), "--help"],
                          capture_output=True, text=True)
    assert done.returncode == 0 and "usage:" in done.stdout
