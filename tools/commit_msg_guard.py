#!/usr/bin/env python3
"""Commit-message guard: a commit may not record a message another process wrote over it.

WHY. `git commit -m/-F` writes the message to ONE fixed path per git directory, `$GIT_DIR/COMMIT_EDITMSG`,
runs the hooks, and only then reads that file back as the commit's message. Two agents that commit in one
folder at the same moment can therefore swap messages: your files land under the other agent's subject and
trailer. `git commit -F <unique file>` does NOT help: git copies that file into COMMIT_EDITMSG all the same.

WHAT THIS DOES. At `commit-msg` time — the last hook before git reads the file back — the message
file must still start with the subject this commit's own command line asked for. If it does not,
another process replaced the file and the commit is REFUSED, loudly, before anything is recorded.
The intent is read from the parent `git commit` process argv (`/proc/<ppid>/cmdline`, `ps` on macOS
and BSD): the guard cannot be fooled by the file itself, which is the thing that was overwritten.
Commits whose message does not come from `-m`/`-F` (editor, `-c`, `-C`, `--amend`, `--fixup`,
`--squash`, `--merge`, `-t`) are not judged, and an unreadable parent argv is not judged either: a
gate that refuses valid commits is worse than the accident it prevents.

Installed by `tools/knowledge_gate.py install` as the last line of the repo's `commit-msg` hook, so
every lane that commits in this tree is covered without changing how it commits. Invisible for a
single lane: one process cannot overwrite the file between its own hooks.
`PRODUCER_ALLOW_MSG_GUARD=1` skips it (only on the owner's word).

Commands:
  commit_msg_guard.py check-msg FILE     the hook body; exit 1 = commit refused
  commit_msg_guard.py intent            what the parent `git commit` asked for (debug)
  commit_msg_guard.py sha PATH          the sha of the last commit that ADDED or CHANGED PATH —
                                        what a lane must quote, never `git log -1`, which
                                        may already be somebody else's commit
  commit_msg_guard.py verify PATH SHA   exit 0 when SHA really added/changed PATH, 1 when it did not
"""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

# Argv shapes whose message does not come from -m/-F, so the file is expected to differ from them.
SKIP_LONG = frozenset({"amend", "reedit-message", "reuse-message", "fixup", "squash", "edit", "merge",
                       "no-edit", "template", "pathspec-from-file"})
SKIP_SHORT = frozenset("cCet")
REFUSE = (
    "\nCOMMIT MESSAGE GUARD refused this commit — another process overwrote the shared message file\n"
    ".git/COMMIT_EDITMSG while this commit's hooks were running. git reads that one fixed file back\n"
    "after the hooks, so continuing would have recorded THEIR message on YOUR commit.\n"
    "  this commit's command line asked for: %r\n"
    "  .git/COMMIT_EDITMSG now holds:        %r\n"
    "Nothing was committed. Re-run the same command: the guard costs one retry, a mislabelled commit\n"
    "costs every later git log, bisect and 'who broke this' read.\n")


def _git(*args: str, cwd: str | None = None) -> tuple[int, str]:
    proc = subprocess.run(["git", "-c", "core.fsmonitor=false", *args], cwd=cwd, capture_output=True,
                          text=True, encoding="utf-8", errors="replace")
    return proc.returncode, proc.stdout


def parent_argv(ppid: int | None = None) -> list[str]:
    """argv of the `git commit` process whose hooks we are — or [] when it cannot be read.

    The hook is a shell script, so our own parent is that shell: `PRODUCER_COMMIT_PID` carries the git
    process's pid from the hook (`$PPID` inside it). Without it, `os.getppid()` is used.
    """
    pid = ppid
    if not pid:
        try:
            pid = int(os.environ.get("PRODUCER_COMMIT_PID", ""))
        except ValueError:
            pid = 0
    pid = pid or os.getppid()
    try:  # Linux
        raw = Path("/proc/%d/cmdline" % pid).read_bytes()
        if raw:
            return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
    except OSError:
        pass
    try:  # macOS, BSD
        out = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True,
                             timeout=10).stdout
        if out.strip():
            return shlex.split(out.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return []


def commit_args(argv: list[str]) -> list[str]:
    """The arguments of the `commit` subcommand, with git's own globals (`-C <dir>`, `-c k=v`) dropped."""
    rest = []
    skip_next = False
    seen = False
    for arg in argv:
        if skip_next:
            skip_next = False
            continue
        if not seen:
            if arg == "commit":
                seen = True
            elif arg in ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "-G"):
                skip_next = True  # a git global takes a value; its own letter is not commit's
            continue
        rest.append(arg)
    return rest if seen else []


def first_line(text: str) -> str:
    """The commit's subject: its first non-blank, non-comment line (git's own rule)."""
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line.strip() and not line.lstrip().startswith("#"):
            return line.strip()
    return ""


def intent_from_args(args: list[str]) -> tuple[str | None, str | None]:
    """(subject the command line asked for, why we do not judge) — one of the two is always None."""
    messages: list[str] = []
    msg_file: str | None = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            break
        if arg.startswith("--"):
            name, sep, value = arg.partition("=")
            key = name[2:]
            if key == "message":
                if sep:
                    messages.append(value)
                elif i + 1 < len(args):
                    messages.append(args[i + 1])
                    i += 1
            elif key == "file":
                if sep:
                    msg_file = value
                elif i + 1 < len(args):
                    msg_file = args[i + 1]
                    i += 1
            elif key in SKIP_LONG:
                return None, "--" + key
        elif arg.startswith("-") and arg != "-":
            j = 1
            while j < len(arg):
                flag = arg[j]
                if flag == "m":
                    rest = arg[j + 1:]
                    if rest:
                        messages.append(rest)
                    elif i + 1 < len(args):
                        messages.append(args[i + 1])
                        i += 1
                    break
                if flag in SKIP_SHORT:
                    if flag in "cCt" and not arg[j + 1:] and i + 1 < len(args):
                        i += 1  # -c/-C <rev>, -t <file> take the next argument
                    return None, "-" + flag
                j += 1
        i += 1
    if messages:
        return first_line(messages[0]), None
    if msg_file and msg_file != "-":
        try:
            return first_line(Path(msg_file).read_text(encoding="utf-8", errors="replace")), None
        except OSError:
            return None, "-F file unreadable"
    return None, "no -m/-F on the command line"


def intent(argv: list[str] | None = None) -> tuple[str | None, str | None]:
    return intent_from_args(commit_args(argv if argv is not None else parent_argv()))


def check_msg(msg_file: str) -> int:
    if os.environ.get("PRODUCER_ALLOW_MSG_GUARD") == "1":
        return 0
    wanted, _why = intent()
    if not wanted:  # cannot know what this commit asked for: never refuse on a guess
        return 0
    try:
        found = first_line(Path(msg_file).read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return 0
    if found == wanted:
        return 0
    sys.stderr.write(REFUSE % (wanted, found))
    return 1


def sha_of(path: str) -> tuple[int, str]:
    """The honest self-report: the commit that ADDED or CHANGED `path`, not `git log -1`."""
    code, out = _git("--literal-pathspecs", "log", "-1", "--format=%h", "--no-renames",
                     "--diff-filter=AM", "--", path)
    if code != 0:
        return 1, ""
    return 0, out.strip()


def verify(path: str, claimed: str) -> int:
    code, full = _git("rev-parse", "--verify", "--quiet", claimed + "^{commit}")
    full = full.strip()
    if code != 0 or not full:
        print("cannot resolve %s as a commit" % claimed)
        return 1
    code, honest = _git("--literal-pathspecs", "log", "-1", "--format=%H", "--no-renames",
                        "--diff-filter=AM", "--", path)
    honest = honest.strip()
    code2, present = _git("--literal-pathspecs", "ls-tree", full, "--", path)
    if not honest:
        print("MISMATCH: no commit ever added or changed %s" % path)
        return 1
    if honest == full and code2 == 0 and present.strip():
        print("OK: %s added/changed %s at %s" % (full[:10], path, honest[:10]))
        return 0
    print("MISMATCH: %s did not add/change %s; the honest sha for %s is %s"
          % (full[:10], path, path, honest[:10]))
    return 1


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd = argv[0]
    if cmd == "check-msg" and len(argv) == 2:
        return check_msg(argv[1])
    if cmd == "intent" and len(argv) == 1:
        wanted, why = intent()
        print(wanted if wanted else "not judged: " + str(why))
        return 0 if wanted else 1
    if cmd == "sha" and len(argv) == 2:
        code, sha = sha_of(argv[1])
        if sha:
            print(sha)
        return code
    if cmd == "verify" and len(argv) == 3:
        return verify(argv[1], argv[2])
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
