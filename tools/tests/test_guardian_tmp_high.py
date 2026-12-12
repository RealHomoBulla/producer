r"""Guardian `tmp-high`: /tmp past 70 % of the lower of its tmpfs size and this user's quota."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import guardian  # noqa: E402
from guardian import TMP_HIGH_PCT, TMP_RECOVER_PCT, TmpUsage, read_tmp_usage  # noqa: E402
from test_guardian import harness, make_config  # noqa: E402

MB = 1024 * 1024


@pytest.fixture
def workdir():
    import tempfile
    with tempfile.TemporaryDirectory() as directory:
        yield Path(directory)


class FakeStat:
    def __init__(self, total_mb: int, used_mb: int) -> None:
        self.f_frsize = MB
        self.f_blocks = total_mb
        self.f_bfree = total_mb - used_mb
        self.f_bavail = self.f_bfree


def quota_text(rows: list[tuple[int, int, int]]) -> str:
    """`quota -u` output shape: (blocks used, quota, limit) in KB, one row per tmpfs, mount not named."""
    lines = ["Disk quotas for user test (uid 1000): ",
             "     Filesystem  blocks   quota   limit   grace   files   quota   limit   grace"]
    for used_kb, quota_kb, limit_kb in rows:
        lines.append(f"          tmpfs {used_kb}  {quota_kb} {limit_kb}            1110       0       0")
    return "\n".join(lines) + "\n"


class Dirs:
    """`du -sk` stand-in over the real temp directory, with a call log so a test can prove it did not run."""

    def __init__(self, sizes: dict[str, int] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.sizes = sizes or {}

    def __call__(self, command: list[str], timeout: float):
        self.calls.append(list(command))
        rows = []
        for index, path in enumerate(command[3:]):
            name = Path(path).name
            rows.append(f"{self.sizes.get(name, 1000 * (index + 1))}\t{path}")
        return 0, "\n".join(rows) + "\n", ""


def usage_probe(directory: Path, *, total_mb: int, used_mb: int, quota_kb: int | None,
                du: Dirs | None = None):
    """A `read_tmp_usage` bound to one stubbed machine; no real /tmp is touched."""
    def probe() -> TmpUsage:
        return read_tmp_usage(
            directory,
            statvfs=lambda path: FakeStat(total_mb, used_mb),
            quota_runner=(lambda command, timeout: (0, quota_text([(used_mb * 1024, quota_kb, quota_kb)]), ""))
            if quota_kb is not None else (lambda command, timeout: (1, "", "no quota")),
            du_runner=du or Dirs(),
        )
    return probe


# ------------------------------------------------------------------ the reading itself
def test_uses_the_lower_of_tmpfs_size_and_quota(workdir):
    # tmpfs 200 MB, quota 100 MB, 80 MB used -> 80 % of the QUOTA, 40 % of the tmpfs
    usage = usage_probe(workdir, total_mb=200, used_mb=80, quota_kb=100 * 1024)()
    assert usage.ok is True and usage.limit == 100 * MB and usage.pct == 80.0
    # tmpfs 100 MB, quota 200 MB, 80 MB used -> 80 % of the TMPFS
    usage = usage_probe(workdir, total_mb=100, used_mb=80, quota_kb=200 * 1024)()
    assert usage.limit == 100 * MB and usage.pct == 80.0


def test_a_missing_quota_falls_back_to_the_tmpfs_size(workdir):
    usage = usage_probe(workdir, total_mb=100, used_mb=30, quota_kb=None)()
    assert usage.ok is True and usage.quota == 0 and usage.limit == 100 * MB and usage.pct == 30.0


def test_the_quota_row_is_matched_by_the_used_size_not_taken_first(workdir):
    # two tmpfs rows; only the second matches what statvfs measured for this directory
    text = quota_text([(10 * 1024, 5 * 1024, 5 * 1024), (80 * 1024, 100 * 1024, 100 * 1024)])
    assert guardian.parse_quota_usage(text, 80 * MB) == 100 * MB
    assert guardian.parse_quota_usage("no rows here", 0) == 0


def test_du_runs_only_when_the_incident_would_fire(workdir):
    (workdir / "stale-clone").mkdir()
    quiet = Dirs()
    usage_probe(workdir, total_mb=100, used_mb=50, quota_kb=100 * 1024, du=quiet)()
    assert quiet.calls == [], "a healthy tick must not pay for du"
    hot = Dirs()
    usage = usage_probe(workdir, total_mb=100, used_mb=75, quota_kb=100 * 1024, du=hot)()
    assert hot.calls, "the incident needs the biggest entries"
    assert usage.top and len(usage.top) <= 5


def test_statvfs_error_is_an_unmeasurable_reading_not_a_crash(workdir):
    def boom(_path):
        raise OSError(2, "No such file or directory")
    usage = read_tmp_usage(workdir, statvfs=boom, quota_runner=None, du_runner=None)
    assert usage.ok is None and usage.error and usage.error.endswith("No such file or directory")


# ------------------------------------------------------------------ the incident
def make_guardian(workdir, probe):
    g, fake, clock = harness(workdir, make_config(), tmp_usage_probe=probe)
    return g, fake, clock


def incidents(g) -> list[dict]:
    return [row for row in g.state["incidents"] if row["kind"] == "tmp-high"]


def test_below_70_percent_no_incident(workdir):
    g, _fake, _clock = make_guardian(workdir, usage_probe(workdir, total_mb=100, used_mb=69, quota_kb=100 * 1024))
    g.tick(now=100.0)
    assert not incidents(g) and not [a for a in g.actions if a["kind"].startswith("incident-tmp")]


def test_incident_fires_at_70_percent_and_names_the_five_biggest_entries(workdir):
    (workdir / "claude-1000").mkdir()
    (workdir / "opencode").mkdir()
    du = Dirs({"claude-1000": 3_600_000, "opencode": 2_100_000})
    g, _fake, _clock = make_guardian(
        workdir, usage_probe(workdir, total_mb=100, used_mb=70, quota_kb=100 * 1024, du=du))
    g.tick(now=100.0)
    rows = incidents(g)
    assert len(rows) == 1, "one incident per episode"
    detail = rows[0]["detail"]
    assert "/tmp at 70.0 %" in detail and "3.4 GB claude-1000" in detail and "2.0 GB opencode" in detail
    logged = [a for a in g.actions if a["kind"] == "incident-tmp-high"]
    assert logged, "also visible in the action log"
    # The stored row is cut at 200 characters and five long entry names push its tail off; the action log has the line whole.
    assert "nothing is deleted" in logged[0]["detail"]


def test_one_incident_per_episode_then_a_recovery_line_below_60(workdir):
    hot = usage_probe(workdir, total_mb=100, used_mb=80, quota_kb=100 * 1024)
    g, _fake, _clock = make_guardian(workdir, hot)
    g.tick(now=100.0)
    g.tick(now=160.0)
    assert len(incidents(g)) == 1, "a still-high /tmp must not spam the incident list"

    g.tmp_usage_probe = usage_probe(workdir, total_mb=100, used_mb=65, quota_kb=100 * 1024)
    g.tick(now=220.0)
    assert not [a for a in g.actions if a["kind"] == "tmp-high-recovered"], \
        "65 % is a hysteresis band: no recovery line above 60 % and no new incident below 70 %"

    g.tmp_usage_probe = usage_probe(workdir, total_mb=100, used_mb=50, quota_kb=100 * 1024)
    g.tick(now=280.0)
    recovered = [a for a in g.actions if a["kind"] == "tmp-high-recovered"]
    assert len(recovered) == 1 and "50.0 %" in recovered[0]["detail"]


def test_a_second_episode_raises_a_second_incident(workdir):
    g, _fake, _clock = make_guardian(workdir, usage_probe(workdir, total_mb=100, used_mb=80, quota_kb=100 * 1024))
    g.tick(now=100.0)
    g.tmp_usage_probe = usage_probe(workdir, total_mb=100, used_mb=50, quota_kb=100 * 1024)
    g.tick(now=160.0)
    g.tmp_usage_probe = usage_probe(workdir, total_mb=100, used_mb=80, quota_kb=100 * 1024)
    g.tick(now=220.0)
    assert len(incidents(g)) == 2


def test_an_unreadable_reading_is_reported_once_an_hour_and_never_crashes(workdir):
    g, _fake, _clock = make_guardian(workdir, lambda: TmpUsage(ok=None, error="boom"))
    g.tick(now=100.0)
    g.tick(now=160.0)
    rows = [row for row in g.state["incidents"] if row["kind"] == "tmp-unmeasured"]
    assert len(rows) == 1 and "boom" in rows[0]["detail"], "reported, rate-limited, no brake"


def test_the_tmp_step_never_deletes_or_moves_anything(workdir):
    keep = workdir / "session-scratch"
    keep.mkdir()
    (keep / "shot.png").write_bytes(b"x" * 10)
    du = Dirs()
    g, _fake, _clock = make_guardian(
        workdir, usage_probe(workdir, total_mb=100, used_mb=95, quota_kb=100 * 1024, du=du))
    g.tick(now=100.0)
    assert (keep / "shot.png").read_bytes() == b"x" * 10
    assert not [token for token in ("rmtree", "unlink", "remove") if token in repr(du.calls)]
    assert all(command[:2] == ["du", "-sk"] for command in du.calls), "only a read-only du ever runs"


def test_thresholds_are_the_ones_the_brief_names():
    assert (TMP_HIGH_PCT, TMP_RECOVER_PCT) == (70.0, 60.0)
