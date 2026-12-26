#!/usr/bin/env python3
r"""python3 tools/disk_guard.py --dry-run     # list what would go, remove nothing (default: no flag = dry-run too)
python3 tools/disk_guard.py --apply       # prune now if free space is below the prune threshold

The Guardian calls ``guard_tick`` every tick (tools/guardian.py). Thresholds live in producer.toml ``[guardian]``:
``disk_prune_below_gb``, ``disk_prune_target_gb``, ``disk_stop_launch_below_gb``, ``disk_warn_below_gb``.

Three age rules remove trees that carry no allocation record (settled copies below, strays, Orca lanes). Each goes
through ``backup_and_remove`` with ``aged_hold``: no hidden edit, no repository inside that the backup misses, no
process at all (strict ``/proc`` scan), ignored files saved, a local ref under ``refs/backup/reflog/`` on commits only
the reflog held, and no place outside the system drive except a direct Orca lane. ``AgeClaims`` also holds it while
its newest birth record names a task that is not terminal or a listed terminal, while an agent tab is listed in it,
while the terminal list is unreadable, or while ``live_users`` (the owner pass's rule, below) reports one: a tab open
in it (in the lane pass an idle shell tab does not count), or a live Worker whose queue row or brief names it. A tree
with an allocation record is removed only after its task settles (the owner pass, ``clean_copy.py release``).

python3 tools/disk_guard.py --owner-pass [--handle term_x]           # dry-run of the owner pass only
python3 tools/disk_guard.py --owner-pass --apply [--handle term_x]   # what the drainer starts

python3 tools/disk_guard.py --orca-worktrees            # dry-run: print what would go
python3 tools/disk_guard.py --orca-worktrees --apply    # remove the settled ones"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from scratch_allocator import MARKER as WORKER_ALLOCATION_MARKER
from typing import Callable

CACHE_ROOT = Path("~/.cache/producer-suite").expanduser()
SETTLE_SECONDS = 30 * 60
BUILD_DIRS = ("node_modules", "dist", "build", ".vite", "out", "coverage", ".turbo", "test-results")
INCREMENT_RE = re.compile(r"increment[-_]?(\d+)", re.I)
LOG_NAME = "disk_guard.jsonl"
ORCA_WT_ROOT = str(Path("~/orca/workspaces").expanduser() / Path(__file__).resolve().parent.parent.name)
ORCA_WT_IDLE_SECONDS = 2 * 3600.0          # the owner's rule: nothing younger than 2 h idle is a candidate
ORCA_WT_STATE = "orca_worktrees.json"      # last pass, for `guardian.py status`
ORCA_WT_KIND = "orca-worktree"
ORCA_AGENT_FIELDS = ("agentIdentity",)
TSBUILDINFO_RE = re.compile(r"\.tsbuildinfo$", re.I)   # packages/web/tsconfig.tsbuildinfo alone counts as clean
LANE_SCRIPT_RE = re.compile(r"(?<![a-z])h\d+|(?:^|[/_.-])lane(?:[/_.-]|$)", re.I)
OWNERS_NAME = "worktree_owners.jsonl"
QUEUE_REL = "work/agents/registers/WORKER_QUEUE.jsonl"  # the queue rows (brief / worktree) a launch came from
GUARDIAN_STATE_NAME = "guardian-state.json"          # its "queue": line id -> {task, handle, status}
STATE_NAME = "disk_guard_state.json"
LOCK_NAME = "disk_guard.lock"
BACKUP_ROOT = str(Path("~/.cache/producer-suite/dirt-backup").expanduser())
TERMINAL_STATES = frozenset({"completed", "failed", "cancelled", "canceled"})
DATE_DIR_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
BIRTH_NAME = "disk_guard_birth"          # in the copy's git dir: dies with ``git worktree remove``
COPY_MARKER = ".clean_copy.json"            # what tools/clean_copy.py writes into a copy without git
IGNORED_SKIP = BUILD_DIRS + ("__pycache__",)  # regenerable: never backed up
DELETED_NAME = "deleted.nul"                # in a backup: tracked paths the removed copy no longer had
REPORTS_REL = "work/agents/reports/"        # a slim clean copy leaves most media here out
OLD_TOOL_LINKS = ()
IGNORED_CAP_BYTES = 1 << 30                 # ignored files bigger than this in one copy = keep it + an incident
NEW_BUILD_CAP = 64 << 20                   # new files under a build-named path: backed up below this, else the copy stays
UNREADABLE = "cannot read the copy's changes (an unreadable path or a git read that failed)"
SPECIAL_FILE = "cannot read the copy's changes (a pipe, socket or device no backup can hold)"
NESTED_REPO = "a nested repository in its dirt (its own objects are not in the backup)"
BUILD_OVER_CAP = "build output over the backup cap"
MASS_VANISH_MIN = 3                         # owner terminals tracked before a one-pass mass vanish is a backstop
LOCAL_IDLE_SECONDS = 2 * 3600.0
LOCAL_OWNER_RE = re.compile(r"local_(\d+)")
# What a dead local_<pid> copy may still hold untracked or ignored: dependencies and caches, nothing else.
LOCAL_DISPOSABLE = frozenset({"node_modules", "__pycache__", ".cache", ".vite", ".vite-temp", ".vitest-cache",
                              ".pytest_cache", ".ruff_cache", ".mypy_cache", ".turbo"})
PATCH_CAP_BYTES = 200 << 20                 # a patch bigger than this is never built in memory: the copy stays
ITA_NAME = "intent_to_add.nul"              # in a backup: `git add -N` paths, which no cached diff carries


def _real(path: str | Path) -> str:
    """The one spelling of a path (/home/... and /var/home/... are the same directory on this machine)."""
    return os.path.realpath(os.path.expanduser(str(path)))


def protected_reason(path: Path, project: Path) -> str:
    """Non-empty = never a removal candidate: the main work tree (shared repo / the Producer's tree) by realpath."""
    p, main = _real(path), _real(project)
    if p == main or main.startswith(p.rstrip(os.sep) + os.sep) or p.startswith(main.rstrip(os.sep) + os.sep):
        return "main work tree"
    return ""


@dataclass
class DiskConfig:
    prune_below_gb: float = 90.0
    prune_target_gb: float = 110.0
    stop_launch_below_gb: float = 40.0
    warn_below_gb: float = 25.0
    owner_pass: bool = True
    owner_grace_hours: float = 2.0          # terminal this long without the Producer's cursor = not needed either
    backup_keep_days: float = 14.0          # dirt backups older than this are pruned
    # Resolve alongside CACHE_ROOT when a test redirects the reaper to a temporary tree.
    backup_root: str = field(default_factory=lambda: BACKUP_ROOT)
    lane_warn_below_gb: float = 0.0         # free-space alarm for the drive of the Orca lanes; 0 = off


@dataclass
class Candidate:
    path: Path
    kind: str                 # "worktree" | "clean"
    git: bool
    size: int = 0
    mtime: float = 0.0
    verdict: str = ""         # "" = removable; otherwise the reason it stays
    reason: str = ""          # why it is removable
    owner: dict | None = None


@dataclass
class Plan:
    free_gb: float
    candidates: list[Candidate] = field(default_factory=list)

    @property
    def removable(self) -> list[Candidate]:
        return sorted((c for c in self.candidates if not c.verdict), key=lambda c: c.mtime)

    @property
    def kept(self) -> list[Candidate]:
        return [c for c in self.candidates if c.verdict]


def free_gb(path: Path) -> float:
    probe = Path(path)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    return round(usage.free / 1e9, 1)


def _git(path: Path, *args: str, timeout: float = 60) -> tuple[int, str]:
    try:
        done = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, timeout=timeout,
                              env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
    except (OSError, subprocess.SubprocessError):
        return 1, ""
    return done.returncode, done.stdout


MAIN_BRANCHES = ("main", "master")  # neither is ever deleted, whichever of them this project lives on


def main_branch(repo: Path, where: str = "refs/heads", git: Callable[..., tuple[int, str]] | None = None) -> str:
    """The first of MAIN_BRANCHES under ``where`` (the local heads, or an origin); "" when there is none."""
    code, out = _git_call(git, repo, ["for-each-ref", "--format=%(refname)", *(f"{where}/{name}" for name in MAIN_BRANCHES)])
    there = out.split() if code == 0 else []
    return next((name for name in MAIN_BRANCHES if f"{where}/{name}" in there), "")


def dir_size(path: Path) -> int:
    """Disk use of a tree; symlinks are counted as links, never followed."""
    total = 0
    stack = [str(path)]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        else:
                            total += entry.stat(follow_symlinks=False).st_blocks * 512
                    except OSError:
                        continue
        except OSError:
            continue
    return total


# These user-session services can be non-dumpable. Match the exact argv and
# systemd unit together. A worker launched by a service has its own argv.
_SESSION_SERVICES = {
    "/usr/lib/systemd/systemd": ("/init.scope", "--user"),
    "(sd-pam)": ("/init.scope", None),
    "/usr/bin/kwin_wayland": ("/session.slice/plasma-kwin_wayland.service", None),
    "/usr/libexec/kf6/polkit-kde-authentication-agent-1": ("/background.slice/plasma-polkit-agent.service", None),
    "/usr/bin/ssh-agent": ("/app.slice/ssh-agent.service", None),
}


def _session_service(base: Path, argv: list[str]) -> bool:
    unit, arg = _SESSION_SERVICES.get(argv[0] if argv else "", ("", None))
    if not unit or (arg and argv[1:] != [arg]):
        return False
    uid = os.geteuid()
    group = f"0::/user.slice/user-{uid}.slice/user@{uid}.service{unit}"
    try:
        return group in (base / "cgroup").read_text().splitlines()
    except OSError:
        return False


_STEAM_SCOPE = re.compile(r"/app\.slice/app-steam-app[0-9]+-[0-9]+\.scope")
_GAMESCOPE_ARGV0 = ("gamescope", "/usr/bin/gamescope")


def _steam_gamescope(base: Path, argv: list[str]) -> bool:
    if not argv or argv[0] not in _GAMESCOPE_ARGV0:
        return False
    uid = os.geteuid()
    prefix = f"0::/user.slice/user-{uid}.slice/user@{uid}.service"
    try:
        group = os.fsdecode((base / "cgroup").read_bytes()).removesuffix("\n")
        if not group.startswith(prefix) or not _STEAM_SCOPE.fullmatch(group[len(prefix):]):
            return False
        if (base / "comm").read_bytes() not in (b"gamescope\n", b"gamescope-wl\n"):
            return False
    except OSError:
        return False
    try:
        return os.readlink(base / "exe") == "/usr/bin/gamescope"
    except PermissionError:
        # A non-dumpable compositor can deny exe along with fd and cwd.
        return True
    except OSError:
        return False


_FLATPAK_SCOPE = re.compile(r"/app\.slice/app-flatpak-([A-Za-z0-9_.-]+?)-\d+\.scope$")
FLATPAK_METADATA_ROOTS = (Path("/var/lib/flatpak"), Path.home() / ".local/share/flatpak")
_HOST_FS = re.compile(r"^(host|host-os|host-etc|home|~|/)")


def _sealed_flatpak(base: Path, argv: list[str], roots=None) -> bool:
    if not argv or not argv[0].startswith("/app/"):
        return False
    roots = FLATPAK_METADATA_ROOTS if roots is None else roots
    uid = os.geteuid()
    try:
        lines = (base / "cgroup").read_text().splitlines()
    except OSError:
        return False
    prefix = f"0::/user.slice/user-{uid}.slice/user@{uid}.service"
    match = next((m for line in lines if line.startswith(prefix) and (m := _FLATPAK_SCOPE.search(line))), None)
    if not match:
        return False
    app = match.group(1)
    files = [root / "app" / app / "current" / "active" / "metadata" for root in roots]
    if not any(f.is_file() for f in files):
        return False
    files += [root / "overrides" / name for root in roots for name in ("global", app)]
    for f in files:
        try:
            text = f.read_text(errors="replace")
        except FileNotFoundError:
            continue
        except OSError:
            return False
        for line in text.splitlines():
            if line.strip().startswith("filesystems="):
                for entry in line.split("=", 1)[1].split(";"):
                    entry = entry.strip()
                    if entry and not entry.startswith("!") and _HOST_FS.match(entry):
                        return False
    return True


def release_ancestors(proc: str) -> set[int]:
    """The invoking command may mention the release target without using it."""
    ancestors = set()
    pid = os.getppid()
    while pid > 1 and pid not in ancestors:
        ancestors.add(pid)
        try:
            status = (Path(proc) / str(pid) / "status").read_text()
            pid = int(next(line.split()[1] for line in status.splitlines() if line.startswith("PPid:")))
        except (OSError, ValueError, StopIteration, IndexError):
            break
    return ancestors


def _process_group(base: Path) -> int | None:
    try:
        return int((base / "stat").read_text(errors="replace").rsplit(")", 1)[1].split()[2])
    except (OSError, ValueError, IndexError):
        return None


def _mounts(table: Path) -> list[tuple[str, str, str, str]] | None:
    """(mount id, device, subtree of that filesystem, mount point) rows of a mountinfo file; None when unreadable."""
    def plain(field: str) -> str:
        return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)

    try:
        rows = [line.split(" ") for line in table.read_text(errors="surrogateescape").splitlines()]
        return [(f[0], f[2], plain(f[3]).removesuffix("//deleted"), plain(f[4])) for f in rows]
    except (OSError, IndexError):
        return None


def _within(path: str, tree: str) -> bool:
    return path == tree or path.startswith(tree.rstrip("/") + "/")


def _sandbox_mounts(proc: str, pid: str, host: list) -> set[tuple[str, str]] | None:
    host_ids = {row[0] for row in host}
    rows = _mounts(Path(proc) / pid / "mountinfo")
    if rows is None or host_ids & {row[0] for row in rows}:
        return None
    mounts = {(row[1], row[2]) for row in rows}
    bwrap, seen, current = False, set(), int(pid)
    while current not in seen:
        seen.add(current)
        try:
            status = (Path(proc) / str(current) / "status").read_text()
            current = int(next(line.split()[1] for line in status.splitlines() if line.startswith("PPid:")))
            if current <= 1:
                break
            parent = Path(proc) / str(current)
            argv0 = (parent / "cmdline").read_bytes().split(b"\0", 1)[0]
            bwrap |= parent.stat().st_uid == os.geteuid() and os.path.basename(os.fsdecode(argv0)) == "bwrap"
        except (OSError, ValueError, StopIteration, IndexError):
            return None
        rows = _mounts(parent / "mountinfo")
        if rows is None:
            return None
        if host_ids & {row[0] for row in rows}:
            break  # outside the sandbox: its own descriptors are judged in their own turn
        mounts |= {(row[1], row[2]) for row in rows}
    return mounts if bwrap and mounts else None


def _reachable(root: str, host: list, mounts: set[tuple[str, str]]) -> bool:
    """Does a sandbox mount show any of ``root``, or of a filesystem the host has mounted below it?"""
    over, places = None, []
    for _ident, device, subtree, point in host:
        if _within(root, point) and (over is None or len(point) >= len(over[2])):
            over = (device, subtree, point)
        elif _within(point, root):
            places.append((device, subtree))
    if over is None:
        return True
    places.append((over[0], os.path.normpath(os.path.join(over[1], os.path.relpath(root, over[2])))))
    return any(device == bound and (_within(path, tree) or _within(tree, path))
               for device, path in places for bound, tree in mounts)


def _exited(base: Path) -> bool:
    try:
        states = [(task / "stat").read_text(errors="replace").rsplit(")", 1)[1].split()[0]
                  for task in (base / "task").iterdir()]
    except (OSError, IndexError):
        return False
    return bool(states) and all(state in ("Z", "X") for state in states)


def busy_paths(roots: list[Path], proc: str = "/proc", *, strict: bool = False,
               ignore_argv: set[int] = frozenset()) -> dict[str, int]:
    """Map each held root to the referencing PID, or -1 if the process table is unreadable."""
    prefixes = {str(r.resolve()): str(r) for r in roots}
    held: dict[str, int] = {}
    me = os.getpid()
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit() and (strict or int(p) != me)]
    except OSError:
        return {p: -1 for p in prefixes.values()} if strict else held
    for pid in pids:
        base = Path(proc) / pid
        try:
            same_user = base.stat().st_uid == os.geteuid()
        except FileNotFoundError:
            continue
        except OSError:
            if strict:
                return dict.fromkeys(prefixes.values(), int(pid))
            continue
        denied = False
        argv = []
        targets = []

        def failed(exc):
            return exc.errno not in (errno.ENOENT, errno.ESRCH)

        try:
            # An empty argv[0] must not promote a later argument to the process name.
            raw = (base / "cmdline").read_bytes()
            if raw:
                argv = [os.fsdecode(arg) for arg in raw.removesuffix(b"\0").split(b"\0")]
        except OSError as exc:
            denied |= failed(exc)
        # An explicit release names the target in its own argv. Its actual
        # descriptors and working directory still count.
        try:
            cwd = os.readlink(base / "cwd")
        except OSError as exc:
            cwd = ""
            denied |= failed(exc)
        for arg in argv if int(pid) != me and int(pid) not in ignore_argv else ():
            # Paths can be passed as a positional argument, --name=/path, or inside a shell command.
            value = arg.partition("=")[2] if arg.startswith("-") and "=" in arg else arg
            if value.startswith("/"):
                targets.append(value)
            elif strict and cwd.startswith("/") and value and not value.startswith("-"):
                targets.append(os.path.normpath(os.path.join(cwd, value)))
            for real, original in prefixes.items():
                aliases = {real, real.removeprefix("/var") if real.startswith("/var/home/") else real}
                if any(re.search(r"(?<![\w./-])" + re.escape(alias) + r"(?=$|[/\s\"':,;])", arg)
                       for alias in aliases):
                    held.setdefault(original, int(pid))
        targets.append(cwd)
        links = [base / "root"]
        try:
            links.extend((base / "fd").iterdir())
        except OSError as exc:
            denied |= failed(exc)
        for link in links:
            try:
                targets.append(os.readlink(link))
            except OSError as exc:
                denied |= failed(exc)
        if strict:
            try:
                # Match path-valued environment entries and colon-delimited path lists.
                for field in (base / "environ").read_bytes().split(b"\0"):
                    name, _, content = field.partition(b"=")
                    if name == b"OLDPWD" and ignore_argv and (
                            int(pid) == me or int(pid) in ignore_argv or _process_group(base) == os.getpgrp()):
                        continue  # an explicit release: where the invoking shell or its pipe has been is not a use
                    for value in os.fsdecode(content).split(":"):
                        if value.startswith("/"):
                            targets.append(value)
                        elif cwd.startswith("/") and value and not value.startswith("-"):
                            targets.append(os.path.normpath(os.path.join(cwd, value)))
            except OSError as exc:
                denied |= failed(exc)
            try:
                with (base / "maps").open(encoding="utf-8", errors="replace") as maps:
                    targets.extend(parts[5].rstrip() for line in maps if len(parts := line.split(maxsplit=5)) == 6)
            except OSError as exc:
                denied |= failed(exc)
        if (strict and same_user and denied and not _session_service(base, argv) and not _sealed_flatpak(base, argv)
                and not _steam_gamescope(base, argv) and not _exited(base)):
            host = _mounts(Path(proc) / "self" / "mountinfo")
            mounts = _sandbox_mounts(proc, pid, host) if host else None
            if mounts is None:
                return dict.fromkeys(prefixes.values(), int(pid))
            for real, original in prefixes.items():
                if _reachable(real, host, mounts):
                    held.setdefault(original, int(pid))
        for target in targets:
            target = target.removesuffix(" (deleted)")
            if not target.startswith("/"):
                continue
            if target.startswith("/home/"):
                target = _real(target)
            else:
                target = os.path.normpath(target)
            for real, original in prefixes.items():
                if target == real or target.startswith(real + os.sep):
                    held.setdefault(original, int(pid))
    return held


def _newest_mtime(path: Path, git_dir: Path | None) -> float:
    """Last-change time: the top dir, the git index/HEAD/reflog and the newest file outside build output."""
    newest = 0.0
    probes = [path]
    if git_dir is not None:
        probes += [git_dir / "index", git_dir / "HEAD", git_dir / "logs" / "HEAD"]
    for probe in probes:
        try:
            newest = max(newest, probe.stat().st_mtime)
        except OSError:
            pass
    stack = [str(path)]
    seen = 0
    while stack and seen < 20000:
        try:
            with os.scandir(stack.pop()) as it:
                for entry in it:
                    seen += 1
                    try:
                        if entry.name in BUILD_DIRS or entry.name == ".git" or entry.is_symlink():
                            continue
                        newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                    except OSError:
                        continue
        except OSError:
            continue
    return newest


def _git_dir(path: Path) -> Path | None:
    marker = path / ".git"
    if marker.is_file():
        try:
            text = marker.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if text.startswith("gitdir:"):
            return Path(text.split(":", 1)[1].strip())
    return None


def _dirty_lines(path: Path) -> list[str]:
    code, out = _git(path, "status", "--porcelain")
    if code != 0:
        return ["<git status failed>"]
    dirty = []
    for line in out.splitlines():
        name = line[3:].strip().strip('"')
        parts = name.split("/")
        if any(p in BUILD_DIRS for p in parts):
            continue
        dirty.append(line)
    return dirty


def _pushed(path: Path, rev: str = "HEAD") -> bool:
    code, out = _git(path, "branch", "-r", "--contains", rev)
    return code == 0 and any(l.strip() and "->" not in l for l in out.splitlines())


def kept_ref(project: Path, sha: str) -> str:
    """A branch, tag, remote-tracking or backup ref of the project whose history holds ``sha``; "" when none does."""
    if not sha:
        return ""
    code, out = _git(project, "for-each-ref", "--contains", sha, "--format=%(refname)", "refs/heads", "refs/tags",
                     "refs/remotes", "refs/backup")
    return out.splitlines()[0].strip() if code == 0 and out.strip() else ""


def _archive_dir(project: Path) -> Path | None:
    """`[paths] archive_dir` of THAT project, or None when it is unset/inside `.runtime` (already walked)."""
    raw = ""
    try:
        import tomllib
        with (Path(project) / "producer.toml").open("rb") as handle:
            raw = str(((tomllib.load(handle).get("paths") or {}).get("archive_dir")) or "")
    except (OSError, ValueError, ImportError):
        raw = ""
    if not raw:
        return None
    path = Path(os.path.expanduser(raw))
    return path if path.is_absolute() else Path(project) / path


def _bundles(project: Path) -> list[Path]:
    found: list[Path] = []
    roots = [Path(project) / ".runtime"]
    custom = _archive_dir(project)
    if custom is not None:
        roots.append(custom)
    for root in roots:
        if not root.is_dir() or root.is_symlink():
            continue
        for folder, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = [name for name in dirs if not (Path(folder) / name).is_symlink()]
            for name in files:
                path = Path(folder) / name
                if name.endswith(".bundle") and path.is_file() and not path.is_symlink() and path not in found:
                    found.append(path)
    return found


def kept_bundle(project: Path, sha: str) -> str:
    """A bundle file under the project that keeps ``sha``; "" when none does."""
    if not sha:
        return ""
    for bundle in _bundles(project):
        code, out = _git(project, "bundle", "list-heads", str(bundle), timeout=120)
        if code != 0:
            continue
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            tip = parts[0]
            if tip == sha or _git(project, "merge-base", "--is-ancestor", sha, tip)[0] == 0:
                return str(bundle)
    return ""


def kept_in_project(project: Path, sha: str) -> str:
    """What keeps ``sha`` after a copy goes: its project ref or its bundle, or "" when nothing does."""
    ref = kept_ref(project, sha)
    if ref:
        return f"ref {ref}"
    bundle = kept_bundle(project, sha)
    return f"bundle {bundle}" if bundle else ""


ALLOCATED_KEPT = "allocation record: the owner pass or `release` judges it"
LOCKED_KEPT = "locked with git worktree lock"


def worktree_locks(project: Path) -> dict[str, str]:
    r"""Real paths of the worktrees the main repo registers as LOCKED (`git worktree lock` -> `locked [reason]`)."""
    code, out = _git(project, "worktree", "list", "--porcelain")
    if code != 0:
        return {}
    found: dict[str, str] = {}
    current = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            current = line[len("worktree "):].strip()
        elif line.startswith("locked") and current:
            found[_real(current)] = line.removeprefix("locked").strip()
    return found


def locked_worktrees(project: Path) -> set[str]:
    return set(worktree_locks(project))


def allocator_locked(path: Path, locks: dict[str, str], allocator) -> bool:
    """The lock is the allocator's own: its exact reason, in its managed folder, on a tree with its record.

    ``new_path`` compares names, so a path spelled through a linked home folder (CACHE_ROOT here, or a typed
    `~/.cache/...`) was "not managed" and the allocator's own lock read as somebody's hold."""
    from scratch_allocator import WORKTREE_LOCK, owner

    return (locks.get(_real(path)) == WORKTREE_LOCK and allocator.permits(path)  # a linked leaf is another tree
            and allocator.new_path(Path(_real(path))) and owner(path).get("kind") == "worktree")



def live_increment(cache_root: Path) -> tuple[int | None, str]:
    serve = cache_root / "serve" / "live"
    served = _real(serve) if serve.exists() else ""
    try:
        marker = json.loads((serve / ".dist_marker.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, served
    branch = str((marker.get("lineage") or {}).get("branch") or "")
    found = INCREMENT_RE.search(branch)
    words = [str(v) for v in (marker.get("source"), (marker.get("registry") or {}).get("source")) if v]
    return (int(found.group(1)) if found else None), " ".join(words + ([served] if served else []))


def queue_live_text(project: Path, state_queue: dict | None = None) -> str:
    """One lower-cased blob of every WORKER_QUEUE row that is not closed/failed (a name found in it = in use)."""
    try:
        lines = (project / "work/agents/registers/WORKER_QUEUE.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    state_queue = state_queue or {}
    live = []
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        status = (state_queue.get(str(row.get("id"))) or {}).get("status", "pending")
        if status not in ("closed", "failed"):
            live.append(json.dumps(row, ensure_ascii=False).lower())
    return "\n".join(live)


def discover(cache_root: Path) -> list[Candidate]:
    found: list[Candidate] = []
    for kind, sub in (("worktree", "wt"), ("clean", "clean")):
        base = cache_root / sub
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for name in names:
            path = base / name
            if path.is_symlink() or not path.is_dir():
                continue
            is_git = (path / ".git").exists()
            if kind == "clean" and not is_git and not (path / ".clean_copy.json").is_file():
                continue  # not ours to judge
            if kind == "worktree" and not is_git:
                continue
            found.append(Candidate(path=path, kind=kind, git=is_git))
    return found


def _marked_rev(path: Path, project: Path) -> str:
    """The rev of a clean copy ``tools/clean_copy.py`` made from ``project``, or "" (not one)."""
    try:
        marker = json.loads((Path(path) / COPY_MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(marker, dict) or not marker.get("main") or _real(str(marker["main"])) != _real(project):
        return ""
    return str(marker.get("rev") or "")


def recorded_copies(cache_root: Path, project: Path, runtime: Path) -> list[Candidate]:
    r"""the copies a job made anywhere else (/tmp, beside the project, another suite folder)."""
    known = {_real(c.path) for c in discover(cache_root)} | {_real(project)}
    serve = _real(cache_root / "serve") + os.sep
    admin = _real(Path(project) / ".git" / "worktrees") + os.sep
    found: dict[str, Candidate] = {}
    for row in _jsonl(Path(runtime) / OWNERS_NAME):
        if not row.get("anywhere") or not row.get("path"):
            continue
        path = Path(str(row["path"]))
        real = _real(path)
        if (real in known or real in found or real.startswith(serve) or path.is_symlink() or not path.is_dir()
                or not record_matches(row, path)):  # the record must be about the copy that is there now
            continue
        gitdir = _git_dir(path)
        if gitdir is not None and _real(gitdir if gitdir.is_absolute() else path / gitdir).startswith(admin):
            found[real] = Candidate(path=path, kind="worktree", git=True)
        elif not (path / ".git").exists() and _marked_rev(path, project):
            found[real] = Candidate(path=path, kind="clean", git=False)
    return list(found.values())


def _bare_repository(names: set[str]) -> bool:
    """A repository without a ``.git`` name: ``git init --bare`` / ``clone --bare``."""
    return {"HEAD", "objects"} <= names and bool(names & {"refs", "packed-refs"})


def _nested_git_hold(path: Path, *, worktree: bool, archived: set[str] | None = None) -> str:
    """Hold external Git metadata and every repository inside the tree that the dirt archive does not carry.

    ``archived`` names the backup entries. With it, each file of a nested repository must be one of them: Git lists
    nothing of a ``.git`` inside a tracked folder, and the ignored list drops ref names such as ``build``."""
    def unreadable(error):
        raise error

    skipped = IGNORED_SKIP if worktree else ("node_modules",)
    repositories: list[Path] = []
    for folder, dirs, files in os.walk(path, onerror=unreadable, followlinks=False):
        relative = Path(folder).relative_to(path)
        # Worktree administration and standalone nested repositories
        # are checked separately, or enter the normal dirt archive.
        metadata = Path(folder) / ".git"
        if relative.parts and (".git" in files or (".git" in dirs and metadata.is_symlink())):
            return f"nested Git pointer may reference unsaved history: {relative / '.git'}"
        if relative.parts and _bare_repository({*dirs, *files}):
            if any(part in skipped for part in relative.parts):
                return f"bare Git repository in excluded directory: {relative}"
            repositories.append(relative)
        if ".git" in dirs:
            dirs.remove(".git")
            if any(part in skipped for part in relative.parts):
                return f"nested Git metadata in excluded directory: {relative / '.git'}"
            if relative.parts:
                repositories.append(relative / ".git")
    if archived is not None:
        for repository in repositories:
            for folder, dirs, files in os.walk(path / repository, onerror=unreadable, followlinks=False):
                links = [name for name in dirs if (Path(folder) / name).is_symlink()]
                for name in files + links:
                    if str((Path(folder) / name).relative_to(path)) not in archived:
                        return f"nested Git repository is not whole in the backup: {repository}"
    return ""


def _raise(exc: OSError) -> None:
    raise exc


def _left_out(rel: str, marker: dict, exts: tuple[str, ...]) -> bool:
    """A tracked path a slim ``tools/clean_copy.py`` copy never had: report media no tracked test names. Its absence
    is not a deletion."""
    posix = rel.replace(os.sep, "/")
    return (not marker.get("with_reports") and posix.startswith(REPORTS_REL)
            and posix.lower().endswith(tuple("." + e for e in exts)) and posix not in set(marker.get("reports") or []))


def _blob_id(data: bytes, like: str) -> str:
    digest = hashlib.sha1() if len(like) == 40 else hashlib.sha256()
    digest.update(b"blob %d\0" % len(data) + data)
    return digest.hexdigest()


def _copy_changes(path: Path, project: Path, rev: str, *, pointer: bool = False,
                  extracting: bool = False) -> tuple[list[str], list[str]] | str:
    r"""(changed, deleted) of a non-git clean copy against ``rev``: what ``rev`` alone cannot give back.

    ``pointer``: the tree is a worktree whose checkout was killed; its own ``.git`` file is Git's, not work.
    ``extracting``: a clean copy whose extraction was killed before its manifest was written. In both, a tracked path
    that is absent was never written, so ``deleted`` is empty and no manifest is read."""
    never_written = pointer or extracting
    own = (COPY_MARKER, WORKER_ALLOCATION_MARKER) + ((".git",) if pointer else ())
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    changed: list[str] = []
    build_new: list[str] = []
    hashed_rels: list[str] = []
    bare: list[str] = []
    try:
        marker, exts = {}, ()
        if not never_written:
            marker = json.loads((Path(path) / COPY_MARKER).read_text(encoding="utf-8"))
            import ignore_list  # beside this file (tools/worker_copy_ignore.txt: what a slim copy leaves out)
            exts = ignore_list.report_media_exts()
        tree = subprocess.run(["git", "-C", str(project), "ls-tree", "-r", "-z", rev], capture_output=True,
                              timeout=600, env=env)
        if tree.returncode != 0:
            return UNREADABLE
        want = {}
        for row in tree.stdout.split(b"\0"):
            if row:
                meta, name = row.split(b"\t", 1)
                parts = meta.split()
                want[os.fsdecode(name)] = (parts[0].decode(), parts[2].decode())
        present = set()
        for folder, dirs, files in os.walk(path, onerror=_raise):
            here = os.path.relpath(folder, path)
            if here != "." and _bare_repository({*dirs, *files}):
                bare.append(here)
            if not dirs and not files and any(here == r or here.startswith(r + os.sep) for r in bare):
                changed.append(here)
            entries = [os.path.join(folder, n) for n in files]
            below = []
            for name in dirs:
                if name in ("node_modules", ".git"):
                    continue
                full = os.path.join(folder, name)
                if os.path.islink(full):
                    entries.append(full)        # a link is an entry, never followed
                else:
                    if os.path.exists(os.path.join(full, ".git")):
                        return NESTED_REPO       # its own objects are never in the backup
                    below.append(name)
                    if os.path.relpath(full, path) in want:
                        entries.append(full)    # a tracked file or link that became a folder
            dirs[:] = below
            for full in entries:
                rel = os.path.relpath(full, path)
                if rel in own:
                    continue
                st = os.lstat(full)
                if rel in want:
                    present.add(rel)
                    mode, oid = want[rel]
                    if mode == "160000":
                        continue
                    if stat.S_ISLNK(st.st_mode):
                        if mode != "120000" or _blob_id(os.fsencode(os.readlink(full)), oid) != oid:
                            changed.append(rel)
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        changed.append(rel)
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        return SPECIAL_FILE
                    if mode == "120000":
                        changed.append(rel)
                        continue
                    if bool(st.st_mode & stat.S_IXUSR) != (mode == "100755"):
                        changed.append(rel)
                        continue
                    hashed_rels.append(rel)
                    continue
                if not stat.S_ISLNK(st.st_mode) and not stat.S_ISREG(st.st_mode):
                    return SPECIAL_FILE       # a pipe, socket or device: no backup can hold it, build name or not
                if any(part in BUILD_DIRS for part in rel.split(os.sep)):
                    build_new.append(rel)       # regenerable, but evidence may sit here: backed up while small
                    continue
                if stat.S_ISLNK(st.st_mode):
                    if rel in OLD_TOOL_LINKS and _inside_tree(os.path.realpath(full), project):
                        continue                # the link into the main repo older `clean_copy.py link` made
                changed.append(rel)
        if build_new:
            if _size_of(Path(path), build_new) > NEW_BUILD_CAP:
                return BUILD_OVER_CAP        # build output a backup cannot hold: the copy stays
            changed.extend(build_new)
        if any("\n" in rel for rel in hashed_rels):
            return UNREADABLE
        hashed = subprocess.run(["git", "-C", str(project), "hash-object", "--no-filters", "--stdin-paths"],
                                input=os.fsencode("".join(os.path.join(os.path.abspath(path), r) + "\n"
                                                          for r in hashed_rels)),
                                capture_output=True, timeout=600, env=env)
    except (ImportError, OSError, ValueError, IndexError, subprocess.SubprocessError):
        return UNREADABLE
    got = hashed.stdout.decode().split()
    if hashed.returncode != 0 or len(got) != len(hashed_rels):
        return UNREADABLE
    changed += [r for r, h in zip(hashed_rels, got) if want[r][1] != h]
    deleted: list[str] = []
    for rel, (mode, _oid) in ({} if never_written else want).items():
        if rel in present or mode == "160000":
            continue
        if any(part in ("node_modules", ".git") for part in rel.split(os.sep)):
            if os.path.lexists(os.path.join(path, rel)):
                continue
        if _left_out(rel, marker, exts):
            continue
        deleted.append(rel)
    return sorted(set(changed)), sorted(deleted)


def _inside_tree(real: str, tree: Path) -> bool:
    base = _real(tree).rstrip(os.sep)
    return real == base or real.startswith(base + os.sep)


def _is_live_source(path: Path, live_src: str) -> bool:
    if not live_src:
        return False
    base = _real(path).rstrip(os.sep)
    return any(word == base or word.startswith(base + os.sep) for word in (_real(w) for w in live_src.split()))


def _clean_numbers(cache_root: Path) -> list[int]:
    from scratch_allocator import ALLOCATION_ROOT

    out = []
    for root in (cache_root / "clean", cache_root / ALLOCATION_ROOT):
        try:
            entries = list(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            if (found := INCREMENT_RE.search(entry.name)) and entry.is_dir() and not entry.is_symlink():
                out.append(int(found.group(1)))
    return out


def clean_keep_reason(path: Path, live_n: int | None, live_src: str, numbers: list[int]) -> str:
    if _is_live_source(path, live_src):
        return "the live build came from it"
    found = INCREMENT_RE.search(path.name)
    if not found:
        return ""
    n = int(found.group(1))
    if live_n is None:
        return "live increment unknown"
    if n >= live_n:
        return f"increment {n} is live or next (live {live_n})"
    older = [m for m in numbers if m < live_n]
    if older and n == max(older):
        return f"increment {n} is the newest previous release (live {live_n})"
    return ""


def make_plan(cache_root: Path, project: Path, *, now: float | None = None, state_queue: dict | None = None,
              proc: str = "/proc", settle_seconds: float = SETTLE_SECONDS, runtime: Path | None = None) -> Plan:
    """The v1 plan. Copies the owner pass judges (a birth record with a known task) are left out of it."""
    now = time.time() if now is None else now
    plan = Plan(free_gb=free_gb(cache_root))
    runtime = project / ".runtime" if runtime is None else runtime
    owned = set(owned_records(runtime, discover(cache_root)))
    cands = [c for c in discover(cache_root) if str(c.path) not in owned]
    held = busy_paths([c.path for c in cands], proc)
    queue_text = queue_live_text(project, state_queue)
    live_n, live_src = live_increment(cache_root)
    numbers = _clean_numbers(cache_root)
    locked = locked_worktrees(project)
    for c in cands:
        name = c.path.name.lower()
        if protected_reason(c.path, project):
            c.verdict = protected_reason(c.path, project)
        elif _real(str(c.path)) in locked:
            c.verdict = LOCKED_KEPT
        elif str(c.path) in held:
            c.verdict = f"busy: pid {held[str(c.path)]} holds it"
        elif name and re.search(r"(?<![a-z0-9_-])" + re.escape(name) + r"(?![a-z0-9_-])", queue_text):
            c.verdict = "a live WORKER_QUEUE row names it"
        elif _is_live_source(c.path, live_src):
            c.verdict = "the live build came from it"
        elif os.path.lexists(c.path / WORKER_ALLOCATION_MARKER):
            c.verdict = ALLOCATED_KEPT
        if c.verdict:
            continue
        git_dir = _git_dir(c.path) if c.git else None
        c.mtime = _newest_mtime(c.path, git_dir)
        if now - c.mtime < settle_seconds:
            c.verdict = f"changed {int((now - c.mtime) // 60)} min ago (< {int(settle_seconds // 60)})"
            continue
        if c.kind == "clean":
            found = INCREMENT_RE.search(c.path.name)
            if found:
                n = int(found.group(1))
                c.verdict = clean_keep_reason(c.path, live_n, live_src, numbers)
                if c.verdict:
                    continue
                c.reason = f"increment {n} shipped, {live_n} live"
            elif not c.git:
                c.verdict = "plain copy, not an increment: left to clean_copy reap"
                continue
        if c.git:
            dirty = _dirty_lines(c.path)
            if dirty:
                c.verdict = f"uncommitted changes ({len(dirty)}): {dirty[0][:60]}"
                continue
            if not _pushed(c.path):
                c.verdict = "HEAD is in no remote branch (unpushed)"
                continue
            c.reason = (c.reason + "; " if c.reason else "") + "clean, pushed, settled"
        else:
            c.reason = c.reason or "settled"
        c.size = dir_size(c.path)
    plan.candidates = cands
    return plan


def log_removal(runtime: Path, row: dict) -> None:
    try:
        runtime.mkdir(parents=True, exist_ok=True)
        with (runtime / LOG_NAME).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return path.resolve() != root.resolve()
    except ValueError:
        return False


def prune(plan: Plan, cache_root: Path, project: Path, runtime: Path, cfg: DiskConfig, *, apply: bool,
          now: float | None = None, proc: str = "/proc", incidents: list[str] | None = None,
          orca: Callable[..., dict] | None = None) -> list[dict]:
    """Remove settled candidates, oldest first, until free >= prune_target_gb. dry-run removes nothing.

    The plan's age rules pick the copy; ``backup_and_remove`` adds the allocator's holds (hidden edits, repositories
    inside, any process, ignored files saved, reflog commits kept) and ``AgeClaims`` (owner record, agent tab). A copy
    one of them holds goes to ``incidents``."""
    now = time.time() if now is None else now
    done: list[dict] = []
    free = plan.free_gb
    locked = locked_worktrees(project)
    claims = AgeClaims(runtime, orca, project=project, cache_root=cache_root)
    for c in plan.removable:
        if free >= cfg.prune_target_gb:
            break
        if not (_inside(c.path, cache_root / "wt") or _inside(c.path, cache_root / "clean")):
            continue
        if protected_reason(c.path, project):
            continue
        if _real(str(c.path)) in locked:
            continue
        # The parent is resolved, the copy is not: a link that took its place since the plan stays held.
        tree = Candidate(path=Path(_real(c.path.parent)) / c.path.name, kind=c.kind, git=c.git, size=c.size,
                         mtime=c.mtime, reason=c.reason)
        row = backup_and_remove(tree, project, runtime, cfg, apply=apply, now=now, proc=proc, aged=True,
                                claims=claims, pass_name="v1", cache_root=cache_root, extra={"freeBeforeGb": free})
        if not (row.get("removed") or row.get("would")):
            c.verdict = row.get("kept") or row.get("error") or "removal failed"
            if incidents is not None:
                incidents.append(row.get("incident") or f"{c.path}: settled copy kept: {c.verdict}")
            continue
        done.append(row)
        free += c.size / 1e9
    return done


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")


def _epoch(text: object) -> float | None:
    try:
        stamp = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


def _jsonl(path: Path) -> list[dict]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def launch_task(launches: list[dict], handle: str, before: float | None = None) -> str:
    """The task the Guardian last launched into ``handle`` (at or before ``before`` + 2 min slack)."""
    best, best_at = "", -1.0
    for row in launches:
        if row.get("handle") != handle or not row.get("task") or row.get("ok") is False:
            continue
        at = _epoch(row.get("at")) or 0.0
        if before is not None and at > before + 120:
            continue
        if at >= best_at:
            best, best_at = str(row["task"]), at
    return best


def _birth_file(path: Path) -> Path | None:
    """``<gitdir>/disk_guard_birth`` of a copy (a worktree's admin dir or a clone's .git); None = not a git copy."""
    gitdir = _git_dir(path)
    if gitdir is None and (path / ".git").is_dir():
        gitdir = path / ".git"
    if gitdir is None:
        return None
    if not gitdir.is_absolute():
        gitdir = path / gitdir
    return gitdir / BIRTH_NAME if gitdir.is_dir() else None


def copy_identity(path: str | Path, *, create: bool = False) -> dict:
    """{birth, ino, dev, fsid} of the copy now at ``path``; ``create`` writes a birth id when it has none (link
    time)."""
    from scratch_allocator import filesystem_id

    path = Path(_real(path))
    out: dict = {"birth": None, "ino": None, "dev": None, "fsid": 0}
    try:
        st = path.stat()
        out.update(ino=st.st_ino, dev=st.st_dev, fsid=filesystem_id(path))
    except OSError:
        return out
    birth = _birth_file(path)
    if birth is None:
        return out
    try:
        out["birth"] = birth.read_text(encoding="utf-8").strip() or None
    except OSError:
        out["birth"] = None
    if out["birth"] is None and create:
        import uuid
        token = uuid.uuid4().hex
        try:
            birth.write_text(token + "\n", encoding="utf-8")
            out["birth"] = token
        except OSError:
            pass
    return out


def record_matches(row: dict, path: str | Path) -> bool:
    """A birth record belongs to the copy now at ``path``: same birth id (git copies), same inode, same filesystem
    (``same_place``; st_dev does not survive a boot)."""
    from scratch_allocator import same_place

    now = copy_identity(path)
    born = now["birth"] is not None or row.get("birth") is not None
    if now["ino"] is None or (born and row.get("birth") != now["birth"]):
        return False
    return same_place(row, _real(path), now["dev"], now["ino"], born=born)


def record_owner(runtime: Path, path: str | Path, *, branch: str = "", env: dict | None = None,
                 now: float | None = None, identity: dict | None = None, born: bool = False) -> dict:
    """Append the birth record of a worker copy (``clean_copy.py link`` calls it). No handle in env = no handle.

    ``identity`` is :func:`terminal_identity` of the handle at link time ({incarnation, tab}); it outlives an Orca
    handle reissue. The record carries the copy's identity (``copy_identity``): a later copy at the same path is not
    this record's."""
    env = os.environ if env is None else env
    now = time.time() if now is None else now
    identity = identity if isinstance(identity, dict) else {}
    handle = str(env.get("ORCA_TERMINAL_HANDLE") or "").strip()
    task = str(env.get("ORCA_TASK_ID") or "").strip()
    if handle and not task:
        task = launch_task(_jsonl(Path(runtime) / "worker-launches.jsonl"), handle, now)
    row = {"path": os.path.abspath(os.path.expanduser(str(path))), "handle": handle or None, "task": task or None,
           "branch": branch, "at": _iso(now), "incarnation": identity.get("incarnation") or None,
           "tab": identity.get("tab") or None}
    if born:
        row["anywhere"] = True
    row.update(copy_identity(path, create=True))
    Path(runtime).mkdir(parents=True, exist_ok=True)
    with (Path(runtime) / OWNERS_NAME).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def owned_records(runtime: Path, cands: list[Candidate], launches: list[dict] | None = None) -> dict[str, dict]:
    """path -> the newest birth record of a copy that still exists, with ``task`` resolved; no task = not owned."""
    # matched by real path: a worker may link `~/.cache/…` (/home/…) and later name `/var/home/…` (same dir)
    paths = {os.path.realpath(str(c.path)): str(c.path) for c in cands}
    latest: dict[str, dict] = {}
    for row in _jsonl(Path(runtime) / OWNERS_NAME):
        path = paths.get(os.path.realpath(str(row.get("path") or "")))
        if path:
            latest[path] = dict(row)
    if not latest:
        return {}
    launches = _jsonl(Path(runtime) / "worker-launches.jsonl") if launches is None else launches
    out = {}
    for path, row in latest.items():
        if not record_matches(row, path):
            continue
        handle = str(row.get("handle") or "")
        task = str(row.get("task") or "") or (launch_task(launches, handle, _epoch(row.get("at"))) if handle else "")
        if handle and task:
            row["task"] = task
            out[path] = row
    return out


def deliveries(runtime: Path) -> dict[str, tuple[int, float]]:
    """task id -> (the line of its last worker_done in the actionable log, that row's epoch)."""
    out: dict[str, tuple[int, float]] = {}
    for row in _jsonl(Path(runtime) / "mailbox" / "actionable.jsonl"):
        if row.get("type") != "worker_done":
            continue
        msg = row.get("message") if isinstance(row.get("message"), dict) else {}
        payload = msg.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = {}
        payload = payload if isinstance(payload, dict) else {}
        task = str(payload.get("taskId") or msg.get("taskId") or msg.get("task_id") or "")
        line = row.get("line")
        if task and isinstance(line, int):
            out[task] = (line, _epoch(row.get("at")) or 0.0)
    return out


def producer_cursor(runtime: Path) -> int | None:
    try:
        raw = (Path(runtime) / "actionable.cursor").read_text(encoding="utf-8").split()
    except OSError:
        return None
    return int(raw[0]) if raw and raw[0].isdigit() else None


@dataclass
class OrcaView:
    tasks: dict[str, str] | None      # task id -> status; None = unverifiable
    handles: set[str] | None
    hosts: dict[str, str] = field(default_factory=dict)  # listed handle -> executionHostId
    listed_hosts: set[str] = field(default_factory=set)  # hosts the list covers (hostScope.hostIds)
    omitted: tuple[str, ...] = ()     # hostScope.omittedHostIds: hosts whose terminals the list does NOT hold
    incarnations: dict[str, str] = field(default_factory=dict)
    tabs: dict[str, str] = field(default_factory=dict)
    paths: dict[str, str] = field(default_factory=dict)         # listed handle -> cwd / worktreePath (live users)
    agents: dict[str, tuple[str, ...]] = field(default_factory=dict)  # listed handle that runs an agent -> its folders


def tab_gone(view: OrcaView, handle: str, seen_on: dict[str, str] | None = None,
             incarnation: str | None = None) -> bool | None:
    r"""True = the owner's tab is proven gone; False = listed; None = unknown (an incomplete list proves no absence)."""
    if view.handles is None:
        return None
    if handle in view.handles:
        listed = view.incarnations.get(handle) or ""
        return None if incarnation and listed and listed != incarnation else False
    if incarnation and incarnation in view.incarnations.values():
        return False  # the same terminal, listed under a reissued handle
    if not view.omitted:
        return True
    host = (seen_on or {}).get(handle)
    return True if host and host in view.listed_hosts and host not in view.omitted else None


def _orca_default(*args: str) -> dict:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import orca_cli
    return orca_cli.run_json(*args, "--json", timeout=90)


def _result(payload: object) -> dict:
    if not isinstance(payload, dict):
        return {}
    inner = payload.get("result")
    return inner if isinstance(inner, dict) else payload


def read_orca_view(runs: set[str], orca: Callable[..., dict] | None) -> OrcaView:
    orca = orca or _orca_default
    tasks: dict[str, str] | None = {}
    for run in sorted(r for r in runs if r) or [""]:
        try:
            args = ("orchestration", "task-list") + (("--run", run) if run else ())
            rows = _result(orca(*args)).get("tasks")
        except Exception:
            rows = None
        if not isinstance(rows, list):
            tasks = None
            break
        for row in rows:
            if isinstance(row, dict) and row.get("id"):
                tasks[str(row["id"])] = str(row.get("status") or "")
    hosts: dict[str, str] = {}
    incarnations: dict[str, str] = {}
    tabs: dict[str, str] = {}
    paths: dict[str, str] = {}
    agents: dict[str, tuple[str, ...]] = {}
    listed: set[str] = set()
    omitted: tuple[str, ...] = ()
    try:
        listing = _result(orca("terminal", "list", "--limit", "5000"))
        rows = listing.get("terminals")
        total = listing.get("totalCount")
        scope = listing.get("hostScope") if isinstance(listing.get("hostScope"), dict) else {}
        listed = {str(h) for h in scope.get("hostIds") or [] if h}
        omitted = tuple(str(h) for h in scope.get("omittedHostIds") or [] if h)
        whole = (isinstance(rows, list) and not listing.get("truncated")
                 and not (isinstance(total, int) and total > len(rows)))
        handles = {str(r.get("handle")) for r in rows if isinstance(r, dict) and r.get("handle")} if whole else None
        if handles is not None:
            only = next(iter(listed)) if len(listed) == 1 else ""
            hosts = {str(r["handle"]): str(r.get("executionHostId") or only) for r in rows
                     if isinstance(r, dict) and r.get("handle")}
            incarnations = {str(r["handle"]): str(r["incarnationId"]) for r in rows
                            if isinstance(r, dict) and r.get("handle") and r.get("incarnationId")}
            tabs = {str(r["handle"]): str(r["tabId"]) for r in rows
                    if isinstance(r, dict) and r.get("handle") and r.get("tabId")}
            paths = {str(r["handle"]): str(r.get("cwd") or r.get("worktreePath")) for r in rows
                     if isinstance(r, dict) and r.get("handle") and (r.get("cwd") or r.get("worktreePath"))}
            agents = {str(r["handle"]): tuple(str(r[k]) for k in ("cwd", "worktreePath") if r.get(k)) for r in rows
                      if isinstance(r, dict) and r.get("handle") and any(r.get(k) for k in ORCA_AGENT_FIELDS)}
    except Exception:  # noqa: BLE001
        handles = None
    return OrcaView(tasks=tasks, handles=handles, hosts=hosts, listed_hosts=listed, omitted=omitted,
                    incarnations=incarnations, tabs=tabs, paths=paths, agents=agents)


def terminal_identity(handle: str, orca: Callable[..., dict] | None = None) -> dict:
    r"""{incarnation, tab} of ``handle`` from ``orca terminal list --json``; {} when the terminal or Orca is unknown."""
    if not handle:
        return {}
    try:
        listing = _result((orca or _orca_default)("terminal", "list", "--limit", "5000"))
    except Exception:  # noqa: BLE001 - no identity only means a reissue stays unknown, never gone
        return {}
    rows = listing.get("terminals")
    if not isinstance(rows, list):
        return {}
    for row in rows:
        if isinstance(row, dict) and str(row.get("handle") or "") == handle:
            found = {"incarnation": str(row.get("incarnationId") or ""), "tab": str(row.get("tabId") or "")}
            return {k: v for k, v in found.items() if v}
    return {}


def owner_judgement(record: dict, view: OrcaView, delivered: dict[str, tuple[int, float]], cursor: int | None,
                    now: float, grace_seconds: float, since: dict[str, float],
                    seen_on: dict[str, str] | None = None) -> tuple[bool, str]:
    r"""(not needed any more, why)."""
    handle, task = str(record.get("handle") or ""), str(record.get("task") or "")
    if tab_gone(view, handle, seen_on, str(record.get("incarnation") or "") or None):
        return True, f"owner tab {handle} is gone (task {task})"
    if view.tasks is None:
        return False, "Orca task-list unreadable: the owner's job cannot be proven over"
    status = view.tasks.get(task)
    if status is None:
        return False, f"task {task} is not in the Orca task-list"
    if status not in TERMINAL_STATES:
        return False, f"task {task} is {status}"
    line = delivered.get(task)
    if line is not None and cursor is not None and cursor >= line[0]:
        return True, f"task {task} {status}, the Producer handled its worker_done (line {line[0]}, cursor {cursor})"
    start = line[1] if line is not None and line[1] else since.get(task, now)
    waited = now - start
    if waited >= grace_seconds:
        return True, f"task {task} {status} for {waited / 3600:.1f} h >= {grace_seconds / 3600:g} h grace"
    where = f"line {line[0]}, cursor {cursor}" if line is not None else "no worker_done in the log"
    return False, (f"task {task} {status} but its delivery is not handled yet ({where}); "
                   f"{int(waited // 60)} of {int(grace_seconds // 60)} min grace")


def local_owner(record: dict) -> int:
    """The <pid> of a copy made outside any Orca task (`local_<pid>`, no terminal handle), else 0."""
    found = LOCAL_OWNER_RE.fullmatch(str(record.get("task") or ""))
    return int(found[1]) if found and not record.get("handle") else 0


def _checkout_form(path: Path, project: Path, rev: str, rel: str) -> bool:
    """Whether a copy's file is ``rev``'s own file as `git archive` wrote it (`*.cmd text eol=crlf`): its bytes differ
    from the blob, but `git status` in a checkout would call it clean."""
    target = path / rel
    if target.is_symlink() or not target.is_file():
        return False
    code, want = _git(project, "ls-tree", rev, "--", f":(literal){rel}")
    got_code, got = _git(project, "hash-object", f"--path={rel}", str(target.absolute()))
    return (code == got_code == 0 and want.split()[2:3] == got.split()
            and bool(target.stat().st_mode & stat.S_IXUSR) == want.startswith("100755"))


def _differs_from_index(path: Path, rel: str, mode: str, blob: str) -> bool:
    """Whether the file on disk is not its index entry, asked without ``git diff``, which the hidden bits silence."""
    target = path / rel
    info = os.lstat(target)
    if mode == "120000":
        if not stat.S_ISLNK(info.st_mode):
            return True
        link = os.fsencode(os.readlink(target))
        digest = hashlib.sha1 if len(blob) == 40 else hashlib.sha256
        return digest(b"blob %d\0" % len(link) + link).hexdigest() != blob
    if not stat.S_ISREG(info.st_mode) or bool(info.st_mode & stat.S_IXUSR) != (mode == "100755"):
        return True
    code, got = _git(path, "hash-object", f"--path={rel}", str(target.absolute()))
    return code != 0 or got.strip() != blob


def _hidden_hold(path: Path, *, submodules_only: bool = False) -> str:
    """Why work that ``git status`` and ``ls-files --others`` do not show keeps a worktree, or "".

    An assume-unchanged entry (lower-case tag) holds as it is. A skip-worktree entry (``S``) holds only when its file
    is on disk and differs: a sparse copy carries the bit on thousands of absent files. A gitlink's folder holds when
    anything is in it: without its own ``.git`` Git lists none of it. ``submodules_only`` is that gitlink rule alone,
    for ``backup_and_remove`` (whose path reports hidden-bit edits itself, in ``_verify_patches``)."""
    try:
        done = subprocess.run(["git", "-C", str(path), "--no-optional-locks", "ls-files", "-v", "-s", "-z"],
                              capture_output=True, timeout=600,
                              env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
        if done.returncode != 0:
            return "git ls-files failed"
        root = os.fsencode(path)
        for entry in done.stdout.split(b"\0"):
            # ~100k entries: the two common kinds, a plain cached file and an absent sparse one, are left unparsed.
            if not entry or (entry.startswith(b"H ") and not entry.startswith(b"H 160000")):
                continue
            meta, name = entry.split(b"\t", 1)
            gitlink = meta[2:8] == b"160000"
            if not gitlink and meta[:1] == b"S" and not os.path.lexists(os.path.join(root, name)):
                continue
            tag, mode, blob = meta.decode().split()[:3]
            rel = os.fsdecode(name)
            if not submodules_only and tag.islower():
                return f"hidden index state: {rel} (assume-unchanged)"
            if gitlink:
                folder = path / rel
                if folder.is_dir() and not folder.is_symlink() and os.listdir(folder):
                    return f"submodule directory has content: {rel}"
            elif not submodules_only and tag == "S" and _differs_from_index(path, rel, mode, blob):
                return f"hidden index state: {rel} (skip-worktree, differs from the index)"
    except (OSError, subprocess.SubprocessError, ValueError):
        return "cannot check the hidden index state"
    return ""


def local_hold(path: Path, record: dict, project: Path, *, now: float, proc: str = "/proc",
               idle: bool = True) -> str:
    """Why a `local_<pid>` copy stays, or "": no task will ever settle it, so EVERY condition has to hold.

    ``idle=False`` is the recheck during removal: the backup's own git reads may have touched the index."""
    from scratch_allocator import owner_alive

    recorded = record.get("time") if type(record.get("time")) in (int, float) else 0.0
    named = local_owner(record)
    for pid in {named, record.get("pid") or named}:
        if owner_alive(pid, str(record.get("started") or "") if pid == record.get("pid") else "", recorded):
            return f"owner pid {pid} is alive"
    if held := busy_paths([path], proc, strict=True):
        return f"a process holds it (pid {next(iter(held.values()))})"
    is_git = (path / ".git").is_file()
    if idle:  # before any git read below, which may rewrite the index
        quiet = now - _newest_mtime(path, _git_dir(path))
        if quiet < LOCAL_IDLE_SECONDS:
            return f"idle only {int(max(quiet, 0) // 60)} of {int(LOCAL_IDLE_SECONDS // 60)} min"

    def disposable(rel: str) -> bool:
        return rel == WORKER_ALLOCATION_MARKER or any(part in LOCAL_DISPOSABLE for part in rel.split("/"))

    if is_git and empty_shell(path):  # no index, no file: there is nothing for status to protect
        extra, head, repo = [], "HEAD", path
    elif is_git:
        code, out = _git(path, "--no-optional-locks", "status", "--porcelain", "--untracked-files=no")
        if code != 0 or out.strip():
            return "git status is not clean" if code == 0 else "git status failed"
        if hidden := _hidden_hold(path):
            return hidden
        code, out = _git(path, "ls-files", "-z", "--others")  # no --exclude-standard: ignored files too
        if code != 0:
            return "git ls-files failed"
        extra = [rel for rel in out.split("\0") if rel and not disposable(rel)]
        head, repo = "HEAD", path
    else:
        head, repo = _marked_rev(path, project), project
        if not head:
            return "no revision is recorded for this clean copy"
        changes = _copy_changes(path, project, head)
        if isinstance(changes, str):
            return changes
        extra = [rel for rel in changes[0]
                 if not disposable(rel) and not _checkout_form(path, project, head, rel)]
        if changes[1]:
            return f"git status is not clean: {len(changes[1])} tracked file(s) deleted, first {changes[1][0]}"
    if extra:
        return f"untracked or ignored files to keep ({len(extra)}): " + ", ".join(sorted(extra)[:3])
    base = main_branch(repo, "refs/remotes/origin")
    if not base or _git(repo, "merge-base", "--is-ancestor", head, f"refs/remotes/origin/{base}")[0] != 0:
        return f"HEAD is not contained in origin/{base or 'main'}"
    return ""


LIVE_LAUNCH_HOURS = 24.0   # an unreadable terminal list: a launch this young whose task is not over may still run


def _inside(target: str, copy: Path) -> bool:
    if not target:
        return False
    real, base = _real(target), _real(copy).rstrip(os.sep)
    return real == base or real.startswith(base + os.sep)


def _names_copy(text: str, copy: Path, cache_root: Path) -> bool:
    """The text names the copy (or a path inside it) under any spelling of the cache root.

    Matched by the tail below the cache root's parent (``producer-suite/wt/<name>``), so ``/home/...``,
    ``/var/home/...`` and ``~/.cache/...`` all match, and ``wt/<name>-2`` does not."""
    if not text:
        return False
    tails = {os.path.relpath(str(copy), str(cache_root.parent))}
    try:
        tails.add(os.path.relpath(_real(copy), _real(cache_root.parent)))
    except ValueError:
        pass
    if all(t.startswith("..") for t in tails):
        tails = {os.path.join(Path(copy).parent.name, Path(copy).name)}
    return any(not t.startswith("..") and re.search(r"(?:^|/)" + re.escape(t) + r"(?![\w.-])", text)
               for t in tails)


def _queue_texts(project: Path, runtime: Path, tasks: set[str], titles: dict[str, str]) -> dict[str, str]:
    """task -> what its queue row says about where it works (``worktree`` field + spec + the brief's text).

    task -> queue line id through the Guardian's state; a launch without one falls back to its title."""
    try:
        state = json.loads((Path(runtime) / GUARDIAN_STATE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    queue = state.get("queue") if isinstance(state, dict) and isinstance(state.get("queue"), dict) else {}
    line_of = {str(rec.get("task")): str(line) for line, rec in queue.items()
               if isinstance(rec, dict) and str(rec.get("task") or "") in tasks}
    rows = {str(r.get("id") or ""): r for r in _jsonl(Path(project) / QUEUE_REL)}
    out: dict[str, str] = {}
    for task in tasks:
        row = rows.get(line_of.get(task, ""))
        if row is None:
            title = titles.get(task, "").split(" · ", 1)[-1].strip()
            row = next((r for r in rows.values() if title and len(title) >= 12
                        and str(r.get("title") or "").startswith(title)), None)
        if row is None:
            continue
        text = " ".join(str(row.get(k) or "") for k in ("worktree", "spec", "brief"))
        brief = str(row.get("brief") or "")
        if brief:
            try:
                with (Path(project) / brief).open(encoding="utf-8", errors="replace") as fh:
                    text += "\n" + fh.read(256 * 1024)
            except OSError:
                pass
        out[task] = text
    return out


def live_users(copies: list[Path], view: OrcaView, launches: list[dict], project: Path, runtime: Path,
               cache_root: Path, now: float) -> dict[str, list[dict]]:
    """copy -> [{handle, task, why}] of the live terminals that still use it.

    (a) a listed Orca terminal whose cwd / worktreePath lies inside the copy, including tabs reused by a follow-up;
    (b) a live launch (its tab listed -- or, with an unreadable list, younger than ``LIVE_LAUNCH_HOURS``) whose
        task is not over and whose queue row / brief names the copy (a lead cut it, the Worker works in it)."""
    out: dict[str, list[dict]] = {}
    if not copies:
        return out
    latest: dict[str, dict] = {}
    for row in launches:
        if row.get("handle") and row.get("task") and row.get("ok") is not False:
            latest[str(row["handle"])] = row

    def over(task: str) -> bool:
        return bool(task) and view.tasks is not None and view.tasks.get(task) in TERMINAL_STATES

    for handle, where in view.paths.items():
        task = str((latest.get(handle) or {}).get("task") or "")
        for copy in copies:
            if _inside(where, copy):
                out.setdefault(str(copy), []).append(
                    {"handle": handle, "task": task, "why": f"live terminal {handle} is open in it ({where})",
                     "idle": handle not in view.agents and (not task or over(task))})
    if view.handles is not None:
        live = {h: r for h, r in latest.items() if h in view.handles}
    else:
        live = {h: r for h, r in latest.items() if now - (_epoch(r.get("at")) or 0.0) < LIVE_LAUNCH_HOURS * 3600}
    live = {h: r for h, r in live.items() if not over(str(r["task"]))}
    if not live:
        return out
    titles = {str(r["task"]): str(r.get("title") or "") for r in live.values()}
    texts = _queue_texts(project, runtime, set(titles), titles)
    for handle, row in live.items():
        task = str(row["task"])
        for copy in copies:
            if _names_copy(texts.get(task, ""), copy, cache_root) and not any(
                    u["handle"] == handle for u in out.get(str(copy), [])):
                out.setdefault(str(copy), []).append(
                    {"handle": handle, "task": task, "why": f"live Worker tab {handle} (task {task}) works in it"})
    return out


def adopt_owner(runtime: Path, path: str | Path, user: dict, view: OrcaView, now: float) -> dict:
    """Move a copy's birth record to the live Worker that uses it (the lead cut it, the Worker owns its work)."""
    handle = str(user["handle"])
    row = {"path": os.path.abspath(str(path)), "handle": handle, "task": str(user["task"]), "branch": "",
           "at": _iso(now), "incarnation": view.incarnations.get(handle) or None, "tab": view.tabs.get(handle) or None,
           "adoptedFrom": user.get("from")}
    row.update(copy_identity(path))
    with (Path(runtime) / OWNERS_NAME).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def newest_birth_record(runtime: Path, path: Path) -> dict:
    """The newest birth record written for the tree now at ``path``; {} = none, or it belonged to an earlier tree.

    For a hold only, so neither ``st_dev`` nor the filesystem id is asked: the birth id decides for a git copy, the
    inode for a copy without one. A removal asks more (``record_matches``)."""
    real = _real(path)
    for row in reversed(_jsonl(Path(runtime) / OWNERS_NAME)):
        text = str(row.get("path") or "")
        if text and _real(text) == real:
            now = copy_identity(path)
            key = "birth" if row.get("birth") or now["birth"] else "ino"
            return row if row.get(key) is not None and row.get(key) == now[key] else {}
    return {}


class AgeClaims:
    """Why an age rule must leave a tree alone although it looks settled. A clean, pushed, idle tree can still be a
    live worker's folder: its shell sits in the main tree between commands. One instance serves one pass."""

    def __init__(self, runtime: Path, orca: Callable[..., dict] | None = None, *, project: Path,
                 cache_root: Path = CACHE_ROOT, idle_shells: bool = False):
        """``idle_shells``: the Orca lane pass. Orca leaves a shell tab on every lane, so there a tab that runs no agent
        and has no unfinished task does not hold by being open in the tree."""
        self.runtime, self.orca = Path(runtime), orca
        self.project, self.cache_root, self.idle_shells = Path(project), Path(cache_root), idle_shells
        self._views: dict[frozenset, OrcaView] = {}

    def _view(self, runs: frozenset, fresh: bool) -> OrcaView:
        view = None if fresh else self._views.get(runs)
        if view is None:
            view = self._views[runs] = read_orca_view(set(runs), self.orca)
        return view

    def hold(self, path: Path, *, fresh: bool = False) -> str:
        r""""" = no claim. ``fresh`` asks Orca again (the check after the backup). The records are always re-read."""
        record = newest_birth_record(self.runtime, path)
        handle, task = str(record.get("handle") or ""), str(record.get("task") or "")
        launches = _jsonl(self.runtime / "worker-launches.jsonl")
        if handle and not task:
            task = launch_task(launches, handle, _epoch(record.get("at")))
        runs = frozenset(str(row.get("run") or "") for row in launches if task and row.get("task") == task)
        view = self._view(runs, fresh)
        if view.handles is not None:  # the status of a listed tab's task is read from that task's own run
            listed = frozenset(str(row.get("run") or "") for row in launches
                               if row.get("handle") in view.handles) - runs - {""}
            if listed:
                others, tasks = self._view(listed, fresh).tasks, None
                if not task:
                    tasks = others          # nothing to look up for the record: only the listed tabs' runs count
                elif others is not None and view.tasks is not None:
                    tasks = {**others, **view.tasks}
                view = replace(view, tasks=tasks)
        if view.handles is None:
            return "Orca terminal list unreadable: a live tab cannot be ruled out"
        for agent, folders in view.agents.items():
            if any(_inside(folder, path) for folder in folders):
                return f"agent terminal {agent} is listed in it"
        incarnation = str(record.get("incarnation") or "")
        if handle in view.handles or (incarnation and incarnation in view.incarnations.values()):
            return f"its birth record's terminal {handle} is listed (task {task or 'unknown'})"
        if task:
            status = (view.tasks or {}).get(task)
            if status not in TERMINAL_STATES:
                state = "unreadable" if view.tasks is None else status or "not in the Orca task-list"
                return f"its birth record's task {task} is not terminal ({state})"
        users = live_users([path], view, launches, self.project, self.runtime, self.cache_root, time.time())
        for user in users.get(str(path), []):
            if not (self.idle_shells and user.get("idle")):
                return user["why"]
        return ""


DIFF_PATCH = ("--binary", "--no-textconv", "--no-ext-diff", "--no-color", "--no-renames",
              "--src-prefix=a/", "--dst-prefix=b/", "--ignore-submodules=none")


class PatchOverCap(OSError):
    """The diff of one copy passed PATCH_CAP_BYTES; nothing of it is kept."""


def _capped_patch(path: Path, args: list[str], env: dict) -> bytes | None:
    """``git -C path <args>`` output, or None when git failed; reading stops (and git is killed) past the cap."""
    cap = PATCH_CAP_BYTES
    timer = None
    with subprocess.Popen(["git", "-C", str(path), *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env=env) as git:
        try:
            timer = threading.Timer(600, git.kill)
            timer.start()
            chunks, size = [], 0
            while chunk := git.stdout.read(1 << 20):
                size += len(chunk)
                if size > cap:
                    raise PatchOverCap(f"its patch over {cap >> 20} MB: too big to back up; kept")
                chunks.append(chunk)
        finally:
            if timer is not None:
                timer.cancel()
            git.kill()
    return b"".join(chunks) if git.returncode == 0 else None


def _dirt(path: Path) -> tuple[bytes | None, list[str], list[str]]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        diff = _capped_patch(path, ["diff", *DIFF_PATCH, "HEAD"], env)
        files = subprocess.run(["git", "-C", str(path), "ls-files", "-z", "--others", "--exclude-standard"],
                               capture_output=True, timeout=600, env=env)
        ign = subprocess.run(["git", "-C", str(path), "ls-files", "-z", "--others", "--ignored", "--exclude-standard"],
                             capture_output=True, timeout=600, env=env)
    except PatchOverCap:
        raise
    except (OSError, subprocess.SubprocessError):
        return None, [], []
    if diff is None or files.returncode != 0 or ign.returncode != 0:
        return None, [], []
    untracked = [f for f in files.stdout.decode("utf-8", "surrogateescape").split("\0")
                 if f and f != WORKER_ALLOCATION_MARKER and "node_modules" not in f.split("/")]
    ignored = [f for f in ign.stdout.decode("utf-8", "surrogateescape").split("\0")
               if f and f != WORKER_ALLOCATION_MARKER
               and not any(part in IGNORED_SKIP for part in f.split("/")) and f not in untracked]
    return diff, untracked, ignored


def _index_patch(path: Path) -> bytes | None:
    try:
        return _capped_patch(path, ["diff", "--cached", *DIFF_PATCH, "HEAD"],
                             {k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
    except PatchOverCap:
        raise
    except (OSError, subprocess.SubprocessError):
        return None


def empty_shell(path: Path) -> bool:
    """A worktree that never got its checkout: no index, and no file besides ``.git`` and the allocation marker.
    Git would read it as every tracked file deleted and build that as one patch."""
    if not (path / ".git").is_file() or (path / ".git").is_symlink():
        return False
    code, index = _git(path, "rev-parse", "--path-format=absolute", "--git-path", "index")
    if code != 0 or not index.strip() or os.path.lexists(index.strip()):
        return False
    try:
        if set(os.listdir(path)) - {".git", ".runtime"}:
            return False
        runtime = path / ".runtime"
        if not os.path.lexists(runtime):
            return True
        return not runtime.is_symlink() and set(os.listdir(runtime)) <= {Path(WORKER_ALLOCATION_MARKER).name}
    except OSError:
        return False


def _intent_to_add(path: Path, index: Path | None = None) -> bytes:
    """NUL-separated `git add -N` paths. `git diff --cached` omits them, while the index lists them; an entry the
    index lacks altogether is the only way a file can read as added between index and work tree."""
    from scratch_allocator import git_env

    env = dict(git_env(), GIT_OPTIONAL_LOCKS="0")
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    return subprocess.run(["git", "-C", str(path), "diff-files", "--diff-filter=A", "--name-only", "--no-renames",
                           "-z"], env=env, capture_output=True, check=True, timeout=600).stdout


def _verify_patches(path: Path, head: str, patch: bytes, index_patch: bytes) -> None:
    """Restore both patches into isolated indexes and compare the resulting blob IDs and modes."""
    from scratch_allocator import git_env

    env = git_env()

    def run(*args, index=None, data=None):
        git_env_for_index = dict(env, GIT_INDEX_FILE=str(index)) if index is not None else env
        return subprocess.run(["git", "-C", str(path), *args], env=git_env_for_index, input=data,
                              capture_output=True, check=True, timeout=600).stdout

    with tempfile.TemporaryDirectory(prefix="allocator-restore-") as directory:
        root = Path(directory)
        source_index = Path(os.fsdecode(run("rev-parse", "--path-format=absolute", "--git-path", "index").rstrip(b"\n")))
        objects = os.fsdecode(run("rev-parse", "--path-format=absolute", "--git-path", "objects").rstrip(b"\n"))
        (root / "objects").mkdir()
        env.update(GIT_OBJECT_DIRECTORY=str(root / "objects"), GIT_ALTERNATE_OBJECT_DIRECTORIES=objects)
        expected = root / "expected"
        shutil.copyfile(source_index, expected)
        for name, data in (("index.patch", index_patch), ("dirt.patch", patch)):
            restored = root / name
            run("read-tree", head, index=restored)
            if data:
                run("apply", "--cached", "--binary", "--whitespace=nowarn", index=restored, data=data)
            if name == "index.patch" and (intended := _intent_to_add(path, expected)):
                # What `restore_backup` does with ITA_NAME; the entries are then compared like any other.
                env["GIT_LITERAL_PATHSPECS"] = "1"
                run("add", "-N", "-f", "--sparse", "--pathspec-from-file=-", "--pathspec-file-nul",
                    index=restored, data=intended)
                if _intent_to_add(path, restored) != intended:
                    raise OSError(f"{ITA_NAME} restored entries differ")
            if name == "dirt.patch":
                # Git's assume-unchanged and skip-worktree bits can hide an edited file from diff.
                # Clear them in the verification index so a hidden edit holds the source.
                listed = [(row[:1], row[2:]) for row in run("ls-files", "-v", "-z", index=expected).split(b"\0") if row]
                assumed = [file for tag, file in listed if tag.islower()]
                # A sparse checkout's absent files keep the bit: only a file on disk can hold an edit.
                skipped = [file for tag, file in listed
                           if tag.upper() == b"S" and os.path.lexists(os.path.join(os.fsencode(path), file))]
                for flag, hidden in (("--no-assume-unchanged", assumed), ("--no-skip-worktree", skipped)):
                    if hidden:
                        run("update-index", flag, "-z", "--stdin", index=expected, data=b"\0".join(hidden) + b"\0")
                run("add", "-u", "--sparse", index=expected)
            if run("ls-files", "--stage", "-z", index=restored) != run("ls-files", "--stage", "-z", index=expected):
                raise OSError(f"{name} restored index differs")


def _size_of(path: Path, rels: list[str]) -> int:
    total = 0
    for rel in rels:
        try:
            total += os.lstat(path / rel).st_size
        except OSError:
            pass
    return total


def _backup_entries(path: Path, rels: list[str]) -> dict[str, tuple]:
    """Snapshot each archive member without following links."""
    entries = {}
    pending = list(rels)
    while pending:
        rel = pending.pop().rstrip("/")
        if rel in entries:
            continue
        name = Path(rel)
        if name.is_absolute() or not name.parts or ".." in name.parts:
            raise OSError(f"unsafe backup entry {rel!r}")
        full = path / name
        if any((path / parent).is_symlink() for parent in name.parents if parent != Path(".")):
            raise OSError(f"backup entry traverses a symlink: {rel!r}")
        st = full.lstat()
        mode = stat.S_IMODE(st.st_mode)
        if full.name == ".git" and not stat.S_ISDIR(st.st_mode):
            raise OSError(f"nested Git pointer may reference unsaved history: {rel!r}")
        if stat.S_ISLNK(st.st_mode):
            entries[rel] = ("link", os.readlink(full))
        elif stat.S_ISDIR(st.st_mode):
            entries[rel] = ("dir", mode)
            pending.extend(str(child.relative_to(path)) for child in full.iterdir())
        elif stat.S_ISREG(st.st_mode):
            with full.open("rb") as stream:
                # Read in chunks for Python versions that lack hashlib.file_digest.
                digest = hashlib.sha256()
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            entries[rel] = ("file", mode, st.st_size, digest.hexdigest())
        else:
            raise OSError(f"unsupported backup entry {rel!r}")
    return entries


def _tar(dest: Path, name: str, path: Path, rels: list[str]) -> None:
    expected = _backup_entries(path, rels)
    archive = dest / name
    with tarfile.open(archive, "w:gz") as tar:
        for rel in sorted(expected):
            tar.inodes.clear()
            tar.add(str(path / rel), arcname=rel, recursive=False)
    with tempfile.TemporaryDirectory(prefix=".restore-", dir=dest) as restore:
        target = Path(restore)
        seen = set()
        with tarfile.open(archive) as tar:
            links = []
            for member in tar:
                rel = member.name.rstrip("/")
                entry = expected.get(rel)
                if entry is None or rel in seen:
                    raise OSError(f"unexpected archive entry {rel!r}")
                seen.add(rel)
                if member.issym() and entry[0] == "link":
                    links.append(member)
                elif (member.isdir() and entry[0] == "dir") or (member.isfile() and entry[0] == "file"):
                    tar.extract(member, target, filter="fully_trusted")
                else:
                    raise OSError(f"archive entry type differs: {rel!r}")
            for member in links:
                link = target / member.name
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(member.linkname)
        if seen != expected.keys() or _backup_entries(target, rels) != expected:
            raise OSError(f"{name} restored content differs")
    if _backup_entries(path, rels) != expected:
        raise OSError(f"{name} source changed during backup")


def _write_deleted(dest: Path, deleted: list[str]) -> None:
    (dest / DELETED_NAME).write_bytes(b"".join(os.fsencode(rel) + b"\0" for rel in deleted))


def _read_deleted(dest: Path) -> list[str]:
    try:
        data = (Path(dest) / DELETED_NAME).read_bytes()
    except FileNotFoundError:
        return []
    return [os.fsdecode(rel) for rel in data.split(b"\0") if rel]


def _write_backup(dest: Path, path: Path, head: str, branch: str, patch: bytes, untracked: list[str],
                  backup_ref: str, ignored: list[str] | None = None, deleted: list[str] | None = None, *,
                  index_patch: bytes = b"") -> int:
    """Write HEAD.txt, dirt.patch (+ index.patch), untracked.tar.gz (+ ignored.tar.gz, deleted.nul) into ``dest``, read
    them back and sync them to disk; returns the bytes written. ``restore_backup`` puts them onto a checkout of
    ``head``."""
    ignored, deleted = ignored or [], deleted or []
    dest.mkdir(parents=True, exist_ok=False)
    (dest / "HEAD.txt").write_text(f"head {head}\nbranch {branch}\npath {path}\nbackupRef {backup_ref or '-'}\n"
                                   f"ignored files: {len(ignored)}" + (" (ignored.tar.gz)" if ignored else "") + "\n"
                                   f"deleted tracked files: {len(deleted)}" + (f" ({DELETED_NAME})" if deleted else "")
                                   + "\n"
                                   f"restore: git checkout {head} (a fresh checkout), then "
                                   f"python3 {os.path.abspath(__file__)} --restore {dest} <that checkout>\n"
                                   + ("staged changes are in index.patch; --restore puts them into the index\n"
                                      if index_patch else ""), encoding="utf-8")
    for name, data in [("dirt.patch", patch)] + ([("index.patch", index_patch)] if index_patch else []):
        target = dest / name
        target.write_bytes(data)
        if hashlib.sha256(target.read_bytes()).digest() != hashlib.sha256(data).digest():
            raise OSError(f"{name} read back differs")
    if (path / ".git").is_file() and (intended := _intent_to_add(path)):
        (dest / ITA_NAME).write_bytes(intended)
        if (dest / ITA_NAME).read_bytes() != intended:
            raise OSError(f"{ITA_NAME} read back differs")
    _tar(dest, "untracked.tar.gz", path, untracked)
    if ignored:
        _tar(dest, "ignored.tar.gz", path, ignored)
    if deleted:
        _write_deleted(dest, deleted)
        if _read_deleted(dest) != deleted:
            raise OSError(f"{DELETED_NAME} read back differs")
    total = 0
    for target in dest.iterdir():
        with target.open("rb") as stream:
            os.fsync(stream.fileno())
            total += os.fstat(stream.fileno()).st_size
    for folder in (dest, dest.parent, dest.parent.parent):
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return total


def _restore_target(checkout: Path, rel: str) -> Path:
    """``checkout/rel``, refused when the name leaves the checkout or a folder on the way is a link."""
    parts = Path(rel).parts
    if not parts or Path(rel).is_absolute() or ".." in parts or ".git" in parts:
        raise OSError(f"refusing the path {rel!r}")
    at = checkout
    for part in parts[:-1]:
        at = at / part
        if at.is_symlink():
            raise OSError(f"refusing {rel!r}: {at} is a link")
    return checkout / rel


def restore_backup(backup: Path, checkout: Path) -> list[str]:
    r"""Put one removal backup onto a fresh checkout of its HEAD: the patch, then the deletions, then the files, links
    and folders with their types and permissions. Nothing outside ``checkout`` is written."""
    backup, checkout = Path(backup).resolve(), Path(checkout).resolve()
    if not (backup / "HEAD.txt").is_file() or not (checkout / ".git").exists():
        raise OSError("--restore needs a backup folder (HEAD.txt) and a git checkout")
    if (backup / "index.patch").is_file():    # the index first: it is applied to the index alone
        code, err = _git_err(checkout, "apply", "--cached", "--binary", "--whitespace=nowarn",
                             str(backup / "index.patch"))
        if code != 0:
            raise OSError(f"git apply --cached failed: {err[:200]}")
    if (backup / "dirt.patch").stat().st_size:
        code, err = _git_err(checkout, "apply", "--binary", "--whitespace=nowarn", str(backup / "dirt.patch"))
        if code != 0:
            raise OSError(f"git apply failed: {err[:200]}")
    if (backup / ITA_NAME).is_file():
        code, err = _git_err(checkout, "--literal-pathspecs", "add", "-N", "-f", "--sparse",
                             f"--pathspec-from-file={backup / ITA_NAME}", "--pathspec-file-nul")
        if code != 0:
            raise OSError(f"git add -N failed: {err[:200]}")
    skipped: list[str] = []
    for rel in _read_deleted(backup):
        try:
            target = _restore_target(checkout, rel)
        except OSError:
            skipped.append(rel)             # a path no restore may write, e.g. a `.git`: the rest still comes back
            continue
        if target.is_symlink() or target.is_file():
            target.unlink()
        parent = target.parent
        while parent != checkout and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent
    for name in ("untracked.tar.gz", "ignored.tar.gz"):
        if not (backup / name).is_file():
            continue
        with tarfile.open(backup / name) as tar:
            for member in tar.getmembers():
                try:
                    target = _restore_target(checkout, member.name)
                except OSError:
                    skipped.append(member.name)
                    continue
                if target.is_symlink() or target.is_file():
                    target.unlink()
                elif target.is_dir() and not member.isdir():
                    target.rmdir()              # only an empty one: its files were in the deletion list
                extra = {"filter": "fully_trusted"} if hasattr(tarfile, "data_filter") else {}
                tar.extract(member, checkout, **extra)  # our own archive; every target was checked above
    if skipped:
        print(f"restore: skipped {len(skipped)} path(s) no restore may write: {', '.join(skipped[:5])}",
              file=sys.stderr, flush=True)
    return skipped


def _keep_logged(runtime: Path, path: str, kept: str, ignored_mb: float | None = None) -> bool:
    last = None
    for row in _jsonl(Path(runtime) / LOG_NAME):
        if str(row.get("path") or "") == path:
            last = row
    return (isinstance(last, dict) and last.get("removed") is False and last.get("kept") == kept
            and last.get("ignoredMb") == ignored_mb)


def backup_and_remove(c: Candidate, project: Path, runtime: Path, cfg: DiskConfig, *, apply: bool, now: float,
                      proc: str = "/proc", allow_nested: bool = False, pass_name: str = "owner",
                      settled: set[str] = frozenset(), cache_root: Path = CACHE_ROOT, allocator=None,
                      legacy: dict | None = None, release_pid: int | None = None,
                      explicit_release: bool = False, aged: bool = False, lane_root: Path | None = None,
                      pushed: Callable[[Path], bool] | None = None, claims: AgeClaims | None = None,
                      remover: Callable[[Path, dict], str] | None = None, extra: dict | None = None,
                      keep_if: Callable[[], str] | None = None) -> dict:
    """Rule 3: never while held; unpushed -> backup ref; dirty -> patch + tar; reflog-only commits -> local ref;
    then remove. Returns the log row.

    ``aged``: an age rule judged the tree (``aged_hold`` and ``claims``), not a task's settlement.
    ``lane_root``: Orca lanes are in reach. ``pushed`` replaces the remote-branch test. ``remover(path, row)`` replaces ``git worktree remove`` and
    returns why it failed, or ""."""
    record = c.owner or {}
    row = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "path": str(c.path), "kind": c.kind,
           "owner": record.get("handle"), "task": record.get("task"), "reason": c.reason, "removed": False,
           "pass": pass_name, "applied": apply, **(extra or {})}
    from scratch_allocator import Allocator, aged_hold, removal_hold

    allocator = allocator or Allocator(project, cache_root.resolve())
    from scratch_allocator import owner

    baseline = owner(c.path)
    if not c.git and (c.path / ".git").is_file() and not (c.path / ".git").is_symlink():
        row["kept"] = "clean copy has a Git pointer"
        return row
    if baseline and record.get("task") and record["task"] != baseline["task"]:
        row["kept"] = "allocation owner changed"
        return row
    protected = "" if allow_nested and nested_linked_worktree(c.path, project) else protected_reason(c.path, project)
    if protected:  # never even reached through the plan; a last guard before git worktree remove / rmtree
        row["kept"] = protected
        return row
    live_n, live_src = live_increment(cache_root)
    live_keep = (_is_live_source(c.path, live_src) or
                 (not c.git and clean_keep_reason(c.path, live_n, live_src, _clean_numbers(cache_root))))
    if live_keep:
        row["kept"] = live_keep if isinstance(live_keep, str) else "the live build came from it"
        return row
    locks = worktree_locks(project)
    managed_lock = allocator_locked(c.path, locks, allocator)
    if _real(str(c.path)) in locks and not managed_lock:
        row["kept"] = LOCKED_KEPT
        return row
    claimed = claims or AgeClaims(runtime, project=project, cache_root=cache_root, idle_shells=lane_root is not None)

    def held_now(*, fresh: bool = False) -> str:
        if aged:
            return aged_hold(allocator, c.path, proc=proc, lane_root=lane_root) or claimed.hold(c.path, fresh=fresh)
        ignore_argv = release_ancestors(proc) if explicit_release else frozenset()
        if keep_if and fresh and (why := keep_if()):
            return why
        return removal_hold(allocator, c.path, settled, proc=proc, legacy=legacy, release_pid=release_pid,
                            ignore_argv=ignore_argv, lane_root=lane_root)

    if hold := held_now():
        row["kept"] = hold
        return row
    date = time.strftime("%Y-%m-%d", time.gmtime(now))
    def clean_revision() -> str:
        # A killed extraction may have a verified allocation record and no
        # clean-copy manifest. Treat whatever was extracted as a partial copy.
        if baseline.get("kind") == "clean" and not os.path.lexists(c.path / COPY_MARKER):
            reserved_rev = baseline.get("rev", "")
            if isinstance(reserved_rev, str) and re.fullmatch(r"[a-f0-9]{40,64}", reserved_rev):
                return reserved_rev
        return _marked_rev(c.path, project)

    def half_extracted() -> bool:
        return baseline.get("kind") == "clean" and not os.path.lexists(c.path / COPY_MARKER)

    def never_checked_out() -> bool:
        # ``allocatedBytes`` is written when an allocation finishes. Without it and without an index, the checkout
        # was killed: Git has no diff to give, and only the files on disk can hold work.
        if not c.git or baseline.get("kind") != "worktree" or "allocatedBytes" in baseline:
            return False
        code, index = _git(c.path, "rev-parse", "--path-format=absolute", "--git-path", "index")
        return code == 0 and bool(index.strip()) and not os.path.lexists(index.strip())

    try:
        if nested := _nested_git_hold(c.path, worktree=c.git):
            row["kept"] = nested
            return row
    except OSError as exc:  # the first walk of the tree: an unreadable folder shows here, and the Producer hears it
        row["kept"] = f"cannot read the copy: cannot inspect for nested Git metadata: {exc}"
        row["incident"] = f"{c.path}: {row['kept']}; kept"[:300]
        return row
    rev = "" if c.git else clean_revision()
    partial = never_checked_out() or (c.git and empty_shell(c.path))
    if c.git and (submodule := _hidden_hold(c.path, submodules_only=True)):
        row["kept"] = submodule
        return row
    index_patch = b""
    deleted: list[str] = []             # a linked tree's deletions are in its patch
    if rev:  # A clean copy's commit lives in the project.
        head, branch = rev, ""
        unpushed = not _pushed(project, rev)
        changes = _copy_changes(c.path, project, rev, extracting=half_extracted())
        if isinstance(changes, str):
            row["kept"] = changes
            row["incident"] = f"{c.path}: cannot read its dirt ({changes}); kept"[:300]
            return row
        patch, untracked, ignored = b"", changes[0], []
        deleted = changes[1]
    elif c.git:
        _code, head = _git(c.path, "rev-parse", "HEAD")
        head = head.strip()
        _code, branch = _git(c.path, "rev-parse", "--abbrev-ref", "HEAD")
        branch = branch.strip()
        unpushed = bool(head) and not (pushed or _pushed)(c.path)
        if partial:
            changes = _copy_changes(c.path, project, head, pointer=True)
            if isinstance(changes, str):
                row["kept"] = changes
                row["incident"] = f"{c.path}: cannot read its dirt ({changes}); kept"[:300]
                return row
            patch, untracked, ignored = b"", changes[0], []
        else:
            try:
                patch, untracked, ignored = _dirt(c.path)
                index_patch = _index_patch(c.path)
            except PatchOverCap as exc:
                row["kept"] = str(exc)
                row["incident"] = f"{c.path}: {exc}"[:300]
                if apply and not _keep_logged(runtime, str(c.path), row["kept"]):
                    log_removal(runtime, row)
                return row
    else:
        patch, untracked, ignored = None, [], []
    if patch is None or index_patch is None:
        row["kept"] = "git diff/ls-files failed"
        row["incident"] = f"{c.path}: cannot read its dirt ({row['kept']}); kept"
        return row
    nested = [rel for rel in ([] if rev or partial else list(untracked) + list(ignored))
              if (c.path / rel).is_dir() and not (c.path / rel).is_symlink()]
    if nested:
        row["kept"] = "directory entry in its dirt (nested repo?); the copy is kept"
        row["incident"] = f"{c.path}: {nested[0]} is a whole directory in its dirt list; kept"[:300]
        if apply and not _keep_logged(runtime, str(c.path), row["kept"]):
            log_removal(runtime, row)
        return row
    dirty = bool(patch) or bool(index_patch) or bool(untracked) or bool(ignored) or bool(deleted)
    try:
        untracked_before = _backup_entries(c.path, untracked)
        ignored_before = _backup_entries(c.path, ignored)
        capped = untracked_before if rev or partial else ignored_before
        ignored_bytes = sum(st[2] for st in capped.values() if st[0] == "file")
    except OSError as exc:
        row["kept"] = f"cannot read its dirt: {exc}"
        return row
    try:
        if nested := _nested_git_hold(c.path, worktree=c.git, archived={*untracked_before, *ignored_before}):
            row["kept"] = nested
            return row
    except OSError as exc:
        row["kept"] = f"cannot inspect for nested Git metadata: {exc}"
        return row
    row.update(unpushed=unpushed, dirty=dirty, untracked=len(untracked), ignored=len(ignored), deleted=len(deleted),
               ignoredMb=round(ignored_bytes / 1e6, 3), patchBytes=len(patch))
    if explicit_release and c.git and not partial:
        # A hand release is for finished work. (A killed checkout has no index to commit from; its
        # files go to the backup, as in the owner pass.) A link named like a build folder holds no work of its own.
        work = [rel for rel in untracked
                if not ((c.path / rel).is_symlink() and Path(rel).name in IGNORED_SKIP)]
        if patch or index_patch or work:
            row["kept"] = "uncommitted work" + (f" ({len(work)} untracked, {work[0]} first)" if work else
                                                " (tracked files)") + "; commit it before the release"
            return row
    if ignored_bytes > IGNORED_CAP_BYTES:
        row["kept"] = "ignored files over the backup cap"
        row["incident"] = (f"{c.path}: {ignored_bytes / 1e6:.0f} MB of ignored files > "
                           f"{IGNORED_CAP_BYTES / 1e6:.0f} MB backup cap; kept")
        if apply and not _keep_logged(runtime, str(c.path), row["kept"], row.get("ignoredMb")):
            log_removal(runtime, row)
        return row
    c.size = c.size or dir_size(c.path)
    row["sizeMb"] = round(c.size / 1e6)
    if not apply:
        row["would"] = True
        return row
    if c.git and not partial:
        try:
            _verify_patches(c.path, head, patch, index_patch)
        except (OSError, subprocess.SubprocessError) as exc:
            row["kept"] = f"tracked restore verification failed: {exc}"
            log_removal(runtime, row)
            return row
    if unpushed:
        kept = kept_in_project(project, head)
        if kept:
            row["keptBy"] = kept
        else:
            ref = f"backup/{date}-{c.path.name}" + (f"-{rev[:9]}" if rev else "")
            code, err = _git_err(project if rev else c.path, "push", "origin", f"{rev or 'HEAD'}:refs/heads/{ref}")
            if code != 0:
                row["kept"] = "backup push failed"
                row["incident"] = f"{c.path}: push of its unpushed HEAD to {ref} failed ({err[:120]}); kept"
                log_removal(runtime, row)
                return row
            row["backupRef"] = ref
    if dirty:
        dest = Path(cfg.backup_root) / date / c.path.name
        if dest.exists():
            dest = dest.with_name(f"{c.path.name}-{time.strftime('%H%M%S', time.gmtime(now))}")
        try:
            row["backupMb"] = round(_write_backup(dest, c.path, head, branch, patch, untracked,
                                                  row.get("backupRef", ""), ignored, deleted,
                                                  index_patch=index_patch) / 1e6, 3)
        except (OSError, tarfile.TarError, subprocess.SubprocessError) as exc:
            row["kept"] = "dirt backup failed"
            row["incident"] = f"{c.path}: dirt backup to {dest} failed ({type(exc).__name__}: {exc}); kept"[:300]
            log_removal(runtime, row)
            return row
        row["backup"] = str(dest)
    if rev:
        same_dirt = (clean_revision() == rev
                     and _copy_changes(c.path, project, rev, extracting=half_extracted()) == (untracked, deleted))
    elif partial:
        same_dirt = ((never_checked_out() or empty_shell(c.path)) and _git(c.path, "rev-parse", "HEAD")[1].strip() == head
                     and _copy_changes(c.path, project, head, pointer=True) == (untracked, deleted))
    else:
        try:
            same_dirt = (_git(c.path, "rev-parse", "HEAD")[1].strip() == head
                         and _index_patch(c.path) == index_patch and _dirt(c.path) == (patch, untracked, ignored))
        except PatchOverCap:
            same_dirt = False
    try:
        same_dirt = (same_dirt
                     and not _nested_git_hold(c.path, worktree=c.git, archived={*untracked_before, *ignored_before})
                     and _backup_entries(c.path, untracked) == untracked_before
                     and _backup_entries(c.path, ignored) == ignored_before)
    except OSError:
        same_dirt = False
    if not same_dirt:
        row["kept"] = "copy changed during backup verification"
        log_removal(runtime, row)
        return row
    from scratch_allocator import Refused

    try:
        with allocator.removing(c.path):
            return _final_removal(c, project, runtime, row, allocator, held_now, baseline, cache_root, legacy,
                                  managed_lock, remover)
    except Refused as exc:
        row["kept"] = "an allocation is writing it" if "writing" in str(exc) else "it is being released"
        log_removal(runtime, row)
        return row


def _final_removal(c: Candidate, project: Path, runtime: Path, row: dict, allocator, held_now: Callable[..., str],
                   baseline: dict, cache_root: Path, legacy: dict | None, managed_lock: bool,
                   remover: Callable[[Path, dict], str] | None) -> dict:
    """The last checks and the removal itself, under the allocator's release claim (``backup_and_remove``)."""
    from scratch_allocator import owner

    if hold := held_now(fresh=True):
        row["kept"] = hold
        log_removal(runtime, row)
        return row
    if owner(c.path) != baseline or _is_live_source(c.path, live_increment(cache_root)[1]):
        row["kept"] = "allocation or live build source changed during backup"
        log_removal(runtime, row)
        return row
    if legacy is not None and owned_records(runtime, [c]).get(str(c.path)) != legacy:
        row["kept"] = "legacy owner changed during backup"
        log_removal(runtime, row)
        return row
    if c.git:
        refs, failed = _keep_reflog(c.path, project)
        if refs:
            row["reflogRefs"] = refs
        if failed:
            row["kept"] = failed
            row["incident"] = f"{c.path}: {failed}; kept"
            log_removal(runtime, row)
            return row
    ok = False
    if c.git and (c.path / ".git").is_file():
        from scratch_allocator import WORKTREE_LOCK

        if managed_lock:
            if not allocator_locked(c.path, worktree_locks(project), allocator):
                row["kept"] = "worktree lock changed during backup"
                return row
            code, _ = _git(project, "worktree", "unlock", str(c.path))
            if code:
                row["kept"] = "could not unlock allocator worktree"
                return row
        try:
            if remover:
                failed = remover(c.path, row)
            else:
                code, message = _git_err(project, "worktree", "remove", "--force", str(c.path), timeout=600)
                failed = f"git worktree removal failed: {message[:140]}" if code or c.path.exists() else ""
            ok = not failed and not c.path.exists()
            if not ok:
                row["kept"] = failed or "removal left the path"
        finally:
            if managed_lock and not ok and c.path.exists():
                _git(project, "worktree", "lock", "--reason", WORKTREE_LOCK, str(c.path))
    if not c.git and c.path.exists():
        try:
            shutil.rmtree(c.path)
            ok = True
        except OSError as exc:
            row["error"] = str(exc)[:120]
    row["removed"] = ok
    log_removal(runtime, row)
    return row


def _keep_reflog(path: Path, project: Path) -> tuple[list[str], str]:
    """Put a local ref on every commit that only this worktree's HEAD reflog still reaches: ``git worktree remove``
    deletes that reflog. HEAD itself is already safe (pushed, or pushed to a backup branch). Returns (refs, failure)."""
    code, logged = _git(path, "-c", "log.showSignature=false", "log", "-g", "--format=%H", "HEAD", "--")
    if code != 0:
        return [], "cannot read the worktree reflog"
    seen = sorted(set(logged.split()))
    if not seen:
        return [], ""
    code, out = _git(path, "rev-list", "--parents", *seen, "--not", "--branches", "--remotes", "--tags", "HEAD", "--",
                     timeout=600)
    if code != 0:
        return [], "cannot walk the worktree reflog"
    rows = [line.split() for line in out.splitlines() if line]
    tips = {row[0] for row in rows} - {parent for row in rows for parent in row[1:]}
    refs = []
    for sha in sorted(tips):
        ref = f"refs/backup/reflog/{_slug(path.name) or 'tree'}/{sha}"
        code, err = _git_err(project, "update-ref", ref, sha)
        if code != 0:
            return refs, f"could not keep a reflog-only commit as {ref} ({err[:100]})"
        refs.append(ref)
    return refs, ""


def _git_err(path: Path, *args: str, timeout: float = 300) -> tuple[int, str]:
    try:
        done = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, timeout=timeout,
                              env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    return done.returncode, (done.stderr or done.stdout).strip()


def prune_backups(root: Path, keep_days: float, *, now: float | None = None, apply: bool = True) -> list[str]:
    now = time.time() if now is None else now
    gone: list[str] = []
    if not keep_days:
        return gone
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return gone
    for name in names:
        found = DATE_DIR_RE.match(name)
        path = Path(root) / name
        if not found or path.is_symlink() or not path.is_dir():
            continue
        day = _epoch(found.group(1) + "T23:59:59+00:00")
        if day is None or now - day < keep_days * 86400:
            continue
        if apply:
            try:
                shutil.rmtree(path)
            except OSError:
                continue
        gone.append(str(path))
    return gone


class _PassLock:
    r"""One applying owner pass at a time (Guardian tick vs a drainer-started pass); a busy lock = skip."""

    def __init__(self, runtime: Path, enabled: bool = True, wait: float = 0.0):
        self.path, self.fh, self.enabled, self.wait = Path(runtime) / LOCK_NAME, None, enabled, wait

    def __enter__(self) -> bool:
        if not self.enabled:  # a dry-run writes nothing, not even the lock file
            return True
        try:
            import fcntl
        except ImportError:  # Windows: no lock, the busy checks still hold
            return True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.fh = self.path.open("a")
        except OSError:
            return False
        deadline, announced = time.monotonic() + self.wait, False
        try:
            while True:
                try:
                    fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return True
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    if not announced:
                        print("disk_guard: waiting for the owner pass lock", file=sys.stderr, flush=True)
                        announced = True
                    time.sleep(min(0.25, remaining))
        except OSError:
            pass
        self.fh.close()
        self.fh = None
        return False

    def __exit__(self, *exc) -> None:
        if self.fh:
            self.fh.close()


def owner_pass(cache_root: Path, project: Path, runtime: Path, cfg: DiskConfig, *, apply: bool,
               now: float | None = None, orca: Callable[..., dict] | None = None, proc: str = "/proc",
               only_handle: str | None = None, force_scope=None, lane_root: str | Path | None = None) -> dict:
    """Judge every owned copy by its owner's job (rule 2) and remove the ones not needed (rule 3).

    Returns {"rows": [one dict per owned copy: path, verdict | reason, removed, would?, backup?, ...],
    "incidents": [text], "backupsPruned": [paths], "skipped": "" | why}. Orca is read only when something is owned.
    """
    from scratch_allocator import Allocator, lane_place, owner

    now = time.time() if now is None else now
    lane_root = Path(lane_root or ORCA_WT_ROOT)
    out: dict = {"rows": [], "incidents": [], "backupsPruned": [], "skipped": ""}
    cands = discover(cache_root) + recorded_copies(cache_root, project, runtime)
    for candidate in cands:
        candidate.path = Path(_real(candidate.path))
    launches = _jsonl(Path(runtime) / "worker-launches.jsonl")
    allocator = force_scope or Allocator(project, cache_root.resolve())
    paths = {_real(c.path) for c in cands}
    for path in allocator.inventory():
        if str(path) in paths or not allocator.permits(path) or not owner(path):
            continue
        is_git = (path / ".git").is_file()
        cands.append(Candidate(path=path, kind="worktree" if is_git else "clean", git=is_git))
    owners = owned_records(runtime, cands, launches)
    for candidate in cands:
        path = str(candidate.path)
        record = owner(candidate.path) if allocator.permits(candidate.path) else {}
        if record.get("task"):
            owners[path] = {**owners.get(path, {}), **record}
        elif os.path.lexists(candidate.path / WORKER_ALLOCATION_MARKER):
            owners.pop(path, None)
    if only_handle:
        owners = {p: r for p, r in owners.items() if r.get("handle") == only_handle}
    cands = [c for c in cands if str(c.path) in owners]
    if not cands:
        return out  # nothing owned: no lock file, no Orca call, no backup pruning (a test runtime never reaches it)
    with _PassLock(runtime, enabled=apply) as locked:
        if not locked:
            out["skipped"] = "another owner pass holds the lock"
            return out
        if apply:
            out["backupsPruned"] = prune_backups(Path(cfg.backup_root), cfg.backup_keep_days, now=now)
        runs = {str(row.get("run") or "") for row in launches
                if row.get("task") in {r["task"] for r in owners.values()}}
        view = read_orca_view(runs, orca)
        settled = {task for task, status in (view.tasks or {}).items() if status in TERMINAL_STATES}
        delivered = deliveries(runtime)
        cursor = producer_cursor(runtime)
        state_path = Path(runtime) / STATE_NAME
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
        since = state.get("terminalSince") if isinstance(state.get("terminalSince"), dict) else {}
        seen_on = dict(state.get("seenOn")) if isinstance(state.get("seenOn"), dict) else {}
        seen_on.update(view.hosts)
        tracked = {str(r.get("handle") or ""): str(r.get("incarnation") or "") for r in owners.values()
                   if r.get("handle")}
        vanished = ([h for h, inc in tracked.items() if tab_gone(view, h, seen_on, inc or None)]
                    if view.handles is not None else [])
        previous = {str(h) for h in state.get("vanished") or [] if h}
        new_vanished = [h for h in vanished if h not in previous]
        mass = len(tracked) >= MASS_VANISH_MIN and len(new_vanished) * 2 > len(tracked)
        if mass:
            out["incidents"].append(f"owner pass: {len(new_vanished)} of {len(tracked)} owner terminals vanished in "
                                    f"one pass; nothing is removed this pass (an Orca handle reissue looks like this)")
        if view.tasks is not None:
            for record in owners.values():
                task = record["task"]
                if view.tasks.get(task) in TERMINAL_STATES:
                    since.setdefault(task, now)
        held = busy_paths([c.path for c in cands], proc)
        live_n, live_src = live_increment(cache_root)
        numbers = _clean_numbers(cache_root)
        locked = worktree_locks(project)
        users: dict[str, list[dict]] | None = None  # read only when an owner-remove is about to happen
        for c in cands:
            c.owner = owners[str(c.path)]
            verdict = protected_reason(c.path, project)
            if verdict:
                pass
            elif not (allocator.permits(c.path) or lane_place(c.path, allocator.project, lane_root)):
                verdict = "outside allocator roots"
            elif _real(str(c.path)) in locked and not allocator_locked(c.path, locked, allocator):
                verdict = LOCKED_KEPT
            elif str(c.path) in held:
                verdict = f"busy: pid {held[str(c.path)]} holds it"
            elif _is_live_source(c.path, live_src):
                verdict = "the live build came from it"
            elif c.kind == "clean":
                verdict = clean_keep_reason(c.path, live_n, live_src, numbers)
            local = local_owner(c.owner)
            keep_if = None
            if not verdict and local:  # no task and no tab: its own, stricter rule
                verdict = local_hold(c.path, c.owner, project, now=now, proc=proc)
                if not verdict:
                    if users is None:
                        users = live_users([x.path for x in cands], view, launches, project, runtime, cache_root,
                                           now)
                    verdict = "; ".join(u["why"] for u in users.get(str(c.path)) or [])
                if not verdict:
                    c.reason = f"owner process local_{local} is gone; clean, pushed, idle"
                    keep_if = lambda c=c: local_hold(c.path, c.owner, project, now=now, proc=proc, idle=False)
            elif not verdict:
                gone, why = owner_judgement(c.owner, view, delivered, cursor, now,
                                            cfg.owner_grace_hours * 3600, since, seen_on)
                if gone and mass:
                    verdict = (f"mass vanish: {len(new_vanished)} of {len(tracked)} owner terminals vanished in one "
                               f"pass; nothing removed")
                elif gone:
                    if users is None:
                        users = live_users([x.path for x in cands], view, launches, project, runtime, cache_root,
                                           now)
                    using = users.get(str(c.path)) or []
                    if using:
                        verdict = f"{why}, but the copy is still in use: " + "; ".join(u["why"] for u in using)
                        out["incidents"].append(f"{c.path}: {verdict}; kept")
                    elif c.owner["task"] not in settled:
                        verdict = "task settlement is unproven"
                    else:
                        c.reason = why
                else:
                    verdict = why
            if verdict:
                c.verdict = verdict
                out["rows"].append({"path": str(c.path), "kind": c.kind, "owner": c.owner.get("handle"),
                                    "task": c.owner.get("task"), "verdict": verdict, "removed": False})
                continue
            legacy = c.owner if "pid" not in c.owner else None
            row = backup_and_remove(c, project, runtime, cfg, apply=apply, now=now, proc=proc,
                                    settled=settled | {c.owner["task"]} if local else settled,
                                    cache_root=cache_root, allocator=allocator, legacy=legacy,
                                    lane_root=lane_root, keep_if=keep_if)
            if row.get("kept"):
                row["verdict"] = row["kept"]
            if row.get("incident"):
                out["incidents"].append(row["incident"])
            out["rows"].append(row)
        if apply:
            live_tasks = {r["task"] for r in owners.values()}
            state["terminalSince"] = {t: v for t, v in since.items() if t in live_tasks}
            live_handles = {str(r.get("handle") or "") for r in owners.values()}
            state["seenOn"] = {h: v for h, v in seen_on.items() if h in live_handles}
            state["vanished"] = sorted(h for h in vanished if h in live_handles)
            try:
                state_path.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
            except OSError:
                pass
    return out


def copies_line(cache_root: Path, runtime: Path, cfg: DiskConfig, *, now: float | None = None) -> str:
    """`guardian.py status`: copies live / removed today / dirt backed up today (MB)."""
    now = time.time() if now is None else now
    cands = discover(cache_root)
    wt = sum(1 for c in cands if c.kind == "worktree")
    clean = len(cands) - wt
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    removed = sum(1 for r in _jsonl(Path(runtime) / LOG_NAME)
                  if r.get("removed") and str(r.get("at") or "").startswith(today))
    dirt = 0
    try:
        for name in os.listdir(cfg.backup_root):
            if name.startswith(today):
                dirt += dir_size(Path(cfg.backup_root) / name)
    except OSError:
        pass
    owned = len(owned_records(runtime, cands))
    return (f"copies: {len(cands)} live (wt {wt}, clean {clean}; {owned} with an owner record) · removed today "
            f"{removed} · dirt backed up today {dirt / 1e6:.0f} MB")


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text or "").casefold()).strip("-")


def _same_path(left: object, right: object) -> bool:
    return bool(left) and bool(right) and _real(str(left)) == _real(str(right))


def orca_branch_names(path: Path, row: dict) -> set[str]:
    """The spellings a queue row or a lane script can name this worktree by (branch, tail, directory)."""
    branch = str(row.get("branch") or "")
    if branch.startswith("refs/heads/"):
        branch = branch[len("refs/heads/"):]
    names = {branch, branch.rsplit("/", 1)[-1], path.name}
    for prefix in ("fix/", "feat/", "content/", "integrate/", "review/", "research/", "tmp/", "release/",
                   "work/", "claude/"):
        if branch.startswith(prefix):
            names.add(branch[len(prefix):])
    return {name for name in names if len(name) >= 4}


def orca_branch_slugs(path: Path, row: dict) -> set[str]:
    """Slugs of a worktree's branch and directory name, the keys a queue row can name it by."""
    return {slug for slug in (_slug(name) for name in orca_branch_names(path, row)) if len(slug) >= 4}


def _names_value(slugs: set[str], value: str) -> bool:
    slug = _slug(value)
    if len(slug) < 4:
        return False
    return any(slug == one or slug.startswith(one + "-") or one.startswith(slug + "-") for one in slugs)


def live_queue_rows(project: Path, state_queue: dict | None = None) -> list[dict]:
    r"""WORKER_QUEUE rows that are live or pending (status not closed/failed), as the Guardian's state knows them."""
    state_queue = state_queue or {}
    rows = []
    for row in _jsonl(Path(project) / "work/agents/registers/WORKER_QUEUE.jsonl"):
        status = ((state_queue.get(str(row.get("id"))) or {}).get("status")
                  or row.get("status") or "pending")
        if status in ("closed", "failed"):
            continue
        rows.append(row)
    return rows


def queue_row_holds_branch(rows: list[dict], slugs: set[str]) -> dict | None:
    r"""A live/pending WORKER_QUEUE row whose ID names this worktree (or an explicit branch/worktree field)."""
    for row in rows:
        identity = re.sub(r"^\d{8}-", "", str(row.get("id") or ""))
        values = [identity, str(row.get("branch") or ""), str(row.get("worktree") or "")]
        if any(_names_value(slugs, value) for value in values if value):
            return row
    return None


def live_lane_scripts(proc: str = "/proc") -> list[dict]:
    """Running shell scripts that look like a Producer lane (H) gate: [{pid, script, text}].

    A lane script is a running ``*.sh`` whose name carries an ``h<number>`` step or the word ``lane``; its TEXT is
    read because the gate names the branches it merges inside the file. An unreadable ``/proc`` yields [] — the
    clean/pushed/agent/idle rules still keep a worktree the script would have held, and this never removes one.
    """
    found: list[dict] = []
    me = os.getpid()
    try:
        pids = [pid for pid in os.listdir(proc) if pid.isdigit() and int(pid) != me]
    except OSError:
        return found
    for pid in pids:
        base = os.path.join(proc, pid)
        try:
            raw = Path(base, "cmdline").read_bytes()
        except OSError:
            continue
        args = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
        try:
            cwd = os.readlink(os.path.join(base, "cwd"))
        except OSError:
            cwd = ""
        for arg in args:
            script = arg if os.path.isabs(arg) else (os.path.join(cwd, arg) if cwd else "")
            if not script or not script.endswith(".sh"):
                continue
            if not LANE_SCRIPT_RE.search(os.path.basename(script)):
                continue
            try:
                text = Path(script).read_text(encoding="utf-8", errors="replace")[:262144]
            except OSError:
                text = ""
            found.append({"pid": int(pid), "script": script, "text": text})
    return found


def lane_script_holds_branch(scripts: list[dict], names: set[str], path: Path) -> dict | None:
    """A live lane script whose file text names this worktree, or that runs from inside it."""
    for row in scripts:
        if _inside(Path(str(row.get("script") or "/nonexistent")), path):
            return row
        text = str(row.get("script") or "") + "\n" + str(row.get("text") or "")
        for name in names:
            if re.search(r"(?<![A-Za-z0-9_./])" + re.escape(name) + r"(?![A-Za-z0-9_./])", text, re.I):
                return row
    return None


def _git_call(git: Callable[..., tuple[int, str]] | None, path: Path, args: list[str]) -> tuple[int, str]:
    """One seam for the default ``_git(path, *args)`` and a fake ``git(path, args)`` in tests."""
    return git(path, args) if git is not None else _git(path, *args)


def _orca_wt_dirty(path: Path, git: Callable[..., tuple[int, str]] | None = None) -> list[str]:
    """The owner's clean test: ``git status --porcelain`` minus build output and ``*.tsbuildinfo``."""
    code, out = _git_call(git, path, ["status", "--porcelain"])
    if code != 0:
        return ["<git status failed>"]
    dirty = []
    for line in out.splitlines():
        if not line.strip():
            continue
        name = line[3:].strip().strip('"')
        if " -> " in name:                       # a rename shows both sides; judge the new one
            name = name.split(" -> ", 1)[1].strip().strip('"')
        parts = name.split("/")
        if any(part in BUILD_DIRS or part == "__pycache__" for part in parts):
            continue
        if TSBUILDINFO_RE.search(name):
            continue                          # tsconfig.tsbuildinfo alone counts as clean
        dirty.append(line)
    return dirty


def _orca_wt_pushed(path: Path, git: Callable[..., tuple[int, str]] | None = None) -> bool:
    r"""HEAD is safe elsewhere: contained in some origin branch, or landed in the local main branch."""
    code, out = _git_call(git, path, ["for-each-ref", "--format=%(refname)", "--contains", "HEAD",
                                      "refs/remotes/origin", *(f"refs/heads/{name}" for name in MAIN_BRANCHES)])
    return code == 0 and any((ref.startswith("refs/remotes/origin/") and ref != "refs/remotes/origin/HEAD")
                             or ref.removeprefix("refs/heads/") in MAIN_BRANCHES for ref in out.splitlines())


def _orca_wt_idle_seconds(path: Path, row: dict, now: float) -> float:
    """Seconds since the newest of: Orca's lastActivityAt, the top dir, git index/HEAD/reflog."""
    stamps: list[float] = []
    activity = row.get("lastActivityAt")
    if isinstance(activity, (int, float)) and activity > 0:
        stamps.append(float(activity) / (1000.0 if activity > 1e11 else 1.0))
    git_dir = _git_dir(path)
    probes = [path] + ([git_dir / "index", git_dir / "HEAD", git_dir / "logs" / "HEAD"] if git_dir else [])
    for probe in probes:
        try:
            stamps.append(probe.stat().st_mtime)
        except OSError:
            pass
    return now - max(stamps) if stamps else 0.0


def _orca_wt_size_mb(path: Path) -> int:
    try:
        return round(dir_size(path) / 1e6)
    except OSError:
        return 0


def _orca_wt_state(runtime: Path, rows: list[dict], now: float, root: Path) -> None:
    """The last pass, for `guardian.py status`: kept-with-dirt names, held and removed lanes, and when it ran."""
    kept = [row["name"] for row in rows if row.get("dirtyUnpushed") and not row.get("removed")]
    data = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "root": str(root),
            "held": [{"name": row["name"], "why": row["verdict"]} for row in rows if row.get("held")],
            "keptDirty": kept, "removed": [row["path"] for row in rows if row.get("removed")],
            "wouldRemove": [row["path"] for row in rows if not row.get("verdict") and not row.get("removed")]}
    try:
        runtime.mkdir(parents=True, exist_ok=True)
        (runtime / ORCA_WT_STATE).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


def orca_worktrees_line(runtime: Path) -> str:
    try:
        data = json.loads((Path(runtime) / ORCA_WT_STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "orca worktrees: no prune pass yet"
    if not isinstance(data, dict):
        return "orca worktrees: no prune pass yet"
    kept = [str(name) for name in data.get("keptDirty") or [] if name]
    line = f"orca worktrees: {len(kept)} kept with dirt"
    if kept:
        shown = ", ".join(kept[:4]) + (f" +{len(kept) - 4}" if len(kept) > 4 else "")
        line += f" ({shown})"
    held = [row for row in data.get("held") or [] if isinstance(row, dict)]
    if held:
        line += f" · {len(held)} settled but held: " + "; ".join(
            f"{row.get('name')} [{str(row.get('why'))[:90]}]" for row in held)
    would = [os.path.basename(str(path)) for path in data.get("wouldRemove") or []]
    if would:
        line += f" · {len(would)} settled, a dry run would remove: {', '.join(would)}"
    if data.get("at"):
        line += f" · last pass {data['at']}"
    return line


def _orca_remover(call_orca: Callable[..., dict]) -> Callable[[Path, dict], str]:
    """Remove a lane through Orca, so its sidebar entry and idle tabs go too."""
    def remove(path: Path, row: dict) -> str:
        argv = ("worktree", "rm", "--worktree", f"path:{path}")
        try:
            call_orca(*argv)
        except Exception:  # noqa: BLE001 - an open shell tab or build output can make Orca refuse the plain form
            try:
                call_orca(*argv, "--force")
                row["forced"] = True
            except Exception as exc:  # noqa: BLE001
                return f"orca worktree rm failed: {type(exc).__name__}"
        return "orca worktree rm left the path" if path.exists() else ""

    return remove


def orca_worktrees_pass(project: Path, runtime: Path, *, root: str | Path | None = None,
                        now: float | None = None, apply: bool = False,
                        orca: Callable[..., dict] | None = None, state_queue: dict | None = None,
                        git: Callable[..., tuple[int, str]] | None = None, proc: str = "/proc",
                        lane_scripts: Callable[[], list[dict]] | None = None, cfg: DiskConfig | None = None,
                        cache_root: Path = CACHE_ROOT) -> dict:
    r"""Removed ONLY when ALL hold: no terminal on it runs an agent; no process holds it; no live/pending WORKER_QUEUE
    row or live lane (H) script names its branch; ``git status --porcelain`` is clean except build output and
    ``*.tsbuildinfo``; HEAD is contained in some origin branch; and it has been idle for at least 2 h.
    A dirty or unpushed worktree is kept and counted for ``guardian.py status`` — never removed. A lane that passes
    these then goes through ``backup_and_remove`` as an age rule: a hidden edit, a repository inside, a process, a
    foreign or linked folder keeps it (listed as held); ignored files and reflog-only commits are saved. Removal is
    ``orca worktree rm``, with ``--force`` when the plain form refuses. Every removal is one row in
    ``.runtime/disk_guard.jsonl``. Any unreadable Orca answer skips the whole pass (fail closed).

    Returns {"error": "" | why nothing was judged, "rows": [...], "removed": [paths], "keptDirty": [names]}."""
    now = time.time() if now is None else now
    root = Path(root or ORCA_WT_ROOT)
    call_orca = orca or _orca_default
    out: dict = {"error": "", "rows": [], "removed": [], "keptDirty": []}
    try:
        listing = _result(call_orca("worktree", "list"))
    except Exception as exc:  # noqa: BLE001 - unreadable = judge nothing
        out["error"] = f"worktree list unverifiable: {type(exc).__name__}"
        return out
    worktrees = listing.get("worktrees")
    if not isinstance(worktrees, list):
        out["error"] = "worktree list has no worktrees array"
        return out
    candidates: list[tuple[Path, dict]] = []
    for row in worktrees:
        if not isinstance(row, dict) or row.get("isMainWorktree"):
            continue
        text = str(row.get("path") or "")
        if not text:
            continue
        path = Path(text)
        # Only DIRECT children of this project's Orca workspace: never the main tree, never another project.
        if _real(path.parent) != _real(root) or _real(path) == _real(project):
            continue
        candidates.append((path, row))
    if not candidates:
        _orca_wt_state(runtime, [], now, root)
        return out
    try:
        terminals = _result(call_orca("terminal", "list", "--limit", "5000")).get("terminals")
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"terminal list unverifiable: nothing is removed this pass ({type(exc).__name__})"
        return out
    if not isinstance(terminals, list):
        out["error"] = "terminal list has no terminals array: nothing is removed this pass"
        return out
    queue_rows = live_queue_rows(project, state_queue)
    scripts = lane_scripts() if lane_scripts else live_lane_scripts(proc)
    locked = locked_worktrees(project)
    claims = AgeClaims(runtime, call_orca, project=project, cache_root=cache_root, idle_shells=True)
    for path, row in candidates:
        slugs = orca_branch_slugs(path, row)
        names = orca_branch_names(path, row)
        verdict, dirty_unpushed = "", False
        agents = [str(t.get("handle") or "?") for t in terminals
                  if isinstance(t, dict) and t.get("agentIdentity")
                  and _same_path(t.get("worktreePath"), path)]
        queue_row = queue_row_holds_branch(queue_rows, slugs)
        lane = lane_script_holds_branch(scripts, names, path)
        if agents:
            verdict = f"a terminal runs an agent ({agents[0]})"
        elif _real(str(path)) in locked:
            verdict = LOCKED_KEPT
        elif not (path / ".git").exists():
            verdict = "not a git worktree"
        elif queue_row is not None:
            verdict = f"WORKER_QUEUE row {queue_row.get('id') or '?'} is live/pending"
        elif lane is not None:
            verdict = f"live lane H script {os.path.basename(str(lane.get('script') or '?'))} (pid {lane.get('pid')})"
        else:
            dirty = _orca_wt_dirty(path, git)
            if dirty:
                verdict = f"uncommitted changes ({len(dirty)}): {dirty[0][:60]}"
                dirty_unpushed = True
            elif not _orca_wt_pushed(path, git):
                verdict = "HEAD is in no origin branch (unpushed)"
                dirty_unpushed = True
            else:
                idle = _orca_wt_idle_seconds(path, row, now)
                if idle < ORCA_WT_IDLE_SECONDS:
                    verdict = f"idle {int(idle // 60)} min (< {int(ORCA_WT_IDLE_SECONDS // 60)})"
        reason = "clean, pushed, idle >= 2 h, no agent/queue/lane"
        done: dict = {}
        if not verdict:
            # The parent is resolved, the lane is not: a lane that is itself a link stays held.
            tree = Candidate(path=Path(_real(path.parent)) / path.name, kind=ORCA_WT_KIND, git=True, reason=reason)
            done = backup_and_remove(
                tree, project, runtime, cfg or DiskConfig(), apply=apply, now=now, proc=proc, aged=True,
                lane_root=root, claims=claims, pass_name="orca", cache_root=cache_root,
                pushed=lambda lane_path: _orca_wt_pushed(lane_path, git), remover=_orca_remover(call_orca),
                extra={"branch": str(row.get("branch") or ""), "forced": False})
            if not (done.get("removed") or done.get("would")):
                verdict = done.get("kept") or done.get("error") or "removal failed"
        result = {"path": str(path), "name": path.name, "branch": str(row.get("branch") or ""),
                  "verdict": verdict, "reason": "" if verdict else reason, "dirtyUnpushed": dirty_unpushed,
                  "held": bool(done and verdict), "removed": bool(done.get("removed")),
                  "sizeMb": done.get("sizeMb", 0)}
        out["rows"].append(result)
        if result["removed"]:
            out["removed"].append(str(path))
        if dirty_unpushed:
            out["keptDirty"].append(path.name)
    _orca_wt_state(runtime, out["rows"], now, root)
    return out


MERGED_BRANCH_KIND = "merged-branch"
MERGED_BRANCH_IDLE_SECONDS = 2 * 3600.0         # a ref touched this recently may be a lane that just started
MERGED_BRANCH_STATE = "branch_hygiene.json"     # last pass, for `guardian.py status`
MERGED_BRANCH_KEEP_PREFIXES = ("backup/",)
WORKTREE_CAP = 30


def _checked_out_branches(project: Path, git: Callable[..., tuple[int, str]] | None = None) -> tuple[set[str], int]:
    """Branches any worktree has checked out (never deleted) and the number of worktrees (main included)."""
    code, out = _git_call(git, project, ["worktree", "list", "--porcelain"])
    if code != 0:
        raise RuntimeError("git worktree list failed")
    names, count = set(), 0
    for line in out.splitlines():
        if line.startswith("worktree "):
            count += 1
        elif line.startswith("branch refs/heads/"):
            names.add(line[len("branch refs/heads/"):].strip())
    return names, count


def _git_common_dir(project: Path) -> Path | None:
    code, out = _git(project, "rev-parse", "--git-common-dir")
    base = Path(out.strip()) if code == 0 and out.strip() else None
    if base is not None and not base.is_absolute():
        base = Path(project) / base
    return base


def _ref_touched_at(base: Path | None, branch: str, fallback: float) -> float:
    """When the branch ref last moved: its reflog file's mtime (creation counts), else the tip's commit time."""
    if base is not None:
        try:
            return (base / "logs" / "refs" / "heads" / branch).stat().st_mtime
        except OSError:
            pass
    return fallback


def merged_branches_pass(project: Path, runtime: Path, *, now: float | None = None, apply: bool = False,
                         remote: bool = False, git: Callable[..., tuple[int, str]] | None = None,
                         touched: Callable[[str, float], float] | None = None,
                         push: Callable[[list[tuple[str, str]]], tuple[int, str]] | None = None) -> dict:
    r"""A branch is deleted only when ALL hold: its tip is an ancestor of the main branch (``--merged``: no commit is
    lost, the name is the only thing that goes); it is not ``main``, ``master`` nor ``backup/*``; no worktree has it
    checked out; its ref has not moved for 2 h. Deletion is ``git update-ref -d <ref> <sha>`` (refuses if the
    ref moved meanwhile). Each deletion is one ``"kind": "merged-branch"`` row (branch + sha) in
    ``.runtime/disk_guard.jsonl``, so ``git branch <name> <sha>`` restores it.
    An origin twin is deleted only if its tip is an ancestor of the main branch of origin (lossless on the
    remote too), with ``--force-with-lease`` on that tip. Any unreadable git answer judges nothing.

    Returns {"error", "rows": [{branch, sha, verdict, removed}], "deleted": [...], "remoteDeleted": [...],
    "worktrees": N, "cap": WORKTREE_CAP}."""
    now = time.time() if now is None else now
    out: dict = {"error": "", "rows": [], "deleted": [], "remoteDeleted": [], "worktrees": 0, "cap": WORKTREE_CAP}
    project = Path(project)
    try:
        checked_out, out["worktrees"] = _checked_out_branches(project, git)
    except RuntimeError as exc:
        out["error"] = str(exc)
        return out
    base = main_branch(project, git=git)
    if not base:
        out["error"] = f"no branch called {' or '.join(MAIN_BRANCHES)}"
        return out
    code, listing = _git_call(git, project, ["for-each-ref", "--merged", f"refs/heads/{base}",
                                             "--format=%(refname:short) %(objectname) %(committerdate:unix)",
                                             "refs/heads"])
    if code != 0:
        out["error"] = "git for-each-ref --merged failed"
        return out
    if touched is None:
        common = _git_common_dir(project)
        touched = lambda name, fallback: _ref_touched_at(common, name, fallback)  # noqa: E731
    when = touched
    for line in listing.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        name, sha = parts[0], parts[1]
        try:
            committed = float(parts[2]) if len(parts) > 2 else 0.0
        except ValueError:
            committed = 0.0
        verdict = ""
        if name in MAIN_BRANCHES:
            verdict = "main branch"
        elif name.startswith(MERGED_BRANCH_KEEP_PREFIXES):
            verdict = "backup branch"
        elif name in checked_out:
            verdict = "checked out in a worktree"
        else:
            idle = now - when(name, committed)
            if idle < MERGED_BRANCH_IDLE_SECONDS:
                verdict = f"ref moved {int(idle // 60)} min ago (< {int(MERGED_BRANCH_IDLE_SECONDS // 60)})"
        removed = False
        if not verdict and apply:
            rc, _ = _git_call(git, project, ["update-ref", "-d", f"refs/heads/{name}", sha])
            removed = rc == 0
            if not removed:
                verdict = "update-ref -d refused (the ref moved)"
            log_removal(runtime, {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                                  "kind": MERGED_BRANCH_KIND, "branch": name, "sha": sha, "path": "",
                                  "reason": f"merged into {base}, not checked out, idle >= 2 h",
                                  "applied": True, "removed": removed})
        row = {"branch": name, "sha": sha, "verdict": verdict, "removed": removed}
        out["rows"].append(row)
        if removed:
            out["deleted"].append(name)
    if apply and remote and out["deleted"]:
        twins: list[tuple[str, str]] = []
        remote_base = main_branch(project, "refs/remotes/origin", git)
        for name in out["deleted"]:
            rc, tip = _git_call(git, project, ["rev-parse", "-q", "--verify", f"refs/remotes/origin/{name}"])
            tip = tip.strip()
            if rc != 0 or not tip:
                continue
            rc, _ = _git_call(git, project, ["merge-base", "--is-ancestor", tip, f"refs/remotes/origin/{remote_base}"])
            if remote_base and rc == 0:
                twins.append((name, tip))
        if twins:
            rc, _ = (push or (lambda rows: _push_delete(project, rows)))(twins)
            if rc == 0:
                out["remoteDeleted"] = [name for name, _ in twins]
            for name, tip in twins:
                log_removal(runtime, {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                                      "kind": MERGED_BRANCH_KIND, "branch": f"origin/{name}", "sha": tip, "path": "",
                                      "reason": f"origin twin, tip in origin/{remote_base}", "applied": True,
                                      "removed": rc == 0})
    _merged_branch_state(runtime, out, now)
    return out


def _push_delete(project: Path, rows: list[tuple[str, str]], timeout: float = 180) -> tuple[int, str]:
    """Delete origin branches with a lease on the tip we judged; never prompts (no keyring dialog)."""
    argv = ["git", "-C", str(project), "push", "--porcelain", "origin"]
    argv += [f"--force-with-lease=refs/heads/{name}:{tip}" for name, tip in rows]
    argv += [f":refs/heads/{name}" for name, _ in rows]
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError):
        return 1, ""
    return done.returncode, done.stdout


def _merged_branch_state(runtime: Path, out: dict, now: float) -> None:
    data = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "mergedLeft": sum(1 for row in out["rows"] if row["branch"] not in MAIN_BRANCHES and not row["removed"]),
            "deleted": len(out["deleted"]), "remoteDeleted": len(out["remoteDeleted"]),
            "worktrees": out["worktrees"], "cap": out["cap"]}
    try:
        runtime.mkdir(parents=True, exist_ok=True)
        (runtime / MERGED_BRANCH_STATE).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


def branch_hygiene_line(runtime: Path) -> str:
    try:
        data = json.loads((Path(runtime) / MERGED_BRANCH_STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "branches: no hygiene pass yet"
    if not isinstance(data, dict):
        return "branches: no hygiene pass yet"
    count, cap = int(data.get("worktrees") or 0), int(data.get("cap") or WORKTREE_CAP)
    line = (f"branches: {int(data.get('mergedLeft') or 0)} merged left (kept: checked out/backup/fresh), "
            f"last pass deleted {int(data.get('deleted') or 0)} + {int(data.get('remoteDeleted') or 0)} origin"
            f" · worktrees {count}/{cap}" + (" OVER CAP" if count > cap else ""))
    if data.get("at"):
        line += f" · {data['at']}"
    return line


STRAY_IDLE_SECONDS = 3 * 3600
NESTED_DIRS = (".runtime", ".cache")


def nested_linked_worktree(path: Path, project: Path) -> bool:
    """True for a LINKED worktree (``.git`` is a file) under the main tree's ``.runtime/`` or ``.cache/``: a separate
    tree that only lives inside the main one, never the main tree itself nor any tracked part of it."""
    p, main = _real(path), _real(project).rstrip(os.sep)
    if not any(p.startswith(main + os.sep + d + os.sep) for d in NESTED_DIRS):
        return False
    return (Path(p) / ".git").is_file()


def _same_fs(a: str | Path, b: str | Path) -> bool:
    """Same filesystem by its block totals (btrfs subvolumes, e.g. /tmp here, differ in st_dev but share space)."""
    try:
        x, y = os.statvfs(a), os.statvfs(b)
    except OSError:
        return False
    return (x.f_blocks, x.f_frsize) == (y.f_blocks, y.f_frsize)


def _registered_worktrees(project: Path) -> list[tuple[Path, str]]:
    """(path, branch) of every linked worktree ``git worktree list --porcelain`` knows, the main tree excluded."""
    code, out = _git(project, "worktree", "list", "--porcelain", timeout=120)
    if code != 0:
        return []
    rows: list[tuple[Path, str]] = []
    path, branch = None, ""
    for line in out.splitlines() + [""]:
        if line.startswith("worktree "):
            path, branch = Path(line[9:].strip()), ""
        elif line.startswith("branch "):
            branch = line[7:].strip().removeprefix("refs/heads/")
        elif not line.strip() and path is not None:
            rows.append((path, branch))
            path = None
    return rows[1:] if rows and _real(rows[0][0]) == _real(project) else rows


def stray_worktrees_pass(cache_root: Path, project: Path, runtime: Path, cfg: DiskConfig, *, apply: bool,
                         now: float | None = None, state_queue: dict | None = None, proc: str = "/proc",
                         idle_seconds: float = STRAY_IDLE_SECONDS, orca: Callable[..., dict] | None = None) -> dict:
    now = time.time() if now is None else now
    out: dict = {"rows": [], "incidents": []}
    from scratch_allocator import ALLOCATION_ROOT

    guarded = [_real(cache_root / name) for name in ("wt", "clean", "serve", ALLOCATION_ROOT)]
    _n, live_src = live_increment(cache_root)
    queue_text = queue_live_text(project, state_queue)
    claims = AgeClaims(runtime, orca, project=project, cache_root=cache_root)
    for path, branch in _registered_worktrees(project):
        real = _real(path)
        if not os.path.isdir(real) or any(real == g or real.startswith(g + os.sep) for g in guarded):
            continue
        if not _same_fs(real, cache_root):
            continue
        c = Candidate(path=Path(real), kind="stray", git=True)
        row = {"path": real, "branch": branch, "removed": False, "verdict": ""}
        words = {w.lower() for w in (c.path.name, branch) if w}
        nested = nested_linked_worktree(c.path, project)
        if not nested and protected_reason(c.path, project):
            row["verdict"] = protected_reason(c.path, project)
        elif _is_live_source(c.path, live_src):
            row["verdict"] = "the live build came from it"
        elif os.path.lexists(c.path / WORKER_ALLOCATION_MARKER):
            row["verdict"] = ALLOCATED_KEPT
        elif any(re.search(r"(?<![a-z0-9_-])" + re.escape(w) + r"(?![a-z0-9_./-])", queue_text) for w in words):
            row["verdict"] = "a live WORKER_QUEUE row names it"
        else:
            held = busy_paths([c.path], proc)
            if held:
                row["verdict"] = f"busy: pid {held[str(c.path)]} holds it"
        if not row["verdict"]:
            c.mtime = _newest_mtime(c.path, _git_dir(c.path))
            if now - c.mtime < idle_seconds:
                row["verdict"] = f"changed {int((now - c.mtime) // 60)} min ago (< {int(idle_seconds // 60)})"
        if row["verdict"]:
            out["rows"].append(row)
            continue
        c.reason = f"stray worktree idle {int((now - c.mtime) // 3600)} h"
        done = backup_and_remove(c, project, runtime, cfg, apply=apply, now=now, proc=proc, allow_nested=nested,
                                 pass_name="stray", cache_root=cache_root, aged=True, claims=claims)
        row.update({k: v for k, v in done.items() if k not in ("path",)})
        if done.get("kept"):
            row["verdict"] = done["kept"]
        if done.get("incident"):
            out["incidents"].append(done["incident"])
        out["rows"].append(row)
    return out


def state_line(cache_root: Path, runtime: Path, cfg: DiskConfig) -> str:
    free = free_gb(cache_root)
    level = ("STOP-LAUNCH" if free < cfg.stop_launch_below_gb else "WARN" if free < cfg.warn_below_gb
             else "PRUNE" if free < cfg.prune_below_gb else "ok")
    last = ""
    try:
        rows = [json.loads(l) for l in (runtime / LOG_NAME).read_text(encoding="utf-8").splitlines() if l.strip()]
        if rows:
            last = f"; last prune {rows[-1].get('at')} {rows[-1].get('path')} ({rows[-1].get('sizeMb')} MB)"
    except (OSError, ValueError):
        pass
    return (f"disk: {free:g} GB free ({level}; prune <{cfg.prune_below_gb:g}, stop-launch <"
            f"{cfg.stop_launch_below_gb:g}, warn <{cfg.warn_below_gb:g}){last}")


def launch_block_reason(free: float, cfg: DiskConfig) -> str:
    """Non-empty = the Guardian launches no new worker."""
    if cfg.stop_launch_below_gb and free < cfg.stop_launch_below_gb:
        return f"free disk {free:g} GB < {cfg.stop_launch_below_gb:g} GB"
    return ""


def lane_drive(cfg: DiskConfig, lane_root: str | Path | None = None) -> tuple[float | None, str]:
    """(free GB of the drive that holds the Orca lanes and the dirt backups, alarm text). "" = no alarm."""
    if not cfg.lane_warn_below_gb:
        return None, ""
    root = Path(lane_root or ORCA_WT_ROOT)
    try:
        if not root.is_dir():
            return None, f"Orca lane drive: {root} is not there (drive not mounted?)"
        free = free_gb(root)
    except OSError as exc:
        return None, f"Orca lane drive: {root} is unreadable ({type(exc).__name__})"
    if free >= cfg.lane_warn_below_gb:
        return free, ""
    return free, (f"Orca lane drive: {free:g} GB free < {cfg.lane_warn_below_gb:g} GB (lanes and dirt backups share "
                  f"it; see `guardian.py status`, line «orca worktrees»)")


def guard_tick(cache_root: Path, project: Path, runtime: Path, cfg: DiskConfig, *, state_queue: dict | None = None,
               now: float | None = None, apply: bool = True, orca: Callable[..., dict] | None = None,
               proc: str = "/proc", lane_root: str | Path | None = None) -> dict:
    """What the Guardian runs each tick. Returns {free, block, warn, laneFree, laneWarn, removed: [v1 rows],
    owner: [owner-pass rows], incidents: [text], plan}. The owner pass runs EVERY tick (not only below the prune line): a copy whose owner's
    job is over goes at once; the v1 rule still needs free space below ``prune_below_gb``."""
    out: dict = {"removed": [], "plan": None, "owner": [], "incidents": []}
    if cfg.owner_pass:
        try:
            done = owner_pass(cache_root, project, runtime, cfg, apply=apply, now=now, orca=orca, proc=proc,
                              lane_root=lane_root)
        except Exception as exc:  # noqa: BLE001 - the v1 rule and the launch gate still run
            done = {"rows": [], "incidents": [f"owner pass failed: {type(exc).__name__}: {exc}"[:200]]}
        out["owner"], out["incidents"] = done["rows"], list(done["incidents"])
    free = free_gb(cache_root)
    out.update(free=free, block=launch_block_reason(free, cfg), warn=bool(cfg.warn_below_gb and free < cfg.warn_below_gb))
    if cfg.prune_below_gb and free < cfg.prune_below_gb:
        plan = make_plan(cache_root, project, now=now, state_queue=state_queue, proc=proc, runtime=runtime)
        out["plan"] = plan
        out["removed"] = prune(plan, cache_root, project, runtime, cfg, apply=apply, now=now, proc=proc,
                               incidents=out["incidents"], orca=orca)
        if apply:
            out["free"] = free_gb(cache_root)
            out["block"] = launch_block_reason(out["free"], cfg)
            out["warn"] = bool(cfg.warn_below_gb and out["free"] < cfg.warn_below_gb)
    out["laneFree"], out["laneWarn"] = lane_drive(cfg, lane_root)
    return out


def print_owner_pass(done: dict, apply: bool) -> None:
    rows = done["rows"]
    gone = [r for r in rows if not r.get("verdict")]
    print(f"owner pass ({'apply' if apply else 'dry-run'}): {len(rows)} owned cop{'y' if len(rows) == 1 else 'ies'}; "
          f"{'removed' if apply else 'would remove'} {sum(1 for r in gone if r.get('removed') or r.get('would'))}"
          + (f"; skipped: {done['skipped']}" if done.get("skipped") else ""))
    for r in rows:
        if r.get("verdict"):
            print(f"  keep         {r['path']}  [{r['verdict']}]")
            continue
        extra = ", ".join(x for x in (("unpushed -> backup ref" if r.get("unpushed") else ""),
                                      (f"dirty -> patch {r.get('patchBytes', 0)} B + {r.get('untracked', 0)} untracked"
                                       if r.get("dirty") else "")) if x)
        verb = "REMOVED" if r.get("removed") else "WOULD REMOVE" if r.get("would") else "NOT removed"
        print(f"  {verb:12} {r.get('sizeMb', 0):6} MB {r['path']}  [{r.get('reason')}]" + (f" ({extra})" if extra else ""))
    for text in done["incidents"]:
        print(f"  INCIDENT {text}")
    for path in done.get("backupsPruned") or []:
        print(f"  pruned old backup {path}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="list only (the default)")
    ap.add_argument("--apply", action="store_true", help="really remove (still only below the prune threshold)")
    ap.add_argument("--force-list", action="store_true", help="plan even when free space is above the threshold")
    ap.add_argument("--owner-pass", action="store_true", help="run only the DISK-GUARD-2 owner pass")
    ap.add_argument("--handle", default="", help="owner pass: only the copies born in this terminal handle")
    ap.add_argument("--orca-worktrees", action="store_true", help="run only the Orca lane-worktree pass")
    ap.add_argument("--orca-root", default=ORCA_WT_ROOT, help="the Orca workspace dir to judge (direct children only)")
    ap.add_argument("--stray", action="store_true", help="run only the stray-worktree pass")
    ap.add_argument("--merged-branches", action="store_true",
                    help="run only the merged-branch pass (local; add --remote for origin twins)")
    ap.add_argument("--remote", action="store_true", help="--merged-branches: also delete origin twins the main branch of origin holds")
    ap.add_argument("--restore", nargs=2, metavar=("BACKUP", "CHECKOUT"),
                    help="put a removal backup onto a fresh checkout of the HEAD its HEAD.txt names")
    ap.add_argument("--cache-root", default=str(CACHE_ROOT))
    ap.add_argument("--project", default=str(Path(__file__).resolve().parent.parent))
    args = ap.parse_args(argv)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    if args.restore:
        try:
            skipped = restore_backup(Path(args.restore[0]), Path(args.restore[1]))
        except (OSError, tarfile.TarError) as exc:
            print(f"restore failed: {exc}")
            return 1
        if skipped:  # a partial restore: the rest came back, but a script reading the exit code must see the gap
            print(f"restored {args.restore[0]} onto {args.restore[1]} except {len(skipped)} path(s); exit 1")
            return 1
        print(f"restored {args.restore[0]} onto {args.restore[1]}")
        return 0
    cache_root, project = Path(args.cache_root), Path(args.project)
    cfg = DiskConfig()
    try:
        import guardian
        cfg = guardian.load_config(project).disk
    except Exception:  # noqa: BLE001 - the tool works with defaults too
        pass
    runtime = project / ".runtime"
    apply = args.apply and not args.dry_run
    if args.orca_worktrees:
        try:
            saved = json.loads((runtime / "guardian-state.json").read_text(encoding="utf-8")).get("queue")
        except (OSError, ValueError):
            saved = None
        done = orca_worktrees_pass(project, runtime, root=args.orca_root, apply=apply, state_queue=saved, cfg=cfg,
                                   cache_root=cache_root)
        if done["error"]:
            print(f"orca worktrees: {done['error']}")
            return 0
        print(f"orca worktrees ({'apply' if apply else 'dry-run'}): {len(done['rows'])} worktree(s); "
              f"{'removed' if apply else 'would remove'} {len(done['removed']) if apply else sum(1 for r in done['rows'] if not r['verdict'])}; "
              f"{len(done['keptDirty'])} kept with dirt")
        for row in done["rows"]:
            verb = "REMOVED" if row["removed"] else ("WOULD REMOVE" if not row["verdict"] else "keep")
            print(f"  {verb:12} {row['name']:40} {'[' + row['verdict'] + ']' if row['verdict'] else '[' + row['reason'] + ']'}")
        print(orca_worktrees_line(runtime))
        if warn := lane_drive(cfg, args.orca_root)[1]:
            print(warn)
        return 0
    if args.merged_branches:
        done = merged_branches_pass(project, runtime, apply=apply, remote=args.remote)
        if done["error"]:
            print(f"branches: {done['error']}")
            return 0
        gone = [r for r in done["rows"] if not r["verdict"]]
        print(f"merged branches ({'apply' if apply else 'dry-run'}): {len(done['rows'])} merged; "
              f"{'deleted' if apply else 'would delete'} {len(done['deleted']) if apply else len(gone)}"
              + (f"; origin twins deleted {len(done['remoteDeleted'])}" if apply and args.remote else ""))
        for r in done["rows"]:
            if r["verdict"] and r["branch"] not in MAIN_BRANCHES:
                print(f"  keep         {r['branch']}  [{r['verdict']}]")
        print(branch_hygiene_line(runtime))
        return 0
    if args.stray:
        try:
            saved = json.loads((runtime / "guardian-state.json").read_text(encoding="utf-8")).get("queue")
        except (OSError, ValueError):
            saved = None
        done = stray_worktrees_pass(cache_root, project, runtime, cfg, apply=apply, state_queue=saved)
        gone = [r for r in done["rows"] if not r["verdict"]]
        print(f"stray worktrees ({'apply' if apply else 'dry-run'}): {len(done['rows'])} judged; "
              f"{'removed' if apply else 'would remove'} {len(gone)}, {sum(r.get('sizeMb', 0) for r in gone)} MB")
        for r in done["rows"]:
            verb = ("REMOVED" if r.get("removed") else "NOT removed") if not r["verdict"] and apply else \
                ("WOULD REMOVE" if not r["verdict"] else "keep")
            extra = (" unpushed->" + r["backupRef"]) if r.get("backupRef") else ""
            extra += (" dirt->" + r["backup"]) if r.get("backup") else ""
            print(f"  {verb:12} {r.get('sizeMb', 0):6} MB {r['path']}  [{r['verdict'] or r.get('reason', '')}]{extra}")
        for text in done["incidents"]:
            print(f"  INCIDENT {text}")
        return 0
    if args.owner_pass or args.handle:
        done = owner_pass(cache_root, project, runtime, cfg, apply=apply, only_handle=args.handle or None)
        print_owner_pass(done, apply)
        if apply:
            for text in done["incidents"]:
                log_removal(runtime, {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "incident": text,
                                      "pass": "owner", "removed": False, "path": ""})
        return 0
    print(state_line(cache_root, runtime, cfg))
    print(copies_line(cache_root, runtime, cfg))
    print_owner_pass(owner_pass(cache_root, project, runtime, cfg, apply=False), False)
    try:
        saved = json.loads((runtime / "guardian-state.json").read_text(encoding="utf-8")).get("queue")
    except (OSError, ValueError):
        saved = None
    plan = make_plan(cache_root, project, state_queue=saved, runtime=runtime)
    print("v1 rule (copies without an owner record):")
    if not args.force_list and plan.free_gb >= cfg.prune_below_gb:
        print(f"free {plan.free_gb:g} GB >= prune threshold {cfg.prune_below_gb:g} GB: nothing would be removed.")
    print(f"candidates: {len(plan.candidates)}; removable {len(plan.removable)}; kept {len(plan.kept)}")
    for c in plan.removable:
        print(f"  WOULD REMOVE {c.size / 1e6:8.0f} MB  {c.path}  [{c.reason}]")
    for c in plan.kept:
        print(f"  keep         {c.path.name}  [{c.verdict}]")
    if plan.free_gb < cfg.prune_below_gb or args.force_list:
        held: list[str] = []
        rows = prune(plan, cache_root, project, runtime, cfg, apply=apply, incidents=held)
        print(f"{'removed' if apply else 'dry-run: would remove'} {len(rows)} path(s), "
              f"{sum(r.get('sizeMb', 0) for r in rows)} MB")
        for text in held:
            print(f"  held         {text}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
