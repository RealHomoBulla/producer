#!/usr/bin/env python3
"""join_inputs.py - the register of finished branches, so that no delivery is forgotten.

    python tools/join_inputs.py add <branch> [--note "who reads it, what it waits for"]
    python tools/join_inputs.py set <branch> JOIN|WAITS|IN|REPLACED|NOT [--note ...]
    python tools/join_inputs.py check                     # exit 1 and one line for each forgotten branch
    python tools/join_inputs.py retire <branch> [--apply]  # bundle it, restore the bundle, compare, then delete the branch

A row in work/agents/registers/JOIN.md: branch | tip | state | note.
  JOIN      finished and read; the next join takes it        WAITS     finished, something named in the note comes first
  IN        its work is on the base branch                   REPLACED  another branch did it better, named in the note
  NOT       judged and refused, the reason in the note
`check` compares the rows with Git itself: a row JOIN older than STALE_DAYS, a tip that moved after it was read, and a
branch with commits of its own that no row names. The bundles lie in [paths] archive_dir under `branches/`.
"""
from __future__ import annotations

import argparse
import datetime as dt
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import paths

REGISTER = "work/agents/registers/JOIN.md"
STATES = ("JOIN", "WAITS", "IN", "REPLACED", "NOT")
STALE_DAYS = 2
HEAD = ("# JOIN - finished branches and what becomes of them\n\nWritten by `python tools/join_inputs.py add|set`; read by its "
        "`check` and by the daily order check.\n\n| branch | tip | state | note |\n|---|---|---|---|\n")
ROW = re.compile(r"^\| `([^`]+)` \| `([0-9a-f]+)` \| (\w+) \| (.*) \|$")


def git(root: Path, *args: str) -> str:
    from order_check import git as run
    return run(root, *args).strip()


def rows(root: Path) -> dict[str, tuple[str, str, str]]:
    """{branch: (tip, state, note)}"""
    page = root / REGISTER
    text = page.read_text(encoding="utf-8") if page.is_file() else ""
    return {m[1]: (m[2], m[3], m[4]) for m in map(ROW.match, text.splitlines()) if m}


def write(root: Path, table: dict[str, tuple[str, str, str]]) -> None:
    page = root / REGISTER
    page.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(f"| `{branch}` | `{tip}` | {state} | {note} |\n" for branch, (tip, state, note) in table.items())
    page.write_text(HEAD + body, encoding="utf-8", newline="\n")


def base_branch(root: Path) -> str:
    """The branch of the main folder: the first worktree Git lists."""
    match = re.search(r"^branch refs/heads/(.+)$", git(root, "worktree", "list", "--porcelain").split("\n\n")[0], re.M)
    return match[1] if match else ""


def ahead(root: Path, base: str) -> dict[str, tuple[str, dt.date]]:
    """{branch: (tip, day of its last commit)} for every local branch with commits the base does not have."""
    out = {}
    listing = git(root, "for-each-ref", "refs/heads", f"--no-merged={base}",
                  "--format=%(refname:short)%09%(objectname:short=12)%09%(committerdate:short)")
    for line in filter(None, listing.splitlines()):
        name, tip, day = line.split("\t")
        if name != base and not name.startswith("backup/"):
            out[name] = (tip, dt.date.fromisoformat(day))
    return out


def check(root: Path, today: dt.date | None = None) -> list[str]:
    today, base, table = today or dt.date.today(), base_branch(root), rows(root)
    if not base:
        return []
    open_branches, out = ahead(root, base), []
    for branch, (tip, day) in open_branches.items():
        age = (today - day).days
        if branch not in table:
            if age >= STALE_DAYS:
                out.append(f"{branch}: last commit {day}, not on {base} and in no row: "
                           f"python tools/join_inputs.py add {branch}")
            continue
        read, state, _note = table[branch]
        if state in ("JOIN", "WAITS") and not tip.startswith(read) and not read.startswith(tip):
            out.append(f"{branch}: its tip moved from {read} to {tip} after it was read: read it again, then `set`")
        elif state == "JOIN" and age >= STALE_DAYS:
            out.append(f"{branch}: says JOIN and is still not on {base} ({age} days)")
        elif state == "IN":
            out.append(f"{branch}: says IN, but Git does not find {tip} on {base}: a squash or a cherry-pick? "
                       "Compare, then `retire` it")
    return out


def retire(root: Path, branch: str, apply: bool) -> str:
    """Bundle the branch, restore the bundle into an empty repository, compare the tips; only then delete the branch."""
    tip = git(root, "rev-parse", "--verify", f"refs/heads/{branch}")
    state = rows(root).get(branch, ("", "", ""))[1]
    if not tip:
        raise ValueError(f"no branch {branch}")
    if branch == base_branch(root):
        raise ValueError(f"{branch} is the base branch")
    if state not in ("IN", "REPLACED", "NOT"):
        raise ValueError(f"{branch} has no final word in {REGISTER} ({state or 'no row'})")
    if not apply:
        return f"would bundle and delete {branch} ({tip[:12]}, {state})"
    bundle = paths.archive_dir() / "branches" / f"{branch.replace('/', '__')}-{tip[:12]}.bundle"
    bundle.parent.mkdir(parents=True, exist_ok=True)
    git(root, "bundle", "create", str(bundle), f"refs/heads/{branch}")
    with tempfile.TemporaryDirectory(prefix="join-restore-") as folder:
        empty = Path(folder)
        git(empty, "init", "-q", "--bare")
        git(empty, "fetch", "-q", str(bundle), f"refs/heads/{branch}:refs/heads/restored")
        restored = git(empty, "rev-parse", "--verify", "refs/heads/restored")
    if restored != tip:
        raise ValueError(f"the bundle {bundle} does not give {tip[:12]} back; the branch stays")
    if git(root, "rev-parse", "--verify", f"refs/heads/{branch}") != tip:
        raise ValueError(f"{branch} moved while it was bundled; the branch stays")
    git(root, "branch", "-D", branch)
    if git(root, "rev-parse", "--verify", f"refs/heads/{branch}"):
        raise ValueError(f"bundled, but Git kept {branch}: a work copy still stands on it")
    return f"deleted {branch}; restore: git fetch {bundle} refs/heads/{branch}:refs/heads/{branch}"


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("add", "set", "retire"):
        one = sub.add_parser(name)
        one.add_argument("branch")
        if name == "set":
            one.add_argument("state", choices=STATES)
        if name == "retire":
            one.add_argument("--apply", action="store_true")
        else:
            one.add_argument("--note", default=None)
    sub.add_parser("check")
    args = parser.parse_args(argv)
    root = Path(root or paths.PROJECT)
    try:
        if args.command == "check":
            found = check(root)
            print("\n".join(found + [f"join: {len(rows(root))} row(s), {len(found)} forgotten"]))
            return 1 if found else 0
        if args.command == "retire":
            print(retire(root, args.branch, args.apply))
            return 0
        table = rows(root)
        tip = git(root, "rev-parse", "--short=12", "--verify", f"refs/heads/{args.branch}")
        if not tip:
            raise ValueError(f"no branch {args.branch}")
        if args.command == "set" and args.branch not in table:
            raise ValueError(f"{args.branch} has no row: add it first")
        old = table.get(args.branch, ("", "JOIN", ""))
        state = args.state if args.command == "set" else "JOIN"
        note = (args.note if args.note is not None else old[2]).replace("|", "/").replace("\n", " ")
        if state in ("WAITS", "REPLACED", "NOT") and not note:
            raise ValueError(f"{state} needs --note: what it waits for, what replaced it, or why not")
        table[args.branch] = (tip, state, note)
        write(root, table)
        print(f"{args.branch} {tip} {state}")
        return 0
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"join: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
