#!/usr/bin/env python3
r"""Why a tool of its own and not a profile of `tools/register_archive.py`: that tool moves list items (`- ` rows) by a closure mark;
these two logs are cut by DATE, and their units are different (a REPORTS row is one table line, a WORKLOG unit is a day section
or a dated bullet). It borrows that tool's `write_atomic` and `dirty` and nothing else.

Before a byte is written the tool proves that the old file's lines == the new file's lines + the moved lines (as multisets, the
one pointer paragraph aside) and that each old archive survives inside its new one; the archives are written first, the register
second, each through a temp file + rename; after the write the files are read back and every old line is looked up again.
`--apply` refuses while `git status --short` shows the register or an archive modified (another seat's hunk), and aborts if the
register changed between the read and the rename; `--allow-dirty` is for the Producer cutting its own uncommitted edits.
Commit the register and every archive in ONE commit.

Stdlib only. Exit 0 = done or nothing to move, 2 = refused."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import register_archive as ra     # write_atomic, dirty

REPO = Path(__file__).resolve().parents[1]
UTC = dt.timezone.utc

DATE_RE = re.compile(r"(?<![0-9])(20\d\d)-(\d\d)-(\d\d)(?![0-9])")
WORKLOG_START = re.compile(r"^(?:#{1,6} ?(?:gen ?\d+ [·—-] )?|- )?(20\d\d)-(\d\d)-(\d\d)(?![0-9])")
TABLE_HEADER = re.compile(r"^\|\s*report\s*\|", re.IGNORECASE)
TABLE_RULE = re.compile(r"^\|[\s:|-]+\|\s*$")


@dataclass(frozen=True)
class Profile:
    name: str
    register: str                 # repo-relative live file
    stem: str
    pointer: str                  # the one paragraph the live file gets under its title


PROFILES: dict[str, Profile] = {
    "reports": Profile(
        "reports", "work/agents/registers/REPORTS.md", "REPORTS",
        "Rows of finished months live in `work/archive/<YYYY-MM>/REPORTS_*.md` (cut by "
        "`python tools/log_months.py reports --apply`; the first file there holds everything before 10 November); "
        "search them with `python tools/context_index.py rows reports <id> --archive`."),
    "worklog": Profile(
        "worklog", "work/agents/WORKLOG.md", "WORKLOG",
        "Days before the last three live in `work/archive/<YYYY-MM>/WORKLOG_<YYYY-MM>.md` (cut by "
        "`python tools/log_months.py worklog --apply`); search them with "
        "`python tools/context_index.py rows worklog <word> --archive`. New entries go at the BOTTOM."),
}


@dataclass
class Unit:
    lines: list[str]
    date: dt.date | None = None
    verdict: str = ""
    target: str = ""              # repo-relative archive file when it moves
    start: int = 1                # 1-based line of its first line in the old file

    @property
    def text(self) -> str:
        return "".join(self.lines)

    @property
    def size(self) -> int:
        return len(self.text.encode())


@dataclass
class Plan:
    profile: Profile
    old: str
    live: str
    units: list[Unit]
    moved: dict[str, list[Unit]] = field(default_factory=dict)      # archive file -> units, in the old order
    extras: list[str] = field(default_factory=list)                 # lines the live file gained (the pointer paragraph)
    table_header: list[str] = field(default_factory=list)           # REPORTS: header + rule lines, for the archive batches


# ----------------------------------------------------------------- parsing
def split_lines(text: str) -> list[str]:
    """Lines with their endings, cut on `\\n` only (`str.splitlines` would also cut on U+2028, form feed, …)."""
    return re.findall(r"[^\n]*\n|[^\n]+", text)


def valid_date(y: str, m: str, d: str) -> dt.date | None:
    try:
        return dt.date(int(y), int(m), int(d))
    except ValueError:
        return None


def first_date(line: str) -> dt.date | None:
    for y, m, d in DATE_RE.findall(line):
        found = valid_date(y, m, d)
        if found:
            return found
    return None


def reports_units(lines: list[str]) -> list[Unit]:
    pointer = PROFILES["reports"].pointer
    units: list[Unit] = []
    for number, line in enumerate(lines, 1):
        bare = line.strip()
        if units and bare in ("", "|"):
            units[-1].lines.append(line)        # a blank line or a stray `|` line belongs to the row above
            continue
        # the pointer paragraph this tool wrote under the title is not a row: whatever date its text holds, it stays
        units.append(Unit([line], first_date(line) if bare and bare != pointer else None, start=number))
    return units


def worklog_units(lines: list[str]) -> list[Unit]:
    units: list[Unit] = [Unit([])]              # the preamble: the title and what precedes the first dated line
    for number, line in enumerate(lines, 1):
        match = WORKLOG_START.match(line)
        found = valid_date(*match.groups()) if match else None
        if found:
            units.append(Unit([line], found, start=number))
        else:
            units[-1].lines.append(line)
    return [u for u in units if u.lines]


# ----------------------------------------------------------------- paths
def archive_rel(profile: Profile, day: dt.date) -> str:
    month = "%04d-%02d" % (day.year, day.month)
    return "work/archive/%s/%s_%s.md" % (month, profile.stem, month)


WEEK_DEFAULT_DAYS = 7


def week_cutoff(today: dt.date, days: int = WEEK_DEFAULT_DAYS) -> dt.date:
    """Rows dated BEFORE `today - days` move (the last `days` calendar days stay live)."""
    return today - dt.timedelta(days=days)


def archive_files(repo: Path = REPO, name: str = "reports") -> list[Path]:
    stem = PROFILES[name].stem
    found = [p for p in (repo / "work" / "archive").glob("*/%s_*.md" % stem) if p.is_file()]
    return sorted(found, reverse=True)


def register_text(repo: Path = REPO, name: str = "reports") -> str:
    parts = [(repo / PROFILES[name].register).read_text(encoding="utf-8", errors="replace")]
    parts += [p.read_text(encoding="utf-8", errors="replace") for p in archive_files(repo, name)]
    return "\n".join(parts)


# ----------------------------------------------------------------- the rule
def pointer_lines(live: list[str], pointer: str) -> tuple[list[str], list[str]]:
    """Insert the pointer paragraph under the title (after its first blank line). Returns (lines, the lines added)."""
    if any(line.rstrip("\n") == pointer for line in live):
        return live, []
    at = next((n for n, line in enumerate(live) if line.startswith("# ")), 0) + 1
    if at < len(live) and not live[at].strip():
        at += 1
    out = live[:at] + [pointer + "\n"] + live[at:]
    added = [pointer]
    if at + 1 >= len(out) or out[at + 1].strip():
        out.insert(at + 1, "\n")                # the paragraph needs a blank line after it (a table must not touch it)
        added.append("")
    return out, added


def build_plan(profile: Profile, text: str, units: list[Unit], keep, target) -> Plan:
    """`keep(unit)` -> True when the unit stays; `target(unit)` -> the repo-relative archive file for a moved one."""
    kept: list[str] = []
    moved: dict[str, list[Unit]] = {}
    for unit in units:
        if unit.date is None or keep(unit):
            unit.verdict = "stay" if unit.date else "undated"
            kept += unit.lines
            continue
        unit.verdict, unit.target = "move", target(unit)
        moved.setdefault(unit.target, []).append(unit)
    plan = Plan(profile, text, "".join(kept), units, moved)
    if moved:
        lines, plan.extras = pointer_lines(kept, profile.pointer)
        plan.live = "".join(lines)
    if profile.name == "reports":
        every = split_lines(text)
        for n, line in enumerate(every):
            if TABLE_HEADER.match(line):
                plan.table_header = [line]
                if n + 1 < len(every) and TABLE_RULE.match(every[n + 1]):
                    plan.table_header.append(every[n + 1])
                break
    return plan


def plan_reports_week(text: str, today: dt.date, days: int = WEEK_DEFAULT_DAYS, into: str = "") -> Plan:
    """The week cut: rows older than `days` days leave to the archive of their own month; same byte-for-byte proof."""
    cutoff = week_cutoff(today, days)
    return build_plan(PROFILES["reports"], text, reports_units(split_lines(text)), keep=lambda u: u.date >= cutoff,
                      target=lambda u: into or archive_rel(PROFILES["reports"], u.date))


def plan_reports(text: str, cutoff: dt.date, into: str = "") -> Plan:
    profile = PROFILES["reports"]
    units = reports_units(split_lines(text))
    return build_plan(profile, text, units, keep=lambda u: u.date >= cutoff,
                      target=lambda u: into or archive_rel(profile, u.date))


def plan_worklog(text: str, first_kept_day: dt.date, into: str = "") -> Plan:
    profile = PROFILES["worklog"]
    units = worklog_units(split_lines(text))
    return build_plan(profile, text, units, keep=lambda u: u.date >= first_kept_day,
                      target=lambda u: into or archive_rel(profile, u.date))


# ----------------------------------------------------------------- the proof
def lines_of(text: str) -> Counter:
    return Counter(line.rstrip("\n") for line in split_lines(text))


def prove_partition(old: str, live: str, moved_text: str, extras: list[str]) -> list[str]:
    """Problems that forbid writing: old lines == live lines + moved lines, the pointer paragraph aside."""
    have = lines_of(live) + lines_of(moved_text)
    have -= Counter(extras)
    want = lines_of(old)
    problems = []
    lost, extra = want - have, have - want
    if lost:
        problems.append("%d line(s) would be lost, first: %r" % (sum(lost.values()), next(iter(lost))[:120]))
    if extra:
        problems.append("%d line(s) would appear from nowhere, first: %r" % (sum(extra.values()), next(iter(extra))[:120]))
    return problems


def compose_archive(before: str | None, header: str, comment: str, table_header: list[str], moved: str) -> str:
    """The new archive file: its first line, the new batch on top, then every older batch untouched."""
    if not moved.endswith("\n"):
        moved += "\n"
    batch = "\n%s\n\n" % comment + "".join(table_header) + moved
    if before is None:
        return header + "\n" + batch
    first, _, rest = before.partition("\n")
    return first + "\n" + batch + "\n" + rest


def archive_header(profile: Profile, rel: str) -> str:
    return ("# %s — moved byte for byte from `%s` by `tools/log_months.py %s --apply`, newest batch first"
            % (Path(rel).stem, profile.register, profile.name))


def run(profile: Profile, repo: Path, now: dt.datetime, apply: bool = False, cutoff: dt.date | None = None,
        into: str = "", keep_days: int = 3, allow_dirty: bool = False, week_days: int | None = None,
        fit_cap: int | None = None) -> dict:
    register = repo / profile.register
    if not register.is_file():
        return {"error": "%s not found" % register}
    if apply and not allow_dirty:
        busy = ra.dirty(repo, register)
        if busy:
            return {"error": "%s has uncommitted changes (%s): wait for that seat and retry, or --allow-dirty if they "
                             "are yours" % (profile.register, busy.splitlines()[0])}
    with open(register, encoding="utf-8", newline="") as handle:     # read whole BEFORE anything is opened for write
        old = handle.read()
    today = now.astimezone(UTC).date()
    if profile.name == "reports" and week_days is not None:
        if fit_cap is not None:        # --fit: the widest keep window (<= week_days) whose live file fits the cap
            while week_days > 0 and len(plan_reports_week(old, today, week_days, into).live.encode()) > fit_cap:
                week_days -= 1
        plan = plan_reports_week(old, today, week_days, into)
        rule = "rows dated before %s (the last %d calendar days stay)" % (week_cutoff(today, week_days), week_days)
    elif profile.name == "reports":
        cutoff = cutoff or today.replace(day=1)
        plan = plan_reports(old, cutoff, into)
        rule = "rows dated before %s" % cutoff
    else:
        first = today - dt.timedelta(days=keep_days - 1)
        plan = plan_worklog(old, first, into)
        rule = "days before %s (the last %d calendar days stay)" % (first, keep_days)
    moved_units = [u for group in plan.moved.values() for u in group]
    moved_text = "".join(u.text for u in moved_units)
    counts = Counter(u.verdict for u in plan.units)
    info = {"register": profile.register, "rule": rule, "units": len(plan.units), "counts": dict(counts),
            "old_bytes": len(old.encode()), "new_bytes": len(plan.live.encode()), "moved_bytes": len(moved_text.encode()),
            "old_lines": len(split_lines(old)), "new_lines": len(split_lines(plan.live)),
            "moved_lines": len(split_lines(moved_text)), "pointer_lines": len(plan.extras),
            "archives": {}, "applied": False, "plan": plan}
    if not moved_units:
        return info
    problems = prove_partition(old, plan.live, moved_text, plan.extras)
    if problems:
        return {"error": "refusing to write: " + "; ".join(problems)}
    stamp = now.astimezone(UTC).strftime("%Y-%m-%d %H:%MZ")
    writes: list[tuple[Path, str]] = []
    for rel, group in plan.moved.items():
        path = repo / rel
        if apply and not allow_dirty and path.exists():
            busy = ra.dirty(repo, path)
            if busy:
                return {"error": "%s has uncommitted changes (%s): wait for that seat and retry" % (rel, busy.splitlines()[0])}
        before = path.read_text(encoding="utf-8") if path.exists() else None
        text = "".join(u.text for u in group)
        comment = "<!-- archived %s by tools/log_months.py from %s: %d units, %d bytes, from line %d… -->" % (
            stamp, profile.register, len(group), len(text.encode()), group[0].start)
        new_archive = compose_archive(before, archive_header(profile, rel), comment, plan.table_header, text)
        want = lines_of(before or "") + lines_of(text)
        if want - lines_of(new_archive):
            return {"error": "refusing to write: %s would lose %d line(s)" % (rel, sum((want - lines_of(new_archive)).values()))}
        writes.append((path, new_archive))
        info["archives"][rel] = {"units": len(group), "bytes_added": len(text.encode()), "bytes": len(new_archive.encode()),
                                 "new_file": before is None}
    if not apply:
        return info
    with open(register, encoding="utf-8", newline="") as handle:
        if handle.read() != old:                                      # the Producer wrote while we were composing
            return {"error": "%s changed while the tool was working; nothing was written, retry" % profile.register}
    for path, text in writes:
        ra.write_atomic(path, text)
    ra.write_atomic(register, plan.live)
    info["applied"] = True
    missing = read_back(old, register, [p for p, _ in writes] + [p for p in archive_files(repo, profile.name)])
    info["missing_after_write"] = missing
    return info


def read_back(old: str, live: Path, archives: list[Path]) -> int:
    """Re-read the files from disk: how many old lines (as a multiset) are in neither the live file nor the archives."""
    have = lines_of(live.read_text(encoding="utf-8"))
    for path in dict.fromkeys(archives):
        have += lines_of(path.read_text(encoding="utf-8"))
    return sum((lines_of(old) - have).values())


# ----------------------------------------------------------------- command line
def unit_record(unit: Unit) -> dict:
    return {"lines": len(unit.lines), "bytes": unit.size, "date": unit.date.isoformat() if unit.date else None,
            "verdict": unit.verdict, "target": unit.target, "head": unit.lines[0].strip()[:80]}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("profile", choices=sorted(PROFILES))
    parser.add_argument("--apply", action="store_true", help="write the archives and the live file (default: dry run)")
    parser.add_argument("--allow-dirty", action="store_true", help="apply although the file has uncommitted edits (yours)")
    parser.add_argument("--cutoff", help="reports: rows dated BEFORE this day move (default: the 1st of this month, UTC)")
    parser.add_argument("--week", nargs="?", type=int, const=-1, default=None, metavar="N",
                        help="reports: rows older than N days move to the archive of their month, "
                             "work/archive/<YYYY-MM>/REPORTS_<YYYY-MM>.md (default 7; bare --week = 7)")
    parser.add_argument("--fit", action="store_true",
                        help="reports --week N: keep the widest window <= N days (default 7) that brings the live file under its "
                             "cap in tools/workspace_caps.json; the batch goes to the row's month archive REPORTS_<YYYY-MM>.md")
    parser.add_argument("--into", help="one named archive file (repo-relative) instead of one per month")
    parser.add_argument("--keep-days", type=int, default=3, help="worklog: calendar days that stay (default 3)")
    parser.add_argument("--json", help="write every unit's verdict to this file")
    parser.add_argument("--now", help="pretend it is this UTC time (YYYY-MM-DDTHH:MM), for rehearsals")
    args = parser.parse_args(argv)
    profile = PROFILES[args.profile]
    now = dt.datetime.fromisoformat(args.now).replace(tzinfo=UTC) if args.now else dt.datetime.now(UTC)
    cutoff = dt.date.fromisoformat(args.cutoff) if args.cutoff else None
    if args.week is not None and args.profile != "reports":
        print("log_months: --week is reports-only (worklog keeps its --keep-days rule)")
        return 2
    if args.week is not None and cutoff is not None:
        print("log_months: --week and --cutoff exclude each other (a week cut names its own cutoff)")
        return 2
    week_days = WEEK_DEFAULT_DAYS if args.week == -1 else args.week
    if args.fit and args.week is None:
        print("log_months: --fit needs --week [N]")
        return 2
    fit_cap = None
    if args.fit:
        import workspace_size
        fit_cap = workspace_size.load_caps()["caps"][profile.register]["cap"]
    info = run(profile, REPO, now, args.apply, cutoff, args.into or "", args.keep_days, args.allow_dirty,
               week_days=week_days, fit_cap=fit_cap)
    if "error" in info:
        print("log_months: " + info["error"])
        return 2
    plan: Plan = info.pop("plan")
    if args.json:
        Path(args.json).write_text(json.dumps({**info, "units_detail": [unit_record(u) for u in plan.units]},
                                              ensure_ascii=False, indent=1), encoding="utf-8")
    counts = info["counts"]
    print("log_months %s: %d units · move %d · stay %d · undated (stay) %d · rule: %s"
          % (args.profile, info["units"], counts.get("move", 0), counts.get("stay", 0), counts.get("undated", 0), info["rule"]))
    if not counts.get("move"):
        print("log_months: nothing to move (%d bytes)" % info["old_bytes"])
        return 0
    verb = "archived" if info["applied"] else "would archive"
    print("log_months: %s %d -> %d bytes (%d -> %d lines); %d bytes / %d lines moved, %d pointer line(s) added"
          % (verb, info["old_bytes"], info["new_bytes"], info["old_lines"], info["new_lines"], info["moved_bytes"],
             info["moved_lines"], info["pointer_lines"]))
    for rel, row in info["archives"].items():
        print("  %s: +%d units, %d bytes%s" % (rel, row["units"], row["bytes"], " (new file)" if row["new_file"] else ""))
    if info["applied"]:
        print("log_months: read back from disk: %d old line(s) missing (must be 0)" % info["missing_after_write"])
        print("log_months: commit ALL in one commit: git add -- <new archive files>; git commit --only -m \"…\" -- %s %s"
              % (profile.register, " ".join(info["archives"])))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
