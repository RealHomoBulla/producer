#!/usr/bin/env python3
"""Mutants of the hand release: each rule taken away in a private copy of tools/ must turn its own test red.

The checkout is never edited. `python3 tools/tests/release_says_locked_mutants.py` -> exit 0 when all are killed."""
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SUITE = "tools/tests/test_release_says_locked.py"
MUTANTS = [  # name, file, old, new, the test that must fail
    ("control: nothing changed", "disk_guard.py", "", "", ""),
    ("release keeps the typed spelling", "clean_copy.py",
     "    path = path.resolve()\n    project = allocator.project\n",
     "    project = allocator.project\n", "test_a_shell_killed_before_its_record"),
    ("the lock is matched by the typed spelling", "disk_guard.py", "allocator.new_path(Path(_real(path)))",
     "allocator.new_path(path)", "test_a_pass_that_names_the_tree_by_the_link"),
    ("any lock is the allocator's", "disk_guard.py", "locks.get(_real(path)) == WORKTREE_LOCK and allocator.permits",
     "_real(path) in locks and allocator.permits", "test_a_lock_made_by_somebody_else_refuses"),
    ("uncommitted work is released", "disk_guard.py", "        if patch or index_patch or work:\n",
     "        if False:\n", "test_uncommitted_work_is_never_released"),
    ("work in the index alone is released", "disk_guard.py", "        if patch or index_patch or work:\n",
     "        if patch or work:\n", "test_uncommitted_work_is_never_released"),
    ("a build link counts as work", "disk_guard.py", "and Path(rel).name in IGNORED_SKIP)]", "and False)]",
     "test_a_link_to_a_shared_build_is_not_work"),
    ("a live process does not hold", "scratch_allocator.py",
     "    if busy_paths([path], proc, strict=True, ignore_argv=ignore_argv):\n", "    if False:\n",
     "test_a_live_process_inside_is_never_released"),
    ("a live owner does not hold", "scratch_allocator.py", 'if record.get("pid") and record["pid"] != release_pid and',
     "if False and", "test_a_live_owner_is_never_released"),
]


def run(row) -> tuple[bool, str]:
    name, file, old, new, test = row
    with tempfile.TemporaryDirectory(prefix="release-says-locked-") as folder:
        tools = Path(folder) / "tools"
        (tools / "tests").mkdir(parents=True)
        for source in [*ROOT.glob("tools/*.py"), *ROOT.glob("tools/*.txt"), *ROOT.glob("tools/tests/_*.py"),
                       ROOT / "tools/tests/conftest.py",
                       *(ROOT / "tools/tests" / f"test_{n}.py" for n in
                         ("release_says_locked", "copy_release_gaps", "scratch_allocator"))]:
            target = Path(folder) / source.relative_to(ROOT)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(source, target)
        if old:
            text = (tools / file).read_text(encoding="utf-8")
            if text.count(old) != 1:
                return False, f"STALE    {name}: its text is there {text.count(old)} times"
            (tools / file).write_text(text.replace(old, new), encoding="utf-8")
        done = subprocess.run([sys.executable, "-m", "pytest", SUITE, "-q", "-p", "no:cacheprovider",
                               *(["-k", test] if test else [])], cwd=folder, capture_output=True, text=True,
                              env={**os.environ, "PYTHONPATH": str(tools)}, timeout=300)
        last = (done.stdout.strip().splitlines() or [done.stderr[-200:]])[-1]
        good = done.returncode == (1 if old else 0) and " error" not in last
        return good, f"{('KILLED' if old else 'GREEN') if good else 'SURVIVED':8} {name}: {last}"


if __name__ == "__main__":
    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(run, MUTANTS))
    print("\n".join(line for _good, line in results))
    print(f"{sum(good for good, _ in results[1:])}/{len(MUTANTS) - 1} killed")
    sys.exit(not all(good for good, _ in results))
