#!/usr/bin/env python3
r"""python3 tests/heavy_gate_test.py

Real processes against a throw-away slot folder (PRODUCER_HEAVY_DIR); fake vitest / tsc / chrome stand-ins that only sleep.
The machine's own slots are never touched. The Node cases SKIP by name when node is not installed."""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "tools"
ENVDIR = TOOLS / "heavy_env"
sys.path.insert(0, str(TOOLS))
import heavy  # noqa: E402
import safe_kill  # noqa: E402
import worker  # noqa: E402

NODE = shutil.which("node")

# what a stand-in does: note when it started, sleep, note when it ended
WORK_PY = ("import os,sys,time\n"
           "log=os.environ['HEAVY_LOG']\n"
           "def note(w): open(log,'a').write(f'{w} {sys.argv[1]} {time.time()}\\n')\n"
           "note('start'); time.sleep(float(sys.argv[2])); note('end')\n")
WORK_JS = ("const fs=require('fs');\n"
           "const note=(w)=>fs.appendFileSync(process.env.HEAVY_LOG, `${w} ${process.env.TAG} ${Date.now()/1000}\\n`);\n"
           "note('start'); setTimeout(()=>note('end'), Number(process.env.SECONDS||1)*1000);\n")


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="heavy-gate-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.slots = self.tmp / "slots"
        self.log = self.tmp / "log"
        self.log.write_text("")
        self.procs = []
        self.addCleanup(self.stop_all)
        self.write("work.py", WORK_PY)
        # a clean environment: no gate and no held slot inherited from the tab that runs this test
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("NODE_OPTIONS", "PYTHONPATH", heavy.HELD_ENV, heavy.OFF_ENV, heavy.DIR_ENV,
                                 "PRODUCER_HEAVY_PRIORITY", "ORCA_TERMINAL_HANDLE", "ORCA_TASK_ID")}
        self.env.update(PRODUCER_HEAVY_DIR=str(self.slots), HEAVY_LOG=str(self.log))
        self.gated = dict(self.env, PYTHONPATH=str(ENVDIR), NODE_OPTIONS=f'--require "{ENVDIR / "heavy_gate.cjs"}"')

    def write(self, rel, text, mode=0o644):
        path = self.tmp / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(mode)
        return path

    def start(self, argv, env=None, stdin=False, **extra):
        proc = subprocess.Popen(argv, cwd=self.tmp, env=dict(env or self.env, **extra), stdout=subprocess.PIPE,
                                stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.procs.append(proc)
        return proc

    def stop_all(self):
        for proc in self.procs:
            if proc.poll() is None:
                try:
                    safe_kill.killpg(proc.pid, signal.SIGKILL, owner=proc)
                except ProcessLookupError:
                    pass
        # leave nothing running: a keeper, a waiter or a command that outlived its parent names this test's folder
        for pid in self.leftovers():
            try:
                safe_kill.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for proc in self.procs:
            proc.communicate()

    def leftovers(self):
        mark = f"{heavy.DIR_ENV}={self.slots}".encode()
        found = []
        for name in os.listdir("/proc") if os.path.isdir("/proc") else []:
            if name.isdigit() and int(name) != os.getpid():
                try:
                    with open(f"/proc/{name}/environ", "rb") as fh:
                        if mark in fh.read().split(b"\0"):
                            found.append(int(name))
                except OSError:
                    pass
        return found

    @staticmethod
    def gone(pid):
        fields = heavy._stat_fields(pid)
        return not fields or fields[0] in ("Z", "X")

    @staticmethod
    def cpu_seconds(pid):
        fields = heavy._stat_fields(pid)
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK") if fields else 0.0

    def kids(self, pid):
        return heavy._children(pid)

    def kid_running(self, pid, word, seconds=15.0):
        r"""The child of ``pid`` whose command line starts with ``word``."""
        found = []

        def look():
            found[:] = [c for c in self.kids(pid) if (heavy._cmdline(c) or [""])[0].endswith(word)]
            return bool(found)

        self.until(look, f"a child of {pid} running {word}", seconds)
        return found[0]

    # each stand-in run is its own owner, so the owner rule never merges two runs of a test
    def run_slot(self, tag, seconds):
        return self.start([sys.executable, str(TOOLS / "heavy.py"), "run", "--", sys.executable,
                           str(self.tmp / "work.py"), tag, str(seconds)], ORCA_TASK_ID=f"task_{tag}")

    def events(self):
        return [line.split() for line in self.log.read_text().splitlines()]

    def started(self, tag):
        return any(e[0] == "start" and e[1] == tag for e in self.events())

    def until(self, condition, what, seconds=15.0):
        end = time.time() + seconds
        while time.time() < end:
            if condition():
                return
            time.sleep(0.05)
        self.fail(f"timed out waiting for {what}: {self.events()} {heavy.status_lines(str(self.slots))}")

    def fill(self, seconds=30):
        procs = [self.run_slot(t, seconds) for t in ("a", "b")]
        self.until(lambda: self.started("a") and self.started("b"), "two holders")
        return procs

    def queued(self):
        return len(heavy.waiting(str(self.slots)))

    def free_one(self, proc):
        safe_kill.killpg(proc.pid, signal.SIGKILL, owner=proc)


class SlotTest(Base):
    def test_never_more_than_two_at_once_and_the_rest_wait_without_an_error(self):
        procs = [self.run_slot(str(i), 0.8) for i in range(5)]
        for proc in procs:
            _out, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, err)
        running = peak = 0
        for word, _tag, _at in sorted(self.events(), key=lambda e: float(e[2])):
            running += 1 if word == "start" else -1
            peak = max(peak, running)
        self.assertEqual(peak, 2, self.events())
        self.assertEqual(len(self.events()), 10, "all five ran to the end")

    def test_a_dead_holder_frees_its_place(self):
        first, _second = self.fill()
        third = self.run_slot("c", 0.1)
        self.until(lambda: self.queued() == 1, "the third in line")
        self.assertFalse(self.started("c"))
        self.free_one(first)                        # wrapper, command and its children: no clean-up code runs
        self.assertEqual(third.wait(timeout=15), 0)
        self.assertTrue(self.started("c"))

    def test_a_killed_wrapper_keeps_its_slot_while_its_command_lives(self):
        first, _second = self.fill()
        (command,) = self.kids(first.pid)
        third = self.run_slot("c", 0.1)
        self.until(lambda: self.queued() == 1, "the third in line")
        safe_kill.kill(first.pid, signal.SIGKILL)   # only the wrapper: its command lives on
        first.wait(timeout=5)
        time.sleep(1.5)
        self.assertFalse(self.gone(command), "fixture: the command is still running")
        self.assertFalse(self.started("c"), "a third run beside two live commands")
        self.assertEqual(len(heavy.holders(str(self.slots))), 2)
        self.assertIn("wrapper gone", "\n".join(heavy.status_lines(str(self.slots))))
        safe_kill.killpg(first.pid, signal.SIGKILL, owner=first)
        self.assertEqual(third.wait(timeout=15), 0)

    def test_a_killed_command_leaves_its_slot_to_what_it_started(self):
        first = self.start([sys.executable, str(TOOLS / "heavy.py"), "run", "--", "bash", "-c", "sleep 40; true"])
        self.until(lambda: self.kids(first.pid) and self.kids(self.kids(first.pid)[0]), "bash and its sleep")
        (shell,) = self.kids(first.pid)
        (grandchild,) = self.kids(shell)
        safe_kill.kill(shell, signal.SIGKILL)       # the command dies by a signal, what it started lives
        self.assertNotEqual(first.wait(timeout=10), 0)
        self.assertEqual(len(heavy.holders(str(self.slots))), 1)
        safe_kill.kill(grandchild, signal.SIGKILL)
        self.until(lambda: not heavy.holders(str(self.slots)), "the slot", 5)

    def test_a_killed_wrapper_of_a_node_command_keeps_the_slot(self):
        if not NODE:
            self.skipTest("SKIP: no node")
        first = self.start([sys.executable, str(TOOLS / "heavy.py"), "run", "--", NODE, "-e",
                            "require('child_process').spawnSync('sleep', ['40'], {stdio: 'ignore'})"])
        self.until(lambda: self.kids(first.pid) and self.kids(self.kids(first.pid)[0]), "node and its sleep")
        safe_kill.kill(first.pid, signal.SIGKILL)
        first.wait(timeout=5)
        time.sleep(0.5)
        self.assertEqual(len(heavy.holders(str(self.slots))), 1)
        safe_kill.killpg(first.pid, signal.SIGKILL, owner=first)
        self.until(lambda: not heavy.holders(str(self.slots)), "the slot", 5)

    def test_a_command_that_ended_frees_its_slot_whatever_it_left_behind(self):
        done = self.start([sys.executable, str(TOOLS / "heavy.py"), "run", "--", "bash", "-c",
                           "sleep 20 >/dev/null 2>&1 &"])
        self.assertEqual(done.wait(timeout=15), 0)
        self.assertEqual(heavy.holders(str(self.slots)), [])


class OwnerSlotTest(Base):
    """One owner holds at most one slot; its second run keeps its place, others pass it."""

    def test_one_owner_holds_one_slot_and_its_second_run_waits_while_another_owner_passes(self):
        holder = self.start([sys.executable, str(TOOLS / "heavy.py"), "run", "--", sys.executable,
                             str(self.tmp / "work.py"), "a", "60"], ORCA_TASK_ID="task_a")
        self.until(lambda: self.started("a"), "the owner's first run")
        second = self.start([sys.executable, str(TOOLS / "heavy.py"), "run", "--", sys.executable,
                             str(self.tmp / "work.py"), "a2", "0.2"], ORCA_TASK_ID="task_a")
        self.until(lambda: self.queued() == 1, "the second run of the same owner in line")
        self.assertFalse(self.started("a2"), "the same owner took a second slot")
        other = self.run_slot("b", 0.8)
        self.until(lambda: self.started("b"), "another owner to pass the waiting run")
        self.assertFalse(self.started("a2"), "the same owner's second run must still wait")
        self.assertEqual(heavy.line_entries(str(self.slots))[0]["owner"], "task:task_a")
        self.free_one(holder)
        self.assertEqual(second.wait(timeout=15), 0)
        self.until(lambda: self.started("a2"), "the second run to keep its place after its owner's slot ended")
        other.wait(timeout=15)

    def owned(self, name, seconds, owner):
        return self.start([sys.executable, str(TOOLS / "heavy.py"), "run", "--", sys.executable,
                           str(self.tmp / "work.py"), name, str(seconds)], ORCA_TASK_ID=owner)

    def test_a_wide_owner_holds_as_many_slots_as_the_file_gives_it_and_no_more(self):
        self.slots.mkdir(parents=True, exist_ok=True)
        (self.slots / heavy.PRIORITY_FILE).write_text(json.dumps({"wide": {"task_gate": 2}}), encoding="utf-8")
        (self.slots / "slots").write_text("3\n", encoding="utf-8")
        first = self.owned("g1", 60, "task_gate")
        self.until(lambda: self.started("g1"), "the first part of the gate")
        self.owned("g2", 60, "task_gate")
        self.until(lambda: self.started("g2"), "the second part beside it")
        third = self.owned("g3", 0.2, "task_gate")
        self.until(lambda: self.queued() == 1, "the third part in line")
        other = self.owned("b", 0.8, "task_b")
        self.until(lambda: self.started("b"), "another owner to pass the third part")
        self.assertFalse(self.started("g3"), "a third slot for an owner of two")
        other.wait(timeout=15)
        self.free_one(first)
        self.assertEqual(third.wait(timeout=15), 0)

    def test_a_broken_wide_entry_leaves_the_rule_of_one(self):
        self.slots.mkdir(parents=True, exist_ok=True)
        for text in ('{"wide": {"task_a": "many"}}', '{"wide": ["task_a"]}', '{"wide": {"": 5}}', "not json"):
            (self.slots / heavy.PRIORITY_FILE).write_text(text, encoding="utf-8")
            self.assertEqual(heavy.owner_limit("task:task_a", str(self.slots)), 1, text)

    def test_a_run_of_the_same_owner_started_inside_a_slot_goes_on_under_its_parent(self):
        inner = [sys.executable, str(TOOLS / "heavy.py"), "run", "--", sys.executable, str(self.tmp / "work.py"),
                 "inner", "0"]
        outer = self.start([sys.executable, str(TOOLS / "heavy.py"), "run", "--", sys.executable, "-c",
                            "import os,subprocess,sys\n"
                            "env=dict(os.environ); env.pop('PRODUCER_HEAVY_HELD', None)\n"
                            f"sys.exit(subprocess.call({inner!r}, env=env))\n"], ORCA_TASK_ID="task_same")
        self.assertEqual(outer.wait(timeout=15), 0, "the same owner's inner run deadlocked")
        self.assertTrue(self.started("inner"))
        self.assertEqual(len(heavy.holders(str(self.slots))), 0)

class ClassifyTest(Base):
    def test_node_rules(self):
        for i in range(6):
            self.write(f"src/today/t{i}.test.ts", "")
        self.write("src/one/a.test.ts", "")
        v = "/x/node_modules/.bin/vitest"
        heavy_ = [["run"], [], ["run", "src/today"], ["run", "today"], ["run", "--reporter", "dot"],
                  ["related", "src/a.ts"], ["run", "--changed"], ["run", "no-such-filter"],
                  ["run"] + [f"src/today/t{i}.test.ts" for i in range(4)]]
        light = [["--version"], ["watch"], ["run", "src/one"], ["run", "src/today/t0.test.ts", "src/today/t1.test.ts:12"],
                 ["run", "--reporter", "dot", "src/one/a.test.ts"], ["list"]]
        for args in heavy_:
            self.assertTrue(heavy.classify_node(v, args, str(self.tmp)), args)
        for args in light:
            self.assertEqual(heavy.classify_node(v, args, str(self.tmp)), "", args)
        self.assertTrue(heavy.classify_node("/x/node_modules/typescript/bin/tsc", ["--noEmit"], "."))
        self.assertEqual(heavy.classify_node("/x/node_modules/.bin/tsc", ["--version"], "."), "")
        self.assertTrue(heavy.classify_node("/x/node_modules/vite/bin/vite.js", ["build", "--outDir", "o"], "."))
        for args in ([], ["preview"], ["--port", "1"], ["build", "--watch"]):
            self.assertEqual(heavy.classify_node("/x/node_modules/.bin/vite", args, "."), "", args)
        self.assertTrue(heavy.classify_node("/x/node_modules/playwright/cli.js", ["test"], "."))
        self.assertEqual(heavy.classify_node("/x/node_modules/npm/bin/npx-cli.js", ["vitest"], "."), "")

    def test_python_rules(self):
        for i in range(5):
            self.write(f"tools/tests/test_{i}.py", "")
        self.write("tests/run_all.py", "")
        cwd = str(self.tmp)
        for argv in (["py", "tests/run_all.py"], ["py", "tests/run_all.py", "--help"], ["py", "-B", "-m", "pytest", "tools/tests", "-q"],
                     ["py", "-m", "pytest"], ["py", "/usr/bin/pytest", "-k", "x"], ["py", "-m", "unittest", "discover"]):
            self.assertTrue(heavy.classify_python(argv, cwd), argv)
        for argv in (["py", "tests/run_all.py", "--list"], ["py", "-m", "pytest", "tools/tests/test_0.py::x", "-q"],
                     ["py", "-m", "pytest", "--collect-only", "tools/tests"], ["py", "tools/worker.py", "load"],
                     ["py", "-c", "pytest"], ["py", "-m", "unittest", "tests.one"]):
            self.assertEqual(heavy.classify_python(argv, cwd), "", argv)

    def test_headless_browser_rules(self):
        self.assertTrue(heavy.headless_browser(["/c/chrome-linux64/chrome", "--headless=new", "x"]))
        self.assertTrue(heavy.headless_browser(["/c/chrome-headless-shell"]))
        self.assertTrue(heavy.headless_browser(["flatpak", "run", "com.google.Chrome", "--headless"]))
        self.assertEqual(heavy.headless_browser(["/usr/bin/firefox"]), "", "a person's window is not gated")
        self.assertEqual(heavy.headless_browser(["/bin/sh", "-c", "chrome --headless"]), "", "never a shell string")
        self.assertEqual(heavy.headless_browser(["chrome", "--headless", "--version"]), "")


class KeeperTest(Base):

    def owner(self, seconds=60, child=False):
        code = "import subprocess,sys,time\n"
        if child:
            code += "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        return self.start([sys.executable, "-c", code + f"time.sleep({seconds})"])

    def acquire(self, pid):
        request = json.dumps({"kind": "node", "script": "/x/node_modules/.bin/tsc", "args": [], "cwd": str(self.tmp)})
        proc = self.start([sys.executable, str(TOOLS / "heavy.py"), "acquire", "--for", str(pid)], stdin=True)
        proc.stdin.write(request)
        proc.stdin.close()
        proc.stdin = None
        return proc

    def keeper_of(self, owner):
        proc = self.acquire(owner.pid)
        line = proc.stdout.readline()
        proc.wait(timeout=10)
        return json.loads(line)

    def assert_idle(self, pid, what):
        before = self.cpu_seconds(pid)
        time.sleep(2.0)
        self.assertFalse(self.gone(pid), f"fixture: {what} is still there")
        self.assertLess(self.cpu_seconds(pid) - before, 0.4, f"{what} is spinning")

    def test_the_keeper_sleeps_and_leaves_when_its_pid_is_gone(self):
        owner = self.owner()
        keeper = self.keeper_of(owner)["keeper"]
        self.assert_idle(keeper, "a keeper beside a live owner")
        safe_kill.kill(owner.pid, signal.SIGKILL)
        owner.wait(timeout=5)
        self.until(lambda: self.gone(keeper), "the keeper to exit", 5)
        self.assertEqual(heavy.holders(str(self.slots)), [])

    def test_the_keeper_holds_while_the_dead_owners_child_lives_and_still_sleeps(self):
        owner = self.owner(child=True)
        self.until(lambda: self.kids(owner.pid), "the child")
        (child,) = self.kids(owner.pid)
        keeper = self.keeper_of(owner)["keeper"]
        time.sleep(1.2)
        safe_kill.kill(owner.pid, signal.SIGKILL)
        owner.wait(timeout=5)
        self.assert_idle(keeper, "a keeper of an orphaned child")
        self.assertEqual(len(heavy.holders(str(self.slots))), 1)
        safe_kill.kill(child, signal.SIGKILL)
        self.until(lambda: self.gone(keeper), "the keeper to exit", 5)
        self.assertEqual(heavy.holders(str(self.slots)), [])

    def test_the_keeper_finds_what_runs_in_the_slot_after_its_parent_chain_broke(self):
        code = ("import os,subprocess,sys,time\n"
                "os.environ['PRODUCER_HEAVY_HELD'] = str(os.getpid())\n"      # what the Node gate does
                "inner = \"import subprocess; print(subprocess.Popen(['sleep','60'], stdout=subprocess.DEVNULL).pid)\"\n"
                "subprocess.run([sys.executable, '-c', inner])\n"       # its parent is gone at once
                "sys.stdout.flush(); time.sleep(60)\n")
        owner = self.start([sys.executable, "-c", code])
        orphan = int(owner.stdout.readline())
        keeper = self.keeper_of(owner)["keeper"]
        safe_kill.kill(owner.pid, signal.SIGKILL)
        owner.wait(timeout=5)
        time.sleep(1.5)
        self.assertFalse(self.gone(orphan), "fixture: the orphan is still there")
        self.assertEqual(len(heavy.holders(str(self.slots))), 1)
        safe_kill.kill(orphan, signal.SIGKILL)
        self.until(lambda: self.gone(keeper), "the keeper to exit", 5)

    def test_the_keeper_leaves_when_its_slot_folder_vanished(self):
        owner = self.owner()
        keeper = self.keeper_of(owner)["keeper"]
        shutil.rmtree(self.slots)
        self.until(lambda: self.gone(keeper), "the keeper to exit", 5)
        self.assertIsNone(owner.poll())

    def test_a_waiter_sleeps_and_leaves_when_its_pid_is_gone(self):
        self.fill()
        owner = self.owner()
        waiter = self.acquire(owner.pid)
        self.until(lambda: self.queued() == 1, "the waiter in line")
        self.assert_idle(waiter.pid, "a waiter")
        safe_kill.kill(owner.pid, signal.SIGKILL)
        owner.wait(timeout=5)
        self.assertEqual(waiter.wait(timeout=5), 0)
        self.assertEqual(self.queued(), 0)

    def test_a_waiter_leaves_when_its_slot_folder_vanished(self):
        self.fill()
        owner = self.owner()
        waiter = self.acquire(owner.pid)
        run = self.run_slot("c", 5)
        self.until(lambda: self.queued() == 2, "two in line")
        shutil.rmtree(self.slots)
        self.assertEqual(waiter.wait(timeout=5), 0, waiter.stderr.read())
        self.assertNotEqual(run.wait(timeout=5), 0, "a run whose line vanished must not start unnoticed")
        self.assertIn("vanished", run.stderr.read())
        self.assertFalse(self.started("c"))
        self.assertFalse(self.slots.exists(), "nothing rebuilt the folder")


class FirstInLineTest(Base):

    def check_first(self, **extra):
        holders = self.fill()
        late = self.run_slot("late", 0.2)
        self.until(lambda: self.queued() == 1, "the ordinary run in line")
        voice = self.start([sys.executable, str(TOOLS / "heavy.py"), "run", "--", sys.executable,
                            str(self.tmp / "work.py"), "voice", "0.2"], **extra)
        self.until(lambda: self.queued() == 2, "both in line")
        self.assertIn("1 first in line", heavy.status_lines(str(self.slots))[0])
        self.free_one(holders[0])
        self.until(lambda: self.started("voice"), "the first-in-line run starts")
        self.assertFalse(self.started("late"), "the ordinary run waited behind the voice run")
        self.free_one(holders[1])
        self.until(lambda: self.started("late"), "the ordinary run still runs after")

    def test_the_env_flag_puts_a_run_first(self):
        self.check_first(PRODUCER_HEAVY_PRIORITY="1")

    def test_a_priority_file_match_puts_a_run_first(self):
        (self.slots / heavy.PRIORITY_FILE).parent.mkdir(parents=True, exist_ok=True)
        (self.slots / heavy.PRIORITY_FILE).write_text(json.dumps({"match": ["term_voice_lane"]}), encoding="utf-8")
        self.check_first(ORCA_TERMINAL_HANDLE="term_voice_lane")

    def test_no_flag_no_file_keeps_first_come_first_served(self):
        holders = self.fill()
        early = self.run_slot("early", 0.2)
        self.until(lambda: self.queued() == 1, "the first run in line")
        later = self.run_slot("later", 0.2)
        self.until(lambda: self.queued() == 2, "both in line")
        self.free_one(holders[0])
        self.until(lambda: self.started("early"), "the earlier run starts first")
        self.assertFalse(self.started("later"))


class OldCopyTest(Base):
    """An older worktree's own tools/worker.py waits on a lock the new line never sees: a Worker tab sends it here."""

    def stub(self, body):
        self.write("old/tools/worker.py", "import sys\n" + body + "\ndef heavy():\n    pass\nprint('STUB', sys.argv[1:])\n")

    def test_an_old_trees_heavy_command_runs_the_main_worker(self):
        self.stub("# one run at a time on machine-heavy.lock")
        for argv in (["old/tools/worker.py", "heavy", "--help"], ["-u", "old/tools/worker.py", "heavy", "--help"]):
            run = self.start([sys.executable, *argv], self.gated)
            out, err = run.communicate(timeout=30)
            self.assertNotIn("STUB", out, err)
            self.assertIn("--detach", out, err)
            self.assertIn("older tree", err)

    def test_other_commands_and_newer_trees_run_their_own(self):
        self.stub("# one run at a time on machine-heavy.lock")
        run = self.start([sys.executable, "old/tools/worker.py", "load"], self.gated)
        self.assertIn("STUB", run.communicate(timeout=30)[0])
        self.stub("# import heavy as slots")
        run = self.start([sys.executable, "old/tools/worker.py", "heavy", "--help"], self.gated)
        self.assertIn("STUB", run.communicate(timeout=30)[0])

    def test_a_dead_waiter_does_not_block_the_line(self):
        first, _second = self.fill()
        dead = self.run_slot("c", 0.1)
        self.until(lambda: self.queued() == 1, "c in line")
        last = self.run_slot("d", 0.1)
        self.until(lambda: self.queued() == 2, "d in line")
        self.free_one(dead)
        self.free_one(first)
        self.assertEqual(last.wait(timeout=15), 0)
        self.assertFalse(self.started("c"))

    def test_a_run_inside_a_run_takes_no_second_slot_even_with_a_scrubbed_environment(self):
        holder = self.run_slot("a", 30)
        self.until(lambda: self.started("a"), "one holder")
        inner = [sys.executable, str(TOOLS / "heavy.py"), "run", "--", sys.executable, str(self.tmp / "work.py"), "in", "0"]
        self.write("outer.py", "import os,subprocess,sys\n"
                               "env=dict(os.environ); env.pop('PRODUCER_HEAVY_HELD', None)\n"
                               f"sys.exit(subprocess.call({inner!r}, env=env))\n")
        outer = self.start([sys.executable, str(TOOLS / "heavy.py"), "run", "--", sys.executable, str(self.tmp / "outer.py")])
        self.assertEqual(outer.wait(timeout=15), 0, "the nested run must not wait for its own parent")
        self.assertIsNone(holder.poll())


class ClassifyTest(Base):
    def test_node_rules(self):
        for i in range(6):
            self.write(f"src/today/t{i}.test.ts", "")
        self.write("src/one/a.test.ts", "")
        v = "/x/node_modules/.bin/vitest"
        heavy_ = [["run"], [], ["run", "src/today"], ["run", "today"], ["run", "--reporter", "dot"],
                  ["related", "src/a.ts"], ["run", "--changed"], ["run", "no-such-filter"],
                  ["run"] + [f"src/today/t{i}.test.ts" for i in range(4)]]
        light = [["--version"], ["watch"], ["run", "src/one"], ["run", "src/today/t0.test.ts", "src/today/t1.test.ts:12"],
                 ["run", "--reporter", "dot", "src/one/a.test.ts"], ["list"]]
        for args in heavy_:
            self.assertTrue(heavy.classify_node(v, args, str(self.tmp)), args)
        for args in light:
            self.assertEqual(heavy.classify_node(v, args, str(self.tmp)), "", args)
        self.assertTrue(heavy.classify_node("/x/node_modules/typescript/bin/tsc", ["--noEmit"], "."))
        self.assertEqual(heavy.classify_node("/x/node_modules/.bin/tsc", ["--version"], "."), "")
        self.assertTrue(heavy.classify_node("/x/node_modules/vite/bin/vite.js", ["build", "--outDir", "o"], "."))
        for args in ([], ["preview"], ["--port", "1"], ["build", "--watch"]):
            self.assertEqual(heavy.classify_node("/x/node_modules/.bin/vite", args, "."), "", args)
        self.assertTrue(heavy.classify_node("/x/node_modules/playwright/cli.js", ["test"], "."))
        self.assertEqual(heavy.classify_node("/x/node_modules/npm/bin/npx-cli.js", ["vitest"], "."), "")

    def test_python_rules(self):
        for i in range(5):
            self.write(f"tools/tests/test_{i}.py", "")
        self.write("tests/run_all.py", "")
        cwd = str(self.tmp)
        for argv in (["py", "tests/run_all.py"], ["py", "tests/run_all.py", "--help"], ["py", "-B", "-m", "pytest", "tools/tests", "-q"],
                     ["py", "-m", "pytest"], ["py", "/usr/bin/pytest", "-k", "x"], ["py", "-m", "unittest", "discover"]):
            self.assertTrue(heavy.classify_python(argv, cwd), argv)
        for argv in (["py", "tests/run_all.py", "--list"], ["py", "-m", "pytest", "tools/tests/test_0.py::x", "-q"],
                     ["py", "-m", "pytest", "--collect-only", "tools/tests"], ["py", "tools/worker.py", "load"],
                     ["py", "-c", "pytest"], ["py", "-m", "unittest", "tests.one"]):
            self.assertEqual(heavy.classify_python(argv, cwd), "", argv)

    def test_headless_browser_rules(self):
        self.assertTrue(heavy.headless_browser(["/c/chrome-linux64/chrome", "--headless=new", "x"]))
        self.assertTrue(heavy.headless_browser(["/c/chrome-headless-shell"]))
        self.assertTrue(heavy.headless_browser(["flatpak", "run", "com.google.Chrome", "--headless"]))
        self.assertEqual(heavy.headless_browser(["/usr/bin/firefox"]), "", "a person's window is not gated")
        self.assertEqual(heavy.headless_browser(["/bin/sh", "-c", "chrome --headless"]), "", "never a shell string")
        self.assertEqual(heavy.headless_browser(["chrome", "--headless", "--version"]), "")


class PythonGateTest(Base):
    """No wrapper typed: PYTHONPATH alone puts the suite and the browser in the line."""

    def test_run_all_waits_for_a_slot_by_itself(self):
        self.write("tests/run_all.py", (self.tmp / "work.py").read_text())
        first, _ = self.fill()
        suite = self.start([sys.executable, "tests/run_all.py", "suite", "0.1"], self.gated)
        self.until(lambda: self.queued() == 1, "run_all in line")
        self.assertFalse(self.started("suite"))
        self.free_one(first)
        self.assertEqual(suite.wait(timeout=15), 0, suite.stderr)
        self.assertTrue(self.started("suite"))

    def test_a_killed_python_gate_frees_its_slot_while_its_child_lives(self):
        self.write("gated.py", "import os,subprocess,sys\n"
                               f"sys.path[:0] = [{str(TOOLS)!r}]\n"
                               "import heavy\n"
                               "heavy.take_for_process('unittest discover')\n"
                               "open(os.environ['HEAVY_LOG'], 'a').write('start gate 0\\n')\n"
                               "subprocess.call(['sleep', '40'])\n")
        gate = self.start([sys.executable, "gated.py"], self.gated)
        self.until(lambda: len(heavy.holders(str(self.slots))) == 1, "the gate's slot")
        child = self.kid_running(gate.pid, "sleep")
        safe_kill.kill(gate.pid, signal.SIGKILL)
        gate.wait(timeout=5)
        self.until(lambda: not heavy.holders(str(self.slots)), "the slot given back by the killed process", 5)
        self.assertFalse(self.gone(child), "fixture: its child still runs, outside the line")

    def test_a_headless_browser_waits_and_an_ordinary_script_does_not(self):
        chrome = self.write("bin/chrome", f"#!{sys.executable}\n" + (self.tmp / "work.py").read_text(), 0o755)
        self.write("walk.py", "import subprocess,sys\n"
                              f"sys.exit(subprocess.call([{str(chrome)!r}, 'browser', '0.1', '--headless']))\n")
        first, _ = self.fill()
        light = self.start([sys.executable, "work.py", "light", "0"], self.gated)
        self.assertEqual(light.wait(timeout=15), 0)
        walk = self.start([sys.executable, "walk.py"], self.gated)
        self.until(lambda: self.queued() == 1, "the browser in line")
        self.assertFalse(self.started("browser"))
        self.free_one(first)
        self.assertEqual(walk.wait(timeout=15), 0)
        self.assertTrue(self.started("browser"))


class SlotCountTest(unittest.TestCase):

    def count(self, text):
        with tempfile.TemporaryDirectory(prefix="heavy-slots-") as tmp:
            Path(tmp, "slots").write_text(text, encoding="utf-8")
            return heavy.slot_count(tmp)

    def test_a_bare_number_is_the_owners_word_with_no_end(self):
        self.assertEqual(self.count("4"), 4)
        self.assertEqual(self.count("1"), 1)

    def test_an_override_with_a_future_end_still_counts(self):
        self.assertEqual(self.count("4 until=2999-01-01T00:00:00Z"), 4)
        self.assertEqual(self.count("3 until=2999-01-01T00:00:00+01:00"), 3)

    def test_an_override_whose_end_passed_is_no_ruling(self):
        self.assertEqual(self.count("4 until=2020-01-01T00:00:00Z"), heavy.SLOTS)

    def test_a_line_it_cannot_read_is_no_ruling(self):
        self.assertEqual(self.count("4 until=someday"), heavy.SLOTS)
        self.assertEqual(self.count('{"slots": 4}'), heavy.SLOTS)
        self.assertEqual(self.count("four"), heavy.SLOTS)


class SlotExpiryTest(Base):
    r"""an end that has passed ends the override's count, never a slot that is still held."""

    def paper(self, text):
        self.slots.mkdir(parents=True, exist_ok=True)
        (self.slots / "slots").write_text(text, encoding="utf-8")

    def test_a_slot_held_past_the_end_keeps_its_place_in_the_line(self):
        holder = self.start([sys.executable, "-c", "import time; time.sleep(120)"])
        other = self.start([sys.executable, "-c", "import time; time.sleep(120)"])
        self.paper("4 until=2999-01-01T00:00:00Z")
        fds = []
        self.addCleanup(lambda: [os.close(fd) for fd in fds])
        for index in range(4):                      # four runs under the owner's override
            fds.append(heavy.acquire(f"run-{index}", directory=str(self.slots),
                                     pid=holder.pid if index == 3 else other.pid,
                                     owner=f"task:slot{index}"))
        self.assertEqual(len(heavy.holders(str(self.slots))), 4, heavy.status_lines(str(self.slots)))
        self.paper("4 until=2020-01-01T00:00:00Z")  # its end passes while those four runs are still alive
        self.assertEqual(heavy.slot_count(str(self.slots)), heavy.SLOTS, "the override is over")
        self.assertEqual([h["slot"] for h in heavy.holders(str(self.slots))], [0, 1, 2, 3],
                         heavy.status_lines(str(self.slots)))
        self.assertTrue(heavy.inside(holder.pid, str(self.slots)),
                        "a gated command inside the hidden slot 3 would queue for a second slot")
        with self.assertRaises(heavy.Busy):         # the count is the number of runs, not the numbers they sat on
            os.close(heavy.acquire("late", directory=str(self.slots), wait=False))


@unittest.skipUnless(NODE, "SKIP: node is not installed")
class NodeGateTest(Base):
    """No wrapper typed: NODE_OPTIONS alone puts vitest, tsc and a browser in the line."""

    def setUp(self):
        super().setUp()
        self.vitest = self.write("node_modules/vitest/vitest.mjs",
                                 "import { createRequire } from 'module';\n"
                                 "const require = createRequire(import.meta.url);\n" + WORK_JS)

    def test_full_vitest_waits_holds_a_slot_and_a_killed_one_frees_it(self):
        first, second = self.fill()
        run = self.start([NODE, str(self.vitest), "run"], self.gated, TAG="vitest", SECONDS="30")
        self.until(lambda: self.queued() == 1, "vitest in line")
        self.assertFalse(self.started("vitest"))
        self.free_one(first)
        self.until(lambda: self.started("vitest"), "vitest started")
        self.assertIn(run.pid, [h.get("pid") for h in heavy.holders(str(self.slots))])
        third = self.run_slot("c", 0.1)
        self.until(lambda: self.queued() == 1, "c behind vitest")
        safe_kill.kill(run.pid, signal.SIGKILL)
        self.assertEqual(third.wait(timeout=15), 0, "the keeper let go when its node process died")

    def test_a_killed_node_keeps_its_slot_while_its_child_lives(self):
        self.vitest.write_text(self.vitest.read_text() +
                               "const { spawn } = require('child_process');\n"
                               "spawn('sleep', ['40'], { stdio: 'ignore' });\n", encoding="utf-8")
        first, _second = self.fill()
        run = self.start([NODE, str(self.vitest), "run"], self.gated, TAG="vitest", SECONDS="40")
        self.until(lambda: self.queued() == 1, "vitest in line")
        self.free_one(first)
        self.until(lambda: self.started("vitest"), "vitest started")
        child = self.kid_running(run.pid, "sleep")
        third = self.run_slot("c", 0.1)
        self.until(lambda: self.queued() == 1, "c behind vitest")
        safe_kill.kill(run.pid, signal.SIGKILL)
        run.wait(timeout=5)
        time.sleep(1.5)
        self.assertFalse(self.gone(child), "fixture: the child is still running")
        self.assertFalse(self.started("c"), "a third run beside a live workload")
        safe_kill.kill(child, signal.SIGKILL)
        self.assertEqual(third.wait(timeout=15), 0)

    def test_a_node_run_that_ended_frees_its_slot_whatever_it_left_behind(self):
        self.vitest.write_text(self.vitest.read_text() +
                               "const { spawn } = require('child_process');\n"
                               "spawn('sleep', ['20'], { stdio: 'ignore', detached: true }).unref();\n",
                               encoding="utf-8")
        run = self.start([NODE, str(self.vitest), "run"], self.gated, TAG="vitest", SECONDS="0.2")
        self.assertEqual(run.wait(timeout=15), 0)
        self.until(lambda: not heavy.holders(str(self.slots)), "the slot given back at a normal end", 5)

    def test_a_light_run_does_not_wait(self):
        self.write("a.test.ts", "")
        self.fill()
        light = self.start([NODE, str(self.vitest), "run", "a.test.ts"], self.gated, TAG="one", SECONDS="0")
        self.assertEqual(light.wait(timeout=15), 0)

    def test_a_node_browser_takes_a_slot_only_while_it_lives(self):
        chrome = self.write("bin/chrome", f"#!{sys.executable}\n" + (self.tmp / "work.py").read_text(), 0o755)
        self.write("walk.mjs", "import { spawn } from 'node:child_process';\n"
                               f"const c = spawn({json.dumps(str(chrome))}, ['browser', '0.3', '--headless']);\n"
                               "c.on('exit', () => setTimeout(() => {}, 30000));\n")
        first, _ = self.fill()
        walk = self.start([NODE, "walk.mjs"], self.gated)
        self.until(lambda: self.queued() == 1, "the node browser in line")
        self.assertFalse(self.started("browser"))
        self.free_one(first)
        self.until(lambda: any(e[:2] == ["end", "browser"] for e in self.events()), "browser done")
        self.until(lambda: len(heavy.holders(str(self.slots))) == 1, "its slot given back while node lives")
        self.assertIsNone(walk.poll())

    def test_a_second_browser_right_after_the_first_is_in_the_line(self):
        r"""A walk that restarts its browser per case must find the slot free before the next one asks."""
        self.slots.mkdir(parents=True, exist_ok=True)
        (self.slots / "slots").write_text("1", encoding="utf-8")     # one slot: a run beside b could not start
        chrome = self.write("bin/chrome", f"#!{sys.executable}\n" + (self.tmp / "work.py").read_text(), 0o755)
        self.write("walk.mjs", "import { spawn } from 'node:child_process';\n"
                               f"const chrome = {json.dumps(str(chrome))};\n"
                               "const a = spawn(chrome, ['a', '0.3', '--headless']);\n"
                               "a.on('exit', () => {\n"
                               "  const b = spawn(chrome, ['b', '8', '--headless']);\n"
                               "  b.on('exit', () => setTimeout(() => {}, 30000));\n"
                               "});\n")
        walk = self.start([NODE, "walk.mjs"], self.gated)
        self.until(lambda: any(e[:2] == ["end", "a"] for e in self.events()), "browser a done")
        self.until(lambda: self.started("b"), "browser b")
        second = self.run_slot("c", 0.1)
        self.until(lambda: self.queued() == 1, "the second run in line behind b")
        time.sleep(1.5)                     # longer than KEEP_SECONDS: a release file drops() writes is seen by now
        holders = heavy.holders(str(self.slots))
        self.assertEqual(len(holders), 1, f"b runs with no slot: {heavy.status_lines(str(self.slots))}")
        self.assertIn(walk.pid, [h.get("pid") for h in holders], "the slot is b's, taken for its Node process")
        self.assertFalse(self.started("c"), "a second heavy run started beside b, which holds the only slot")
        self.assertIsNone(walk.poll())
        self.assertIsNone(second.poll())


class LauncherTest(Base):

    def test_the_tab_line_exports_both_halves_into_the_shell_that_runs_the_seat(self):
        line = worker.heavy_prefix('python3 -c "import os; print(os.environ[\'NODE_OPTIONS\']); print(os.environ[\'PYTHONPATH\'])"',
                                   windows=False)
        env = dict(self.env, NODE_OPTIONS="--max-old-space-size=100", PRODUCER_HEAVY_GATE="off")
        out = subprocess.run(["bash", "-c", line], env=env, capture_output=True, text=True, check=True).stdout.split("\n")
        self.assertIn("heavy_gate.cjs", out[0])
        self.assertIn("--max-old-space-size=100", out[0], "an existing option survives")
        self.assertTrue(out[1].split(os.pathsep)[0].endswith(os.path.join("tools", "heavy_env")), out[1])
        self.assertEqual(worker.heavy_prefix("x", windows=True), "x")
        self.assertEqual(worker.heavy_prefix(line, windows=False), line, "never doubled")

    def test_the_note_names_the_main_trees_tool_by_absolute_path_and_the_restart_rule(self):
        tools_path = (worker.main_root() / "tools").as_posix()
        self.assertTrue(os.path.isabs(tools_path))
        for needle in (f"python3 {tools_path}/worker.py heavy --detach --log", "may be started again", "heavy: exit="):
            self.assertIn(needle, worker.HEAVY_NOTE)
        # the main-tree reading itself, on a fixture: a clean copy has no `.git` and must not need one
        main = self.tmp / "main"
        (main / ".git").mkdir(parents=True)                       # the main tree: `.git` is a folder
        (main / "tools").mkdir()
        (main / "tools" / "worker.py").write_text("", encoding="utf-8")
        self.assertEqual(worker.main_root(main / "tools" / "worker.py"), main.resolve())
        tree = self.tmp / "wt"
        (tree / "tools").mkdir(parents=True)
        (tree / ".git").write_text(f"gitdir: {main}/.git/worktrees/wt\n", encoding="utf-8")
        self.assertEqual(worker.main_root(tree / "tools" / "worker.py"), main.resolve())

    def test_a_run_refused_for_cpu_keeps_its_place_in_line(self):
        """The capacity gate gave the slot back and the run went to the END of the line."""
        seen = []
        real_slot, real_sleep, real_refill = heavy.slot, worker.time.sleep, worker.guardian.REFILL_SECONDS

        class Verdict:
            def __init__(self, busy):
                self.busy = busy

            def text(self):
                return "CPU 99% > 90%"

        answers = [Verdict(True), Verdict(False)]
        rival = []

        def spy(label, **kwargs):
            path, fd = heavy._ticket(str(self.slots), since=kwargs.get("since"))
            seen.append((os.path.basename(path), [os.path.basename(p) for p in heavy.waiting(self.slots, before=path)]))
            os.unlink(path)
            os.close(fd)
            return real_slot(label, **kwargs)

        def newcomer(seconds):
            if seconds == 0.123 and not rival:
                rival.append(heavy._ticket(str(self.slots)))      # another run joins while this one waits for CPU
                return
            real_sleep(min(seconds, 0.05))

        class Guard:
            runtime = self.tmp / "runtime"

            @staticmethod
            def _launch_gate(count, launch=False):
                return answers.pop(0)

        class Bench:
            guardian, own_handle, heavy_dir = Guard, "", str(self.slots)

        (Guard.runtime / "capacity").mkdir(parents=True)
        self.slots.mkdir(exist_ok=True)
        self.addCleanup(setattr, heavy, "slot", real_slot)
        self.addCleanup(setattr, worker.time, "sleep", real_sleep)
        self.addCleanup(setattr, worker.guardian, "REFILL_SECONDS", real_refill)
        before = os.environ.pop(heavy.HELD_ENV, None)
        if before is not None:
            self.addCleanup(os.environ.__setitem__, heavy.HELD_ENV, before)
        heavy.slot, worker.time.sleep, worker.guardian.REFILL_SECONDS = spy, newcomer, 0.123
        self.assertEqual(worker.heavy(Bench, [sys.executable, "-c", "pass"]), 0)
        self.assertEqual(len(rival), 1, "the newcomer stood in line during the pause")
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[1][1], [], "nobody who came later stands ahead of the refused run")
        os.close(rival[0][1])

    def test_launch_puts_the_gate_into_the_tab_and_the_note_names_the_rule(self):
        source = (TOOLS / "worker.py").read_text(encoding="utf-8")
        self.assertIn("nice_prefix(heavy_prefix(compose_command(", source)
        self.assertIn("2 heavy runs", worker.HEAVY_NOTE)
        self.assertIn("HEAVY_NOTE", source.split("def _announce_trailer", 1)[1].split("\ndef ", 1)[0])


if __name__ == "__main__":
    unittest.main()
