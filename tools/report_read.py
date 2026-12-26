#!/usr/bin/env python3
"""report_read.py - print a report by the path a page names, wherever it lies now.

    python tools/report_read.py work/agents/reports/<topic>/<name>.md
    python tools/report_read.py --where <path>      # which home holds it, nothing else

It looks in the working tree, then in the second repository when producer.toml `[order] reports_repo` names one, then in
the whole Git history. So a page may go on naming a report after it has left the tree. Exit 1 when nobody holds the path.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

import order_check
import paths


def second_repo() -> Path | None:
    raw = str(paths._section("order").get("reports_repo") or "")
    return Path(os.path.expanduser(raw)) if raw else None


def last_version(root: Path, rel: str) -> tuple[str, bytes] | None:
    """(commit, content) of the newest version in the history of any branch that still held the file."""
    for commit in order_check.git(root, "log", "--all", "--full-history", "--format=%H", "--", rel).split():
        for rev in (commit, f"{commit}^"):
            done = subprocess.run(["git", "-C", str(root), "cat-file", "blob", f"{rev}:{rel}"], capture_output=True,
                                  env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
            if done.returncode == 0:
                return rev[:12], done.stdout
    return None


def read(rel: str, root: Path | None = None, second: Path | None = None) -> tuple[str, bytes] | None:
    """(where it was found, content), or None. Only a path under work/agents/reports/ is ever read."""
    root = Path(root or paths.PROJECT)
    rel = os.path.normpath(rel).replace(os.sep, "/").removeprefix(f"{root.as_posix()}/")
    if not rel.startswith(order_check.REPORTS):
        return None
    for name, home in (("tree", root), ("second repository", second or second_repo())):
        if home and (home / rel).is_file():
            return name, (home / rel).read_bytes()
    found = last_version(root, rel)
    return (f"history, commit {found[0]}", found[1]) if found else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("path")
    parser.add_argument("--where", action="store_true")
    args = parser.parse_args(argv)
    found = read(args.path)
    if not found:
        print(f"{args.path}: not in the tree, the second repository or the history (or no path under "
              f"{order_check.REPORTS})", file=sys.stderr)
        return 1
    if args.where:
        print(found[0])
    else:
        sys.stdout.buffer.write(found[1])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
