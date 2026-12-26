"""Fresh linked checkout containment. Only miniature repositories and a private allocator."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

import clean_copy
import scratch_allocator as scratch

from _gitenv import clean_git_env  # noqa: E402


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=test@example.test", *args],
        text=True, env=clean_git_env(),
    ).strip()


OLD = "work/agents/reports/2026_10_01_old.md"


def shared(repo):
    return (git(repo, "rev-parse", "HEAD"), git(repo, "symbolic-ref", "HEAD"),
            (repo / ".git/index").read_bytes(), (repo / "data").read_bytes(),
            git(repo, "show", ":data"), (repo / ".git/logs/HEAD").read_bytes(),
            (repo / ".git/logs/refs/heads/master").read_bytes(),
            (repo.parent / "neighbor/.git").read_bytes(),
            (repo / ".git/worktrees/neighbor/gitdir").read_bytes(),
            (repo / ".git/worktrees/neighbor/HEAD").read_bytes())


@pytest.fixture
def case(tmp_path, monkeypatch):
    repo = tmp_path / "main"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "master")
    (repo / ".gitignore").write_text(".runtime/\n")
    (repo / OLD).parent.mkdir(parents=True)
    (repo / OLD).write_text("history")
    (repo / "data").write_text("original")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "population target")
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "commit", "-qm", "ahead", "--allow-empty")
    git(repo, "worktree", "add", "-q", "--detach", "--no-checkout", str(tmp_path / "neighbor"), sha)
    (repo / "data").write_text("staged")
    git(repo, "add", "data")
    (repo / "data").write_text("dirty")
    layout = scratch.Allocator(repo, tmp_path / "suite", (), 2**24)
    monkeypatch.setattr(clean_copy, "_allocator", lambda _: layout)
    monkeypatch.setattr(clean_copy, "_worker_identity", lambda _: ("task_fixture", ""))
    monkeypatch.delenv("FULL_CHECKOUT", raising=False)
    return repo, layout.managed / "due", sha


def test_record_only_main_redirect(case, monkeypatch):
    repo, path, sha = case
    for _ in range(58):
        git(repo, "commit", "-qm", "ahead", "--allow-empty")
    assert git(repo, "rev-list", "--count", sha + "..HEAD") == "59"
    original = shared(repo)
    attempts = []
    slim = clean_copy.slim_worktree
    spawn = subprocess.Popen

    def redirect(*args, **kwargs):
        result = slim(*args, **kwargs)
        (path / ".git").write_text(f"gitdir: {repo / '.git'}\n")
        return result

    def record(argv, *args, **kwargs):
        if argv[0] == "git" and any(op in argv for op in ("reset", "read-tree", "remove")):
            attempts.append(argv[1:])
            raise scratch.Refused("recorded only")
        return spawn(argv, *args, **kwargs)

    monkeypatch.setattr(clean_copy, "slim_worktree", redirect)
    monkeypatch.setattr(subprocess, "Popen", record)
    with pytest.raises(scratch.Refused):
        clean_copy.allocate_worktree(str(path), main=str(repo), rev=sha, branch="eng/due")
    assert shared(repo) == original
    assert attempts == []
    assert (path / ".git").read_text() == f"gitdir: {repo / '.git'}\n"


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("branch", [None, "eng/due"])
def test_population(case, monkeypatch, full, branch):
    repo, path, sha = case
    original = shared(repo)
    if full:
        monkeypatch.setenv("FULL_CHECKOUT", "1")
    for name, value in {"GIT_DIR": repo / ".git", "GIT_WORK_TREE": repo,
                        "GIT_COMMON_DIR": repo / ".git", "GIT_INDEX_FILE": repo / ".git/index",
                        "GIT_CONFIG_COUNT": 1, "GIT_CONFIG_KEY_0": "core.worktree",
                        "GIT_CONFIG_VALUE_0": repo}.items():
        monkeypatch.setenv(name, str(value))
    real = subprocess.Popen
    pids = []

    def spy(argv, *args, **kwargs):
        if argv[0] == "git" and ("read-tree" in argv or "sparse-checkout" in argv):
            assert not {key for key in kwargs["env"] if key.startswith("GIT_")} - {"GIT_OPTIONAL_LOCKS"}
            admin = Path(git(path, "rev-parse", "--absolute-git-dir"))
            assert argv[1].startswith("--git-dir=") and argv[2].startswith("--work-tree=")
            assert Path(argv[1].split("=", 1)[1]).samefile(admin)
            assert Path(argv[2].split("=", 1)[1]).samefile(path)
            assert Path(kwargs["cwd"]).samefile(path)
            if "read-tree" in argv:
                assert argv[-4:] == ["read-tree", "-m", "-u", "HEAD"]
            child = real(argv, *args, **kwargs)
            pids.append(child.pid)
            return child
        assert "reset" not in argv
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", spy)
    clean_copy.allocate_worktree(str(path), main=str(repo), rev=sha, branch=branch)
    assert shared(repo) == original
    assert (path / "data").read_text() == "original"
    assert (path / OLD).exists() == full
    assert git(path, "status", "--porcelain", "--untracked-files=no") == ""
    assert git(path, "rev-parse", "HEAD") == sha
    symbol = "refs/heads/" + branch if branch else "HEAD"
    assert git(path, "rev-parse", "--symbolic-full-name", "HEAD") == symbol
    admin = Path(git(path, "rev-parse", "--absolute-git-dir"))
    assert not (admin / "ORIG_HEAD").exists()
    assert len((admin / "logs/HEAD").read_text().splitlines()) == 1
    if branch:
        assert len((repo / ".git/logs" / symbol).read_text().splitlines()) == 1
    log = repo / ".runtime/worktree-operations.jsonl"
    assert log.stat().st_mode & 0o777 == 0o600
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert [r["operation"] for r in rows] == ([] if full else ["sparse"] * 2) + ["populate"] * 2
    assert [r["childPid"] for r in rows[::2]] == pids
    for start, end in zip(rows[::2], rows[1::2]):
        assert start == dict(operation=end["operation"], outcome="started", childPid=end["childPid"],
                             start=end["start"], parentPid=os.getpid(), task="task_fixture", cwd=str(path),
                             topLevel=str(path), gitdir=str(admin), commonDir=str(repo / ".git"),
                             symbolicHead=symbol, old=sha, target=sha)
        assert end == dict(start, finish=end["finish"], outcome=0)
        assert end["finish"] >= start["start"] and start["start"].endswith("+00:00")



@pytest.mark.parametrize("stage", ["sparse", "populate"])
@pytest.mark.parametrize("fault", [
    "directory", "symlink", "marker", "owner", "pointer", "backlink", "common", "lock",
    "master", "detached", "sha", "top", "gitdir", "resolved-common", "index",
])
def test_refuse_at_each_boundary(case, monkeypatch, stage, fault):
    repo, path, sha = case
    original = shared(repo)
    attempts = []
    real = clean_copy._linked_git
    spawn = subprocess.Popen
    read = clean_copy._git
    changed = False

    def wrong_context(base, *args, **kwargs):
        output = read(base, *args, **kwargs)
        if changed and Path(base) == path and "--show-toplevel" in args:
            fields = output.splitlines()
            if fault == "top":
                fields[2] = str(repo)
            elif fault == "gitdir":
                fields[0] = str(repo / ".git")
            elif fault == "resolved-common":
                fields[1] = str(repo.parent / "other/.git")
            return "\n".join(fields) + "\n"
        return output

    def intercept(argv, *args, **kwargs):
        if changed and argv[0] == "git" and any(op in argv for op in
                                                ("reset", "sparse-checkout", "read-tree", "remove")):
            attempts.append(argv)
            raise scratch.Refused("blocked unsafe child")
        return spawn(argv, *args, **kwargs)

    def inject(tree, operation, *args, **kwargs):
        nonlocal changed
        if operation == stage:
            admin = tree.admin
            if fault in ("directory", "symlink"):
                moved = path.with_name("moved")
                path.rename(moved)
                if fault == "directory":
                    path.mkdir()
                    for name in (".git", ".runtime"):
                        (moved / name).rename(path / name)
                else:
                    path.symlink_to(moved)
            elif fault in ("marker", "owner"):
                marker = path / scratch.MARKER
                row = json.loads(marker.read_text())
                row.update({"ino": -1} if fault == "marker" else {"task": "task_foreign"})
                marker.write_text(json.dumps(row))
            elif fault == "pointer":
                (path / ".git").rename(path / "pointer")
                (path / ".git").symlink_to("pointer")
            elif fault == "backlink":
                (admin / "gitdir").write_text(str(repo.parent / "neighbor/.git"))
            elif fault == "common":
                (admin / "commondir").write_text(str(repo.parent))
            elif fault == "lock":
                (admin / "locked").write_text("foreign")
            elif fault == "master":
                (admin / "HEAD").write_text("ref: refs/heads/master\n")
            elif fault == "detached":
                (admin / "HEAD").write_text(sha + "\n")
            elif fault == "sha":
                git(repo, "update-ref", "refs/heads/eng/due", original[0], sha)
            elif fault == "index":
                (admin / "index").write_bytes(b"foreign index")
            changed = True
        return real(tree, operation, *args, **kwargs)

    monkeypatch.setattr(clean_copy, "_linked_git", inject)
    monkeypatch.setattr(clean_copy, "_git", wrong_context)
    monkeypatch.setattr(subprocess, "Popen", intercept)
    with pytest.raises(scratch.Refused):
        clean_copy.allocate_worktree(str(path), main=str(repo), rev=sha, branch="eng/due")
    assert changed and not attempts
    assert path.exists() and shared(repo) == original


@pytest.mark.parametrize("stage", ["sparse", "populate"])
def test_failed_child_is_logged_and_retry_works(case, monkeypatch, stage):
    repo, path, sha = case
    original = shared(repo)
    real = clean_copy._linked_git

    def fail(tree, operation, *args, **kwargs):
        if stage == operation:
            return real(tree, operation, *args, "--invalid-fixture-option", **kwargs)
        return real(tree, operation, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(clean_copy, "_linked_git", fail)
        with pytest.raises(scratch.Refused, match=stage + " failed"):
            clean_copy.allocate_worktree(str(path), main=str(repo), rev=sha)
    assert not path.exists() and path not in scratch.registered(repo)
    log = (repo / ".runtime/worktree-operations.jsonl").read_text()
    assert "invalid-fixture-option" not in log
    failed = json.loads(log.splitlines()[-1])
    assert failed["operation"] == stage and failed["outcome"] > 0
    assert shared(repo) == original
    clean_copy.allocate_worktree(str(path), main=str(repo), rev=sha)
    assert (path / "data").read_text() == "original" and shared(repo) == original


def test_registration_failure_only_removes_empty_reservation(case):
    repo, path, sha = case
    original = shared(repo)
    git(repo, "branch", "taken", sha)
    with pytest.raises(scratch.Refused):
        clean_copy.allocate_worktree(str(path), main=str(repo), rev=sha, branch="taken")
    assert not path.exists() and git(repo, "rev-parse", "taken") == sha
    assert shared(repo) == original


def test_cleanup_rechecks_owner_after_failure(case, monkeypatch):
    repo, path, sha = case
    original = shared(repo)

    def fail(*args, **kwargs):
        (path / scratch.MARKER).write_text("{}")
        (path / "keep").write_text("unowned")
        raise scratch.Refused("fixture after population")

    monkeypatch.setattr(clean_copy, "link_worktree", fail)
    with pytest.raises(scratch.Refused, match="owner"):
        clean_copy.allocate_worktree(str(path), main=str(repo), rev=sha)
    assert (path / "keep").read_text() == "unowned" and path in scratch.registered(repo)
    assert shared(repo) == original


@pytest.mark.parametrize("name", ["main", "master"])
def test_the_main_branch_is_rejected_before_registration(case, name):
    repo, path, sha = case
    original = shared(repo)
    with pytest.raises(scratch.Refused, match="unsafe worktree branch"):
        clean_copy.allocate_worktree(str(path), main=str(repo), rev=sha, branch=name)
    assert not path.exists() and shared(repo) == original



@pytest.mark.parametrize("kind", ["public", "link"])
def test_untrusted_event_log_stops_checkout(case, kind):
    repo, path, sha = case
    original = shared(repo)
    log = repo / ".runtime/worktree-operations.jsonl"
    log.parent.mkdir()
    if kind == "public":
        log.touch()
        log.chmod(0o644)
    else:
        log.symlink_to(repo / "data")
    with pytest.raises((scratch.Refused, OSError)):
        clean_copy.allocate_worktree(str(path), main=str(repo), rev=sha)
    assert shared(repo) == original
    assert not path.exists()
    if kind == "public":
        assert not log.read_bytes()


def test_destination_replaced_after_add_is_not_marked_or_removed(case, monkeypatch):
    repo, path, sha = case
    original = shared(repo)
    read = clean_copy._git

    def replace(base, *args, **kwargs):
        result = read(base, *args, **kwargs)
        if args[:2] == ("worktree", "add"):
            path.rename(path.with_name("moved"))
            path.mkdir()
            (path / "keep").write_text("replacement")
        return result

    monkeypatch.setattr(clean_copy, "_git", replace)
    with pytest.raises(scratch.Refused, match="directory"):
        clean_copy.allocate_worktree(str(path), main=str(repo), rev=sha)
    assert (path / "keep").read_text() == "replacement" and not (path / scratch.MARKER).exists()
    assert path in scratch.registered(repo) and shared(repo) == original
