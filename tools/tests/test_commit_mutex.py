#!/usr/bin/env python3
"""Two lanes in one git dir can never be inside the message window at once.

`git commit -m/-F` writes its message into ONE fixed file per git directory, runs the hooks, then
reads that file back. `tools/commit_msg_guard.py` refuses a commit whose file no longer starts with
its own subject, but it looks BEFORE git reads the file back, and a foreign write in the few
milliseconds between the two is still recorded.

The fix serialises the window instead of inspecting it: `pre-commit` (git runs it before writing the
message) takes `$GIT_DIR/producer-commit.lock` for the `git commit` pid, `post-commit` gives it back, a
second lane waits at its own `pre-commit` and refuses after `PRODUCER_COMMIT_LOCK_WAIT` seconds, and a
lock whose holder is gone is taken over.

Cases, all in temp repos with the real tools copied in (the two other commit-msg gates stubbed):
  1. teeth: without the mutex a two-lane overlap loses or mislabels a commit (both outcomes counted);
  2. the same shape with the mutex: both lanes commit, each under its own subject, no refusal;
  3. the post-commit check: a raw write that lands after the guard still mislabels HEAD, and the
     alarm says so instead of leaving it silent;
  4. a sequential loop never refuses (the mutex is invisible when nobody races);
  5. a stale lock (dead pid) is taken over, a live holder makes this lane wait and then refuse;
  6. the lock exists while `prepare-commit-msg` runs — i.e. before git writes the message;
  7. a merge takes it in prepare-commit-msg (no pre-commit hook runs) and post-merge releases it;
  8. install writes the mutex into all four hooks, keeps a backup of what it replaced, and a copy
     without the tool still commits.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
import commit_mutex as mutex  # noqa: E402
import knowledge_gate  # noqa: E402
from _gitenv import clean_git_env  # noqa: E402


def _env(**extra) -> dict:
    env = clean_git_env(GIT_AUTHOR_NAME="lane", GIT_AUTHOR_EMAIL="lane@example.test",
                        GIT_COMMITTER_NAME="lane", GIT_COMMITTER_EMAIL="lane@example.test",
                        GIT_EDITOR="true")
    for name in ("PRODUCER_ALLOW_COMMIT_LOCK", "PRODUCER_COMMIT_PID", "PRODUCER_COMMIT_LOCK_WAIT", "PRODUCER_ALLOW_MSG_GUARD"):
        env.pop(name, None)
    env.update(extra)
    return env


def _git(repo: Path, *args: str, **env) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=repo, env=_env(**env), capture_output=True, text=True)


def _hooks(repo: Path) -> Path:
    return repo / ".git" / "hooks"


def _repo(tmp_path: Path, mutex_hooks: bool = True, slow: float = 0.0) -> Path:
    """A temp repo carrying this lane's hooks; `slow` widens prepare-commit-msg."""
    repo = tmp_path / "r"
    repo.mkdir()
    assert _git(repo, "init", "-q", "-b", "master").returncode == 0
    _git(repo, "config", "user.name", "lane")
    _git(repo, "config", "user.email", "lane@example.test")
    (repo / "tools").mkdir()
    for tool in ("commit_mutex.py", "commit_msg_guard.py"):
        (repo / "tools" / tool).write_text((TOOLS / tool).read_text(encoding="utf-8"), encoding="utf-8")
    for stub in ("knowledge_gate.py", "commit_review.py"):
        (repo / "tools" / stub).write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
    (repo / "f1.txt").write_text("init\n")
    (repo / "f2.txt").write_text("init\n")
    _git(repo, "add", "f1.txt", "f2.txt")
    assert _git(repo, "commit", "-q", "-m", "setup").returncode == 0
    _install(repo, mutex_hooks=mutex_hooks, slow=slow)
    return repo


def _without_mutex(body: str) -> str:
    """The same hook with the mutex block deleted by hand."""
    out, skipping = [], False
    for line in body.splitlines(keepends=True):
        if line.startswith('if [ -f "$ROOT/tools/commit_mutex.py" ]'):
            skipping = True
            continue
        if skipping and line.strip() == "fi":
            skipping = False
            continue
        if "commit_mutex.py" in line:
            continue
        out.append(line)
    return "".join(out)


def _install(repo: Path, mutex_hooks: bool = True, slow: float = 0.0) -> None:
    hooks = _hooks(repo)
    knowledge_gate.install_mutex_hooks(hooks)
    (_hooks(repo) / "commit-msg").write_text(knowledge_gate.commit_msg_hook_body(), encoding="utf-8")
    for hook in hooks.iterdir():
        if hook.suffix != ".sample" and hook.is_file():
            hook.chmod(0o755)
    prepare = hooks / "prepare-commit-msg"
    body = prepare.read_text(encoding="utf-8")
    if not mutex_hooks:
        body = _without_mutex(body)
        for name in ("pre-commit", "post-commit", "post-merge"):
            hook = hooks / name
            hook.write_text(_without_mutex(hook.read_text(encoding="utf-8")), encoding="utf-8")
            hook.chmod(0o755)
    if slow:  # a slow hook set is what makes the window wide enough to measure
        body = body.replace("exit 0\n", "sleep %s\nexit 0\n" % slow, 1) \
            if "exit 0\n" in body else body
        lines = body.splitlines(keepends=True)
        lines.insert(1, "sleep %s\n" % slow)  # first line after the shebang: nothing runs before it
        body = "".join(lines)
    prepare.write_text(body, encoding="utf-8")
    prepare.chmod(0o755)


def _two_lanes(repo: Path, offset: float) -> dict:
    """Lane A commits f1 on the shared index, lane B commits f2 from a PRIVATE index `offset` s later.

    A private index is how a lane gets past `.git/index.lock`.
    """
    private = str(repo / ".git" / "indexB")
    _git(repo, "read-tree", "HEAD", GIT_INDEX_FILE=private)
    (repo / "f1.txt").write_text("A\n")
    (repo / "f2.txt").write_text("B\n")
    lane_a = subprocess.Popen(["git", "commit", "-m", "ALPHA: lane A", "--only", "--", "f1.txt"],
                              cwd=repo, env=_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True)
    time.sleep(offset)
    lane_b = subprocess.Popen(["git", "commit", "-m", "BETA: lane B", "--only", "--", "f2.txt"],
                              cwd=repo, env=_env(GIT_INDEX_FILE=private), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True)
    aout = lane_a.communicate()
    bout = lane_b.communicate()
    subj_a = _git(repo, "log", "-1", "--format=%s", "--", "f1.txt").stdout.strip()
    subj_b = _git(repo, "log", "-1", "--format=%s", "--", "f2.txt").stdout.strip()
    return {"a_rc": lane_a.returncode, "b_rc": lane_b.returncode, "a_err": aout[1], "b_err": bout[1],
            "a_subject": subj_a, "b_subject": subj_b,
            "mislabelled": int("BETA" in subj_a) + int("ALPHA" in subj_b),
            "refused": int(lane_a.returncode != 0) + int(lane_b.returncode != 0),
            "commits": len([row for row in _git(repo, "log", "--format=%s").stdout.split("\n")
                            if row and row != "setup"])}


BAND = (0.20, 0.35, 0.50)  # lane B starts this long after lane A, all inside A's hook window


def test_without_the_mutex_two_lanes_damage_each_other(tmp_path):
    """Case 1 (teeth): Guard installed, mutex removed by hand.

    Every overlap in the band either destroys a lane's commit (the guard refuses it) or records one
    lane's file under the other lane's subject. Both are damage; the test counts both, because a fix
    that only turned mislabels into refusals would still lose a lane's work.
    """
    damaged = 0
    for offset in BAND:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repo(Path(tmp), mutex_hooks=False, slow=0.3)
            out = _two_lanes(repo, offset)
            damaged += 1 if (out["refused"] or out["mislabelled"]) else 0
    assert damaged == len(BAND), "the harness cannot see the damage it is meant to prevent"


def test_the_mutex_stops_the_collision_at_the_lane_that_arrives_last(tmp_path):
    """Case 2: same shape, same band, the mutex installed.

    The lane that arrives first commits untouched (the guard used to destroy exactly that lane), the
    second is refused by OUR line — naming the holder and saying nothing of its own was lost — and
    its immediate re-run lands under its own subject. No commit is ever mislabelled.
    """
    for offset in BAND:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repo(Path(tmp), mutex_hooks=True, slow=0.3)
            out = _two_lanes(repo, offset)
            assert out["mislabelled"] == 0, (offset, out)
            assert out["a_subject"] == "ALPHA: lane A", (offset, out)
            assert out["commits"] == 1, (offset, out)
            assert out["commits"] + out["refused"] == 2, (offset, out)
            refused = out["b_err"] if out["b_rc"] else out["a_err"]
            assert "COMMIT MUTEX refused this commit" in refused, (offset, out)
            assert not refused.strip().startswith("fatal:"), "the refusal must be ours, not git's"
            assert not (repo / ".git" / "producer-commit.lock").exists(), offset
            # the refused lane re-runs: nothing of it was lost, and it lands under its own subject
            again = _git(repo, "commit", "-m", "BETA: lane B, re-run", "--only", "--", "f2.txt")
            assert again.returncode == 0, (offset, again.stderr)
            assert _git(repo, "log", "-1", "--format=%s", "--", "f2.txt").stdout.strip() \
                == "BETA: lane B, re-run", offset


def test_the_post_commit_check_shouts_when_head_is_not_what_the_commit_asked_for(tmp_path):
    """Case 3: the belt-and-braces detector, deterministically.

    Whatever reaches HEAD after the guard (a raw writer, a shape no hook sees), the lane must be
    told: post-commit compares HEAD's subject with the one recorded at commit-msg time and writes an
    alarm that names both. A record that matches is silent.
    """
    repo = _repo(tmp_path, slow=0.0)
    git_pid = str(os.getpid())
    record = repo / ".git" / ("producer-commit-expect.%s.json" % git_pid)
    record.write_text(json.dumps({"subject": "ALPHA: what this lane asked for", "time": time.time()}),
                      encoding="utf-8")
    run = subprocess.run([sys.executable, str(TOOLS / "commit_mutex.py"), "check-head"], cwd=repo,
                         env=_env(PRODUCER_COMMIT_PID=git_pid), capture_output=True, text=True)
    assert run.returncode == 1, run.stdout + run.stderr
    assert "COMMIT MUTEX ALARM" in run.stderr, run.stderr
    assert "ALPHA: what this lane asked for" in run.stderr and "setup" in run.stderr  # HEAD's subject
    alarms = repo / ".git" / "producer-commit-alarms.log"
    assert alarms.exists() and "ALPHA: what this lane asked for" in alarms.read_text(encoding="utf-8")
    assert not record.exists(), "the record is consumed once"

    (repo / "f1.txt").write_text("A\n")
    assert _git(repo, "commit", "-am", "ALPHA: what this lane asked for").returncode == 0
    record.write_text(json.dumps({"subject": "ALPHA: what this lane asked for"}), encoding="utf-8")
    quiet = subprocess.run([sys.executable, str(TOOLS / "commit_mutex.py"), "check-head"], cwd=repo,
                           env=_env(PRODUCER_COMMIT_PID=git_pid), capture_output=True, text=True)
    assert quiet.returncode == 0 and "ALARM" not in quiet.stderr, quiet.stderr


def test_a_sequential_loop_is_never_refused(tmp_path):
    """Case 4: eight commits in a row, each under its own subject, no lock left behind."""
    repo = _repo(tmp_path, slow=0.0)
    for i in range(8):
        (repo / "f1.txt").write_text("round %d\n" % i)
        done = _git(repo, "commit", "-am", "ALPHA: round %d" % i)
        assert done.returncode == 0, (i, done.stderr)
        assert _git(repo, "log", "-1", "--format=%s").stdout.strip() == "ALPHA: round %d" % i
        assert not (repo / ".git" / "producer-commit.lock").exists(), i
    assert not list((repo / ".git").glob("producer-commit-expect.*"))


def _write_lock(repo: Path, pid: int, start=None) -> Path:
    lock = repo / ".git" / "producer-commit.lock"
    lock.write_text(json.dumps({"pid": pid, "start": start, "host": socket.gethostname(),
                                "time": time.time(), "cmd": "lane B: git commit"}), encoding="utf-8")
    return lock


def test_a_stale_lock_is_taken_over(tmp_path):
    """Case 5a: a lock whose pid is gone is never waited on."""
    repo = _repo(tmp_path)
    _write_lock(repo, 999_999)
    (repo / "f1.txt").write_text("A\n")
    done = _git(repo, "commit", "-am", "ALPHA: after a dead holder")
    assert done.returncode == 0, done.stderr
    assert "took over a stale lock" in done.stderr
    assert _git(repo, "log", "-1", "--format=%s").stdout.strip() == "ALPHA: after a dead holder"
    assert not (repo / ".git" / "producer-commit.lock").exists()


def test_a_live_holder_makes_the_lane_wait_then_refuse(tmp_path):
    """Case 5b: a live holder is waited for, then the lane refuses with a line naming it."""
    repo = _repo(tmp_path)
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        _write_lock(repo, holder.pid, mutex.proc_start(holder.pid))
        head = _git(repo, "rev-parse", "HEAD").stdout.strip()
        (repo / "f1.txt").write_text("A\n")
        began = time.monotonic()
        done = _git(repo, "commit", "-am", "ALPHA: blocked", PRODUCER_COMMIT_LOCK_WAIT="1")
        waited = time.monotonic() - began
        assert done.returncode != 0
        assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head, "a refused commit must not land"
        assert "COMMIT MUTEX refused this commit" in done.stderr
        assert "pid %d" % holder.pid in done.stderr
        assert 0.9 <= waited <= 20, waited
        assert (repo / ".git" / "producer-commit.lock").exists(), "another lane's lock is never removed"
    finally:
        holder.kill()
        holder.wait()
    done = _git(repo, "commit", "-am", "ALPHA: after the holder died")
    assert done.returncode == 0, done.stderr
    assert _git(repo, "log", "-1", "--format=%s").stdout.strip() == "ALPHA: after the holder died"


def test_the_lock_exists_before_git_writes_the_message(tmp_path):
    """Case 6: pre-commit runs before the message write, so the lock is held while it is written."""
    repo = _repo(tmp_path)
    probe = repo / ".git" / "prepare-sees-lock"
    prepare = _hooks(repo) / "prepare-commit-msg"
    body = prepare.read_text(encoding="utf-8")
    assert body.rstrip().endswith("exit 0")
    probe_line = ('if [ -f "$(git rev-parse --absolute-git-dir)/producer-commit.lock" ]; then\n'
                  '  echo held > "' + str(probe) + '"\n'
                  "fi\n")
    prepare.write_text(body.rstrip()[: -len("exit 0")] + probe_line + "exit 0\n", encoding="utf-8")
    prepare.chmod(0o755)
    (repo / "f1.txt").write_text("A\n")
    assert _git(repo, "commit", "-am", "ALPHA: the lock is already ours").returncode == 0
    assert probe.exists(), "prepare-commit-msg ran without the lock: the message window is open"
    assert not (repo / ".git" / "producer-commit.lock").exists()


def test_a_merge_takes_the_lock_and_post_merge_releases_it(tmp_path):
    """Case 7: a merge runs no pre-commit hook; prepare-commit-msg takes it, post-merge drops it."""
    repo = _repo(tmp_path, slow=0.0)
    assert _git(repo, "checkout", "-q", "-b", "side").returncode == 0
    (repo / "f2.txt").write_text("side\n")
    assert _git(repo, "commit", "-qam", "side: one file").returncode == 0
    _git(repo, "checkout", "-q", "master")
    (repo / "f1.txt").write_text("master\n")
    assert _git(repo, "commit", "-qam", "master: one file").returncode == 0
    done = _git(repo, "merge", "--no-ff", "-q", "-m", "merge: side into master", "side")
    assert done.returncode == 0, done.stderr
    assert _git(repo, "log", "-2", "--format=%s").stdout.split("\n")[0] == "merge: side into master"
    assert not (repo / ".git" / "producer-commit.lock").exists(), "post-merge must release the lock"


def test_install_writes_the_mutex_into_every_hook_and_keeps_the_old_one(tmp_path):
    """Case 8: the installer backs up what it replaces."""
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "pre-commit").write_text("#!/bin/sh\n# knowledge_gate — an older body\nexit 0\n")
    assert knowledge_gate.install_mutex_hooks(hooks)
    for name in ("pre-commit", "prepare-commit-msg", "post-commit", "post-merge"):
        text = (hooks / name).read_text(encoding="utf-8")
        assert text.startswith("#!/bin/sh") and "# knowledge_gate" in text and "commit_mutex.py" in text
        assert os.name == "nt" or os.access(hooks / name, os.X_OK)
    assert "check-head" in (hooks / "post-commit").read_text(encoding="utf-8")
    kept = list(tmp_path.rglob("producer-hooks-backup/*/pre-commit"))
    assert kept and "an older body" in kept[0].read_text(encoding="utf-8")


def test_a_hook_of_the_users_own_is_never_replaced(tmp_path):
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "pre-commit").write_text("#!/bin/sh\nnpm test\n")
    assert not knowledge_gate.install_mutex_hooks(hooks)
    assert (hooks / "pre-commit").read_text() == "#!/bin/sh\nnpm test\n"
    assert not (hooks / "post-commit").exists()


def test_a_copy_without_the_tool_still_commits(tmp_path):
    """A copy whose tools/ has no commit_mutex.py must stay usable: the hooks do nothing."""
    repo = _repo(tmp_path)
    (repo / "tools" / "commit_mutex.py").unlink()
    (repo / "f1.txt").write_text("A\n")
    done = _git(repo, "commit", "-am", "ALPHA: no tool in this copy")
    assert done.returncode == 0, done.stderr
    assert _git(repo, "log", "-1", "--format=%s").stdout.strip() == "ALPHA: no tool in this copy"
