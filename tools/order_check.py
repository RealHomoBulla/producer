#!/usr/bin/env python3
"""order_check.py - is the repository still in order? One line for each thing that is not, nothing else.

    python tools/order_check.py             # exit 1 and one line each when something is out of order
    python tools/order_check.py --weight    # what the tracked files weigh, the largest first

What it looks at (the rules and the mistakes behind them: docs/playbook/ORDER.md):
  dead      a page names a file, a tool, a link or a heading that is not there (tools/doc_check.py)
  unplaced  a report no knowledge page names and no row of registers/REPORTS.md has routed
  orphan    a knowledge page no other page leads to
  heavy     a page, a report or an attachment over its cap
  register  a register over its cap: move the closed rows out (tools/register_archive.py)
  branch    a finished branch nobody has joined (tools/join_inputs.py)

The caps stand in producer.toml [order]. `producer.py doctor` runs this check, and the Guardian runs it once a day and
tells the Producer. Read-only. Only tracked files are judged: what a Worker is still writing is nobody's disorder.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import subprocess
from pathlib import Path

import doc_check
import paths

REPORTS = "work/agents/reports/"
KNOWLEDGE = "work/agents/knowledge/"
REGISTERS = "work/agents/registers/"
REPORTS_REGISTER = REGISTERS + "REPORTS.md"
DOORS = (KNOWLEDGE + "README.md", KNOWLEDGE + "INDEX.md")   # the way in: nobody has to link to it
CAPS = {"page_lines": 300, "report_lines": 120, "handbook_kb": 32, "register_kb": 64, "attachment_kb": 400,
        "grace_days": 2}
REPORT_PATH = re.compile(r"work/agents/reports/[\w./-]+\.md")
DATE = re.compile(r"(20\d\d)[_-](\d\d)[_-](\d\d)")


def git(root: Path, *args: str) -> str:
    """The output of one git command in `root`; "" when git refuses. A caller's GIT_* never points it elsewhere."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    done = subprocess.run(["git", "-c", "core.quotepath=false", "-C", str(root), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env)
    return done.stdout if done.returncode == 0 else ""


def caps(config: dict | None = None) -> dict[str, int]:
    """The numbers of [order]; a missing or odd one keeps its default."""
    given = paths._section("order") if config is None else config
    return {name: given[name] if isinstance(given.get(name), int) and given[name] > 0 else default
            for name, default in CAPS.items()}


def tracked(root: Path) -> list[str]:
    return [rel for rel in git(root, "ls-files", "-z").split("\0") if rel and (root / rel).is_file()]


def is_report(rel: str) -> bool:
    """`reports/<topic>/<name>.md`; a text deeper than that is evidence beside a report."""
    return rel.startswith(REPORTS) and rel.endswith(".md") and rel.count("/") == REPORTS.count("/") + 1


def read(root: Path, rel: str) -> str:
    return (root / rel).read_text(encoding="utf-8", errors="replace")


def named_in(root: Path, rel: str) -> set[str]:
    """The files of this repository a page names, by link or by path."""
    text = read(root, rel)
    found = {token.split()[0].rstrip(".,;:") for token in doc_check.TICK_RE.findall(text) if token.split()}
    found |= set(REPORT_PATH.findall(text))
    here = (root / rel).parent
    for link in doc_check.LINK_RE.findall(text):
        if "://" not in link:
            found.add(os.path.relpath(os.path.normpath(here / link), root).replace(os.sep, "/"))
    return found


def routed(root: Path) -> set[str]:
    """Reports the register has sent somewhere: any row whose status is no longer `needs-triage`."""
    if not (root / REPORTS_REGISTER).is_file():
        return set()
    return {path for line in read(root, REPORTS_REGISTER).splitlines()
            if line.startswith("|") and "needs-triage" not in line for path in REPORT_PATH.findall(line)}


def age_days(rel: str, today: dt.date) -> int:
    """By the date in the name; a name without one is old at once."""
    match = DATE.search(rel.rsplit("/", 1)[-1])
    try:
        return (today - dt.date(*map(int, match.groups()))).days if match else 10_000
    except ValueError:
        return 10_000


def unplaced(root: Path, files: list[str], today: dt.date, grace: int) -> list[str]:
    pages = [rel for rel in files if rel.startswith(KNOWLEDGE) and rel.endswith(".md")]
    placed = routed(root).union(*(named_in(root, rel) for rel in pages)) if pages else routed(root)
    return [rel for rel in files if is_report(rel) and rel not in placed and age_days(rel, today) >= grace]


def orphans(root: Path, files: list[str]) -> list[str]:
    pages = [rel for rel in files if rel.endswith(".md") and not rel.startswith(REPORTS)]
    named = {rel: named_in(root, rel) for rel in pages}
    return [rel for rel in pages if rel.startswith(KNOWLEDGE) and rel not in DOORS
            and not any(rel in names for other, names in named.items() if other != rel)]


def heavy(root: Path, files: list[str], cap: dict[str, int]) -> list[str]:
    out = []
    for rel in files:
        size = (root / rel).stat().st_size
        if rel == "AGENTS.md" and size > cap["handbook_kb"] * 1024:
            out.append(f"{rel}: {size // 1024} KB, cap {cap['handbook_kb']}: every seat reads it whole; move parts to their pages")
        elif rel.startswith(KNOWLEDGE) and rel.endswith(".md"):
            lines = read(root, rel).count("\n")
            if lines > cap["page_lines"]:
                out.append(f"{rel}: {lines} lines, cap {cap['page_lines']}: open a second page by theme")
        elif is_report(rel):
            lines = read(root, rel).count("\n")
            if lines > cap["report_lines"]:
                out.append(f"{rel}: {lines} lines, cap {cap['report_lines']}: long lists go into a .tsv beside it")
        elif rel.startswith(REPORTS) and not rel.endswith(".md") and size > cap["attachment_kb"] * 1024:
            out.append(f"{rel}: {size // 1024} KB, cap {cap['attachment_kb']}: keep raw evidence outside Git, name its place")
    return out


def registers(root: Path, files: list[str], cap: dict[str, int]) -> list[str]:
    out = []
    for rel in files:
        if rel.startswith(REGISTERS):
            size = (root / rel).stat().st_size
            if size > cap["register_kb"] * 1024:
                out.append(f"{rel}: {size // 1024} KB, cap {cap['register_kb']}: move the closed rows out "
                           "(python tools/register_archive.py)")
    return out


def check(root: Path | None = None, today: dt.date | None = None, config: dict | None = None) -> list[str]:
    """Every finding, `kind: text`."""
    import join_inputs

    root, today, cap = Path(root or paths.PROJECT), today or dt.date.today(), caps(config)
    files = tracked(root)
    out = [f"dead: {line}" for line in doc_check.check(root)]
    out += [f"unplaced: {rel}: no page names it; write its facts into the page of its area and name it there"
            for rel in unplaced(root, files, today, cap["grace_days"])]
    out += [f"orphan: {rel}: no page leads here; add it to {KNOWLEDGE}INDEX.md" for rel in orphans(root, files)]
    out += [f"heavy: {line}" for line in heavy(root, files, cap)]
    out += [f"register: {line}" for line in registers(root, files, cap)]
    out += [f"branch: {line}" for line in join_inputs.check(root, today)]
    return out


def weight(root: Path, top: int = 15) -> str:
    sizes = sorted(((root / rel).stat().st_size, rel) for rel in tracked(root))[::-1]
    reports = sum(size for size, rel in sizes if rel.startswith(REPORTS))
    total = sum(size for size, _rel in sizes)
    lines = [f"{total / 1e6:.1f} MB in {len(sizes)} tracked files, {reports / 1e6:.1f} MB of it under {REPORTS}"]
    return "\n".join(lines + [f"{size / 1e3:9.0f} KB  {rel}" for size, rel in sizes[:top]])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--weight", action="store_true", help="print what the tracked files weigh and stop")
    args = parser.parse_args(argv)
    if args.weight:
        print(weight(paths.PROJECT))
        return 0
    found = check()
    print("\n".join(found + [f"order: {len(found)} thing(s) out of order" if found else "order: in order"]))
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
