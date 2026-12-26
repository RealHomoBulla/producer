"""A make in the measurement line reuses the full du of the make ahead of it.

Before: every ``clean_copy.py make`` held ``measure.lock`` for its own du of every scratch path (~355 paths,
~190 GiB, minutes each), so N makes in line waited N measurements. Now a full du that began after a make joined
the line is as fresh as one it would have started itself, and is reused; what ended since is still counted.
"""
from __future__ import annotations

import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

import scratch_allocator as scratch

from _gitenv import clean_git_env  # noqa: E402

KIB = 1024


def git(repo, *args):
    subprocess.check_output(["git", "-C", str(repo), "-c", "user.email=f@example.test", "-c", "user.name=F", *args],
                            text=True, env=clean_git_env())


def variant(old, new):
    source = Path(scratch.__file__).read_text()
    assert source.count(old) == 1, old
    module = types.ModuleType("scratch_mutant")
    exec(compile(source.replace(old, new), scratch.__file__, "exec"), module.__dict__)
    return module


@pytest.fixture
def layout(tmp_path):
    repo = tmp_path / "main"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "a.txt").write_text("a")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "fixture")
    temp = tmp_path / "system-tmp"
    temp.mkdir()
    return tmp_path, repo, temp


def allocator(module, layout):
    tmp_path, repo, temp = layout
    return module.Allocator(repo, tmp_path / "suite", (temp,), 2**20)


def copy_with(alloc, name, size):
    path = alloc.managed / name
    path.mkdir(parents=True)
    (path / "f").write_bytes(b"x" * size)
    return path


def line(alloc, ahead, request, size):
    """``ahead`` runs while holding the measurement line; ``request`` joins the line meanwhile and reserves."""
    holding, joined, result = threading.Event(), threading.Event(), {}

    def make_ahead():
        with alloc.locked("measure.lock"):
            holding.set()
            joined.wait(5)
            time.sleep(0.3)  # the request is in line (it polls every 0.25 s) before this measure begins
            ahead()

    def in_line():
        holding.wait(5)
        joined.set()
        try:
            with alloc.reserve(request, size):
                result["admitted"] = True
        except scratch.Refused as exc:
            result["refused"] = str(exc)
        except Exception as exc:  # the mutant's own Refused class
            result["refused"] = str(exc)

    threads = [threading.Thread(target=make_ahead), threading.Thread(target=in_line)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    return result


def counting_du(module, monkeypatch):
    calls = []
    real = module._measure_path

    def counted(path, timeout):
        calls.append((time.monotonic(), str(path)))
        return real(path, timeout)

    monkeypatch.setattr(module, "_measure_path", counted)
    return calls


def test_a_make_in_line_reuses_the_full_measure_of_the_make_ahead(layout, monkeypatch):
    """Red on HEAD: the make in line ran its own du of every path after the one ahead had just measured them."""
    alloc = allocator(scratch, layout)
    copy_with(alloc, "old", 4 * KIB)
    calls = counting_du(scratch, monkeypatch)
    ahead_done = []

    def ahead():
        scratch.measure(alloc.paths(), alloc.suite)
        ahead_done.append(len(calls))

    result = line(alloc, ahead, alloc.managed / "new", 4 * KIB)
    assert result == {"admitted": True}
    assert ahead_done and ahead_done[0] >= 1
    assert len(calls) == ahead_done[0], f"the make in line ran {len(calls) - ahead_done[0]} du of its own"


def test_a_measure_older_than_the_line_is_not_reused(layout, monkeypatch):
    """A du that began before this make joined is not an answer: the make measures again."""
    alloc = allocator(scratch, layout)
    copy_with(alloc, "old", 4 * KIB)
    scratch.measure(alloc.paths(), alloc.suite)
    calls = counting_du(scratch, monkeypatch)
    with alloc.reserve(alloc.managed / "new", 4 * KIB):
        pass
    assert len(calls) >= 1
    mutant = variant('if row and row["at"] >= fresh_since:', "if row:")
    old = allocator(mutant, layout)
    mutant.measure(old.paths(), old.suite)
    calls = counting_du(mutant, monkeypatch)
    with old.reserve(old.managed / "newer", 4 * KIB):
        pass
    assert calls == []  # the mutant trusts any record, however old: this test's own teeth


def test_a_copy_that_ended_after_the_reused_measure_began_is_still_charged(layout, monkeypatch):
    """The reused du began before a 600 KiB copy was written and ended; that copy is charged from its ended row."""

    def first_round(module):
        alloc = allocator(module, layout)
        busy = alloc.managed / "busy"
        if not busy.exists():
            busy.mkdir(parents=True)

        def ahead():
            module.measure(alloc.paths(), alloc.suite)  # busy is still empty here
            row = alloc._record(busy, 600 * KIB)
            (busy / f"f-{module.__name__}").write_bytes(b"x" * 600 * KIB)
            alloc._end(row)

        def no_reap():
            raise module.Refused("first round refused")

        monkeypatch.setattr(alloc, "_reap", no_reap)
        return line(alloc, ahead, alloc.managed / f"new-{module.__name__}", 450 * KIB)

    assert first_round(scratch) == {"refused": "first round refused"}
    # Mutant: the ended rows are read from when this make got the line, not from when the reused du began.
    mutant = variant('since, _LINE.joined = min(since, getattr(_LINE, "began", None) or since), None',
                     "_LINE.joined = None")
    for stale in layout[0].joinpath("suite").glob("du-measures.json"):
        stale.unlink()
    for written in (layout[0] / "suite" / scratch.ALLOCATION_ROOT / "busy").iterdir():
        written.unlink()
    assert first_round(mutant) == {"admitted": True}  # the 600 KiB is missed: why ``since`` is the du's start
