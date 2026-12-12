r"""a dead commit's .git/index.lock is cleared; a fresh one or one with a live git is kept."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import guardian  # noqa: E402

from _gitenv import clean_git_env  # noqa: E402

GIT_ENV = clean_git_env(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")


class StaleIndexLockTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="git-lock-reaper-")
        self.addCleanup(self.temp.cleanup)
        # resolved: the temp dir may sit behind the /home -> /var/home symlink; the symlink spelling is its own test
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True, env=GIT_ENV)
        self.lock = self.repo / ".git" / "index.lock"
        self.procs = []

    def tearDown(self):
        for proc in self.procs:
            proc.stdin.close()
            proc.wait(timeout=10)

    def make_lock(self, age: float, size: int = 0) -> float:
        self.lock.write_bytes(b"x" * size)
        now = time.time()
        os.utime(self.lock, (now - age, now - age))
        return now

    def live_git(self, cwd: Path) -> subprocess.Popen:
        proc = subprocess.Popen(["git", "cat-file", "--batch"], cwd=cwd, env=GIT_ENV, stdin=subprocess.PIPE,
                                stdout=subprocess.DEVNULL)
        self.procs.append(proc)
        for _ in range(100):  # wait until /proc shows the git exe (exec done)
            try:
                if os.path.basename(os.readlink(f"/proc/{proc.pid}/exe")) == "git":
                    return proc
            except OSError:
                pass
            time.sleep(0.02)
        self.fail("git child never showed up in /proc")

    # --- the three required cases -------------------------------------------------------------------------------
    def test_stale_and_no_git_is_removed(self):
        now = self.make_lock(age=300, size=0)
        row = guardian.reap_stale_index_lock(self.repo, now)
        self.assertEqual(row["status"], "reaped")
        self.assertEqual(row["sizeBytes"], 0)
        self.assertGreaterEqual(row["ageSeconds"], 299)
        self.assertFalse(self.lock.exists())

    def test_fresh_lock_is_kept(self):
        now = self.make_lock(age=5)
        row = guardian.reap_stale_index_lock(self.repo, now)
        self.assertEqual(row["status"], "kept")
        self.assertTrue(self.lock.exists())

    def test_stale_but_git_alive_in_repo_is_kept(self):
        now = self.make_lock(age=600)
        self.live_git(self.repo)
        row = guardian.reap_stale_index_lock(self.repo, now)
        self.assertEqual(row["status"], "kept")
        self.assertIn("git alive", row["reason"])
        self.assertTrue(self.lock.exists())

    # --- edges --------------------------------------------------------------------------------------------------
    def test_git_alive_in_a_subdirectory_is_kept(self):
        sub = self.repo / "a" / "b"
        sub.mkdir(parents=True)
        now = self.make_lock(age=600)
        self.live_git(sub)
        self.assertEqual(guardian.reap_stale_index_lock(self.repo, now)["status"], "kept")

    def test_git_elsewhere_does_not_block(self):
        other = self.root / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q", str(other)], check=True, env=GIT_ENV)
        now = self.make_lock(age=600)
        self.live_git(other)
        self.assertEqual(guardian.reap_stale_index_lock(self.repo, now)["status"], "reaped")

    def test_git_dir_env_pointing_into_the_repo_is_kept(self):
        # fake /proc: a git process with another cwd but GIT_DIR=<repo>/.git
        proc = self.root / "proc"
        entry = proc / "4242"
        entry.mkdir(parents=True)
        (entry / "comm").write_text("git\n")
        os.symlink(self.root, entry / "cwd")
        (entry / "environ").write_bytes(f"HOME=/x\0GIT_DIR={self.repo}/.git\0".encode())
        (entry / "cmdline").write_bytes(b"git\0status\0")
        now = self.make_lock(age=600)
        row = guardian.reap_stale_index_lock(self.repo, now, proc_root=proc)
        self.assertEqual(row["status"], "kept")
        self.assertIn("GIT_DIR", row["reason"])

    def test_vanished_git_process_is_not_evidence(self):
        proc = self.root / "proc"
        entry = proc / "4243"
        entry.mkdir(parents=True)
        (entry / "comm").write_text("git\n")  # no cwd link: the process vanished while we looked
        now = self.make_lock(age=600)
        self.assertEqual(guardian.reap_stale_index_lock(self.repo, now, proc_root=proc)["status"], "reaped")

    def test_git_process_with_unreadable_cwd_fails_closed(self):
        proc = self.root / "proc"
        entry = proc / "4245"
        entry.mkdir(parents=True)
        (entry / "comm").write_text("git\n")
        (entry / "cwd").write_text("not a link")  # readlink -> EINVAL: we cannot tell where it works
        now = self.make_lock(age=600)
        row = guardian.reap_stale_index_lock(self.repo, now, proc_root=proc)
        self.assertEqual(row["status"], "kept")
        self.assertTrue(self.lock.exists())

    def test_non_git_process_in_repo_does_not_block(self):
        proc = self.root / "proc"
        entry = proc / "4244"
        entry.mkdir(parents=True)
        (entry / "comm").write_text("python3\n")
        os.symlink(self.repo, entry / "cwd")
        now = self.make_lock(age=600)
        self.assertEqual(guardian.reap_stale_index_lock(self.repo, now, proc_root=proc)["status"], "reaped")

    def test_only_index_lock_is_ever_touched(self):
        git_dir = self.repo / ".git"
        others = [git_dir / "HEAD.lock", git_dir / "config.lock", git_dir / "refs" / "heads" / "master.lock",
                  git_dir / "index.lock.bak", git_dir / "shallow.lock"]
        now = time.time()
        for path in others:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("")
            os.utime(path, (now - 9999, now - 9999))
        self.make_lock(age=600)
        self.assertEqual(guardian.reap_stale_index_lock(self.repo, now)["status"], "reaped")
        self.assertTrue(all(path.exists() for path in others))

    def spawn_git(self, args, cwd: Path) -> subprocess.Popen:
        proc = subprocess.Popen(["git", *args], cwd=cwd, env=GIT_ENV, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
        self.procs.append(proc)
        for _ in range(100):
            try:
                if os.path.basename(os.readlink(f"/proc/{proc.pid}/exe")) == "git":
                    return proc
            except OSError:
                pass
            time.sleep(0.02)
        self.fail("git child never showed up in /proc")

    def test_relative_git_dir_from_outside_the_repo_is_kept(self):
        now = self.make_lock(age=600)
        self.spawn_git(["--git-dir=repo/.git", "cat-file", "--batch"], self.root)  # cwd = the repo's PARENT
        row = guardian.reap_stale_index_lock(self.repo, now)
        self.assertEqual(row["status"], "kept")
        self.assertTrue(self.lock.exists())

    def test_relative_git_dir_as_a_separate_argument_is_kept(self):
        now = self.make_lock(age=600)
        self.spawn_git(["--git-dir", "repo/.git", "cat-file", "--batch"], self.root)
        self.assertEqual(guardian.reap_stale_index_lock(self.repo, now)["status"], "kept")

    def test_relative_git_dir_resolves_against_that_process_cwd_not_ours(self):
        # fake /proc: cwd is the parent; the relative path must be joined to THAT cwd (we run elsewhere)
        proc = self.root / "proc"
        entry = proc / "4250"
        entry.mkdir(parents=True)
        (entry / "comm").write_text("git\n")
        os.symlink(self.root, entry / "cwd")
        (entry / "environ").write_bytes(b"HOME=/x\0")
        (entry / "cmdline").write_bytes(b"git\0--git-dir=repo/.git\0add\0f\0")
        now = self.make_lock(age=600)
        self.assertEqual(guardian.reap_stale_index_lock(self.repo, now, proc_root=proc)["status"], "kept")

    def test_git_dir_spelled_through_a_symlink_is_kept(self):
        alias = self.root / "alias"
        os.symlink(self.repo, alias)  # the same shape as /home -> /var/home
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        now = self.make_lock(age=600)
        self.spawn_git([f"--git-dir={alias}/.git", "cat-file", "--batch"], elsewhere)
        row = guardian.reap_stale_index_lock(self.repo, now)
        self.assertEqual(row["status"], "kept")
        self.assertTrue(self.lock.exists())

    def test_git_dash_c_through_a_symlink_is_kept(self):
        alias = self.root / "alias"
        os.symlink(self.repo, alias)
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        now = self.make_lock(age=600)
        self.spawn_git(["-C", str(alias), "cat-file", "--batch"], elsewhere)
        self.assertEqual(guardian.reap_stale_index_lock(self.repo, now)["status"], "kept")

    def test_git_in_sibling_prefix_path_does_not_block(self):
        old = self.root / "repo-old"
        old.mkdir()
        subprocess.run(["git", "init", "-q", str(old)], check=True, env=GIT_ENV)
        now = self.make_lock(age=600)
        self.spawn_git(["-C", str(old), "cat-file", "--batch"], self.root)
        row = guardian.reap_stale_index_lock(self.repo, now)
        self.assertEqual(row["status"], "reaped")
        self.assertFalse(self.lock.exists())

    def test_git_dir_of_a_sibling_prefix_path_does_not_block(self):
        proc = self.root / "proc"
        entry = proc / "4251"
        entry.mkdir(parents=True)
        (entry / "comm").write_text("git\n")
        os.symlink(self.root, entry / "cwd")
        (entry / "environ").write_bytes(b"HOME=/x\0")
        (entry / "cmdline").write_bytes(f"git\0--git-dir={self.repo}-old/.git\0status\0".encode())
        now = self.make_lock(age=600)
        self.assertEqual(guardian.reap_stale_index_lock(self.repo, now, proc_root=proc)["status"], "reaped")

    def test_a_path_inside_a_commit_message_is_not_a_repo_path(self):
        proc = self.root / "proc"
        entry = proc / "4252"
        entry.mkdir(parents=True)
        (entry / "comm").write_text("git\n")
        os.symlink(self.root, entry / "cwd")
        (entry / "environ").write_bytes(b"HOME=/x\0")
        (entry / "cmdline").write_bytes(f"git\0log\0--grep=see {self.repo} for it\0".encode())
        now = self.make_lock(age=600)
        self.assertEqual(guardian.reap_stale_index_lock(self.repo, now, proc_root=proc)["status"], "reaped")

    def test_no_lock_returns_none(self):
        self.assertIsNone(guardian.reap_stale_index_lock(self.repo, time.time()))

    def test_directory_named_index_lock_is_kept(self):
        self.lock.mkdir()
        os.utime(self.lock, (1, 1))
        self.assertEqual(guardian.reap_stale_index_lock(self.repo, time.time())["status"], "kept")
        self.assertTrue(self.lock.is_dir())


class GuardianStepTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="git-lock-step-")
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name) / "project"
        self.runtime = Path(self.temp.name) / "runtime"
        self.project.mkdir()
        self.runtime.mkdir()
        subprocess.run(["git", "init", "-q", str(self.project)], check=True, env=GIT_ENV)
        self.now = time.time()
        config = guardian.GuardianConfig(routes=[guardian.Route("live", "new-cli")], timezone_name="UTC", bootstrap_prompt="")
        self.g = guardian.Guardian(config, orca=lambda *a, **k: {}, runtime=self.runtime, project=self.project,
                                   clock=lambda: self.now)

    def test_step_logs_one_line_and_one_jsonl_row(self):
        lock = self.project / ".git" / "index.lock"
        lock.write_bytes(b"")
        os.utime(lock, (self.now - 400, self.now - 400))
        self.g._git_index_lock_step(self.now)
        self.assertFalse(lock.exists())
        lines = [x for x in (self.runtime / "guardian.log").read_text().splitlines() if "git-index-lock-reaped" in x]
        self.assertEqual(len(lines), 1)
        self.assertRegex(lines[0], r"age 400s size 0 B")
        rows = [json.loads(x) for x in (self.runtime / "git-lock-reaps.jsonl").read_text().splitlines()]
        self.assertEqual([r["status"] for r in rows], ["reaped"])
        self.assertEqual(rows[0]["sizeBytes"], 0)

    def test_maintenance_step_calls_it(self):
        import inspect
        src = inspect.getsource(guardian.Guardian._maintenance_step)
        self.assertIn("_git_index_lock_step", src)

    def test_kept_fresh_lock_logs_nothing(self):
        lock = self.project / ".git" / "index.lock"
        lock.write_bytes(b"")
        self.g._git_index_lock_step(self.now)
        self.assertTrue(lock.exists())
        self.assertFalse((self.runtime / "git-lock-reaps.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
