#!/usr/bin/env python3
"""Commit mutex: one `git commit` per git directory inside the window git cannot see.

WHY. `git commit -m/-F` writes its message into ONE fixed file per git directory, `$GIT_DIR/COMMIT_EDITMSG`,
runs the hooks, and only then reads that file back as the commit's message. Two lanes inside that window
decide each other's commit. `tools/commit_msg_guard.py` checks the file at `commit-msg`, but git reads it a few
milliseconds after that hook returns, and a write landing in that gap still mislabels the commit.

WHAT THIS DOES. The window is serialised instead of inspected: `pre-commit` (which git runs BEFORE
it writes the message — measured, the file still holds the previous commit's message) takes
`$GIT_DIR/producer-commit.lock` on behalf of the `git commit` process, and `post-commit` gives it back, so
no lane is ever inside its message window while another lane is inside its own. A foreign write
cannot land there at all.

WHY A WAITER IS REFUSED, NOT QUEUED THROUGH. git captures the parent HEAD
BEFORE it runs `pre-commit`: a lane that waits for the holder and then proceeds sees its ref update
fail with "cannot lock ref 'HEAD': is at <holder's commit> but expected <the tree it started on>".
Queueing therefore cannot save the waiter's commit, and waiting for a holder that SUCCEEDS only
costs it seconds. So `acquire` waits up to `PRODUCER_COMMIT_LOCK_WAIT` seconds (default 60) while the
holder is alive, and gives up early — with its own clear line, not git's — the moment HEAD moves:
"another lane's commit landed; nothing was committed; re-run". The wait still pays for the case it
can win: a holder whose commit FAILS or dies leaves HEAD where it was and releases the lock, and
the waiter then commits normally.

A lock whose holder is gone is taken over, never waited on: the holder is identified by pid AND its
process start time (`/proc/<pid>/stat` field 22, `ps -o lstart=` elsewhere), so a recycled pid is
not mistaken for the owner. All reads and writes of the lock happen under a short kernel flock on
`$GIT_DIR/producer-commit.arbiter` (released by the kernel when its owner dies), so two waiters can never
both take over the same stale lock.

Belt and braces (`expect` / `check-head`): at `commit-msg` the subject this commit asked for is
recorded, and `post-commit` compares HEAD's subject with it. A mismatch is printed loudly and appended to `$GIT_DIR/producer-commit-alarms.log`,
because a commit that records the wrong message is worse when it is silent.

Installed by `tools/knowledge_gate.py install` (the one installer) into `pre-commit`,
`prepare-commit-msg` (merge commits), `post-commit` and `post-merge`. `PRODUCER_ALLOW_COMMIT_LOCK=1`
skips the mutex (only on the owner's word); it is never used in a delivery.

Commands:
  commit_mutex.py acquire [--wait SECONDS]   take the lock (pre-commit; merge in prepare-commit-msg)
  commit_mutex.py release                    give it back if it is ours (post-commit, post-merge)
  commit_mutex.py expect                     record what this commit asked for (commit-msg)
  commit_mutex.py check-head                 HEAD's subject vs that record; loud on a mismatch
  commit_mutex.py status                     one line: free, or held by whom
"""
from __future__ import annotations

import errno
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

LOCK_NAME = "producer-commit.lock"
ARBITER_NAME = "producer-commit.arbiter"
ALARMS_NAME = "producer-commit-alarms.log"
EXPECT_PREFIX = "producer-commit-expect."
DEFAULT_WAIT = 60.0           # seconds a waiter waits before refusing (PRODUCER_COMMIT_LOCK_WAIT)
UNREADABLE_GRACE = 3.0        # a lock file we cannot parse is "being written" for this long
FOREIGN_HOST_GRACE = 1800.0   # a lock from another machine: judged by age alone

REFUSE = (
    "\nCOMMIT MUTEX refused this commit — another `git commit` holds %s\n"
    "  holder: pid %s, started %s (%s ago)%s\n"
    "  this lane waited %d s and gave up; nothing was committed.\n"
    "Two commits in one git directory share ONE message file ($GIT_DIR/COMMIT_EDITMSG), so the second\n"
    "one waits its turn; otherwise one lane's files can land under the other lane's subject.\n"
    "Re-run the same command when that lane's commit has finished — the lock is the fix.\n")

REFUSE_LANDED = (
    "\nCOMMIT MUTEX refused this commit — another lane's commit landed in %s while this lane\n"
    "waited for %s, so HEAD moved %s -> %s.\n"
    "git captures the parent HEAD before pre-commit runs, so continuing would fail on the ref a\n"
    "second from now (cannot lock ref 'HEAD': is at ... but expected ...).\n"
    "NOTHING was committed and nothing of this lane was lost: its message and its staged paths are\n"
    "untouched. Re-run the same command — the tree is free again.\n")

TAKEOVER = ("commit mutex: took over a stale lock (pid %s, started %s, %s) — its owner is gone\n")


# ---------------------------------------------------------------- the git dir and this process

def git_dir() -> Path:
    """`$GIT_DIR` of the repository whose COMMIT_EDITMSG the hooks are writing in (worktree-aware)."""
    env = os.environ.get("GIT_DIR")
    proc = subprocess.run(["git", "rev-parse", "--absolute-git-dir"], capture_output=True, text=True)
    if proc.returncode == 0 and proc.stdout.strip():
        return Path(proc.stdout.strip())
    if env:
        return Path(env).resolve()
    return Path(".git").resolve()


def hook_pid() -> int:
    """The `git commit` process this hook belongs to: `PRODUCER_COMMIT_PID` from the hook, else our parent."""
    try:
        pid = int(os.environ.get("PRODUCER_COMMIT_PID", "") or 0)
    except ValueError:
        pid = 0
    return pid or os.getppid()


def proc_start(pid: int) -> str | None:
    """An opaque start time for `pid`, so a recycled pid does not inherit its predecessor's lock."""
    try:  # Linux: field 22 of /proc/<pid>/stat (fields 3.. are space separated after the name)
        raw = Path("/proc/%d/stat" % pid).read_text(encoding="utf-8", errors="replace")
        return raw[raw.rindex(")") + 2:].split()[19]
    except (OSError, ValueError, IndexError):
        pass
    try:  # macOS, BSD
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                             timeout=10).stdout.strip()
        return out or None
    except (OSError, subprocess.SubprocessError):
        return None


def proc_cmd(pid: int) -> str:
    try:  # Linux
        raw = Path("/proc/%d/cmdline" % pid).read_bytes()
        return " ".join(part.decode("utf-8", "replace") for part in raw.split(b"\0") if part)[:200]
    except OSError:
        pass
    try:
        return subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True,
                              timeout=10).stdout.strip()[:200]
    except (OSError, subprocess.SubprocessError):
        return ""


def proc_alive(pid: int, start: str | None) -> bool:
    """True when `pid` is a live process AND is the same incarnation the lock recorded."""
    if start is not None:
        now = proc_start(pid)
        if now is not None:
            return now == start
    try:  # Linux: a zombie has already released its work but not its pid
        state = Path("/proc/%d/stat" % pid).read_text(encoding="utf-8", errors="replace")
        if state[state.rindex(")") + 2:].split()[0] == "Z":
            return False
        return True
    except (OSError, ValueError, IndexError):
        pass
    try:
        os.kill(pid, 0)
    except OSError as exc:
        return exc.errno == errno.EPERM  # alive, just not ours
    return True


# ---------------------------------------------------------------- the arbiter (a short kernel lock)

class arbiter:
    """Mutual exclusion for the few microseconds in which the lock file is read or written.

    Held only inside one command, never across a wait: the persisted ownership is the lock file's
    pid, and the kernel drops this flock when its owner dies, so it can never go stale.
    """

    def __init__(self, gitdir: Path):
        self.path = gitdir / ARBITER_NAME
        self.fh = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a+b")
        try:
            import fcntl
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX)
        except ImportError:  # Windows
            import msvcrt
            msvcrt.locking(self.fh.fileno(), msvcrt.LK_LOCK, 1)
        return self

    def __exit__(self, *exc):
        try:
            import fcntl
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        except ImportError:
            import msvcrt
            self.fh.seek(0)
            msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
        self.fh.close()
        return False


# ---------------------------------------------------------------- the lock file

def read_lock(path: Path) -> dict | None:
    try:
        info = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    return info if isinstance(info, dict) and "pid" in info else None


def _age(info: dict) -> float:
    try:
        return max(0.0, time.time() - float(info.get("time", 0)))
    except (TypeError, ValueError):
        return 0.0


def _stale(path: Path, info: dict | None) -> tuple[bool, str]:
    """(stale, why) — a lock whose owner is gone, or an unreadable one nobody is still writing."""
    if info is None:
        try:
            age = time.time() - path.stat().st_mtime
        except OSError:
            return False, "vanished"
        return age > UNREADABLE_GRACE, "unreadable, %.1f s old" % age
    pid = int(info.get("pid") or 0)
    start = info.get("start")
    if info.get("host") != socket.gethostname():
        age = _age(info)
        return age > FOREIGN_HOST_GRACE, "host %s, %.0f s old" % (info.get("host"), age)
    if pid <= 0:
        return True, "no pid"
    if proc_alive(pid, start):
        return False, "alive"
    return True, "pid %d is gone" % pid


def write_lock(path: Path, info: dict) -> None:
    tmp = path.with_name(path.name + ".%d.tmp" % os.getpid())
    tmp.write_text(json.dumps(info, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def head_sha() -> str:
    return subprocess.run(["git", "rev-parse", "--verify", "--quiet", "HEAD"], capture_output=True,
                          text=True).stdout.strip()


def _holder_text(holder: dict | None) -> str:
    if not holder:
        return "an earlier lane (its lock was already gone)"
    cmd = holder.get("cmd") or ""
    return "pid %s%s" % (holder.get("pid"), (", " + cmd) if cmd else "")


def acquire(wait: float) -> int:
    gitdir = git_dir()
    lock = gitdir / LOCK_NAME
    pid = hook_pid()
    me = {"pid": pid, "start": proc_start(pid), "host": socket.gethostname(),
          "time": time.time(), "cmd": proc_cmd(pid)}
    head_before = head_sha()
    deadline = time.monotonic() + wait
    started_waiting = time.monotonic()
    waited = False
    seen: dict | None = None

    def refused_landed(now: str) -> int:
        sys.stderr.write(REFUSE_LANDED % (lock, _holder_text(seen),
                                          head_before[:10] or "(none)", now[:10] or "(none)"))
        return 1

    while True:
        wrote = acquired_after_wait = False
        with arbiter(gitdir):
            info = read_lock(lock)
            stale, why = _stale(lock, info)
            ours = bool(info) and int(info.get("pid") or 0) == me["pid"] \
                and info.get("start") == me["start"] and info.get("host") == me["host"]
            if info is None or stale or ours:
                if stale and not ours:
                    sys.stderr.write(TAKEOVER % (info.get("pid") if info else "?",
                                                 info.get("start") if info else "?",
                                                 why) if info else
                                     "commit mutex: took over an unreadable lock (%s)\n" % why)
                write_lock(lock, me)
                wrote = True
                acquired_after_wait = waited and not ours
            elif info:
                seen = info
        if wrote:
            if acquired_after_wait:
                now = head_sha()
                # git reads HEAD before any hook runs, so a lane whose commit landed while we
                # waited makes THIS commit's parent stale: give the lock back and say why, rather
                # than let git fail on the ref a second later.
                if now != head_before:
                    release()
                    return refused_landed(now)
            return 0
        now = head_sha()
        if now != head_before:  # a commit landed while we waited: our parent is already stale
            return refused_landed(now)
        waited = True
        if time.monotonic() >= deadline:
            held = time.monotonic() - started_waiting
            sys.stderr.write(REFUSE % (
                lock,
                (seen or {}).get("pid", "?"),
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float((seen or {}).get("time") or 0))),
                "%.0f s" % _age(seen or {}),
                (", cmd: " + seen["cmd"]) if (seen or {}).get("cmd") else "",
                int(held)))
            return 1
        time.sleep(0.2)


def release() -> int:
    gitdir = git_dir()
    lock = gitdir / LOCK_NAME
    pid = hook_pid()
    with arbiter(gitdir):
        info = read_lock(lock)
        if info is None:
            if lock.exists():
                sys.stderr.write("commit mutex: %s is unreadable; left in place\n" % lock)
            return 0
        if int(info.get("pid") or 0) == pid and info.get("host") == socket.gethostname():
            try:
                lock.unlink()
            except OSError:
                pass
            return 0
        sys.stderr.write("commit mutex: %s belongs to pid %s, not %s; left in place\n"
                         % (lock, info.get("pid"), pid))
        return 0


# ---------------------------------------------------------------- the message this commit asked for

def _expect_path(gitdir: Path, pid: int) -> Path:
    return gitdir / (EXPECT_PREFIX + str(pid) + ".json")


def expect() -> int:
    """Record the subject this commit's own command line asked for, for `check-head` to compare."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from commit_msg_guard import intent

    wanted, why = intent()
    if not wanted:
        return 0  # editor, -c, -C, --amend, merge, unreadable argv: never judged
    gitdir = git_dir()
    _expect_path(gitdir, hook_pid()).write_text(
        json.dumps({"subject": wanted, "time": time.time(), "why": why}), encoding="utf-8")
    return 0


def check_head() -> int:
    """Loud when HEAD's subject is not the one this commit asked for (post-commit)."""
    gitdir = git_dir()
    path = _expect_path(gitdir, hook_pid())
    try:
        record = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return 0
    try:
        path.unlink()
    except OSError:
        pass
    wanted = record.get("subject") or ""
    proc = subprocess.run(["git", "log", "-1", "--format=%s"], capture_output=True, text=True)
    found = proc.stdout.strip() if proc.returncode == 0 else ""
    if wanted and found == wanted:
        return 0
    sha = subprocess.run(["git", "log", "-1", "--format=%h"], capture_output=True,
                         text=True).stdout.strip()
    line = ("COMMIT MUTEX ALARM: %s records %r, but this commit asked for %r — a foreign write "
            "reached %s after the commit-msg guard looked. Check the tree's commit order before "
            "you quote this sha anywhere.\n" % (sha or "HEAD", found, wanted,
                                                gitdir / "COMMIT_EDITMSG"))
    sys.stderr.write("\n" + line + "\n")
    try:
        with open(gitdir / ALARMS_NAME, "a", encoding="utf-8") as fh:
            fh.write("%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), line))
    except OSError:
        pass
    return 1


def status() -> int:
    gitdir = git_dir()
    lock = gitdir / LOCK_NAME
    info = read_lock(lock)
    if info is None:
        print("commit mutex: %s" % ("free" if not lock.exists() else "unreadable lock %s" % lock))
        return 0 if not lock.exists() else 1
    stale, why = _stale(lock, info)
    print("commit mutex: %s by pid %s (%s), %s"
          % ("STALE" if stale else "held", info.get("pid"), why, (info.get("cmd") or "")[:80]))
    return 0 if not stale else 1


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if os.environ.get("PRODUCER_ALLOW_COMMIT_LOCK") == "1" and argv[0] in ("acquire", "release"):
        return 0
    cmd = argv[0]
    if cmd == "acquire":
        wait = DEFAULT_WAIT
        try:
            wait = float(os.environ.get("PRODUCER_COMMIT_LOCK_WAIT") or DEFAULT_WAIT)
        except ValueError:
            pass
        if "--wait" in argv:
            try:
                wait = float(argv[argv.index("--wait") + 1])
            except (IndexError, ValueError):
                print("acquire --wait needs seconds", file=sys.stderr)
                return 2
        return acquire(max(0.0, wait))
    if cmd == "release":
        return release()
    if cmd == "expect":
        return expect()
    if cmd == "check-head":
        return check_head()
    if cmd == "status":
        return status()
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
