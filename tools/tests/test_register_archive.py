"""tools/register_archive.py on temporary registers: the row rule, the dates, the guard, the archive, the readers."""
from __future__ import annotations

import datetime as dt
from collections import Counter
from pathlib import Path

import pytest

import blitz
import register_archive as ra
import ruling_gate

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 11, 16, 21, 0, tzinfo=UTC)
TODO = ra.PROFILES["todo"]
STARTS = {100: dt.datetime(2026, 11, 10, 8, 0, tzinfo=UTC), 101: dt.datetime(2026, 11, 10, 9, 0, tzinfo=UTC),
          258: dt.datetime(2026, 11, 16, 20, 0, tzinfo=UTC), 259: dt.datetime(2026, 11, 16, 20, 30, tzinfo=UTC)}

REGISTER = """# TODO — the only work queue
- ✅ **OLD-DONE** `abc1234` accepted in gen100 (BLITZ7-Q2, OPEN §41)
  continuation of the old done row
- 🟢 gen258: ✅ **FRESH-DONE** `def5678` accepted
- 🔴 **STILL-OPEN** 2026-11-01 nobody did it yet
- 🟡 **HALF** 2026-11-01 ✅ slice 1 `aaa1111`, slice 2 🟡 next
- ✅ **NO-SHA** 2026-11-01 accepted without a sha
- 🪦 **BURIED** 2026-11-02 superseded by OTHER

  ➕ a late note of BURIED after a blank line
- **LANE-WAITS-CONTEXT** ✅ `bbb2222` 2026-11-03 (a lane name only)
- **NUMBER** ✅ `20261103` 2026-11-03 (a number, not a sha)
- **OLD-CLOSED** CLOSED 2026-11-02
- **RU** ЗАКРЫТО 2026-11-02
- **UNDATED** ✅ (ccc3333) accepted long ago

| table | ✅ `abc1234` 2026-11-01 |
Some prose ✅ `abc1234` 2026-11-01.

## Execution order — read FIRST
- ✅ **ORDER-ROW** `ddd4444` 2026-11-01 stays with its block
### Next actions
- ✅ **ORDER-SUB** `ddd5555` 2026-11-01 still in the block

## Done (recent)

- ✅ **DONE-SECTION-ROW** `eee6666` 2026-11-01
"""

MOVES = ["OLD-DONE", "BURIED", "LANE-WAITS-CONTEXT", "OLD-CLOSED", "RU", "UNDATED", "DONE-SECTION-ROW"]


def verdicts(text: str = REGISTER, now: dt.datetime = NOW) -> dict[str, str]:
    result = ra.plan(text, TODO, STARTS, now)
    return {row.label(): row.verdict for row in result.rows}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    register = tmp_path / TODO.register
    register.parent.mkdir(parents=True)
    register.write_text(REGISTER, encoding="utf-8")
    monkeypatch.setattr(ra, "dirty", lambda _repo, _path: "")
    return tmp_path


def test_a_row_is_the_dash_line_with_its_indented_continuation_and_a_blank_line_inside_it():
    _lines, rows = ra.split_rows(REGISTER)
    by = {row.label(): row for row in rows}
    assert by["OLD-DONE"].text.endswith("continuation of the old done row\n") and len(by["OLD-DONE"].lines) == 2
    assert len(by["BURIED"].lines) == 3 and by["BURIED"].lines[1] == "\n"
    assert not any("table" in row.text or "Some prose" in row.text for row in rows)


def test_the_todo_rule_moves_exactly_the_old_closed_rows():
    got = verdicts()
    assert sorted(k for k, v in got.items() if v == "move") == sorted(MOVES)
    assert got["FRESH-DONE"] == "recent"
    assert got["STILL-OPEN"] == "open" and got["NO-SHA"] == "open" and got["NUMBER"] == "open"
    assert got["HALF"] == "ambiguous"             # a closure mark AND an open marker: it stays
    assert got["ORDER-ROW"] == "frozen" and got["ORDER-SUB"] == "frozen"


@pytest.mark.parametrize("mark", ["🟡", "🔴", "🔵", "HOLD", "⚑", "waits for OPEN §3", "ждёт владельца"])
def test_any_open_marker_keeps_a_closed_row(mark):
    text = "# T\n- ✅ **X** `abc1234` 2026-11-01 then %s\n" % mark
    assert verdicts(text) == {"X": "ambiguous"}


def test_the_age_is_the_newest_date_or_the_end_of_the_newest_generation():
    late_note = "# T\n- ✅ **X** `abc1234` 2026-11-01 ➕ 2026-11-15 a late note\n"
    assert verdicts(late_note) == {"X": "recent"}
    assert verdicts(late_note, now=NOW + dt.timedelta(days=2)) == {"X": "move"}
    gen = "# T\n- ✅ **G** `abc1234` gen100\n"
    assert verdicts(gen, now=dt.datetime(2026, 11, 12, 8, 59, tzinfo=UTC)) == {"G": "recent"}
    assert verdicts(gen, now=dt.datetime(2026, 11, 12, 9, 1, tzinfo=UTC)) == {"G": "move"}
    assert verdicts("# T\n- ✅ **N** `abc1234` gen999\n") == {"N": "recent"}   # a generation newer than git knows


def test_apply_writes_the_archive_and_the_register_and_loses_nothing(repo):
    old = REGISTER
    info = ra.run(TODO, repo, NOW, apply=True, starts=STARTS)
    assert info["applied"] and info["counts"]["move"] == len(MOVES)
    new = (repo / TODO.register).read_text(encoding="utf-8")
    archive = repo / "work/archive/2026-11/TODO_closed_2026-11.md"
    stored = archive.read_text(encoding="utf-8")
    assert stored.startswith("# TODO_closed — closed rows of `work/agents/registers/TODO.md`")
    assert "<!-- archived 2026-11-16 21:00Z by tools/register_archive.py from work/agents/registers/TODO.md, 7 rows, from line 2… -->" in stored
    _lines, rows = ra.split_rows(old)
    moved = "".join(row.text for row in rows if row.label() in MOVES)
    assert moved in stored                                      # byte for byte, in the old order
    assert Counter(old.splitlines()) == Counter(new.splitlines()) + Counter(moved.splitlines()) - Counter([TODO.pointer])
    assert new.count(TODO.pointer) == 1 and new.index("## Done (recent)\n" + TODO.pointer) >= 0
    for label in MOVES:
        assert "**%s**" % label not in new
    assert "| table |" in new and "Some prose" in new and "ORDER-ROW" in new


def test_a_second_batch_goes_on_top_and_a_rerun_moves_nothing(repo):
    ra.run(TODO, repo, NOW, apply=True, starts=STARTS)
    again = ra.run(TODO, repo, NOW, apply=True, starts=STARTS)
    assert not again["applied"] and again["counts"].get("move", 0) == 0
    later = NOW + dt.timedelta(days=3)
    third = ra.run(TODO, repo, later, apply=True, starts=STARTS)
    assert third["applied"] and third["counts"]["move"] == 1
    stored = (repo / "work/archive/2026-11/TODO_closed_2026-11.md").read_text(encoding="utf-8")
    assert stored.index("FRESH-DONE") < stored.index("OLD-DONE")
    assert stored.count("# TODO_closed") == 1
    new = (repo / TODO.register).read_text(encoding="utf-8")
    assert new.count(TODO.pointer) == 1


def test_the_guard_refuses_and_nothing_is_written(repo, monkeypatch):
    real = ra.plan

    def lossy(text, profile, starts, now, verdicts=None):
        result = real(text, profile, starts, now, verdicts)
        result.new = result.new.replace("STILL-OPEN", "STILL-0PEN")
        return result

    monkeypatch.setattr(ra, "plan", lossy)
    info = ra.run(TODO, repo, NOW, apply=True, starts=STARTS)
    assert "refusing to write" in info["error"]
    assert (repo / TODO.register).read_text(encoding="utf-8") == REGISTER
    assert not (repo / "work/archive").exists()


def test_guard_counts_duplicates():
    assert ra.guard("a\na\nb\n", "a\nb\n", "") and not ra.guard("a\na\nb\n", "a\nb\n", "a\n")
    assert ra.guard("a\n", "a\n", "a\n")                       # a line from nowhere is refused too


def test_a_dirty_register_is_refused_unless_allowed(repo, monkeypatch):
    monkeypatch.setattr(ra, "dirty", lambda _repo, _path: " M work/agents/registers/TODO.md")
    assert "uncommitted" in ra.run(TODO, repo, NOW, apply=True, starts=STARTS)["error"]
    assert (repo / TODO.register).read_text(encoding="utf-8") == REGISTER
    assert ra.run(TODO, repo, NOW, apply=True, starts=STARTS, allow_dirty=True)["applied"]


def test_dry_run_writes_nothing(repo):
    info = ra.run(TODO, repo, NOW, apply=False, starts=STARTS)
    assert not info["applied"] and info["counts"]["move"] == len(MOVES)
    assert (repo / TODO.register).read_text(encoding="utf-8") == REGISTER and not (repo / "work/archive").exists()


POLISHING = ra.PROFILES["polishing"]
SELFCHECK = ra.PROFILES["selfcheck"]
POLISH_REGISTER = """# Polishing TODO

Row shape: `- [ ] L<n> (<review id>, <date>) <finding>`.

- [x] L1 (CR-1, 2026-11-16) closed today, no age gate
  continuation of L1 with Cyrillic «закрыто»
- [ ] L2 (CR-1, 2026-11-16) still open
- [x] L3 (CR-2, 2026-11-01) closed long ago
- [ ] L4 (CR-2, 2026-11-16) open 🟡 HOLD
"""

SELF_REGISTER = """- [ ] 2026-11-16 open above the title
- [x] 2026-11-02 closed above the title
# SELF_CHECK — promises made to the owner in chat

Rules prose.

Line shape: `- [ ] <date>`

## Open
- [ ] 2026-11-16 open in Open
- [x] 2026-11-16 closed in Open
## Kept or dropped
- [x] 2026-11-01 closed in Kept
- [ ] 2026-11-02 open in Kept
  continuation of the open one
- 2026-11-05 plain row in Kept
a prose line of the plain row (not indented)

## Standing until changed

- owner standing rule
- [x] standing closed line stays
- [ ] standing open line stays
"""


@pytest.fixture
def two(tmp_path, monkeypatch):
    for profile, text in ((POLISHING, POLISH_REGISTER), (SELFCHECK, SELF_REGISTER)):
        path = tmp_path / profile.register
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(ra, "dirty", lambda _repo, _path: "")
    return tmp_path


def test_polishing_moves_every_closed_row_whatever_its_date(two):
    info = ra.run(POLISHING, two, NOW, apply=True, starts=STARTS)
    assert info["applied"] and info["counts"]["move"] == 2
    new = (two / POLISHING.register).read_text(encoding="utf-8")
    stored = (two / "work/archive/2026-11/POLISHING_closed_2026-11.md").read_text(encoding="utf-8")
    assert "- [x]" not in new and "L2 (CR-1" in new and "L4 (CR-2" in new
    assert "- [x] L1 (CR-1, 2026-11-16) closed today, no age gate\n  continuation of L1 with Cyrillic «закрыто»\n" in stored
    assert "- [x] L3 (CR-2, 2026-11-01) closed long ago\n" in stored
    assert ra.max_l_number([new]) == 4 and ra.max_l_number([new, stored]) == 4
    assert ra.max_l_number(["L9 (CR)", "L2 and L3"]) == 9 and ra.max_l_number([]) == 0


def test_the_next_l_number_counts_the_archives(two):
    """A reused L number is a P0: the live file's highest row was closed and archived, the next id must still be above it."""
    import commit_review
    live = two / POLISHING.register
    live.write_text("# Polishing TODO\n\n- [x] L7 (CR-1, 2026-11-16) done\n- [ ] L2 (CR-1, 2026-11-16) open\n", encoding="utf-8")
    ra.run(POLISHING, two, NOW, apply=True, starts=STARTS)
    assert "L7" not in live.read_text(encoding="utf-8")
    old = commit_review.POLISH
    commit_review.POLISH = live
    try:
        commit_review.append_polishing({"id": "CR-9", "reviewer": "r", "findings": ["new finding"], "fixed_since": []})
        commit_review.append_polishing({"id": "CR-9", "reviewer": "r", "findings": ["new finding"], "fixed_since": []})
    finally:
        commit_review.POLISH = old
    rows = [l for l in live.read_text(encoding="utf-8").splitlines() if "CR-9" in l]
    assert len(rows) == 1 and rows[0].startswith("- [ ] L8 (CR-9")


def test_selfcheck_layout_puts_every_open_line_under_open_and_keeps_standing(two):
    info = ra.run(SELFCHECK, two, NOW, apply=True, starts=STARTS)
    assert info["applied"] and info["counts"]["move"] == 3
    new = (two / SELFCHECK.register).read_text(encoding="utf-8")
    stored = (two / "work/archive/2026-11/SELF_CHECK_closed_2026-11.md").read_text(encoding="utf-8")
    assert new.startswith("# SELF_CHECK — promises made to the owner in chat\n")
    opened = new.split("## Open\n")[1].split("## Kept or dropped\n")[0]
    assert opened == ("- [ ] 2026-11-16 open above the title\n- [ ] 2026-11-16 open in Open\n"
                      "- [ ] 2026-11-02 open in Kept\n  continuation of the open one\n\n")
    kept = new.split("## Kept or dropped\n")[1].split("## Standing until changed\n")[0]
    assert kept.splitlines()[0] == SELFCHECK.pointer
    assert "- 2026-11-05 plain row in Kept\na prose line of the plain row (not indented)\n" in kept
    assert not [l for l in new.split("## Standing until changed")[0].splitlines() if l.startswith("- [x]")]
    assert new.endswith(SELF_REGISTER.split("## Standing until changed\n")[1])          # Standing untouched, byte for byte
    for line in ("- [x] 2026-11-02 closed above the title", "- [x] 2026-11-16 closed in Open", "- [x] 2026-11-01 closed in Kept"):
        assert line + "\n" in stored
    assert "standing closed line stays" not in stored
    assert [l for l in new.splitlines() if l] .count(SELFCHECK.pointer) == 1
    assert not ra.guard(SELF_REGISTER, new, "".join(l + "\n" for l in stored.splitlines() if l.startswith("- [x]")),
                        SELFCHECK.pointer, ignore_blank=True)


def test_selfcheck_is_idempotent_and_refuses_prose_in_the_rules_block_gap(two):
    ra.run(SELFCHECK, two, NOW, apply=True, starts=STARTS)
    first = (two / SELFCHECK.register).read_text(encoding="utf-8")
    again = ra.run(SELFCHECK, two, NOW, apply=True, starts=STARTS)
    assert not again.get("applied") and (two / SELFCHECK.register).read_text(encoding="utf-8") == first
    with pytest.raises(ValueError):
        ra.selfcheck_layout(*ra.split_rows(SELF_REGISTER.replace("## Open\n", "## Open\nloose prose\n"), SELFCHECK.frozen)[:1],
                            ra.split_rows(SELF_REGISTER, SELFCHECK.frozen)[1], "p")


def test_the_cli_applies_the_fws2_profiles(two, monkeypatch, capsys):
    monkeypatch.setattr(ra, "REPO", two)
    monkeypatch.setattr(ra, "git_gen_starts", lambda repo=None: STARTS)
    assert ra.main(["polishing", "--apply"]) == 0 and "archived" in capsys.readouterr().out


def test_readers_find_archived_rows(repo):
    old_batch = repo / "work/archive/2026-11/TODO_closed_until_2026-11-10.md"
    old_batch.parent.mkdir(parents=True)
    old_batch.write_text("# old hand-made batch\n", encoding="utf-8")
    ra.run(TODO, repo, NOW, apply=True, starts=STARTS)
    files = ra.archive_files(repo)
    assert [f.name for f in files] == ["TODO_closed_2026-11.md"]      # the older hand-made batch stays out, as before
    registers = repo / "work/agents/registers"
    (registers / "OPEN.md").write_text("# OPEN\n", encoding="utf-8")
    (registers / "BLITZ7_ACTIVE.md").write_text("# BLITZ 7\n\n## Q2 — asked 2026-11-10 (Old done)\nAnswer (2026-11-10): «yes»\n",
                                               encoding="utf-8")
    rows, _ = blitz.crosscheck(registers, 7, [])
    assert [(v, where.split(":")[0]) for _q, v, where in rows] == [("done", "TODO_closed_2026-11.md")]
    # ruling gate: the archived closed task still answers a query
    result = ruling_gate.check_ruling(section="41", repo_path=repo)
    assert any(m.source == "TODO.md (closed task, archived)" for m in result.matches)


VERDICT_REGISTER = """# TODO — the only work queue

- ✅ **V-CLOSED** `abc1234` 2026-11-01 closed, and the row also carries 🟡 a note and waits for the owner
- ✅ **V-SPLIT** `def5678` 2026-11-01 shipped slice 1, ⚑ the blind read pass stays open on the second deck
- 🟡 **V-OPEN** ✅ `aaa1111` 2026-11-01 a closure mark and 🟡 the owner has still not answered
- ✅ **V-RECENT** `bbb2222` 2026-11-16 lifted 🔴 today, so the 48 h age gate still holds it back
- **V-PLAIN** no closure mark, only 🟡 an open marker
"""

SPLIT_EVIDENCE = ("finished: «✅ V-SPLIT def5678 slice 1»; survives: "
                  "«⚑ the blind read  pass on the second deck (HOLD → owner 22.11)».")
SPLIT_TEXT = ("- 🟡 **V-SPLIT-NEXT** (split from the archived row): "
              "«⚑ the blind read  pass on the second deck (HOLD → owner 22.11)»")


def record(text: str, line: int, verdict: str, evidence: str = "census judged it", followup: str | None = None) -> dict:
    """One record in the census file's shape: line, the row's first 80 chars, the verdict, the evidence, the id."""
    one = {"line": line, "first80": text.splitlines()[line - 1][:80], "verdict": verdict, "evidence": evidence}
    if followup is not None:
        one["followupId"] = followup
    return one


def census(text: str = VERDICT_REGISTER, with_open: bool = True) -> list[dict]:
    """The four records of the fixture census. `with_open=False` leaves the `open` record out, so every other test
    exercises one rule only (the mutant that closes `open` records must turn exactly ONE test red)."""
    rows = [record(text, 3, "closed"), record(text, 4, "split", SPLIT_EVIDENCE, "V-SPLIT-NEXT"),
            record(text, 6, "closed")]
    if with_open:
        rows.insert(2, record(text, 5, "open"))
    return rows


@pytest.fixture
def vrepo(tmp_path, monkeypatch):
    register = tmp_path / TODO.register
    register.parent.mkdir(parents=True)
    register.write_text(VERDICT_REGISTER, encoding="utf-8")
    monkeypatch.setattr(ra, "dirty", lambda _repo, _path: "")
    return tmp_path


def test_a_closed_verdict_moves_and_an_open_one_stays_ambiguous(vrepo):
    info = ra.run(TODO, vrepo, NOW, starts=STARTS, verdicts=census())
    assert info["verdicts_matched"] == 4 and info["refused"] == 0 and info["closed_by_verdict"] == 3
    assert info["split_rows_added"] == 1
    by = {row.label(): row.verdict for row in info["plan"].rows}
    assert by["V-CLOSED"] == "move" and by["V-SPLIT"] == "move"
    assert by["V-OPEN"] == "ambiguous"            # `open` = untouched: it stays ambiguous
    assert by["V-RECENT"] == "recent" and by["V-PLAIN"] == "open"   # the normal age path still applies


def test_a_split_verdict_moves_the_row_and_appends_exactly_one_verbatim_row(vrepo):
    info = ra.run(TODO, vrepo, NOW, apply=True, starts=STARTS, verdicts=census(with_open=False))
    assert info["applied"] and info["split_rows_added"] == 1
    new = (vrepo / TODO.register).read_text(encoding="utf-8")
    stored = (vrepo / "work/archive/2026-11/TODO_closed_2026-11.md").read_text(encoding="utf-8")
    assert new.count("(split from the archived row)") == 1
    assert SPLIT_TEXT + "\n" in new and new.rstrip("\n").endswith(SPLIT_TEXT)   # appended, and only once
    assert "V-SPLIT-NEXT" not in stored and "**V-SPLIT**" in stored             # the old row is archived, not rewritten
    old_row = [line for line in VERDICT_REGISTER.splitlines() if "**V-SPLIT**" in line][0]
    assert old_row + "\n" in stored                                           # byte for byte
    assert "**V-CLOSED**" not in new and "**V-SPLIT**" not in new
    assert "**V-OPEN**" in new and "**V-RECENT**" in new and "**V-PLAIN**" in new
    _lines, rows = ra.split_rows(new)
    assert [row.label() for row in rows] == ["V-OPEN", "V-RECENT", "V-PLAIN", "V-SPLIT-NEXT"]   # once, and appended
    assert rows[-1].lines == [SPLIT_TEXT + "\n"] and ra.plan(new, TODO, STARTS, NOW).rows[-1].verdict == "open"


def test_a_stale_first80_refuses_the_whole_run_and_writes_nothing(vrepo, monkeypatch, capsys):
    stale = census()
    stale[0]["first80"] = "- ✅ **SOME OTHER ROW** `ffffff0` 2026-11-01 closed and also carries 🟡 x"[:80]
    info = ra.run(TODO, vrepo, NOW, apply=True, starts=STARTS, verdicts=stale)
    assert info["refused"] == 1 and "refusing to write" in info["error"] and "line 3" in info["error"]
    assert (vrepo / TODO.register).read_text(encoding="utf-8") == VERDICT_REGISTER
    assert not (vrepo / "work/archive").exists()
    path = vrepo / "stale.json"
    path.write_text(__import__("json").dumps([dict(one, first80=one["first80"][:-1] + "X") for one in census()]),
                    encoding="utf-8")
    monkeypatch.setattr(ra, "REPO", vrepo)
    monkeypatch.setattr(ra, "git_gen_starts", lambda repo=None: STARTS)
    assert ra.main(["todo", "--verdicts", str(path), "--apply"]) == 2      # non-zero, names the mismatches, writes no byte
    out = capsys.readouterr().out
    assert out.count("  mismatch: ") == 3 and "refused · wrote nothing (0 verdict record(s) matched)" in out
    assert (vrepo / TODO.register).read_text(encoding="utf-8") == VERDICT_REGISTER
    assert not (vrepo / "work/archive").exists()
    shifted = [dict(one, line=one["line"] + 1) for one in census()]   # the register moved by one line: refuse, never guess
    assert ra.run(TODO, vrepo, NOW, apply=True, starts=STARTS, verdicts=shifted)["refused"] == 1
    assert (vrepo / TODO.register).read_text(encoding="utf-8") == VERDICT_REGISTER


@pytest.mark.parametrize("evidence,followup", [
    ("survives: «⚑ the rest of it»", None),                       # no followupId
    ("finished: «✅ V-SPLIT def5678»", "V-SPLIT-NEXT"),
    ("survives: «   »", "V-SPLIT-NEXT"),                          # an empty quote is not a quote
])
def test_a_split_without_an_id_or_a_quote_refuses(vrepo, evidence, followup):
    bad = census()
    bad[1] = record(VERDICT_REGISTER, 4, "split", evidence, followup)
    info = ra.run(TODO, vrepo, NOW, apply=True, starts=STARTS, verdicts=bad)
    assert info["refused"] == 1 and "refusing to write" in info["error"]
    assert (vrepo / TODO.register).read_text(encoding="utf-8") == VERDICT_REGISTER
    assert not (vrepo / "work/archive").exists()


def test_a_second_run_without_verdicts_is_a_no_op_and_the_stale_file_refuses(vrepo):
    ra.run(TODO, vrepo, NOW, apply=True, starts=STARTS, verdicts=census(with_open=False))
    first = (vrepo / TODO.register).read_text(encoding="utf-8")
    again = ra.run(TODO, vrepo, NOW, apply=True, starts=STARTS)
    assert not again["applied"] and again["counts"].get("move", 0) == 0
    assert (vrepo / TODO.register).read_text(encoding="utf-8") == first
    assert again["counts"]["ambiguous"] == 2
    stale = ra.run(TODO, vrepo, NOW, apply=True, starts=STARTS, verdicts=census())
    assert stale["refused"] == 1 and (vrepo / TODO.register).read_text(encoding="utf-8") == first


def test_the_cli_takes_the_verdict_file_and_refuses_a_malformed_one(vrepo, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(ra, "REPO", vrepo)
    monkeypatch.setattr(ra, "git_gen_starts", lambda repo=None: STARTS)
    path = tmp_path / "verdicts.json"
    path.write_text(__import__("json").dumps(census(with_open=False)), encoding="utf-8")
    assert ra.main(["todo", "--verdicts", str(path), "--apply"]) == 0
    out = capsys.readouterr().out
    assert "verdicts 3 matched · 3 closed by verdict · 1 split row(s) added · refused 0" in out
    path.write_text(__import__("json").dumps({"rows": census()}), encoding="utf-8")   # not a list of records
    assert ra.main(["todo", "--verdicts", str(path), "--apply"]) == 2
    assert "expected a JSON list" in capsys.readouterr().out


def test_a_split_verdict_on_a_held_back_row_appends_no_followup(vrepo):
    info = ra.run(TODO, vrepo, NOW, apply=True, starts=STARTS,
                  verdicts=[record(VERDICT_REGISTER, 6, "split", SPLIT_EVIDENCE, "V-SPLIT-NEXT")])
    assert info["applied"] is False and info["split_rows_added"] == 0
    assert not info["plan"].split_rows
    assert {row.label(): row.verdict for row in info["plan"].rows}["V-RECENT"] == "recent"
    assert (vrepo / TODO.register).read_text(encoding="utf-8") == VERDICT_REGISTER


def test_only_an_archived_split_row_appends_its_followup(vrepo):
    verdicts = [record(VERDICT_REGISTER, 3, "closed"),
                record(VERDICT_REGISTER, 6, "split", SPLIT_EVIDENCE, "V-SPLIT-NEXT")]
    info = ra.run(TODO, vrepo, NOW, apply=True, starts=STARTS, verdicts=verdicts)
    assert info["applied"] and info["split_rows_added"] == 0
    new = (vrepo / TODO.register).read_text(encoding="utf-8")
    assert "V-SPLIT-NEXT" not in new and "**V-RECENT**" in new and "**V-CLOSED**" not in new


# ----------------------------------------------------------------- open: ruled sections leave, a stub stays
OPEN_TEXT = """# OPEN — register

## Live index

- §1 · ruled · old ruled thing

## §N — <title> (<date>)
- template, never moves

## §1 — Old ruled thing — RULED 2026-11-01
- **Ruling:** «yes» (2026-11-01)
tail line of one

## §2 — Fresh ruled thing — RULED 2026-11-20
- **Ruling:** «yes» (2026-11-20)

## §3 — Old open thing (asked 2026-11-01, owner not yet answered)
- still waiting

## §4 — Old closed but undated — CLOSED
- no date here

## §5 — Old answered — ANSWERED (2026-11-02)
- done (2026-11-02), see 2026-11-14 note
"""
OPEN_NOW = dt.datetime(2026, 11, 23, 12, 0, tzinfo=UTC)


@pytest.fixture
def open_repo(tmp_path, monkeypatch):
    path = tmp_path / "work/agents/registers/OPEN.md"
    path.parent.mkdir(parents=True)
    path.write_text(OPEN_TEXT, encoding="utf-8")
    monkeypatch.setattr(ra, "dirty", lambda _repo, _path: "")
    return tmp_path


def test_open_moves_only_old_ruled_sections_and_leaves_a_stub(open_repo):
    result = ra.plan_open(OPEN_TEXT, OPEN_NOW)
    verdicts = {r.heading.split(" — ")[0]: r.verdict for r in result.rows}
    assert verdicts["## §1"] == "move" and verdicts["## §5"] == "move"
    assert verdicts["## §2"] == "recent"           # 3 days old
    assert verdicts["## §3"] == "open"
    assert verdicts["## §4"] == "recent"           # undated stays
    assert verdicts["## §N"] == "open"             # the template never moves
    assert result.new.count("archived →") == 2
    assert "## §1 — Old ruled thing — RULED 2026-11-01 · archived → [OPEN_2026-11.md](../../archive/2026-11/OPEN_2026-11.md)\n" in result.new
    assert "tail line of one" not in result.new and "tail line of one" in result.moved


def test_open_apply_is_byte_for_byte_and_a_rerun_moves_nothing(open_repo):
    profile = ra.PROFILES["open"]
    info = ra.run(profile, open_repo, OPEN_NOW, apply=True, starts={})
    assert info["applied"] and info["counts"]["move"] == 2
    new = (open_repo / profile.register).read_text(encoding="utf-8")
    stored = (open_repo / "work/archive/2026-11/OPEN_2026-11.md").read_text(encoding="utf-8")
    assert stored.startswith("# OPEN — closed rows of `work/agents/registers/OPEN.md`")
    assert "## §1 — Old ruled thing — RULED 2026-11-01\n- **Ruling:** «yes» (2026-11-01)\ntail line of one\n" in stored
    have = Counter(new.splitlines()) + Counter(stored.splitlines())
    assert not (Counter(OPEN_TEXT.splitlines()) - have)          # every old line is in the live file or the archive
    again = ra.run(profile, open_repo, OPEN_NOW, apply=True, starts={})
    assert not again["applied"] and again["counts"].get("move", 0) == 0


def test_open_guard_refuses_a_section_that_would_vanish(open_repo, monkeypatch):
    real = ra.plan_open

    def lossy(text, now):
        plan = real(text, now)
        plan.moved = plan.moved.replace("tail line of one\n", "")
        return plan
    monkeypatch.setattr(ra, "plan_open", lossy)
    info = ra.run(ra.PROFILES["open"], open_repo, OPEN_NOW, apply=True, starts={})
    assert "refusing to write" in info["error"]
    assert (open_repo / "work/agents/registers/OPEN.md").read_text(encoding="utf-8") == OPEN_TEXT


GREEN_REGISTER = """# TODO — the only work queue
- 🟢 **ACCEPTED-WITH-EVIDENCE** `ea686a5f37` report `work/agents/reports/qa/2026_12_07_X.md` 2026-11-01
- 🟠 **A QUEUE ROW** `ea686a5f37` report `work/agents/reports/qa/2026_12_07_X.md` 2026-11-01
- 🟢 **SHA WITHOUT A REPORT** `ea686a5f37` 2026-11-01
- 🟢 **REPORT WITHOUT A SHA** report `work/agents/reports/qa/2026_12_07_X.md` 2026-11-01
- 🟢 **NOTHING AT ALL** 2026-11-01
- 🟢 **STILL FRESH** `ea686a5f37` report `work/agents/reports/qa/2026_12_07_X.md` 2026-11-16
- 🟢 **AN OPEN MARKER** `ea686a5f37` report `work/agents/reports/qa/2026_12_07_X.md` 2026-11-01 🔴 reopened by the census
- ✅ **CLOSED THE OLD WAY** `abc1234` 2026-11-01

## Execution order — read FIRST
- 🟢 **FROZEN ROW** `ea686a5f37` report `work/agents/reports/qa/2026_12_07_X.md` 2026-11-01
"""


@pytest.fixture
def grepo(tmp_path, monkeypatch):
    register = tmp_path / TODO.register
    register.parent.mkdir(parents=True)
    register.write_text(GREEN_REGISTER, encoding="utf-8")
    monkeypatch.setattr(ra, "dirty", lambda _repo, _path: "")
    return tmp_path


def test_the_green_arm_closes_a_sha_plus_its_own_report_and_nothing_else():
    got = verdicts(GREEN_REGISTER)
    assert got["ACCEPTED-WITH-EVIDENCE"] == "move"
    assert got["CLOSED THE OLD WAY"] == "move"
    for refused in ("A QUEUE ROW", "SHA WITHOUT A REPORT", "REPORT WITHOUT A SHA", "NOTHING AT ALL"):
        assert got[refused] == "open"                        # the arm is silent: no closure mark
    assert got["STILL FRESH"] == "recent"                     # same terms as ✅: the 48 h age gate still holds it
    assert got["AN OPEN MARKER"] == "ambiguous"               # same terms as ✅: an open marker keeps it
    assert got["FROZEN ROW"] == "frozen"                      # same terms as ✅: a frozen section keeps it


def test_the_green_arm_is_red_first_on_an_open_glyph_and_on_a_sha_without_a_report():
    """The three cases the brief names: silent on `🟠`, silent on `🟢` without a sha, moves `🟢` with sha + report."""
    one = "# T\n- 🟠 **OPEN-GLYPH** `ea686a5f37` report `work/agents/reports/qa/2026_12_07_X.md` 2026-11-01\n"
    assert verdicts(one) == {"OPEN-GLYPH": "open"}
    two = "# T\n- 🟢 **NO SHA** report `work/agents/reports/qa/2026_12_07_X.md` 2026-11-01\n"
    assert verdicts(two) == {"NO SHA": "open"}
    three = "# T\n- 🟢 **HAS BOTH** `ea686a5f37` report `work/agents/reports/qa/2026_12_07_X.md` 2026-11-01\n"
    result = ra.plan(three, TODO, STARTS, NOW)
    assert [row.verdict for row in result.rows] == ["move"]
    assert result.rows[0].rule == "🟢 + sha + report path"   # the journal's word for why it left
    assert verdicts("# T\n- ✅ **OLD** `abc1234` 2026-11-01\n") == {"OLD": "move"}
    assert ra.plan("# T\n- ✅ **OLD** `abc1234` 2026-11-01\n", TODO, STARTS, NOW).rows[0].rule == "✅ + sha"


TWELVE = ["RUNNER-LABELS", "LEARNER-VISIBLE-24-TRIAGE", "VOICE-LAB-PERSIST", "ASK-COMPOSER-AND-WHY-FOLLOWUP",
          "WORD-ADD-SENSE-FROM-CONTEXT", "DECK-NOTE-TWINS", "AUDIO-SONIOX-TEXTBOOKS-1206", "GRAMMAR-PAGEWEIGHT-TEST-R1",
          "MIC-MOMENT-BALLOT", "IA-N7A", "TESTER-3", "V03-THIRD-LOSS"]


def test_the_twelve_named_rows_move_in_one_run_when_each_carries_a_sha_and_its_report():
    """The trap report's twelve lanes, each in the shape the arm asks for: one run archives all twelve and names the rule."""
    text = "# TODO — the only work queue\n" + "".join(
        "- 🟢 **(`ea686a5f%d`) — %s accepted** report `work/agents/reports/qa/2026_11_01_%s.md` 2026-11-01\n"
        % (n, lane, lane) for n, lane in enumerate(TWELVE))
    assert [r.verdict for r in ra.plan(text, TODO, STARTS, NOW).rows] == ["move"] * 12


def test_the_archive_journal_names_the_rule_that_closed_each_row(grepo):
    info = ra.run(TODO, grepo, NOW, apply=True, starts=STARTS)
    assert info["applied"] and info["counts"]["move"] == 2
    assert info["rules"] == {"🟢 + sha + report path": 1, "✅ + sha": 1}
    new = (grepo / TODO.register).read_text(encoding="utf-8")
    stored = (grepo / "work/archive/2026-11/TODO_closed_2026-11.md").read_text(encoding="utf-8")
    assert ("<!-- rule «🟢 + sha + report path» · line 2 · **ACCEPTED-WITH-EVIDENCE** `ea686a5f37` report "
            "`work/agents/reports/qa/2026_12_07_X.md` 2026-11-01 -->\n") in stored
    assert "<!-- rule «✅ + sha» · line 9 · **CLOSED THE OLD WAY** `abc1234` 2026-11-01 -->\n" in stored
    assert stored.index("<!-- rule «") > stored.index("<!-- archived ")          # the journal sits under its batch
    assert "**A QUEUE ROW**" in new and "**SHA WITHOUT A REPORT**" in new          # the arm closed nothing else
    assert "**ACCEPTED-WITH-EVIDENCE**" not in new and "**CLOSED THE OLD WAY**" not in new
    records = {r["label"]: r for r in map(ra.row_record, ra.plan(GREEN_REGISTER, TODO, STARTS, NOW).rows)}
    assert records["ACCEPTED-WITH-EVIDENCE"]["rule"] == "🟢 + sha + report path"
    assert records["A QUEUE ROW"]["rule"] == "" and records["SHA WITHOUT A REPORT"]["rule"] == ""
