"""tools/log_months.py on temporary logs: the date rule of both layouts, the proof, the archive, the readers, one-edit mutants."""
from __future__ import annotations

import datetime as dt
import importlib.util
import sys
from collections import Counter
from pathlib import Path

import pytest

import commit_review
import log_months as lm
import register_archive as ra

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 11, 16, 21, 0, tzinfo=UTC)
TOOLS = Path(__file__).resolve().parents[1]
CUT = dt.date(2026, 11, 10)

REPORTS = """# REPORTS — every Worker report and where its content went

| report | date | what it found (one line) | status | routed to |
|---|---|---|---|---|
| 2026-11-11 | EXAM-CENSUS | `work/agents/reports/audit/2026_11_11_EXAM_CENSUS.md` | audit | date-first row, new |
| `work/agents/reports/2026_11_09_OLD_A.md` | 2026-11-09 | path-first row, one day before the cut | accepted | TODO `A` |
| `work/agents/reports/2026_11_10_ON_CUT.md` | 2026-11-10 | path-first row ON the cut day | accepted | TODO `B` |
| 2026-11-08 | OLD-DATE-FIRST | `work/agents/reports/audit/2026_11_08_OLD_B.md` | audit | date-first row, old |
| work/agents/reports/2026_11_03_BROKEN.md | 2026-11-03 | a row split over two lines | accepted | x
|

| `work/agents/reports/2026_10_31_OCTOBER.md` | 2026-10-31 | the month before | accepted | TODO `C` |
Status: `needs-triage` · `routed-PAGE` · `routed-TODO` (a legend line, no date)
| `work/agents/reports/2026_11_12_NEW.md` | 2026-11-12 | first date wins: 2026-11-02 is only a mention | accepted | TODO `D` |
| `work/agents/reports/2026_11_02_TWO.md` | 2026-11-02 | first date wins: mentions 2026-11-15 later | accepted | TODO `E` |
| no date in this row at all | stays |
| `work/agents/reports/2026_13_45_X.md` | 2026-13-45 | an impossible date is skipped, the next valid one 2026-11-01 counts | accepted | F |
"""

WORKLOG = """# WORKLOG — append-only journal


## 2026-11-01 Producer — an old section
- first bullet of the old section
# NOW — gen21 → gen22 · 2026-11-13 13:42 UTC · a date INSIDE a heading opens nothing
## Previous NOW (gen11) — an undated heading, still the old section

## gen149 · 2026-11-11 07:2xZ — the mega section
- intro bullet, dated by the heading above
- 2026-11-12 ~23:5xZ gen165: a dated bullet under the old heading
- 2026-11-13 ~23:59Z gen166: the last moment of a day that leaves
- 2026-11-14 ~00:00Z gen208: the first moment of a day that stays
  continuation of the 14th
2026-11-15 21:5x gen71: a dated line that is not a bullet

## 2026-11-16 ~08:2xZ gen247 — a fresh section
body of the fresh section
- 2026-10-31 owner: an October bullet inside the log
"""


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for rel, text in (("work/agents/registers/REPORTS.md", REPORTS), ("work/agents/WORKLOG.md", WORKLOG)):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(ra, "dirty", lambda _repo, _path: "")
    return tmp_path


def mutant(tmp_path: Path, old: str, new: str, name: str = "log_months"):
    """The tool with ONE edit — the guard tests below must go red on it."""
    src = (TOOLS / (name + ".py")).read_text(encoding="utf-8")
    assert src.count(old) == 1, f"mutation anchor not found exactly once: {old!r}"
    path = tmp_path / (name + "_mutant.py")
    path.write_text(src.replace(old, new), encoding="utf-8")
    spec = importlib.util.spec_from_file_location(name + "_mutant", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up here (Python 3.12)
    spec.loader.exec_module(module)
    return module


def verdict_of(plan: lm.Plan, fragment: str) -> str:
    """The verdict of the ONE unit whose first line contains `fragment`."""
    hits = [u.verdict for u in plan.units if fragment in u.lines[0]]
    assert len(hits) == 1, (fragment, hits)
    return hits[0]


def read(repo: Path, rel: str) -> str:
    return (repo / rel).read_text(encoding="utf-8")


# ------------------------------------------------------------------------------ REPORTS: the date rule
def test_the_row_date_is_the_first_valid_date_whatever_the_column_order():
    plan = lm.plan_reports(REPORTS, CUT)
    assert verdict_of(plan, "| 2026-11-11 | EXAM-CENSUS") == "stay"          # date-first, new
    assert verdict_of(plan, "| 2026-11-08 | OLD-DATE-FIRST") == "move"        # date-first, old
    assert verdict_of(plan, "2026_11_09_OLD_A.md` |") == "move"                # path-first, old
    assert verdict_of(plan, "2026_11_10_ON_CUT.md` |") == "stay"               # the cut day itself stays
    assert verdict_of(plan, "2026_11_12_NEW.md` |") == "stay"
    assert verdict_of(plan, "2026_11_02_TWO.md` |") == "move"
    assert verdict_of(plan, "2026_13_45_X.md` |") == "move"                    # 13-45 is skipped, 11-01 counts


def test_a_line_without_a_date_stays_title_header_legend_and_prose():
    undated = [u.lines[0] for u in lm.plan_reports(REPORTS, CUT).units if u.verdict == "undated"]
    assert len(undated) == 5
    assert any(k.startswith("# REPORTS") for k in undated) and any(k.startswith("| report | date") for k in undated)
    assert any(k.startswith("|---|") for k in undated) and any(k.startswith("Status:") for k in undated)
    assert any(k.startswith("| no date in this row") for k in undated)


def test_a_blank_line_or_a_stray_pipe_travels_with_the_row_above_it():
    plan = lm.plan_reports(REPORTS, CUT)
    broken = next(u for u in plan.units if "2026_11_03_BROKEN" in u.lines[0])
    assert [line.strip() for line in broken.lines] == [broken.lines[0].strip(), "|", ""] and broken.verdict == "move"
    assert not any(line.strip() == "|" for line in plan.live.splitlines())      # no orphan `|` is left in the table


def test_the_cut_loses_no_byte_and_keeps_the_old_order():
    plan = lm.plan_reports(REPORTS, CUT, into="work/archive/2026-11/REPORTS_until_2026-11-09.md")
    moved = [u for group in plan.moved.values() for u in group]
    assert Counter(lm.split_lines(REPORTS)) == Counter(lm.split_lines(plan.live)) + Counter(lm.split_lines("".join(u.text for u in moved))) \
        - Counter(lm.split_lines("".join(x + "\n" for x in plan.extras)))
    assert [u.start for u in moved] == sorted(u.start for u in moved)
    kept_rows = [line for line in plan.live.splitlines() if line.startswith("| ")]
    assert kept_rows[1].startswith("| 2026-11-11 | EXAM-CENSUS") and kept_rows[2].startswith("| `work/agents/reports/2026_11_10_ON_CUT")


def test_the_pointer_paragraph_is_never_a_row_even_when_its_text_holds_a_date(monkeypatch):
    import dataclasses
    dated = dataclasses.replace(lm.PROFILES["reports"], pointer="Everything before 2026-11-10 is in the archives.")
    monkeypatch.setitem(lm.PROFILES, "reports", dated)
    live = lm.plan_reports(REPORTS, CUT).live
    later = lm.plan_reports(live, dt.date(2026, 12, 1))            # December: November leaves, the pointer must not
    assert dated.pointer + "\n" in later.live and not any(dated.pointer in u.text for g in later.moved.values() for u in g)


def test_the_live_file_gets_one_pointer_paragraph_under_the_title_and_the_table_does_not_touch_it():
    plan = lm.plan_reports(REPORTS, CUT)
    lines = plan.live.splitlines()
    assert lines[0].startswith("# REPORTS") and lines[1] == "" and lines[2] == lm.PROFILES["reports"].pointer and lines[3] == ""
    assert lines[4].startswith("| report | date") and lines.count(lm.PROFILES["reports"].pointer) == 1
    assert plan.extras == [lm.PROFILES["reports"].pointer, ""]


def test_without_cutoff_a_finished_month_leaves_and_the_current_month_stays(repo):
    info = lm.run(lm.PROFILES["reports"], repo, NOW)
    assert sorted(info["archives"]) == ["work/archive/2026-10/REPORTS_2026-10.md"]
    assert info["archives"]["work/archive/2026-10/REPORTS_2026-10.md"]["units"] == 1
    info = lm.run(lm.PROFILES["reports"], repo, NOW + dt.timedelta(days=30))   # December: November leaves too
    assert sorted(info["archives"]) == ["work/archive/2026-10/REPORTS_2026-10.md", "work/archive/2026-11/REPORTS_2026-11.md"]


def test_the_week_cut_moves_rows_older_than_n_days_into_the_month_file(repo):
    plan = lm.plan_reports_week(REPORTS, NOW.date(), 5)
    assert lm.week_cutoff(NOW.date(), 5) == dt.date(2026, 11, 11)
    moved = [u for group in plan.moved.values() for u in group]
    assert all(u.date < dt.date(2026, 11, 11) for u in moved)
    stayed = [u for u in plan.units if u.verdict == "stay"]
    assert all(u.date is None or u.date >= dt.date(2026, 11, 11) for u in stayed)
    assert sorted(plan.moved) == ["work/archive/2026-10/REPORTS_2026-10.md",
                                  "work/archive/2026-11/REPORTS_2026-11.md"]
    assert [u.date for u in plan.moved["work/archive/2026-10/REPORTS_2026-10.md"]] == [dt.date(2026, 10, 31)]
    assert plan.table_header[0].startswith("| report | date |")          # the batch still renders as a table


SPLIT_REPORTS = """# REPORTS — a three-row fixture

| report | date | what it found (one line) | status | routed to |
|---|---|---|---|---|
| `work/agents/reports/2026_09_30_OLD_MONTH.md` | 2026-09-30 | oldest, a finished month | accepted | x |
| `work/agents/reports/2026_11_05_OLD_WEEK.md` | 2026-11-05 | old, current month | accepted | y |
| `work/agents/reports/2026_11_20_NEW.md` | 2026-11-20 | newest, stays | accepted | z |
"""


def test_the_split_rule_fixture_dry_run_lists_the_old_rows_and_apply_moves_them_byte_identical(tmp_path, monkeypatch):
    path = tmp_path / "work/agents/registers/REPORTS.md"
    path.parent.mkdir(parents=True)
    path.write_text(SPLIT_REPORTS, encoding="utf-8")
    monkeypatch.setattr(ra, "dirty", lambda _repo, _path: "")
    dry = lm.run(lm.PROFILES["reports"], tmp_path, NOW, week_days=7)      # dry run: nothing is written
    assert not dry["applied"] and not (tmp_path / "work/archive").exists()
    assert sorted(u.date.isoformat() for g in dry["plan"].moved.values() for u in g) == ["2026-09-30", "2026-11-05"]
    assert sorted(dry["archives"]) == ["work/archive/2026-09/REPORTS_2026-09.md",
                                       "work/archive/2026-11/REPORTS_2026-11.md"]
    assert "2026_11_20_NEW" in dry["plan"].live and "2026_11_05_OLD_WEEK" not in dry["plan"].live
    applied = lm.run(lm.PROFILES["reports"], tmp_path, NOW, apply=True, week_days=7)
    assert applied["applied"] and applied["missing_after_write"] == 0
    live = read(tmp_path, "work/agents/registers/REPORTS.md")
    october = read(tmp_path, "work/archive/2026-09/REPORTS_2026-09.md")
    november = read(tmp_path, "work/archive/2026-11/REPORTS_2026-11.md")
    assert "| `work/agents/reports/2026_09_30_OLD_MONTH.md` | 2026-09-30 | oldest, a finished month | accepted | x |\n" in october
    assert "| `work/agents/reports/2026_11_05_OLD_WEEK.md` | 2026-11-05 | old, current month | accepted | y |\n" in november
    assert "2026_09_30_OLD_MONTH" not in live and "2026_11_05_OLD_WEEK" not in live and "2026_11_20_NEW" in live
    moved_text = "".join(u.text for g in applied["plan"].moved.values() for u in g)
    assert lm.prove_partition(SPLIT_REPORTS, live, moved_text, applied["plan"].extras) == []   # union == input rows
    assert lm.run(lm.PROFILES["reports"], tmp_path, NOW, apply=True, week_days=7)["applied"] is False


def test_mutant_that_files_every_old_row_under_todays_month_goes_red(tmp_path):
    bad = mutant(tmp_path, 'archive_rel(PROFILES["reports"], u.date)', 'archive_rel(PROFILES["reports"], today)')
    plan = bad.plan_reports_week(REPORTS, NOW.date(), 5)
    assert list(plan.moved) == ["work/archive/2026-11/REPORTS_2026-11.md"]   # the October row is misfiled


def test_the_week_cut_defaults_to_seven_days_and_keeps_the_cut_day(repo):
    default = lm.plan_reports_week(REPORTS, NOW.date())
    assert lm.week_cutoff(NOW.date()) == dt.date(2026, 11, 9)
    rows = {u.lines[0]: u.verdict for u in default.units}
    assert rows["| 2026-11-08 | OLD-DATE-FIRST | `work/agents/reports/audit/2026_11_08_OLD_B.md` | audit | date-first row, old |\n"] == "move"
    assert rows["| `work/agents/reports/2026_11_09_OLD_A.md` | 2026-11-09 | path-first row, one day before the cut | accepted | TODO `A` |\n"] == "stay"
    assert rows["| `work/agents/reports/2026_11_10_ON_CUT.md` | 2026-11-10 | path-first row ON the cut day | accepted | TODO `B` |\n"] == "stay"


def test_the_week_cut_applies_and_a_second_run_is_a_no_op(repo):
    into = "work/archive/2026-11/REPORTS_2026-11.md"
    stray = "work/archive/2026-10/REPORTS_2026-10.md"
    first = lm.run(lm.PROFILES["reports"], repo, NOW, apply=True, week_days=5)
    assert first["applied"] and sorted(first["archives"]) == [stray, into] and first["missing_after_write"] == 0
    for rel, group in first["plan"].moved.items():
        assert "".join(u.text for u in group) in read(repo, rel)          # byte for byte, old order
    live = read(repo, "work/agents/registers/REPORTS.md")
    second = lm.run(lm.PROFILES["reports"], repo, NOW, apply=True, week_days=5)
    assert not second["applied"] and second["counts"].get("move", 0) == 0 and read(repo, "work/agents/registers/REPORTS.md") == live


def test_the_week_flag_rejects_a_non_reports_profile_and_a_cutoff_together(capsys):
    assert lm.main(["worklog", "--week"]) == 2
    assert "reports-only" in capsys.readouterr().out
    assert lm.main(["reports", "--week", "--cutoff", "2026-11-01"]) == 2
    assert "exclude each other" in capsys.readouterr().out


def test_into_names_one_archive_and_the_batch_repeats_the_table_header(repo):
    into = "work/archive/2026-11/REPORTS_until_2026-11-09.md"
    info = lm.run(lm.PROFILES["reports"], repo, NOW, apply=True, cutoff=CUT, into=into)
    assert info["applied"] and list(info["archives"]) == [into] and info["missing_after_write"] == 0
    stored = read(repo, into)
    assert stored.startswith("# REPORTS_until_2026-11-09 — moved byte for byte from `work/agents/registers/REPORTS.md`")
    assert "<!-- archived 2026-11-16 21:00Z by tools/log_months.py from work/agents/registers/REPORTS.md: " in stored
    assert "\n| report | date | what it found (one line) | status | routed to |\n|---|---|---|---|---|\n" in stored   # it renders
    old_rows = lm.plan_reports(REPORTS, CUT, into).moved[into]
    assert "".join(u.text for u in old_rows) in stored                                    # byte for byte, old order


def test_apply_writes_both_files_loses_nothing_and_a_second_run_is_a_no_op(repo):
    reg = "work/agents/registers/REPORTS.md"
    first = lm.run(lm.PROFILES["reports"], repo, NOW, apply=True, cutoff=CUT)
    assert first["applied"] and first["counts"]["move"] == 6 and first["missing_after_write"] == 0
    assert first["new_bytes"] < first["old_bytes"] and read(repo, reg).count("2026_11_09_OLD_A") == 0
    live = read(repo, reg)
    second = lm.run(lm.PROFILES["reports"], repo, NOW, apply=True, cutoff=CUT)
    assert not second["applied"] and second["counts"].get("move", 0) == 0 and read(repo, reg) == live


def test_a_later_cut_goes_on_top_of_the_earlier_batch_and_the_pointer_is_not_repeated(repo):
    reg, into = "work/agents/registers/REPORTS.md", "work/archive/2026-11/REPORTS_until_2026-11-09.md"
    lm.run(lm.PROFILES["reports"], repo, NOW, apply=True, cutoff=CUT, into=into)
    first = read(repo, into)
    later = lm.run(lm.PROFILES["reports"], repo, NOW + dt.timedelta(hours=1), apply=True, cutoff=dt.date(2026, 11, 12), into=into)
    assert later["applied"] and later["missing_after_write"] == 0
    stored = read(repo, into)
    assert stored.count("<!-- archived") == 2 and first.partition("\n")[2] in stored       # the old batch survives untouched
    assert stored.index("2026_11_11_EXAM_CENSUS.md") < stored.index("2026_11_09_OLD_A.md")  # new batch on top
    assert read(repo, reg).count(lm.PROFILES["reports"].pointer) == 1


def test_a_dirty_register_or_archive_is_refused_and_nothing_is_written(repo, monkeypatch):
    reg = "work/agents/registers/REPORTS.md"
    monkeypatch.setattr(ra, "dirty", lambda _repo, path: " M " + Path(path).name if Path(path).name == "REPORTS.md" else "")
    info = lm.run(lm.PROFILES["reports"], repo, NOW, apply=True, cutoff=CUT)
    assert "uncommitted changes" in info["error"] and read(repo, reg) == REPORTS
    assert lm.run(lm.PROFILES["reports"], repo, NOW, apply=True, cutoff=CUT, allow_dirty=True)["applied"]


def test_a_register_that_changes_while_the_tool_works_aborts_before_any_write(repo, monkeypatch):
    reg, real = repo / "work/agents/registers/REPORTS.md", lm.compose_archive

    def compose_then_the_producer_appends(*args, **kwargs):
        reg.write_text(REPORTS + "| a row the Producer just appended | 2026-11-16 |\n", encoding="utf-8")
        return real(*args, **kwargs)

    monkeypatch.setattr(lm, "compose_archive", compose_then_the_producer_appends)
    info = lm.run(lm.PROFILES["reports"], repo, NOW, apply=True, cutoff=CUT)
    assert "changed while the tool was working" in info["error"]
    assert "just appended" in reg.read_text(encoding="utf-8") and not (repo / "work/archive").exists()


def test_the_archives_are_written_before_the_register(repo, monkeypatch):
    order: list[str] = []
    real = ra.write_atomic
    monkeypatch.setattr(ra, "write_atomic", lambda path, text: (order.append(Path(path).name), real(path, text))[1])
    lm.run(lm.PROFILES["reports"], repo, NOW, apply=True, cutoff=CUT)
    assert order[-1] == "REPORTS.md" and sorted(order[:-1]) == ["REPORTS_2026-10.md", "REPORTS_2026-11.md"]


def test_the_partition_proof_names_a_lost_line_and_a_line_from_nowhere():
    assert lm.prove_partition("a\nb\nc\n", "a\nc\n", "b\n", []) == []
    assert "would be lost" in lm.prove_partition("a\nb\nc\n", "a\nc\n", "", [])[0]
    assert "from nowhere" in lm.prove_partition("a\nb\n", "a\nb\nx\n", "", [])[0]
    assert lm.prove_partition("a\nb\n", "a\nP\n\nb\n", "", ["P", ""]) == []          # the pointer paragraph is allowed


def test_lines_are_cut_on_newline_only_so_unicode_separators_never_split_a_row():
    row = "| `a.md` | 2026-11-01 | one row with a line separator and a form feed\x0c inside |\n"
    assert lm.split_lines(row + "| `b.md` | 2026-11-12 | next |\n") == [row, "| `b.md` | 2026-11-12 | next |\n"]
    plan = lm.plan_reports("# R\n" + row, CUT)
    assert plan.moved and "".join(u.text for g in plan.moved.values() for u in g) == row


# ------------------------------------------------------------------------------ WORKLOG: sections and bullets
FIRST_KEPT = dt.date(2026, 11, 14)


def test_a_unit_opens_on_a_line_that_starts_with_a_date_and_a_date_inside_a_heading_opens_nothing():
    plan = lm.plan_worklog(WORKLOG, FIRST_KEPT)
    starts = [("" if u.date is None else u.date.isoformat(), u.lines[0]) for u in plan.units]
    assert [d for d, _ in starts] == ["", "2026-11-01", "2026-11-11", "2026-11-12", "2026-11-13", "2026-11-14", "2026-11-15",
                                      "2026-11-16", "2026-10-31"]
    assert starts[0][1].startswith("# WORKLOG") and starts[2][1].startswith("## gen149 · 2026-11-11") \
        and starts[6][1].startswith("2026-11-15 21:5x gen71")
    old_section = plan.units[1]
    assert any("# NOW — gen21" in line for line in old_section.lines) and any("## Previous NOW" in line for line in old_section.lines)
    assert plan.units[2].lines[1].startswith("- intro bullet")            # an undated bullet stays with its heading


def test_the_last_three_calendar_days_stay_and_the_day_before_leaves():
    plan = lm.plan_worklog(WORKLOG, FIRST_KEPT)
    assert verdict_of(plan, "- 2026-11-13 ~23:59Z") == "move" and verdict_of(plan, "- 2026-11-14 ~00:00Z") == "stay"
    assert verdict_of(plan, "## gen149 · 2026-11-11") == "move" and verdict_of(plan, "## 2026-11-16 ~08:2xZ") == "stay"
    assert verdict_of(plan, "2026-11-15 21:5x gen71") == "stay" and verdict_of(plan, "# WORKLOG — append-only") == "undated"


def test_one_old_heading_does_not_drag_the_later_bullets_of_its_section_out(repo):
    lm.run(lm.PROFILES["worklog"], repo, NOW, apply=True)
    live = read(repo, "work/agents/WORKLOG.md")
    assert "continuation of the 14th" in live and "a dated line that is not a bullet" in live and "fresh section" in live
    assert "mega section" not in live and "intro bullet" not in live and "an old section" not in live


def test_worklog_units_go_to_the_month_of_their_date_in_the_old_order_and_new_entries_stay_at_the_bottom(repo):
    info = lm.run(lm.PROFILES["worklog"], repo, NOW, apply=True)
    assert sorted(info["archives"]) == ["work/archive/2026-10/WORKLOG_2026-10.md", "work/archive/2026-11/WORKLOG_2026-11.md"]
    assert info["missing_after_write"] == 0
    nov = read(repo, "work/archive/2026-11/WORKLOG_2026-11.md")
    assert nov.index("an old section") < nov.index("mega section") < nov.index("2026-11-13 ~23:59Z")
    assert "owner: an October bullet" in read(repo, "work/archive/2026-10/WORKLOG_2026-10.md")
    live = read(repo, "work/agents/WORKLOG.md").splitlines()
    assert live[0].startswith("# WORKLOG") and live[2] == lm.PROFILES["worklog"].pointer           # one line under the title
    assert live.index("- 2026-11-14 ~00:00Z gen208: the first moment of a day that stays") < live.index("## 2026-11-16 ~08:2xZ gen247 — a fresh section")


def test_keep_days_counts_calendar_days_back_from_today_utc(repo):
    assert lm.run(lm.PROFILES["worklog"], repo, NOW, keep_days=1)["counts"]["move"] == 7
    assert lm.run(lm.PROFILES["worklog"], repo, NOW, keep_days=3)["counts"]["move"] == 5
    assert lm.run(lm.PROFILES["worklog"], repo, NOW, keep_days=30)["counts"].get("move", 0) == 0


def test_the_live_tool_runs_on_the_real_repo_without_writing(capsys):
    assert lm.main(["worklog"]) == 0 and lm.main(["reports"]) == 0
    assert "log_months worklog:" in capsys.readouterr().out


# ------------------------------------------------------------------------------ the readers
def test_archive_files_lists_every_month_newest_first(repo):
    for month in ("2026-10", "2026-11"):
        path = repo / f"work/archive/{month}/REPORTS_{month}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")
    (repo / "work/archive/2026-11/WORKLOG_2026-11.md").write_text("w\n", encoding="utf-8")
    assert [p.name for p in lm.archive_files(repo, "reports")] == ["REPORTS_2026-11.md", "REPORTS_2026-10.md"]
    assert [p.name for p in lm.archive_files(repo, "worklog")] == ["WORKLOG_2026-11.md"]




def test_commit_review_does_not_register_a_row_that_already_moved_to_an_archive(repo, monkeypatch):
    register = repo / "work/agents/registers/REPORTS.md"
    report = repo / "work/agents/reports/2026_11_09_OLD_A.md"
    report.parent.mkdir(parents=True)
    report.write_text("# r\n", encoding="utf-8")
    monkeypatch.setattr(commit_review, "REPORTS", register)
    monkeypatch.setattr(commit_review, "PROJECT", repo)
    lm.run(lm.PROFILES["reports"], repo, NOW, apply=True, cutoff=CUT)
    live = register.read_text(encoding="utf-8")
    assert commit_review._register_report(report, date="2026-11-09", domain="d", status="s", destination="x") == "exists"
    assert register.read_text(encoding="utf-8") == live                                    # not written a second time




# ------------------------------------------------------------------------------ one-edit mutants: the tests above go red
def test_mutant_taking_the_last_date_of_a_row_goes_red(tmp_path):
    bad = mutant(tmp_path, "for y, m, d in DATE_RE.findall(line):", "for y, m, d in reversed(DATE_RE.findall(line)):")
    assert verdict_of(lm.plan_reports(REPORTS, CUT), "2026_11_02_TWO.md` |") == "move"
    assert verdict_of(bad.plan_reports(REPORTS, CUT), "2026_11_02_TWO.md` |") == "stay"


def test_mutant_that_moves_the_cut_day_itself_goes_red(tmp_path):
    bad = mutant(tmp_path, "keep=lambda u: u.date >= cutoff,\n                      target=lambda u: into or archive_rel(profile, u.date)",
                 "keep=lambda u: u.date > cutoff,\n                      target=lambda u: into or archive_rel(profile, u.date)")
    on_cut = "2026_11_10_ON_CUT.md` |"
    assert verdict_of(lm.plan_reports(REPORTS, CUT), on_cut) == "stay" and verdict_of(bad.plan_reports(REPORTS, CUT), on_cut) == "move"


def test_mutant_that_leaves_blank_lines_and_stray_pipes_behind_goes_red(tmp_path):
    bad = mutant(tmp_path, 'if units and bare in ("", "|"):', 'if units and bare == "":')
    assert not any(line.strip() == "|" for line in lm.plan_reports(REPORTS, CUT).live.splitlines())
    assert any(line.strip() == "|" for line in bad.plan_reports(REPORTS, CUT).live.splitlines())


def test_mutant_that_keeps_four_days_instead_of_three_goes_red(tmp_path, repo):
    bad = mutant(tmp_path, "first = today - dt.timedelta(days=keep_days - 1)", "first = today - dt.timedelta(days=keep_days)")
    assert lm.run(lm.PROFILES["worklog"], repo, NOW)["counts"]["move"] == 5
    assert bad.run(bad.PROFILES["worklog"], repo, NOW)["counts"]["move"] == 4


def test_mutant_that_opens_a_unit_on_a_date_inside_a_heading_goes_red(tmp_path):
    bad = mutant(tmp_path, 'WORKLOG_START = re.compile(r"^(?:', 'WORKLOG_START = re.compile(r"^.*?(?:')
    assert len(lm.worklog_units(lm.split_lines(WORKLOG))) == 9
    assert len(bad.worklog_units(bad.split_lines(WORKLOG))) > 9


def test_mutant_that_dates_the_pointer_paragraph_goes_red(tmp_path, monkeypatch):
    import dataclasses
    bad = mutant(tmp_path, 'first_date(line) if bare and bare != pointer else None', 'first_date(line) if bare else None')
    dated = "Everything before 2026-11-10 is in the archives."
    monkeypatch.setitem(lm.PROFILES, "reports", dataclasses.replace(lm.PROFILES["reports"], pointer=dated))
    monkeypatch.setitem(bad.PROFILES, "reports", dataclasses.replace(bad.PROFILES["reports"], pointer=dated))
    text = "# R\n\n" + dated + "\n\n| report | date |\n|---|---|\n"
    assert lm.plan_reports(text, dt.date(2026, 12, 1)).moved == {}
    assert bad.plan_reports(text, dt.date(2026, 12, 1)).moved != {}


def test_mutant_that_blinds_the_partition_proof_goes_red(tmp_path):
    bad = mutant(tmp_path, "    if lost:\n", "    if False:\n")
    assert lm.prove_partition("a\nb\n", "a\n", "", []) != [] and bad.prove_partition("a\nb\n", "a\n", "", []) == []


def test_mutant_that_writes_the_register_before_the_archives_goes_red(tmp_path, repo, monkeypatch):
    src = "    for path, text in writes:\n        ra.write_atomic(path, text)\n    ra.write_atomic(register, plan.live)\n"
    bad = mutant(tmp_path, src, "    ra.write_atomic(register, plan.live)\n    for path, text in writes:\n        ra.write_atomic(path, text)\n")
    order: list[str] = []
    real = ra.write_atomic
    monkeypatch.setattr(ra, "write_atomic", lambda path, text: (order.append(Path(path).name), real(path, text))[1])
    bad.run(bad.PROFILES["reports"], repo, NOW, apply=True, cutoff=CUT)
    assert order[0] == "REPORTS.md"            # the clean tool ends with it (test above); the mutant starts with it


def test_mutant_that_repeats_the_pointer_goes_red(tmp_path):
    bad = mutant(tmp_path, 'if any(line.rstrip("\\n") == pointer for line in live):', "if False:")
    once = lm.plan_reports(REPORTS, CUT).live
    assert lm.pointer_lines(lm.split_lines(once), lm.PROFILES["reports"].pointer)[1] == []
    assert bad.pointer_lines(bad.split_lines(once), bad.PROFILES["reports"].pointer)[1] != []


def test_mutant_that_ignores_a_dirty_register_goes_red(tmp_path, repo, monkeypatch):
    bad = mutant(tmp_path, "    if apply and not allow_dirty:\n        busy = ra.dirty(repo, register)", "    if False:\n        busy = ra.dirty(repo, register)")
    monkeypatch.setattr(ra, "dirty", lambda _repo, _path: " M REPORTS.md")
    assert "error" in lm.run(lm.PROFILES["reports"], repo, NOW, apply=True, cutoff=CUT)
    assert bad.run(bad.PROFILES["reports"], repo, NOW, apply=True, cutoff=CUT)["applied"]




def test_fit_keeps_the_widest_window_that_fits_the_cap_and_writes_the_month_file(repo):
    profile = lm.PROFILES["reports"]
    size = len(REPORTS.encode())
    wide = lm.run(profile, repo, NOW, week_days=7, fit_cap=size)               # fits at 7 days: the window stays 7
    assert wide["counts"] == lm.run(profile, repo, NOW, week_days=7)["counts"]
    seven = lm.run(profile, repo, NOW, week_days=7)
    tight = lm.run(profile, repo, NOW, week_days=7, fit_cap=seven["new_bytes"] - 1)
    assert tight["new_bytes"] <= seven["new_bytes"] - 1 and tight["counts"]["move"] > seven["counts"]["move"]
    assert "work/archive/2026-11/REPORTS_2026-11.md" in tight["archives"]      # current month, not a run-dated file
    assert not any("REPORTS_week_" in rel for rel in tight["archives"])
    applied = lm.run(profile, repo, NOW, apply=True, week_days=7, fit_cap=seven["new_bytes"] - 1)
    assert applied["applied"] and applied["missing_after_write"] == 0


def test_fit_needs_week(capsys):
    assert lm.main(["reports", "--fit"]) == 2
    assert "--fit needs --week" in capsys.readouterr().out


# ------------------------------------------------------------------------------ the default month cut: a real move, not a glob
# The December path used to be exercised only by `archive_files`' glob: no test ever MOVED a row of a finished month through
# the cut that actually runs on the 1st (`--cutoff` defaults to the first of the month). Here a December run moves a November
# row on the `repo` temp copy, and three one-line mutants make the same assertions go red.
DEC_NOW = dt.datetime(2026, 12, 2, 9, 0, tzinfo=UTC)          # December: November is a finished month
DEC_ROW = "| `work/agents/reports/2026_12_02_CURRENT.md` | 2026-12-02 | the current month, this row stays | accepted | TODO `X` |\n"
REG = "work/agents/registers/REPORTS.md"


def add_a_december_row(repo: Path) -> str:
    """The `repo` temp copy plus one row of the CURRENT month; returns the register as it was before the cut."""
    with open(repo / REG, "a", encoding="utf-8") as handle:
        handle.write(DEC_ROW)
    return read(repo, REG)


def check_month_cut(repo: Path, info: dict, before: str) -> None:
    """(a) the row left the register, (b) it is in its month archive, (c) the current month stayed, (d) nothing was lost."""
    assert info["applied"] and info["rule"] == "rows dated before 2026-12-01", info["rule"]
    live = read(repo, REG)
    november = read(repo, "work/archive/2026-11/REPORTS_2026-11.md")
    october = read(repo, "work/archive/2026-10/REPORTS_2026-10.md")
    old = "".join(next(u for u in info["plan"].units if "2026_11_09_OLD_A" in u.lines[0]).lines)
    current = "".join(next(u for u in info["plan"].units if "2026_12_02_CURRENT" in u.lines[0]).lines)
    assert old not in live, "the November row is still in the register"                       # (a)
    assert old in november, "the November row is not in its month archive"                    # (b)
    assert current in live, "the December row moved"                                          # (c)
    assert current not in november + october and not (repo / "work/archive/2026-12").exists()
    moved = "".join(u.text for g in info["plan"].moved.values() for u in g)
    assert lm.prove_partition(before, live, moved, info["plan"].extras) == []                  # (d)
    on_disk = lm.lines_of(live) + lm.lines_of(november) + lm.lines_of(october)
    assert not (lm.lines_of(before) - on_disk), "a line was deleted"                           # an archive adds lines, loses none
    rows = lambda text: sum(1 for line in text.splitlines() if line.startswith("| ") and lm.first_date(line))
    assert rows(live) + rows(november) + rows(october) == rows(before), "a row was deleted"
    assert info["missing_after_write"] == 0, "%d line(s) missing after the write" % info["missing_after_write"]


def test_the_default_month_cut_moves_a_finished_month_row_and_leaves_the_current_month(repo):
    before = add_a_december_row(repo)
    info = lm.run(lm.PROFILES["reports"], repo, DEC_NOW, apply=True)         # no cutoff: the month rule, as on the 1st
    assert sorted(info["archives"]) == ["work/archive/2026-10/REPORTS_2026-10.md",
                                        "work/archive/2026-11/REPORTS_2026-11.md"]
    check_month_cut(repo, info, before)
    assert lm.run(lm.PROFILES["reports"], repo, DEC_NOW, apply=True)["applied"] is False      # a second run is a no-op


def test_mutant_that_leaves_the_moved_row_in_the_register_goes_red(repo, tmp_path):
    before = add_a_december_row(repo)
    bad = mutant(tmp_path, "ra.write_atomic(register, plan.live)", "ra.write_atomic(register, old)")
    info = bad.run(bad.PROFILES["reports"], repo, DEC_NOW, apply=True)
    with pytest.raises(AssertionError) as red:
        check_month_cut(repo, info, before)
    assert "the November row is still in the register" in str(red.value)


def test_mutant_that_drops_the_moved_row_together_goes_red(repo, tmp_path):
    before = add_a_december_row(repo)
    bad = mutant(tmp_path, 'text = "".join(u.text for u in group)', 'text = ""')
    info = bad.run(bad.PROFILES["reports"], repo, DEC_NOW, apply=True)
    with pytest.raises(AssertionError) as red:
        check_month_cut(repo, info, before)
    assert "the November row is not in its month archive" in str(red.value)


def test_mutant_that_also_moves_the_current_month_goes_red(repo, tmp_path):
    before = add_a_december_row(repo)
    bad = mutant(tmp_path, "keep=lambda u: u.date >= cutoff,\n                      target=lambda u: into or archive_rel(profile, u.date)",
                 "keep=lambda u: False,\n                      target=lambda u: into or archive_rel(profile, u.date)")
    info = bad.run(bad.PROFILES["reports"], repo, DEC_NOW, apply=True)
    with pytest.raises(AssertionError) as red:
        check_month_cut(repo, info, before)
    assert "the December row moved" in str(red.value)
