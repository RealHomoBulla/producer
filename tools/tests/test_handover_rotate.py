"""tools/handover_rotate.py: old `# NOW` blocks leave HANDOVER.md, nothing is lost, Standing stays."""
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools"))

import handover_rotate as hr  # noqa: E402

PAGE = """preamble line
# NOW — gen3 from 10:00Z
three-a
## Standing until changed
- early standing (in a kept block)
# NOW — gen2 ROTATED
two-a
# NOW — gen2 from 08:00Z
two-b
## Notes of gen2
two-notes
# NOW — gen1
one-a
## Standing until changed
- owner: always ship
- owner: no Fable
## Previous generation
- gen0: work/archive/x.md
## Scratch of gen1
one-scratch
"""


def _paths(tmp_path):
    handover = tmp_path / "work" / "agents" / "state" / "HANDOVER.md"
    handover.parent.mkdir(parents=True)
    handover.write_text(PAGE, encoding="utf-8")
    return handover, tmp_path / "work" / "archive" / "2026-11" / "HANDOVER_rotated_2026-11.md"


def test_dry_run_writes_nothing(tmp_path):
    handover, archive = _paths(tmp_path)
    result = hr.rotate(handover, archive)
    assert result["applied"] is False and result["moved_bytes"] > 0
    assert handover.read_text(encoding="utf-8") == PAGE and not archive.exists()


def test_apply_keeps_two_blocks_and_standing_and_moves_the_rest(tmp_path):
    handover, archive = _paths(tmp_path)
    assert hr.rotate(handover, archive, apply=True, stamp="T")["applied"] is True
    new, old = handover.read_text(encoding="utf-8"), archive.read_text(encoding="utf-8")
    for kept in ("preamble line", "three-a", "- early standing", "two-a", "- owner: always ship", "- owner: no Fable",
                 "- gen0: work/archive/x.md"):
        assert kept in new and kept not in old, kept
    for moved in ("# NOW — gen2 from 08:00Z", "two-b", "two-notes", "# NOW — gen1", "one-a", "one-scratch"):
        assert moved in old and moved not in new, moved
    assert new.index("# NOW — gen3") < new.index("# NOW — gen2 ROTATED") < new.index("- owner: always ship")
    assert "(../../archive/2026-11/HANDOVER_rotated_2026-11.md)" in new
    assert new.count("## Standing until changed") == 2 and new.count("## Previous generation") == 1


def test_no_line_of_the_old_page_is_lost(tmp_path):
    handover, archive = _paths(tmp_path)
    hr.rotate(handover, archive, apply=True)
    both = handover.read_text(encoding="utf-8") + archive.read_text(encoding="utf-8")
    assert [line for line in PAGE.splitlines() if line not in both.splitlines()] == []


def test_second_run_moves_nothing_and_changes_nothing(tmp_path):
    handover, archive = _paths(tmp_path)
    hr.rotate(handover, archive, apply=True, stamp="T")
    first = (handover.read_bytes(), archive.read_bytes())
    again = hr.rotate(handover, archive, apply=True, stamp="T")
    assert again["moved_bytes"] == 0 and (handover.read_bytes(), archive.read_bytes()) == first


def test_later_rotation_goes_above_the_earlier_one_and_adds_no_second_pointer(tmp_path):
    handover, archive = _paths(tmp_path)
    hr.rotate(handover, archive, apply=True, stamp="first")
    handover.write_text("# NOW — gen4\nfour-a\n" + handover.read_text(encoding="utf-8"), encoding="utf-8")
    hr.rotate(handover, archive, apply=True, stamp="second")
    old, new = archive.read_text(encoding="utf-8"), handover.read_text(encoding="utf-8")
    assert old.startswith("# HANDOVER — rotated")
    assert old.index("rotated second") < old.index("# NOW — gen2 ROTATED") < old.index("rotated first") < old.index("one-a")
    assert new.count("HANDOVER_rotated_2026-11.md") == 2          # one pointer line: link text + link target
    assert "four-a" in new and "three-a" in new and "two-a" not in new


def test_keep_one_and_a_page_without_blocks(tmp_path):
    handover, archive = _paths(tmp_path)
    hr.rotate(handover, archive, keep=1, apply=True)
    assert "# NOW — gen2 ROTATED" not in handover.read_text(encoding="utf-8")
    handover.write_text("no headings here\n", encoding="utf-8")
    assert "error" in hr.rotate(handover, archive, apply=True)
    assert handover.read_text(encoding="utf-8") == "no headings here\n"


def test_the_guard_names_a_lost_line():
    assert hr.nothing_lost("a\nb\nb\n", "a\nb\n", "") == ["b"]
    assert hr.nothing_lost("a\nb\n", "a\n", "b\n") == []


def test_archive_file_is_the_month_folder():
    import datetime
    path = hr.archive_path(Path("/r"), datetime.date(2026, 12, 3))
    assert str(path) == "/r/work/archive/2026-12/HANDOVER_rotated_2026-12.md"


def test_rotate_refuses_and_writes_nothing_when_a_line_would_be_lost(tmp_path, monkeypatch):
    handover, archive = _paths(tmp_path)
    real = hr.plan
    monkeypatch.setattr(hr, "plan", lambda text, keep=2: (real(text, keep)[0], real(text, keep)[1].replace("one-a\n", "")))
    result = hr.rotate(handover, archive, apply=True)
    assert "would be lost" in result.get("error", "") and "one-a" in result["error"]
    assert handover.read_text(encoding="utf-8") == PAGE and not archive.exists()
