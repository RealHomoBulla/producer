r"""Make the toolchain importable for every test, whatever order the files run in.

Also gives every pytest invocation its own ``--basetemp`` directory."""
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

TOOLS = str(Path(__file__).resolve().parents[1])
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

_BASETEMP = {"path": None}


@pytest.fixture
def live_git_checkout():
    if not (Path(TOOLS).parent / ".git").exists():
        pytest.skip("live repository check needs the tracked tree and Git history")


@pytest.fixture
def tiny_git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.test")
    return repo, git


def pytest_configure(config):
    """Suffix an explicit ``--basetemp`` with pid + a random token (per run)."""
    basetemp = getattr(config.option, "basetemp", None)
    if not basetemp:
        return
    unique = "%s-%d-%s" % (basetemp, os.getpid(), uuid.uuid4().hex[:8])
    config.option.basetemp = unique
    _BASETEMP["path"] = unique


def pytest_unconfigure(config):
    """Drop this run's private directory; the shared path is not touched."""
    path = _BASETEMP.pop("path", None)
    if path:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture(autouse=True)
def _git_fixture_env_guard(monkeypatch):
    for name in list(os.environ):
        if name.startswith("GIT_") and not name.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_")):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _no_host_reaping(request, monkeypatch):
    """A Guardian tick in a test must never measure or prune the HOST's disk, worktrees or temp folders.

    The disk passes themselves are tested against throwaway layouts in test_scratch_allocator.py."""
    if not request.module.__name__.rsplit(".", 1)[-1].startswith(("test_guardian", "test_lead", "test_night")):
        return
    import disk_guard
    import scratch_allocator

    quiet = {"free": 1000.0, "warn": False, "block": "", "removed": []}
    monkeypatch.setattr(disk_guard, "guard_tick", lambda *a, **k: dict(quiet))
    for name in ("stray_worktrees_pass", "merged_branches_pass", "orca_worktrees_pass"):
        monkeypatch.setattr(disk_guard, name, lambda *a, **k: {})
    monkeypatch.setattr(scratch_allocator, "unmarked_exports", lambda *a, **k: [])
