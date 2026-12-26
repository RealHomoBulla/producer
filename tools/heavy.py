#!/usr/bin/env python3
r"""python3 tools/heavy.py status                 # who holds a slot, who waits
python3 tools/heavy.py run -- COMMAND ...     # take a slot (wait in line), run COMMAND, free the slot

**Why.** 16 threads; many Workers ran full vitest, tsc and browser walks at once and tests timed out falsely.

**What is heavy** (`classify_node`, `classify_python`, `headless_browser`): vitest over more than FEW test files (or with
no file filter), `tsc`, `vite build`, `playwright test|screenshot|pdf`, `tests/run_all.py`, pytest over more than FEW
files, `unittest discover`, and any headless browser a Python or Node process starts. Watch modes, dev servers,
`--version`, `--list` and `--collect-only` are not.

**Nobody has to remember it.** `tools/worker.py launch` puts `tools/heavy_env/` into every new Worker tab:
`NODE_OPTIONS=--require heavy_gate.cjs` gates every Node process, `PYTHONPATH` loads `sitecustomize.py` into every
Python. `python3 tools/worker.py heavy -- COMMAND` stays as the explicit road for anything else.

**Re-entry.** A process inside a held slot (itself or an ancestor holds it, or `PRODUCER_HEAVY_HELD` names a pid that still
holds one) takes no second slot, so a suite that starts vitest or a browser never waits for itself.

`PRODUCER_HEAVY_DIR` moves the slot folder (tests). `PRODUCER_HEAVY_GATE=off` switches the automatic gate off (tests of the gate's
own callers, a person debugging it). Windows: no gate. Stdlib only."""
from __future__ import annotations

import argparse
import contextlib
import datetime
import errno
import json
import os
import re
import signal
import subprocess
import sys
import time

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

SLOTS = 2                     # `<slot dir>/slots` (a number 1 to 8) overrides it on this machine, see slot_count
FEW = 3                       # a vitest / pytest run over this many test files or fewer is not heavy
POLL_SECONDS = 0.5
KEEP_SECONDS = 0.5            # how often a keeper looks; it only ever sleeps between looks
LOCK_FD_FLOOR = 200           # the held lock moves up here: a shell script's own `exec 3>` must not close it
SAY_SECONDS = 30.0
DIR_ENV = "PRODUCER_HEAVY_DIR"
HELD_ENV = "PRODUCER_HEAVY_HELD"
OFF_ENV = "PRODUCER_HEAVY_GATE"
DEFAULT_DIR = "~/.cache/producer-suite/heavy"
QUEUE = "queue"

VITEST_TEST_RE = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?$")
PYTEST_TEST_RE = re.compile(r"^(?:test_.*|.*_test)\.py$")
SKIP_DIRS = frozenset({"node_modules", "dist", ".git", ".runtime", ".cache", "work", "media", "__pycache__"})
VITEST_COMMANDS = ("run", "watch", "dev", "bench", "related", "list", "init", "typecheck")
VITEST_VALUE_FLAGS = frozenset({
    "-r", "--root", "-c", "--config", "-t", "--testNamePattern", "--reporter", "--outputFile", "--maxWorkers",
    "--minWorkers", "--pool", "--environment", "--testTimeout", "--hookTimeout", "--teardownTimeout", "--project",
    "--dir", "--shard", "--retry", "--bail", "--exclude", "--mode", "--maxConcurrency"})
PYTEST_VALUE_FLAGS = frozenset({
    "-k", "-m", "-p", "-o", "-c", "-n", "-W", "--basetemp", "--rootdir", "--deselect", "--ignore", "--ignore-glob",
    "--maxfail", "--tb", "--durations", "--junitxml", "--timeout", "--confcutdir", "--log-level", "--color"})
BROWSER_RE = re.compile(r"^(?:chrome|chromium|chromium-browser|chromium-headless-shell|chrome-headless-shell|headless_shell|"
                        r"google-chrome(?:-stable)?|msedge|firefox|firefox-bin)$")
ALWAYS_HEADLESS = frozenset({"chrome-headless-shell", "headless_shell", "chromium-headless-shell"})


class Busy(Exception):
    """Both slots are taken and the caller asked not to wait."""


class Gone(Exception):
    """The slot folder vanished while waiting: there is no line any more."""


# ------------------------------------------------------------------ what is heavy
def _count_tests(base: str, filters: list[str], pattern: re.Pattern, *, substring: bool) -> int:
    """How many test files the filters select, counted only up to FEW + 1."""
    found: set[str] = set()
    for flt in filters:
        flt = re.sub(r"(?::\d+)+$", "", flt.split("::", 1)[0])
        path = os.path.normpath(os.path.join(base, flt))
        if os.path.isfile(path):
            found.add(path)
            continue
        top = path if os.path.isdir(path) else base
        if not os.path.isdir(path) and not substring:
            continue
        before = len(found)
        for folder, dirs, files in os.walk(top):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            for name in files:
                full = os.path.join(folder, name)
                if pattern.search(name) and (top == path or flt in os.path.relpath(full, base)):
                    found.add(full)
            if len(found) > FEW:
                return FEW + 1
        if substring and len(found) == before:
            return FEW + 1           # a filter we cannot resolve proves nothing about the size: gate it
    return len(found)


def _split_args(args: list[str], value_flags: frozenset) -> tuple[list[str], dict[str, str]]:
    """(positionals, flags): `--x=v` and `--x v` (for known value flags) become flags[--x] = v."""
    positional: list[str] = []
    flags: dict[str, str] = {}
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            positional.extend(args[i + 1:])
            break
        if arg.startswith("-") and len(arg) > 1:
            name, eq, value = arg.partition("=")
            if not eq and name in value_flags and i + 1 < len(args):
                value = args[i + 1]
                i += 1
            flags[name] = value
        else:
            positional.append(arg)
        i += 1
    return positional, flags


def classify_node(script: str, args: list[str], cwd: str) -> str:
    """Why this Node command line is a heavy run, or ""."""
    base = os.path.basename(script or "")
    posix = (script or "").replace(os.sep, "/")
    if base in ("vitest", "vitest.mjs"):
        positional, flags = _split_args(list(args), VITEST_VALUE_FLAGS)
        if any(f in flags for f in ("-h", "--help", "-v", "--version", "-w", "--watch")):
            return ""
        command = positional.pop(0) if positional and positional[0] in VITEST_COMMANDS else ""
        if command in ("watch", "dev", "list", "init"):
            return ""                # a watch never ends and would hold its slot for ever
        if command == "related" or "--changed" in flags:
            return "vitest over changed files"
        if not positional:
            return "vitest with no file filter"
        root = flags.get("--dir") or flags.get("--root") or flags.get("-r") or ""
        count = _count_tests(os.path.normpath(os.path.join(cwd, root)), positional, VITEST_TEST_RE, substring=True)
        return f"vitest over more than {FEW} files" if count > FEW else ""
    if base in ("tsc", "tsc.js"):
        if any(a in ("-h", "--help", "-v", "--version", "--init", "-w", "--watch", "--showConfig") for a in args):
            return ""
        return "tsc"
    if base in ("vite", "vite.js"):
        positional, flags = _split_args(list(args), frozenset({"-c", "--config", "--outDir", "--mode", "--base", "-m"}))
        if positional[:1] != ["build"] or any(f in flags for f in ("-h", "--help", "-w", "--watch")):
            return ""
        return "vite build"
    if base == "playwright" or (base == "cli.js" and re.search(r"/(?:playwright|@playwright/test)/cli\.js$", posix)):
        return "playwright " + args[0] if args[:1] and args[0] in ("test", "screenshot", "pdf") else ""
    return ""


def classify_python(argv: list[str], cwd: str) -> str:
    """Why this Python command line (``sys.orig_argv``) is a heavy run, or ""."""
    i, module, script = 1, "", ""
    while i < len(argv):
        arg = argv[i]
        if arg.startswith("-m"):
            module = arg[2:] or (argv[i + 1] if i + 1 < len(argv) else "")
            i += 1 if arg[2:] else 2
            break
        if arg.startswith("-c") or arg == "-":
            return ""
        if arg in ("-X", "-W"):
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        script = arg
        i += 1
        break
    rest = list(argv[i:])
    name = os.path.basename(script)
    if name == "run_all.py" and os.path.basename(os.path.dirname(os.path.abspath(os.path.join(cwd, script)))) == "tests":
        return "" if "--list" in rest else "the whole python suite"
    if module == "unittest":
        return "unittest discover" if not rest or "discover" in rest else ""
    if module == "pytest" or name in ("pytest", "py.test"):
        positional, flags = _split_args(rest, PYTEST_VALUE_FLAGS)
        if any(f in flags for f in ("-h", "--help", "-V", "--version", "--collect-only", "--co", "--fixtures")):
            return ""
        if not positional:
            return "pytest with no file list"
        count = _count_tests(cwd, positional, PYTEST_TEST_RE, substring=False)
        return f"pytest over more than {FEW} files" if count > FEW else ""
    return ""


def headless_browser(argv) -> str:
    """Why starting ``argv`` starts a headless browser, or "" (a shell string is never judged)."""
    if not isinstance(argv, (list, tuple)) or not argv:
        return ""
    words = [os.fsdecode(a) if isinstance(a, (bytes, os.PathLike)) else str(a) for a in argv]
    base = os.path.basename(words[0])
    flags = words[1:]
    if "--version" in flags or "--help" in flags:
        return ""
    if base == "flatpak":
        if not any(re.search(r"chrom|firefox", w, re.I) for w in flags):
            return ""
    elif not BROWSER_RE.match(base):
        return ""
    headless = base in ALWAYS_HEADLESS or any(re.match(r"--?headless(?:$|=)", w) for w in flags)
    return f"headless browser ({base})" if headless else ""


# ------------------------------------------------------------------ slots
def slot_count(directory=None) -> int:
    try:
        with open(os.path.join(slot_dir(directory), "slots"), encoding="utf-8") as f:
            text = f.read().strip()
    except OSError:
        return SLOTS
    count, _, rest = text.partition(" ")
    try:
        number = min(8, max(1, int(count)))
    except ValueError:
        return SLOTS
    rest = rest.strip()
    if not rest:
        return number                    # the owner's word with no end
    if not rest.startswith("until=") or _slots_spent(rest[len("until="):].strip()):
        return SLOTS                     # ended, or a record no one can honour: the default stands
    return number


def _slots_spent(stamp: str) -> bool:
    """True when that ISO 8601 moment has passed (or cannot be read, which is not a ruling to go beyond SLOTS)."""
    try:
        when = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    return when <= datetime.datetime.now(datetime.timezone.utc)


def slot_dir(directory: str | os.PathLike | None = None) -> str:
    return os.path.expanduser(str(directory or os.environ.get(DIR_ENV) or DEFAULT_DIR))


def owner_id(env=None, cwd: str | os.PathLike | None = None) -> str:
    r"""Who started this run: the Orca task, else the lane (terminal handle), else the worktree path."""
    env = os.environ if env is None else env
    task = str(env.get("ORCA_TASK_ID") or "").strip()
    if task:
        return "task:" + task
    handle = str(env.get("ORCA_TERMINAL_HANDLE") or "").strip()
    if handle:
        return "lane:" + handle
    try:
        here = os.path.realpath(str(cwd) if cwd is not None else os.getcwd())
    except OSError:
        here = ""
    folder = here
    while folder and folder != os.path.dirname(folder):
        if os.path.exists(os.path.join(folder, ".git")):
            return "worktree:" + folder
        folder = os.path.dirname(folder)
    return "worktree:" + (here or "?")


def disabled() -> bool:
    return fcntl is None or os.environ.get(OFF_ENV, "").strip().lower() == "off"


NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _try_lock(path: str, dir_fd: int | None = None) -> int | None:
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | NOFOLLOW, 0o600, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None
        raise
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _read(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.loads(fh.read() or "{}")
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _slot_path(directory: str, index: int) -> str:
    return os.path.join(directory, f"slot-{index}.lock")


_SLOT_NAME = re.compile(r"slot-(\d+)\.lock")


def holders(directory: str | os.PathLike | None = None) -> list[dict]:
    r"""The slots that are locked right now, with what their holder wrote."""
    directory = slot_dir(directory)
    out = []
    try:
        names = os.listdir(directory)
    except OSError:
        return out
    for name in sorted(names):
        match = _SLOT_NAME.fullmatch(name)
        if match is None:
            continue
        fd = _try_lock(os.path.join(directory, name))
        if fd is not None:
            os.close(fd)
            continue
        out.append({**_read(os.path.join(directory, name)), "slot": int(match.group(1))})
    return sorted(out, key=lambda h: h["slot"])


def _stat_fields(pid: int) -> list[str]:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return []
    return text[text.rfind(")") + 2:].split()


def _ancestors(pid: int) -> set[int]:
    seen: set[int] = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        fields = _stat_fields(pid)
        pid = int(fields[1]) if len(fields) > 1 else 0
    return seen


def inside(pid: int | None = None, directory: str | os.PathLike | None = None) -> bool:
    """True when ``pid`` already runs inside a held slot."""
    mine = _ancestors(pid or os.getpid())
    named = os.environ.get(HELD_ENV, "")
    if named.isdigit():
        mine.add(int(named))
    return any(h.get("pid") in mine or h.get("child") in mine for h in holders(directory))


PRIORITY_FILE = "priority.json"   # `<slot dir>/priority.json`: {"match": [substrings]} — runs that go first in line
PRIORITY_MARK = "!"               # sorts before the digits of an ordinary ticket, after nothing else that is live


def priority(label: str, directory: str | os.PathLike | None = None) -> bool:
    r"""`PRODUCER_HEAVY_PRIORITY=1` in the run's environment, or any `match` substring of `<slot dir>/priority.json` found in the
    run's label (its cwd for a Node run), its working directory or its `ORCA_TERMINAL_HANDLE`. Among first-in-line runs
    the order stays first come, first served; a run already waiting keeps its place."""
    if os.environ.get("PRODUCER_HEAVY_PRIORITY", "").strip().lower() in ("1", "on", "yes", "true"):
        return True
    try:
        with open(os.path.join(slot_dir(directory), PRIORITY_FILE), encoding="utf-8") as handle:
            match = [str(m) for m in (json.load(handle).get("match") or []) if str(m).strip()]
    except (OSError, ValueError, AttributeError):
        return False
    try:
        here = os.getcwd()
    except OSError:
        here = ""
    seen = " ".join((label, here, os.environ.get("ORCA_TERMINAL_HANDLE", "")))
    return any(m in seen for m in match)


def owner_limit(owner: str, directory: str | os.PathLike | None = None) -> int:
    try:
        with open(os.path.join(slot_dir(directory), PRIORITY_FILE), encoding="utf-8") as handle:
            wide = json.load(handle).get("wide") or {}
        return max([1] + [int(n) for part, n in wide.items() if str(part).strip() and str(part) in owner])
    except (OSError, ValueError, TypeError, AttributeError):
        return 1


META_DIR = ".owners"              # ticket metadata (owner, command, since) beside the queue, hidden from waiting()


def _meta_path(directory: str, name: str) -> str:
    return os.path.join(directory, QUEUE, META_DIR, os.path.basename(name))


def _write_meta(directory: str, name: str, meta: dict) -> None:
    """Best effort: a missing meta only makes the ticket's owner unknown, never blocks the line."""
    folder = os.path.join(directory, QUEUE, META_DIR)
    try:
        if os.path.islink(folder):
            os.unlink(folder)
        os.makedirs(folder, exist_ok=True)
        path = _meta_path(directory, name)
        if os.path.islink(path):
            return
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | NOFOLLOW, 0o600)
        try:
            os.write(fd, json.dumps(meta).encode("utf-8"))
        finally:
            os.close(fd)
    except OSError:
        pass


def _read_meta(directory: str, name: str) -> dict:
    try:
        with open(_meta_path(directory, name), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _drop_meta(directory: str, name: str) -> None:
    with contextlib.suppress(OSError):
        os.unlink(_meta_path(directory, name))


def _ticket(directory: str, first: bool = False, since: int | None = None, owner: str = "",
            label: str = "") -> tuple[str, int]:
    queue = os.path.join(directory, QUEUE)
    if os.path.islink(queue):
        os.unlink(queue)              # the link only, never what it points at
    os.makedirs(queue, exist_ok=True)
    stamp = since or time.time_ns()
    name = f"{PRIORITY_MARK if first else ''}{stamp:020d}-{os.getpid()}"
    temporary, final = os.path.join(queue, "." + name), os.path.join(queue, name)
    fd = _try_lock(temporary)
    if fd is None:
        raise OSError(errno.ELOOP, "a link stands where this ticket goes", temporary)
    os.rename(temporary, final)       # the ticket appears already locked: nobody can mistake it for a dead one
    _write_meta(directory, name, {"owner": owner, "what": label, "since": stamp, "first": bool(first)})
    return final, fd


def waiting(directory: str | os.PathLike | None = None, before: str | None = None) -> list[str]:
    """Live tickets in order (those ahead of ``before``); a ticket whose owner died is removed."""
    directory = slot_dir(directory)
    queue = os.path.join(directory, QUEUE)
    by_fd = os.open in os.supports_dir_fd and os.unlink in os.supports_dir_fd
    try:
        qfd = os.open(queue, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | NOFOLLOW) if by_fd else None
        names = sorted(n for n in os.listdir(queue if qfd is None else qfd) if not n.startswith("."))
    except OSError:
        return []                     # no queue, or a link in its place: nothing to judge, nothing to delete
    live = []
    try:
        for name in names:
            path = os.path.join(queue, name)
            if before is not None and path >= before:
                break
            try:
                fd = os.open(name if qfd is not None else path, os.O_RDWR | NOFOLLOW, dir_fd=qfd)
            except OSError:
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                live.append(path)
            else:
                with contextlib.suppress(OSError):
                    os.unlink(name if qfd is not None else path, dir_fd=qfd)
                _drop_meta(directory, name)
            finally:
                os.close(fd)
    finally:
        if qfd is not None:
            os.close(qfd)
    return live


def line_entries(directory: str | os.PathLike | None = None) -> list[dict]:
    directory = slot_dir(directory)
    entries = []
    for path in waiting(directory):
        name = os.path.basename(path)
        meta = _read_meta(directory, name)
        first = name.startswith(PRIORITY_MARK)
        core = name[1:] if first else name
        stamp, _, pid_word = core.partition("-")
        try:
            waiting_since = int(meta.get("since") or stamp)
        except (TypeError, ValueError):
            waiting_since = 0
        try:
            pid = int(pid_word)
        except ValueError:
            pid = 0
        entries.append({"path": path, "pid": pid, "owner": str(meta.get("owner") or ""),
                        "command": str(meta.get("what") or ""), "since": waiting_since, "first": first})
    entries.sort(key=lambda e: (0 if e["first"] else 1, e["since"], e["pid"]))
    return entries


def _line_rank(directory: str, ticket: str, me: str, live_holders: list[dict]) -> tuple[int | None, int, bool]:
    """(our place among eligible runs, eligible runs ahead, blocked by our own owner).

    A ticket is skipped while its owner has as many slots and earlier live tickets as it may hold (`owner_limit`, 1 for
    nearly everyone): it keeps its place in the queue (the ticket stays, with its arrival time) but others pass it (its
    place is not counted ahead of them)."""
    taken: dict[str, int] = {}
    for holder in live_holders:
        if holder.get("owner"):
            taken[str(holder["owner"])] = taken.get(str(holder["owner"]), 0) + 1
    limits: dict[str, int] = {}

    def full(key: str) -> bool:
        if key not in taken:
            return False
        if key not in limits:
            limits[key] = owner_limit(key, directory)
        return taken[key] >= limits[key]

    eligible = 0
    name = os.path.basename(ticket)
    for entry in line_entries(directory):
        entry_name = os.path.basename(entry["path"])
        key = entry["owner"] or ("anon:" + entry_name)
        if entry_name == name:
            if full(key):
                return None, eligible, True
            return eligible + 1, eligible, False
        if full(key):
            continue
        taken[key] = taken.get(key, 0) + 1
        eligible += 1
    if full(me):
        return None, eligible, True
    return eligible + 1, eligible, False


def _say(text: str) -> None:
    with contextlib.suppress(OSError, ValueError):
        print(text, file=sys.stderr, flush=True)


def _vanished(fd: int) -> bool:
    """True when the file behind ``fd`` was unlinked: its slot folder was removed."""
    try:
        return os.fstat(fd).st_nlink == 0
    except OSError:
        return True


def acquire(label: str, *, directory: str | os.PathLike | None = None, wait: bool = True, pid: int | None = None,
            alive=None, on_wait=None, since: int | None = None, owner: str | None = None) -> int | None:
    r"""Lock one slot and return its fd (close it to free the slot)."""
    directory = slot_dir(directory)
    os.makedirs(directory, exist_ok=True)
    me = owner if owner is not None else owner_id()
    ticket, ticket_fd = _ticket(directory, priority(label, directory), since, owner=me, label=label)
    told: float | None = None
    ahead = 0
    try:
        while True:
            if (alive is not None and not alive()) or _vanished(ticket_fd):
                return None
            try:
                live_holders = holders(directory)
                held = {h["slot"] for h in live_holders}
                count = slot_count(directory)
                free = [i for i in range(count) if i not in held][:max(0, count - len(held))]
                rank, ahead, blocked_owner = _line_rank(directory, ticket, me, live_holders)
                if rank is not None and rank <= len(free):
                    for index in free:
                        fd = _try_lock(_slot_path(directory, index))
                        if fd is None:
                            continue
                        high = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, LOCK_FD_FLOOR)  # the same open file, same lock
                        os.close(fd)
                        record = {"pid": pid or os.getpid(), "what": label, "since": time.time(),
                                  "handle": os.environ.get("ORCA_TERMINAL_HANDLE", ""), "owner": me}
                        _write_record(high, record)
                        if told is not None:
                            _say(f"heavy: slot {index} is free now, starting: {label}")
                        return high
            except FileNotFoundError:
                if _vanished(ticket_fd):
                    return None
                raise
            busy = "; ".join(f"pid {h.get('pid', '?')} {h.get('what', '?')}" for h in holders(directory))
            if not wait:
                if blocked_owner:
                    raise Busy(f"the same owner ({me}) already holds a heavy slot or waits ahead")
                raise Busy(f"both heavy slots are taken ({busy})" if busy else "others wait in line for the heavy slots")
            now = time.monotonic()
            if told is None or now - told >= SAY_SECONDS:
                told = now
                _say(f"heavy: waiting in line ({ahead} ahead; {slot_count(directory)} runs at a time; busy: {busy or '-'}). "
                     f"Not an error: leave it running. [{label}]")
                if on_wait is not None:
                    on_wait(busy)
            time.sleep(POLL_SECONDS)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(ticket)
        _drop_meta(directory, os.path.basename(ticket))
        os.close(ticket_fd)


def _write_record(fd: int, record: dict) -> None:
    os.ftruncate(fd, 0)
    os.pwrite(fd, json.dumps(record).encode("utf-8"), 0)


class Held:
    """A slot this process took (``fd``), or none because it already runs inside one."""

    def __init__(self, fd: int | None):
        self.fd = fd

    def call(self, argv) -> int:
        """``subprocess.call`` whose command shares the lock: killing this wrapper does not free the slot."""
        env = None
        if self.fd is None:
            return subprocess.call(argv, env=env)
        with subprocess.Popen(argv, pass_fds=(self.fd,), env=env) as child:
            try:
                record = _read(f"/proc/self/fd/{self.fd}")
                _write_record(self.fd, {**record, "child": child.pid})
                code = child.wait()
            except BaseException:
                child.kill()                # as subprocess.call does; what it started still holds the lock
                raise
        if code >= 0:                        # it ended by itself: free, even if something it left behind has the file
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        return code                          # killed by a signal: whatever it started keeps the lock while it lives


@contextlib.contextmanager
def slot(label: str, *, directory: str | os.PathLike | None = None, wait: bool = True, on_wait=None,
         since: int | None = None, owner: str | None = None):
    """Hold one heavy slot around a block; run the command with the yielded ``Held.call``. Already inside a slot (or
    no gate here): yields a ``Held`` without one."""
    if fcntl is None or inside(directory=directory):
        yield Held(None)
        return
    fd = acquire(label, directory=directory, wait=wait, on_wait=on_wait, since=since, owner=owner)
    if fd is None:
        raise Gone(f"the slot folder {slot_dir(directory)} vanished while waiting; nothing was started")
    before = {key: os.environ.get(key) for key in (HELD_ENV, DIR_ENV)}
    os.environ[HELD_ENV] = str(os.getpid())
    if directory:
        os.environ[DIR_ENV] = slot_dir(directory)
    try:
        yield Held(fd)
    finally:
        for key, value in before.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        os.close(fd)


_PROCESS_SLOT: int | None = None


def take_for_process(label: str) -> None:
    """Take one slot for the rest of this process's life (the automatic Python gate)."""
    global _PROCESS_SLOT
    if disabled() or _PROCESS_SLOT is not None or inside():
        return
    _PROCESS_SLOT = acquire(label)
    if _PROCESS_SLOT is not None:
        os.environ[HELD_ENV] = str(os.getpid())


# ------------------------------------------------------------------ the keeper (a Node process cannot hold a flock)
def _alive(pid: int, start: str) -> bool:
    fields = _stat_fields(pid)
    return bool(fields) and fields[0] not in ("Z", "X") and fields[19] == start


def _children(pid: int) -> list[int]:
    """The direct children of ``pid``, whichever of its threads started them."""
    found: list[int] = []
    try:
        tasks = os.listdir(f"/proc/{pid}/task")
    except OSError:
        return found
    for task in tasks:
        with contextlib.suppress(OSError, ValueError):
            with open(f"/proc/{pid}/task/{task}/children", encoding="ascii") as fh:
                found.extend(int(word) for word in fh.read().split())
    return found


def _marked(owner: int) -> list[int]:
    """Processes whose environment says they run inside ``owner``'s slot (a child started just before it was killed)."""
    mark = f"{HELD_ENV}={owner}".encode()
    found = []
    for name in os.listdir("/proc"):
        if name.isdigit():
            with contextlib.suppress(OSError):
                with open(f"/proc/{name}/environ", "rb") as fh:
                    if mark in fh.read().split(b"\0"):
                        found.append(int(name))
    return found


def _look(seen: dict[int, str], more) -> None:
    for pid in more:
        fields = _stat_fields(pid)
        if fields and pid not in seen and pid != os.getpid():
            seen[pid] = fields[19]


def _keep(fd: int, owner: int, start: str) -> int:
    """Fork the process that holds the slot while ``owner``'s workload lives; returns its pid in the parent.

    It leaves when the owner says its run ended (the release file), when the owner and everything it started are gone,
    or when the slot folder vanished. One sleep per look: it can never spin."""
    directory = os.path.dirname(os.readlink(f"/proc/self/fd/{fd}"))
    child = os.fork()
    if child:
        return child
    try:
        os.chdir("/")                 # a keeper must not make a worktree look busy
        null = os.open(os.devnull, os.O_RDWR)
        for stream in (0, 1, 2):
            os.dup2(null, stream)
        os.closerange(3, fd)
        os.closerange(fd + 1, 65536)
        released = _release_path(directory, os.getpid())
        seen = {owner: start}
        owner_gone = False
        while not _vanished(fd):
            if os.path.exists(released):
                with contextlib.suppress(OSError):
                    os.unlink(released)
                break
            for pid, born in list(seen.items()):
                if _alive(pid, born):
                    _look(seen, _children(pid))
                else:
                    del seen[pid]
            if not owner_gone and not _alive(owner, start):
                owner_gone = True
                _look(seen, (p for p in _marked(owner) if _stat_fields(p)[:1] not in ([], ["Z"])))
            if not seen:
                break
            time.sleep(KEEP_SECONDS)
    finally:
        os._exit(0)


def _release_path(directory: str, keeper: int) -> str:
    return os.path.join(directory, f"release-{keeper}")


def acquire_for(owner: int, request: dict, reply_fd: int = 1) -> int:
    """`acquire --for PID`: judge the request (stdin JSON, so no command line shows it), wait, hand the slot to a keeper."""
    if request.get("kind") == "browser":
        why = headless_browser(request.get("argv") or [])
    else:
        script = str(request.get("script") or "")
        args = [str(a) for a in request.get("args") or []]
        cwd = str(request.get("cwd") or ".")
        # Older preloaders expect a keeper receipt on stdout. They cannot consume an offloaded exit receipt.
        why = classify_node(script, args, cwd)
    if not why or disabled() or inside(owner):
        return 0
    fields = _stat_fields(owner)
    if not fields:
        return 0
    start = fields[19]
    fd = acquire(f"{why} · {request.get('cwd') or ''}", pid=owner, alive=lambda: _alive(owner, start),
                 owner=owner_id(cwd=request.get("cwd") or None))
    if fd is None:
        return 0
    directory = os.path.dirname(os.readlink(f"/proc/self/fd/{fd}"))
    keeper = _keep(fd, owner, start)
    answer = {"keeper": keeper, "why": why, "release": _release_path(directory, keeper)}
    os.write(reply_fd, (json.dumps(answer) + "\n").encode("utf-8"))
    os._exit(0)                        # no unlock on the way out: the keeper shares this open file


def _cmdline(pid: int) -> list[str]:
    """argv of a live process: /proc where it exists, `ps` where it does not (Linux, then the rest)."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return [a for a in fh.read().decode("utf-8", "replace").split("\0") if a]
    except OSError:
        pass
    try:
        done = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    return done.stdout.split() if done.returncode == 0 else []


def is_keeper(pid: int, owner: int) -> bool:
    """True when `pid` is the process `_keep()` forked for `owner`: `heavy.py acquire --for <owner>`.

    The guard needs the keeper stopped when the last browser of a Node run exits (the slot goes back while
    the Node process lives), and that signal has to go through tools/safe_kill.py like every other one. A
    pid is only accepted when its own command line says what it is, so a wrong number is refused, not killed.
    """
    argv = _cmdline(pid)
    if not argv or "acquire" not in argv or not any(os.path.basename(a) == "heavy.py" for a in argv):
        return False
    return any(argv[i] == "--for" and i + 1 < len(argv) and argv[i + 1] == str(owner) for i in range(len(argv)))


_SAFE_KILL = None


def _safe_kill():
    """tools/safe_kill.py, loaded by path: this module is itself loaded by path from tools/heavy_env/sitecustomize.py,
    where `tools/` is not on sys.path — a plain import would turn the Python gate off (`gate unavailable`)."""
    global _SAFE_KILL
    if _SAFE_KILL is None:
        import importlib.util
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "safe_kill.py")
        spec = importlib.util.spec_from_file_location("producer_heavy_safe_kill", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _SAFE_KILL = module
    return _SAFE_KILL


def release_keeper(keeper: int, owner: int) -> int:
    """`release --keeper PID --for PID`: stop that keeper through safe_kill; SIGTERM frees the flock at once."""
    if not is_keeper(keeper, owner):
        _say(f"heavy: {keeper} is not the keeper of {owner}; nothing sent")
        return 1
    try:
        _safe_kill().kill(keeper, signal.SIGTERM)
    except ProcessLookupError:
        pass                               # already gone: the slot is free
    return 0


_OFFLOAD = None








# ------------------------------------------------------------------ CLI
def status_lines(directory: str | None = None) -> list[str]:
    now = time.time()
    held = holders(directory)
    count = slot_count(directory)
    note = (f"; {len(held)} places still held after the override's end, the count is {count} now"
            if len(held) > count else "")
    line = waiting(directory)
    first = sum(1 for t in line if os.path.basename(t).startswith(PRIORITY_MARK))
    lines = [f"heavy slots: {len(held)}/{max(count, len(held))} busy, {len(line)} waiting"
             f"{' (%d first in line)' % first if first else ''} ({slot_dir(directory)}){note}"]
    for h in held:
        lines.append(f"  slot {h['slot']}: pid {h.get('pid', '?')} {int(now - float(h.get('since') or now))} s "
                     f"{h.get('what', '')} {h.get('handle', '')}".rstrip())
        if _stat_fields(int(h.get("pid") or 0))[:1] in ([], ["Z"]):
            lines.append(f"    wrapper gone (pid {h.get('pid', '?')}): its command"
                         f"{' (pid %s)' % h['child'] if h.get('child') else ''} or a process it started still runs")
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="who holds a slot, how many wait")
    p = sub.add_parser("run", help="run a command inside one heavy slot (waits in line)")
    p.add_argument("argv", nargs=argparse.REMAINDER)
    p = sub.add_parser("acquire", help=argparse.SUPPRESS)
    p.add_argument("--for", dest="owner", type=int, required=True)
    p.add_argument("--reply-fd", type=int, choices=(1, 3), default=1)
    p = sub.add_parser("release", help=argparse.SUPPRESS)
    p.add_argument("--keeper", type=int, required=True)
    p.add_argument("--for", dest="owner", type=int, required=True)
    args = parser.parse_args(argv)
    if args.command == "status":
        print("\n".join(status_lines()))
        return 0
    if args.command == "acquire":
        return acquire_for(args.owner, json.loads(sys.stdin.read() or "{}"), args.reply_fd)
    if args.command == "release":
        return release_keeper(args.keeper, args.owner)
    command = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
    if not command:
        parser.error("run needs a command after --")
    try:
        with slot(os.path.basename(command[0])) as held:
            return held.call(command)
    except Gone as exc:
        _say(f"heavy: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
