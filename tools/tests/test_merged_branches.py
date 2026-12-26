"""A branch that is on the main branch goes by itself, whether the project calls that branch `main` or `master`."""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import disk_guard  # noqa: E402

LATER = 3 * 3600


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def project(tmp_path: Path, base: str, origin: str = "") -> Path:
    root = tmp_path / "project"
    git(tmp_path, "init", "-q", "-b", base, str(root))
    git(root, "commit", "-q", "--allow-empty", "-m", "first")
    git(root, "branch", "joined")
    git(root, "switch", "-q", "-c", "open")
    git(root, "commit", "-q", "--allow-empty", "-m", "nobody has this")
    git(root, "switch", "-q", base)
    if origin:
        git(tmp_path, "init", "-q", "--bare", "-b", origin, str(tmp_path / "origin"))
        git(root, "remote", "add", "origin", str(tmp_path / "origin"))
        git(root, "push", "-q", "origin", f"{base}:{origin}", "joined", "open")
    return root


def sweep(root: Path, tmp_path: Path, **more) -> dict:
    return disk_guard.merged_branches_pass(root, tmp_path / "run", now=time.time() + LATER, apply=True, **more)


@pytest.mark.parametrize("base", ["main", "master"])
def test_only_the_joined_branch_goes(tmp_path, base):
    root = project(tmp_path, base)
    done = sweep(root, tmp_path)
    assert (done["error"], done["deleted"]) == ("", ["joined"])
    assert git(root, "branch", "--format=%(refname:short)").split() == [base, "open"]


@pytest.mark.parametrize("base,other", [("main", "master"), ("master", "main")])
def test_neither_main_branch_ever_goes(tmp_path, base, other):
    root = project(tmp_path, base)
    git(root, "branch", other)
    sweep(root, tmp_path)
    assert sorted(git(root, "branch", "--format=%(refname:short)").split()) == ["main", "master", "open"]


def test_a_project_with_neither_is_left_alone(tmp_path):
    root = project(tmp_path, "trunk")
    done = sweep(root, tmp_path)
    assert done["error"] and "joined" in git(root, "branch")


@pytest.mark.parametrize("origin", ["main", "master"])
def test_the_copy_at_origin_goes_with_it(tmp_path, origin):
    root = project(tmp_path, "main", origin)
    assert sweep(root, tmp_path, remote=True)["remoteDeleted"] == ["joined"]
    assert git(tmp_path / "origin", "branch", "--format=%(refname:short)").split() == [origin, "open"]


@pytest.mark.parametrize("origin", ["main", "master"])
def test_a_pushed_commit_counts_as_safe(tmp_path, origin):
    root = project(tmp_path, "main", origin)
    assert disk_guard.main_branch(root, "refs/remotes/origin") == origin
    assert disk_guard._orca_wt_pushed(root)
    git(root, "commit", "-q", "--allow-empty", "-m", "only here")
    git(root, "switch", "-q", "--detach")
    git(root, "commit", "-q", "--allow-empty", "-m", "in no branch at all")
    assert not disk_guard._orca_wt_pushed(root)
