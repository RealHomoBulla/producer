#!/usr/bin/env python3
"""A commit may not record a message another process wrote over it.

`git commit -m` writes its message to ONE fixed file, `$GIT_DIR/COMMIT_EDITMSG`, runs the hooks, then reads
that file back as the commit's message. A second writer inside the window decides what the first lane commits.

Cases, all on temp repos:
  1. the swap reproduces WITHOUT the guard (teeth: the harness can see the failure);
  2. the same window WITH the guard installed as the repo's commit-msg hook: refused, nothing
     committed, HEAD unmoved, and the refusal names both subjects;
  3. a plain single-lane commit is untouched (the guard is invisible when nobody races);
  4. the shapes that legitimately rewrite the message (-F, two -m paragraphs, a trailer, -c, -C,
     --amend, -e, merge, an editor commit) are not judged;
  5. `sha PATH` reports the commit that added the product path, not whoever committed last.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
import commit_msg_guard as guard  # noqa: E402
import knowledge_gate  # noqa: E402
from _gitenv import clean_git_env  # noqa: E402

GUARD = str(TOOLS / "commit_msg_guard.py")


def _env(**extra) -> dict:
    env = clean_git_env(GIT_AUTHOR_NAME="lane", GIT_AUTHOR_EMAIL="lane@example.test",
                        GIT_COMMITTER_NAME="lane", GIT_COMMITTER_EMAIL="lane@example.test",
                        GIT_EDITOR="true")
    env.pop("PRODUCER_ALLOW_MSG_GUARD", None)
    env.update(extra)
    return env


def _git(repo: Path, *args: str, **env) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=repo, env=_env(**env), capture_output=True, text=True)


def _repo(tmp_path: Path, slow_hook: bool = True) -> Path:
    repo = tmp_path / "r"
    repo.mkdir()
    assert _git(repo, "init", "-q", "-b", "main").returncode == 0
    _git(repo, "config", "user.name", "lane")
    _git(repo, "config", "user.email", "lane@example.test")
    for name in ("f1.txt", "f2.txt"):
        (repo / name).write_text(name[0] + "\n")
    _git(repo, "add", "f1.txt", "f2.txt")
    _git(repo, "commit", "-q", "-m", "setup")
    if slow_hook:  # stands in for a slow hook
        hook = repo / ".git" / "hooks" / "prepare-commit-msg"
        hook.write_text("#!/bin/sh\nsleep 2\nexit 0\n")
        hook.chmod(0o755)
    return repo


def _install_guard(repo: Path) -> None:
    """What `knowledge_gate.py install` writes for this repo's commit-msg hook, on a temp repo."""
    hook = repo / ".git" / "hooks" / "commit-msg"
    hook.write_text("#!/bin/sh\n"
                    'ROOT="$(git rev-parse --show-toplevel)"\n'
                    'PRODUCER_COMMIT_PID="$PPID" python3 "' + GUARD + '" check-msg "$1" || exit 1\n')
    hook.chmod(0o755)


def _subjects(repo: Path) -> list[str]:
    return _git(repo, "log", "--format=%h %s", "-4").stdout.strip().splitlines()


def _foreign_writer(repo: Path, text: str, delay: float = 1.0) -> threading.Thread:
    """The second lane: it writes the one shared message file inside the first lane's hook window."""
    def run():
        time.sleep(delay)
        (repo / ".git" / "COMMIT_EDITMSG").write_text(text)

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def test_the_swap_reproduces_without_the_guard(tmp_path):
    """Case 1 (teeth): unguarded, lane A's commit takes lane B's subject."""
    repo = _repo(tmp_path)
    (repo / "f1.txt").write_text("A\n")
    writer = _foreign_writer(repo, "BETA: another lane's subject\n")
    done = _git(repo, "commit", "-m", "ALPHA: lane A's own subject", "--only", "--", "f1.txt")
    writer.join()
    assert done.returncode == 0, done.stderr
    assert _subjects(repo)[0].endswith("BETA: another lane's subject"), _subjects(repo)
    # ... and the file that added it is lane A's, so the commit is mislabelled, not merely empty
    assert "BETA" in _git(repo, "log", "-1", "--format=%s", "--", "f1.txt").stdout


def test_the_guard_refuses_the_same_window(tmp_path):
    """Case 2: with the guard as commit-msg, the same window commits nothing and says why."""
    repo = _repo(tmp_path)
    _install_guard(repo)
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "f1.txt").write_text("A\n")
    writer = _foreign_writer(repo, "BETA: another lane's subject\n")
    done = _git(repo, "commit", "-m", "ALPHA: lane A's own subject", "--only", "--", "f1.txt")
    writer.join()
    assert done.returncode != 0
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head, "a refused commit must not land"
    assert "BETA: another lane's subject" in done.stderr and "ALPHA: lane A's own subject" in done.stderr
    assert "COMMIT MESSAGE GUARD" in done.stderr


def test_a_single_lane_commit_is_untouched(tmp_path):
    """Case 3: nobody races, the guard is invisible."""
    repo = _repo(tmp_path, slow_hook=False)
    _install_guard(repo)
    (repo / "f1.txt").write_text("A\n")
    done = _git(repo, "commit", "-m", "ALPHA: one lane, no race", "--only", "--", "f1.txt")
    assert done.returncode == 0, done.stderr
    assert _subjects(repo)[0].endswith("ALPHA: one lane, no race")


def test_a_foreign_write_after_a_clean_hook_still_passes_when_it_matches(tmp_path):
    """The guard judges the subject only: an earlier hook appending a trailer keeps the commit valid."""
    repo = _repo(tmp_path)
    _install_guard(repo)
    (repo / "f1.txt").write_text("A\n")
    msg = repo / "unique-msg.txt"
    msg.write_text("ALPHA: -F with its own file\n\nbody\n\nCo-Authored-By: Example Model "
                   "<noreply@example.com>\n")
    done = _git(repo, "commit", "-F", str(msg), "--only", "--", "f1.txt")
    assert done.returncode == 0, done.stderr
    assert _subjects(repo)[0].endswith("ALPHA: -F with its own file")


@pytest.mark.parametrize("argv,expected", [
    (["git", "commit", "-m", "ALPHA: x", "--only", "--", "a.txt"], "ALPHA: x"),
    (["git", "commit", "--message=ALPHA: x"], "ALPHA: x"),
    (["git", "commit", "-am", "ALPHA: x"], "ALPHA: x"),
    (["git", "commit", "-mALPHA: x"], "ALPHA: x"),
    (["git", "commit", "-a", "-m", "ALPHA: x", "-m", "second paragraph"], "ALPHA: x"),
    (["git", "-C", "/somewhere", "commit", "-m", "ALPHA: x"], "ALPHA: x"),
    (["git", "-c", "user.name=t", "commit", "-m", "ALPHA: x"], "ALPHA: x"),
])
def test_shapes_that_name_their_own_subject(argv, expected):
    """Case 4a: every -m form, and git's own globals, name a subject the guard can hold them to."""
    assert guard.intent(argv)[0] == expected


@pytest.mark.parametrize("argv", [
    ["git", "commit", "--amend", "-m", "ALPHA: x"],
    ["git", "commit", "-c", "HEAD"],
    ["git", "commit", "-C", "abc123"],
    ["git", "commit", "-e", "-m", "ALPHA: x"],
    ["git", "commit", "--fixup", "abc123"],
    ["git", "commit", "--squash", "abc123"],
    ["git", "commit"],
    ["git", "merge", "-m", "merge"],
])
def test_shapes_that_do_not_name_a_subject_are_never_judged(argv):
    """Case 4b: a gate that refuses valid commits is worse than the accident it prevents."""
    assert guard.intent(argv)[0] is None


def test_the_two_lane_interleave_refused_not_mislabelled(tmp_path):
    """The real shape: lane B commits from its own index, lane A loses.

    Both lanes are inside their hook window at once, so lane B's write lands in lane A's file. With
    the guard, lane A's commit is refused instead of being recorded under lane B's subject.
    """
    repo = _repo(tmp_path)
    _install_guard(repo)
    private = str(repo / ".git" / "indexB")
    _git(repo, "read-tree", "HEAD", GIT_INDEX_FILE=private)
    (repo / "f1.txt").write_text("A\n")
    lane_a = subprocess.Popen(["git", "commit", "-m", "ALPHA: lane A's own subject", "--only", "--",
                               "f1.txt"], cwd=repo, env=_env(), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True)
    time.sleep(0.6)
    (repo / "f2.txt").write_text("B\n")
    lane_b = subprocess.Popen(["git", "commit", "-m", "BETA: lane B's own subject", "--only", "--",
                               "f2.txt"], cwd=repo, env=_env(GIT_INDEX_FILE=private),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    aout = lane_a.communicate()
    bout = lane_b.communicate()
    rows = _subjects(repo)
    added_f1 = _git(repo, "log", "-1", "--format=%s", "--", "f1.txt").stdout.strip()
    # No commit may add lane A's file under lane B's subject: that is the incident.
    assert not ("BETA" in added_f1 and added_f1 != "setup"), rows
    assert lane_a.returncode != 0 or "ALPHA" in added_f1, (aout, bout, rows)


def test_sha_reads_the_product_path_not_head(tmp_path):
    """Case 5: `git log -1` gave a lane the Producer's commit as its own."""
    repo = _repo(tmp_path, slow_hook=False)
    product = repo / "work" / "report.md"
    product.parent.mkdir(parents=True)
    product.write_text("the delivery\n")
    _git(repo, "add", "work/report.md")
    _git(repo, "commit", "-q", "-m", "LANE-ONE: the report")
    mine = _git(repo, "log", "-1", "--format=%h", "--", "work/report.md").stdout.strip()
    (repo / "other.txt").write_text("x\n")
    _git(repo, "add", "other.txt")
    _git(repo, "commit", "-q", "-m", "producer: something else, four seconds later")
    head = _git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
    assert head != mine
    quoted = subprocess.run([sys.executable, GUARD, "sha", "work/report.md"], cwd=repo,
                            capture_output=True, text=True)
    assert quoted.returncode == 0 and quoted.stdout.strip() == mine, quoted.stdout
    ok = subprocess.run([sys.executable, GUARD, "verify", "work/report.md", mine], cwd=repo,
                        capture_output=True, text=True)
    assert ok.returncode == 0, ok.stdout
    wrong = subprocess.run([sys.executable, GUARD, "verify", "work/report.md", head], cwd=repo,
                           capture_output=True, text=True)
    assert wrong.returncode == 1 and "MISMATCH" in wrong.stdout


def test_install_writes_the_guard_into_the_commit_msg_hook():
    """The write-back is one command: `knowledge_gate.py install` must keep the guard in the hook."""
    body = knowledge_gate.commit_msg_hook_body()
    assert "commit_msg_guard.py" in body
    assert body.index("knowledge_gate.py") < body.index("commit_review.py") < body.index("commit_msg_guard.py")
    assert body.splitlines()[0].startswith("#!/bin/sh")


def test_the_installed_body_guards_a_real_commit(tmp_path):
    """The SHIPPED hook body, run by git, on one temp repo: a clean commit passes, a raced one is refused.

    The other two gates are stubbed to exit 0 (they are pinned by their own suites); the guard is the
    real file, reached through the real `$ROOT/tools/...` path the hook body writes.
    """
    repo = _repo(tmp_path, slow_hook=False)
    (repo / "tools").mkdir()
    (repo / "tools" / "commit_msg_guard.py").write_text(Path(TOOLS / "commit_msg_guard.py").read_text())
    for stub in ("knowledge_gate.py", "commit_review.py"):
        (repo / "tools" / stub).write_text("import sys\nsys.exit(0)\n")
    hook = repo / ".git" / "hooks" / "commit-msg"
    hook.write_text(knowledge_gate.commit_msg_hook_body())
    hook.chmod(0o755)
    slow = repo / ".git" / "hooks" / "prepare-commit-msg"
    slow.write_text("#!/bin/sh\nsleep 3\nexit 0\n")
    slow.chmod(0o755)

    (repo / "f1.txt").write_text("A\n")
    clean = _git(repo, "commit", "-a", "-m", "ALPHA: the shipped body, no race")
    assert clean.returncode == 0, clean.stderr
    assert _subjects(repo)[0].endswith("ALPHA: the shipped body, no race")

    (repo / "f1.txt").write_text("B\n")
    writer = _foreign_writer(repo, "BETA: another lane's subject\n", delay=1.2)
    raced = _git(repo, "commit", "-a", "-m", "ALPHA: the shipped body, raced")
    writer.join()
    assert raced.returncode != 0
    assert "COMMIT MESSAGE GUARD" in raced.stderr
    assert "ALPHA: the shipped body, raced" in raced.stderr
    assert "BETA: another lane's subject" in raced.stderr
    assert _git(repo, "log", "-1", "--format=%s").stdout.strip() == "ALPHA: the shipped body, no race"


def test_status_reports_a_stale_hook(tmp_path, monkeypatch):
    """A hook written before this change has no guard: `status` must not read that as covered."""
    hook = tmp_path / "hooks" / "commit-msg"
    hook.parent.mkdir()
    hook.write_text("#!/bin/sh\n# knowledge_gate\npython tools/knowledge_gate.py check-msg \"$1\"\n")
    monkeypatch.setattr(knowledge_gate, "_hook_path", lambda: hook)
    monkeypatch.setattr(knowledge_gate, "debt", lambda days: [])
    assert knowledge_gate.status() == 1
    hook.write_text(knowledge_gate.commit_msg_hook_body())
    assert knowledge_gate.status() == 0
