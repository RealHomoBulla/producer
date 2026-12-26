#!/usr/bin/env python3
"""report_life.py - reports leave the tree once their facts stand on a page; Git keeps every one of them.

    python tools/report_life.py                # one line: how many there are, how many may leave, how many wait for a page
    python tools/report_life.py leave          # which may leave (writes nothing)
    python tools/report_life.py leave --apply --trailer "Authored-By: human"   # remove them, 200 a commit

A report may leave when ALL of these hold; every doubt keeps it:
  1. a knowledge page names it, or its row in registers/REPORTS.md says where its content went;
  2. it is older than [order] life_days (default 30) by the date in its name;
  3. nothing still reads it: no open page links to it, and no register but REPORTS.md, no HANDOVER, tool or test names it;
  4. it is committed, unchanged, and has no attachments of its own beside it;
  5. with `[order] reports_repo` set: the second repository holds the same bytes at the same path.
A page may go on naming it: `python tools/report_read.py <path>` finds it in the history. Nothing is ever rewritten there.
"""
from __future__ import annotations

import argparse
import datetime as dt
import subprocess
import sys
from pathlib import Path

import doc_check
import order_check
import paths
import report_read

LIFE_DAYS = 30
MAX_COMMIT = 200
READERS = ("work/agents/registers/", "work/agents/state/", "tools/", "tests/")


def life_days() -> int:
    given = paths._section("order").get("life_days")
    return given if isinstance(given, int) and given > 0 else LIFE_DAYS


def still_read(root: Path, files: list[str]) -> str:
    """The text of everything that keeps a report alive by naming it, plus every Markdown link of every page."""
    parts = []
    for rel in files:
        if rel.startswith(order_check.REPORTS) or rel == order_check.REPORTS_REGISTER:
            continue
        if rel.startswith(READERS) and not rel.startswith("work/agents/state/OWNER_LAST"):
            parts.append(order_check.read(root, rel))
        elif rel.endswith(".md"):
            parts += doc_check.LINK_RE.findall(order_check.read(root, rel))
    return "\n".join(parts)


def may_leave(root: Path, today: dt.date | None = None, second: Path | None = None) -> list[str]:
    today, files = today or dt.date.today(), order_check.tracked(root)
    waiting = set(order_check.unplaced(root, files, today, 0))
    dirty = {line[3:] for line in order_check.git(root, "status", "--porcelain", "--", order_check.REPORTS).splitlines()}
    text, out, days = still_read(root, files), [], life_days()
    for rel in files:
        if not order_check.is_report(rel) or rel in waiting or rel in dirty:
            continue
        if not order_check.DATE.search(rel.rsplit("/", 1)[-1]) or order_check.age_days(rel, today) < days:
            continue
        name = rel.rsplit("/", 1)[-1]
        if name in text or any(other.startswith(rel.removesuffix(".md")) and not order_check.is_report(other)
                                for other in files):
            continue
        if second is not None:
            copy = second / rel
            if not copy.is_file() or copy.read_bytes() != (root / rel).read_bytes():
                continue
        out.append(rel)
    return out


def leave(root: Path, rels: list[str], trailer: str) -> int:
    """Remove them, commit by commit; each is read back from the history first. The number removed."""
    done = 0
    for start in range(0, len(rels), MAX_COMMIT):
        batch = rels[start:start + MAX_COMMIT]
        for rel in batch:
            kept = report_read.last_version(root, rel)
            if not kept or kept[1] != (root / rel).read_bytes():
                raise RuntimeError(f"{rel}: the history does not give the same bytes back; nothing of this batch was removed")
        for rel in batch:
            (root / rel).unlink()
        message = f"Reports: {len(batch)} leave the tree, their facts stand on the pages\n\n{trailer}"
        result = subprocess.run(["git", "-C", str(root), "commit", "-q", "--only", "-m", message, "--", *batch],
                                capture_output=True, text=True, encoding="utf-8", errors="replace")
        if result.returncode != 0:      # a hook refused: put this batch back, exactly these files
            order_check.git(root, "restore", "--source=HEAD", "--staged", "--worktree", "--", *batch)
            kept = "nothing was removed" if done == 0 else f"{done} earlier reports stay removed"
            raise RuntimeError(f"Git refused the commit; {kept}, the files are back: {result.stderr.strip()[:300]}")
        done += len(batch)
    return done


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", choices=("status", "leave"), default="status")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--trailer", default="", help="the author line of the commits, e.g. `Authored-By: human`")
    args = parser.parse_args(argv)
    if args.apply and not args.trailer:
        parser.error("--apply needs --trailer: the commit says who made it")
    root = Path(root or paths.PROJECT)
    rels = may_leave(root, second=report_read.second_repo())
    if args.command == "leave" and args.apply:
        try:
            print(f"reports: {leave(root, rels, args.trailer)} left the tree; read one with tools/report_read.py")
        except (OSError, RuntimeError) as error:
            print(f"reports: {error}", file=sys.stderr)
            return 1
    elif args.command == "leave":
        print("\n".join(rels + [f"reports: {len(rels)} may leave (nothing was touched; --apply removes them)"]))
    else:
        files = order_check.tracked(root)
        waiting = order_check.unplaced(root, files, dt.date.today(), 0)
        print(f"reports: {sum(map(order_check.is_report, files))} in the tree, {len(rels)} may leave, "
              f"{len(waiting)} wait for a page")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
