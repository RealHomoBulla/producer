r"""reset alarms restore owner counts only after a live usage.py probe (fake clock, no workers)."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

TOOLS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "tools")
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)
import guardian


class PoolResetParsingTest(unittest.TestCase):
    def test_parse_counts_time_and_probe_route(self):
        rows = [{"name": "codex", "reset_at": "2026-12-02T18:17:00Z",
                 "counts": {"luna": 2, "sol": 1}, "usage_route": "codex"}]
        resets = guardian.parse_pool_resets(rows, [])
        self.assertEqual(len(resets), 1)
        self.assertEqual(resets[0].counts, {"luna": 2, "sol": 1})
        self.assertEqual(resets[0].reset_at, 1796235420.0)

    def test_bad_rows_are_reported_not_silently_enabled(self):
        problems = []
        self.assertEqual(guardian.parse_pool_resets([
            {"name": "bad", "reset_at": "tomorrow", "counts": {"sol": 1}},
            {"name": "bad-count", "reset_at": "2026-12-02T18:17:00Z", "counts": {"sol": -1}},
        ], problems), [])
        self.assertEqual(len(problems), 2)

    def test_load_config_reads_pool_reset_policy(self):
        root = tempfile.mkdtemp(prefix="owr10-config-")
        try:
            with open(os.path.join(root, "producer.toml"), "w", encoding="utf-8") as stream:
                stream.write('[[roster]]\nname = "sol"\ntitle_prefix = "Sol"\ncount = 0\n'
                             '[[pool_resets]]\nname = "codex"\nreset_at = "2026-12-02T18:17:00Z"\n'
                             'counts = { sol = 1 }\nusage_route = "codex"\n')
            config = guardian.load_config(root, strict=True)
            self.assertEqual(config.pool_resets[0].counts, {"sol": 1})
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_restore_replaces_only_named_count_lines(self):
        text = '[[roster]]\nname = "sol"\ncount = 0 # held\ncommand = "x"\n\n[[roster]]\nname = "luna"\ncount = 9\n'
        changed = guardian.restore_roster_counts(text, {"sol": 3})
        self.assertIn('count = 3 # held', changed)
        self.assertIn('name = "luna"\ncount = 9', changed)


class PoolResetAlarmTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="owr10-reset-")
        self.project = os.path.join(self.tmp, "project")
        self.runtime = os.path.join(self.tmp, "runtime")
        os.makedirs(self.project)
        os.makedirs(self.runtime)
        self.now = 1_000_000.0
        self.g = guardian.Guardian(
            guardian.GuardianConfig(roster=[guardian.Seat("sol", "Sol", 0, command="true")],
                                    pool_resets=[guardian.PoolReset("codex", self.now, {"sol": 3}, "codex")]),
            runtime=self.runtime, project=self.project, clock=lambda: self.now, orca=lambda *a, **k: {})
        self.real_probe = self.g._probe_reset_pool
        self.g._probe_reset_pool = mock.Mock(return_value="alive")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _config(self):
        path = os.path.join(self.project, "producer.toml")
        with open(path, "w", encoding="utf-8") as stream:
            stream.write('[[roster]]\nname = "sol"\ncount = 0 # parked\ncommand = "true"\n')
        return path

    def _config_two_seats(self):
        path = os.path.join(self.project, "producer.toml")
        with open(path, "w", encoding="utf-8") as stream:
            stream.write('[[roster]]\nname = "sol"\ncount = 0 # parked\ncommand = "true"\n\n'
                         '[[roster]]\nname = "luna"\ncount = 0 # parked\ncommand = "true"\n')
        return path

    def _record(self, policy=None):
        """The stored record of one ``[[pool_resets]]`` ROW — keyed by the row, never by its name alone."""
        policy = policy or self.g.config.pool_resets[0]
        return self.g.state["rosterResets"][guardian.pool_reset_key(policy)]

    def test_probe_runner_requires_matching_usable_usage_row(self):
        good = mock.Mock(return_value=mock.Mock(returncode=0, stdout=json.dumps(
            {"routes": [{"route": "codex", "state": "ok"}]})))
        with mock.patch.object(guardian.subprocess, "run", good):
            self.assertEqual(self.real_probe("codex"), "alive")
        self.assertEqual(good.call_args.args[0][1:], [os.path.join(self.project, "tools", "usage.py"), "--json"])
        bad = mock.Mock(return_value=mock.Mock(returncode=0, stdout=json.dumps(
            {"routes": [{"route": "codex", "state": "limited"}]})))
        with mock.patch.object(guardian.subprocess, "run", bad):
            self.assertEqual(self.real_probe("codex"), "dead")

    def test_no_probe_before_reset_plus_five_minutes(self):
        self.g._roster_reset_step(self.now + 299.9)
        self.g._probe_reset_pool.assert_not_called()
        self.assertEqual(self.g.state["rosterResets"], {})

    def test_live_probe_at_due_time_restores_once_and_writes_one_owner_line(self):
        path = self._config()
        self.g._roster_reset_step(self.now + 300)
        self.g._roster_reset_step(self.now + 360)
        self.g._probe_reset_pool.assert_called_once_with("codex")
        self.assertEqual(self.g.config.roster[0].count, 3)
        with open(path, encoding="utf-8") as stream:
            self.assertIn("count = 3 # parked", stream.read())
        with open(os.path.join(self.runtime, "owner-resets.log"), encoding="utf-8") as stream:
            lines = stream.readlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("codex", lines[0])
        self.assertEqual(self._record()["status"], "restored")

    def test_dead_or_unknown_pool_does_not_restore_and_is_retried(self):
        self._config()
        due = self.now + guardian.RESET_RESTORE_DELAY_SECONDS
        self.g._probe_reset_pool.return_value = "dead"
        self.g._roster_reset_step(due)
        self.g._probe_reset_pool.return_value = "unknown"
        self.g._roster_reset_step(due + guardian.RESET_PROBE_INTERVAL_SECONDS)
        self.assertEqual(self.g._probe_reset_pool.call_count, 2)
        self.assertEqual(self.g.config.roster[0].count, 0)
        self.assertFalse(os.path.exists(os.path.join(self.runtime, "owner-resets.log")))
        self.assertEqual(self._record()["status"], "waiting")
        self.assertEqual(self._record()["probe"], "unknown")

    def test_probe_failure_is_an_incident_not_a_tick_crash(self):
        self._config()
        self.g._probe_reset_pool.side_effect = OSError("probe unavailable")
        self.g._roster_reset_step(self.now + 300)
        self.assertEqual(self.g.config.roster[0].count, 0)
        self.assertEqual(self._record()["status"], "waiting")
        self.assertTrue(self.g.state["incidents"])

    def test_rearmed_row_with_new_reset_at_runs_again(self):
        r"""finding 1: a row re-armed with a later `reset_at` is a new reset and probes again."""
        self._config()
        self.g._roster_reset_step(self.now + 300)
        self.assertEqual(self._record()["status"], "restored")
        second = self.now + 7 * 86400
        self.g.config.pool_resets = [guardian.PoolReset("codex", second, {"sol": 3}, "codex")]
        self.g._roster_reset_step(second + 300)
        self.assertEqual(self.g._probe_reset_pool.call_count, 2)
        self.assertEqual(self._record()["resetAt"], second)
        with open(os.path.join(self.runtime, "owner-resets.log"), encoding="utf-8") as stream:
            self.assertEqual(len(stream.readlines()), 2)

    def test_dead_pool_probe_is_throttled_to_exactly_thirty_minutes(self):
        r"""The old `<= 3 calls in 60 ticks` bound also held at a 1200 s and a 1500 s interval (3 calls) and at
        2400 s (2 calls), so nothing in the file pinned the documented 30 minutes."""
        self._config()
        self.g._probe_reset_pool.return_value = "dead"
        due = self.now + guardian.RESET_RESTORE_DELAY_SECONDS
        for minute in range(60):
            self.g._roster_reset_step(due + 60 * minute)
        self.assertEqual(self.g._probe_reset_pool.call_count, 2)  # due and due + 1800 s, nothing in between
        self.assertEqual(self.g.config.roster[0].count, 0)
        self.g._roster_reset_step(due + 1800 + 1799)  # 1 s short of the interval: still throttled
        self.assertEqual(self.g._probe_reset_pool.call_count, 2)
        self.g._roster_reset_step(due + 1800 + 1800)  # exactly on the interval: the retry runs
        self.assertEqual(self.g._probe_reset_pool.call_count, 3)

    def test_two_rows_sharing_a_name_each_keep_their_own_probe_record(self):
        r"""Keyed by name, each row erased the other's `probeAt`, so 8 one-minute ticks ran 2 probes and wrote 2
        `owner-resets.log` lines per tick — 16 of each — and the 30-minute throttle never held."""
        self._config_two_seats()
        due = self.now + 86400 + guardian.RESET_RESTORE_DELAY_SECONDS
        old = guardian.PoolReset("codex", self.now, {"sol": 3}, "codex")
        new = guardian.PoolReset("codex", self.now + 86400, {"luna": 1}, "codex")
        g = guardian.Guardian(
            guardian.GuardianConfig(roster=[guardian.Seat("sol", "Sol", 0, command="true"),
                                            guardian.Seat("luna", "Luna", 0, command="true")],
                                    pool_resets=[old, new]),
            runtime=self.runtime, project=self.project, clock=lambda: due, orca=lambda *a, **k: {})
        probe = mock.Mock(return_value="alive")
        g._probe_reset_pool = probe
        for tick in range(8):
            g._roster_reset_step(due + 60 * tick)
        self.assertNotEqual(guardian.pool_reset_key(old), guardian.pool_reset_key(new))
        self.assertEqual(probe.call_count, 2)  # one probe per row, ticks 2-8 throttled
        self.assertEqual([seat.count for seat in g.config.roster], [3, 1])
        self.assertEqual(sorted(rec["status"] for rec in g.state["rosterResets"].values()),
                         ["restored", "restored"])
        with open(os.path.join(self.runtime, "owner-resets.log"), encoding="utf-8") as stream:
            lines = stream.readlines()
        self.assertEqual(len(lines), 2)  # a restore logs once, not once per tick
        self.assertTrue(any("sol=3" in line for line in lines))
        self.assertTrue(any("luna=1" in line for line in lines))


class ZeroWorkerCapTest(unittest.TestCase):
    def test_zero_cap_holds_at_one_live_worker(self):
        verdict = guardian.assess_load(guardian.Limits(max_workers=0), None, 1)
        self.assertTrue(verdict.block)
        self.assertFalse(guardian.assess_load(guardian.Limits(max_workers=0), None, 0).block)


if __name__ == "__main__":
    unittest.main()
