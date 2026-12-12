r"""Guardian: a real write into the temp volume, so a per-user tmpfs quota is seen (EDQUOT/ENOSPC)."""
from __future__ import annotations

import errno
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import guardian  # noqa: E402
from guardian import Route, Seat, TempProbe  # noqa: E402
from test_guardian import Clock, _creates, _nudges, harness, make_config  # noqa: E402


@pytest.fixture
def workdir():
    import tempfile
    with tempfile.TemporaryDirectory() as directory:
        yield Path(directory)


class FullStream:
    """A stream that creates its file (a partial write) and then fails with the injected errno."""

    def __init__(self, path: str, code: int) -> None:
        self.path = path
        self.code = code
        Path(path).write_bytes(b"")

    def write(self, _data) -> None:
        raise OSError(self.code, errno.errorcode.get(self.code, "write failed"))

    def flush(self) -> None:
        raise OSError(self.code, errno.errorcode.get(self.code, "write failed"))

    def fileno(self) -> int:
        return -1

    def close(self) -> None:
        pass


# ------------------------------------------------------------------ the probe itself
def test_probe_writes_fsyncs_removes_and_leaves_no_file(workdir):
    probe = guardian.probe_temp_writable(workdir)
    assert probe.ok is True and not probe.full and not probe.error
    assert probe.directory == str(workdir)
    assert list(workdir.iterdir()) == [], "the probe must leave no file behind"


def test_probe_reports_edquot_removes_the_partial_file_and_does_not_raise(workdir):
    probe = guardian.probe_temp_writable(workdir, opener=lambda path, mode: FullStream(path, errno.EDQUOT))
    assert probe.ok is False and probe.full is True
    assert "EDQUOT" in probe.error
    assert list(workdir.iterdir()) == [], "a failed probe must clean up its partial file"


def test_probe_distinguishes_enospc_from_other_oserrors(workdir):
    no_space = guardian.probe_temp_writable(workdir, opener=lambda path, mode: FullStream(path, errno.ENOSPC))
    assert no_space.full is True and "ENOSPC" in no_space.error
    denied = guardian.probe_temp_writable(workdir, opener=lambda path, mode: FullStream(path, errno.EACCES))
    assert denied.ok is False and denied.full is False and "EACCES" in denied.error
    assert list(workdir.iterdir()) == []


# ------------------------------------------------------------------ the verdict and the tick
def test_temp_full_is_busy_and_names_itself_even_without_limits(workdir):
    full = TempProbe(ok=False, full=True, error="EDQUOT: Disk quota exceeded", directory="/tmp")
    config = make_config(roster=[Seat("deepseek", "DS", 2)])  # no [limits] at all
    g, fake, _clock = harness(workdir, config, temp_probe=lambda: full)
    fake.add("Producer", screen="idle composer")
    g.tick(now=100.0)
    row = g._machine_row()
    assert row["busy"] is True and any("temp volume full" in reason for reason in row["reasons"])
    assert row["tempWritable"] is False and "EDQUOT" in row["tempError"]
    nudges = _nudges(fake)
    assert nudges and "temp volume full" in nudges[0], "the idle nudge must name the full temp volume"
    assert "Roster short" not in nudges[0]
    assert _creates(fake) == [], "a full temp volume must not launch a new tab"


def test_temp_full_defers_a_rotation_because_the_old_producer_is_alive(workdir):
    full = TempProbe(ok=False, full=True, error="ENOSPC: No space left on device", directory="/tmp")
    g, fake, _clock = harness(workdir, make_config(), temp_probe=lambda: full)
    handle = g._launch(Route("main", "claude --x"), "rotation", 100.0)
    assert handle is None and _creates(fake) == []
    assert any(row["kind"] == "launch-blocked-temp" for row in g.actions)


def test_temp_full_still_replaces_a_producer_that_is_gone(workdir):
    full = TempProbe(ok=False, full=True, error="EDQUOT: Disk quota exceeded", directory="/tmp")
    for reason in ("death", "start", "limit"):
        g, fake, _clock = harness(workdir, make_config(), temp_probe=lambda: full)
        handle = g._launch(Route("main", "claude --x"), reason, 100.0)
        assert handle and _creates(fake), f"nobody else can free the space ({reason})"


def test_incident_once_per_episode_and_it_clears_by_itself(workdir):
    state = {"probe": TempProbe(ok=False, full=True, error="EDQUOT: Disk quota exceeded", directory="/tmp")}
    config = make_config(roster=[Seat("deepseek", "DS", 2)])
    g, fake, _clock = harness(workdir, config, temp_probe=lambda: state["probe"])
    fake.add("Producer", screen="idle composer")
    g.tick(now=100.0)
    g.tick(now=200.0)
    kinds = [row["kind"] for row in g.state["incidents"]]
    assert kinds.count("temp-unwritable") == 1, "one episode is one incident, not one per tick"
    assert g._machine_row()["busy"] is True

    state["probe"] = TempProbe(ok=True, directory="/tmp")
    g.tick(now=300.0)
    assert g._machine_row()["busy"] is False, "the Guardian clears itself once a write succeeds"
    assert any(row["kind"] == "temp-recovered" for row in g.actions)

    state["probe"] = TempProbe(ok=False, full=True, error="EDQUOT: Disk quota exceeded", directory="/tmp")
    g.tick(now=400.0)
    kinds = [row["kind"] for row in g.state["incidents"]]
    assert kinds.count("temp-unwritable") == 2, "a new episode after recovery is a new incident"


def test_probe_runs_at_most_once_per_tick(workdir):
    calls = []
    probe = TempProbe(ok=True, directory="/tmp")

    def counted():
        calls.append(1)
        return probe

    g, fake, _clock = harness(workdir, make_config(roster=[Seat("deepseek", "DS", 2)]), temp_probe=counted)
    fake.add("Producer", screen="idle composer")
    g.tick(now=100.0)
    assert len(calls) == 1, "one tick = at most one real write into the temp volume"


def test_other_oserror_never_stops_the_tick_or_blocks_launches(workdir):
    denied = TempProbe(ok=False, full=False, error="EACCES: Permission denied", directory="/tmp")
    g, fake, _clock = harness(workdir, make_config(), temp_probe=lambda: denied)
    fake.add("Producer", screen="idle composer")
    g.tick(now=100.0)
    assert g._machine_row()["busy"] is False, "an unclassifiable OSError is reported, never a brake"
    handle = g._launch(Route("main", "claude --x"), "start", 200.0)
    assert handle and _creates(fake), "a non-EDQUOT OSError must not stop the Guardian from launching"
    assert [row["kind"] for row in g.state["incidents"]].count("temp-probe-failed") == 1
