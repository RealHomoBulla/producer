"""Permanent Producer limits: offline screens, temporary runtime, and real succession logic."""
import argparse
import contextlib
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import guardian


EXACT_403 = (
    "Please run /login · API Error: 403 Key limit exceeded (total limit). Manage it using\n"
    "https://openrouter.ai/workspaces/default/keys/ada9a51c8bc7fb32ecb07a5d8a800f6ccd5733a3e9b58e2d0dffdb70d3c4354b\n"
    "$10.01 of $10.00 used; does not reset."
)


class LimitDeathTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="guardian-limit-death-")
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name) / "project"
        self.runtime = Path(self.temp.name) / "runtime"
        self.project.mkdir()
        self.runtime.mkdir()
        self.now = datetime(2026, 11, 2, 12, tzinfo=timezone.utc).timestamp()
        self.screen = EXACT_403
        self.calls = []
        self.probes = []
        self.probe_dead = False
        self.routes = [guardian.Route("capped", "old-cli", probe="probe-old", limit_patterns=["usage limit"]),
                       guardian.Route("live", "new-cli", probe="probe-new")]
        self.config = guardian.GuardianConfig(routes=self.routes, timezone_name="UTC", bootstrap_prompt="")
        self.g = guardian.Guardian(self.config, orca=self.orca, runtime=self.runtime, project=self.project,
                                   clock=lambda: self.now, probe_runner=self.probe)
        self.g._keys_env = lambda: {}
        self.g.brief_is_empty = lambda: False  # No kickoff bootstrap in this route-succession fixture.
        self.g.state["binding"] = {"handle": "old", "route": "capped", "startedAt": self.now - 3600,
                                   "bootstrapped": True, "generation": 1}
        self.row = {"handle": "old", "connected": True}

    def orca(self, *args, **kwargs):
        self.calls.append(args)
        if args[:2] == ("terminal", "show"):
            # 323020691 (11-19): _type asks `terminal show` and refuses a pane that is not a live agent.
            return {"result": {"terminal": {"handle": args[args.index("--terminal") + 1], "connected": True,
                                            "writable": True, "agentIdentity": "claude"}}}
        if args[:2] == ("terminal", "read"):
            if args[args.index("--terminal") + 1] == "term_new":
                return {"terminal": {"tail": [self.g._bootstrap_text(self.g.binding)], "draft": ""}}
            return {"result": {"terminal": {"tail": self.screen.splitlines(), "draft": ""}}}
        if args[:2] == ("terminal", "create"):
            return {"result": {"handle": "term_new"}}
        return {}

    def probe(self, command, env, timeout):
        self.probes.append(command)
        return 1 if self.probe_dead and command == "probe-old" else 0

    def detect(self):
        self.g._view_cache.clear()
        return self.g._check_producer_limit(self.row, self.now)

    def test_exact_403_matches_even_with_custom_route_patterns(self):
        self.assertEqual(self.g._limit_text(EXACT_403, self.g._limit_patterns(self.routes[0])), EXACT_403)

    def test_remaining_percent_banner_does_not_sleep_a_live_seat(self):
        live = ("  GPT-6.1-Sol high · /repo · Report task outcome\n"
                "  ⚠ weekly limit: 20% left · resets at 9:02 AM on 8 Nov · /status\n"
                "› Ask Codex to do anything")
        self.assertEqual(self.g._limit_text(live, self.g._all_limit_patterns()), "")
        exhausted = "  ⚠ weekly limit: 0% left · resets at 9:02 AM on 8 Nov"
        self.assertNotEqual(self.g._limit_text(exhausted, self.g._all_limit_patterns()), "",
                            "0% left is a real limit hit and must still be recognised")

    def test_quoted_limit_text_on_a_live_route_is_ignored(self):
        # The Producer's own screen may quote a limit message (HANDOVER, an audit report, a chat answer).
        # The route probe is the truth: alive means the text is quoted content, not this seat's death.
        self.screen = ("# NOW\n403 Key limit exceeded (total limit).\n"
                       "$10.01 of $10.00 used; does not reset.")
        self.assertEqual(self.detect(), "clear")
        self.assertFalse(self.g.state["routes"]["capped"].get("dead"))
        self.assertEqual(self.probes.count("probe-old"), 1)
        self.assertFalse(any(c[:2] == ("terminal", "create") for c in self.calls))
        self.assertEqual(self.g.binding["route"], "capped")

    def test_permanent_route_is_dead_and_never_probed(self):
        self.probe_dead = True
        self.detect()
        status = self.g.state["routes"]["capped"]
        self.assertTrue(status.get("dead"))
        self.assertEqual(status["deadAt"], self.now)
        self.assertNotIn("until", status)
        self.assertFalse(self.g._route_available(self.routes[0], self.now))
        self.assertEqual(self.probes.count("probe-old"), 1,
                         "death is confirmed by exactly one probe, then the dead route is never probed again")

    def test_all_explicit_no_reset_markers(self):
        self.probe_dead = True
        for marker in ("does not reset", '"resets_at": null', "limit_source: openrouter_key_limit"):
            with self.subTest(marker=marker):
                self.g.state["routes"].clear()
                self.g.state["retired"].clear()
                self.g.state["binding"]["route"] = "capped"
                self.g.state["binding"]["handle"] = "old"
                self.screen = "usage limit reached; " + marker
                self.detect()
                self.assertTrue(self.g.state["routes"]["capped"].get("dead"))

    def test_pick_route_skips_dead_route(self):
        self.g.state["routes"]["capped"] = {"dead": True, "deadAt": self.now}
        self.assertEqual(self.g.pick_route("limit", self.now, "capped").name, "live")
        self.assertNotIn("probe-old", self.probes)

    def test_first_tick_launches_successor_and_keeps_dead_tab_open(self):
        self.probe_dead = True
        self.g.state["rotation"] = {"handle": "old", "asks": 3}
        self.assertEqual(self.detect(), "handled")
        self.assertEqual(self.g.binding["route"], "live")
        self.assertEqual(self.g.binding["reason"], "limit")
        self.assertIn("No fresh committed HANDOVER", self.g.binding["note"])
        self.assertIn("old", self.g.state["retired"])
        self.assertEqual(self.g.state["sleeping"], {})
        self.assertEqual(self.g.state["pendingClose"], [])
        self.assertIsNone(self.g.state["rotation"])
        self.g.handover_proof = lambda since: (True, "committed later")
        self.g._process_pending_close([self.row], self.now + 60)
        self.assertFalse(any(c[:2] == ("terminal", "close") or
                             (c[:2] == ("terminal", "send") and "old" in c) for c in self.calls))

    def test_permanent_limit_wins_over_busy_heuristic(self):
        self.probe_dead = True
        self.screen += "\nWorking (3s · esc to interrupt)"
        self.assertTrue(guardian._is_busy(self.screen))
        self.assertEqual(self.detect(), "handled")
        self.assertEqual(self.g.binding["route"], "live")

    def test_real_tick_switches_busy_dead_producer_at_once(self):
        self.probe_dead = True
        self.screen += "\nWorking (3s · esc to interrupt)"
        (self.runtime / "autonomy.json").write_text('{"enabled": true}')
        self.g._inventory = lambda: [self.row]
        self.g._maintenance_step = lambda others, now: None  # Never launch real maintenance subprocesses.
        self.g.tick(now=self.now)
        self.assertEqual(self.g.binding["route"], "live")
        self.assertEqual(self.g.state["retired"].count("old"), 1)
        self.assertFalse(self.g.state["sleeping"])
        self.assertFalse(any(c[:2] == ("terminal", "close") or
                             (c[:2] == ("terminal", "send") and "old" in c) for c in self.calls))

    def test_real_tick_retires_dead_producer_before_dialog_repair(self):
        self.probe_dead = True
        self.screen += "\nConnection lost"
        (self.runtime / "autonomy.json").write_text('{"enabled": true}')
        self.g._inventory = lambda: [self.row]
        self.g._maintenance_step = lambda others, now: None  # Never launch real maintenance subprocesses.
        self.g.tick(now=self.now)
        self.assertEqual(self.g.binding["route"], "live")
        self.assertEqual(self.g.binding["handle"], "term_new")
        self.assertEqual(sum(c[:2] == ("terminal", "create") for c in self.calls), 1)
        self.assertEqual(self.g.state["retired"].count("old"), 1)
        old_send_count = sum(c[:2] == ("terminal", "send") and
                             c[c.index("--terminal") + 1] == "old" for c in self.calls)
        self.assertEqual(old_send_count, 0, f"old_send_count: {old_send_count}")

    def test_fresh_screen_must_confirm_permanent_limit(self):
        self.g._view_cache["old"] = (EXACT_403, "")
        self.screen = "Working (3s · esc to interrupt)"
        self.assertEqual(self.g._check_producer_limit(self.row, self.now), "clear")
        self.assertFalse(self.g.state["routes"]["capped"].get("dead"))

    def test_no_successor_never_sleeps_or_nudges_dead_seat(self):
        self.probe_dead = True
        self.config.routes = self.routes[:1]
        self.assertEqual(self.detect(), "handled")
        self.screen = "idle composer after error scrolled away"
        self.now += self.config.recover_seconds + 1
        self.assertEqual(self.detect(), "handled")
        self.assertFalse(self.g.state["sleeping"])
        self.assertTrue(any(a["kind"] == "incident-no-live-route" for a in self.g.actions))
        self.assertFalse(any(c[:2] in (("terminal", "create"), ("terminal", "send")) for c in self.calls))

    def test_dead_seat_without_successor_is_retired_from_dialog_repairs(self):
        self.probe_dead = True
        self.config.routes = self.routes[:1]
        self.detect()
        self.screen = "Connection lost"
        self.g._view_cache.clear()
        self.g._fix_dialogs([self.row], "old", self.now + 60)
        self.assertIn("old", self.g.state["retired"])
        self.assertFalse(any(c[:2] == ("terminal", "send") for c in self.calls))

    def test_reset_bearing_limit_sleeps_then_wakes(self):
        self.config.routes = self.routes[:1]
        self.screen = "usage limit reached; try again at 7:42 PM"
        reset = datetime(2026, 11, 2, 19, 42, tzinfo=timezone.utc).timestamp()
        self.assertEqual(guardian.parse_reset_time(self.screen, self.now, "UTC"), reset)
        self.detect()
        self.assertFalse(self.g.state["sleeping"], "ordinary limits still need confirmation")
        self.detect()
        status = self.g.state["routes"]["capped"]
        self.assertFalse(status.get("dead"))
        self.assertEqual(status["until"], reset + self.config.wake_delay_seconds)
        self.assertEqual(self.g.state["sleeping"]["old"]["wakeAt"], status["until"])
        self.now = status["until"]
        self.assertEqual(self.detect(), "woke")
        self.assertNotIn("old", self.g.state["sleeping"])
        self.assertTrue(any(c[:2] == ("terminal", "send") for c in self.calls))

    def test_explicit_reset_time_takes_precedence_over_key_marker(self):
        self.config.routes = self.routes[:1]
        self.screen = "usage limit key_limit; try again at 7:42 PM"
        self.detect()
        self.detect()
        self.assertFalse(self.g.state["routes"]["capped"].get("dead"))
        self.assertTrue(self.g.state["sleeping"]["old"]["parsed"])

    def test_dead_route_stays_dead_after_recovery_interval(self):
        self.probe_dead = True
        self.detect()
        self.assertFalse(self.g._route_available(self.routes[0], self.now + 10 * self.config.recover_seconds))
        self.assertEqual(self.probes.count("probe-old"), 1)

    def test_successful_forced_probe_does_not_resurrect_dead_route(self):
        self.probe_dead = True
        self.detect()
        self.probe_dead = False  # the route later answers again; a dead route still stays dead
        self.assertTrue(self.g.probe(self.routes[0], self.now, force=True))
        self.assertFalse(self.g._route_available(self.routes[0], self.now + self.config.recover_seconds + 1))
        self.assertTrue(self.g.state["routes"]["capped"]["dead"])

    def test_dead_route_survives_guardian_restart(self):
        self.probe_dead = True
        self.detect()
        saved = json.loads((self.runtime / guardian.STATE_FILE).read_text())
        self.assertTrue(saved["routes"]["capped"].get("dead"))
        restarted = guardian.Guardian(self.config, runtime=self.runtime, project=self.project, probe_runner=self.probe)
        self.assertFalse(restarted._route_available(self.routes[0], self.now + 86400))
        self.assertEqual(self.probes.count("probe-old"), 1)

    def test_status_and_routes_label_dead_and_skip_probe(self):
        self.probe_dead = True
        self.detect()
        with patch.object(guardian, "runtime_dir", return_value=self.runtime), \
                patch.object(guardian, "load_config", return_value=self.config), \
                patch.object(guardian, "default_probe_runner", side_effect=self.probe), \
                patch.object(guardian.Guardian, "_keys_env", return_value={}):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(guardian.command_status(argparse.Namespace()), 0)
                self.assertEqual(guardian.command_routes(argparse.Namespace(no_probe=False)), 0)
        self.assertIn("route dead: capped", output.getvalue())
        self.assertNotIn("limited since", output.getvalue())
        self.assertEqual(self.probes.count("probe-old"), 1)

    def test_manual_enable_releases_dead_route_in_running_guardian(self):
        self.probe_dead = True
        self.config.routes = self.routes[:1]
        self.detect()
        self.assertTrue(self.g.state["routes"]["capped"].get("dead"))
        (self.project / "producer.toml").write_text(
            '[[producer_routes]]\nname = "capped"\ncommand = "old-cli"\nenabled = false\n')
        with patch.object(guardian.paths, "PROJECT", self.project), \
                patch.object(guardian, "runtime_dir", return_value=self.runtime), \
                patch.object(guardian.time, "time", return_value=self.now + 1), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(guardian.command_route(argparse.Namespace(primary="", disable="", enable="capped")), 0)
        self.probe_dead = False  # the manually enabled route answers again
        self.assertTrue(self.g._route_available(self.routes[0], self.now + 2))
        self.assertFalse(self.g.state["routes"]["capped"].get("dead"))
        self.assertEqual(self.detect(), "handled")
        self.assertEqual(self.g.binding["handle"], "term_new", "repair must launch fresh, not re-read the dead tab")
        self.assertFalse(self.g.state["routes"]["capped"].get("dead"))
        self.g.mark_limited("capped", self.now + 3, None, dead=True)
        self.assertFalse(self.g._route_available(self.routes[0], self.now + 86400))

    def test_live_rotation_without_handover_recovers_and_keeps_the_old_tab(self):
        self.g.state["rotation"] = {"handle": "old", "askedAt": self.now - 3600,
                                    "lastAskAt": self.now - 1800, "asks": self.config.rotate_max_asks}
        self.assertTrue(self.g._rotation_step(self.row, "idle", self.now))
        self.assertEqual(self.g.binding["handle"], "term_new")
        self.assertEqual(self.g.binding["reason"], "rotation-recovery")
        self.assertIn("sole successor of old", self.g.binding["note"])
        self.assertTrue(any(c[:2] == ("terminal", "create") for c in self.calls))
        self.assertFalse(any(c[:2] == ("terminal", "close") for c in self.calls))
        self.assertFalse(any(c[:2] == ("terminal", "send") and "old" in c for c in self.calls))

    def test_rotation_with_a_committed_handover_is_not_a_recovery(self):
        self.g.state["rotation"] = {"handle": "old", "askedAt": self.now - 3600,
                                    "lastAskAt": self.now - 1800, "asks": self.config.rotate_max_asks}
        self.g.handover_proof = lambda since: (True, "HANDOVER committed")
        self.assertTrue(self.g._rotation_step(self.row, "idle", self.now))
        self.assertEqual(self.g.binding["reason"], "rotation")
        self.assertNotIn("sole successor", self.g.binding["note"])

    def test_unreadable_reset_without_marker_keeps_retry_behavior(self):
        self.config.routes = self.routes[:1]
        self.screen = "usage limit reached"
        self.probe_dead = True
        self.detect()
        self.detect()
        self.assertFalse(self.g.state["routes"]["capped"].get("dead"))
        self.assertEqual(self.g.state["sleeping"]["old"]["wakeAt"], self.now + self.config.sleep_retry_seconds)


if __name__ == "__main__":
    unittest.main()
