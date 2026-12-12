from __future__ import annotations

import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import guardian  # noqa: E402
from test_guardian import harness, make_config  # noqa: E402


def fake_proc(root: Path, btime: int, rows: list[tuple[int, int, str]]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "stat").write_text("cpu 1 2 3\nbtime %d\n" % btime, encoding="utf-8")
    for pid, ticks, cmd in rows:
        entry = root / str(pid)
        entry.mkdir()
        fields = ["S", "1", str(pid), str(pid)] + ["0"] * 15 + [str(ticks)]
        (entry / "stat").write_text("%d (x) %s\n" % (pid, " ".join(fields)), encoding="utf-8")
        (entry / "cmdline").write_bytes(cmd.encode() + b"\0")
    return root


def test_rows_only_chromium_headless_with_real_age(tmp_path):
    ticks = 100
    btime = 1_000_000
    root = fake_proc(tmp_path / "proc", btime, [
        (11, ticks * 60, "/x/chrome-headless-shell --headless --user-data-dir=/tmp/a"),
        (12, ticks * 120, "/usr/bin/chromium --headless --dump-dom"),
        (13, ticks * 30, "/usr/bin/firefox --no-remote --headless --remote-debugging-port 9223"),
        (14, ticks * 30, "python3 tests/e2e_smoke.py"),
    ])
    rows = guardian.headless_browser_rows(root=root, now=btime + 600)
    pids = sorted(row["pid"] for row in rows)
    assert pids == [11, 12], pids
    for row in rows:
        assert row["started"] > btime


def test_stale_filter_is_two_hours():
    now = 100_000.0
    rows = [{"pid": 1, "started": now - 3 * 3600, "cmd": "a"},
            {"pid": 2, "started": now - 1 * 3600, "cmd": "b"},
            {"pid": 3, "started": now - 2 * 3600, "cmd": "c"}]
    stale = guardian.stale_headless_browsers(rows, now)
    assert sorted(row["pid"] for row in stale) == [1, 3]


def test_report_is_an_incident_and_never_kills(tmp_path, monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("Guardian не должен убивать процессы")
    monkeypatch.setattr(guardian.os, "kill", boom)
    monkeypatch.setattr(guardian.os, "killpg", boom, raising=False)
    now = 1000.0
    monkeypatch.setattr(guardian, "headless_browser_rows",
                        lambda root="/proc", now=None: [
                            {"pid": 41, "started": now - 3 * 3600, "cmd": "chrome-headless-shell"},
                            {"pid": 42, "started": now - 60, "cmd": "chrome-headless-shell"}])
    g, _fake, _clock = harness(tmp_path, make_config())
    g._report_stale_browsers(now)
    kinds = [row["kind"] for row in g.state["incidents"]]
    assert kinds == ["headless-browsers"], kinds
    detail = g.state["incidents"][0]["detail"]
    assert "41" in detail and "42" not in detail
    assert "only reports" in detail


def test_report_is_rate_limited(tmp_path, monkeypatch):
    now = 1000.0
    calls = []

    def rows(*_a, **_k):
        calls.append(1)
        return [{"pid": 41, "started": now - 3 * 3600, "cmd": "chrome-headless-shell"}]
    monkeypatch.setattr(guardian, "headless_browser_rows", rows)
    g, _fake, _clock = harness(tmp_path, make_config())
    g._report_stale_browsers(now)
    g._report_stale_browsers(now + 60)
    assert len(calls) == 1, calls
    g._report_stale_browsers(now + guardian.BROWSER_SCAN_SECONDS + 1)
    assert len(calls) == 2, calls
    assert [row["kind"] for row in g.state["incidents"]] == ["headless-browsers"] * 2
