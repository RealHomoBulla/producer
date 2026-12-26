"""A finished tree can be given back under any spelling of its path. Temp repositories only.

Some systems reach one home folder by two names, one a link to the other. `~/.cache/...` spells the first, the allocator
spells the second, and `release ~/.cache/.../<tree>` answered «locked with git worktree lock» about its own lock.
"""
import os
import subprocess
import sys
import time

import pytest

import clean_copy
import disk_guard
import scratch_allocator as scratch
from test_copy_release_gaps import DEAD, locked_tree, locks, rewrite  # noqa: F401
from test_scratch_allocator import fixture_backup_root, git, layout, release_fixture  # noqa: F401


@pytest.fixture
def spelled(layout, tmp_path):
    """The same path through a link to one of its parents, as a linked home folder is to the real one"""
    alias = tmp_path / "home"
    alias.symlink_to(tmp_path, target_is_directory=True)
    return lambda path: alias / path.relative_to(tmp_path)


def release(layout, path, *, apply=True):
    return clean_copy.release(str(path), main=str(layout.project), apply=apply)


@pytest.mark.parametrize("linked", [False, True], ids=["real-path", "home-link"])
def test_the_allocators_own_lock_never_refuses(layout, locked_tree, spelled, linked):
    tree = locked_tree(DEAD)
    asked = spelled(tree) if linked else tree
    assert release(layout, asked, apply=False)["would"]
    assert locks(layout.project)[str(tree)] == scratch.WORKTREE_LOCK  # a dry run lifts nothing
    assert release(layout, asked)["removed"]
    assert not tree.exists() and tree not in scratch.registered(layout.project)


def test_a_pass_that_names_the_tree_by_the_link_knows_the_lock(layout, locked_tree, spelled):
    tree = locked_tree(DEAD)
    held = locks(layout.project)
    assert disk_guard.allocator_locked(tree, held, layout)
    assert disk_guard.allocator_locked(spelled(tree), held, layout)


def test_a_shell_killed_before_its_record_goes_under_the_link_too(layout, locked_tree, spelled):
    tree = layout.managed / "bare-shell"
    tree.parent.mkdir(parents=True, exist_ok=True)
    git(layout.project, "worktree", "add", "--no-checkout", "--lock", "--reason", scratch.WORKTREE_LOCK,
        "--detach", str(tree))
    then = time.time() - 2 * 3600
    os.utime(tree / ".git", (then, then))
    assert release(layout, spelled(tree), apply=False)["would"]


@pytest.mark.parametrize("reason", ["", "ship base", scratch.WORKTREE_LOCK + ": keep"])
@pytest.mark.parametrize("linked", [False, True], ids=["real-path", "home-link"])
def test_a_lock_made_by_somebody_else_refuses(layout, locked_tree, spelled, linked, reason):
    tree = locked_tree(DEAD, reason=reason)
    with pytest.raises(clean_copy.Refused, match="locked with git worktree lock"):
        release(layout, spelled(tree) if linked else tree)
    assert tree.is_dir() and locks(layout.project)[str(tree)] == reason


@pytest.mark.parametrize("work", ["edited", "staged", "staged-then-undone", "untracked"])
def test_uncommitted_work_is_never_released(layout, locked_tree, spelled, work):
    tree = locked_tree(DEAD)
    name = "notes.md" if work == "untracked" else "data.bin"
    before = (tree / "data.bin").read_bytes()
    (tree / name).write_text("not committed")
    if work.startswith("staged"):
        git(tree, "add", name)
    if work == "staged-then-undone":  # the work is in the index alone: the file on disk equals HEAD
        (tree / name).write_bytes(before)
    for apply in (False, True):
        with pytest.raises(clean_copy.Refused, match="uncommitted work"):
            release(layout, spelled(tree), apply=apply)
    assert tree.is_dir() and locks(layout.project)[str(tree)] == scratch.WORKTREE_LOCK


def test_a_link_to_a_shared_build_is_not_work(layout, locked_tree, tmp_path):
    """A tree whose only untracked entry is a link named like a build folder: a link holds no work."""
    tree = locked_tree(DEAD)
    (tmp_path / "build").mkdir()
    (tree / "dist").symlink_to(tmp_path / "build")
    assert release(layout, tree)["removed"]
    assert (tmp_path / "build").is_dir()


def test_a_live_process_inside_is_never_released(layout, locked_tree, spelled):
    tree = locked_tree(DEAD)
    inside = subprocess.Popen([sys.executable, "-c", "print(1, flush=True); import time; time.sleep(60)"],
                              cwd=tree, stdout=subprocess.PIPE)
    try:
        assert inside.stdout.readline()
        with pytest.raises(clean_copy.Refused, match="open file, working directory"):
            release(layout, spelled(tree))
        assert tree.is_dir()
    finally:
        inside.kill()
        inside.wait()
        inside.stdout.close()
    assert release(layout, spelled(tree))["removed"]


def test_a_live_owner_is_never_released(layout, locked_tree, spelled):
    tree = locked_tree(DEAD)
    rewrite(tree, pid=os.getpid(), started=scratch._started(os.getpid()), time=time.time())
    with pytest.raises(clean_copy.Refused, match=f"owner pid {os.getpid()} is alive"):
        release(layout, spelled(tree))
    assert tree.is_dir()
