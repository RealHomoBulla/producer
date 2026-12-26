#!/usr/bin/env python3
"""report_form_check.py - does a report have the form of work/agents/reports/README.md? Names each line that is missing.

    python tools/report_form_check.py                 # every report from [order] form_since on
    python tools/report_form_check.py <path> [...]    # exactly these, whatever their date

Exit 0 clean, 1 with one line for each missing thing, 2 when a named path cannot be read.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import order_check
import paths

WORDS = ("DONE", "PARTIAL", "STOPPED", "NOT BUILT", "JOIN", "REPAIR FIRST", "HOLD", "ANSWER")
SECTIONS = (("Changed", "Found"), ("Why",), ("Proof",), ("Left",), ("Not tested",))
TITLE = re.compile(r"# [A-Z0-9][A-Z0-9_-]*: \S+(?: \S+){2,}")
VERDICT = re.compile(r"VERDICT: (?:%s)\. \S" % "|".join(WORDS))


def sections(lines: list[str]) -> dict[str, str]:
    """{heading in small letters: its text}; a `#` inside a code fence is no heading."""
    out: dict[str, str] = {}
    current, fenced = None, False
    for line in lines:
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif line.startswith("## ") and not fenced:
            current = line[3:].strip().lower()
            out.setdefault(current, "")
            continue
        if current is not None:
            out[current] += line
    return out


def judge(text: str) -> list[str]:
    """What is missing in one report, one sentence each."""
    lines = text.splitlines()
    head = [line.strip() for line in lines if line.strip()][:3] + ["", "", ""]
    out = []
    if not TITLE.match(head[0]):
        out.append("line 1: `# <TASK>: <the result in one sentence>` is missing")
    if not VERDICT.match(head[1]):
        out.append("line 2: `VERDICT: <WORD>. <what it means>` is missing; WORD is one of " + ", ".join(WORDS))
    if not head[2].startswith("Task: ") or not order_check.DATE.search(head[2]):
        out.append("line 3: `Task: <TASK>, <YYYY-MM-DD>, <branch or commit>, asked by <row>` is missing")
    bodies = sections(lines)
    for names in SECTIONS:
        body = next((bodies[name.lower()] for name in names if name.lower() in bodies), None)
        if body is None:
            out.append("section `## " + "` or `## ".join(names) + "` is missing")
        elif not body.strip():
            out.append(f"section `## {names[0]}` is empty: write `Nothing.` when there is nothing")
    return out


def recent(root: Path) -> list[str]:
    """Reports dated from [order] form_since on; one without a date in its name cannot hide behind that."""
    since = str(paths._section("order").get("form_since") or "")
    dates = {rel: order_check.DATE.search(rel.rsplit("/", 1)[-1]) for rel in order_check.tracked(root)
             if order_check.is_report(rel)}
    return [rel for rel, date in dates.items() if not date or "-".join(date.groups()) >= since]


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="*")
    args = parser.parse_args(argv)
    root, bad = Path(root or paths.PROJECT), 0
    try:
        wanted = args.paths or recent(root)
        for rel in wanted:
            for line in judge((root / rel).read_text(encoding="utf-8")):
                print(f"{rel}: {line}")
                bad += 1
    except OSError as error:
        print(f"report form: {error}", file=sys.stderr)
        return 2
    print(f"report form: {len(wanted)} judged, {bad} missing" + (" (the form: work/agents/reports/README.md)" if bad else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
