"""usage.py: parse the Orca meter, probe each route, and never leak a key. Faked subprocess/HTTP."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from subprocess import CompletedProcess

import usage


# ---------------------------------------------------------------- fakes
def completed(stdout: str = "", stderr: str = "", returncode: int = 0) -> CompletedProcess:
    return CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def runner_for(handler):
    """A subprocess.run stand-in: records argv, returns ``handler(argv)``."""
    calls: list[list[str]] = []

    def _run(args, **kwargs):
        calls.append(list(args))
        return handler(list(args))

    _run.calls = calls  # type: ignore[attr-defined]
    return _run


def http_for(handler):
    calls: list[tuple] = []

    def _http(method, url, headers, body, timeout):
        calls.append((method, url, headers, body))
        return handler(method, url, headers, body)

    _http.calls = calls  # type: ignore[attr-defined]
    return _http


ORCA_PAYLOAD = {
    "result": {
        "rateLimits": {
            "claude": {
                "status": "ok",
                "session": {"usedPercent": 12, "resetDescription": "22:50"},
                "weekly": {"usedPercent": 95, "resetDescription": "Mon 15:00"},
            },
            "codex": {
                "status": "ok",
                "session": {"usedPercent": 6, "resetsAt": 1_791_148_003_000},
                "weekly": {"usedPercent": 100, "resetDescription": "Sat 00:24"},
            },
            "gemini": {"status": "unavailable", "error": "OAuth disabled"},
        }
    }
}


def orca_runner(payload: dict = ORCA_PAYLOAD):
    return runner_for(lambda argv: completed(json.dumps(payload)))


# ---------------------------------------------------------------- keys
def test_load_keys_parses_comments_export_and_quotes(tmp_path: Path):
    keys_file = tmp_path / "keys.env"
    keys_file.write_text(
        "# a comment\n"
        "OPENROUTER_API_KEY=\"sk-or-secret\"\n"
        "export OPENCODE_API_KEY='go-secret'\n"
        "NOT_A_KEY=ignored\n",
        encoding="utf-8",
    )
    keys = usage.load_keys(keys_file, environ={})
    assert keys["OPENROUTER_API_KEY"] == "sk-or-secret"
    assert keys["OPENCODE_API_KEY"] == "go-secret"
    # unknown names are parsed too but never used by a probe
    assert keys["NOT_A_KEY"] == "ignored"


def test_load_keys_falls_back_to_the_environment(tmp_path: Path):
    keys_file = tmp_path / "keys.env"
    keys_file.write_text("# empty\n", encoding="utf-8")
    keys = usage.load_keys(keys_file, environ={"OPENCODE_API_KEY": "from-env"})
    assert keys["OPENCODE_API_KEY"] == "from-env"


def test_load_keys_missing_file_is_empty_not_an_error(tmp_path: Path):
    assert usage.load_keys(tmp_path / "nope.env", environ={}) == {}


# ---------------------------------------------------------------- orca meter
def test_parse_orca_limits_reads_both_windows():
    rows = {row["route"]: row for row in usage.parse_orca_limits(ORCA_PAYLOAD)}
    assert rows["claude"]["state"] == "ok"
    assert rows["claude"]["windows"]["5h"]["usedPercent"] == 12
    assert rows["claude"]["windows"]["5h"]["reset"] == "22:50"
    assert rows["claude"]["windows"]["week"]["usedPercent"] == 95
    assert rows["codex"]["windows"]["week"]["usedPercent"] == 100


def test_reset_text_prefers_a_built_local_date_over_orcas_cyrillic_day():
    """`пн 15:00` renders as «?? 15:00» on a non-Cyrillic console; build the day ourselves."""
    now = datetime(2026, 10, 4, 12, 0).astimezone()  # Sunday, local
    today = {"resetsAt": datetime(2026, 10, 4, 22, 50).timestamp() * 1000}
    later = {"resetsAt": datetime(2026, 10, 9, 15, 0).timestamp() * 1000}
    fallback = {"resetDescription": "пн 15:00"}
    assert usage._reset_text(today, now=now) == "22:50"
    assert usage._reset_text(later, now=now) == "Fri 09.10 15:00"
    assert usage._reset_text(fallback, now=now) == "пн 15:00"


def test_parse_orca_limits_missing_provider_is_not_configured():
    rows = {row["route"]: row for row in usage.parse_orca_limits({"result": {"rateLimits": {}}})}
    assert rows["claude"]["state"] == "not-configured"
    assert rows["codex"]["state"] == "not-configured"


def test_orca_limits_absent_cli_is_not_configured(monkeypatch):
    monkeypatch.setattr(usage.shutil, "which", lambda name: None)
    rows = usage.orca_limits(runner=runner_for(lambda argv: completed()), exe=None)
    assert all(row["state"] == "not-configured" for row in rows)


def test_orca_limits_parses_real_payload():
    rows = usage.orca_limits(runner=orca_runner(), exe="orca")
    assert [row["route"] for row in rows] == ["claude", "codex"]
    assert rows[0]["windows"]["5h"]["usedPercent"] == 12


# ---------------------------------------------------------------- two Codex accounts
CODEX_ACCOUNT_ID = "00000000-0000-4000-8000-000000000001"


def codex_week(pct: float) -> dict:
    return {"status": "ok", "weekly": {"usedPercent": pct, "windowMinutes": 10080,
                                       "resetsAt": 1_797_654_515_000, "resetDescription": "Sat 5:28 AM"}}


def two_account_payload(selected: str = "old", old_pct: float = 100, new_pct: float = 40,
                        new_reading: bool = True, old_reading: bool = True) -> dict:
    """The Orca payload with BOTH Codex accounts: the selected one under `rateLimits.codex`, the other inactive."""
    new_selected = selected == "new"
    codex = {
        "accounts": [{"id": CODEX_ACCOUNT_ID, "email": "managed@example.test", "managedHomeRuntime": "host",
                      "providerAccountId": "00000000-0000-4000-8000-000000000002", "createdAt": 1}],
        "activeAccountId": CODEX_ACCOUNT_ID if new_selected else None,
        "activeAccountIdsByRuntime": {"host": CODEX_ACCOUNT_ID if new_selected else None, "wsl": {}},
        "systemDefault": {"hasAuth": True, "authKind": "oauth", "email": "system@example.test"},
    }
    selected_row = dict(codex_week(new_pct if new_selected else old_pct))
    selected_row["usageMetadata"] = {"readingAccount": {"accountId": CODEX_ACCOUNT_ID if new_selected else None,
                                                        "runtime": "host"}}
    inactive = []
    if new_selected:
        if old_reading:
            inactive.append({"accountId": None, "rateLimits": codex_week(old_pct)})
    elif new_reading:
        inactive.append({"accountId": CODEX_ACCOUNT_ID, "rateLimits": codex_week(new_pct)})
    rate_limits = {"claude": {"status": "ok", "weekly": {"usedPercent": 80, "resetDescription": "Mon 1:59 PM"}},
                   "codex": selected_row, "inactiveCodexAccounts": inactive}
    return {"result": {"codex": codex, "rateLimits": rate_limits}}


def codex_rows_of(payload: dict) -> list[dict]:
    return [row for row in usage.parse_orca_limits(payload) if row["route"] == "codex"]


def test_parse_orca_limits_prints_one_codex_row_per_account_without_an_email():
    rows = codex_rows_of(two_account_payload(selected="old", old_pct=100, new_pct=40))
    assert [row["label"] for row in rows] == ["Codex · system default", "Codex · managed"]
    assert [row["account"] for row in rows] == ["system", CODEX_ACCOUNT_ID]
    assert [row["windows"]["week"]["usedPercent"] for row in rows] == [100, 40]
    assert "@" not in json.dumps(rows)                     # an address never reaches a log or a report


def test_the_selected_account_row_comes_first_and_is_flagged():
    old_first = codex_rows_of(two_account_payload(selected="old"))
    assert old_first[0]["selected"] is True and old_first[0]["account"] == "system"
    assert old_first[1]["selected"] is False
    new_first = codex_rows_of(two_account_payload(selected="new"))
    assert new_first[0]["selected"] is True and new_first[0]["account"] == CODEX_ACCOUNT_ID
    assert new_first[0]["windows"]["week"]["usedPercent"] == 40
    assert new_first[1]["windows"]["week"]["usedPercent"] == 100   # the old account is read from the inactive list


def test_a_codex_account_without_a_reading_says_so():
    rows = codex_rows_of(two_account_payload(selected="old", new_reading=False))
    assert [row["account"] for row in rows] == ["system", CODEX_ACCOUNT_ID]
    assert rows[1]["state"] == "unavailable" and rows[1]["windows"] == {}
    assert "no reading" in rows[1]["detail"]
    assert rows[0]["state"] == "ok"


def test_the_screen_shows_a_codex_row_per_account_and_never_an_email():
    rows = usage.parse_orca_limits(two_account_payload(selected="old", old_pct=100, new_pct=40))
    screen = usage.render(rows)
    assert "Codex · system default" in screen and "Codex · managed" in screen
    assert "week 100%" in screen and "week 40%" in screen
    assert "@" not in screen


def test_a_payload_without_accounts_keeps_one_plain_codex_row():
    rows = codex_rows_of(ORCA_PAYLOAD)
    assert len(rows) == 1 and rows[0]["label"] == "Codex"
    assert rows[0]["account"] is None and rows[0]["windows"]["week"]["usedPercent"] == 100


# ---------------------------------------------------------------- OpenCode Go probe
def test_opencode_go_probe_200_is_live():
    http = http_for(lambda method, url, headers, body: (200, '{"ok":true}'))
    row = usage.probe_opencode_go({"OPENCODE_API_KEY": "secret"}, http=http)
    assert row["state"] == "ok"
    assert "secret" not in json.dumps(row)


def test_opencode_go_probe_429_names_the_window():
    body = json.dumps({"metadata": {"limitName": "monthly"}})
    http = http_for(lambda method, url, headers, body_: (429, body))
    row = usage.probe_opencode_go({"OPENCODE_API_KEY": "secret"}, http=http)
    assert row["state"] == "limited"
    assert "monthly" in row["detail"]


def test_opencode_go_probe_missing_key_is_not_configured():
    row = usage.probe_opencode_go({}, http=http_for(lambda *a: (500, "")))
    assert row["state"] == "not-configured"


# ---------------------------------------------------------------- OpenRouter probe
def test_openrouter_probe_reports_remaining_credit():
    body = json.dumps({"data": {"limit": 10.0, "usage": 8.01, "limit_remaining": 1.99}})
    http = http_for(lambda method, url, headers, body_: (200, body))
    row = usage.probe_openrouter({"OPENROUTER_API_KEY": "secret"}, http=http)
    assert row["state"] == "ok"
    assert "1.99" in row["detail"] and "10.00" in row["detail"]


def test_openrouter_probe_missing_key_is_not_configured():
    row = usage.probe_openrouter({}, http=http_for(lambda *a: (200, "{}")))
    assert row["state"] == "not-configured"


# ---------------------------------------------------------------- AGY + free
def test_agy_probe_ok():
    runner = runner_for(lambda argv: completed('{"result":"ok"}'))
    row = usage.probe_agy(runner=runner, exe="agy")
    assert row["state"] == "ok"


def test_agy_probe_missing_cli_is_not_configured(monkeypatch):
    monkeypatch.setattr(usage.shutil, "which", lambda name: None)
    row = usage.probe_agy(runner=runner_for(lambda argv: completed()), exe=None)
    assert row["state"] == "not-configured"


def test_free_probe_reports_live_and_limit():
    def handler(argv):
        model = argv[3]
        if "space-bunny" in model:
            return completed("ok")
        if "mimo" in model:
            return completed("usage limit reached", returncode=1)
        return completed("", returncode=1)

    rows = {row["route"]: row for row in usage.probe_free(runner=runner_for(handler), exe="opencode")}
    assert rows["free:opencode/space-bunny-free"]["state"] == "ok"
    assert rows["free:opencode/mimo-v2.6-flash-free"]["state"] == "limited"


# ---------------------------------------------------------------- collect + render + main
def test_collect_marks_unconfigured_and_never_prints_a_key():
    secret = "sk-super-secret-value"
    http = http_for(lambda method, url, headers, body: (200, '{"data":{"limit_remaining":5.25}}'))
    rows = usage.collect(
        {"OPENCODE_API_KEY": secret, "OPENROUTER_API_KEY": secret},
        runner=orca_runner(), http=http,
        cli={"orca": "orca", "opencode": None, "agy": None},
    )
    states = {row["route"]: row["state"] for row in rows}
    assert states["claude"] == "ok" and states["codex"] == "ok"
    assert states["openrouter"] == "ok"
    text = usage.render(rows)
    assert secret not in text
    assert "not configured" in text  # AGY / free lanes


def test_main_json_is_machine_readable(monkeypatch, capsys):
    rows = [usage._row("claude", "Claude", state="ok", windows={"5h": {"usedPercent": 3, "reset": None}})]
    monkeypatch.setattr(usage, "collect", lambda *a, **k: rows)
    assert usage.main(["--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["routes"][0]["route"] == "claude"


# ---------------------------------------------------------------- presets.toml (sibling product)
def test_presets_toml_parses_and_every_preset_is_a_guardian_config():
    import tomllib

    import guardian

    path = Path(usage.__file__).resolve().parent / "presets.toml"
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    presets = data["preset"]
    assert {p["name"] for p in presets} == {"solo-claude", "claude-max-100", "claude-plus-go", "budget-free"}
    for preset in presets:
        assert preset["who"] and preset["cost"], preset["name"]
        routes = preset["producer_routes"]
        assert routes, f"{preset['name']} has no producer route"
        for row in routes:
            problems: list[str] = []
            assert guardian._parse_route(dict(row), problems) is not None, (preset["name"], problems)
            assert not problems, (preset["name"], problems)
        roster = preset["roster"]
        assert roster, f"{preset['name']} has no roster"
        for seat in roster:
            assert seat["name"] and seat["title_prefix"] and seat["command"], (preset["name"], seat)
            assert int(seat["count"]) >= 1
