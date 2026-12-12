#!/usr/bin/env python3
r"""project clean copy: one tool for the `git archive` copy every lane makes for proofs and gates.

python3 tools/clean_copy.py make <dest|name> [--rev HEAD] [--with-reports] [--allow-ram] [--copy-media]
python3 tools/clean_copy.py worktree <dest|name> [--rev HEAD] [--branch BRANCH]
python3 tools/clean_copy.py inventory
python3 tools/clean_copy.py refresh <dest|name> --rev <sha>
python3 tools/clean_copy.py release <dest|name> [--apply]
python3 tools/clean_copy.py reap [--apply]

Importable: make, refresh, release, remove, check_dest, ram_backed, resolve_dest, report_refs, main(argv)."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ignore_list  # noqa: E402  (tools/worker_copy_ignore.txt: the one ignore list)
import scratch_allocator

HOME = os.path.expanduser("~")
MAIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLEAN_ROOT = os.path.join(HOME, ".cache", "producer-suite", "clean")
MARKER = ".clean_copy.json"
REPORTS = "work/agents/reports/"
REF_ROOTS = ("tests", "tools", "packages", "packages")
REF_RE = re.compile(r"work/agents/reports/[A-Za-z0-9_./-]+")
MEDIA = ignore_list.report_media_exts()  # from tools/worker_copy_ignore.txt, not a second copy
RAM_PREFIXES = ("/tmp", "/dev/shm")
RAM_FS = {"tmpfs", "ramfs"}
LINKS = ("packages/web/node_modules", "packages/core/node_modules")
OWN_DIRS = ("packages/web/node_modules", "packages/core/node_modules")  # a real folder in the copy, one link per entry
WORKSPACE_SCOPE = "@workspace"
WORKSPACE_PACKAGES = {"core": "packages/core", "web": "packages/web"}          # each resolves to the COPY's own folder
TOOL_CACHES = frozenset({".vite", ".vite-temp", ".vitest-cache", ".cache"})  # a tool writes these: never shared
LIVE_STATE = "data/state"                                         # live user data: never linked into a copy
OLD_STATE_LINKS = ()
CHUNK = 400
MEDIA_DIR = "media"
FICLONE = 0x40049409  # linux/fs.h _IOW(0x94, 9, int): clone the extents of one file into another
FIDEDUPERANGE = 0xC0189436  # linux/fs.h: share extents only when the kernel confirms equal bytes
BTRFS_IOC_FS_INFO = 0x8400941f  # linux/btrfs.h: 1024-byte btrfs_ioctl_fs_info_args
SHARE_MIN_BYTES = 64 * 1024
DEDUPE_CHUNK_BYTES = 16 * 1024 * 1024
SHARE_LOCK = os.path.join(HOME, ".cache", "producer-suite", "worktree-share.lock")


Refused = scratch_allocator.Refused


# ------------------------------------------------------------------ helpers
def _git(main: str, *args: str, binary: bool = False):
    env = scratch_allocator.git_env()
    r = subprocess.run(["git", *args], cwd=main, capture_output=True, env=dict(env, GIT_OPTIONAL_LOCKS="0"))
    if r.returncode != 0:
        raise Refused(f"git {' '.join(args[:3])} failed: {r.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return r.stdout if binary else r.stdout.decode("utf-8", "replace")


def _rev(main: str, rev: str) -> str:
    return _git(main, "rev-parse", "--verify", rev + "^{commit}").strip()


def _extract(main: str, sha: str, dest: str, pathspec: list[str]) -> None:
    """`git archive <sha> -- <pathspec> | tar -x -C dest`, in chunks so a long path list fits one command line."""
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    for i in range(0, len(pathspec), CHUNK):
        part = pathspec[i:i + CHUNK]
        ga = subprocess.Popen(["git", "archive", "--format=tar", sha, "--", *part], cwd=main, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        tar = subprocess.run(["tar", "-x", "-C", dest], stdin=ga.stdout, capture_output=True)
        ga.stdout.close()
        err = ga.stderr.read().decode("utf-8", "replace")
        if ga.wait() != 0 or tar.returncode != 0:
            raise Refused(f"git archive | tar failed: {err.strip()[:300]} {tar.stderr.decode('utf-8', 'replace')[:300]}")


def _diff_rows(main: str, old: str, new: str) -> list[tuple[str, str]]:
    """`git diff --name-status -z --no-renames old new` as (status, path) rows.

    `-z` is load-bearing: without it a non-ASCII name comes back C-quoted (`"work/\\320\\224..."`), and that
    quote string is no path at all — `git archive -- '<quoted>'` exits 128. Bytes and `os.fsdecode` keep a
    name git can print exactly as bytes git will accept again (no utf-8/replace mangling)."""
    raw = _git(main, "diff", "--name-status", "--no-renames", "-z", old, new, binary=True)
    parts = raw.split(b"\0")
    rows = []
    for i in range(0, len(parts) - 1, 2):
        if parts[i]:
            rows.append((os.fsdecode(parts[i]), os.fsdecode(parts[i + 1])))
    return rows


def _du(path: str) -> int:
    try:
        return int(subprocess.run(["du", "-sk", path], capture_output=True, text=True).stdout.split()[0]) * 1024
    except Exception:
        return 0


def resolve_dest(dest: str) -> str:
    root = scratch_allocator.SUITE / scratch_allocator.ALLOCATION_ROOT
    return dest if os.sep in dest else str(root / dest)


def _mounts() -> list[tuple[str, str]]:
    out = []
    try:
        with open("/proc/mounts", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 3:
                    out.append((parts[1].replace("\\040", " "), parts[2]))
    except OSError:
        pass
    return out


def ram_backed(path: str) -> bool:
    """True when `path` would live in RAM: under /tmp or /dev/shm, or on a tmpfs/ramfs mount."""
    rp = os.path.realpath(os.path.abspath(path))
    for pre in RAM_PREFIXES:
        if rp == pre or rp.startswith(pre + "/") or os.path.abspath(path).startswith(pre + "/"):
            return True
    best, fstype = "", ""
    for mnt, fs in _mounts():
        if (rp == mnt or rp.startswith(mnt.rstrip("/") + "/")) and len(mnt) > len(best):
            best, fstype = mnt, fs
    return fstype in RAM_FS


def check_dest(dest: str, *, allow_ram: bool) -> str:
    dest = os.path.abspath(dest)
    if ram_backed(dest) and not allow_ram:
        raise Refused(f"{dest} is in RAM (/tmp, /dev/shm or tmpfs); use the default `make <name>` "
                      "or pass --allow-ram")
    return dest


def report_refs(main: str, sha: str) -> list[str]:
    """Tracked report MEDIA files that a tracked test/tool/app/package names literally at `sha`."""
    r = subprocess.run(["git", "grep", "-ohE", REF_RE.pattern, sha, "--", *REF_ROOTS], cwd=main,
                       capture_output=True, text=True, env=dict(os.environ, GIT_OPTIONAL_LOCKS="0"))
    named = set()
    for m in REF_RE.findall(r.stdout):
        named.add(m.rstrip("."))
    tracked = set(_git(main, "ls-tree", "-r", "--name-only", sha, "--", REPORTS).splitlines())
    return sorted(p for p in named & tracked if _media(p))


def _media(p: str) -> bool:
    return p.startswith(REPORTS) and ignore_list.is_ignored(p.lower())


def _slim_spec() -> list[str]:
    return ["."] + [f":(exclude,glob,icase){REPORTS}**/*.{ext}" for ext in MEDIA]


def media_link_ok(main: str, sha: str) -> tuple[bool, str]:
    """(ok, why-not): may `media/` come from the main work tree instead of from git?

    Yes only when `<sha>:media` is the very tree the main repo's HEAD has AND `git status --short -- media` is empty there
    (no edit, no untracked file): then the work tree's tracked media files ARE the blobs of `sha`."""
    try:
        want = _git(main, "rev-parse", "--verify", f"{sha}:{MEDIA_DIR}").strip()
    except Refused:
        return False, "the rev has no media/"
    try:
        head = _git(main, "rev-parse", "--verify", f"HEAD:{MEDIA_DIR}").strip()
    except Refused:
        return False, "the main HEAD has no media/"
    if want != head:
        return False, f"media tree {want[:9]} differs from the main HEAD's {head[:9]}"
    if _git(main, "status", "--short", "--", MEDIA_DIR).strip():
        return False, "media/ has local changes in the main work tree"
    return True, ""


def _btrfs(path: str) -> bool:
    try:
        probe = subprocess.run(["stat", "-f", "-c", "%t", "--", path], capture_output=True, text=True)
    except OSError:
        return False
    return probe.returncode == 0 and probe.stdout.strip() == "9123683e"


def _tree_files(main: str, sha: str, *paths: str):
    raw = _git(main, "ls-tree", "-r", "-l", "-z", sha, "--", *paths, binary=True)
    for row in raw.split(b"\0"):
        if row:
            meta, path = row.split(b"\t", 1)
            mode, _, oid, size = meta.split()
            yield os.fsdecode(path), mode, oid, int(size) if size != b"-" else 0


def _open_regular(path: str, flags: int, size: int) -> int:
    # Refuse symlinked directories as well as symlink, FIFO and device entries.
    if os.path.realpath(path) != path:
        raise FileNotFoundError(path)
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_size != size:
        os.close(fd)
        raise FileNotFoundError(path)
    return fd


def _verified_clone(src: str, snapshot, oid: bytes, size: int) -> bool:
    with os.fdopen(_open_regular(src, os.O_RDONLY, size), "rb") as source:
        snapshot.truncate(0)
        fcntl.ioctl(snapshot.fileno(), FICLONE, source.fileno())
    return _matches_blob(snapshot, oid, size)


def _matches_blob(file, oid: bytes, size: int) -> bool:
    if os.fstat(file.fileno()).st_size != size:
        return False
    file.seek(0)
    digest = hashlib.sha1() if len(oid) == 40 else hashlib.sha256()
    digest.update(f"blob {size}\0".encode())
    while block := file.read(1024 * 1024):
        digest.update(block)
    return digest.hexdigest().encode() == oid


def _reflink_media(main: str, sha: str, dest: str) -> int:
    """Clone large media before archival. Return zero and clear staged files on a failed fast path."""
    small = []
    count = 0
    try:
        for rel, mode, oid, size in _tree_files(main, sha, MEDIA_DIR):
            if size < SHARE_MIN_BYTES or mode not in (b"100644", b"100755"):
                small.append(f":(literal){rel}")
                continue
            src, dst = os.path.join(main, rel), os.path.join(dest, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "x+b", buffering=0) as fd:
                if not _verified_clone(src, fd, oid, size):
                    raise OSError(f"{rel} differs from the requested blob")
            os.chmod(dst, 0o755 if mode == b"100755" else 0o644)
            count += 1
    except OSError:
        shutil.rmtree(os.path.join(dest, MEDIA_DIR), ignore_errors=True)
        return 0
    if count:
        _extract(main, sha, dest, small)
    return count


def _dedupe(snapshot: int, dest: int, size: int) -> bool:
    offset = 0
    while offset < size:
        length = min(DEDUPE_CHUNK_BYTES, size - offset)
        request = bytearray(struct.pack("=QQHHIqQQiI", offset, length, 1, 0, 0, dest, offset, 0, 0, 0))
        fcntl.ioctl(snapshot, FIDEDUPERANGE, request)
        _, _, done, status, _ = struct.unpack_from("=qQQiI", request, 24)
        if status < 0:
            raise OSError(-status, os.strerror(-status))
        if status > 0:
            return False
        if not done:
            raise OSError("dedupe did not process any bytes")
        offset += done
    return True


def _share_existing(main: str, sha: str, dest: str, *, media_cloned: int = 0,
                    still_present: Callable[[], bool] | None = None) -> str:
    """Share verified tracked files in place. A failure leaves the existing copy usable and retryable."""
    shared, failed = media_cloned, 0
    try:
        if not (_btrfs(main) and _btrfs(dest)):
            return "sharing unavailable (requires btrfs); kept existing bytes"
        with tempfile.TemporaryFile(dir=dest, buffering=0) as snapshot:
            for rel, mode, oid, size in _tree_files(main, sha):
                if size < SHARE_MIN_BYTES or mode not in (b"100644", b"100755"):
                    continue
                if rel.startswith(LIVE_STATE + "/") or (media_cloned and rel.startswith(MEDIA_DIR + "/")):
                    continue
                if still_present is not None and not still_present():
                    break
                try:
                    dst = _open_regular(os.path.join(dest, rel), os.O_RDWR, size)
                    with os.fdopen(dst, "r+b", buffering=0) as target:
                        if not _verified_clone(os.path.join(main, rel), snapshot, oid, size):
                            continue
                        # A difference in a later chunk must not share an earlier chunk.
                        if size > DEDUPE_CHUNK_BYTES and not _matches_blob(target, oid, size):
                            continue
                        if _dedupe(snapshot.fileno(), target.fileno(), size):
                            shared += 1
                except FileNotFoundError:
                    continue  # sparse, absent, or different in size or kind
                except OSError:
                    failed += 1
    except (OSError, Refused) as exc:
        return f"shared {shared} large files; sharing stopped ({exc}); kept existing bytes"
    fallback = f"; sharing unavailable for {failed} files; kept existing bytes" if failed else ""
    return f"shared {shared} large files{fallback}"


def _btrfs_fsid(path: str) -> bytes | None:
    """Use the filesystem UUID, which stays the same across Btrfs subvolumes."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            info = bytearray(1024)
            fcntl.ioctl(fd, BTRFS_IOC_FS_INFO, info)
            return bytes(info[16:32])  # fsid after max_id and num_devices
        finally:
            os.close(fd)
    except OSError:
        return None


def _start_worktree_share(main: str, dest: str) -> str:
    try:
        fsid = _btrfs_fsid(main)
        if fsid is None or fsid != _btrfs_fsid(dest):
            return "sharing unavailable (requires the same btrfs filesystem); kept existing bytes"
        worktree = os.stat(dest)
        sha = _rev(dest, "HEAD")
        subprocess.Popen(
            ["ionice", "-c", "3", sys.executable, os.path.abspath(__file__), "_share-worktree",
             main, sha, dest, str(worktree.st_dev), str(worktree.st_ino)],
            cwd="/", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except (OSError, Refused):
        return "background sharing unavailable; kept existing bytes"
    return "sharing scheduled in background"


def _share_worktree(main: str, sha: str, dest: str, identity: tuple[int, int]) -> None:
    def still_present() -> bool:
        try:
            st = os.stat(dest, follow_symlinks=False)
            return (st.st_dev, st.st_ino) == identity and os.path.exists(os.path.join(dest, ".git"))
        except OSError:
            return False

    try:
        if not still_present():
            return
        os.makedirs(os.path.dirname(SHARE_LOCK), exist_ok=True)
        fd = os.open(SHARE_LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            while still_present():
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    # Check for removal while queued, even if the current share takes minutes.
                    time.sleep(0.25)
                    continue
                if still_present():
                    _share_existing(main, sha, dest, still_present=still_present)
                break
        finally:
            os.close(fd)
    except OSError:
        pass  # Sharing is opportunistic. A removed checkout needs no cleanup.


def _read_marker(dest: str) -> dict:
    p = os.path.join(dest, MARKER)
    if os.path.islink(dest) or not os.path.isfile(p):
        raise Refused(f"{dest} is not a clean copy (no {MARKER}); refusing to touch it")
    try:
        return json.loads(open(p, encoding="utf-8").read())
    except Exception as exc:
        raise Refused(f"{dest}: unreadable {MARKER}: {exc}")


def _write_marker(dest: str, info: dict) -> None:
    marker = Path(dest) / MARKER
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix=".clean-copy-",
                                     dir=dest, delete=False) as stream:
        pending = Path(stream.name)
        try:
            json.dump(info, stream, indent=1)
            stream.flush()
            os.replace(pending, marker)
        finally:
            pending.unlink(missing_ok=True)


def _within(path: str, root: str) -> bool:
    real, base = os.path.realpath(path), os.path.realpath(root)
    return real == base or real.startswith(base.rstrip(os.sep) + os.sep)


def _own_entries(src: str, dst: str) -> None:
    """``dst``: a real folder with one link per entry of ``src``, without @workspace, tool caches and stray
    links from ``src`` back to itself."""
    os.makedirs(dst, exist_ok=True)
    for name in sorted(os.listdir(src)):
        source, target = os.path.join(src, name), os.path.join(dst, name)
        if name == WORKSPACE_SCOPE or name in TOOL_CACHES or os.path.lexists(target):
            continue
        if os.path.islink(source) and os.path.realpath(source) == os.path.realpath(src):
            continue
        os.symlink(source, target)


ONE_VITE_REAL_INSTALL = ("WARNING: packages/web/node_modules/vite is a real install; two vites remain — the copy's type "
                          "gate will meet two `Plugin` types again")


def _link_warnings(entries: list[str]) -> list[str]:
    return [e for e in entries if e.startswith("WARNING: ")]


def _link_changes(entries: list[str]) -> list[str]:
    return [e for e in entries if not e.startswith("WARNING: ")]


def _one_vite(dest: str) -> list[str]:
    r"""What it never does: replace a real install of the copy's own (a lane that ran `npm ci` here keeps it) — it returns
    `ONE_VITE_REAL_INSTALL` so the log carries the warning — and it says nothing when the two entries already resolve
    one path. The main repo's installs are never touched."""
    nested = os.path.join(dest, "packages/web/node_modules/vite")
    root = os.path.join(dest, "node_modules/vite")
    if not os.path.isdir(nested) or not os.path.isdir(root):
        return []
    if os.path.realpath(nested) == os.path.realpath(root):
        return []
    if os.path.isdir(nested) and not os.path.islink(nested):
        return [ONE_VITE_REAL_INSTALL]
    os.unlink(nested)
    os.symlink(os.path.join("..", "..", "..", "node_modules", "vite"), nested)
    return ["packages/web/node_modules/vite -> the copy's root node_modules/vite (one vite for the type gate)"]


def _own_scope(dest: str) -> list[str]:
    """The copy's root ``node_modules/@workspace`` is its own folder and each package link stays inside the copy.
    Only links are ever replaced; returns what it changed."""
    scope = os.path.join(dest, "node_modules", WORKSPACE_SCOPE)
    changed = []
    if os.path.islink(scope):
        os.unlink(scope)
        changed.append(WORKSPACE_SCOPE)
    os.makedirs(scope, exist_ok=True)
    for name, rel in WORKSPACE_PACKAGES.items():
        link = os.path.join(scope, name)
        if os.path.islink(link):
            if os.path.realpath(link) == os.path.realpath(os.path.join(dest, rel)):
                continue
            os.unlink(link)
        elif os.path.lexists(link):
            continue                    # a real folder: an install of this checkout's own
        os.symlink(os.path.join("..", "..", rel), link)
        changed.append(f"{WORKSPACE_SCOPE}/{name}")
    return changed


def _link_install(main: str, dest: str) -> list[str]:
    nm_main, nm = os.path.join(main, "node_modules"), os.path.join(dest, "node_modules")
    if os.path.isdir(nm_main):
        _own_entries(nm_main, nm)
        _own_scope(dest)
    return _link_extra(main, dest)


def _repair_install(main: str, dest: str) -> list[str]:
    """An existing checkout: its ``node_modules`` and ``@workspace`` links must be its own."""
    nm = os.path.join(dest, "node_modules")
    if not os.path.isdir(os.path.join(main, "node_modules")) or not os.path.lexists(nm):
        return []
    if os.path.islink(nm):
        if _within(nm, dest):
            return []
        os.unlink(nm)                   # the link only; what it pointed at is not touched
        _own_entries(os.path.join(main, "node_modules"), nm)
        _own_scope(dest)
        return ["node_modules (was a link into another tree)"]
    return _own_scope(dest) if os.path.isdir(nm) else []


def _drop_state_links(main: str, dest: str) -> list[str]:
    r"""Remove the live-data links older versions of this tool made."""
    live = os.path.join(main, LIVE_STATE)
    gone = []
    for rel in OLD_STATE_LINKS:
        link = os.path.join(dest, rel)
        if not os.path.islink(link) or not _within(os.path.dirname(link), dest):
            continue
        if _within(link, live) or os.path.realpath(link) == os.path.realpath(os.path.join(main, rel)):
            os.unlink(link)
            gone.append(rel)
    return gone


def _link_extra(main: str, dest: str) -> list[str]:
    """The LINKS that are missing in the copy, and the repair of old ones (idempotent). Returns what it repaired."""
    repaired = [f"dropped the live link {rel}" for rel in _drop_state_links(main, dest)]
    for rel in LINKS:
        src, dst = os.path.join(main, rel), os.path.join(dest, rel)
        if not os.path.isdir(src) or not _within(os.path.dirname(dst), dest):
            continue
        if rel in OWN_DIRS:
            if os.path.islink(dst) and not _within(dst, dest):
                os.unlink(dst)
                repaired.append(f"{rel} (was a link into another tree)")
            if not os.path.lexists(dst):
                _own_entries(src, dst)
                continue
            scope = os.path.join(dst, WORKSPACE_SCOPE)
            if os.path.isdir(scope) and not os.path.islink(scope) and _within(scope, dest):
                for name in sorted(os.listdir(scope)):
                    link = os.path.join(scope, name)
                    if os.path.islink(link) and not _within(link, dest):
                        os.unlink(link)
                        repaired.append(f"{rel}/{WORKSPACE_SCOPE}/{name} (led into another tree)")
        elif not os.path.lexists(dst):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.symlink(src, dst)
    return repaired + _one_vite(dest)


def link_worktree(dest: str, *, main: str = MAIN, prepared: str | None = None) -> str:
    r"""Give a `git worktree add` checkout the same node_modules links a clean copy gets, with no shell rm."""
    dest = os.path.abspath(os.path.expanduser(dest))
    _guard_not_main(dest, main)
    if not os.path.isdir(os.path.join(dest, ".git")) and not os.path.isfile(os.path.join(dest, ".git")):
        raise Refused(f"{dest} is not a git checkout")
    nm = os.path.join(dest, "node_modules")
    repaired: list[str] = []
    if not os.path.lexists(nm):
        repaired = _link_install(main, dest)
        made = "made"
    else:
        repaired = _repair_install(main, dest) + _link_extra(main, dest)
        made = "repaired" if _link_changes(repaired) else "kept existing"
    core = os.path.join(nm, "@workspace", "core")
    target = os.readlink(core) if os.path.islink(core) else "(missing)"
    notes = f" ({', '.join(repaired)})" if repaired else ""
    state = os.path.join(dest, LIVE_STATE)
    if os.path.islink(state) and _within(state, os.path.join(main, LIVE_STATE)):
        notes += f"; WARNING: {LIVE_STATE} here is a link to the LIVE user data (this tool did not make it)"
    slim = prepared if prepared is not None else slim_worktree(dest)
    if prepared is not None:
        sharing = _share_existing(os.path.realpath(main), _rev(dest, "HEAD"), os.path.realpath(dest))
    else:
        sharing = _start_worktree_share(os.path.realpath(main), os.path.realpath(dest))
        if made == "made" and not scratch_allocator.owner(Path(dest)):
            sharing += _record_owner(str(scratch_allocator.canonical_source(main)), dest, True)
    return f"{made} node_modules links in {dest}{notes}; @workspace/core -> {target}; {slim}; {sharing}"


def _record_owner(main: str, dest: str, born: bool = False) -> str:
    r"""birth record: who made this copy, so tools/disk_guard.py removes it once that job is over."""
    try:
        import disk_guard

        branch = ""
        if os.path.exists(os.path.join(dest, ".git")):
            branch = subprocess.run(["git", "-C", dest, "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True,
                                    text=True, timeout=60,
                                    env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")}).stdout.strip()
        identity = disk_guard.terminal_identity(str(os.environ.get("ORCA_TERMINAL_HANDLE") or ""))
        row = disk_guard.record_owner(os.path.join(main, ".runtime"), dest, born=born,
                                      branch=branch, identity=identity)
    except Exception as exc:  # noqa: BLE001 - the links are made; a missing record only means the v1 rule applies
        return f"; owner record NOT written ({type(exc).__name__}: {exc})"
    return f"; owner record: {row['handle'] or 'no handle'} / {row['task'] or 'task unknown'}"


def _allocator(main: str) -> scratch_allocator.Allocator | None:
    project = scratch_allocator.canonical_source(main)
    if sys.platform != "linux" or not (project / "tools/clean_copy.py").is_file():
        return None  # generic Git fixture / platform without the Linux scratch budget
    return scratch_allocator.Allocator(project)


def _estimate(main: str, sha: str, paths: tuple[str, ...] = ()) -> int:
    # Reserve the archive/checkout high-water mark, including small-file blocks.
    return sum(((size + 4095) // 4096 + 1) * 4096 for _, _, _, size in _tree_files(main, sha, *paths))


def _worker_identity(allocator: scratch_allocator.Allocator) -> tuple[str, str]:
    import disk_guard

    handle = os.environ.get("ORCA_TERMINAL_HANDLE", "")
    task = os.environ.get("ORCA_TASK_ID", "") or disk_guard.launch_task(
        disk_guard._jsonl(allocator.project / ".runtime/worker-launches.jsonl"), handle
    )
    return (task, handle) if task else (f"local_{os.getppid()}", "")


def _allocate_owner(allocator: scratch_allocator.Allocator, dest: str, sha: str, size: int, kind: str) -> None:
    from disk_guard import terminal_identity

    task, handle = _worker_identity(allocator)
    terminal = terminal_identity(handle) if handle else {}
    scratch_allocator.mark(Path(dest), task=task, handle=handle, revision=sha, size=size, kind=kind,
                           incarnation=terminal.get("incarnation", ""), tab=terminal.get("tab", ""))


def allocate_worktree(dest: str, *, rev: str = "HEAD", branch: str | None = None, main: str = MAIN) -> str:
    allocator = _allocator(main) or scratch_allocator.Allocator(scratch_allocator.canonical_source(main))
    path = Path(dest).absolute() if os.path.isabs(dest) else allocator.managed / dest
    _guard_not_main(str(path), main)
    if not allocator.new_path(path):
        raise Refused(f"{path}: allocate new worktrees under {allocator.managed}")
    sha = _rev(main, rev)
    size = _estimate(main, sha)
    floor = scratch_allocator.FREE_FLOOR if allocator.suite == scratch_allocator.SUITE else 0
    with allocator.reserve(path, size, floor=floor):
        try:
            path.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise Refused(f"{path} already exists") from exc
        original = scratch_allocator.identity(path)
        # Older Guardian revisions enumerate all registered worktrees. A Git lock
        # keeps this one out of their stray pass, even after the owning PID exits.
        mode = ["-b", branch] if branch else ["--detach"]
        try:
            _git(main, "worktree", "add", "--no-checkout", "--lock", "--reason", scratch_allocator.WORKTREE_LOCK,
                 *mode, str(path), sha)
            _allocate_owner(allocator, str(path), sha, size, "worktree")
            sparse = slim_worktree(str(path), fresh=True)
            _git(str(path), "reset", "--hard", sha)
            installed = link_worktree(str(path), main=str(allocator.project), prepared=sparse)
            scratch_allocator.record_size(path, _du(str(path)))
            return installed
        except BaseException:
            if path.exists() and scratch_allocator.identity(path) == original:
                if path in scratch_allocator.registered(allocator.project):
                    _git(main, "worktree", "remove", "--force", "--force", str(path))
                else:
                    path.rmdir()
            raise


SLIM_KEEP_DAYS = 3


def slim_patterns(today: "datetime.date | None" = None, keep_days: int = SLIM_KEEP_DAYS) -> list[str]:
    import datetime
    today = today or datetime.date.today()
    cut = today - datetime.timedelta(days=keep_days)
    pats = ["/*"]
    d = datetime.date(2026, 10, 1)
    while d < cut:
        pats.append(f"!/work/agents/reports/**/*{d:%Y_%m_%d}*")
        d += datetime.timedelta(days=1)
    return pats


def slim_worktree(dest: str, *, fresh: bool = False) -> str:
    """Apply `slim_patterns` to a fresh, clean worktree. FULL_CHECKOUT=1 or a dirty tree skips it."""
    if os.environ.get("FULL_CHECKOUT") == "1":
        return "full checkout (FULL_CHECKOUT=1)"
    if not fresh:
        st = subprocess.run(["git", "-C", dest, "status", "--porcelain", "--untracked-files=no"],
                            capture_output=True, text=True)
        if st.returncode != 0 or st.stdout.strip():
            return "slim skipped (tree not clean)"
    r = subprocess.run(["git", "-C", dest, "sparse-checkout", "set", "--no-cone", "--stdin"],
                       input="\n".join(slim_patterns()) + "\n", capture_output=True, text=True)
    if r.returncode != 0:
        return f"slim skipped ({r.stderr.strip()[:120]})"
    return ("slim: reports dated > 3 days ago not checked out (read one: git show HEAD:<path>; need to edit one: "
            "git sparse-checkout add '/<path>')")


def _guard_not_main(dest: str, main: str) -> None:
    d, m = os.path.realpath(dest), os.path.realpath(main)
    if d == m or m.startswith(d.rstrip("/") + "/") or d in ("/", os.path.realpath(HOME)):
        raise Refused(f"{dest} is (or contains) the main repo / home; refusing")


# ------------------------------------------------------------------ verbs
def budget_refusal(*, reap_settled: bool = True) -> str:
    """Compatibility entry point for callers that print the shared budget."""
    allocator = scratch_allocator.Allocator(scratch_allocator.canonical_source(MAIN))
    used = allocator.usage()
    if used >= allocator.limit:
        return f"worker scratch: {used / 2**30:.2f} GiB used of {allocator.limit / 2**30:g} GiB"
    return ""


def make(dest: str, *, rev: str = "HEAD", main: str = MAIN, with_reports: bool = False, allow_ram: bool = False,
         copy_media: bool = True, reap_settled: bool = False, paths: tuple[str, ...] = (), worker: bool = True) -> dict:
    dest = check_dest(resolve_dest(dest), allow_ram=allow_ram)
    _guard_not_main(dest, main)
    if os.path.islink(dest):
        raise Refused(f"{dest} is a symlink")
    allocator = _allocator(main) if worker else None
    dest = os.path.abspath(dest)
    if allocator and not allocator.new_path(Path(dest)):
        raise Refused(f"{dest}: allocate new copies under {allocator.managed}")
    sha = _rev(main, rev)
    size = _estimate(main, sha, paths) if allocator else 0
    floor = scratch_allocator.FREE_FLOOR if allocator and allocator.suite == scratch_allocator.SUITE else 0
    with allocator.reserve(Path(dest), size, floor=floor) if allocator else nullcontext():
        if not allocator:
            return _make(dest, sha, main, with_reports, copy_media, None, size, paths)
        path = Path(dest)
        try:
            path.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise Refused(f"{dest} already exists") from exc
        original = scratch_allocator.identity(path)
        try:
            return _make(dest, sha, main, with_reports, copy_media, allocator, size, paths)
        except BaseException:
            if path.exists() and scratch_allocator.identity(path) == original:
                shutil.rmtree(path)
            raise


def _make(dest: str, sha: str, main: str, with_reports: bool, copy_media: bool,
          allocator: scratch_allocator.Allocator | None, size: int, paths: tuple[str, ...]) -> dict:
    if not allocator and os.path.lexists(dest) and (not os.path.isdir(dest) or os.path.islink(dest) or os.listdir(dest)):
        raise Refused(f"{dest} exists and is not empty; use `refresh` or `rm` first")
    t0 = time.monotonic()
    os.makedirs(dest, exist_ok=True)
    if allocator:
        _allocate_owner(allocator, dest, sha, size, "clean")
        copy_media = False
    media, media_why = "copy", "--copy-media / API default" if copy_media else ""
    sharing = ""
    try:
        link, media_why = (False, media_why) if copy_media or paths else media_link_ok(main, sha)
        skip = [f":(exclude){MEDIA_DIR}"] if link else []
        if paths:
            refs = []
            _extract(main, sha, dest, list(paths))
        elif with_reports:
            refs: list[str] = []
            _extract(main, sha, dest, ["."] + skip)
        else:
            refs = report_refs(main, sha)
            _extract(main, sha, dest, _slim_spec() + skip)
            _extract(main, sha, dest, refs)
        source, target = os.path.realpath(main), os.path.realpath(dest)
        media_cloned = _reflink_media(source, sha, target) if link and _btrfs(source) and _btrfs(target) else 0
        if media_cloned:
            media = "reflink"
        elif link:
            media_why = "the filesystem cannot reflink"
            _extract(main, sha, dest, [MEDIA_DIR])
        if not copy_media:
            sharing = _share_existing(source, sha, target, media_cloned=media_cloned)
        link_notes = _link_install(main, dest)
    except BaseException:
        if not allocator:
            shutil.rmtree(dest, ignore_errors=True)
        raise
    info = {"rev": sha, "with_reports": with_reports, "reports": refs, "made": time.time(),
            "main": str(allocator.project) if allocator else os.path.abspath(main),
            "media": media}
    if media == "copy":
        info["media_why"] = media_why
    if paths:
        info["paths"] = paths
    warnings = _link_warnings(link_notes)
    if warnings:
        info["link_warnings"] = warnings
    _write_marker(dest, info)
    bytes_on_disk = _du(dest)
    if allocator:
        scratch_allocator.record_size(Path(dest), bytes_on_disk)
    return dict(info, dest=dest, seconds=time.monotonic() - t0, bytes=bytes_on_disk, sharing=sharing)


def _folder_link(dest: str, rel: str) -> str:
    """The first folder above ``rel`` inside the copy that is a link, or "". The repository tracks no file below a
    link, so one there was made later, and what it leads to may belong to someone else."""
    parts = rel.split("/")[:-1]
    for end in range(1, len(parts) + 1):
        if os.path.islink(os.path.join(dest, *parts[:end])):
            return "/".join(parts[:end])
    return ""


def _guard_unlink(dest: str, rel: str) -> None:
    link = _folder_link(dest, rel)
    if link and os.path.lexists(os.path.join(dest, rel)):
        raise Refused(f"{dest}: {link} is a link now; refusing to delete {rel} through it. Put the folder back or "
                      "make a fresh copy")


def _unlink(dest: str, rel: str) -> bool:
    p = os.path.join(dest, rel)
    if not os.path.lexists(p) or (os.path.isdir(p) and not os.path.islink(p)):
        return False
    _guard_unlink(dest, rel)
    os.unlink(p)
    d = os.path.dirname(p)
    while d != dest and d.startswith(dest + "/"):
        try:
            os.rmdir(d)
        except OSError:
            break
        d = os.path.dirname(d)
    return True


SOURCE_PREFIXES = ("packages/web/src/", "packages/web/public/", "packages/web/index.html", "packages/")


def _drifted(main: str, sha: str, dest: str) -> list[str]:
    """Tracked files under SOURCE_PREFIXES whose bytes in `dest` differ from `sha` (one ls-tree + one hash-object)."""
    raw = _git(main, "ls-tree", "-r", "-z", "--format=%(objectmode) %(objectname) %(path)", sha, "--",
               *SOURCE_PREFIXES, binary=True)
    want: dict[str, str] = {}
    for row in raw.split(b"\0"):
        if not row:
            continue
        mode, obj, path = row.split(b" ", 2)
        if mode in (b"100644", b"100755"):
            want[os.fsdecode(path)] = obj.decode()
    present = [p for p in want if os.path.isfile(os.path.join(dest, p)) and not os.path.islink(os.path.join(dest, p))]
    missing = [p for p in want if not os.path.lexists(os.path.join(dest, p))]
    if not present:
        return missing
    r = subprocess.run(["git", "hash-object", "--no-filters", "--stdin-paths"], cwd=main, capture_output=True,
                       input="\n".join(os.path.join(dest, p) for p in present).encode(),
                       env=dict(os.environ, GIT_OPTIONAL_LOCKS="0"))
    if r.returncode != 0:
        raise Refused(f"git hash-object failed: {r.stderr.decode('utf-8', 'replace').strip()[:300]}")
    got = r.stdout.decode().split()
    return sorted([p for p, h in zip(present, got) if want[p] != h] + missing)


def refresh(dest: str, *, rev: str = "HEAD", main: str = MAIN, worker: bool = True) -> dict:
    dest = os.path.abspath(resolve_dest(dest))
    _guard_not_main(dest, main)
    old = _read_marker(dest)
    if old.get("paths"):
        raise Refused("allocate a fresh copy for a partial export")
    sha = _rev(main, rev)
    allocator = _allocator(main) if worker else None
    if allocator:
        task, _handle = _worker_identity(allocator)
        owner = scratch_allocator.owner(Path(dest))
        if not task or owner.get("task") != task:
            raise Refused(f"{dest}: allocate a fresh copy for this task")
        # Refresh may restore drifted files as well as applying the revision delta.
        floor = scratch_allocator.FREE_FLOOR if allocator.suite == scratch_allocator.SUITE else 0
        with allocator.reserve(Path(dest), _estimate(main, sha), floor=floor):
            if scratch_allocator.owner(Path(dest)) != owner:
                raise Refused(f"{dest}: allocation owner changed")
            result = _refresh(dest, sha, main, old)
            scratch_allocator.record_size(Path(dest), result["bytes"])
            return result
    return _refresh(dest, sha, main, old)


def _refresh(dest: str, sha: str, main: str, old: dict) -> dict:
    t0 = time.monotonic()
    with_reports = bool(old.get("with_reports"))
    refs_old = set(old.get("reports") or [])
    refs_new = set() if with_reports else set(report_refs(main, sha))

    def wanted(p: str) -> bool:
        return with_reports or not _media(p) or p in refs_new

    rows = _diff_rows(main, old["rev"], sha)
    drop = [p for st, p in rows if st.startswith("D")] + sorted(refs_old - refs_new)
    for p in drop:  # all of them before the first unlink: a refused refresh changes nothing
        _guard_unlink(dest, p)
    removed = 0
    for p in dict.fromkeys(drop):
        removed += _unlink(dest, p)
    extract = sorted({p for st, p in rows if not st.startswith("D") and wanted(p)} |
                     {p for p in refs_new - refs_old if not os.path.lexists(os.path.join(dest, p))})
    _extract(main, sha, dest, extract)
    restored = _drifted(main, sha, dest)
    if restored:
        _extract(main, sha, dest, restored)
    _repair_install(main, dest)
    warnings = _link_warnings(_link_extra(main, dest))
    info = dict(old, rev=sha, reports=sorted(refs_new), refreshed=time.time())
    if warnings:
        info["link_warnings"] = warnings
    else:
        info.pop("link_warnings", None)
    touched = sum(1 for _st, p in rows if p.startswith(MEDIA_DIR + "/"))
    if touched:  # real files either way (a reflink is a file): the diff path updated them; say how many came from git
        info["media_refreshed_from_git"] = info.get("media_refreshed_from_git", 0) + touched
    _write_marker(dest, info)
    return dict(info, dest=dest, changed=len(rows), extracted=len(extract), removed=removed, restored=restored,
                seconds=time.monotonic() - t0, bytes=_du(dest))


def remove(dest: str, *, main: str = MAIN) -> int:
    dest = os.path.abspath(resolve_dest(dest))
    _guard_not_main(dest, main)
    _read_marker(dest)
    if _allocator(main):
        raise Refused("worker copies are reaped after task settlement; use `clean_copy.py inventory` to see the hold")
    size = _du(dest)
    shutil.rmtree(dest)  # rmtree unlinks symlinks, it never descends into their targets
    return size


def release(dest: str, *, main: str = MAIN, apply: bool = False) -> dict:
    """Explicitly surrender an allocation, with the same backup and hold checks as the owner pass."""
    import disk_guard
    from scratch_allocator import owner

    allocator = _allocator(main)
    if not allocator:
        raise Refused("release requires the Linux project allocator")
    path = Path(resolve_dest(dest)).absolute()
    _guard_not_main(str(path), main)
    if not allocator.permits(path):
        raise Refused(f"{path}: outside allocator roots")
    project = allocator.project
    runtime = project / ".runtime"
    # Manual releases wait in their own line, so admissions go on while a backup is written. The claim keeps every
    # allocation off this one path, and the pass lock below keeps the Guardian off it.
    with allocator.locked("release.lock") if apply else nullcontext(), \
            allocator.claimed(path) if apply else nullcontext():
        with disk_guard._PassLock(runtime, enabled=apply) as locked:
            if not locked:
                raise Refused("another owner pass holds the lock")
            mark = owner(path)
            is_worktree = (path / ".git").is_file()
            candidate = disk_guard.Candidate(path, "worktree" if is_worktree else "clean", is_worktree,
                                             reason="explicit allocation release")
            legacy = disk_guard.owned_records(runtime, [candidate]).get(str(path)) if not mark else None
            record = mark or legacy or {}
            if not record:
                raise Refused(f"{path}: no verified allocation or legacy birth record")
            task, handle = _worker_identity(allocator)
            recorded_task = record["task"]
            local = recorded_task.startswith("local_") and not record.get("handle")
            launches = disk_guard._jsonl(runtime / "worker-launches.jsonl")
            runs = {str(row.get("run") or "") for row in launches if row.get("task") == recorded_task}
            view = disk_guard.read_orca_view(runs, None) if handle or not local else None
            if recorded_task != task and not local and (
                    view.tasks is None or view.tasks.get(recorded_task) not in disk_guard.TERMINAL_STATES):
                raise Refused(f"{path}: owning task {recorded_task} has not settled")
            if view is not None:
                if view.handles is None:
                    raise Refused("Orca terminal list is unreadable")
                if disk_guard.live_users([path], view, launches, project, runtime, allocator.suite, time.time()):
                    raise Refused(f"{path}: an Orca terminal or launch uses this allocation")
            candidate.owner = record
            from guardian import load_config

            cfg = load_config(project).disk if (project / "producer.toml").is_file() else disk_guard.DiskConfig()
            result = disk_guard.backup_and_remove(
                candidate, project, runtime, cfg, apply=apply, now=time.time(), settled={recorded_task},
                cache_root=allocator.suite, allocator=allocator, legacy=legacy,
                release_pid=os.getppid() if recorded_task == task else None, explicit_release=True,
            )
            if result.get("kept") or not (result.get("removed") if apply else result.get("would")):
                raise Refused(f"{path}: {result.get('kept') or result.get('error') or 'release failed'}")
            return result


# ------------------------------------------------------------------ CLI
def _mib(n: int) -> str:
    return f"{n / 2**20:.0f} MiB"


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 6 and argv[0] == "_share-worktree":
        _, source, revision, destination, device, inode = argv
        os.setpriority(os.PRIO_PROCESS, 0, 19)
        _share_worktree(source, revision, destination, (int(device), int(inode)))
        return 0
    ap = argparse.ArgumentParser(prog="clean_copy.py", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("make", help="git archive <rev> into <dest> (slim), with its own node_modules links")
    p.add_argument("dest", help=f"a path, or a bare name under {scratch_allocator.SUITE / scratch_allocator.ALLOCATION_ROOT}")
    p.add_argument("--rev", default="HEAD")
    p.add_argument("--with-reports", action="store_true", help="also take all of work/agents/reports/ (+617 MB)")
    p.add_argument("--allow-ram", action="store_true", help="allow /tmp, /dev/shm or tmpfs (RAM) as destination")
    p.add_argument("--copy-media", action="store_true",
            help="take all files from git for a non-worker source checkout")
    p.add_argument("--reap-settled", action="store_true",
                   help=argparse.SUPPRESS)
    p.add_argument("--main-repo", default=None, help=argparse.SUPPRESS)
    p = sub.add_parser("worktree", help="allocate a Git worktree with linked dependencies")
    p.add_argument("dest", help=f"a path, or a bare name under {scratch_allocator.SUITE / scratch_allocator.ALLOCATION_ROOT}")
    p.add_argument("--rev", default="HEAD")
    p.add_argument("--branch", help="create a branch instead of a detached checkout")
    p = sub.add_parser("refresh", help="move an existing copy to --rev, re-extracting only the changed paths")
    p.add_argument("dest")
    p.add_argument("--rev", required=True)
    p.add_argument("--main-repo", default=None, help=argparse.SUPPRESS)
    p = sub.add_parser("link", help="link node_modules and share large files in an existing git worktree")
    p.add_argument("dest", help="the worktree path (never the main repo)")
    p.add_argument("--main-repo", default=None, help=argparse.SUPPRESS)
    # No --main-repo here: naming another project would switch off this one's rule that worker copies are released.
    p = sub.add_parser("rm", help="delete a clean copy (only a dir with the marker)")
    p.add_argument("dest")
    if sys.platform == "linux":
        p = sub.add_parser("release", help="verify and release an idle allocation (default is a dry run)")
        p.add_argument("dest")
        p.add_argument("--apply", action="store_true")
        p.add_argument("--main-repo", default=None, help=argparse.SUPPRESS)
        sub.add_parser("budget", help="check the worker scratch limit before making a manual copy")
        sub.add_parser("inventory", help="list worker trees and the shared budget without changing anything")
        p = sub.add_parser("reap", help="the SCRATCH-BUDGET rule: what it would free (default) or reap now with --apply")
        p.add_argument("--apply", action="store_true", help="archive/remove the reapable copies instead of naming them")
        p.add_argument("--hours", type=float, default=None, help=argparse.SUPPRESS)
        p.add_argument("--root", default=None, help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    main_repo = getattr(a, "main_repo", None) or MAIN
    try:
        if a.cmd == "make":
            r = make(a.dest, rev=a.rev, main=main_repo, with_reports=a.with_reports, allow_ram=a.allow_ram,
                     copy_media=a.copy_media, reap_settled=a.reap_settled)
            sharing = f"; {r['sharing']}" if r["sharing"] else ""
            print(f"made {r['dest']} @ {r['rev'][:9]}: {_mib(r['bytes'])} in {r['seconds']:.1f} s"
                  f" ({'with all reports' if r['with_reports'] else f'slim: report screenshots out, {len(r['reports'])} named by tests in'};"
                  f" media {'reflinked from the main work tree' if r['media'] == 'reflink' else 'extracted from git: ' + r.get('media_why', '')}{sharing})")
        elif a.cmd == "worktree":
            print(allocate_worktree(a.dest, rev=a.rev, branch=a.branch, main=main_repo))
        elif a.cmd == "refresh":
            r = refresh(a.dest, rev=a.rev, main=main_repo)
            print(f"refreshed {r['dest']} -> {r['rev'][:9]}: {r['changed']} changed path(s), {r['extracted']} extracted,"
                  f" {r['removed']} removed, {len(r['restored'])} drifted restored; {_mib(r['bytes'])} in {r['seconds']:.1f} s")
            for p in r["restored"][:20]:
                print(f"  restored drifted {p}")
        elif a.cmd == "link":
            print(link_worktree(a.dest, main=main_repo))
        elif a.cmd == "release":
            row = release(a.dest, main=main_repo, apply=a.apply)
            print(f"{'Released' if a.apply else 'Would release'} {row['path']} ({row['sizeMb']} MB)")
        elif a.cmd == "budget":
            budget = budget_refusal()
            if budget:
                raise Refused(budget)
            print("Worker scratch is below the configured limit.")
        elif a.cmd == "inventory":
            allocator = scratch_allocator.Allocator(scratch_allocator.canonical_source(MAIN))
            charge, unknown = scratch_allocator.measure(allocator.paths(), allocator.suite)
            print(f"dry-run worker scratch: {charge / 2**30:.2f} GiB of {allocator.limit / 2**30:g} GiB")
            for path, issue in unknown.items():
                print(f"provisioned: {path} ({issue})")
            for path in sorted(allocator.inventory()):
                mark = scratch_allocator.owner(path) if path.is_dir() else {}
                if mark:
                    state = f"task {mark['task'] or '(unknown)'} pid {mark['pid']}"
                else:
                    state = "unmarked; kept"
                if not allocator.permits(path):
                    state = "outside allocator roots; kept"
                print(f"{state}: {path}")
        elif a.cmd == "reap":
            if a.root is not None or a.hours is not None:
                raise Refused("the allocator uses fixed roots and task settlement; pass no --root or --hours")
            import disk_guard

            project = scratch_allocator.canonical_source(main_repo)
            return disk_guard.main(["--project", str(project), "--owner-pass",
                                    "--apply" if a.apply else "--dry-run"])
        else:
            n = remove(a.dest, main=main_repo)
            print(f"removed {resolve_dest(a.dest)}: {_mib(n)}")
    except Refused as exc:
        print(f"REFUSED: {exc}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
