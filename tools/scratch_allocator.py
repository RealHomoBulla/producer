"""Shared admission and cleanup rules for project worker checkouts."""
from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import safe_kill

SUITE = Path.home().resolve() / ".cache/producer-suite"
LIMIT = 240 * 2**30  # Includes legacy scratch during migration.
FREE_FLOOR = 120 * 10**9
ALLOCATION_ROOT = Path(".runtime/allocator")
WORKTREE_LOCK = "project scratch allocator"
LOCK_WAIT_SECONDS = 600  # the bounded wait in line: for a lock, and for room held by allocations in progress
LINE_POLL_SECONDS = 2
RESERVATIONS = "reservations"  # under the suite: one file per allocation that is still being written
ENDED = "reservations-ended"  # finished ones, for a measurement that began before they ended
ENDED_KEEP_SECONDS = 3600
DU_TIMEOUT = 45
DU_PATIENT_TIMEOUT = 300  # one more try before a refusal, when no full measure is recent enough to stand in
DU_CACHE = "du-measures.json"  # under the suite: the last full du of each measured path, and what was reserved since
DU_CACHE_MAX_AGE = 3600  # builds write into a copy without a reservation, so an old measure is not an answer
PASS_BUSY = "another owner pass holds the lock"  # disk_guard.owner_pass's answer while another reap runs
MARKER = ".runtime/worker-allocation.json"
SCRATCH_DIRS = ("clean", "tmp", "wt", "worktrees")
TEMP_ROOTS = (Path("/tmp"), Path("/var/tmp"), Path.home().resolve() / ".cache/opencode/tmp")
EXTERNAL_ROOTS = tuple(map(Path, ("/mnt", "/var/mnt", "/media", "/run/media")))


class Refused(Exception):
    pass


def free_floor(project: Path) -> int:
    r"""The free space a copy must leave, in bytes: the Guardian's ``disk_stop_launch_below_gb``.

    A project with no ``producer.toml`` (a fixture, a copy of a copy), an unreadable one (``strict``: the Guardian
    keeps its last good configuration, and this has none), or one that switches the gate off (0) keep
    ``FREE_FLOOR`` instead of ``DiskConfig``'s 40 GB — a quiet 40 must not come out of a file that did not parse.
    ``FREE_FLOOR`` is also the value the tests patch."""
    if (project / "producer.toml").is_file():
        try:
            from disk_guard import DiskConfig  # noqa: F401  (the module owns the key and its default)
            from guardian import load_config

            gb = load_config(project, strict=True).disk.stop_launch_below_gb
        except (ImportError, OSError, ValueError, AttributeError, TypeError):
            return FREE_FLOOR
        if gb and gb > 0:
            return int(gb * 10**9)
    return FREE_FLOOR


def inside(path: Path, root: Path) -> bool:
    return path != root and root in path.parents


def canonical_source(source: str) -> Path:
    source_path = Path(source).resolve()
    try:
        recorded = Path(json.loads((source_path / ".clean_copy.json").read_text())["main"]).resolve()
        if (recorded / ".git").exists():
            source = str(recorded)
    except (OSError, ValueError, TypeError, KeyError):
        pass
    result = subprocess.run(
        ["git", "-C", source, "rev-parse", "--path-format=absolute", "--git-common-dir"],
        text=True, capture_output=True, env=git_env(), timeout=20,
    )
    return Path(result.stdout.strip()).resolve().parent if result.returncode == 0 else Path(source).resolve()


def project_tree(path: Path) -> bool:
    """Recognize Git checkouts and exports even if extraction is still in progress."""
    return not path.is_symlink() and path.is_dir() and (
        (path / MARKER).is_file()
        or (path / ".clean_copy.json").is_file()
        or os.path.lexists(path / ".git")
        or project_export(path)
    )


def project_export(path: Path) -> bool:
    return ((path / "producer.toml").is_file() and (path / "tools/clean_copy.py").is_file()
           )


def contains_tree(path: Path) -> bool:
    if path.is_symlink() or not path.is_dir():
        return False

    def unreadable(error):
        raise error

    try:
        for folder, _dirs, _files in os.walk(path, onerror=unreadable, followlinks=False):
            if own_tree(Path(folder)):
                return True
    except OSError:
        return True  # A partially inspected tree cannot be passed to a destructive sweep.
    return False


def own_tree(path: Path) -> bool:
    if path.is_symlink() or not path.is_dir():
        return False
    if (path / MARKER).is_file() or (path / ".clean_copy.json").is_file() or project_export(path):
        return True
    gitdir = path / ".git"
    try:
        identity = gitdir.read_text() if gitdir.is_file() else (gitdir / "config").read_text()
    except (OSError, UnicodeError):
        return False
    name = Path(__file__).resolve().parents[1].name  # this project's own folder name
    return bool(re.search(re.escape(name) + r"(?:[./\s]|$)", identity, re.IGNORECASE))


def temp_trees(roots: tuple[Path, ...], depth: int = 1) -> set[Path]:
    found = set()
    for root in roots:
        try:
            for path in root.iterdir():
                try:
                    if project_tree(path):
                        found.add(path.resolve())
                    elif depth > 1 and not path.is_symlink() and path.is_dir() and path.stat().st_uid == os.getuid():
                        found.update(temp_trees((path,), depth - 1))
                except FileNotFoundError:
                    continue
        except (FileNotFoundError, PermissionError):
            continue
    return found


def registered(project: Path) -> set[Path]:
    if not os.path.lexists(project / ".git"):
        return set()  # a project without Git has no registered worktrees; asking would answer for a parent folder
    try:
        result = subprocess.run(["git", "-C", str(project), "worktree", "list", "--porcelain", "-z"],
                                text=True, capture_output=True, env=git_env(), timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refused(f"cannot read registered worktrees: {exc}") from exc
    if result.returncode:
        raise Refused("cannot read registered worktrees")
    return {Path(row.removeprefix("worktree ")).resolve() for row in result.stdout.split("\0")
            if row.startswith("worktree ")} - {project.resolve()}


def git_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def _measure_path(path: Path, timeout: int) -> tuple[int | None, str]:
    """(bytes, error). None = du did not finish: that is no measure at all, never a small one."""
    env = dict(os.environ, LC_ALL="C")
    try:
        result = subprocess.run(["du", "-sx", "-B1", "--", path], env=env,
                                text=True, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"du timed out after {timeout} s"
    except OSError as exc:
        raise Refused(f"cannot run du: {exc}") from exc
    count, _, _ = result.stdout.partition("\t")
    errors = [line for line in result.stderr.splitlines() if "No such file or directory" not in line]
    if count.isdecimal():
        return int(count), errors[0][:240] if errors else ""
    if errors:
        return 0, errors[0][:240]  # opaque: it gets the provision
    return (None, "du gave no result") if path.exists() else (0, "")


def _measures(suite: Path) -> dict[str, dict]:
    """The recorded full measures, by path. A damaged book or row is simply no record."""
    try:
        book = json.loads((suite / DU_CACHE).read_text(encoding="utf-8"))
        return {key: row for key, row in book.items()
                if type(row["bytes"]) is int and type(row["at"]) is int and isinstance(row["error"], str)
                and all(type(at) is int and type(size) is int for at, size in row["added"])}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}


@contextmanager
def _measure_book(suite: Path):
    """Read, change and replace the book under its own short lock. A record that cannot be written is only lost:
    the next timed-out du then finds none and fails closed."""
    suite.mkdir(parents=True, exist_ok=True)
    fd = os.open(suite / (DU_CACHE + ".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        book = _measures(suite)
        yield book
        staged = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=suite, delete=False) as file:
                staged = Path(file.name)
                json.dump({key: row for key, row in book.items() if os.path.lexists(key)}, file)
            os.replace(staged, suite / DU_CACHE)
        except OSError:
            if staged is not None:
                staged.unlink(missing_ok=True)


def _charged(path: Path, suite: Path | None, fresh_since: int | None = None,
             book: dict | None = None) -> tuple[int, str, tuple[int, int] | None, int]:
    r"""(bytes, error, (du began, bytes) when this was a full du worth recording, when the charged measure began).

    A du that does not finish is answered by the last full measure of the same path plus what was reserved in it
    since; with none recent enough, by one patient du; with neither, the budget is unknown and nothing is admitted."""
    if fresh_since is not None and book is not None:
        row = book.get(str(path))
        if row and row["at"] >= fresh_since:
            return row["bytes"], row["error"], None, row["at"]
    began = time.time_ns()
    size, error = _measure_path(path, DU_TIMEOUT)
    if size is None:
        row = _measures(suite).get(str(path)) if suite else None
        if row and began - row["at"] <= DU_CACHE_MAX_AGE * 10**9:
            total = row["bytes"] + sum(size for _, size in row["added"])
            print(f"worker scratch: {error} on {path}; charging its last full measure and what was reserved since,"
                  f" {total / 2**30:.2f} GiB ({(began - row['at']) / 60e9:.0f} min old)", file=sys.stderr, flush=True)
            return total, row["error"], None, began  # its "added" already holds what was reserved since
        began = time.time_ns()
        size, error = _measure_path(path, DU_PATIENT_TIMEOUT)
        if size is None:
            raise Refused(f"worker scratch: the budget is unknown, refusing: du of {path} did not finish in"
                          f" {DU_TIMEOUT} s, then {error}, and no full measure of it from the last"
                          f" {DU_CACHE_MAX_AGE // 60} min is on record; retry when the machine is less busy")
    return size, error, (began, size), began


_LINE = threading.local()


def measure(paths: set[Path], suite: Path | None = None) -> tuple[int, dict[Path, str]]:
    """Charge allocated blocks. An opaque path gets an explicit provision and the free-space floor still applies.
    A du that does not finish never lowers the figure (``_charged``); ``suite`` holds the record of full measures.
    Inside ``reserve``, a recorded full du that began after the caller joined the line is reused (``_LINE``)."""
    fresh_since, _LINE.joined = getattr(_LINE, "joined", None), None
    selected = sorted(p for p in paths if not any(parent in paths for parent in p.parents))
    if not selected:
        return 0, {}
    unknown = {}
    total = 0
    full: dict[str, tuple[int, int, str]] = {}
    book = _measures(suite) if suite and fresh_since is not None else None
    began_at: list[int] = []

    seen: dict[str, int] = {}

    def one(path):
        size, error, record, began = _charged(path, suite, fresh_since, book)
        began_at.append(began)
        if record:
            full[str(path)] = (*record, error)
        if not error and (record or (book is not None and book.get(str(path), {}).get("at", -1) >= fresh_since)):
            seen[str(path)] = size
        return size, error

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for path, (size, error) in zip(selected, pool.map(one, selected)):
                if error:
                    unknown[path] = error
                    size += max(5 * 2**30, owner(path).get("reservedBytes", 0))
                total += size
    finally:  # what did finish is kept even when another path refuses the whole measurement
        if suite and full:
            with _measure_book(suite) as book:
                for key, (began, size, error) in full.items():
                    added = [[at, more] for at, more in book.get(key, {}).get("added", []) if at >= began]
                    book[key] = {"at": began, "bytes": size, "error": error, "added": added}
    if fresh_since is not None:
        _LINE.began, _LINE.seen = min(began_at), seen
    return total, unknown


def used_bytes(paths: set[Path], suite: Path | None = None) -> int:
    return measure(paths, suite)[0]


def _started(pid: int) -> str:
    """The kernel's start tick of a process, "" once it is gone: a reused pid is another process."""
    try:
        return Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()[19].decode()
    except (OSError, IndexError):
        return ""


def _born(pid: int) -> float:
    """The wall-clock moment a process started, 0.0 once it is gone or the clock is unreadable: a record written
    before the allocator kept a start tick has only its own time, and a process born after that cannot own it."""
    try:
        ticks = int(Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()[19])
        boot = next(int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines()
                    if line.startswith("btime "))
        return boot + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, IndexError, ValueError, StopIteration):
        return 0.0


class Allocator:
    def __init__(self, project: Path, suite: Path = SUITE, temp_roots: tuple[Path, ...] = TEMP_ROOTS,
                 limit: int = LIMIT):
        self.project = project.resolve()
        self.suite = suite.absolute()
        self.temp_roots = temp_roots
        self.managed = self.suite / ALLOCATION_ROOT
        self.roots = tuple(self.suite / name for name in SCRATCH_DIRS) + (self.managed,) + temp_roots
        self.limit = limit

    def permits(self, path: Path) -> bool:
        try:
            real = path.resolve()
            # The spelling may differ from the real path only by symlinked ancestors (this machine: /home is a link
            # to /var/home). The leaf itself must not be a link: that would be another tree.
            spelled = path.parent.resolve() / path.name
            return path.is_absolute() and real == spelled and ".config" not in real.parts and not any(
                real == root or inside(real, root) for root in EXTERNAL_ROOTS
            ) and any(
                root.resolve() == root.absolute() and inside(real, root)
                and len(real.relative_to(root).parts) <= 2
                and not any(project_tree(parent) for parent in real.parents if inside(parent, root))
                for root in self.roots
            ) and not inside(real, self.project)
        except (OSError, RuntimeError):
            return False

    def paths(self) -> set[Path]:
        roots = {p.resolve() for p in self.roots[:len(SCRATCH_DIRS)] if p.is_dir() and not p.is_symlink()
                 } | self._copies()
        local = {p for p in registered(self.project)
                 if p.is_dir() and (self.permits(p) or inside(p, self.project) or inside(p, Path.home().resolve()))}
        return roots | temp_trees(self.temp_roots, depth=2) | local

    def _copies(self) -> set[Path]:
        """Each entry of the managed folder by itself: one du per copy is short, and each has its own last full
        measure. One du of the whole folder was the one that ran into the timeout."""
        if self.managed.is_symlink() or not self.managed.is_dir():
            return set()
        try:
            return {self.managed.resolve() / name for name in os.listdir(self.managed)}
        except OSError as exc:
            raise Refused(f"cannot list {self.managed}: {exc}") from exc

    def usage(self) -> int:
        held = sum(row["size"] for row in self.pending())
        return held + used_bytes(self.paths(), self.suite)

    def _live(self) -> dict[str, dict]:
        r"""Allocations admitted and not finished, by file name."""
        rows = {}
        proc_ready = bool(_started(os.getpid()))
        for file in list((self.suite / RESERVATIONS).glob("*.json")):
            try:
                row = json.loads(file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                if proc_ready:
                    file.unlink(missing_ok=True)
                continue
            try:
                well_formed = (type(row["pid"]) is int and row["pid"] > 0 and type(row["size"]) is int
                               and isinstance(row["path"], str))
                live = well_formed and (not proc_ready or row["started"] == _started(row["pid"]) != "")
            except (TypeError, KeyError):
                well_formed = live = False
            if live:
                rows[file.name] = row
            elif well_formed and proc_ready:
                file.unlink(missing_ok=True)
        return rows

    def _ended(self, since: int) -> dict[str, dict]:
        """Allocations that finished at or after ``since`` (time_ns), by file name."""
        rows = {}
        for file in (self.suite / ENDED).glob("*.json"):
            try:
                if file.stat().st_mtime_ns >= since:
                    row = json.loads(file.read_text(encoding="utf-8"))
                    if type(row["size"]) is int:
                        rows[file.name] = row
            except (OSError, ValueError, TypeError, KeyError):
                continue
        return rows

    def _end(self, reservation: Path) -> None:
        """Move a finished reservation to the ended rows in one step: a reader sees it in one folder or both."""
        folder = self.suite / ENDED
        try:
            folder.mkdir(exist_ok=True)
            now = time.time_ns()
            os.utime(reservation, ns=(now, now))
            os.replace(reservation, folder / reservation.name)
            for old in folder.glob("*.json"):
                if old.stat().st_mtime_ns < now - ENDED_KEEP_SECONDS * 10**9:
                    old.unlink(missing_ok=True)
        except OSError:
            pass  # the sweep races with other allocations; the row itself must still go
        finally:
            reservation.unlink(missing_ok=True)

    def pending(self) -> list[dict]:
        return list(self._live().values())

    def writing(self, path: Path, *, own: bool = False) -> dict:
        r"""The pending allocation of ``path``, of a folder below it, or of a folder above it, or {}."""
        real = path.resolve()
        return next((row for row in self.pending()
                     if (Path(row["path"]) == real or inside(Path(row["path"]), real)
                         or inside(real, Path(row["path"])))
                     and (own or not (row.get("release") and row["pid"] == os.getpid()))), {})

    @contextmanager
    def claimed(self, path: Path):
        """Hold ``path`` for its release, so that the backup can run outside the allocation lock: no allocation
        writes it meanwhile and no other removal takes it. A row of size 0, so it takes no room."""
        with self.locked():
            if self.writing(path, own=True):
                raise Refused(f"{path}: an allocation is writing it")
            claim = self._record(path, 0, release=True)
        try:
            yield
        finally:
            self._end(claim)

    @contextmanager
    def removing(self, path: Path):
        with self.locked():
            if other := self.writing(path):
                what = "it is being released" if other.get("release") else "an allocation is writing it"
                raise Refused(f"{path}: {what} (pid {other['pid']})")
            claim = None if self.writing(path, own=True) else self._record(path, 0, release=True)
        try:
            yield
        finally:
            if claim is not None:
                self._end(claim)

    def _record(self, path: Path, size: int, *, release: bool = False, deadline: float | None = None) -> Path:
        folder = self.suite / RESERVATIONS
        folder.mkdir(exist_ok=True)
        row = {"path": str(path.resolve()), "size": size, "pid": os.getpid(), "started": _started(os.getpid()),
               "time": time.time()}
        if release:
            row["release"] = True
        else:
            if not path.exists():
                row["new"] = True  # nothing in it is older than this allocation (``_to_write``)
            if (self.suite / DU_CACHE).is_file():
                # A du that times out later is answered from the record: what is written now has to be in it.
                real = path.resolve()
                with _measure_book(self.suite) as book:
                    for key, entry in book.items():
                        if Path(key) == real or inside(real, Path(key)):
                            entry["added"].append([time.time_ns(), size])
        if deadline is not None and time.monotonic() >= deadline:
            raise Refused(f"worker scratch: {LOCK_WAIT_SECONDS:g} s in line have passed, nothing was booked;"
                          f" retry the allocation")
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False) as file:
            json.dump(row, file)
        ready = Path(file.name + ".json")
        os.replace(file.name, ready)
        return ready

    def inventory(self) -> set[Path]:
        scratch = tuple(root for root in self.roots if root.is_dir())
        return registered(self.project) | temp_trees(scratch, depth=2)

    @contextmanager
    def locked(self, name: str = "allocation.lock", deadline: float | None = None):
        self.suite.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.suite / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "rb") as lock:
            if deadline is None:
                deadline = time.monotonic() + LOCK_WAIT_SECONDS
            what = {"allocation.lock": "allocation lock", "measure.lock": "measurement line"}.get(name, "release line")
            announced = False
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if not announced:
                        print(f"worker scratch: waiting for the {what}", file=sys.stderr, flush=True)
                        announced = True
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise Refused(f"worker scratch: {what} is still busy after {LOCK_WAIT_SECONDS:g} s in line;"
                                      f" retry after the current allocation")
                    time.sleep(min(0.25, remaining))
            yield

    def new_path(self, path: Path) -> bool:
        return self.permits(path) and inside(path, self.managed)

    def _reap(self) -> dict:
        from disk_guard import DiskConfig, owner_pass
        from guardian import load_config

        cfg = load_config(self.project).disk if (self.project / "producer.toml").is_file() else DiskConfig()
        if not cfg.owner_pass:
            return {"rows": [], "skipped": "Guardian owner pass disabled"}
        return owner_pass(self.suite, self.project, self.project / ".runtime", cfg, apply=True, force_scope=self)

    @staticmethod
    def _to_write(name: str, row: dict, before: dict[str, dict], seen: dict[str, int]) -> int:
        r"""A copy in progress that du measured is already in ``used``, and free space has already dropped by it:
        charging its whole reservation again counted those bytes twice and refused a make that fit. So a row that
        was live before du, still live, and whose folder did not exist when it was reserved (``new``: every byte
        in it is this allocation's writing) is charged only what du did not see of it. Every other row keeps its
        whole size: one that ended since du began (finished meanwhile), one that started during du, a refresh of
        an existing tree (du saw the old tree), and any path du did not measure in full."""
        if row.get("new") is not True or name not in before or row.get("release"):
            return row["size"]
        return row["size"] - min(seen.get(row["path"], 0), row["size"])

    def _wait_for_an_end(self, deadline: float) -> None:
        """Sleep until a reservation *ends*: the reserved total drops (or none is left, one poll, or the deadline).

        A row that merely starts wakes nothing: it frees no room, so waking on it only buys another ``du``. It is
        not a strict first-come queue either: the waiter that wakes first and finds the room takes it, so a make
        can be overtaken by one that started later. Both are stated limits, not promises; neither can give a wrong
        answer, only a later one.
        """
        before = sum(row["size"] for row in self._live().values())
        while True:
            time.sleep(LINE_POLL_SECONDS)
            now = sum(row["size"] for row in self._live().values())
            if not before or now < before or time.monotonic() >= deadline:
                return
            before = now

    @contextmanager
    def reserve(self, path: Path, size: int, *, floor: int = 0):
        if not _started(os.getpid()):
            raise Refused("worker scratch: cannot read /proc for this process; refusing to allocate blind, because a "
                          "reservation could not be told live from dead")
        if not self.permits(path):
            raise Refused(f"{path}: choose a destination under {self.managed}")
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        reap = None
        announced = False
        while True:
            _LINE.joined, _LINE.began = time.time_ns(), None
            with self.locked("measure.lock", deadline):
                # Read before du: one that finishes in between is then counted twice, never missed.
                before, since = self._live(), time.time_ns()
                _LINE.seen = {}  # a measure that records nothing (a wrapped one) leaves every row its whole size
                used, unknown = measure(self.paths(), self.suite)
                seen, _LINE.seen = getattr(_LINE, "seen", {}), {}
            with self.locked(deadline=deadline):
                # A reused du began before ``since``: what ended after it began may be missing from it, so it is
                # read from the ended rows (counted twice, never missed), as for a du of its own.
                since, _LINE.joined = min(since, getattr(_LINE, "began", None) or since), None
                if not self.permits(path):
                    raise Refused(f"{path}: destination changed during allocation")
                parent = next(p for p in path.parents if p.exists())
                if other := self.writing(path, own=True):
                    what = "it is being released" if other.get("release") else "another allocation is writing it"
                    raise Refused(f"{path}: {what} (pid {other['pid']})")
                # What du may not have seen: in progress before it or now, and ended since it began. Live is read
                # first, so a row moving to the ended folder meanwhile is found there.
                rows = {**before, **self._live(), **self._ended(since)}
                held = sum(self._to_write(name, row, before, seen) for name, row in rows.items())
                free = free_bytes(parent)
                over = used + held + size > self.limit
                if not over and free >= held + size + floor:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    if not self.permits(path):
                        raise Refused(f"{path}: destination changed during allocation")
                    reservation = self._record(path, size, deadline=deadline)
                    break
            # No room. Reaping and waiting both happen outside the lock; the next round decides again.
            if reap is None:
                result = self._reap()
                if result.get("skipped") == PASS_BUSY and time.monotonic() < deadline:
                    time.sleep(LINE_POLL_SECONDS)
                    continue
                reap = result
                continue  # whatever it freed, the next round sees it
            # Only the budget can improve while allocations in progress end. The budget can still double count a
            # row (its written share is in `used`, and a row ``_to_write`` cannot discount keeps its whole
            # reservation in `held`), so its end relaxes it; the free
            # floor does not: a row still has to write what it reserved out of free space, and finishing a copy
            # frees nothing, so an end cannot make a short floor longer. A floor that is short now is therefore
            # refused at once instead of burning the bound (6.1 s of a 600 s wait refused nothing new).
            if over and held and used + size <= self.limit and free >= size + floor and time.monotonic() < deadline:
                # Only allocations in progress stand in the way: they end, so wait in line instead of refusing.
                if not announced:
                    print(f"worker scratch: waiting in line, {held / 2**30:.2f} GiB reserved by allocations in"
                          f" progress", file=sys.stderr, flush=True)
                    announced = True
                self._wait_for_an_end(deadline)
                continue
            holders = [f"{row['path']} ({row.get('verdict') or row.get('kept') or 'kept'})"
                       for row in reap["rows"] if not row.get("removed")]
            if held:
                # Name what the worker is waiting for: only these rows can end, and only the budget can clear.
                holders.extend(f"{row['path']} ({row['size'] / 2**30:.2f} GiB reserved, still being written)"
                               for row in self._live().values())
            holders.extend(f"{p} ({why})" for p, why in unknown.items())
            known = {row["path"] for row in reap["rows"]}
            holders.extend(f"{p} (no proven settlement)" for p in sorted(self.inventory()) if str(p) not in known)
            if reap.get("skipped"):
                holders.append(reap["skipped"])
            reason = (f"exceeds {self.limit / 2**30:g} GiB" if over
                      else f"would leave less than {floor / 10**9:g} GB free")
            raise Refused(f"worker scratch: {used / 2**30:.2f} GiB used + {held / 2**30:.2f} GiB reserved by"
                          f" allocations in progress + {size / 2**30:.2f} GiB requested {reason};"
                          f" holders: {'; '.join(holders) or 'none found'}")
        # The lock covered the decision. The copy is written outside it, counted and held by its reservation.
        try:
            yield
        finally:
            self._end(reservation)


def free_bytes(path: Path) -> int:
    fs = os.statvfs(path)
    return fs.f_bavail * fs.f_frsize


def identity(path: Path) -> tuple[int, int]:
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode):
        raise Refused(f"{path}: expected a real directory")
    return st.st_dev, st.st_ino


def filesystem_id(path: Path) -> int:
    """``statvfs`` f_fsid of the filesystem at ``path``; 0 = none. It comes from the disk (btrfs: volume UUID and
    subvolume id; ext4: UUID), so a boot keeps it."""
    try:
        return os.statvfs(path).f_fsid
    except OSError:
        return 0


def same_place(record: dict, path: str | Path, dev: int, ino: int, *, born: bool = False) -> bool:
    r"""Whether a stored record names the directory at ``path``, now (``dev``, ``ino``)."""
    if record.get("ino") is None or record["ino"] != ino:
        return False
    if record.get("fsid"):
        return record["fsid"] == filesystem_id(path)
    return born or record.get("dev") == dev


def mark(path: Path, *, task: str, handle: str, revision: str, size: int, kind: str,
         pid: int | None = None, incarnation: str = "", tab: str = "") -> None:
    dev, ino = identity(path)
    marker = path / MARKER
    if marker.parent.is_symlink():
        raise Refused(f"{marker.parent}: refusing a symlink")
    marker.parent.mkdir(exist_ok=True)
    pid = os.getppid() if pid is None else pid
    if pid and _reaper(pid):
        pid = 0  # a detached caller: no living owner process; only the task's settlement releases the copy
    record = {"task": task, "pid": pid, "time": time.time(),
              "handle": handle, "rev": revision, "dev": dev, "ino": ino, "fsid": filesystem_id(path),
              "reservedBytes": size, "kind": kind}
    if pid:
        record["started"] = _started(pid)
    if incarnation:
        record["incarnation"] = incarnation
    if tab:
        record["tab"] = tab
    with marker.open("x", encoding="utf-8") as file:
        json.dump(record, file)



def owner(path: Path) -> dict:
    try:
        marker = path / MARKER
        if marker.is_symlink() or marker.parent.is_symlink():
            return {}
        row = json.loads(marker.read_text(encoding="utf-8"))
        if same_place(row, path, *identity(path)) and type(row["pid"]) is int and row["pid"] >= 0 \
                and isinstance(row["time"], (int, float)) and isinstance(row["task"], str):
            return row
    except (OSError, ValueError, TypeError, KeyError, Refused):
        pass
    return {}


def record_size(path: Path, size: int) -> None:
    record = owner(path)
    if not record:
        raise Refused(f"{path}: allocation record is unavailable")
    marker = path / MARKER
    staged = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=marker.parent, delete=False) as file:
            staged = Path(file.name)
            json.dump({**record, "allocatedBytes": size}, file)
        staged.replace(marker)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def _reaper(pid: int) -> bool:
    if pid == 1:
        return True
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip() == "systemd"
    except OSError:
        return False


REUSE_TOLERANCE_SECONDS = 60  # a pid cannot come back this soon; a clock skew must not read as a reuse


def owner_alive(pid: int, started: str = "", recorded: float = 0.0) -> bool:
    r"""``started`` is the start tick mark() recorded: a pid that now belongs to another process is not the owner."""
    if _reaper(pid):
        return False
    if started:
        if _started(pid) != started:
            return False
    elif recorded:
        born = _born(pid)
        if born and born > recorded + REUSE_TOLERANCE_SECONDS:
            return False
    try:
        safe_kill.kill(pid, 0)  # sends nothing; a record's pid is always > 0
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def mounted_below(path: Path) -> bool:
    try:
        rows = Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError:
        return True
    for row in rows:
        if len(row.split()) < 6:
            return True
        mount = Path(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), row.split()[4]))
        if mount == path or inside(mount, path):
            return True
    return False


def linked_worktree(path: Path, project: Path) -> bool:
    """A linked worktree registered in ``project``: its ``.git`` file and Git's admin entry name each other."""
    pointer = path / ".git"
    try:
        if pointer.is_symlink() or not pointer.is_file():
            return False
        text = pointer.read_text(encoding="utf-8").strip()
        if not text.startswith("gitdir:"):
            return False
        admin = (path / text.removeprefix("gitdir:").strip()).resolve()
        back = admin / (admin / "gitdir").read_text(encoding="utf-8").strip()
        common = subprocess.run(["git", "-C", str(project), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                text=True, capture_output=True, env=git_env(), timeout=20)
        return (common.returncode == 0 and admin.parent == Path(common.stdout.strip()).resolve() / "worktrees"
                and back.resolve() == pointer.resolve())
    except (OSError, UnicodeError, RuntimeError, subprocess.SubprocessError):
        return False


def lane_place(path: Path, project: Path, lane_root: Path) -> bool:
    """A direct child of the Orca lane folder that is a worktree of ``project``: the one place on another drive where
    a tree may be removed."""
    try:
        real = path.resolve()
        return (real == path.absolute() and ".config" not in real.parts and real.parent == lane_root.resolve()
                and linked_worktree(real, project))
    except (OSError, RuntimeError):
        return False


def aged_place(allocator: Allocator, path: Path, lane_root: Path | None = None) -> bool:
    """Where an age rule (settled copy, stray, Orca lane) may remove a tree that carries no allocation record.

    With ``lane_root``: Orca lanes only. Without: a worktree of the project on the system drive, or a clean copy in
    ``clean/`` that has no Git data."""
    try:
        real = path.resolve()
        project, suite = allocator.project, allocator.suite.resolve()
        if (real != path.absolute() or ".config" in real.parts or real == suite / "serve"
                or inside(real, suite / "serve") or real == project or inside(project, real)):
            return False
        if lane_root is not None:
            return lane_place(real, project, lane_root)
        if any(real == root or inside(real, root) for root in EXTERNAL_ROOTS):
            return False
        if inside(real, project) and real.relative_to(project).parts[0] not in (".runtime", ".cache"):
            return False
        if os.path.lexists(real / ".git"):
            return linked_worktree(real, project)
        return real.parent == suite / "clean" and (real / ".clean_copy.json").is_file()
    except (OSError, RuntimeError):
        return False


def aged_hold(allocator: Allocator, path: Path, *, proc: str = "/proc", lane_root: Path | None = None) -> str:
    """The removal hold for an age rule: the allocator's metadata, mount and strict process checks; the rule itself
    (clean, pushed, idle, unnamed) stands in for task settlement, so a tree with an allocation record stays."""
    if allocator.writing(path):
        return "an allocation is writing it"
    if (path / ".git").is_symlink() or (path / ".git").is_dir():
        return "checkout has its own or symlinked Git metadata"
    if not aged_place(allocator, path, lane_root) or mounted_below(path):
        return "outside the age-rule places or contains a mount"
    try:
        os.listdir(proc)
    except OSError:
        return "process table unreadable"
    from disk_guard import busy_paths

    if busy_paths([path], proc, strict=True):
        return "open file, working directory or unverifiable process"
    if os.path.lexists(path / MARKER):
        return "allocation record: only its owning task releases it"
    return ""


def removal_hold(allocator: Allocator, path: Path, settled: set[str], *, proc: str = "/proc",
                 legacy: dict | None = None, release_pid: int | None = None,
                 ignore_argv: set[int] = frozenset(), lane_root: Path | None = None) -> str:
    if allocator.writing(path):
        return "an allocation is writing it"
    lane = lane_root is not None and lane_place(path, allocator.project, lane_root)
    if not (allocator.permits(path) or lane) or mounted_below(path):
        return "outside allocator roots or contains a mount"
    if (path / ".git").is_symlink() or (path / ".git").is_dir():
        return "checkout has its own or symlinked Git metadata"
    from disk_guard import busy_paths, record_matches

    def current():
        if legacy is not None and not os.path.lexists(path / MARKER) and record_matches(legacy, path):
            return legacy
        return owner(path)

    record = current()
    if not record:
        return "unmarked worker tree"
    if record.get("pid") and record["pid"] != release_pid and owner_alive(
            record["pid"], str(record.get("started") or ""),
            record["time"] if type(record.get("time")) in (int, float) else 0.0):
        return f"owner pid {record['pid']} is alive"
    if not record.get("task") or record["task"] not in settled:
        return "task settlement is unproven"
    try:
        os.listdir(proc)
    except OSError:
        return "process table unreadable"
    if busy_paths([path], proc, strict=True, ignore_argv=ignore_argv):
        return "open file, working directory or unverifiable process"
    if current() != record:
        return "allocation changed during inspection"
    return ""


def unmarked_exports(tmp: Path = Path("/tmp"), proc: Path = Path("/proc")) -> list[tuple[Path, str]]:
    """Find HR exports and attribute them to the live terminal holding or writing them."""
    paths = {path for path in temp_trees((tmp,), depth=2) if project_export(path) and not owner(path)}
    users = {}
    if not paths:
        return []
    for process in proc.iterdir():
        if not process.name.isdecimal():
            continue
        try:
            argv = (process / "cmdline").read_bytes().split(b"\0")
            targets = [os.fsdecode(arg) for arg in argv if arg.startswith(b"/")]
            targets.append(os.readlink(process / "cwd"))
            try:
                for fd in (process / "fd").iterdir():
                    try:
                        targets.append(os.readlink(fd))
                    except OSError:
                        continue
            except OSError:
                pass
            matches = {path for path in paths if any(t == str(path) or t.startswith(str(path) + "/")
                                                     for t in targets)}
            if not matches:
                continue
            env = (process / "environ").read_bytes().split(b"\0")
        except OSError:
            continue
        handle = next((os.fsdecode(s.split(b"=", 1)[1]) for s in env if s.startswith(b"ORCA_TERMINAL_HANDLE=")), "")
        if re.fullmatch(r"term_[0-9a-f-]+", handle):
            for path in matches:
                users.setdefault(path, set()).add(handle)
    return [(path, handle) for path in sorted(paths) for handle in sorted(users.get(path, {""}))]
