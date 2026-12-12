"""Night mode and quota pools: configured commands, burn rate, seat profiles, pacing, report, page, alarm."""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import claude_night
import claude_pace
import load_mode
import morning_alarm
import night_page
import night_report
import pool_burn
import usage_log

NOW = datetime(2030, 1, 7, 12, 0, tzinfo=timezone.utc)
TOML = '''
[limits]
max_load = 85

[[roster]]
name = "a"
count = 1
command = "x"

[[usage.pools]]
name = "p"
command = "echo 42"

[night]
pool = "p"
[night.day]
a = 1
[night.night]
a = 3
'''


@pytest.fixture()
def root(tmp_path):
    (tmp_path / "producer.toml").write_text(TOML, encoding="utf-8")
    return tmp_path


def _log(root, *points):
    path = pool_burn.log_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps({"ts": (NOW - timedelta(hours=h)).isoformat(), "pools": {"p": v}}) + "\n"
                            for h, v in points), encoding="utf-8")


@pytest.mark.parametrize("out, want", [("41", (41.0, "")), ('{"used_pct": 7, "resets_at": "r"}', (7.0, "r")),
                                       ("", None), ("oops", None), ("140", None)])
def test_reading(out, want):
    assert pool_burn.parse_reading(out) == want


def test_tick_runs_the_configured_command(root):
    assert usage_log.tick(root)["pools"] == {"p": 42.0}
    assert pool_burn.latest("p", root) == 42.0


def test_burn_ignores_a_reset(root):
    _log(root, (4, 10), (3, 14), (2, 2), (1, 6))
    row = pool_burn.table(root, NOW)[0]
    assert row["pct_per_hour"] == 4 and row["used_pct"] == 6


def test_load_mode_sets_seats_too(root):
    assert load_mode.main(["load_mode.py", "night"], root) == 0
    assert claude_night.counts(root)["a"] == 3 and claude_night.mode_of(root) == "night"
    assert load_mode.main(["load_mode.py", "day"], root) == 0
    assert claude_night.counts(root)["a"] == 1


def test_pace_steps_down_and_up(root):
    claude_night.apply("night", root, NOW)
    claude_night.write_state(claude_pace.state_path(root), {"start": (NOW - timedelta(days=1)).isoformat(),
                             "start_pct": 0, "end": (NOW + timedelta(days=1)).isoformat(), "reserve": 0})
    assert claude_pace.step(root, 90, NOW) == "down a 3->2"
    assert claude_pace.step(root, 10, NOW) == "up a 2->3"
    assert claude_pace.step(root, 50, NOW) == "on the line"


def test_a_mode_switch_never_raises_a_seat_while_the_pool_is_ahead(root):
    _log(root, (1, 99))
    claude_night.write_state(claude_pace.state_path(root), {"start": (NOW - timedelta(days=1)).isoformat(),
                             "start_pct": 0, "end": (NOW + timedelta(days=1)).isoformat()})
    assert claude_night.apply("night", root, NOW) == {"a": 1}


def test_report_and_page_build_from_empty_and_filled_input():
    text = night_report.build([], [], [{"id": "q", "seat": "a", "state": "pending"}], [], NOW, NOW)
    assert "# Night work" in text and "- waiting: q" in text
    page = night_page.render([{"kind": "done", "title": "T<", "sha": "abc"}])
    assert "T&lt;" in page and "git revert abc" in page


def test_alarm_retries_once_then_fails():
    calls = []
    assert morning_alarm.deliver("h", "t", send=lambda *a: calls.append(a), pause=lambda _s: None)[0] is False
    assert len(calls) == 2


def test_vibe_composer_is_read_only_for_a_seat_that_asks(root):
    from types import SimpleNamespace
    import guardian
    screen = "Mistral Vibe\n── auto approve ──\n>\nctx 10k/200k"
    assert guardian.vibe_composer(screen)
    ready = guardian.Guardian._vibe_ready
    for flag in (False, True):
        fake = SimpleNamespace(config=SimpleNamespace(roster=[guardian.Seat("v", "V", vibe_composer=flag)]))
        assert ready(fake, screen) is flag
