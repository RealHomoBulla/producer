"""The owner's break: `on` holds launches, `off` lifts them, `boot` lifts only a hold older than the boot."""
import os

import launch_hold


def test_on_status_off(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(launch_hold, "HOLD", tmp_path / "rt" / "launch_hold")
    for cmd, word in (("status", "free"), ("on", "held"), ("status", "held"), ("off", "free")):
        assert launch_hold.main(["x", cmd]) == 0
        assert capsys.readouterr().out.strip() == word
    assert launch_hold.main(["x", "nonsense"]) == 2


def test_only_a_hold_older_than_the_boot_is_lifted(tmp_path):
    hold = tmp_path / "launch_hold"
    hold.write_text("x")
    os.utime(hold, (1000, 1000))
    assert not launch_hold.lift_after_boot(hold, 900) and hold.exists()
    assert launch_hold.lift_after_boot(hold, 1100) and not hold.exists()
