"""Isolated worker allocations, guarded removal and one mutant per invariant."""
from __future__ import annotations

import errno
import functools
import inspect
import json
import os
import subprocess
import sys
import tarfile
import time
import types
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
from threading import Event

import pytest

import clean_copy
import disk_guard
import guardian
import scratch_allocator as scratch
import tmp_sweep


from _gitenv import clean_git_env


def git(repo, *args):
    env = clean_git_env()
    return subprocess.check_output(
        ["git", "-C", str(repo), "-c", "user.email=fixture@example.test", "-c", "user.name=Fixture", *args],
        text=True, env=env,
    ).strip()


@pytest.fixture(autouse=True)
def fixture_backup_root(tmp_path, monkeypatch):
    """The default backup root is the real volume: an admission pass in a fixture must not write or expire there."""
    real = disk_guard.DiskConfig.__init__

    def scoped(self, *args, **kwargs):
        kwargs.setdefault("backup_root", str(tmp_path / "default-backups"))
        real(self, *args, **kwargs)

    monkeypatch.setattr(disk_guard.DiskConfig, "__init__", scoped)


@pytest.fixture
def layout(tmp_path):
    repo = tmp_path / "main"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / ".gitignore").write_text(".runtime/\n")
    (repo / "data.bin").write_bytes(b"a" * (64 * 1024))
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "fixture")
    temp = tmp_path / "system-tmp"
    temp.mkdir()
    return scratch.Allocator(repo, tmp_path / "suite", (temp,), 2**20)


def make_tree(path):
    path.mkdir(parents=True)
    (path / "producer.toml").touch()
    (path / "tools").mkdir()
    (path / "tools" / "clean_copy.py").touch()
    return path


def seed_owner(path, pid, *, kind="clean"):
    scratch.mark(path, task="task_fixture", handle="term_fixture", revision="fixture", size=4096, kind=kind)
    marker = path / scratch.MARKER
    data = json.loads(marker.read_text())
    marker.write_text(json.dumps({**data, "pid": pid, "started": ""}))  # the start tick was another pid's


def variant(old, new):
    """Run a source mutant in memory, separate from the production module."""
    source = Path(scratch.__file__).read_text()
    assert source.count(old) == 1, old
    module = types.ModuleType("scratch_mutant")
    exec(compile(source.replace(old, new), scratch.__file__, "exec"), module.__dict__)
    return module


def test_tmp_consumes_same_budget_before_writes(layout):
    export = make_tree(layout.temp_roots[0] / "export")
    (export / "bundle").write_bytes(b"b" * (768 * 1024))
    dest = layout.suite / "clean" / "new"

    def blocked(allocator):
        try:
            with allocator.reserve(dest, 512 * 1024):
                return False
        except scratch.Refused:
            return True

    assert blocked(layout)
    assert not dest.parent.exists()
    mutant = variant("roots | temp_trees(self.temp_roots, depth=2) | local", "roots | local")
    assert not blocked(mutant.Allocator(layout.project, layout.suite, layout.temp_roots, layout.limit))


@pytest.fixture
def release_fixture(layout, monkeypatch):
    repo = layout.project
    runtime = repo / ".runtime"
    proc = repo.parent / "empty-proc"
    proc.mkdir()
    cfg = disk_guard.DiskConfig(backup_root=str(repo.parent / "backups"))
    monkeypatch.setattr(disk_guard, "_pushed", lambda *_: True)

    def remove(path, *, worktree=False):
        return disk_guard.backup_and_remove(
            disk_guard.Candidate(path, "worktree" if worktree else "clean", worktree),
            repo, runtime, cfg, apply=True, now=time.time(), proc=str(proc),
            settled={"task_fixture"}, cache_root=layout.suite, allocator=layout,
        )

    def copy(name, *, worktree=False):
        path = layout.managed / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if worktree:
            git(repo, "worktree", "add", "--detach", str(path))
        else:
            path.mkdir()
            for name in git(repo, "ls-files").splitlines():     # a whole copy: an absent tracked file is a deletion
                (path / name).parent.mkdir(parents=True, exist_ok=True)
                (path / name).write_bytes((repo / name).read_bytes())
            (path / clean_copy.MARKER).write_text(json.dumps({"main": str(repo), "rev": git(repo, "rev-parse", "HEAD")}))
        seed_owner(path, 2147483647, kind="worktree" if worktree else "clean")
        return path

    return copy, remove, proc


@pytest.mark.parametrize("ignored", [False, True])
def test_nested_repositories_restore_whole(release_fixture, ignored, tmp_path):
    copy, remove, _proc = release_fixture
    tree = copy("nested", worktree=True)
    inner = tree / (".runtime/inner" if ignored else "inner")
    inner.mkdir(parents=True)
    git(inner, "init", "-q")
    (inner / "committed").write_bytes(b"first revision")
    git(inner, "add", "committed")
    git(inner, "commit", "-qm", "inner history")
    (inner / "draft").write_bytes(b"\x00unfinished")
    row = remove(tree, worktree=True)
    assert not row["removed"] and row["kept"].startswith("directory entry in its dirt"), row
    assert (inner / "draft").is_file()
    # ... and the archive writer still takes the whole repository, should that keep ever be lifted
    backup = tmp_path / "backup"
    backup.mkdir()
    disk_guard._tar(backup, "whole.tar.gz", tree, [str(inner.relative_to(tree)) + "/"])
    restore = tmp_path / "restore"
    with tarfile.open(backup / "whole.tar.gz") as tar:
        tar.extractall(restore, filter="data")
    nested = restore / inner.relative_to(tree)
    assert git(nested, "show", "HEAD:committed") == "first revision"
    assert (nested / "draft").read_bytes() == b"\x00unfinished"


def test_clean_dirt_preserves_build_named_file_and_symlinks(release_fixture):
    copy, remove, _proc = release_fixture
    tree = copy("build-files")
    (tree / "build").mkdir()
    (tree / "build" / "handwritten").write_bytes(b"unique")
    (tree / "reference").symlink_to("/nonexistent/draft")
    (tree / "directory-link").symlink_to("build", target_is_directory=True)
    row = remove(tree)
    assert row["removed"], row
    with tarfile.open(Path(row["backup"]) / "untracked.tar.gz") as tar:
        assert tar.extractfile("build/handwritten").read() == b"unique"
        assert tar.getmember("reference").linkname == "/nonexistent/draft"
        assert tar.getmember("directory-link").linkname == "build"


@pytest.mark.parametrize("kind", ["directory", "symlink"])
def test_clean_copy_with_git_metadata_is_held(release_fixture, kind):
    copy, remove, _proc = release_fixture
    tree = copy("own-history")
    if kind == "symlink":
        (tree / ".git").symlink_to(tree.parent)
    else:
        git(tree, "init", "-q")
    assert "Git metadata" in remove(tree)["kept"]
    assert tree.is_dir()


def test_hash_mismatch_at_unpack_keeps_source(release_fixture, monkeypatch):
    copy, remove, _proc = release_fixture
    tree = copy("hash")
    (tree / "draft").write_bytes(b"before")
    extract = tarfile.TarFile.extract

    def corrupt(archive, member, path, **kwargs):
        extract(archive, member, path, **kwargs)
        if member.name == "draft":
            (path / "draft").write_bytes(b"broken")

    monkeypatch.setattr(tarfile.TarFile, "extract", corrupt)
    row = remove(tree)
    assert row["kept"] == "dirt backup failed" and not row["removed"]
    assert (tree / "draft").read_bytes() == b"before"


def test_rechecks_process_after_backup(release_fixture, monkeypatch):
    copy, remove, proc = release_fixture
    tree = copy("late-reader")
    (tree / "draft").write_text("keep")
    write = disk_guard._write_backup

    def backup(*args, **kwargs):
        size = write(*args, **kwargs)
        (proc / "123").mkdir()
        (proc / "123" / "cwd").symlink_to(tree)
        return size

    monkeypatch.setattr(disk_guard, "_write_backup", backup)
    row = remove(tree)
    assert "open file" in row["kept"] and not row["removed"]
    assert tree.is_dir()


@pytest.mark.parametrize("kind", ["cmdline", "maps", "uninspectable", "system", "worker-in-system"])
def test_worker_and_system_process_distinction(layout, monkeypatch, kind):
    path = make_tree(layout.managed / "referenced")
    seed_owner(path, 2147483647)
    proc = layout.project.parent / "proc"
    pid = proc / "123"
    pid.mkdir(parents=True)
    name = "/usr/bin/ssh-agent" if kind == "system" else "/usr/bin/python3"
    targets = [
        name, f"--directory={path}" if kind == "cmdline" else "-D",
    ]
    (pid / "cmdline").write_bytes(os.fsencode("\0".join(targets) + "\0"))
    if kind == "maps":
        (pid / "maps").write_text(f"00000000-00010000 r--p 00000000 00:01 123 {path}/file (deleted)\n")
    if kind in {"system", "worker-in-system"}:
        uid = os.geteuid()
        (pid / "cgroup").write_text(f"0::/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/ssh-agent.service\n")
    if kind in {"uninspectable", "system", "worker-in-system"}:
        iterdir = Path.iterdir

        def denied(target):
            if target == pid / "fd":
                raise PermissionError(errno.EACCES, "fixture denial")
            return iterdir(target)

        monkeypatch.setattr(Path, "iterdir", denied)
    hold = scratch.removal_hold(layout, path, {"task_fixture"}, proc=str(proc))
    assert bool(hold) == (kind != "system")


def test_unreadable_process_and_mount_tables_hold(layout, monkeypatch):
    path = make_tree(layout.managed / "unreadable")
    seed_owner(path, 2147483647)
    assert scratch.removal_hold(layout, path, {"task_fixture"}, proc=str(path / "missing")) == "process table unreadable"
    read = Path.read_text

    def denied(target, *args, **kwargs):
        if target == Path("/proc/self/mountinfo"):
            raise PermissionError(errno.EACCES, "fixture denial")
        return read(target, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", denied)
    assert scratch.mounted_below(path)


def test_owner_record_identity_and_changes(layout, monkeypatch):
    path = make_tree(layout.managed / "original")
    seed_owner(path, 2147483647)
    other = make_tree(layout.managed / "replacement")
    (other / scratch.MARKER).parent.mkdir()
    (other / scratch.MARKER).write_bytes((path / scratch.MARKER).read_bytes())
    assert not scratch.owner(other)

    def change(*_args, **_kwargs):
        scratch.record_size(path, 123)
        return {}

    monkeypatch.setattr(disk_guard, "busy_paths", change)
    assert scratch.removal_hold(layout, path, {"task_fixture"}) == "allocation changed during inspection"


def test_allocator_scope_even_when_temp_roots_overlap(layout, monkeypatch):
    parent = layout.project.parent
    external = parent / "external"
    monkeypatch.setattr(scratch, "EXTERNAL_ROOTS", (external,))
    allocator = scratch.Allocator(layout.project, layout.suite, (parent, layout.project / "scratch"))
    target = make_tree(parent / "actual")
    alias = parent / "alias"
    alias.symlink_to(target)
    assert allocator.permits(target)
    assert not allocator.permits(alias)
    assert not allocator.permits(external / "tree")
    assert not allocator.permits(parent / ".config" / "tree")
    assert not allocator.permits(layout.project / "scratch" / "tree")
    assert not allocator.permits(parent / "outside" / "deeper" / "tree")
    assert not allocator.permits(target / "nested")


def test_git_removal_refusal_keeps_worktree(release_fixture, monkeypatch):
    copy, remove, _proc = release_fixture
    tree = copy("git-refuses", worktree=True)
    remove_git = disk_guard._git_err

    def refuse(path, *args, **kwargs):
        if args[:2] == ("worktree", "remove"):
            return 1, "simulated git refusal"
        return remove_git(path, *args, **kwargs)

    monkeypatch.setattr(disk_guard, "_git_err", refuse)
    assert not remove(tree, worktree=True)["removed"]
    assert (tree / ".git").is_file()




def test_live_build_source_held_at_release(layout, release_fixture):
    copy, remove, _proc = release_fixture
    tree = copy("live-source", worktree=True)
    marker = layout.suite / "serve" / "live" / ".dist_marker.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"source": str(tree / "packages/web/dist")}))
    assert "live build" in remove(tree, worktree=True)["kept"]
    assert tree.is_dir()




def test_failed_fresh_copy_clears_its_allocation_and_keeps_preexisting_path(layout, monkeypatch):
    monkeypatch.setattr(clean_copy, "_allocator", lambda *_: layout)
    dest = layout.managed / "failed"

    def fail(_main, _sha, path, _paths):
        (Path(path) / "partial").write_bytes(b"new")
        raise clean_copy.Refused("fixture extraction failure")

    monkeypatch.setattr(clean_copy, "_extract", fail)
    with pytest.raises(clean_copy.Refused, match="fixture extraction failure"):
        clean_copy.make(str(dest), main=str(layout.project), allow_ram=True)
    assert not dest.exists()
    dest.mkdir()
    (dest / "preexisting").write_text("keep")
    with pytest.raises(clean_copy.Refused, match="already exists"):
        clean_copy.make(str(dest), main=str(layout.project), allow_ram=True)
    assert (dest / "preexisting").read_text() == "keep"


def test_failed_fresh_worktree_releases_its_registration(layout, monkeypatch):
    monkeypatch.setattr(clean_copy, "_allocator", lambda *_: layout)
    dest = layout.managed / "failed-worktree"
    original = clean_copy._linked_git

    def fail(tree, operation, *args, **kwargs):
        if operation == "populate":
            raise clean_copy.Refused("fixture checkout failure")
        return original(tree, operation, *args, **kwargs)

    monkeypatch.setattr(clean_copy, "_linked_git", fail)
    with pytest.raises(clean_copy.Refused, match="fixture checkout failure"):
        clean_copy.allocate_worktree(str(dest), main=str(layout.project))
    assert not dest.exists()
    assert dest not in scratch.registered(layout.project)


def test_refresh_other_task_and_rm_cannot_release_copy(layout, release_fixture, monkeypatch):
    copy, _remove, _proc = release_fixture
    path = copy("assigned")
    monkeypatch.setattr(clean_copy, "_allocator", lambda *_: layout)
    monkeypatch.setattr(clean_copy, "_worker_identity", lambda *_: ("task_other", "term_other"))
    with pytest.raises(clean_copy.Refused, match="fresh copy"):
        clean_copy.refresh(str(path), main=str(layout.project))
    with pytest.raises(clean_copy.Refused, match="reaped after task settlement"):
        clean_copy.remove(str(path), main=str(layout.project))
    assert path.is_dir()


def test_admission_reaps_owned_tree_before_refusal(layout, release_fixture, monkeypatch):
    copy, _remove, _proc = release_fixture
    done = copy("settled-for-admission")
    layout.limit = layout.usage()
    view = disk_guard.OrcaView(tasks={"task_fixture": "completed"}, handles=set())
    monkeypatch.setattr(disk_guard, "read_orca_view", lambda *_: view)
    dest = layout.managed / "next"
    with layout.reserve(dest, layout.limit // 2):
        assert not done.exists()


def test_legacy_birth_record_is_adopted_without_marker(layout, release_fixture, monkeypatch):
    copy, _remove, _proc = release_fixture
    done = copy("legacy")
    legacy = layout.suite / "clean" / done.name
    legacy.parent.mkdir()
    done.rename(legacy)
    (legacy / scratch.MARKER).unlink()
    runtime = layout.project / ".runtime"
    disk_guard.record_owner(runtime, legacy, env={"ORCA_TERMINAL_HANDLE": "term_fixture",
                                                  "ORCA_TASK_ID": "task_fixture"}, born=True)
    view = disk_guard.OrcaView(tasks={"task_fixture": "completed"}, handles=set())
    monkeypatch.setattr(disk_guard, "read_orca_view", lambda *_: view)
    # an applying owner pass prunes <backup_root>/<YYYY-MM-DD> older than 14 days
    # (disk_guard.prune_backups).  The default root is the host's own backup folder: keep it.
    cfg = disk_guard.DiskConfig(backup_root=str(layout.suite / "backups"))
    result = disk_guard.owner_pass(layout.suite, layout.project, runtime, cfg,
                                   apply=True, force_scope=layout)
    assert result["rows"][0]["removed"], result
    assert not legacy.exists()


def test_du_error_and_timeout_are_charged_per_path(layout, monkeypatch):
    unreadable, timed_out, good = (layout.suite / name for name in ("bad", "slow", "good"))

    def du(args, **_kwargs):
        path = args[-1]
        if path == timed_out:
            raise subprocess.TimeoutExpired(args, 45)
        if path == unreadable:
            return subprocess.CompletedProcess(args, 1, f"4096\t{path}\n", "permission denied")
        return subprocess.CompletedProcess(args, 0, f"8192\t{path}\n", "")

    monkeypatch.setattr(scratch.subprocess, "run", du)
    total, problems = scratch.measure({unreadable, good})
    assert total == 5 * 2**30 + 4096 + 8192
    assert problems == {unreadable: "permission denied"}
    with pytest.raises(scratch.Refused, match="budget is unknown"):
        scratch.measure({unreadable, timed_out, good})


def test_local_release_uses_same_scope_and_protects_a_live_owner(layout, release_fixture, monkeypatch):
    copy, _remove, _proc = release_fixture
    dest = copy("local-release")
    monkeypatch.setattr(clean_copy, "_allocator", lambda *_: layout)
    monkeypatch.delenv("ORCA_TASK_ID", raising=False)
    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)
    marker = dest / scratch.MARKER
    mark = scratch.owner(dest)
    live_pid = os.getpid()
    marker.write_text(json.dumps({**mark, "task": f"local_{live_pid}", "handle": "", "pid": live_pid, "started": ""}))
    with pytest.raises(clean_copy.Refused, match=f"owner pid {live_pid} is alive"):
        clean_copy.release(str(dest), main=str(layout.project), apply=True)
    marker.write_text(json.dumps({**mark, "task": "local_2147483647", "handle": ""}))
    assert clean_copy.release(str(dest), main=str(layout.project))["would"]
    assert dest.is_dir()
    assert clean_copy.release(str(dest), main=str(layout.project), apply=True)["removed"]
    assert not dest.exists()


def test_scan_ignores_its_own_argv_but_checks_its_descriptors(layout):
    path = make_tree(layout.managed / "own-argv")
    proc = layout.project.parent / "proc"
    pid = proc / str(os.getpid())
    (pid / "fd").mkdir(parents=True)
    (pid / "cmdline").write_bytes(os.fsencode(f"python\0clean_copy.py\0release\0{path}\0"))
    assert disk_guard.busy_paths([path], str(proc), strict=True) == {}
    (pid / "fd" / "10").symlink_to(path / "producer.toml")
    assert disk_guard.busy_paths([path], str(proc), strict=True) == {str(path): os.getpid()}


def test_concurrent_allocations_share_one_reservation_lock(layout):
    contender = layout.suite / "clean" / "contender"
    first = layout.suite / "wt" / "first"

    def admitted(allocator, blocked):
        started = Event()

        def reserve():
            started.set()
            with allocator.reserve(contender, 4096):
                return True

        with ThreadPoolExecutor() as pool:
            with allocator.locked():
                result = pool.submit(reserve)
                assert started.wait(5)
                if blocked:
                    with pytest.raises(TimeoutError):
                        result.result(timeout=0.25)
                else:
                    assert result.result(timeout=5)
            assert result.result(timeout=5)

    admitted(layout, blocked=True)
    mutant = variant("fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)", "pass")
    admitted(mutant.Allocator(layout.project, layout.suite, layout.temp_roots, layout.limit), blocked=False)


def test_normal_copy_and_worktree_entry_points(layout, monkeypatch):
    monkeypatch.setattr(clean_copy, "_allocator", lambda *_: layout)
    monkeypatch.setattr(clean_copy, "_record_owner", lambda *_: "")
    monkeypatch.setattr(disk_guard, "terminal_identity", lambda *_: {})
    monkeypatch.setenv("ORCA_TASK_ID", "task_fixture")
    monkeypatch.setenv("ORCA_TERMINAL_HANDLE", "term_fixture")
    for kind, allocate in [
        ("clean", lambda dst: clean_copy.make(str(dst), main=str(layout.project), allow_ram=True)),
        ("worktree", lambda dst: clean_copy.allocate_worktree(str(dst), main=str(layout.project))),
    ]:
        dest = layout.managed / kind
        allocate(dest)
        row = scratch.owner(dest)
        assert row["kind"] == kind
        assert row["task"] == "task_fixture" and row["pid"] == os.getppid()
        assert abs(row["time"] - time.time()) < 60
        assert row["rev"] == git(layout.project, "rev-parse", "HEAD")
        assert row["reservedBytes"] >= 64 * 1024
        assert row["allocatedBytes"] > 0
        assert (dest / "data.bin").read_bytes() == (layout.project / "data.bin").read_bytes()


@pytest.mark.parametrize(("rule", "old", "new", "expected"), [
    ("owner", 'if record.get("pid") and record["pid"] != release_pid and owner_alive(\n'
              '            record["pid"], str(record.get("started") or ""),\n'
              '            record["time"] if type(record.get("time")) in (int, float) else 0.0):',
     "if False:", "owner pid"),
    ("settled", 'if not record.get("task") or record["task"] not in settled:', "if False:", "settlement"),
    ("open", "if busy_paths([path], proc, strict=True, ignore_argv=ignore_argv):", "if False:", "open file"),
    ("unmarked", "def owner(path: Path) -> dict:",
     'def owner(path: Path) -> dict:\n    return {"pid": 2147483647, "task": "task_fixture"}\n\ndef old_owner(path: Path):',
     "unmarked"),
    ("scope", "if not (allocator.permits(path) or lane) or mounted_below(path):", "if mounted_below(path):",
     "outside allocator"),
    ("mount", "if not (allocator.permits(path) or lane) or mounted_below(path):", "if not (allocator.permits(path) or lane):",
     "contains a mount"),
])
def test_removal_rule_and_mutant(layout, monkeypatch, rule, old, new, expected):
    path = (layout.project.parent / ".config" / "keep" if rule == "scope"
            else layout.suite / "clean" / "copy")
    make_tree(path)
    if rule != "unmarked":
        seed_owner(path, os.getpid() if rule == "owner" else 2147483647)
    settled = set() if rule == "settled" else {"task_fixture"}
    proc = layout.project.parent / "proc"
    proc.mkdir()
    if rule == "open":
        process = proc / "123"
        (process / "fd").mkdir(parents=True)
        (process / "fd" / "7").symlink_to(path / "producer.toml")
    if rule == "mount":
        monkeypatch.setattr(scratch, "mounted_below", lambda _: True)
    assert expected in scratch.removal_hold(layout, path, settled, proc=str(proc))
    mutant = variant(old, new)
    mutant.mounted_below = scratch.mounted_below
    assert mutant.removal_hold(layout, path, settled, proc=str(proc)) == ""
    assert path.is_dir()


def test_guarded_dry_run_and_removal(layout, monkeypatch):
    path = layout.suite / "clean" / "settled"
    path.mkdir(parents=True)
    (path / "data.bin").write_bytes((layout.project / "data.bin").read_bytes())
    (path / clean_copy.MARKER).write_text(json.dumps({"main": str(layout.project),
                                                     "rev": git(layout.project, "rev-parse", "HEAD")}))
    seed_owner(path, 2147483647)
    monkeypatch.setattr(disk_guard, "_pushed", lambda *_: True)
    proc = layout.project.parent / "proc"
    proc.mkdir()
    runtime = layout.project / ".runtime"
    cfg = disk_guard.DiskConfig(backup_root=str(runtime / "dirt"))
    candidate = disk_guard.Candidate(path=path, kind="clean", git=False)
    settled = {"task_fixture"}
    dry = disk_guard.backup_and_remove(candidate, layout.project, runtime, cfg, apply=False, now=time.time(),
                                       proc=str(proc), settled=settled, cache_root=layout.suite)
    assert dry["would"] and path.exists() and not runtime.exists()
    done = disk_guard.backup_and_remove(candidate, layout.project, runtime, cfg, apply=True, now=time.time(),
                                        proc=str(proc), settled=settled, cache_root=layout.suite)
    assert done["removed"] and not path.exists()


def test_real_open_descriptor_holds_settled_copy(layout):
    path = make_tree(layout.suite / "clean" / "open")
    seed_owner(path, 2147483647)
    proc = layout.project.parent / "proc"
    proc.mkdir()
    (proc / str(os.getpid())).symlink_to(Path("/proc") / str(os.getpid()))
    with (path / "producer.toml").open():
        assert "open file" in scratch.removal_hold(layout, path, {"task_fixture"}, proc=str(proc))
    assert scratch.removal_hold(layout, path, {"task_fixture"}, proc=str(proc)) == ""


def test_live_unmarked_export_notice_and_keep(layout, monkeypatch):
    path = make_tree(layout.temp_roots[0] / "live-export")
    proc = layout.project.parent / "proc"
    pid = proc / "123"
    pid.mkdir(parents=True)
    (pid / "cwd").symlink_to(path)
    (pid / "cmdline").write_bytes(b"git\0")
    (pid / "environ").write_bytes(b"ORCA_TERMINAL_HANDLE=term_deadbeef\0")
    original_scan = scratch.unmarked_exports

    def scan():
        return original_scan(layout.temp_roots[0], proc)
    assert scan() == [(path, "term_deadbeef")]
    monkeypatch.setattr(guardian.scratch_allocator, "unmarked_exports", scan)
    notices = []
    stub = types.SimpleNamespace(binding={"handle": "term_coordinator"}, incident_at={}, project=layout.project,
                                 orca=lambda *args: notices.append(args))
    stub._incident = lambda *_args, **kw: stub.incident_at.update({kw["key"]: kw["now"]})
    guardian.Guardian._notice_scratch_exports(stub, 900)  # no allocator tool in this project: nothing to say
    assert not notices and not stub.incident_at
    (layout.project / "tools").mkdir()
    (layout.project / "tools/clean_copy.py").touch()
    guardian.Guardian._notice_scratch_exports(stub, 1000)
    guardian.Guardian._notice_scratch_exports(stub, 1060)
    assert len(notices) == 1
    assert notices[0][notices[0].index("--to") + 1] == "term_deadbeef"
    assert str(path) in notices[0][-1]
    stale = {"remove": [{"path": str(path), "mb": 10}]}
    apply = tmp_sweep.apply_plan(stale, layout.project / "log.jsonl", proc=str(proc))
    assert apply[0]["why"] == "worker tree: allocator settlement required"
    assert path.exists()
    seed_owner(path, os.getpid())
    assert scan() == []
    mutant = variant("and not owner(path)}", "}")
    assert mutant.unmarked_exports(layout.temp_roots[0], proc) == [(path, "term_deadbeef")]


@pytest.mark.parametrize("worktree,where", [(True, ".runtime/build/nested"), (False, "tools/node_modules/nested")])
def test_nested_git_inside_excluded_directory_is_held(release_fixture, worktree, where):
    copy, remove, _proc = release_fixture
    path = copy("skipped-repo", worktree=worktree)
    inner = path / where
    inner.mkdir(parents=True)
    git(inner, "init", "-q")
    (inner / "unshared").write_text("inner history")
    git(inner, "add", "unshared")
    git(inner, "commit", "-qm", "inner only")
    row = remove(path, worktree=worktree)
    assert row["kept"].startswith("nested Git metadata")
    assert git(inner, "show", "HEAD:unshared") == "inner history"


@pytest.mark.parametrize("signal_name", ["SIGTERM", "SIGKILL"])
def test_interrupted_extraction_can_release_from_allocation_record(layout, release_fixture, signal_name):
    import signal
    import sys

    _copy, remove, _proc = release_fixture
    path = layout.managed / "partial"
    sha = git(layout.project, "rev-parse", "HEAD")
    child = """
import os, sys, time
from pathlib import Path
from scratch_allocator import mark
path = Path(sys.argv[1])
path.mkdir(parents=True)
mark(path, task="task_fixture", handle="", revision=sys.argv[2], size=4096, kind="clean", pid=os.getpid())
(path / "interrupted-file").write_bytes(b"partial bytes")
print("extracting", flush=True)
time.sleep(30)
"""
    with subprocess.Popen([sys.executable, "-c", child, str(path), sha], stdout=subprocess.PIPE,
                          env=dict(os.environ, PYTHONPATH=str(Path(scratch.__file__).parent))) as process:
        try:
            assert process.stdout.readline() == b"extracting\n"
        finally:
            process.send_signal(getattr(signal, signal_name))
    assert process.returncode == -getattr(signal, signal_name)
    assert not (path / clean_copy.MARKER).exists()
    row = remove(path)
    assert row["removed"], row
    with tarfile.open(Path(row["backup"]) / "untracked.tar.gz") as backup:
        assert backup.extractfile("interrupted-file").read() == b"partial bytes"


def test_restore_both_patches_with_textconv_and_custom_prefix(layout, release_fixture, tmp_path):
    copy, remove, _proc = release_fixture
    project = layout.project
    (project / "tracked").write_text("base\n")
    (project / ".gitattributes").write_text("tracked diff=hide\n")
    git(project, "add", "tracked", ".gitattributes")
    git(project, "commit", "-qm", "track a path with a diff driver")
    git(project, "config", "diff.hide.textconv", "true")
    git(project, "config", "diff.noprefix", "true")
    path = copy("with-patches", worktree=True)
    (path / "tracked").write_text("staged\n")
    git(path, "add", "tracked")
    (path / "tracked").write_text("working\n")
    (path / "data.bin").write_bytes(b"\0binary patch")
    row = remove(path, worktree=True)
    assert row["removed"], row
    backup = Path(row["backup"])
    restore = tmp_path / "restore"
    git(project, "worktree", "add", "--detach", str(restore))
    git(restore, "apply", "--cached", "--binary", str(backup / "index.patch"))
    git(restore, "apply", "--binary", str(backup / "dirt.patch"))
    assert git(restore, "show", ":tracked") == "staged"
    assert (restore / "tracked").read_text() == "working\n"
    assert (restore / "data.bin").read_bytes() == b"\0binary patch"


def test_valid_but_incomplete_patch_keeps_source(release_fixture, monkeypatch):
    copy, remove, _proc = release_fixture
    path = copy("incomplete-patch", worktree=True)
    (path / "data.bin").write_bytes(b"changed")
    read_dirt = disk_guard._dirt

    def incomplete(worktree):
        _, untracked, ignored = read_dirt(worktree)
        return b"", untracked, ignored

    monkeypatch.setattr(disk_guard, "_dirt", incomplete)
    row = remove(path, worktree=True)
    assert "dirt.patch restored index differs" in row["kept"]
    assert (path / "data.bin").read_bytes() == b"changed"


@pytest.mark.parametrize("reference", ["relative", "environment", "relative-environment"])
def test_process_references_to_copy_hold(layout, reference):
    path = make_tree(layout.managed / "relative-target")
    proc = path.parent / "proc"
    process = proc / "123"
    (process / "fd").mkdir(parents=True)
    (process / "cwd").symlink_to(path.parent)
    (process / "cmdline").write_bytes(b"python\0--source=relative-target/AGENTS.md\0" if reference == "relative"
                                      else b"python\0")
    env_path = str(path) if reference == "environment" else path.name
    (process / "environ").write_bytes(os.fsencode(f"PRODUCER_TASK_COPY={env_path}\0") if reference != "relative" else b"")
    assert disk_guard.busy_paths([path], str(proc), strict=True) == {str(path): 123}


def test_explicit_release_ignores_only_ancestor_arguments(layout, monkeypatch):
    path = make_tree(layout.managed / "absolute-target")
    seed_owner(path, 2147483647)
    proc = path.parent / "proc"
    parent = proc / "123"
    (parent / "fd").mkdir(parents=True)
    (parent / "status").write_text("PPid:\t1\n")
    (parent / "cmdline").write_bytes(os.fsencode(f"bash\0-c\0clean_copy release {path} --apply\0"))
    monkeypatch.setattr(disk_guard.os, "getppid", lambda: 123)
    ancestors = disk_guard.release_ancestors(str(proc))
    assert disk_guard.busy_paths([path], str(proc), strict=True) == {str(path): 123}
    assert not scratch.removal_hold(layout, path, {"task_fixture"}, proc=str(proc), ignore_argv=ancestors)
    (parent / "fd" / "7").symlink_to(path / "producer.toml")
    assert "open file" in scratch.removal_hold(layout, path, {"task_fixture"}, proc=str(proc), ignore_argv=ancestors)


def test_allocation_wait_announces_and_times_out(layout, monkeypatch, capsys):
    monkeypatch.setattr(scratch, "LOCK_WAIT_SECONDS", 0.02)
    with layout.locked(), pytest.raises(scratch.Refused, match="allocation lock is still busy"):
        with layout.locked():
            pytest.fail("overlapping lock was admitted")
    assert "waiting for the allocation lock" in capsys.readouterr().err


def test_existing_sparse_checkout_restores_excluded_edits(layout, release_fixture):
    copy, remove, _proc = release_fixture
    (layout.project / "extra").write_text("extra base")
    git(layout.project, "add", "extra")
    git(layout.project, "commit", "-qm", "also track a sparsely excluded file")
    path = copy("sparse-patches", worktree=True)
    git(path, "sparse-checkout", "set", "--no-cone", "/.gitignore")
    assert not (path / "extra").exists()
    (path / "data.bin").write_bytes(b"edited")
    row = remove(path, worktree=True)
    assert row["removed"], row
    patch = (Path(row["backup"]) / "dirt.patch").read_bytes()
    assert b"data.bin" in patch and b"extra" not in patch


def test_backup_source_changed_after_write_is_held(release_fixture, monkeypatch):
    copy, remove, _proc = release_fixture
    tree = copy("changing-source")
    (tree / "notes").write_text("before")
    backup = disk_guard._write_backup

    def change(*args, **kwargs):
        size = backup(*args, **kwargs)
        (tree / "notes").write_text("after")
        return size

    monkeypatch.setattr(disk_guard, "_write_backup", change)
    assert remove(tree)["kept"] == "copy changed during backup verification"
    assert (tree / "notes").read_text() == "after"


def test_nested_git_pointer_keeps_source(release_fixture, tmp_path):
    copy, remove, _proc = release_fixture
    tree = copy("nested-pointer", worktree=True)
    inner = tree / "inner"
    inner.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    (inner / ".git").write_text(f"gitdir: {external}\n")
    (inner / "unshared").write_text("save me")
    row = remove(tree, worktree=True)
    assert "nested Git pointer" in row["kept"]
    assert (inner / "unshared").read_text() == "save me"


def test_live_build_source_appearing_during_backup_keeps_copy(layout, release_fixture, monkeypatch):
    copy, remove, _proc = release_fixture
    tree = copy("became-live")
    (tree / "notes").write_text("preserve")
    calls = iter([(None, ""), (None, str(tree))])
    monkeypatch.setattr(disk_guard, "live_increment", lambda _: next(calls))
    row = remove(tree)
    assert row["kept"] == "allocation or live build source changed during backup"
    assert tree.is_dir()


def test_allocated_worktree_with_foreign_git_lock_is_held(layout, release_fixture):
    copy, remove, _proc = release_fixture
    tree = copy("foreign-lock", worktree=True)
    git(layout.project, "worktree", "lock", "--reason", "operator hold", str(tree))
    assert remove(tree, worktree=True)["kept"] == disk_guard.LOCKED_KEPT
    assert tree.is_dir()


@pytest.mark.parametrize("reason", ["running", "terminal-list", "live-user"])
def test_explicit_release_preserves_foreign_tasks(layout, release_fixture, monkeypatch, reason):
    copy, _remove, _proc = release_fixture
    tree = copy("foreign")
    monkeypatch.setattr(clean_copy, "_allocator", lambda _: layout)
    monkeypatch.setattr(clean_copy, "_worker_identity", lambda _: ("task_other", "term_other"))
    state = "running" if reason == "running" else "completed"
    view = types.SimpleNamespace(tasks={"task_fixture": state}, handles=None if reason == "terminal-list" else {})
    monkeypatch.setattr(disk_guard, "read_orca_view", lambda *_: view)
    monkeypatch.setattr(disk_guard, "live_users", lambda *_, **_kw: {str(tree): [{}]} if reason == "live-user" else {})
    def proceed(*_args, **_kwargs):
        return {"removed": True}
    monkeypatch.setattr(disk_guard, "backup_and_remove", proceed)
    hold = {"running": "has not settled", "terminal-list": "terminal list is unreadable",
            "live-user": "terminal or launch uses"}
    with pytest.raises(clean_copy.Refused, match=hold[reason]):
        clean_copy.release(str(tree), main=str(layout.project), apply=True)


def test_wrong_cgroup_does_not_exempt_systemd_argv(layout, monkeypatch):
    path = make_tree(layout.managed / "cgroup-test")
    proc = path.parent / "proc"
    process = proc / "123"
    (process / "fd").mkdir(parents=True)
    (process / "cmdline").write_bytes(b"/usr/lib/systemd/systemd\0--user\0")
    (process / "cgroup").write_text("0::/unverified.scope\n")
    read_bytes = Path.read_bytes

    def denied(target):
        if target == process / "environ":
            raise PermissionError(errno.EACCES, "fixture denial", target)
        return read_bytes(target)

    monkeypatch.setattr(Path, "read_bytes", denied)
    assert disk_guard.busy_paths([path], str(proc), strict=True) == {str(path): 123}


def test_physical_free_floor_refuses_under_logical_budget(layout, monkeypatch):
    path = layout.managed / "floor"
    monkeypatch.setattr(scratch, "free_bytes", lambda _: 8191)
    monkeypatch.setattr(disk_guard, "owner_pass", lambda *_args, **_kwargs: {"rows": []})
    with pytest.raises(scratch.Refused, match="would leave less than"):
        with layout.reserve(path, 4096, floor=4096):
            pytest.fail("admitted below physical floor")
    assert not path.parent.exists()






def test_assume_unchanged_cannot_hide_worktree_edit(release_fixture):
    copy, remove, _proc = release_fixture
    tree = copy("assumed", worktree=True)
    git(tree, "update-index", "--assume-unchanged", "data.bin")
    (tree / "data.bin").write_bytes(b"edited")
    row = remove(tree, worktree=True)
    assert "dirt.patch restored index differs" in row["kept"]
    assert (tree / "data.bin").read_bytes() == b"edited"


def test_archive_source_rehash_catches_edit_after_restore(release_fixture, monkeypatch):
    copy, remove, _proc = release_fixture
    tree = copy("racing-restore")
    (tree / "notes").write_text("before")
    extract = tarfile.TarFile.extract

    def change(archive, member, path, **kwargs):
        result = extract(archive, member, path, **kwargs)
        (tree / "notes").write_text("after")
        return result

    monkeypatch.setattr(tarfile.TarFile, "extract", change)
    row = remove(tree)
    assert row["kept"] == "dirt backup failed"
    assert (tree / "notes").read_text() == "after"


def test_source_recheck_invalidates_changed_legacy_receipt(layout, release_fixture, monkeypatch):
    copy, _remove, proc = release_fixture
    tree = copy("formerly-owned")
    (tree / scratch.MARKER).unlink()
    runtime = layout.project / ".runtime"
    disk_guard.record_owner(runtime, tree, env={"ORCA_TERMINAL_HANDLE": "term_fixture",
                                                "ORCA_TASK_ID": "task_fixture"}, born=True)
    candidate = disk_guard.Candidate(tree, "clean", False)
    legacy = disk_guard.owned_records(runtime, [candidate])[str(tree)]
    candidate.owner = legacy
    monkeypatch.setattr(disk_guard, "owned_records", lambda *_: {str(tree): dict(legacy, task="different")})
    cfg = disk_guard.DiskConfig(backup_root=str(layout.project.parent / "backups"))
    row = disk_guard.backup_and_remove(candidate, layout.project, runtime, cfg, apply=True, now=time.time(),
                                      proc=str(proc), settled={"task_fixture"}, cache_root=layout.suite,
                                      allocator=layout, legacy=legacy)
    assert row["kept"] == "legacy owner changed during backup"
    assert tree.is_dir()


def test_unreadable_directory_is_held_even_if_tree_has_no_visible_marker(layout, monkeypatch):
    path = layout.temp_roots[0] / "uninspectable"
    path.mkdir()

    def walk(_path, *, onerror, followlinks):
        onerror(PermissionError("fixture denial"))

    monkeypatch.setattr(scratch.os, "walk", walk)
    assert scratch.contains_tree(path)


def test_invalid_allocation_marker_blocks_legacy_adoption(layout, release_fixture, monkeypatch):
    copy, _remove, proc = release_fixture
    tree = copy("invalid-marker")
    legacy = layout.suite / "clean" / tree.name
    legacy.parent.mkdir()
    tree.rename(legacy)
    runtime = layout.project / ".runtime"
    disk_guard.record_owner(runtime, legacy, env={"ORCA_TERMINAL_HANDLE": "term_fixture",
                                                  "ORCA_TASK_ID": "task_fixture"}, born=True)
    (legacy / scratch.MARKER).write_text("{}")
    monkeypatch.setattr(disk_guard, "read_orca_view", lambda *_: disk_guard.OrcaView(
        tasks={"task_fixture": "completed"}, handles=set()))
    result = disk_guard.owner_pass(layout.suite, layout.project, runtime, disk_guard.DiskConfig(),
                                   apply=False, proc=str(proc), force_scope=layout)
    assert result["rows"] == [] and legacy.is_dir()


def test_new_worktree_configures_sparse_checkout_before_populating(layout, monkeypatch):
    old_report = layout.project / "work/agents/reports/2026_10_01_old.md"
    old_report.parent.mkdir(parents=True)
    old_report.write_text("dated report")
    git(layout.project, "add", str(old_report))
    git(layout.project, "commit", "-qm", "report fixture")
    monkeypatch.delenv("FULL_CHECKOUT", raising=False)
    monkeypatch.setattr(clean_copy, "_allocator", lambda _: layout)
    populate = clean_copy._linked_git
    seen = []

    def inspect(tree, operation, *args, **kwargs):
        result = populate(tree, operation, *args, **kwargs)
        if operation == "populate":
            seen.append(git(tree.path, "config", "--bool", "core.sparseCheckout"))
            assert not (tree.path / old_report.relative_to(layout.project)).exists()
        return result

    monkeypatch.setattr(clean_copy, "_linked_git", inspect)
    clean_copy.allocate_worktree(str(layout.managed / "sparse-first"), main=str(layout.project))
    assert seen == ["true"]


def test_interrupted_manifest_write_keeps_previous_marker(layout, monkeypatch):
    path = layout.managed / "manifest"
    path.mkdir(parents=True)
    old = {"rev": "old"}
    clean_copy._write_marker(str(path), old)

    def interrupted(_info, stream, **_kwargs):
        stream.write('{"rev":')
        raise OSError("fixture disk error")

    monkeypatch.setattr(clean_copy.json, "dump", interrupted)
    with pytest.raises(OSError, match="fixture disk error"):
        clean_copy._write_marker(str(path), {"rev": "new"})
    assert clean_copy._read_marker(str(path)) == old
    assert {file.name for file in path.iterdir()} == {clean_copy.MARKER}


# ---------------------------------------------------------------- R4: the R3 read's deletion paths
def tracked_folder(repo):
    (repo / "lib").mkdir()
    (repo / "lib/code.txt").write_text("tracked\n")
    (repo / ".gitignore").write_text(".runtime/\nbuild/\nmirrors/\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "tracked folder")


def history(folder, *args):
    folder.mkdir(parents=True, exist_ok=True)
    git(folder, "init", "-q", *args)
    (folder / "only").write_text("only copy")
    git(folder, "add", "only")
    git(folder, "commit", "-qm", "only here")
    return git(folder, "rev-parse", "HEAD")


@pytest.mark.parametrize("extra", ["history-only", "side-branch"])
def test_repository_inside_tracked_folder_of_worktree_is_held(layout, release_fixture, extra):
    tracked_folder(layout.project)
    copy, remove, _proc = release_fixture
    tree = copy("tracked-nested", worktree=True)
    inner = tree / "lib"
    git(inner, "init", "-q")
    git(inner, "add", "code.txt")
    git(inner, "commit", "-qm", "only copy of this history")
    only = git(inner, "rev-parse", "HEAD")
    if extra == "side-branch":
        git(inner, "checkout", "-qb", "side")
        (inner / "code.txt").write_text("second version, only here\n")
        git(inner, "commit", "-qam", "side")
        git(inner, "checkout", "-q", "-")
    row = remove(tree, worktree=True)
    assert row.get("kept") == "nested Git repository is not whole in the backup: lib/.git", row
    assert git(inner, "cat-file", "-t", only) == "commit"


@pytest.mark.parametrize("worktree,where", [(True, "build/mirror.git"), (True, "node_modules/mirror.git"),
                                            (False, "node_modules/mirror.git"), (True, "build")])
@pytest.mark.parametrize("packed", [False, True])
def test_bare_repository_in_excluded_folder_is_held(layout, release_fixture, worktree, where, packed):
    tracked_folder(layout.project)
    copy, remove, _proc = release_fixture
    tree = copy("bare", worktree=worktree)
    source = layout.project.parent / "source"
    only = history(source)
    (tree / where).parent.mkdir(parents=True, exist_ok=True)
    git(layout.project, "clone", "-q", "--bare", str(source), str(tree / where))
    if packed:  # packed-refs alone: the refs/ folder may be gone
        git(tree / where, "gc", "-q")
        for folder in sorted((tree / where / "refs").rglob("*"), reverse=True):
            folder.rmdir()
        (tree / where / "refs").rmdir()
    row = remove(tree, worktree=worktree)
    assert row.get("kept") == f"bare Git repository in excluded directory: {where}", row
    assert (tree / where / "HEAD").is_file() and only


def test_repository_with_files_the_backup_drops_is_held(layout, release_fixture):
    """An ignored bare repository is listed file by file, and a ref named ``build`` falls out of that list."""
    tracked_folder(layout.project)
    copy, remove, _proc = release_fixture
    tree = copy("dropped-ref", worktree=True)
    source = layout.project.parent / "source"
    only = history(source)
    git(layout.project, "clone", "-q", "--bare", str(source), str(tree / "mirrors/m.git"))
    git(tree / "mirrors/m.git", "update-ref", "refs/heads/build", only)
    assert (tree / "mirrors/m.git/refs/heads/build").is_file()
    row = remove(tree, worktree=True)
    assert row.get("kept") == "nested Git repository is not whole in the backup: mirrors/m.git", row
    assert tree.is_dir()


@pytest.mark.parametrize("sparse", [False, True])
@pytest.mark.parametrize("bits", [("--skip-worktree",), ("--assume-unchanged",),
                                  ("--skip-worktree", "--assume-unchanged")])
def test_hidden_tracked_edit_is_never_lost(layout, release_fixture, monkeypatch, sparse, bits):
    monkeypatch.delenv("FULL_CHECKOUT", raising=False)
    tracked_folder(layout.project)
    copy, remove, _proc = release_fixture
    tree = copy("hidden", worktree=True)
    if sparse:
        clean_copy.slim_worktree(str(tree), fresh=True)
    for bit in bits:
        git(tree, "update-index", bit, "lib/code.txt")
    (tree / "lib/code.txt").write_text("private local override, only here\n")
    row = remove(tree, worktree=True)
    if tree.exists():
        assert row["kept"].startswith("tracked restore verification failed"), row
        assert (tree / "lib/code.txt").read_text() == "private local override, only here\n"
    else:
        assert b"private local override" in (Path(row["backup"]) / "dirt.patch").read_bytes()


@pytest.mark.parametrize("state", ["unchanged", "absent"])
def test_skip_worktree_without_an_edit_does_not_hold(layout, release_fixture, state):
    tracked_folder(layout.project)
    copy, remove, _proc = release_fixture
    tree = copy("quiet-bit", worktree=True)
    git(tree, "update-index", "--skip-worktree", "lib/code.txt")
    if state == "absent":
        (tree / "lib/code.txt").unlink()
    row = remove(tree, worktree=True)
    assert row["removed"], row


@pytest.mark.parametrize("worker", [False, True])
def test_refresh_never_deletes_through_a_replaced_folder_link(layout, tmp_path, monkeypatch, worker):
    repo = layout.project
    (repo / "a-first").mkdir()
    (repo / "data").mkdir()
    (repo / "data/old.txt").write_text("v1")
    (repo / "a-first/gone.txt").write_text("v1")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "a")
    first = git(repo, "rev-parse", "HEAD")
    git(repo, "rm", "-q", "data/old.txt", "a-first/gone.txt")
    git(repo, "commit", "-qm", "b")
    monkeypatch.setattr(clean_copy, "_allocator", lambda _: layout)
    monkeypatch.setenv("ORCA_TASK_ID", "task_fixture")
    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)
    copy = layout.managed / "linked" if worker else tmp_path / "served"
    clean_copy.make(str(copy), rev=first, main=str(repo), allow_ram=True, worker=worker)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "old.txt").write_text("someone else's file")
    (copy / "data/old.txt").unlink()
    (copy / "data").rmdir()
    (copy / "data").symlink_to(outside)
    with pytest.raises(clean_copy.Refused, match="data is a link now"):
        clean_copy.refresh(str(copy), rev="HEAD", main=str(repo), worker=worker)
    assert (outside / "old.txt").read_text() == "someone else's file"
    assert (copy / "a-first/gone.txt").is_file()  # refused before the first unlink
    assert clean_copy._read_marker(str(copy))["rev"] == first
    with pytest.raises(clean_copy.Refused, match="data is a link now"):
        clean_copy._unlink(str(copy), "data/old.txt")


KILLED_WORKTREE = """
import os, signal, sys
from pathlib import Path
import clean_copy, scratch_allocator
project, suite, point = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
allocator = scratch_allocator.Allocator(project, suite, (project.parent / "system-tmp",), 2**30)
clean_copy._allocator = lambda main: allocator
die = lambda: signal.raise_signal(signal.SIGKILL)
real = clean_copy._linked_git
def git(tree, operation, *args, **kwargs):
    if operation == "populate":
        if point == "as-population-starts":
            die()
        try:  # a required filter that fails ends Git after the earlier files, before it writes the index
            real(tree, operation, "-c", "filter.stop.smudge=false", "-c", "filter.stop.required=true", *args, **kwargs)
        except clean_copy.Refused:
            (tree.admin / "index.lock").touch()  # what a killed Git leaves behind
            die()
    return real(tree, operation, *args, **kwargs)
clean_copy._linked_git = git
if point == "before-sparse":
    clean_copy.slim_worktree = lambda *a, **k: die()
clean_copy.allocate_worktree("killed", main=project)
"""


@pytest.fixture
def killed_worktree(layout, release_fixture, monkeypatch):
    import signal
    import sys

    repo = layout.project
    (repo / ".gitattributes").write_text("z-last filter=stop\n")
    (repo / "z-last").write_text("never written\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "a file whose checkout can be interrupted")
    _copy, _remove, proc = release_fixture
    monkeypatch.setattr(clean_copy, "_allocator", lambda _: layout)
    monkeypatch.delenv("ORCA_TASK_ID", raising=False)
    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)
    real = disk_guard.busy_paths
    monkeypatch.setattr(disk_guard, "busy_paths", lambda roots, _proc="/proc", **kw: real(roots, str(proc), **kw))

    def kill(point):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "ORCA_"))}
        env["PYTHONPATH"] = str(Path(scratch.__file__).parent)
        done = subprocess.run([sys.executable, "-c", KILLED_WORKTREE, str(repo), str(layout.suite), point],
                              env=env, capture_output=True, text=True, timeout=60)
        assert done.returncode == -signal.SIGKILL, done.stderr
        path = layout.managed / "killed"
        marker = path / scratch.MARKER
        record = json.loads(marker.read_text())
        assert "allocatedBytes" not in record
        marker.write_text(json.dumps({**record, "pid": 2147483647}))  # the killed command's shell is gone too
        index = Path(git(path, "rev-parse", "--path-format=absolute", "--git-path", "index"))
        assert not index.exists()
        return path

    return kill


@pytest.mark.parametrize("point", ["before-sparse", "as-population-starts", "mid-checkout"])
def test_worktree_killed_at_checkout_can_be_released(layout, killed_worktree, tmp_path, point):
    path = killed_worktree(point)
    if point == "mid-checkout":
        assert (path / "data.bin").is_file() and not (path / "z-last").exists()
        (path / "data.bin").write_bytes(b"edited after the kill")
    (path / "notes").write_bytes(b"written after the kill")
    row = clean_copy.release(str(path), main=str(layout.project), apply=True)
    assert row["removed"] and not path.exists(), row
    assert path not in scratch.registered(layout.project)
    restored = tmp_path / "restored"
    with tarfile.open(Path(row["backup"]) / "untracked.tar.gz") as tar:
        tar.extractall(restored, filter="data")
    assert (restored / "notes").read_bytes() == b"written after the kill"
    if point == "mid-checkout":
        assert (restored / "data.bin").read_bytes() == b"edited after the kill"
    assert not (restored / ".git").exists()
    assert "git apply" not in (Path(row["backup"]) / "HEAD.txt").read_text()


def test_worktree_killed_at_checkout_keeps_a_file_changed_during_backup(layout, killed_worktree, monkeypatch):
    path = killed_worktree("as-population-starts")
    (path / "notes").write_text("before")
    write = disk_guard._write_backup

    def change(*args, **kwargs):
        size = write(*args, **kwargs)
        (path / "late").write_text("arrived during the backup")
        return size

    monkeypatch.setattr(disk_guard, "_write_backup", change)
    with pytest.raises(clean_copy.Refused, match="copy changed during backup verification"):
        clean_copy.release(str(path), main=str(layout.project), apply=True)
    assert (path / "late").is_file()


def test_finished_worktree_that_lost_its_index_is_held(layout, release_fixture):
    copy, remove, _proc = release_fixture
    tree = copy("lost-index", worktree=True)
    scratch.record_size(tree, 4096)
    Path(git(tree, "rev-parse", "--path-format=absolute", "--git-path", "index")).unlink()
    assert not remove(tree, worktree=True)["removed"]
    assert tree.is_dir()


@pytest.mark.parametrize("where", ["inner", "mirrors/bare.git"])
def test_packed_repository_in_clean_copy_restores_as_a_repository(release_fixture, tmp_path, where):
    copy, remove, _proc = release_fixture
    tree = copy("packed")
    inner = tree / where
    only = history(inner)
    if where.endswith(".git"):
        git(tree.parent, "clone", "-q", "--bare", str(inner), str(tmp_path / "bare"))
        import shutil
        shutil.rmtree(inner)
        (tmp_path / "bare").rename(inner)
    git(inner, "gc", "-q")
    row = remove(tree)
    restored = tmp_path / "restored"
    if where == "inner":
        assert not row["removed"] and row["kept"] == disk_guard.NESTED_REPO, row
        assert git(inner, "rev-parse", "HEAD") == only
        return
    assert row["removed"], row
    with tarfile.open(Path(row["backup"]) / "untracked.tar.gz") as tar:
        tar.extractall(restored, filter="fully_trusted")
    assert git(restored / where, "rev-parse", "HEAD") == only


@pytest.mark.parametrize("variable,released", [("OLDPWD", True), ("REFERENCE", False)])
def test_explicit_release_ignores_only_the_invoking_shells_oldpwd(layout, release_fixture, monkeypatch,
                                                                   variable, released):
    copy, _remove, proc = release_fixture
    tree = copy("oldpwd")
    for pid in (os.getpid(), os.getppid()):
        fake = proc / str(pid)
        (fake / "fd").mkdir(parents=True)
        (fake / "cmdline").write_bytes(b"python3\0")
        (fake / "status").write_text("PPid:\t1\n")
        (fake / "environ").write_bytes(f"{variable}={tree}".encode() + b"\0")
        (fake / "maps").write_text("")
        (fake / "cwd").symlink_to(layout.project)
        (fake / "root").symlink_to("/")
    ancestors = disk_guard.release_ancestors(str(proc))
    assert bool(disk_guard.busy_paths([tree], str(proc), strict=True, ignore_argv=ancestors)) is not released
    # Outside an explicit release, and for any other process, OLDPWD still counts.
    assert disk_guard.busy_paths([tree], str(proc), strict=True)
    (proc / "999999").mkdir()
    for name in ("fd", "cmdline", "maps"):
        (proc / "999999" / name).symlink_to(proc / str(os.getpid()) / name)
    (proc / "999999" / "environ").write_bytes(f"OLDPWD={tree}".encode() + b"\0")
    (proc / "999999" / "cwd").symlink_to(layout.project)
    (proc / "999999" / "root").symlink_to("/")
    assert disk_guard.busy_paths([tree], str(proc), strict=True, ignore_argv=ancestors)


@pytest.mark.parametrize("apply", [False, True])
def test_owner_pass_still_expires_old_backups(layout, release_fixture, apply):
    copy, _remove, proc = release_fixture
    copy("owned")
    root = layout.project.parent / "backups"
    for name in ("2000-01-01", "2999-01-01", "keep-me"):
        (root / name).mkdir(parents=True)
    view = {"ok": False}
    cfg = disk_guard.DiskConfig(backup_root=str(root), backup_keep_days=14)
    done = disk_guard.owner_pass(layout.suite, layout.project, layout.project / ".runtime", cfg, apply=apply,
                                 proc=str(proc), force_scope=layout, orca=lambda *_: view)
    assert (root / "2000-01-01").exists() is not apply
    assert (root / "2999-01-01").is_dir() and (root / "keep-me").is_dir()
    assert done["backupsPruned"] == ([str(root / "2000-01-01")] if apply else [])


# ---------------------------------------------------------------- R3 guards that had no test
def test_repository_appearing_during_backup_keeps_worktree(layout, release_fixture, monkeypatch):
    tracked_folder(layout.project)
    copy, remove, _proc = release_fixture
    tree = copy("late-repository", worktree=True)
    (tree / "notes").write_text("dirt")
    write = disk_guard._write_backup

    def init(*args, **kwargs):
        size = write(*args, **kwargs)
        git(tree / "lib", "init", "-q")
        return size

    monkeypatch.setattr(disk_guard, "_write_backup", init)
    assert remove(tree, worktree=True)["kept"] == "copy changed during backup verification"
    assert (tree / "lib/.git").is_dir()


@pytest.mark.parametrize("failing_call", [1, 2, 3])
def test_failed_repository_scan_keeps_source(release_fixture, monkeypatch, failing_call):
    copy, remove, _proc = release_fixture
    tree = copy("unscannable")
    (tree / "notes").write_text("keep")
    scan = disk_guard._nested_git_hold
    calls = []

    def fail(*args, **kwargs):
        calls.append(1)
        if len(calls) == failing_call:
            raise OSError("fixture scan error")
        return scan(*args, **kwargs)

    monkeypatch.setattr(disk_guard, "_nested_git_hold", fail)
    row = remove(tree)
    assert not row["removed"] and tree.is_dir()
    assert ("cannot inspect" in row["kept"]) == (failing_call < 3)


def test_incomplete_index_patch_keeps_source(release_fixture, monkeypatch):
    copy, remove, _proc = release_fixture
    tree = copy("staged", worktree=True)
    (tree / "data.bin").write_text("staged only\n")
    git(tree, "add", "data.bin")
    (tree / "data.bin").write_text("worktree\n")
    monkeypatch.setattr(disk_guard, "_index_patch", lambda _: b"")
    assert remove(tree, worktree=True)["kept"].startswith("tracked restore verification failed: index.patch")
    assert git(tree, "show", ":data.bin") == "staged only"


def test_symlinked_nested_git_is_named_as_a_pointer(layout, release_fixture, tmp_path):
    tracked_folder(layout.project)
    copy, remove, _proc = release_fixture
    tree = copy("linked-git", worktree=True)
    external = tmp_path / "external"
    history(external)
    (tree / "lib/.git").symlink_to(external / ".git")
    assert remove(tree, worktree=True)["kept"].startswith("nested Git pointer")
    assert tree.is_dir()


def test_backup_refuses_a_nested_git_pointer_member(tmp_path):
    (tmp_path / "inner").mkdir()
    (tmp_path / "inner/.git").write_text("gitdir: /elsewhere\n")
    with pytest.raises(OSError, match="nested Git pointer"):
        disk_guard._backup_entries(tmp_path, ["inner"])


def test_refreshed_copy_is_judged_by_its_manifest_not_the_first_revision(layout, release_fixture):
    copy, remove, _proc = release_fixture
    repo = layout.project
    tree = copy("refreshed")
    first = git(repo, "rev-parse", "HEAD")
    (repo / "data.bin").write_text("second\n")
    git(repo, "commit", "-qam", "second")
    record = scratch.owner(tree)
    (tree / scratch.MARKER).write_text(json.dumps({**record, "rev": first}))
    (tree / "data.bin").write_text("second\n")
    (tree / clean_copy.MARKER).write_text(json.dumps({"main": str(repo), "rev": git(repo, "rev-parse", "HEAD")}))
    row = remove(tree)
    assert row["removed"] and not row["dirty"], row


def test_external_diff_driver_does_not_shape_the_backup(layout, release_fixture):
    copy, remove, _proc = release_fixture
    tree = copy("external-diff", worktree=True)
    git(layout.project, "config", "diff.external", "false")
    (tree / "data.bin").write_text("edited\n")
    row = remove(tree, worktree=True)
    assert row["removed"], row
    assert b"+edited" in (Path(row["backup"]) / "dirt.patch").read_bytes()


def test_a_project_without_git_has_no_registered_worktrees(layout, tmp_path):
    """The Guardian's owner pass runs for such a project every tick; it must not report a failure, nor read a parent."""
    plain = layout.project / "plain-folder-inside-a-repository"
    plain.mkdir()
    assert scratch.registered(plain) == set()
    broken = tmp_path / "broken"
    (broken / ".git").mkdir(parents=True)
    with pytest.raises(scratch.Refused, match="cannot read registered worktrees"):
        scratch.registered(broken)


# ------------------------------------------------------------ R5: the age rules stay, behind the allocator's holds
RULES = ("v1", "stray", "lane")


def supported(function, **kwargs):
    """Pass only what the revision under test accepts, so an older tree fails on its behaviour."""
    known = inspect.signature(function).parameters
    return {name: value for name, value in kwargs.items() if name in known}


def commit_file(repo, name, text):
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    git(repo, "add", "-f", name)
    git(repo, "commit", "-qm", name)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def aged(layout, tmp_path, monkeypatch):
    """One fixture project judged by each age rule: settled copies (wt/), strays and Orca lanes."""
    layout.suite.mkdir(parents=True, exist_ok=True)  # the stray rule compares drives with it
    git(layout.project, "branch", "-M", "master")
    commit_file(layout.project, ".gitignore", ".runtime/\nnotes.log\n")
    commit_file(layout.project, "lib/code.txt", "v1\n")
    monkeypatch.setattr(disk_guard, "_pushed", lambda *_: True)
    proc = tmp_path / "aged-proc"
    proc.mkdir()
    cfg = disk_guard.DiskConfig(prune_below_gb=1e9, prune_target_gb=1e9, backup_root=str(tmp_path / "aged-bk"))
    runtime = layout.project / ".runtime"
    lanes = tmp_path / "workspaces/project"
    world = types.SimpleNamespace(layout=layout, proc=proc, cfg=cfg, runtime=runtime, lanes=lanes, calls=[],
                                  refuse=(), tasks=[], terminals=[], later=time.time() + 90000)

    def where(rule, name="settled"):
        return {"v1": layout.suite / "wt" / name, "stray": tmp_path / "documents" / name, "lane": lanes / name}[rule]

    def tree(rule, name="settled"):
        path = where(rule, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        git(layout.project, "worktree", "add", "-q", "--detach", str(path))
        return path

    def orca(*args, **_):
        world.calls.append(args)
        if args[:2] == ("worktree", "list"):
            return {"worktrees": [{"path": str(p), "branch": "refs/heads/fix/" + p.name} for p in lanes.iterdir()]}
        if args[:2] == ("worktree", "rm"):
            force = "--force" in args
            if ("force" if force else "plain") in world.refuse:
                raise RuntimeError("refused")
            git(layout.project, "worktree", "remove", "--force", args[3].removeprefix("path:"))
            return {}
        if args[:2] == ("orchestration", "task-list"):
            return {"tasks": list(world.tasks)}
        return {"terminals": list(world.terminals), "totalCount": len(world.terminals),
                "hostScope": {"hostIds": ["local"], "omittedHostIds": []}}

    def run(rule, apply=True):
        if rule == "v1":
            return disk_guard.guard_tick(layout.suite, layout.project, runtime, cfg, now=world.later, apply=apply,
                                         proc=str(proc), orca=orca)
        if rule == "stray":
            return disk_guard.stray_worktrees_pass(layout.suite, layout.project, runtime, cfg, apply=apply,
                                                   now=world.later, proc=str(proc),
                                                   **supported(disk_guard.stray_worktrees_pass, orca=orca))
        return disk_guard.orca_worktrees_pass(
            layout.project, runtime, root=lanes, apply=apply, orca=orca, now=world.later, proc=str(proc),
            lane_scripts=lambda: [],
            **supported(disk_guard.orca_worktrees_pass, cfg=cfg, cache_root=layout.suite))

    world.where, world.tree, world.run, world.orca = where, tree, run, orca
    return world


@pytest.mark.parametrize("rule", RULES)
def test_age_rule_removes_a_settled_tree_and_saves_ignored_files(aged, rule):
    tree = aged.tree(rule)
    (tree / "notes.log").write_text("learner notes\n")
    aged.run(rule, apply=False)
    assert tree.is_dir()
    done = aged.run(rule)
    assert not tree.exists(), done
    rows = [json.loads(line) for line in (aged.runtime / disk_guard.LOG_NAME).read_text().splitlines()]
    assert rows[-1]["removed"] and rows[-1]["path"] == str(tree), rows[-1]
    with tarfile.open(Path(rows[-1]["backup"]) / "ignored.tar.gz") as tar:
        assert tar.getnames() == ["notes.log"]


def hidden_edit(tree):
    git(tree, "update-index", "--skip-worktree", "lib/code.txt")
    (tree / "lib/code.txt").write_text("only here\n")
    return tree / "lib/code.txt"


def repository_in_tracked_folder(tree):
    git(tree / "lib", "init", "-q")
    git(tree / "lib", "add", "-f", "code.txt")
    git(tree / "lib", "commit", "-qm", "only")
    return tree / "lib/.git/HEAD"


def bare_repository_in_build_output(tree):
    git(tree, "init", "-q", "--bare", str(tree / "dist/m.git"))
    return tree / "dist/m.git/HEAD"


@pytest.mark.parametrize("rule", RULES)
@pytest.mark.parametrize("shape", [hidden_edit, repository_in_tracked_folder, bare_repository_in_build_output])
def test_age_rule_keeps_work_git_status_does_not_show(aged, rule, shape):
    tree = aged.tree(rule)
    witness = shape(tree)
    control = aged.tree(rule, "control")
    done = aged.run(rule)
    assert witness.is_file(), done
    assert not control.exists(), done


def fake_process(proc, tree):
    """One /proc entry that names ``tree`` only in its environment."""
    fake = proc / "999999"
    (fake / "fd").mkdir(parents=True)
    for name in ("cmdline", "maps"):
        (fake / name).write_bytes(b"")
    (fake / "environ").write_bytes(f"DATA={tree}".encode() + b"\0")
    (fake / "cwd").symlink_to("/")
    (fake / "root").symlink_to("/")
    return fake


@pytest.mark.parametrize("rule", RULES)
def test_age_rule_holds_a_tree_a_process_names_only_in_its_environment(aged, rule):
    tree = aged.tree(rule)
    fake = fake_process(aged.proc, tree)
    aged.run(rule)
    assert tree.is_dir()
    (fake / "environ").write_bytes(b"")
    done = aged.run(rule)
    assert not tree.exists(), done


@pytest.mark.parametrize("rule", RULES)
def test_age_rule_never_removes_an_allocation_record(aged, rule):
    tree = aged.tree(rule)
    control = aged.tree(rule, "control")
    seed_owner(tree, 2147483647, kind="worktree")
    done = aged.run(rule)
    assert tree.is_dir() and not control.exists(), done


@pytest.mark.parametrize("rule", RULES)
def test_age_rule_keeps_a_ref_on_reflog_only_commits(aged, rule):
    tree = aged.tree(rule)
    base = git(tree, "rev-parse", "HEAD")
    only = commit_file(tree, "lib/code.txt", "committed only here\n")
    git(tree, "reset", "-q", "--hard", base)
    done = aged.run(rule)
    assert not tree.exists(), done
    assert git(aged.layout.project, "for-each-ref", "--contains", only, "--format=%(refname)")


def test_age_rule_keeps_a_clone_and_a_foreign_worktree_under_wt(aged, tmp_path):
    clone = aged.where("v1", "clone")
    clone.parent.mkdir(parents=True)
    git(tmp_path, "clone", "-q", str(aged.layout.project), str(clone))
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q")
    commit_file(other, "a", "a\n")
    foreign = aged.where("v1", "foreign")
    git(other, "worktree", "add", "-q", "--detach", str(foreign))
    control = aged.tree("v1", "control")
    done = aged.run("v1")
    assert clone.is_dir() and foreign.is_dir() and not control.exists(), done
    assert any(str(clone) in text and "own or symlinked Git metadata" in text for text in done["incidents"]), done


def test_a_link_that_replaced_a_planned_copy_is_not_followed(aged):
    tree = aged.tree("v1")
    plan = disk_guard.make_plan(aged.layout.suite, aged.layout.project, now=aged.later, proc=str(aged.proc),
                                runtime=aged.runtime)
    assert [c.path for c in plan.removable] == [tree], [(str(c.path), c.verdict) for c in plan.candidates]
    other = aged.tree("v1", "newer")  # the plan never judged this one
    git(aged.layout.project, "worktree", "remove", "--force", str(tree))
    tree.symlink_to(other, target_is_directory=True)
    done = disk_guard.prune(plan, aged.layout.suite, aged.layout.project, aged.runtime, aged.cfg, apply=True,
                            now=aged.later, proc=str(aged.proc), **supported(disk_guard.prune, orca=aged.orca))
    assert other.is_dir() and (other / "lib/code.txt").exists(), done


def test_held_settled_copy_is_reported(aged):
    tree = aged.tree("v1")
    hidden_edit(tree)
    done = aged.run("v1")
    assert any(str(tree) in text for text in done["incidents"]), done


def test_other_drives_are_reached_only_as_orca_lanes(aged, tmp_path, monkeypatch):
    """The sandbox stand-in for /var/mnt: everything under it is outside the rules, except a direct lane."""
    monkeypatch.setattr(scratch, "EXTERNAL_ROOTS", (tmp_path / "workspaces",))
    lane = aged.tree("lane")
    deep = aged.lanes.parent / "elsewhere/tree"
    deep.parent.mkdir(parents=True)
    git(aged.layout.project, "worktree", "add", "-q", "--detach", str(deep))
    done = aged.run("stray")
    assert lane.is_dir() and deep.is_dir(), done
    done = aged.run("lane")
    assert not lane.exists() and deep.is_dir(), done


def test_lane_link_and_foreign_repository_are_never_removed(aged, tmp_path):
    target = aged.tree("stray", "target")
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q", "-b", "master")
    commit_file(other, "a", "a\n")
    aged.lanes.mkdir(parents=True)
    (aged.lanes / "link").symlink_to(target)
    git(other, "worktree", "add", "-q", "--detach", str(aged.lanes / "foreign"))
    done = aged.run("lane")
    assert target.is_dir() and (aged.lanes / "foreign").is_dir() and not done["removed"], done
    assert not any(call[:2] == ("worktree", "rm") for call in aged.calls), aged.calls


@pytest.mark.parametrize("refuse,removed,forced", [((), True, False), (("plain",), True, True),
                                                  (("plain", "force"), False, False)])
def test_lane_goes_through_orca_and_a_refusal_keeps_it(aged, refuse, removed, forced):
    tree = aged.tree("lane")
    aged.refuse = refuse
    done = aged.run("lane")
    assert tree.exists() is not removed, done
    assert done["removed"] == ([str(tree)] if removed else [])
    row = [json.loads(line) for line in (aged.runtime / disk_guard.LOG_NAME).read_text().splitlines()][-1]
    assert (row["kind"], row["removed"], row["forced"]) == ("orca-worktree", removed, forced), row
    if not removed:
        assert done["rows"][0]["verdict"].startswith("orca worktree rm failed")


def test_lane_landed_only_in_local_master_is_removed(aged, monkeypatch):
    monkeypatch.setattr(disk_guard, "_pushed", lambda *_: False)  # on no origin branch
    tree = aged.tree("lane")
    head = commit_file(tree, "landed.txt", "landed\n")
    git(aged.layout.project, "merge", "-q", "--ff-only", head)
    done = aged.run("lane")
    assert not tree.exists(), done


def test_held_and_removable_lanes_are_listed(aged):
    hidden_edit(aged.tree("lane", "held-lane"))
    aged.tree("lane", "ready-lane")
    aged.run("lane", apply=False)
    assert "ready-lane" in disk_guard.orca_worktrees_line(aged.runtime)
    aged.run("lane")
    line = disk_guard.orca_worktrees_line(aged.runtime)
    assert "settled but held" in line and "held-lane" in line, line


@pytest.mark.parametrize("status", ["completed", "dispatched"])
def test_owner_pass_releases_a_recorded_lane_once_its_task_is_over(aged, tmp_path, monkeypatch, status):
    monkeypatch.setattr(scratch, "EXTERNAL_ROOTS", (tmp_path / "workspaces",))
    tree = aged.tree("lane")
    deeper = aged.lanes / "folder/deeper"
    deeper.parent.mkdir()
    git(aged.layout.project, "worktree", "add", "-q", "--detach", str(deeper))
    (tree / "lib/code.txt").write_text("dirt\n")
    aged.runtime.mkdir(exist_ok=True)
    for path in (tree, deeper):
        disk_guard.record_owner(aged.runtime, path, born=True,
                                env={"ORCA_TERMINAL_HANDLE": "term_fixture", "ORCA_TASK_ID": "task_fixture"})

    def orca(*args, **_):
        if args[:2] == ("orchestration", "task-list"):
            return {"tasks": [{"id": "task_fixture", "status": status}]}
        return {"terminals": [], "totalCount": 0, "hostScope": {"hostIds": ["local"], "omittedHostIds": []}}

    aged.cfg.owner_grace_hours = 0
    done = disk_guard.owner_pass(
        aged.layout.suite, aged.layout.project, aged.runtime, aged.cfg, apply=True, proc=str(aged.proc), orca=orca,
        force_scope=aged.layout, now=aged.later, **supported(disk_guard.owner_pass, lane_root=aged.lanes))
    assert tree.exists() is (status != "completed") and deeper.is_dir(), done
    if status == "completed":
        row = next(row for row in done["rows"] if row["path"] == str(tree))
        assert b"dirt" in (Path(row["backup"]) / "dirt.patch").read_bytes()


def test_lane_drive_alarm(aged, tmp_path, monkeypatch):
    aged.lanes.mkdir(parents=True)
    low = disk_guard.DiskConfig(prune_below_gb=0, lane_warn_below_gb=1e9)
    done = disk_guard.guard_tick(aged.layout.suite, aged.layout.project, aged.runtime, low, proc=str(aged.proc),
                                 lane_root=aged.lanes)
    assert done["laneWarn"] and "Orca lane drive" in done["laneWarn"], done
    fine = disk_guard.DiskConfig(prune_below_gb=0, lane_warn_below_gb=1e-9)
    assert not disk_guard.guard_tick(aged.layout.suite, aged.layout.project, aged.runtime, fine,
                                     proc=str(aged.proc), lane_root=aged.lanes)["laneWarn"]
    gone = disk_guard.guard_tick(aged.layout.suite, aged.layout.project, aged.runtime, low, proc=str(aged.proc),
                                 lane_root=tmp_path / "unmounted")
    assert "not there" in gone["laneWarn"], gone
    g = guardian.Guardian(guardian.GuardianConfig(disk=low), orca=lambda *_, **__: {}, runtime=aged.runtime,
                          project=aged.layout.project)
    seen = []
    monkeypatch.setattr(g, "_incident", lambda kind, detail, **_: seen.append((kind, detail)))
    monkeypatch.setattr(disk_guard, "CACHE_ROOT", aged.layout.suite)
    monkeypatch.setattr(guardian, "CHILD_WT_ROOT", str(aged.lanes))
    g._disk_step(1000.0)
    assert [detail for kind, detail in seen if kind == "disk-lane-low"], seen


def test_project_config_turns_the_lane_drive_alarm_on():
    assert guardian.load_config(Path(disk_guard.__file__).resolve().parent.parent).disk.lane_warn_below_gb == 20


@pytest.mark.parametrize("move", ["checkout-away", "reset-hard"])
def test_release_keeps_a_ref_on_reflog_only_commits(layout, release_fixture, move):
    copy, remove, _proc = release_fixture
    base = git(layout.project, "rev-parse", "HEAD")
    tree = copy("reflog", worktree=True)
    first = commit_file(tree, "one.txt", "one\n")
    only = commit_file(tree, "two.txt", "two\n")
    git(tree, *(("checkout", "-q", "--detach", base) if move == "checkout-away" else ("reset", "-q", "--hard", base)))
    row = remove(tree, worktree=True)
    assert row["removed"], row
    refs = git(layout.project, "for-each-ref", "--format=%(objectname)", "refs/backup/reflog").splitlines()
    assert refs == [only] and git(layout.project, "merge-base", "--is-ancestor", first, only) == "", (row, refs)


def test_reflog_ref_that_cannot_be_written_keeps_the_tree(layout, release_fixture):
    copy, remove, _proc = release_fixture
    base = git(layout.project, "rev-parse", "HEAD")
    tree = copy("blocked", worktree=True)
    commit_file(tree, "one.txt", "one\n")
    git(tree, "reset", "-q", "--hard", base)
    git(layout.project, "update-ref", "refs/backup/reflog/blocked", base)  # a ref where the folder must go
    row = remove(tree, worktree=True)
    assert tree.is_dir() and "reflog" in row.get("kept", ""), row


@pytest.mark.parametrize("group,released", [(0, True), (1, False)])
def test_explicit_release_ignores_a_pipe_siblings_oldpwd(layout, release_fixture, group, released):
    copy, _remove, proc = release_fixture
    tree = copy("piped")
    fake = proc / "999999"
    (fake / "fd").mkdir(parents=True)
    for name in ("cmdline", "maps"):
        (fake / name).write_bytes(b"")
    (fake / "environ").write_bytes(f"OLDPWD={tree}".encode() + b"\0")
    (fake / "stat").write_text(f"999999 (a) b) S 4000000 {os.getpgrp() + group} 1 0\n")
    (fake / "cwd").symlink_to(layout.project)
    (fake / "root").symlink_to("/")
    held = disk_guard.busy_paths([tree], str(proc), strict=True, ignore_argv={4000000})
    assert bool(held) is not released
    assert disk_guard.busy_paths([tree], str(proc), strict=True)  # outside a release it counts
    (fake / "cwd").unlink()
    (fake / "cwd").symlink_to(tree)  # a sibling standing in the copy is a user in any case
    assert disk_guard.busy_paths([tree], str(proc), strict=True, ignore_argv={4000000})


def test_oldpwd_of_the_releaser_counts_outside_a_release(layout, release_fixture):
    copy, _remove, proc = release_fixture
    tree = copy("own-oldpwd")
    fake = proc / str(os.getpid())
    (fake / "fd").mkdir(parents=True)
    for name in ("cmdline", "maps"):
        (fake / name).write_bytes(b"")
    (fake / "environ").write_bytes(f"OLDPWD={tree}".encode() + b"\0")
    (fake / "cwd").symlink_to(layout.project)
    (fake / "root").symlink_to("/")
    assert disk_guard.busy_paths([tree], str(proc), strict=True)


def test_rm_verb_takes_no_other_project(layout, tmp_path, capsys):
    marked = tmp_path / "marked"
    marked.mkdir()
    (marked / "precious").write_text("keep")
    (marked / clean_copy.MARKER).write_text(json.dumps({"main": "/nowhere", "rev": "x"}))
    try:
        code = clean_copy.main(["rm", str(marked), "--main-repo", str(tmp_path)])
    except SystemExit as stop:
        code = stop.code
    assert code and (marked / "precious").is_file()


def test_folder_link_inside_a_nested_repository_must_be_archived(tmp_path):
    inner = tmp_path / "tree/lib/.git"
    (inner / "real").mkdir(parents=True)
    (inner / "HEAD").write_text("ref: refs/heads/x\n")
    (inner / "link").symlink_to("real")
    tree = tmp_path / "tree"
    assert disk_guard._nested_git_hold(tree, worktree=True, archived={"lib/.git/HEAD"})
    assert not disk_guard._nested_git_hold(tree, worktree=True, archived={"lib/.git/HEAD", "lib/.git/link"})


def torn_worktree(copy):
    tree = copy("killed", worktree=True)
    Path(git(tree, "rev-parse", "--path-format=absolute", "--git-path", "index")).unlink()
    return tree


def test_index_appearing_during_the_backup_keeps_a_killed_tree(release_fixture, monkeypatch):
    copy, remove, _proc = release_fixture
    tree = torn_worktree(copy)
    (tree / "draft").write_text("work")
    write = disk_guard._write_backup

    def then_checkout(*args, **kwargs):
        size = write(*args, **kwargs)
        git(tree, "read-tree", "HEAD")
        return size

    monkeypatch.setattr(disk_guard, "_write_backup", then_checkout)
    row = remove(tree, worktree=True)
    assert tree.is_dir() and row["kept"] == "copy changed during backup verification", row


def test_killed_tree_over_the_backup_cap_stays(release_fixture, monkeypatch):
    copy, remove, _proc = release_fixture
    tree = torn_worktree(copy)
    (tree / "big").write_bytes(b"x" * 4096)
    monkeypatch.setattr(disk_guard, "IGNORED_CAP_BYTES", 1024)
    row = remove(tree, worktree=True)
    assert tree.is_dir() and row["kept"] == "ignored files over the backup cap", row


def birth(aged, tree, task="task_live", handle="term_live"):
    aged.runtime.mkdir(exist_ok=True)
    disk_guard.record_owner(aged.runtime, tree, born=True, env={"ORCA_TERMINAL_HANDLE": handle, "ORCA_TASK_ID": task})


def tab(handle, where, agent="claude", **extra):
    return {"handle": handle, "worktreePath": str(where), "agentIdentity": agent, **extra}


@pytest.mark.parametrize("rule", ["stray", "lane"])
def test_owner_record_with_a_live_tab_is_not_removed(aged, rule):
    """The tab sits in the main project (as a worker's shell does between commands), the task is dispatched."""
    tree = aged.tree(rule)
    control = aged.tree(rule, "control")
    birth(aged, tree)
    aged.tasks.append({"id": "task_live", "status": "dispatched"})
    aged.terminals.append(tab("term_live", aged.layout.project))
    done = aged.run(rule)
    assert tree.is_dir() and not control.exists(), done


@pytest.mark.parametrize("rule", ["v1", "stray"])
def test_live_agent_tab_listed_on_the_tree_is_not_removed(aged, rule):
    tree = aged.tree(rule)
    control = aged.tree(rule, "control")
    aged.terminals.append(tab("term_here", tree))
    done = aged.run(rule)
    assert tree.is_dir() and not control.exists(), done


@pytest.mark.parametrize("rule", ["stray", "lane"])
@pytest.mark.parametrize("status,listed", [("dispatched", False), ("ready", False), (None, False),
                                          ("completed", True)])
def test_either_half_of_the_birth_record_holds(aged, rule, status, listed):
    tree = aged.tree(rule)
    control = aged.tree(rule, "control")
    birth(aged, tree)
    if status:
        aged.tasks.append({"id": "task_live", "status": status})
    if listed:
        aged.terminals.append(tab("term_live", aged.layout.project))
    done = aged.run(rule)
    assert tree.is_dir() and not control.exists(), done


@pytest.mark.parametrize("rule", ["stray", "lane"])
def test_a_reissued_handle_still_counts_as_listed(aged, rule):
    tree = aged.tree(rule)
    control = aged.tree(rule, "control")
    aged.runtime.mkdir(exist_ok=True)
    disk_guard.record_owner(aged.runtime, tree, born=True, identity={"incarnation": "inc-1"},
                            env={"ORCA_TERMINAL_HANDLE": "term_old", "ORCA_TASK_ID": "task_live"})
    aged.tasks.append({"id": "task_live", "status": "completed"})
    aged.terminals.append(tab("term_new", aged.layout.project, incarnationId="inc-1"))
    done = aged.run(rule)
    assert tree.is_dir() and not control.exists(), done


@pytest.mark.parametrize("rule", ["stray", "lane"])
@pytest.mark.parametrize("newest", ["finished", "live"])
def test_only_the_newest_birth_record_counts(aged, rule, newest):
    tree = aged.tree(rule)
    for task in (("task_live", "task_done") if newest == "finished" else ("task_done", "task_live")):
        birth(aged, tree, task, "term_gone")
    aged.tasks.extend([{"id": "task_live", "status": "dispatched"}, {"id": "task_done", "status": "completed"}])
    done = aged.run(rule)
    assert tree.exists() is (newest == "live"), done


@pytest.mark.parametrize("rule", ["stray", "lane"])
def test_the_record_of_an_earlier_tree_at_the_same_path_does_not_hold(aged, rule):
    tree = aged.tree(rule)
    birth(aged, tree)
    git(aged.layout.project, "worktree", "remove", "--force", str(tree))
    tree = aged.tree(rule)
    aged.tasks.append({"id": "task_live", "status": "dispatched"})
    done = aged.run(rule)
    assert not tree.exists(), done


@pytest.mark.parametrize("rule", ["stray", "lane"])
def test_a_new_device_number_after_a_reboot_keeps_the_claim(aged, rule):
    tree = aged.tree(rule)
    control = aged.tree(rule, "control")
    birth(aged, tree)
    owners = aged.runtime / disk_guard.OWNERS_NAME
    row = json.loads(owners.read_text())
    owners.write_text(json.dumps({**row, "dev": row["dev"] + 8}) + "\n")  # btrfs, next boot: only st_dev moved
    aged.tasks.append({"id": "task_live", "status": "dispatched"})
    done = aged.run(rule)
    assert tree.is_dir() and not control.exists(), done


@pytest.mark.parametrize("same_inode", [True, False])
def test_a_copy_without_git_is_known_by_its_inode(tmp_path, same_inode):
    copy = tmp_path / "copy"
    copy.mkdir()
    disk_guard.record_owner(tmp_path / "rt", copy, env={"ORCA_TERMINAL_HANDLE": "term_a", "ORCA_TASK_ID": "task_a"})
    owners = tmp_path / "rt" / disk_guard.OWNERS_NAME
    row = json.loads(owners.read_text())
    owners.write_text(json.dumps({**row, "dev": row["dev"] + 8, "ino": row["ino"] + (not same_inode)}) + "\n")
    assert bool(disk_guard.newest_birth_record(tmp_path / "rt", copy)) is same_inode


def broken_orca(aged, command, how):
    def orca(*args, **kwargs):
        if args[:2] != command:
            return aged.orca(*args, **kwargs)
        if how == "raises":
            raise RuntimeError("Orca is not answering")
        return {"terminals": [], "totalCount": 3}  # a truncated list proves no absence
    return orca


def age_run(aged, rule, orca):
    if rule == "v1":
        return disk_guard.guard_tick(aged.layout.suite, aged.layout.project, aged.runtime, aged.cfg, now=aged.later,
                                     proc=str(aged.proc), orca=orca)
    if rule == "stray":
        return disk_guard.stray_worktrees_pass(
            aged.layout.suite, aged.layout.project, aged.runtime, aged.cfg, apply=True, now=aged.later,
            proc=str(aged.proc), **supported(disk_guard.stray_worktrees_pass, orca=orca))
    return disk_guard.orca_worktrees_pass(
        aged.layout.project, aged.runtime, root=aged.lanes, apply=True, orca=orca, now=aged.later,
        proc=str(aged.proc), lane_scripts=lambda: [], cfg=aged.cfg, cache_root=aged.layout.suite)


@pytest.mark.parametrize("rule", ["v1", "stray"])
@pytest.mark.parametrize("how", ["raises", "truncated"])
def test_age_rule_removes_nothing_without_a_whole_terminal_list(aged, rule, how):
    """The lane pass already skipped on this; a tab cannot be ruled out for any other tree either."""
    tree = aged.tree(rule)
    done = age_run(aged, rule, broken_orca(aged, ("terminal", "list"), how))
    assert tree.is_dir(), done


@pytest.mark.parametrize("rule", ["stray", "lane"])
def test_an_unreadable_task_list_holds_a_recorded_tree_only(aged, rule):
    tree = aged.tree(rule)
    control = aged.tree(rule, "control")
    birth(aged, tree, "task_done", "term_gone")
    done = age_run(aged, rule, broken_orca(aged, ("orchestration", "task-list"), "raises"))
    assert tree.is_dir() and not control.exists(), done


@pytest.mark.parametrize("rule", RULES)
def test_a_tab_arriving_during_the_backup_holds(aged, rule, monkeypatch):
    tree = aged.tree(rule)
    real = disk_guard._verify_patches

    def late(path, *args):
        real(path, *args)
        aged.terminals.append(tab("term_late", path))

    monkeypatch.setattr(disk_guard, "_verify_patches", late)
    done = aged.run(rule)
    assert aged.terminals and tree.is_dir(), done


@pytest.mark.parametrize("rule", ["stray", "lane"])
def test_dry_run_does_not_promise_a_claimed_tree(aged, rule):
    tree = aged.tree(rule)
    control = aged.tree(rule, "control")
    birth(aged, tree)
    aged.tasks.append({"id": "task_live", "status": "dispatched"})
    done = aged.run(rule, apply=False)
    would = {row["path"] for row in done["rows"] if not row["verdict"]}
    assert would == {str(control)} and tree.is_dir(), done


def test_guardian_hands_its_orca_to_the_stray_pass(aged, monkeypatch):
    seen = {}
    monkeypatch.setattr(disk_guard, "stray_worktrees_pass", lambda *_, **kwargs: seen.update(kwargs) or {})
    g = guardian.Guardian(guardian.GuardianConfig(disk=aged.cfg), orca=aged.orca, runtime=aged.runtime,
                          project=aged.layout.project)
    g._prune_stray_worktrees(aged.later)
    assert seen.get("orca") == g.orca, seen


@pytest.mark.parametrize("rule", RULES)
def test_age_rule_rechecks_for_a_process_after_the_backup(aged, rule, monkeypatch):
    """X1."""
    tree = aged.tree(rule)
    real, arrived = disk_guard._verify_patches, []

    def late(path, *args):
        real(path, *args)
        arrived.append(fake_process(aged.proc, path))

    monkeypatch.setattr(disk_guard, "_verify_patches", late)
    done = aged.run(rule)
    assert arrived and tree.is_dir(), done


@pytest.mark.parametrize("free,alarm", [(19.9, True), (19.6, True), (0.0, True), (20.0, False), (27.0, False)])
def test_lane_drive_alarm_fires_below_the_configured_20_gb(aged, monkeypatch, free, alarm):
    """X2: through the Guardian's disk step, with the project's own line."""
    aged.lanes.mkdir(parents=True)
    configured = guardian.load_config(Path(disk_guard.__file__).resolve().parent.parent).disk.lane_warn_below_gb
    assert configured == 20
    real = disk_guard.free_gb
    monkeypatch.setattr(disk_guard, "free_gb", lambda path: free if Path(path) == aged.lanes else real(path))
    cfg = disk_guard.DiskConfig(prune_below_gb=0, lane_warn_below_gb=configured)
    g = guardian.Guardian(guardian.GuardianConfig(disk=cfg), orca=aged.orca, runtime=aged.runtime,
                          project=aged.layout.project)
    seen = []
    monkeypatch.setattr(g, "_incident", lambda kind, detail, **kw: seen.append((kind, detail, kw.get("every"))))
    monkeypatch.setattr(disk_guard, "CACHE_ROOT", aged.layout.suite)
    monkeypatch.setattr(guardian, "CHILD_WT_ROOT", str(aged.lanes))
    g._disk_step(1000.0)
    low = [row for row in seen if row[0] == "disk-lane-low"]
    assert bool(low) is alarm, seen
    if alarm:
        assert low[0][2] == 3600.0 and f"{free:g} GB free < 20 GB" in low[0][1], low
    assert g.state["disk"]["laneFree"] == free


def test_a_held_lane_reaches_the_producer_and_status(aged, monkeypatch):
    """X3."""
    tree = aged.tree("lane")
    seed_owner(tree, 2147483647, kind="worktree")
    monkeypatch.setattr(disk_guard, "orca_worktrees_pass", functools.partial(
        disk_guard.orca_worktrees_pass, proc=str(aged.proc), lane_scripts=lambda: []))
    g = guardian.Guardian(guardian.GuardianConfig(disk=aged.cfg), orca=aged.orca, runtime=aged.runtime,
                          project=aged.layout.project)
    seen = []
    monkeypatch.setattr(g, "_incident", lambda kind, detail, **_: seen.append((kind, detail)))
    monkeypatch.setattr(disk_guard, "CACHE_ROOT", aged.layout.suite)
    monkeypatch.setattr(guardian, "CHILD_WT_ROOT", str(aged.lanes))
    g._prune_orca_worktrees(aged.later)
    assert [detail for kind, detail in seen if kind == "orca-worktree-held" and "allocation record" in detail], seen
    assert "1 settled but held" in disk_guard.orca_worktrees_line(aged.runtime)


def after_a_boot(record_file, **changed):
    row = json.loads(record_file.read_text())
    row.update(dev=row["dev"] + 8, **changed)
    row = {key: value for key, value in row.items() if key not in changed or value is not None}
    record_file.write_text(json.dumps(row) + "\n")
    return row


@pytest.mark.parametrize("worktree", [False, True])
def test_an_allocation_made_before_a_boot_is_still_owned_and_released(release_fixture, worktree):
    copy, remove, _proc = release_fixture
    tree = copy("before-boot", worktree=worktree)
    after_a_boot(tree / scratch.MARKER)
    assert scratch.owner(tree).get("task") == "task_fixture"
    row = remove(tree, worktree=worktree)
    assert row["removed"] and not tree.exists(), row


@pytest.mark.parametrize("changed", ["inode", "filesystem", "no filesystem id"])
def test_after_a_boot_an_allocation_record_still_needs_its_own_directory(layout, changed):
    tree = make_tree(layout.managed / "not-this-one")
    seed_owner(tree, 2147483647)
    marker = tree / scratch.MARKER
    st = tree.stat()
    after_a_boot(marker, **{"inode": {"ino": st.st_ino + 1}, "filesystem": {"fsid": 12345},
                            "no filesystem id": {"fsid": None}}[changed])
    assert scratch.owner(tree) == {}


def test_an_allocation_record_without_a_filesystem_id_is_read_as_before(layout):
    tree = make_tree(layout.managed / "old-format")
    seed_owner(tree, 2147483647)
    marker = tree / scratch.MARKER
    row = json.loads(marker.read_text())
    marker.write_text(json.dumps({key: value for key, value in row.items() if key != "fsid"}))
    assert scratch.owner(tree)["task"] == "task_fixture"


def born(layout, git_copy, name="born"):
    tree = layout.managed / name
    tree.parent.mkdir(parents=True, exist_ok=True)
    if git_copy:
        git(layout.project, "worktree", "add", "-q", "--detach", str(tree))
    else:
        tree.mkdir()
    runtime = layout.project / ".runtime"
    disk_guard.record_owner(runtime, tree, born=True,
                            env={"ORCA_TERMINAL_HANDLE": "term_fixture", "ORCA_TASK_ID": "task_fixture"})
    return tree, runtime, disk_guard.Candidate(tree, "worktree" if git_copy else "clean", git_copy)


@pytest.mark.parametrize("git_copy", [True, False])
def test_a_birth_record_made_before_a_boot_still_matches_its_copy(layout, git_copy):
    tree, runtime, candidate = born(layout, git_copy)
    row = after_a_boot(runtime / disk_guard.OWNERS_NAME)
    assert disk_guard.record_matches(row, tree)
    assert disk_guard.owned_records(runtime, [candidate])[str(tree)]["task"] == "task_fixture"


@pytest.mark.parametrize("git_copy", [True, False])
def test_an_old_birth_record_after_a_boot_needs_a_birth_id(layout, git_copy):
    tree, runtime, candidate = born(layout, git_copy)
    row = after_a_boot(runtime / disk_guard.OWNERS_NAME, fsid=None)
    assert disk_guard.record_matches(row, tree) is git_copy
    assert bool(disk_guard.owned_records(runtime, [candidate])) is git_copy
    assert disk_guard.record_matches({**row, "dev": tree.stat().st_dev}, tree)  # no boot in between: as before


@pytest.mark.parametrize("git_copy, changed", [(True, "inode"), (True, "filesystem"), (True, "birth"),
                                              (False, "inode"), (False, "filesystem")])
def test_after_a_boot_a_birth_record_still_needs_its_own_copy(layout, git_copy, changed):
    tree, runtime, _candidate = born(layout, git_copy)
    st = tree.stat()
    row = after_a_boot(runtime / disk_guard.OWNERS_NAME,
                       **{"inode": {"ino": st.st_ino + 1}, "filesystem": {"fsid": 12345},
                          "birth": {"birth": "0" * 32}}[changed])
    assert not disk_guard.record_matches(row, tree)


def test_a_birth_record_from_before_a_boot_releases_its_worktree(layout, release_fixture):
    """The 47 live copies: no filesystem id in the record, a birth id in the git dir, st_dev renumbered."""
    copy, _remove, proc = release_fixture
    tree = copy("legacy-before-boot", worktree=True)
    (tree / scratch.MARKER).unlink()
    runtime = layout.project / ".runtime"
    disk_guard.record_owner(runtime, tree, born=True,
                            env={"ORCA_TERMINAL_HANDLE": "term_fixture", "ORCA_TASK_ID": "task_fixture"})
    after_a_boot(runtime / disk_guard.OWNERS_NAME, fsid=None)
    candidate = disk_guard.Candidate(tree, "worktree", True)
    legacy = disk_guard.owned_records(runtime, [candidate]).get(str(tree))
    assert legacy
    candidate.owner = legacy
    cfg = disk_guard.DiskConfig(backup_root=str(layout.project.parent / "backups"))
    row = disk_guard.backup_and_remove(candidate, layout.project, runtime, cfg, apply=True, now=time.time(),
                                       proc=str(proc), settled={"task_fixture"}, cache_root=layout.suite,
                                       allocator=layout, legacy=legacy)
    assert row["removed"] and not tree.exists(), row


def function_variant(function, old, new):
    """One function of disk_guard with a source mutant, run against the module's own names."""
    source = inspect.getsource(function)
    assert source.count(old) == 1, old
    scope = dict(vars(disk_guard))
    exec(source.replace(old, new), scope)
    return scope[function.__name__]


def test_mutant_allocation_owner_trusts_st_dev_again(layout):
    tree = make_tree(layout.managed / "mutant-owner")
    seed_owner(tree, 2147483647)
    after_a_boot(tree / scratch.MARKER)
    mutant = variant("if same_place(row, path, *identity(path)) and", 'if (row["dev"], row["ino"]) == identity(path) and')
    assert scratch.owner(tree) and not mutant.owner(tree)


def test_mutant_record_matches_trusts_st_dev_again(layout):
    tree, runtime, _candidate = born(layout, True)
    row = after_a_boot(runtime / disk_guard.OWNERS_NAME)
    anchor = '    born = now["birth"] is not None or row.get("birth") is not None\n'
    mutant = function_variant(disk_guard.record_matches, anchor,
                              '    if row.get("dev") != now["dev"]:\n        return False\n' + anchor)
    assert disk_guard.record_matches(row, tree) and not mutant(row, tree)


def test_mutant_newest_birth_record_trusts_st_dev(layout):
    tree, runtime, _candidate = born(layout, True)
    after_a_boot(runtime / disk_guard.OWNERS_NAME)
    mutant = function_variant(disk_guard.newest_birth_record, "row.get(key) == now[key] else {}",
                              'row.get(key) == now[key] and row.get("dev") == now["dev"] else {}')
    assert disk_guard.newest_birth_record(runtime, tree) and not mutant(runtime, tree)


def lead_cut(aged, rule):
    """A lead cut the tree and left; the Worker its queue row's BRIEF sends there is live and its shell is elsewhere."""
    tree = aged.tree(rule)
    birth(aged, tree, "task_lead", "term_lead")
    aged.tasks[:] = [{"id": "task_lead", "status": "completed"}]
    return tree


def queue_worker(aged, tree, *, status="dispatched", agent="claude", where=None, run="run_worker"):
    project = aged.layout.project
    aged.runtime.mkdir(exist_ok=True)
    (aged.runtime / "brief.md").write_text(f"Work in {tree}\n")
    queue = project / "work/agents/registers/WORKER_QUEUE.jsonl"
    queue.parent.mkdir(parents=True, exist_ok=True)
    queue.write_text(json.dumps({"id": "20261205-g1-job", "title": "a job", "brief": ".runtime/brief.md"}) + "\n")
    with (aged.runtime / "worker-launches.jsonl").open("a") as ledger:
        ledger.write(json.dumps({"handle": "term_worker", "task": "task_worker", "run": run, "ok": True,
                                 "title": "x", "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}) + "\n")
    (aged.runtime / disk_guard.GUARDIAN_STATE_NAME).write_text(json.dumps(
        {"queue": {"20261205-g1-job": {"task": "task_worker", "handle": "term_worker", "status": "launched"}}}))
    aged.tasks.append({"id": "task_worker", "status": status})
    aged.terminals.append(tab("term_worker", where or project, agent))


@pytest.mark.parametrize("agent", ["claude", None])
@pytest.mark.parametrize("rule", RULES)
def test_a_live_worker_whose_brief_names_the_tree_holds_it_from_every_age_rule(aged, rule, agent):
    tree = lead_cut(aged, rule)
    control = aged.tree(rule, "control")
    queue_worker(aged, tree, agent=agent)
    done = aged.run(rule)
    assert tree.is_dir() and not control.exists(), done
    assert "live Worker tab term_worker (task task_worker) works in it" in str(done), done


@pytest.mark.parametrize("rule", ["stray", "lane"])       # in `wt/` the owner pass judges a recorded tree first
def test_a_finished_worker_no_longer_holds_the_tree(aged, rule):
    """The control: the same ledger, queue row and brief with the task over; the lead's and the Worker's run differ."""
    tree = lead_cut(aged, rule)
    queue_worker(aged, tree, status="completed", agent=None)
    runs = {"run_worker": ["task_worker"]}

    def by_run(*args, **kwargs):
        out = aged.orca(*args, **kwargs)
        if args[:2] == ("orchestration", "task-list"):
            wanted = args[args.index("--run") + 1] if "--run" in args else ""
            own = runs.get(wanted)
            out = {"tasks": [t for t in out["tasks"] if (t["id"] in own if own else t["id"] != "task_worker")]}
        return out

    done = age_run(aged, rule, by_run)
    assert not tree.exists(), done


@pytest.mark.parametrize("rule", ["stray", "lane"])
def test_a_worker_queued_during_the_backup_holds(aged, rule, monkeypatch):
    tree = lead_cut(aged, rule)
    real, queued = disk_guard._verify_patches, []

    def late(path, *args):
        real(path, *args)
        queued.append(queue_worker(aged, path))
        aged.terminals[-1]["agentIdentity"] = None

    monkeypatch.setattr(disk_guard, "_verify_patches", late)
    done = aged.run(rule)
    assert queued and tree.is_dir(), done


@pytest.mark.parametrize("rule", ["v1", "stray"])
def test_a_tab_open_in_a_settled_copy_or_stray_holds_it_as_the_owner_pass_does(aged, rule):
    tree = aged.tree(rule)
    control = aged.tree(rule, "control")
    aged.terminals.append(tab("term_shell", tree, None))
    done = aged.run(rule)
    assert tree.is_dir() and not control.exists(), done


@pytest.mark.parametrize("status,stays", [("dispatched", True), ("completed", False)])
def test_in_a_lane_only_a_tab_with_unfinished_work_holds_without_an_agent(aged, status, stays):
    """Orca leaves an idle shell tab on every lane (guardian_orca_worktrees_test): that one still does not keep it."""
    tree = aged.tree("lane")
    queue_worker(aged, aged.layout.project / "elsewhere", status=status, agent=None, where=tree)
    done = aged.run("lane")
    assert tree.is_dir() is stays, done


def test_mutant_age_rules_ignore_the_live_users(aged, monkeypatch):
    tree = lead_cut(aged, "stray")
    queue_worker(aged, tree)
    assert "works in it" in disk_guard.AgeClaims(aged.runtime, aged.orca, project=aged.layout.project,
                                                 cache_root=aged.layout.suite).hold(tree)
    monkeypatch.setattr(disk_guard, "live_users", lambda *_: {})
    done = aged.run("stray")
    assert not tree.exists(), done


def test_restore_puts_staged_changes_back_into_the_index(layout, release_fixture, tmp_path):
    r"""master's `--restore` and the chain's index.patch."""
    copy, remove, _proc = release_fixture
    tree = copy("staged-restore", worktree=True)
    (tree / "data.bin").write_text("staged\n")
    (tree / "added").write_text("staged new file\n")
    git(tree, "add", "data.bin", "added")
    (tree / "data.bin").write_text("worktree\n")
    row = remove(tree, worktree=True)
    assert row["removed"], row
    fresh = tmp_path / "fresh"
    git(layout.project, "worktree", "add", "-q", "--detach", str(fresh))
    assert disk_guard.main(["--restore", row["backup"], str(fresh)]) == 0
    assert (fresh / "data.bin").read_text() == "worktree\n" and (fresh / "added").read_text() == "staged new file\n"
    assert git(fresh, "show", ":data.bin") == "staged" and git(fresh, "show", ":added") == "staged new file"


def _flatpak_fixture(tmp_path, monkeypatch, *, filesystems, argv0="/app/extra/opt/App/app", scope=None):
    r"""a sandboxed same-user process whose /proc/<pid>/fd is denied."""
    uid = os.geteuid()
    tree = tmp_path / "tree"
    tree.mkdir()
    proc = tmp_path / "proc"
    process = proc / "321"
    (process / "fd").mkdir(parents=True)
    (process / "cmdline").write_bytes(os.fsencode(argv0) + b"\0--type=zygote\0")
    scope = scope or f"0::/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/app-flatpak-com.example.App-4073789977.scope"
    (process / "cgroup").write_text(scope + "\n")
    root = tmp_path / "flatpak"
    meta = root / "app" / "com.example.App" / "current" / "active" / "metadata"
    meta.parent.mkdir(parents=True)
    meta.write_text(f"[Context]\nfilesystems={filesystems}\n")
    monkeypatch.setattr(disk_guard, "FLATPAK_METADATA_ROOTS", (root,))
    iterdir = Path.iterdir

    def denied(target):
        if target == process / "fd":
            raise PermissionError(errno.EACCES, "fixture denial")
        return iterdir(target)

    monkeypatch.setattr(Path, "iterdir", denied)
    return tree, proc, root


def test_sealed_flatpak_does_not_hold_a_tree(tmp_path, monkeypatch):
    tree, proc, _ = _flatpak_fixture(tmp_path, monkeypatch, filesystems="xdg-config/gtk-3.0:ro;xdg-download")
    assert disk_guard.busy_paths([tree], str(proc), strict=True) == {}


@pytest.mark.parametrize("filesystems", ["home", "host", "host-os:ro", "~/.cache", "/var/home/x"])
def test_flatpak_with_home_or_host_access_still_holds(tmp_path, monkeypatch, filesystems):
    tree, proc, _ = _flatpak_fixture(tmp_path, monkeypatch, filesystems=filesystems)
    assert disk_guard.busy_paths([tree], str(proc), strict=True) == {str(tree): 321}


def test_flatpak_override_granting_home_still_holds(tmp_path, monkeypatch):
    tree, proc, root = _flatpak_fixture(tmp_path, monkeypatch, filesystems="xdg-config/gtk-3.0:ro")
    (root / "overrides").mkdir()
    (root / "overrides" / "com.example.App").write_text("[Context]\nfilesystems=home\n")
    assert disk_guard.busy_paths([tree], str(proc), strict=True) == {str(tree): 321}


def test_flatpak_scope_without_app_argv_still_holds(tmp_path, monkeypatch):
    tree, proc, _ = _flatpak_fixture(tmp_path, monkeypatch, filesystems="xdg-config/gtk-3.0:ro", argv0="/usr/bin/python3")
    assert disk_guard.busy_paths([tree], str(proc), strict=True) == {str(tree): 321}


def test_app_argv_outside_flatpak_scope_still_holds(tmp_path, monkeypatch):
    tree, proc, _ = _flatpak_fixture(tmp_path, monkeypatch, filesystems="xdg-config/gtk-3.0:ro", scope="0::/unverified.scope")
    assert disk_guard.busy_paths([tree], str(proc), strict=True) == {str(tree): 321}


def _gamescope_fixture(tmp_path, monkeypatch, *, argv0="gamescope", scope=None, comm=b"gamescope-wl\n", exe=None):
    """Same-user Steam process with denied fd, cwd and (unless specified) exe."""
    uid = os.geteuid()
    tree = tmp_path / "tree"
    tree.mkdir()
    proc = tmp_path / "proc"
    process = proc / "654"
    (process / "fd").mkdir(parents=True)
    (process / "cmdline").write_bytes(os.fsencode(argv0) + b"\0-f\0--\0./start.sh\0")
    if comm is not None:
        (process / "comm").write_bytes(comm)
    scope = scope or f"0::/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/app-steam-app1000001-2000.scope"
    (process / "cgroup").write_text(scope + "\n")
    readlink = os.readlink
    iterdir = Path.iterdir

    def link(target, *args, **kwargs):
        if target == process / "exe" and exe is not None:
            return exe
        if target in (process / "cwd", process / "exe"):
            raise PermissionError(errno.EACCES, "fixture denial")
        return readlink(target, *args, **kwargs)

    def denied(target):
        if target in (process / "fd", proc / "655" / "fd"):
            raise PermissionError(errno.EACCES, "fixture denial")
        return iterdir(target)

    monkeypatch.setattr(os, "readlink", link)
    monkeypatch.setattr(Path, "iterdir", denied)
    return tree, proc


def test_steam_gamescope_does_not_hold_a_tree(tmp_path, monkeypatch):
    tree, proc = _gamescope_fixture(tmp_path, monkeypatch)
    assert disk_guard.busy_paths([tree], str(proc), strict=True) == {}


def test_gamescope_outside_steam_scope_still_holds(tmp_path, monkeypatch):
    tree, proc = _gamescope_fixture(tmp_path, monkeypatch, scope="0::/unverified.scope")
    assert disk_guard.busy_paths([tree], str(proc), strict=True) == {str(tree): 654}


def test_other_argv_in_steam_scope_still_holds(tmp_path, monkeypatch):
    tree, proc = _gamescope_fixture(tmp_path, monkeypatch, argv0="/usr/bin/python3")
    assert disk_guard.busy_paths([tree], str(proc), strict=True) == {str(tree): 654}


def test_gamescope_identity_at_removal_hold(tmp_path, monkeypatch):
    allocator = scratch.Allocator(tmp_path / "main", tmp_path / "suite", ())
    allocator.managed.mkdir(parents=True)
    tree, proc = _gamescope_fixture(allocator.managed, monkeypatch, comm=b"python3\n")
    monkeypatch.setattr(scratch, "mounted_below", lambda path: False)
    record = dict(disk_guard.copy_identity(tree), task="fixture")

    def hold():
        return scratch.removal_hold(allocator, tree, {"fixture"}, proc=str(proc), legacy=record)

    assert "unverifiable process" in hold()
    (proc / "654" / "comm").write_bytes(b"gamescope-wl\n")
    assert hold() == ""
    assert tree.is_dir()


@pytest.mark.parametrize("comm", [None, b"", b"gamescope-helper\n", b"gamescope-wl-extra\n", b"gamescope\nother\n"])
def test_gamescope_ambiguous_comm_holds(tmp_path, monkeypatch, comm):
    tree, proc = _gamescope_fixture(tmp_path, monkeypatch, comm=comm)
    assert disk_guard.busy_paths([tree], str(proc), strict=True) == {str(tree): 654}


def test_gamescope_conflicting_executable_holds(tmp_path, monkeypatch):
    tree, proc = _gamescope_fixture(tmp_path, monkeypatch, exe="/tmp/gamescope")
    assert disk_guard.busy_paths([tree], str(proc), strict=True) == {str(tree): 654}


def test_gamescope_absolute_executable_and_plain_comm(tmp_path, monkeypatch):
    tree, proc = _gamescope_fixture(tmp_path, monkeypatch, argv0="/usr/bin/gamescope",
                                   comm=b"gamescope\n", exe="/usr/bin/gamescope")
    assert disk_guard.busy_paths([tree], str(proc), strict=True) == {}


@pytest.mark.parametrize("argv0", ["game", "gamescope-wl", "/tmp/gamescope", "sh\0gamescope", "\0gamescope"])
def test_gamescope_requires_exact_first_argument(tmp_path, monkeypatch, argv0):
    tree, proc = _gamescope_fixture(tmp_path, monkeypatch, argv0=argv0)
    assert disk_guard.busy_paths([tree], str(proc), strict=True) == {str(tree): 654}


@pytest.mark.parametrize("tail", [
    "app.slice/app-foo.scope", "app.slice/app-steam-app1.scope", "app.slice/app-steam-app1-x.scope",
    "app.slice/app-steam-app1-2.scope/sub", "nested/app.slice/app-steam-app1-2.scope",
    "app.slice/app-steam-app1-2.scope\n0::/other.scope",
])
def test_gamescope_requires_exact_steam_scope(tmp_path, monkeypatch, tail):
    uid = os.geteuid()
    scope = f"0::/user.slice/user-{uid}.slice/user@{uid}.service/{tail}"
    tree, proc = _gamescope_fixture(tmp_path, monkeypatch, scope=scope)
    assert disk_guard.busy_paths([tree], str(proc), strict=True) == {str(tree): 654}


@pytest.mark.parametrize("wrong_slice,wrong_service", [(True, False), (False, True), (True, True)])
def test_gamescope_requires_own_user_slice_and_service(tmp_path, monkeypatch, wrong_slice, wrong_service):
    uid = os.geteuid()
    scope = (f"0::/user.slice/user-{uid + wrong_slice}.slice/user@{uid + wrong_service}.service"
             "/app.slice/app-steam-app1-2.scope")
    tree, proc = _gamescope_fixture(tmp_path, monkeypatch, scope=scope)
    assert disk_guard.busy_paths([tree], str(proc), strict=True) == {str(tree): 654}


def test_gamescope_does_not_hide_a_tree_argument(tmp_path, monkeypatch):
    tree, proc = _gamescope_fixture(tmp_path, monkeypatch)
    (proc / "654" / "cmdline").write_bytes(b"gamescope\0--\0" + os.fsencode(tree / "start.sh") + b"\0")
    assert disk_guard.busy_paths([tree], str(proc), strict=True) == {str(tree): 654}


def test_gamescope_does_not_exempt_the_game(tmp_path, monkeypatch):
    tree, proc = _gamescope_fixture(tmp_path, monkeypatch)
    child = proc / "655"
    (child / "fd").mkdir(parents=True)
    (child / "cgroup").write_bytes((proc / "654" / "cgroup").read_bytes())
    (child / "cmdline").write_bytes(b"./start.sh\0")
    (child / "comm").write_bytes(b"start.sh\n")
    assert disk_guard.busy_paths([tree], str(proc), strict=True) == {str(tree): 655}


def test_subreaper_owner_is_not_alive(monkeypatch, tmp_path):
    assert scratch.owner_alive(1) is False
    comm = {4242: "systemd\n", 4343: "python3\n"}
    real = Path.read_text

    def fake(self, *a, **k):
        parts = self.parts
        if len(parts) == 4 and parts[1] == "proc" and parts[3] == "comm" and int(parts[2]) in comm:
            return comm[int(parts[2])]
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", fake)
    monkeypatch.setattr(scratch.safe_kill, "kill", lambda pid, sig: None)
    assert scratch.owner_alive(4242) is False
    assert scratch.owner_alive(4343) is True


def test_a_legacy_marker_with_a_reused_pid_is_not_alive(monkeypatch):
    """records written before the allocator kept a start tick still named a pid alone. A process born
    after the record cannot be the one that made the copy, so a reused pid no longer holds it forever; with no
    time on record there is nothing to compare, and the old rule stands."""
    monkeypatch.setattr(scratch, "_reaper", lambda pid: False)
    monkeypatch.setattr(scratch.safe_kill, "kill", lambda pid, sig: None)
    monkeypatch.setattr(scratch, "_born", lambda pid: 10_000.0)
    assert scratch.owner_alive(4343, "", 3_600.0) is False  # born long after the copy was recorded
    assert scratch.owner_alive(4343, "", 0.0) is True  # no time to compare: the old rule
    assert scratch.owner_alive(4343, "", 11_000.0) is True  # born before the record: the owner itself


# ---- the floor's value, its source, its teeth, its unit

FLOOR_GB = 10**9  # free_floor and the refusal text speak GB (10**9), not GiB


def floor_project(tmp_path, text):
    project = tmp_path / "floor-project"
    project.mkdir()
    (project / "producer.toml").write_text(text, encoding="utf-8")
    return project


def test_free_floor_reads_the_guardians_key(tmp_path):
    """M-1: ``free_floor`` is the Guardian's ``disk_stop_launch_below_gb``, and the value is pinned."""
    project = floor_project(tmp_path, "[guardian]\ndisk_stop_launch_below_gb = 150\n")
    assert scratch.free_floor(project) == 150 * FLOOR_GB
    assert guardian.load_config(project, strict=True).disk.stop_launch_below_gb == 150
    # The number a copy must leave is 120 GB, not whatever the constant has drifted to.
    assert scratch.FREE_FLOOR == 120 * FLOOR_GB
    # The same project through the mutation: a floor that ignores its key returns the constant instead.
    mutant = variant("        if gb and gb > 0:\n            return int(gb * 10**9)",
                     "        if gb and gb > 0:\n            return FREE_FLOOR")
    assert mutant.free_floor(project) == 120 * FLOOR_GB  # red: the key says 150


def test_a_broken_producer_toml_raises_and_is_not_a_quiet_forty(tmp_path):
    """M-1: ``strict=True`` - a file that does not parse yields FREE_FLOOR, never DiskConfig's 40 GB."""
    project = floor_project(tmp_path, "this is not [ toml\n")
    with pytest.raises(guardian.ConfigError):
        guardian.load_config(project, strict=True)
    assert disk_guard.DiskConfig().stop_launch_below_gb == 40.0  # what a quiet default would have been
    assert scratch.free_floor(project) == 120 * FLOOR_GB
    mutant = variant("gb = load_config(project, strict=True).disk.stop_launch_below_gb",
                     "gb = load_config(project).disk.stop_launch_below_gb")
    assert mutant.free_floor(project) == 40 * FLOOR_GB  # red: the quiet 40 must not come out of a broken file


def test_free_floor_without_a_key_keeps_the_shared_default(tmp_path):
    """M-1: a file that parses but names no key yields DiskConfig's own 40 GB - the Guardian's number too, so the
    two still agree; it is the file that does not parse (test above) that must never hand out a quiet 40."""
    project = floor_project(tmp_path, "[guardian]\ninterval_seconds = 30\n")
    assert guardian.load_config(project, strict=True).disk.stop_launch_below_gb == 40.0
    assert scratch.free_floor(project) == 40 * FLOOR_GB


def test_free_floor_of_a_project_without_producer_toml_is_the_constant(tmp_path):
    """M-1: no file (a fixture, a copy of a copy) - the constant, which is also what the tests patch."""
    project = tmp_path / "no-toml"
    project.mkdir()
    assert scratch.free_floor(project) == 120 * FLOOR_GB


def test_a_copy_below_the_floor_is_refused_and_above_it_admitted(layout, monkeypatch):
    """H-1: the floor has teeth - 5 GB more free is the difference between refused and admitted."""
    monkeypatch.setattr(disk_guard, "owner_pass", lambda *_args, **_kwargs: {"rows": []})
    allocator = scratch.Allocator(layout.project, layout.suite, layout.temp_roots, 300 * FLOOR_GB)
    floor = scratch.free_floor(layout.project)
    assert floor == 120 * FLOOR_GB  # the fixture has no producer.toml
    size = 7 * FLOOR_GB
    monkeypatch.setattr(scratch, "free_bytes", lambda _: 125 * FLOOR_GB)
    with pytest.raises(scratch.Refused, match="would leave less than 120 GB free"):
        with allocator.reserve(allocator.managed / "below", size, floor=floor):
            pytest.fail("admitted a copy that would leave 118 GB free")
    assert not (allocator.managed / "below").exists()
    monkeypatch.setattr(scratch, "free_bytes", lambda _: 130 * FLOOR_GB)
    with allocator.reserve(allocator.managed / "above", size, floor=floor):
        (allocator.managed / "above").mkdir(parents=True)
    assert (allocator.managed / "above").is_dir()


def test_a_floor_of_zero_admits_what_the_floor_refuses(layout, monkeypatch):
    """H-1's mutant: ``FREE_FLOOR = 0`` - no floor at all - must not pass the two tests above."""
    monkeypatch.setattr(disk_guard, "owner_pass", lambda *_args, **_kwargs: {"rows": []})
    free = 1 * FLOOR_GB
    mutant = variant("FREE_FLOOR = 120 * 10**9", "FREE_FLOOR = 0")
    mutant.free_bytes = lambda _: free
    assert mutant.free_floor(layout.project) == 0  # red: nothing is left for the volume
    allocator = mutant.Allocator(layout.project, layout.suite, layout.temp_roots, 300 * FLOOR_GB)
    with allocator.reserve(allocator.managed / "floorless", 4096, floor=mutant.free_floor(layout.project)):
        pass  # red: the unbroken floor refuses this; the mutant takes the volume to 1 GB free


def test_a_flipped_floor_comparison_admits_below_the_floor(layout, monkeypatch):
    """H-1's mutant: ``free >= held + size + floor`` flipped - it must not pass the refusal test."""
    monkeypatch.setattr(disk_guard, "owner_pass", lambda *_args, **_kwargs: {"rows": []})
    mutant = variant("if not over and free >= held + size + floor:", "if not over and free <= held + size + floor:")
    mutant.free_bytes = lambda _: 125 * FLOOR_GB
    allocator = mutant.Allocator(layout.project, layout.suite, layout.temp_roots, 300 * FLOOR_GB)
    with allocator.reserve(allocator.managed / "flipped", 7 * FLOOR_GB, floor=120 * FLOOR_GB):
        pass  # red: 125 GB free, 127 GB needed, and the mutant admits


def test_free_bytes_is_what_a_copy_may_write(monkeypatch):
    """M-3: ``free_bytes`` reads ``f_bavail`` (available), so the reserved blocks are already off the figure."""
    fake = types.SimpleNamespace(f_bfree=300, f_bavail=198, f_frsize=4096)
    monkeypatch.setattr(scratch.os, "statvfs", lambda _path: fake)
    assert scratch.free_bytes(Path("/")) == 198 * 4096
    assert scratch.free_bytes(Path("/")) != 300 * 4096
