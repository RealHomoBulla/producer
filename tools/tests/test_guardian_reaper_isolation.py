"""A Guardian test must not reap the host.

``Guardian.tick`` runs the disk step, and that step prunes ``disk_guard.CACHE_ROOT`` (``~/.cache/producer-suite``), its
stray worktrees and Orca's own workspace: on a real machine these are somebody's copies. ``conftest.py``'s
``_reaper_temp_root`` points them at a temp root for every test.

This file is the guard on that fixture.  It wraps every reaper entry point, calls the real function through
(the reaper still runs, on the temp tree) and fails the test when a call names a path outside the temp root.
``pytest.fail`` is a ``BaseException``, so ``guardian._step``'s ``except Exception`` cannot swallow it.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1]
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import disk_guard  # noqa: E402
import guardian  # noqa: E402

from test_guardian import harness, make_config, workdir  # noqa: E402,F401  (the shared fixture)


# The functions that can prune, delete, kill or back up a tree.  ``tmp_sweep`` and ``machine_clean`` have their
# own reapers; they are listed here so a future Guardian step that calls one is covered without an edit.
REAPERS = (
    (disk_guard, "guard_tick"),
    (disk_guard, "owner_pass"),
    (disk_guard, "make_plan"),
    (disk_guard, "prune"),
    (disk_guard, "backup_and_remove"),
    (disk_guard, "prune_backups"),
    (disk_guard, "stray_worktrees_pass"),
    (disk_guard, "merged_branches_pass"),
    (disk_guard, "orca_worktrees_pass"),
    (disk_guard, "recorded_copies"),
    (disk_guard, "discover"),
    (guardian, "reap_stale_index_lock"),
)


def _path_values(value):
    """Every path a call can act on: the argument itself, or a plan's candidates."""
    if isinstance(value, (str, Path)):
        yield Path(value)
    for candidate in getattr(value, "candidates", ()) or ():
        path = getattr(candidate, "path", None)
        if isinstance(path, (str, Path)):
            yield Path(path)


def _names(value) -> list[Path]:
    return [path for path in _path_values(value) if os.path.isabs(str(path))]


def _inside(path: Path, roots) -> bool:
    real = os.path.realpath(str(path))
    return any(real == str(root) or real.startswith(str(root) + os.sep) for root in roots)


def record(monkeypatch, roots) -> list[tuple[str, list[Path]]]:
    """Wrap every reaper so its path arguments are checked before the real call.

    ``proc=/proc`` is skipped: it is read-only, every pass takes it, and it is not a tree anything is removed from.
    """
    calls: list[tuple[str, list[Path]]] = []
    for module, name in REAPERS:
        original = getattr(module, name)

        def wrapper(*args, _name=name, _module=module, _original=original, **kwargs):
            checked = [*args, *(value for key, value in kwargs.items() if key != "proc")]
            paths = [path for value in checked for path in _names(value)]
            calls.append((f"{_module.__name__}.{_name}", paths))
            outside = [str(path) for path in paths if not _inside(path, roots)]
            if outside:
                pytest.fail(f"{_module.__name__}.{_name} was handed a path outside the temp root: {outside}")
            return _original(*args, **kwargs)

        monkeypatch.setattr(module, name, wrapper)
    return calls


def temp_roots(tmp_path: Path, g) -> tuple[str, ...]:
    """The fixture's own tree and the harness's temp project; nothing else is a legal reaper path."""
    return (str(tmp_path), str(Path(g.runtime).resolve()), str(Path(g.project).resolve()))


def test_no_reaper_call_of_a_tick_names_a_path_outside_the_temp_root(workdir, monkeypatch, tmp_path):  # noqa: F811
    g, fake, _clock = harness(workdir, make_config())
    calls = record(monkeypatch, temp_roots(tmp_path, g))
    spawned: list[list[str]] = []
    closed: list[str] = []
    monkeypatch.setattr(g, "_spawn", lambda argv, tag, now, line="": spawned.append(list(argv)) or True)
    monkeypatch.setattr(g, "_close", lambda handle: closed.append(handle) or True)

    g.tick(now=1000.0)                  # _disk_step: the real disk guard
    g._reap_step([], 1000.0)            # _reap_step: stray worktrees, lanes, merged branches, worker reap
    g._reap_step([], 1_000_000.0)       # every window open again

    names = [name for name, _paths in calls]
    assert "disk_guard.guard_tick" in names, names          # the disk step really ran
    assert "disk_guard.owner_pass" in names, names
    assert "disk_guard.stray_worktrees_pass" in names, names
    assert "disk_guard.orca_worktrees_pass" in names, names
    assert not [name for name, _p in calls if name == "disk_guard.backup_and_remove"], calls  # nothing removable
    # Nothing was closed and no reap was spawned for a real tree: the argv names the test's own temp project.
    assert closed == []
    reap = [argv for argv in spawned if "reap" in argv]
    assert reap and all(str(Path(argv[1]).resolve()).startswith(str(Path(g.project).resolve())) for argv in reap), reap


def test_the_guard_fails_when_a_reaper_is_handed_the_host_cache_root(workdir, monkeypatch, tmp_path):  # noqa: F811
    """Teeth: undo the fixture's redirection for one call and the guard above must go red.

    The wrapper raises before the real function runs, so this proves the check without touching the host tree.
    """
    g, _fake, _clock = harness(workdir, make_config())
    record(monkeypatch, temp_roots(tmp_path, g))
    monkeypatch.setattr(disk_guard, "CACHE_ROOT", Path.home() / ".cache" / "producer-suite")
    with pytest.raises(pytest.fail.Exception):
        g.tick(now=1000.0)
