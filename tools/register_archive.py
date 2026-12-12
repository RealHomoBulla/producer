#!/usr/bin/env python3
r"""Move closed rows of a live register to the month archive, byte for byte.

python tools/register_archive.py todo                 # dry run: what would move, what stays and why
python tools/register_archive.py todo --apply         # write the archive, then the register
python tools/register_archive.py todo --json out.json # every row's verdict, for a report
python tools/register_archive.py todo --verdicts .runtime/todo-ambiguous.json   # a census judges the ambiguous rows
python tools/register_archive.py polishing            # profiles `polishing` and `selfcheck` (lane fws-2)

A row is a top-level list item (`- ` at column 0) with its indented continuation lines (a blank line
followed by an indented line stays inside the row). Headings, prose, tables and blank lines between rows
never move. Which rows move is the profile's small table (`PROFILES`), not code per register:

Readers of closed rows (`tools/blitz.py`, `tools/ruling_gate.py`, `tools/context_index.py rows … --archive`)
read the archive files through `archive_files()`.

Stdlib only. Exit 0 = done or nothing to move, 2 = refused (missing file, guard, dirty register)."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
UTC = dt.timezone.utc

SHA = r"[`\[(](?=[0-9a-f]*[a-f])[0-9a-f]{7,40}[`\])]"   # a commit sha; at least one letter, so `20261116` is not one
REPORT_PATH = r"work/agents/reports/[\w./-]+\.md"
WAITING = r"\b[Ww]ait(?:s|ing)?\b|\bждёт\b|\bждет\b|\bожида(?:ет|ют|ние|ния)\b"
OPEN_MARKS = ("🟡", "🔴", "🔵", r"\bHOLD\b", "⚑", WAITING)
GREEN = "🟢"


@dataclass(frozen=True)
class Profile:
    register: str                     # repo-relative live register
    archive: str
    closure: tuple                    # groups of regexes; one whole group present = closed
    open_marks: tuple = ()            # any present in a closed row = ambiguous, kept
    min_age_hours: int = 0
    frozen: tuple = ()                # heading prefixes whose rows never move
    pointer_section: str = ""         # heading the one pointer line goes under
    pointer: str = ""
    layout: str = ""                  # `selfcheck`: also put the page in its documented order (see `selfcheck_layout`)
    rule_names: tuple = ()


PROFILES: dict[str, Profile] = {
    "todo": Profile(
        register="work/agents/registers/TODO.md", archive="TODO_closed",
        closure=(("✅", SHA), ("🪦",), (r"\bCLOSED\b",), ("ЗАКРЫТО",),
                 ("^- " + GREEN, SHA, REPORT_PATH)),
        rule_names=("✅ + sha", "🪦", "CLOSED", "ЗАКРЫТО", "🟢 + sha + report path"),
        open_marks=OPEN_MARKS, min_age_hours=48, frozen=("## Execution order",),
        pointer_section="## Done (recent)",
        pointer="- Closed rows older than 48 h live in `work/archive/<YYYY-MM>/TODO_closed_<YYYY-MM>.md` (moved byte for "
                "byte by `tools/register_archive.py todo --apply`); search them with "
                "`python tools/context_index.py rows todo <id> --archive` or `grep -n <id> work/archive/*/TODO_closed_*.md`."),
    # fws-2: every `- [x]` row moves, whatever its date (no age gate).
    "polishing": Profile(
        register="work/agents/registers/POLISHING_TODO.md", archive="POLISHING_closed",
        closure=((r"^- \[[xX]\]",),)),
    "selfcheck": Profile(
        register="work/agents/state/SELF_CHECK.md", archive="SELF_CHECK_closed",
        closure=((r"^- \[[xX]\]",),), frozen=("## Standing until changed",),
        pointer_section="## Kept or dropped", layout="selfcheck",
        pointer="- Closed `- [x]` lines live in `work/archive/<YYYY-MM>/SELF_CHECK_closed_<YYYY-MM>.md` (moved byte for byte by "
                "`tools/register_archive.py selfcheck --apply` at rotation); search them with "
                "`grep -n <text> work/archive/*/SELF_CHECK_closed_*.md`."),
}

PROFILES["open"] = Profile(register="work/agents/registers/OPEN.md", archive="OPEN", closure=(), min_age_hours=7 * 24)

OPEN_LINE = re.compile(r"^- \[ \]")
CLOSED_LINE = re.compile(r"^- \[[xX]\]")


def max_l_number(texts) -> int:
    """Highest `L<n>` id over the given register texts (the live file and its archives): the next free id is this + 1."""
    return max([int(n) for t in texts for n in re.findall(r"\bL(\d+)\b", t)] or [0])


def selfcheck_layout(lines: list[str], rows: list["Row"], pointer: str) -> tuple[str, bool]:
    """SELF_CHECK in its documented order, no line's text changed.

    title + rules, `## Open` with every `- [ ]` row (those above the title, in `## Open` and in `## Kept or dropped`, in
    that order), `## Kept or dropped` = heading + one pointer line + the lines that are neither `- [ ]` nor `- [x]` rows,
    `## Standing until changed` untouched. The caller already knows which rows are `- [x]` (they move to the archive).
    Raises ValueError when a line sits where the layout has no place for it (prose between the sections)."""
    def at(prefix: str) -> int:
        hits = [n for n, line in enumerate(lines) if line.startswith(prefix)]
        if len(hits) != 1:
            raise ValueError("expected exactly one %r heading, found %d" % (prefix, len(hits)))
        return hits[0]
    title, opn, kept, stand = at("# SELF_CHECK"), at("## Open"), at("## Kept or dropped"), at("## Standing until changed")
    if not title < opn < kept < stand:
        raise ValueError("headings are not in the order title, Open, Kept or dropped, Standing")
    in_rows = {n for r in rows for n in range(r.start, r.start + len(r.lines))}
    for n, line in enumerate(lines):
        if n < kept and line.strip() and n not in in_rows and not line.startswith("#") and not title < n < opn:
            raise ValueError("line %d is prose outside the rules block: %r" % (n + 1, line[:80]))
    opened, gone = [], set()
    for r in rows:
        if r.start >= stand:
            continue
        if r.verdict == "move" or OPEN_LINE.match(r.lines[0]):
            gone.update(range(r.start, r.start + len(r.lines)))
            if r.verdict != "move":
                opened.append(r)
    plain = [lines[n] for n in range(kept + 1, stand) if n not in gone and lines[n].strip()]   # plain rows + their prose, in order
    out = lines[title:opn]
    out.append(lines[opn])
    out += [l if l.endswith("\n") else l + "\n" for r in opened for l in r.lines]
    out.append("\n")
    out.append(lines[kept])
    added = False
    if pointer not in [l.rstrip("\n") for l in plain]:
        out.append(pointer + "\n")
        added = True
    out += [l if l.endswith("\n") else l + "\n" for l in plain]
    out.append("\n")
    out += lines[stand:]
    return "".join(out), added

DATE_RE = re.compile(r"\b(20\d\d)-(\d\d)-(\d\d)\b")
GEN_RE = re.compile(r"\bgen ?(\d{1,4})\b")
PRODUCER_GEN_RE = re.compile(r"^(?:Producer |HANDOVER(?:/TODO)? )?gen ?(\d+)\b")


@dataclass
class Row:
    start: int                        # 0-based index of the first line
    lines: list[str]                  # with their line endings
    heading: str
    frozen: bool
    verdict: str = ""                 # move / open / recent / ambiguous / frozen
    reason: str = ""
    when: str = ""
    rule: str = ""                    # the closure rule that closed it (empty while open): the journal's word

    @property
    def text(self) -> str:
        return "".join(self.lines)

    def label(self) -> str:
        first = self.lines[0].rstrip("\n")
        m = re.search(r"\*\*`?([^*`]{1,60})`?\*\*", first)
        return (m.group(1) if m else first[2:62]).strip()

    def journal_name(self, width: int = 100) -> str:
        """The row named the way the archive journal can quote it: its bullet and glyph off, spaces collapsed,
        cut at a word (with an ellipsis) so a long row still reads as a name and never as half a word."""
        first = self.lines[0].rstrip("\n")
        first = first[2:] if first.startswith("- ") else first
        if first and not (first[0].isalnum() or first[0] in "*[`_"):        # the glyph itself, when there is one
            first = first.split(" ", 1)[1] if " " in first else ""
        first = re.sub(r"\s+", " ", first).strip()
        if len(first) <= width:
            return first
        return first[:width].rsplit(" ", 1)[0] + " …"


@dataclass
class Plan:
    old: str
    new: str
    moved: str
    rows: list[Row] = field(default_factory=list)
    pointer_added: bool = False
    split_rows: list[str] = field(default_factory=list)   # the new open rows a `split` verdict appends
    mismatches: list[str] = field(default_factory=list)    # verdict records that do not fit their row: refuse
    verdicts_matched: int = 0
    closed_by_verdict: int = 0
    added: str = ""                                        # exactly the text the split rows appended (the guard knows it)


# ----------------------------------------------------------------- parsing
def split_rows(text: str, frozen: tuple = ()) -> tuple[list[str], list[Row]]:
    """(all lines, rows). Rows keep their line endings; everything else is static."""
    lines = text.splitlines(keepends=True)
    rows: list[Row] = []
    heading, frozen_level = "", 0
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("#"):
            level = len(line) - len(line.lstrip("#"))
            heading = line.strip()
            if frozen_level and level <= frozen_level:
                frozen_level = 0
            if any(line.startswith(prefix) for prefix in frozen):
                frozen_level = level
            i += 1
            continue
        if not line.startswith("- "):
            i += 1
            continue
        j = i + 1
        while j < len(lines):
            nxt = lines[j]
            if nxt.strip() and nxt[:1] in (" ", "\t"):
                j += 1
                continue
            if not nxt.strip():          # blank: inside the row only when an indented line follows
                k = j
                while k < len(lines) and not lines[k].strip():
                    k += 1
                if k < len(lines) and lines[k][:1] in (" ", "\t"):
                    j = k
                    continue
            break
        rows.append(Row(i, lines[i:j], heading, bool(frozen_level)))
        i = j
    return lines, rows


# ----------------------------------------------------------------- dating
def git_gen_starts(repo: Path = REPO) -> dict[int, dt.datetime]:
    """generation -> UTC time of its first `Producer genNNN` commit (empty when git is unavailable)."""
    try:
        out = subprocess.run(["git", "-C", str(repo), "log", "--format=%aI%x09%s"], capture_output=True,
                             text=True, encoding="utf-8", errors="replace", timeout=60, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    starts: dict[int, dt.datetime] = {}
    for line in out.splitlines():
        stamp, _, subject = line.partition("\t")
        m = PRODUCER_GEN_RE.match(subject)
        if not m:
            continue
        when = dt.datetime.fromisoformat(stamp).astimezone(UTC)
        gen = int(m.group(1))
        if gen not in starts or when < starts[gen]:
            starts[gen] = when
    return starts


def gen_end(gen: int, starts: dict[int, dt.datetime], now: dt.datetime) -> dt.datetime:
    """When generation `gen` ended: the start of the next known generation, else now (still running)."""
    later = [when for g, when in starts.items() if g > gen]
    return min(later) if later else now


def newest_time(text: str, starts: dict[int, dt.datetime], now: dt.datetime) -> dt.datetime | None:
    """The latest moment the row's own dates allow (a date counts as the end of its day, UTC)."""
    found: list[dt.datetime] = []
    for y, m, d in DATE_RE.findall(text):
        try:
            found.append(dt.datetime(int(y), int(m), int(d), tzinfo=UTC) + dt.timedelta(days=1))
        except ValueError:
            continue
    for g in GEN_RE.findall(text):
        found.append(gen_end(int(g), starts, now))
    return max(found) if found else None


# ----------------------------------------------------------------- the rule
def _has(pattern: str, text: str) -> bool:
    return bool(re.search(pattern, text, re.MULTILINE))


def rule_name(profile: Profile, index: int) -> str:
    """What to call closure group `index` in the journal (a profile may leave the names out)."""
    return profile.rule_names[index] if index < len(profile.rule_names) else "rule %d" % (index + 1)


def classify(row: Row, profile: Profile, starts: dict[int, dt.datetime], now: dt.datetime) -> None:
    text = row.text
    if row.frozen:
        row.verdict, row.reason = "frozen", "under " + row.heading
        return
    closed = [n for n, group in enumerate(profile.closure) if all(_has(p, text) for p in group)]
    if not closed:
        row.verdict, row.reason = "open", "no closure mark"
        return
    row.rule = rule_name(profile, closed[0])
    marks = [p for p in profile.open_marks if _has(p, text)]
    if marks:
        shown = ", ".join("waiting words" if p == WAITING else p.replace(r"\b", "") for p in marks)
        row.verdict, row.reason = "ambiguous", "closure mark AND open marker " + shown
        return
    when = newest_time(text, starts, now)
    row.when = when.strftime("%Y-%m-%d %H:%MZ") if when else "no date"
    if profile.min_age_hours > 0 and when and now - when <= dt.timedelta(hours=profile.min_age_hours):
        row.verdict, row.reason = "recent", "newest date %s is within %d h" % (row.when, profile.min_age_hours)
        return
    row.verdict, row.reason = "move", "closed, newest date " + row.when


# ----------------------------------------------------------------- verdicts (a census of the ambiguous rows)
VERDICT_KINDS = ("closed", "split", "open")
SPLIT_QUOTE = re.compile(r"survives:\s*«(.*?)»")
SPLIT_ROW = "- 🟡 **%s** (split from the archived row): «%s»"


def split_row_text(record: dict) -> str:
    followup = str(record.get("followupId") or "").strip()
    if not followup:
        raise ValueError("line %s: `split` record has no followupId" % record.get("line"))
    match = SPLIT_QUOTE.search(str(record.get("evidence") or ""))
    if not match or not match.group(1).strip():
        raise ValueError("line %s: `split` record has no `survives: «…»` quote" % record.get("line"))
    return SPLIT_ROW % (followup, match.group(1))


def match_verdicts(rows: list[Row], lines: list[str], records: list) -> tuple[dict[int, dict], list[str]]:
    """(row start line -> record, mismatches). A record fits only when its `line` is the first line of a row AND that
    row's first 80 characters are its `first80`. Line-only is refused, and so is a record claimed twice: the register
    moves between runs, so either shortcut could close the wrong row."""
    found: dict[int, dict] = {}
    problems: list[str] = []
    starts = {row.start for row in rows}
    for n, record in enumerate(records):
        if not isinstance(record, dict):
            problems.append("record %d is not a JSON object" % n)
            continue
        line, first80, verdict = record.get("line"), record.get("first80"), record.get("verdict")
        if not isinstance(line, int) or isinstance(line, bool) or not isinstance(first80, str) or not first80:
            problems.append("record %d needs an integer `line` and a non-empty `first80`" % n)
            continue
        if verdict not in VERDICT_KINDS:
            problems.append("line %d: verdict %r is not one of %s" % (line, verdict, "/".join(VERDICT_KINDS)))
            continue
        if not 1 <= line <= len(lines) or lines[line - 1].rstrip("\n")[:len(first80)] != first80:
            at = lines[line - 1].rstrip("\n")[:len(first80)] if 1 <= line <= len(lines) else "<no such line>"
            problems.append("line %d: first80 does not match the row there (%r, wanted %r)" % (line, at[:60], first80[:60]))
            continue
        if line - 1 not in starts:
            problems.append("line %d is not the first line of a row" % line)
            continue
        if line in found:
            problems.append("line %d is claimed by two records" % line)
            continue
        found[line] = record
    return found, problems


def apply_verdict(row: Row, record: dict, profile: Profile, starts: dict[int, dt.datetime], now: dt.datetime) -> None:
    """`closed` and `split` close the row for this run, through the normal frozen / age path; `open` changes nothing
    (the row stays ambiguous and the report counts it). The row's TEXT is never touched — only its verdict."""
    if record["verdict"] == "open":
        return
    if row.frozen:
        row.verdict, row.reason = "frozen", "under %s (verdict %s)" % (row.heading, record["verdict"])
        return
    when = newest_time(row.text, starts, now)
    row.when = when.strftime("%Y-%m-%d %H:%MZ") if when else "no date"
    if profile.min_age_hours > 0 and when and now - when <= dt.timedelta(hours=profile.min_age_hours):
        row.verdict, row.reason = "recent", "verdict %s, newest date %s is within %d h" % (
            record["verdict"], row.when, profile.min_age_hours)
        return
    row.verdict, row.reason = "move", "verdict %s (census), newest date %s" % (record["verdict"], row.when)
    row.rule = "census verdict «%s»" % record["verdict"]


def plan(text: str, profile: Profile, starts: dict[int, dt.datetime], now: dt.datetime,
         verdicts: list | None = None) -> Plan:
    lines, rows = split_rows(text, profile.frozen)
    moving: set[int] = set()
    for row in rows:
        classify(row, profile, starts, now)
        if row.verdict == "move":
            moving.update(range(row.start, row.start + len(row.lines)))
    result = Plan(old=text, new=text, moved="", rows=rows)
    if verdicts is not None:
        by_line = {row.start + 1: row for row in rows}
        found, result.mismatches = match_verdicts(rows, lines, verdicts)
        result.verdicts_matched = len(found)
        split_texts: dict[int, str] = {}
        for line, record in found.items():                       # record order; a bad `split` refuses before any plan
            if record["verdict"] == "split":
                try:
                    split_texts[line] = split_row_text(record)
                except ValueError as exc:
                    result.mismatches.append(str(exc))
        if result.mismatches:
            return result
        for line, record in found.items():
            row = by_line[line]
            before = row.verdict
            apply_verdict(row, record, profile, starts, now)
            if before == "ambiguous" and row.verdict != "ambiguous":
                result.closed_by_verdict += 1
            if line in split_texts and row.verdict == "move":
                result.split_rows.append(split_texts[line])
        moving = {n for row in rows if row.verdict == "move" for n in range(row.start, row.start + len(row.lines))}
    kept = [line for n, line in enumerate(lines) if n not in moving]
    moved = "".join(row.text if row.text.endswith("\n") else row.text + "\n"
                    for row in rows if row.verdict == "move")
    result.new, result.moved = "".join(kept), moved
    if profile.layout == "selfcheck":
        result.new, result.pointer_added = selfcheck_layout(lines, rows, profile.pointer)
    elif moved and profile.pointer and profile.pointer not in result.new:
        result.new, result.pointer_added = add_pointer(result.new, profile.pointer_section, profile.pointer)
    if result.split_rows:                                        # exactly ONE new open row per `split` record, at the end
        block = "".join(r + "\n" for r in result.split_rows)
        new = result.new if result.new.endswith("\n") else result.new + "\n"
        if not new.endswith("\n\n"):
            block = "\n" + block
        result.new, result.added = new + block, block
    return result


# ----------------------------------------------------------------- open: ruled sections leave, a stub stays
SECTION_HEAD = re.compile(r"^## (§\d+.*)$")
CLOSED_WORD = re.compile(r"\b(RULED|ANSWERED|CLOSED)\b", re.IGNORECASE)
NOT_CLOSED = re.compile(r"\b(not\s+(yet\s+)?(answered|ruled|closed)|unanswered|unruled)\b", re.IGNORECASE)
DATE_RE = re.compile(r"\b(20\d\d)-(\d\d)-(\d\d)\b")
STUB_TITLE_MAX = 110


def newest_date(text: str) -> dt.date | None:
    found = []
    for y, m, d in DATE_RE.findall(text):
        try:
            found.append(dt.date(int(y), int(m), int(d)))
        except ValueError:
            pass
    return max(found) if found else None


def stub_for(heading: str, link: str) -> str:
    title = heading
    if len(title) > STUB_TITLE_MAX:
        title = title[:STUB_TITLE_MAX].rsplit(" ", 1)[0].rstrip(" ,;:—-(") + "…"
    return "## %s · archived → [%s](%s)\n\n" % (title, Path(link).name, link)


def plan_open(text: str, now: dt.datetime) -> Plan:
    lines = text.splitlines(keepends=True)
    heads = [n for n, line in enumerate(lines) if line.startswith("## ")]
    utc = now.astimezone(UTC)
    cutoff = utc.date() - dt.timedelta(days=7)
    month = "%04d-%02d" % (utc.year, utc.month)
    link = "../../archive/%s/OPEN_%s.md" % (month, month)
    rows, kept, moved, stubs = [], [], [], []
    cursor = 0
    for i, start in enumerate(heads):
        end = heads[i + 1] if i + 1 < len(heads) else len(lines)
        head = SECTION_HEAD.match(lines[start].rstrip("\n"))
        body = "".join(lines[start:end])
        row = Row(start, lines[start:end], lines[start].strip(), False)
        when = newest_date(body)
        row.when = when.isoformat() if when else ""
        if not head or "archived →" in lines[start]:
            row.verdict, row.reason = "open", "not a section with a § number / already a stub"
        elif not CLOSED_WORD.search(head.group(1)) or NOT_CLOSED.search(head.group(1)):
            row.verdict, row.reason = "open", "heading does not say RULED/ANSWERED/CLOSED"
        elif when is None:
            row.verdict, row.reason = "recent", "no date: stays"
        elif when >= cutoff:
            row.verdict, row.reason = "recent", "newest date %s is within 7 days" % when
        else:
            row.verdict, row.reason = "move", "ruled, newest date %s" % when
        rows.append(row)
        kept += lines[cursor:start]
        if row.verdict == "move":
            moved.append(body if body.endswith("\n") else body + "\n")
            stub = stub_for(head.group(1), link)
            stubs.append(stub)
            kept.append(stub)
        else:
            kept += lines[start:end]
        cursor = end
    kept += lines[cursor:]
    result = Plan(old=text, new="".join(kept), moved="".join(moved), rows=rows)
    result.added = "".join(stubs)
    return result


def add_pointer(text: str, section: str, pointer: str) -> tuple[str, bool]:
    lines = text.splitlines(keepends=True)
    for n, line in enumerate(lines):
        if line.rstrip("\n").strip() == section:
            lines.insert(n + 1, pointer + "\n")
            return "".join(lines), True
    return text, False


def guard(old: str, new: str, moved: str, pointer: str = "", ignore_blank: bool = False, added: str = "") -> list[str]:
    """Problems that forbid writing: the multiset of old lines must equal new + moved (minus the pointer, minus the
    `split` rows the tool itself builds from the verdict records — their text is new by design, nothing else is).

    `ignore_blank`: a re-ordering profile (`layout`) re-spaces the sections; every non-blank line must still be counted."""
    have = Counter(new.splitlines()) + Counter(moved.splitlines())
    if pointer:
        have -= Counter([pointer])
    if added:
        have = have - Counter(added.splitlines())
    want = Counter(old.splitlines())
    if ignore_blank:
        have.pop("", None)
        want.pop("", None)
    problems = []
    lost, extra = want - have, have - want
    if lost:
        problems.append("%d line(s) would be lost, first: %r" % (sum(lost.values()), next(iter(lost))[:120]))
    if extra:
        problems.append("%d line(s) would appear from nowhere, first: %r" % (sum(extra.values()), next(iter(extra))[:120]))
    return problems


# ----------------------------------------------------------------- files
def archive_path(repo: Path, profile: Profile, today: dt.date) -> Path:
    month = "%04d-%02d" % (today.year, today.month)
    return repo / "work" / "archive" / month / ("%s_%s.md" % (profile.archive, month))


def archive_files(repo: Path = REPO, profile: str = "todo") -> list[Path]:
    r"""Only these: they hold the rows that used to be in the live register, so a reader that also reads them
    answers exactly as it did before the move. The older hand-made batches (`TODO_closed_until_…`,
    …) left the register before and stay out of the readers, as they were."""
    stem = PROFILES[profile].archive
    name = re.compile(r"^%s_\d{4}-\d{2}\.md$" % re.escape(stem))
    found = [p for p in (repo / "work" / "archive").glob("*/%s_*.md" % stem) if p.is_file() and name.match(p.name)]
    return sorted(found, reverse=True)


def header_line(profile: Profile) -> str:
    return ("# %s — closed rows of `%s`, newest batch first (moved byte for byte by `tools/register_archive.py %s --apply`)\n"
            % (profile.archive, profile.register, next(k for k, v in PROFILES.items() if v is profile)))


def compose_archive(before: str | None, profile: Profile, moved: str, stamp: str, first_line: int, count: int,
                    journal: list[str] | None = None) -> str:
    head = header_line(profile)
    if before is None:
        first, rest = head.rstrip("\n"), "\n"
    else:
        first, _, rest = before.partition("\n")
        rest = "\n" + rest
    batch = "\n<!-- archived %s by tools/register_archive.py from %s, %d rows, from line %d… -->\n%s%s" % (
        stamp, profile.register, count, first_line,
        "".join(line + "\n" for line in (journal or [])), moved)
    return first + "\n" + batch + rest


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp-archive")
    with open(tmp, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def dirty(repo: Path, path: Path) -> str:
    try:
        return subprocess.run(["git", "-C", str(repo), "status", "--short", "--", str(path)], capture_output=True,
                              text=True, timeout=60, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def run(profile: Profile, repo: Path, now: dt.datetime, apply: bool = False,
        starts: dict[int, dt.datetime] | None = None, allow_dirty: bool = False,
        verdicts: list | None = None) -> dict:
    register = repo / profile.register
    if not register.is_file():
        return {"error": "%s not found" % register}
    if apply and not allow_dirty:
        state = dirty(repo, register)
        if state:
            return {"error": "%s has uncommitted changes (%s): wait for that seat and retry, or --allow-dirty "
                             "if they are yours" % (profile.register, state.splitlines()[0])}
    old = register.read_text(encoding="utf-8")          # read whole BEFORE anything is opened for write
    starts = git_gen_starts(repo) if starts is None else starts
    result = plan_open(old, now) if profile.archive == "OPEN" else plan(old, profile, starts, now, verdicts)
    if result.mismatches:
        return {"error": "refusing to write: %d verdict record(s) do not match their row on BOTH line and first80; "
                         "the verdict file is stale or mis-aimed. First: %s"
                         % (len(result.mismatches), " | ".join(result.mismatches[:3])),
                "refused": 1, "verdicts_matched": result.verdicts_matched,
                "mismatches": result.mismatches[:3], "plan": result}
    archive = archive_path(repo, profile, now.date())
    counts = Counter(row.verdict for row in result.rows)
    moved_rows = [row for row in result.rows if row.verdict == "move"]
    rules = Counter(row.rule or "no rule" for row in moved_rows)          # which rule closed how many rows, this batch
    journal = ["<!-- rule «%s» · line %d · %s -->" % (row.rule or "no rule", row.start + 1, row.journal_name())
               for row in moved_rows]
    info = {"register": profile.register, "archive": os.path.relpath(archive, repo), "rows": len(result.rows),
            "counts": dict(counts), "rules": dict(rules), "old_bytes": len(old.encode()),
            "new_bytes": len(result.new.encode()),
            "moved_bytes": len(result.moved.encode()), "moved_lines": len(result.moved.splitlines()),
            "old_lines": len(old.splitlines()), "new_lines": len(result.new.splitlines()),
            "pointer_added": result.pointer_added, "applied": False,
            "verdicts_matched": result.verdicts_matched, "closed_by_verdict": result.closed_by_verdict,
            "split_rows_added": len(result.split_rows), "refused": 0, "plan": result}
    if not moved_rows and not profile.layout:
        return info
    problems = guard(old, result.new, result.moved, profile.pointer if result.pointer_added else "",
                     ignore_blank=bool(profile.layout), added=result.added)
    if problems:
        return {"error": "refusing to write: " + "; ".join(problems)}
    before = archive.read_text(encoding="utf-8") if archive.exists() else None
    stamp = now.strftime("%Y-%m-%d %H:%MZ")
    if not moved_rows:                       # a layout-only run: nothing to archive
        info["archive_bytes"] = len((before or "").encode())
        if apply and result.new != old:
            write_atomic(register, result.new)
            info["applied"] = True
        return info
    new_archive = compose_archive(before, profile, result.moved, stamp, moved_rows[0].start + 1, len(moved_rows),
                                  journal)
    have = Counter(new_archive.splitlines())
    want = Counter((before or "").splitlines()) + Counter(result.moved.splitlines())
    if want - have:
        return {"error": "refusing to write: the archive would lose %d line(s)" % sum((want - have).values())}
    info["archive_bytes"] = len(new_archive.encode())
    if not apply:
        return info
    write_atomic(archive, new_archive)
    write_atomic(register, result.new)
    info["applied"] = True
    return info


def row_record(row: Row) -> dict:
    return {"line": row.start + 1, "lines": len(row.lines), "bytes": len(row.text.encode()), "verdict": row.verdict,
            "reason": row.reason, "newest": row.when, "label": row.label(), "rule": row.rule}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("profile", choices=sorted(PROFILES))
    parser.add_argument("--apply", action="store_true", help="write the archive and the register (default: dry run)")
    parser.add_argument("--allow-dirty", action="store_true", help="apply although the register has uncommitted edits (yours)")
    parser.add_argument("--json", help="write every row's verdict to this file")
    parser.add_argument("--verdicts", help="a census verdict JSON (list of {line, first80, verdict, evidence, followupId?}); "
                                           "each record must match its row on BOTH line and first80 or the run refuses")
    parser.add_argument("--limit", type=int, default=40, help="ambiguous rows to print (default 40)")
    parser.add_argument("--now", help="pretend it is this UTC time (YYYY-MM-DDTHH:MM), for rehearsals")
    args = parser.parse_args(argv)
    profile = PROFILES[args.profile]
    now = dt.datetime.fromisoformat(args.now).replace(tzinfo=UTC) if args.now else dt.datetime.now(UTC)
    records = None
    if args.verdicts:
        try:
            records = json.loads(Path(args.verdicts).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print("register_archive: cannot read verdicts %s: %s" % (args.verdicts, exc))
            return 2
        if not isinstance(records, list):
            print("register_archive: %s: expected a JSON list of {line, first80, verdict, evidence, followupId?}" % args.verdicts)
            return 2
    info = run(profile, REPO, now, args.apply, allow_dirty=args.allow_dirty, verdicts=records)
    if "error" in info:
        print("register_archive: " + info["error"])
        for problem in info.get("mismatches", [])[:3]:
            print("  mismatch: " + problem)
        print("register_archive: refused · wrote nothing (%d verdict record(s) matched)" % info.get("verdicts_matched", 0))
        return 2
    result: Plan = info.pop("plan")
    if args.json:
        Path(args.json).write_text(json.dumps({**info, "rows_detail": [row_record(r) for r in result.rows]},
                                              ensure_ascii=False, indent=1), encoding="utf-8")
    counts = info["counts"]
    if records is not None:
        print("register_archive: verdicts %d matched · %d closed by verdict · %d split row(s) %s · refused %d"
              % (info["verdicts_matched"], info["closed_by_verdict"], info["split_rows_added"],
                 "added" if info["applied"] else "to add", info["refused"]))
    print("register_archive %s: %d rows · move %d · open %d · ambiguous %d · recent %d · frozen %d"
          % (args.profile, info["rows"], counts.get("move", 0), counts.get("open", 0), counts.get("ambiguous", 0),
             counts.get("recent", 0), counts.get("frozen", 0)))
    if info.get("rules"):
        print("  closed by rule: " + " · ".join("%s %d" % (name, n) for name, n in
                                                sorted(info["rules"].items(), key=lambda kv: -kv[1])))
    ambiguous = [r for r in result.rows if r.verdict == "ambiguous"]
    if ambiguous:
        print("kept: ambiguous (%d)" % len(ambiguous))
        for row in ambiguous[:args.limit]:
            print("  line %d · %s · %s" % (row.start + 1, row.label()[:60], row.reason))
        if len(ambiguous) > args.limit:
            print("  … and %d more (--limit, --json)" % (len(ambiguous) - args.limit))
    if not counts.get("move"):
        print("register_archive: nothing to move (%d bytes)" % info["old_bytes"])
        return 0
    print("register_archive: %s %d -> %d bytes (%d -> %d lines); %d bytes / %d lines %s %s"
          % ("archived" if info["applied"] else "would archive", info["old_bytes"], info["new_bytes"], info["old_lines"],
             info["new_lines"], info["moved_bytes"], info["moved_lines"],
             "moved to" if info["applied"] else "would move to", info["archive"]))
    if info["applied"]:
        print("register_archive: commit BOTH files in one commit: git commit --only -m \"…\" -- %s %s"
              % (profile.register, info["archive"]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
