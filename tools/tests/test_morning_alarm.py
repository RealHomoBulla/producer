"""The morning prompt is reported as sent only when the terminal took it; a refusal is retried once."""
import pytest

import claude_night
import morning_alarm
import producer


@pytest.mark.parametrize("answer, sent", [
    (None, False),                                                  # the CLI failed
    ("input accepted", True), ("", True),                           # exit 0 without JSON is a send
    ({"result": {"send": {"accepted": True}}}, True),
    ({"result": {"send": {"accepted": False}}}, False),
    ({"result": {}}, True),
])
def test_only_a_failure_or_a_refusal_counts_as_not_sent(answer, sent):
    assert morning_alarm.sent_ok(answer) is sent


@pytest.mark.parametrize("answers, code, calls_made", [(["ok"], 0, 1), ([None, "ok"], 0, 2), ([None, None], 1, 2)])
def test_one_retry_then_a_visible_failure(monkeypatch, capsys, answers, code, calls_made):
    calls, pauses = [], []
    monkeypatch.setattr(producer, "_rotation_target", lambda: ("term_producer", ""))
    monkeypatch.setattr(producer, "_orca", lambda *argv: calls.append(argv) or answers[len(calls) - 1])
    monkeypatch.setattr(claude_night, "config", lambda: {"morning_prompt": "REPORT"})
    monkeypatch.setattr(morning_alarm.time, "sleep", pauses.append)
    assert morning_alarm.main() == code
    assert len(calls) == calls_made and all("REPORT" in call and "--json" in call for call in calls)
    assert len(pauses) == calls_made - 1
    assert ("sent" if code == 0 else "FAILED") in capsys.readouterr().out
