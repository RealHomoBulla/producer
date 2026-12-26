"""Finished copies free their space by themselves. Temp repositories only."""
import json
import os
import time
import types
from pathlib import Path

import pytest

import clean_copy
import disk_guard
import scratch_allocator as scratch
from test_scratch_allocator import fixture_backup_root, git, layout, release_fixture  # noqa: F401

DEAD = 2147483647


def rewrite(path, **fields):
    marker = path / scratch.MARKER
    marker.write_text(json.dumps({**json.loads(marker.read_text()), **fields}))


def locks(project):
    return disk_guard.worktree_locks(project)


# ---------------------------------------------------------------- 1. the allocator's own lock

@pytest.fixture
def locked_tree(layout, release_fixture, monkeypatch):
    copy, _remove, _proc = release_fixture
    monkeypatch.setattr(clean_copy, "_allocator", lambda _: layout)
    monkeypatch.setattr(clean_copy, "_worker_identity", lambda _: ("task_other", "term_other"))
    monkeypatch.setattr(disk_guard, "read_orca_view",
                        lambda *_: types.SimpleNamespace(tasks={"task_fixture": "completed"}, handles={}))
    monkeypatch.setattr(disk_guard, "live_users", lambda *_a, **_k: {})

    def make(pid=DEAD, reason=scratch.WORKTREE_LOCK):
        tree = copy("locked", worktree=True)
        git(layout.project, "worktree", "lock", "--reason", reason, str(tree))
        rewrite(tree, pid=pid)
        return tree

    return make


@pytest.mark.parametrize("pid", [DEAD, 0], ids=["dead-pid", "detached-shell-pid-0"])
def test_release_lifts_the_allocators_own_lock(layout, locked_tree, pid):
    tree = locked_tree(pid)
    assert clean_copy.release(str(tree), main=str(layout.project))["would"]
    assert locks(layout.project)[str(tree)] == scratch.WORKTREE_LOCK  # a dry run lifts nothing
    assert clean_copy.release(str(tree), main=str(layout.project), apply=True)["removed"]
    assert not tree.exists()


def test_release_puts_the_lock_back_when_removal_fails(layout, locked_tree, monkeypatch):
    tree = locked_tree(0)
    real = disk_guard._git_err

    def refuse(path, *args, **kwargs):
        return (1, "refused") if args[:2] == ("worktree", "remove") else real(path, *args, **kwargs)

    monkeypatch.setattr(disk_guard, "_git_err", refuse)
    with pytest.raises(clean_copy.Refused, match="removal failed"):
        clean_copy.release(str(tree), main=str(layout.project), apply=True)
    assert tree.is_dir()
    assert locks(layout.project)[str(tree)] == scratch.WORKTREE_LOCK


@pytest.mark.parametrize("pid", [DEAD, 0])
def test_release_refuses_any_other_lock_reason(layout, locked_tree, pid):
    tree = locked_tree(pid, reason=scratch.WORKTREE_LOCK + ": keep")
    with pytest.raises(clean_copy.Refused, match="locked with git worktree lock"):
        clean_copy.release(str(tree), main=str(layout.project), apply=True)
    assert tree.is_dir()


# ---------------------------------------------------------------- 2. copies of a dead local_<pid>

@pytest.fixture
def local_copy(layout, release_fixture, monkeypatch):
    copy, _remove, proc = release_fixture
    project = layout.project
    (project / ".gitignore").write_text(".runtime/\n*.env\ndist/\n__pycache__/\nnode_modules/\n")
    git(project, "add", ".gitignore")
    git(project, "commit", "-qm", "ignores")
    git(project, "update-ref", "refs/remotes/origin/master", "HEAD")
    monkeypatch.setattr(disk_guard, "read_orca_view", lambda *_: disk_guard.OrcaView(handles=set(), tasks={}))

    def make(worktree=True, pid=DEAD, name="local"):
        path = copy(name, worktree=worktree)
        if worktree:
            git(project, "worktree", "lock", "--reason", scratch.WORKTREE_LOCK, str(path))
        rewrite(path, task=f"local_{pid}", handle="", pid=pid, started=scratch._started(pid))
        return path

    def run(path, *, hours=3, apply=True):
        done = disk_guard.owner_pass(
            layout.suite, project, project / ".runtime",
            disk_guard.DiskConfig(backup_root=str(project.parent / "backups")), apply=apply,
            now=time.time() + hours * 3600, proc=str(proc), force_scope=layout)
        return next(r for r in done["rows"] if r["path"] == str(path))

    return make, run, proc


@pytest.mark.parametrize("worktree", [True, False], ids=["worktree", "clean"])
def test_dead_local_owner_clean_merged_idle_goes(local_copy, worktree):
    make, run, _proc = local_copy
    path = make(worktree)
    for cache in ("__pycache__", "node_modules", ".cache"):
        (path / cache).mkdir()
        (path / cache / "x.pyc").write_bytes(b"x")
    row = run(path)
    assert row["removed"], row
    assert not path.exists()


def test_dry_run_names_it_and_removes_nothing(local_copy):
    make, run, _proc = local_copy
    path = make()
    row = run(path, apply=False)
    assert row["would"] and path.is_dir(), row


@pytest.mark.parametrize("case, words", [
    ("alive", "is alive"), ("young", "idle"), ("dirty", "git status"), ("staged", "git status"),
    ("untracked", "notes.txt"), ("ignored", "secret.env"), ("build", "dist/out.js"), ("unmerged", "origin/master"),
    ("held", "holds it"), ("hand-lock", "locked with git worktree lock"),
])
def test_dead_local_owner_keeps(layout, local_copy, case, words):
    make, run, proc = local_copy
    path = make(pid=os.getpid() if case == "alive" else DEAD)
    hours = 3
    if case == "young":
        hours = 1
    elif case in ("dirty", "staged"):
        (path / "data.bin").write_bytes(b"changed")
        if case == "staged":
            git(path, "add", "data.bin")
    elif case == "untracked":
        (path / "notes.txt").write_text("mine")
    elif case == "ignored":
        (path / "secret.env").write_text("mine")
    elif case == "build":
        (path / "dist").mkdir()
        (path / "dist/out.js").write_text("evidence")
    elif case == "unmerged":
        (path / "data.bin").write_bytes(b"new")
        git(path, "commit", "-qam", "local only")
    elif case == "held":
        (proc / "4242" / "fd").mkdir(parents=True)
        (proc / "4242" / "cwd").symlink_to(path)
    elif case == "hand-lock":
        git(layout.project, "worktree", "unlock", str(path))
        git(layout.project, "worktree", "lock", "--reason", "owner hold", str(path))
    row = run(path, hours=hours)
    assert not row["removed"] and path.is_dir(), row
    assert words in row["verdict"], row


@pytest.mark.parametrize("case", ["ignored", "unmerged"])
def test_dead_local_clean_copy_keeps(layout, local_copy, case):
    make, run, _proc = local_copy
    path = make(worktree=False)
    if case == "ignored":
        (path / "secret.env").write_text("mine")
    else:
        git(layout.project, "update-ref", "refs/remotes/origin/master", "HEAD~1")
    row = run(path)
    assert not row["removed"] and path.is_dir(), row


def test_file_written_during_the_removal_keeps_the_copy(local_copy, monkeypatch):
    make, run, _proc = local_copy
    path = make()
    verify = disk_guard._verify_patches

    def late(*args, **kwargs):
        (path / "late.txt").write_text("mine")
        return verify(*args, **kwargs)

    monkeypatch.setattr(disk_guard, "_verify_patches", late)
    row = run(path)
    assert not row["removed"] and (path / "late.txt").is_file(), row


# ---------------------------------------------------------------- 3. intent-to-add entries

def test_intent_to_add_is_backed_up_verified_and_restored(layout, release_fixture, tmp_path):
    copy, remove, _proc = release_fixture
    path = copy("ita", worktree=True)
    (path / "data.bin").write_bytes(b"changed")
    (path / "new test.ts").write_text("body\n")
    (path / "empty-new").write_bytes(b"")
    git(path, "add", "-N", "new test.ts", "empty-new")
    (path / "staged-empty").write_bytes(b"")
    git(path, "add", "staged-empty")
    before = git(path, "status", "--porcelain=v2")
    row = remove(path, worktree=True)
    assert row["removed"], row
    restore = tmp_path / "restore"
    git(layout.project, "worktree", "add", "--detach", str(restore))
    assert not disk_guard.restore_backup(Path(row["backup"]), restore)
    assert git(restore, "status", "--porcelain=v2") == before
    assert (restore / "new test.ts").read_text() == "body\n"


# ---------------------------------------------------------------- empty shells and the patch cap

def shell(layout, name="shell"):
    """What a refused or killed `clean_copy.py worktree` leaves: registered, locked, no index, no files."""
    path = layout.managed / name
    path.parent.mkdir(parents=True, exist_ok=True)
    git(layout.project, "worktree", "add", "--no-checkout", "--lock", "--reason", scratch.WORKTREE_LOCK,
        "--detach", str(path))
    scratch.mark(path, task="task_fixture", handle="term_fixture", revision="fixture", size=4096, kind="worktree")
    rewrite(path, pid=0)
    return path


@pytest.mark.parametrize("allocated", [False, True], ids=["killed", "finished-record"])
def test_an_empty_shell_goes_without_a_patch(layout, release_fixture, monkeypatch, allocated):
    _copy, remove, _proc = release_fixture
    path = shell(layout)
    if allocated:
        rewrite(path, allocatedBytes=1)

    def built(*_args):
        raise AssertionError("a patch was built for an empty shell")

    monkeypatch.setattr(disk_guard, "_dirt", built)
    monkeypatch.setattr(disk_guard, "_index_patch", built)
    row = remove(path, worktree=True)
    assert row["removed"] and not row["dirty"], row


def test_a_file_beside_the_marker_is_no_shell(layout, release_fixture):
    path = shell(layout)
    assert disk_guard.empty_shell(path)
    (path / ".runtime/notes.txt").write_text("mine")
    assert not disk_guard.empty_shell(path)


@pytest.mark.parametrize("staged", [False, True])
def test_a_patch_over_the_cap_keeps_the_copy(release_fixture, monkeypatch, staged):
    copy, remove, _proc = release_fixture
    path = copy("huge", worktree=True)
    (path / "data.bin").write_bytes(os.urandom(64 * 1024))
    if staged:
        git(path, "add", "data.bin")
    monkeypatch.setattr(disk_guard, "PATCH_CAP_BYTES", 1024)
    row = remove(path, worktree=True)
    assert not row["removed"] and path.is_dir(), row
    assert "patch over" in row["kept"], row


def test_a_refused_allocation_leaves_no_shell(layout, monkeypatch):
    project = layout.project
    (project / "tools").mkdir()
    (project / "tools/clean_copy.py").write_text("")
    git(project, "add", ".")
    git(project, "commit", "-qm", "allocator present")
    monkeypatch.setattr(clean_copy, "_allocator", lambda _: layout)

    def refuse(*_args):
        raise clean_copy.Refused("no record")

    monkeypatch.setattr(clean_copy, "_allocate_owner", refuse)
    path = layout.managed / "refused"
    path.parent.mkdir(parents=True, exist_ok=True)
    with pytest.raises(clean_copy.Refused, match="no record"):
        clean_copy.allocate_worktree(str(path), main=str(project))
    assert not path.exists() and str(path) not in disk_guard.worktree_locks(project)


@pytest.mark.parametrize("hours", [2, 0], ids=["quiet", "just-made"])
def test_release_takes_a_shell_killed_before_its_marker(layout, release_fixture, monkeypatch, hours):
    monkeypatch.setattr(clean_copy, "_allocator", lambda _: layout)
    monkeypatch.setattr(clean_copy, "_worker_identity", lambda _: (f"local_{os.getppid()}", ""))
    path = layout.managed / "bare-shell"
    path.parent.mkdir(parents=True, exist_ok=True)
    git(layout.project, "worktree", "add", "--no-checkout", "--lock", "--reason", scratch.WORKTREE_LOCK,
        "--detach", str(path))
    then = time.time() - hours * 3600
    os.utime(path / ".git", (then, then))
    if not hours:
        with pytest.raises(clean_copy.Refused, match="idle"):
            clean_copy.release(str(path), main=str(layout.project), apply=True)
        return
    assert clean_copy.release(str(path), main=str(layout.project))["would"] and not (path / ".runtime").exists()
    assert clean_copy.release(str(path), main=str(layout.project), apply=True)["removed"] and not path.exists()


def test_a_clean_copy_with_crlf_checkout_files_is_clean(layout, local_copy):
    make, run, _proc = local_copy
    project = layout.project
    (project / ".gitattributes").write_text("*.cmd text eol=crlf\n")
    (project / "start.cmd").write_bytes(b"echo\r\n")
    git(project, "add", ".gitattributes", "start.cmd")
    git(project, "commit", "-qm", "a crlf file")
    git(project, "update-ref", "refs/remotes/origin/master", "HEAD")
    path = make(worktree=False)
    assert git(project, "cat-file", "blob", "HEAD:start.cmd") == "echo"
    assert (path / "start.cmd").read_bytes() == b"echo\r\n"
    assert run(path, apply=False).get("would")
    (path / "start.cmd").write_bytes(b"other\r\n")
    assert "start.cmd" in run(path, apply=False)["verdict"]


# ---------------------------------------------------------------- 4. work Git's status does not show

@pytest.fixture
def hidden_project(layout, local_copy):
    project = layout.project
    (project / "docs").mkdir()
    (project / "docs/a.txt").write_text("one\n")
    (project / "tool.sh").write_text("echo\n")
    (project / "link").symlink_to("data.bin")
    git(project, "add", "docs", "tool.sh", "link")
    git(project, "update-index", "--add", "--cacheinfo", f"160000,{git(project, 'rev-parse', 'HEAD')},sub")
    git(project, "commit", "-qm", "files and a gitlink")
    git(project, "update-ref", "refs/remotes/origin/master", "HEAD")
    return local_copy


def relink(path, target):
    (path / "link").unlink()
    (path / "link").symlink_to(target)


HIDDEN = {
    "skip-edited": ("--skip-worktree", "docs/a.txt", lambda p: (p / "docs/a.txt").write_text("EDITED\n")),
    "skip-exec-bit": ("--skip-worktree", "tool.sh", lambda p: (p / "tool.sh").chmod(0o755)),
    "skip-relinked": ("--skip-worktree", "link", lambda p: relink(p, "tool.sh")),
    "assume-edited": ("--assume-unchanged", "docs/a.txt", lambda p: (p / "docs/a.txt").write_text("EDITED\n")),
}


@pytest.mark.parametrize("case", HIDDEN)
def test_a_hidden_edit_keeps_the_copy(hidden_project, case):
    make, run, _proc = hidden_project
    bit, name, edit = HIDDEN[case]
    path = make()
    git(path, "update-index", bit, name)
    edit(path)
    assert git(path, "status", "--porcelain") == ""  # the premise: status is blind to it
    for apply in (False, True):
        row = run(path, apply=apply)
        assert not row["removed"] and not row.get("would") and path.is_dir(), row
        assert f"hidden index state: {name} (" in row["verdict"], row


def test_an_edit_outside_the_sparse_patterns_keeps_the_copy(hidden_project):
    make, run, _proc = hidden_project
    path = make()
    git(path, "sparse-checkout", "set", "--no-cone", "/*", "!/docs/")
    git(path, "config", "sparse.expectFilesOutsideOfPatterns", "true")  # else Git drops the bit by itself
    (path / "docs").mkdir()
    (path / "docs/a.txt").write_text("EDITED\n")
    row = run(path)
    assert not row["removed"] and "hidden index state: docs/a.txt" in row["verdict"], row


@pytest.mark.parametrize("present", [False, True], ids=["absent", "present-unchanged"])
def test_a_sparse_copy_with_nothing_edited_goes(hidden_project, present):
    make, run, _proc = hidden_project
    path = make()
    if present:
        git(path, "update-index", "--skip-worktree", "docs/a.txt", "tool.sh", "link")
    else:
        git(path, "sparse-checkout", "set", "--no-cone", "/*", "!/docs/")
        assert not (path / "docs/a.txt").exists()
    assert any(line.startswith("S ") for line in git(path, "ls-files", "-v").splitlines())
    row = run(path)
    assert row["removed"] and not path.exists(), row


@pytest.mark.parametrize("content", ["file", "empty-folder", "nothing"])
def test_an_uninitialised_submodule_with_content_keeps_the_copy(hidden_project, content):
    make, run, _proc = hidden_project
    path = make()
    if content == "file":
        (path / "sub/extra").write_text("mine")
    elif content == "empty-folder":
        (path / "sub/dir").mkdir()
    assert git(path, "status", "--porcelain") == ""
    row = run(path)
    if content == "nothing":
        assert row["removed"], row
    else:
        assert not row["removed"] and path.is_dir(), row
        assert "submodule directory has content: sub" in row["verdict"], row


def test_a_hidden_edit_made_during_the_removal_keeps_the_copy(hidden_project, monkeypatch):
    make, run, _proc = hidden_project
    path = make()
    git(path, "update-index", "--skip-worktree", "docs/a.txt")
    verify = disk_guard._verify_patches

    def late(*args, **kwargs):
        verify(*args, **kwargs)
        (path / "docs/a.txt").write_text("EDITED\n")

    monkeypatch.setattr(disk_guard, "_verify_patches", late)
    row = run(path)
    assert not row["removed"] and "hidden index state" in row["kept"], row


# ---------------------------------------------------------------- 5. a task-owned worktree (backup_and_remove)

@pytest.fixture
def gitlink_release(layout, release_fixture):
    """The release fixture's project with one mode-160000 folder, and backup_and_remove for a dry run and an apply."""
    copy, _remove, _proc = release_fixture
    project = layout.project
    git(project, "update-index", "--add", "--cacheinfo", f"160000,{git(project, 'rev-parse', 'HEAD')},sub")
    git(project, "commit", "-qm", "a gitlink")
    proc = layout.project.parent / "empty-proc"

    def remove(path, *, apply=True):
        return disk_guard.backup_and_remove(
            disk_guard.Candidate(path, "worktree", True), project, project / ".runtime",
            disk_guard.DiskConfig(backup_root=str(project.parent / "backups")), apply=apply, now=time.time(),
            proc=str(proc), settled={"task_fixture"}, cache_root=layout.suite, allocator=layout)

    return copy, remove


@pytest.mark.parametrize("content", ["file", "empty-folder", "nothing"])
def test_a_task_owned_worktree_with_submodule_content_is_not_removed(gitlink_release, content):
    """Backup_and_remove used to remove it with no busy signal, dirty false and no backup."""
    copy, remove = gitlink_release
    path = copy("owned", worktree=True)
    if content == "file":
        (path / "sub/extra").write_text("mine")
    elif content == "empty-folder":
        (path / "sub/dir").mkdir(parents=True)
    assert git(path, "status", "--porcelain") == ""  # the premise: status is blind to it
    for apply in (False, True):
        row = remove(path, apply=apply)
        if content == "nothing":
            if apply:
                assert row["removed"] and not path.exists(), row
            else:
                assert row.get("would") and path.is_dir(), row
            continue
        assert not row["removed"] and not row.get("would") and path.is_dir(), row
        assert "submodule directory has content: sub" in row["kept"], row
        assert not row.get("dirty") and not row.get("backup"), row
    if content == "file":
        assert (path / "sub/extra").read_text() == "mine"
    elif content == "empty-folder":
        assert (path / "sub/dir").is_dir()


# ---------------------------------------------------------------- 6. a copy kept by no branch, in a project with no pushable origin

@pytest.fixture
def friend_no_origin(layout, release_fixture, monkeypatch):
    """A project whose origin takes no push, as after setup renamed origin to the template."""
    _copy, _remove, _proc = release_fixture
    monkeypatch.setattr(disk_guard, "_pushed", lambda *_: False)
    monkeypatch.setattr(clean_copy, "_allocator", lambda _: layout)
    monkeypatch.setattr(clean_copy, "_worker_identity", lambda _: ("task_fixture", "term_fixture"))
    monkeypatch.setattr(disk_guard, "read_orca_view",
                        lambda *_: types.SimpleNamespace(tasks={"task_fixture": "completed"}, handles={}))
    monkeypatch.setattr(disk_guard, "live_users", lambda *_a, **_k: {})
    return layout.project


def _copy_with_a_commit(copy, name="first-copy"):
    path = copy(name, worktree=True)
    (path / "kept.txt").write_text("the only copy of this work\n")
    git(path, "add", "kept.txt")
    git(path, "commit", "-qm", "work kept nowhere else")
    return path, git(path, "rev-parse", "HEAD")


def test_a_copy_whose_commit_is_kept_nowhere_refuses_and_names_the_way_out(friend_no_origin, release_fixture):
    """No origin can take the backup push: the refusal names the branch or bundle, then release; the branch works."""
    copy = release_fixture[0]
    path, sha = _copy_with_a_commit(copy)
    with pytest.raises(clean_copy.Refused) as raised:
        clean_copy.release(str(path), main=str(friend_no_origin), apply=True)
    text = str(raised.value)
    assert "branch" in text and "bundle" in text and "then release" in text, text
    assert path.is_dir() and git(path, "rev-parse", "HEAD") == sha   # nothing was lost or removed

    git(friend_no_origin, "branch", f"keep-{sha[:12]}", sha)
    row = clean_copy.release(str(path), main=str(friend_no_origin), apply=True)
    assert row["removed"] and not path.exists(), row
    assert git(friend_no_origin, "rev-parse", f"keep-{sha[:12]}") == sha


def test_a_bundle_in_the_runtime_keeps_the_commit_and_then_release_works(friend_no_origin, release_fixture, tmp_path):
    copy = release_fixture[0]
    path, sha = _copy_with_a_commit(copy, "bundled-copy")
    runtime = friend_no_origin / ".runtime"
    runtime.mkdir(exist_ok=True)
    bundle = runtime / f"keep-{sha[:12]}.bundle"
    git(path, "bundle", "create", str(bundle), "HEAD")
    row = clean_copy.release(str(path), main=str(friend_no_origin), apply=True)
    assert row["removed"] and not path.exists(), row
    restored = tmp_path / "restored"
    restored.mkdir()
    git(restored, "init", "-q")
    git(restored, "fetch", "-q", str(bundle), "HEAD")
    assert git(restored, "rev-parse", "FETCH_HEAD") == sha


def test_a_worktree_on_a_local_branch_commit_releases_with_no_origin(friend_no_origin, release_fixture):
    """The first copy of a friend's local main: the branch keeps the commit, so no push is needed."""
    copy = release_fixture[0]
    path = copy("first-copy", worktree=True)
    sha = git(path, "rev-parse", "HEAD")
    row = clean_copy.release(str(path), main=str(friend_no_origin), apply=True)
    assert row["removed"] and not path.exists(), row
    assert git(friend_no_origin, "cat-file", "-t", sha) == "commit"


def test_rm_on_a_worktree_copy_points_to_release(friend_no_origin, release_fixture):
    """`rm` cannot judge a Git worktree; its refusal names `release`, the door that can."""
    copy = release_fixture[0]
    path = copy("worktree-copy", worktree=True)
    with pytest.raises(clean_copy.Refused, match="release"):
        clean_copy.remove(str(path), main=str(friend_no_origin))
    assert path.is_dir()
