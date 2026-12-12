# -*- coding: utf-8 -*-
from __future__ import print_function

import json
import os
import re
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
TOOLS = os.path.join(ROOT, "tools")
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

import guardian  # noqa: E402  (after the sys.path line: the module lives in tools/)

FREE_TIER_SCREEN = (
    "You've used today's free messages. They reset at 1:09 AM · 11/2/2026.\n"
    "Upgrade to OpenCode Go → /connect · Switch model → /models\n"
)
CREDIT_SCREEN = "Error: Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing.\n"
BUSY_SCREEN = "Working… installed 3 packages\nEsc to interrupt\n"


def _seat(name, prefix, count):
    return guardian.Seat(name=name, title_prefix=prefix, count=count, command="true")


class _Exited:
    """A launch process that has already exited (``poll()`` returns its exit code, never None)."""

    def __init__(self, code):
        self.code = code

    def poll(self):
        return self.code


class RosterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="guardian-roster-")
        self.project = os.path.join(self.tmp, "project")
        self.runtime = os.path.join(self.tmp, "runtime")
        os.makedirs(os.path.join(self.project, "work", "agents", "registers"))
        os.makedirs(self.runtime)
        self.calls = []
        self.spawned = []
        self.now = 1_000_000.0

        def fake_orca(*args, **kwargs):
            self.calls.append(args)
            if args[:2] == ("orchestration", "task-list"):
                return {"result": {"tasks": []}}
            if args[:2] == ("orchestration", "task-create"):
                return {"result": {"task": {"id": "task_new"}}}
            return {}

        config = guardian.GuardianConfig(roster=[
            _seat("sol", "Sol", 1),
            _seat("go-deepseek", "GoD", 2),
            _seat("free-deepseek", "OC |", 1),
        ])
        self.g = guardian.Guardian(config, orca=fake_orca, runtime=self.runtime, project=self.project,
                                   clock=lambda: self.now)
        self.g._spawn = self._spawn
        self._old_resolve = guardian.paths.resolve_run
        guardian.paths.resolve_run = lambda *a, **k: "run_test"

    def tearDown(self):
        guardian.paths.resolve_run = self._old_resolve
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _spawn(self, argv, tag, now, **kwargs):
        self.spawned.append((tag, argv))
        self.g.state["maintAt"][tag + "Pid"] = 0
        return True

    def _queue(self, rows):
        path = os.path.join(self.project, guardian.WORKER_QUEUE)
        with open(path, "w", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")

    def _ledger(self, rows):
        path = os.path.join(self.runtime, "worker-launches.jsonl")
        with open(path, "w", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")

    # ---------------------------------------------------------------- counting
    def test_renamed_tab_is_counted_by_the_ledger(self):
        self._ledger([{"ok": True, "route": "go-deepseek", "handle": "term_a", "task": "t1"},
                      {"ok": True, "route": "go-deepseek", "handle": "term_b", "task": "t2"}])
        others = [{"handle": "term_a", "title": "Working… classifier"},
                  {"handle": "term_b", "title": "Working… importer"}]
        status = dict((seat.name, live) for seat, live in self.g._seat_status(others))
        self.assertEqual(status["go-deepseek"], 2)
        self.assertEqual(status["sol"], 0)

    def test_prefix_tab_is_not_double_counted_with_the_ledger(self):
        self._ledger([{"ok": True, "route": "sol", "handle": "term_s", "task": "t"}])
        status = dict((seat.name, live) for seat, live in
                      self.g._seat_status([{"handle": "term_s", "title": "Sol · VIDEO-GLOSS"}]))
        self.assertEqual(status["sol"], 1)

    def test_medium_seat_does_not_fill_high_seat_with_or_without_receipt(self):
        self.g.config.roster.append(_seat("sol-medium", "SolM", 2))
        self._ledger([{"ok": True, "route": "sol-medium", "handle": "term_a", "task": "t1"}])
        others = [{"handle": "term_a", "title": "Sol review"}, {"handle": "term_b", "title": "SolM · fixtures"}]
        status = {seat.name: live for seat, live in self.g._seat_status(others)}
        self.assertEqual((status["sol"], status["sol-medium"]), (0, 2))

    # ---------------------------------------------------------------- dead pools
    def test_free_tier_and_credit_screens_are_limits(self):
        patterns = [re.compile(p, re.I) for p in guardian.GENERIC_LIMIT_PATTERNS]
        self.assertTrue(self.g._limit_text(FREE_TIER_SCREEN, patterns), "free-tier screen must read as a limit")
        self.assertTrue(self.g._limit_text(CREDIT_SCREEN, patterns), "credit-balance screen must read as a limit")
        self.assertFalse(self.g._limit_text(BUSY_SCREEN, patterns), "a working screen is not a limit")

    def test_dead_seat_is_not_short_until_its_reset(self):
        self.g.state["seatSleep"]["free-deepseek"] = {"until": self.now + 600.0, "why": "free messages"}
        status = self.g._seat_status([])
        short = {seat.name for seat, _live in self.g._short_seats(status, self.now)}
        self.assertNotIn("free-deepseek", short, "a pool that showed its limit cannot be refilled")
        self.assertIn("sol", short)
        short = {seat.name for seat, _live in self.g._short_seats(status, self.now + 700.0)}
        self.assertIn("free-deepseek", short, "after the reset the seat is fillable again")
        self.assertNotIn("free-deepseek", self.g.state["seatSleep"])

    # ---------------------------------------------------------------- refill
    def test_short_seat_is_refilled_from_the_queue(self):
        self._queue([{"id": "Q1", "seat": "sol", "title": "PACK audit", "brief": "work/agents/briefs/x.md",
                      "product": "js/pack.js"}])
        self.g._maintenance_step([], self.now)
        create = [c for c in self.calls if c[:2] == ("orchestration", "task-create")]
        self.assertEqual(len(create), 1, "one task per queued line")
        self.assertIn("--run", create[0])
        self.assertIn("run_test", create[0])
        launch = [(tag, argv) for tag, argv in self.spawned if tag == "launch"]
        self.assertEqual(len(launch), 1)
        argv = launch[0][1]
        self.assertIn("launch", argv)
        self.assertIn("task_new", argv)
        self.assertIn("sol", argv)
        self.assertIn("js/pack.js", argv)
        self.assertEqual(self.g.state["queue"]["Q1"]["status"], "launching")

    def test_one_launch_per_line(self):
        self._queue([{"id": "Q1", "seat": "sol", "title": "PACK audit", "brief": "b.md"}])
        self.g._maintenance_step([], self.now)
        self.g._maintenance_step([], self.now + 120.0)
        creates = [c for c in self.calls if c[:2] == ("orchestration", "task-create")]
        self.assertEqual(len(creates), 1, "a line already launching must not be launched twice")

    def test_a_long_title_adopts_the_80_char_task_orca_shows(self):
        title = ("RESULTS-CROSS-FIX: a chapter test that writes SRS while saying it does not, and a probe writes "
                 "nothing")
        self._queue([{"id": "Q1", "seat": "sol", "title": title, "brief": "b.md"}])
        shown = title[:77].rstrip() + "..."
        real_orca = self.g.orca

        def orca_with_that_task(*args, **kwargs):
            if args[:2] == ("orchestration", "task-list"):
                self.calls.append(args)
                return {"result": {"tasks": [{"id": "task_live", "status": "ready", "title": shown}]}}
            return real_orca(*args, **kwargs)

        self.g.orca = orca_with_that_task
        self.g._maintenance_step([], self.now)
        creates = [c for c in self.calls if c[:2] == ("orchestration", "task-create")]
        self.assertEqual(creates, [], "the live task is adopted, not duplicated")
        launch = [argv for tag, argv in self.spawned if tag == "launch"]
        self.assertEqual(len(launch), 1)
        self.assertIn("task_live", launch[0])
        self.assertEqual(self.g.state["queue"]["Q1"]["task"], "task_live")
        self.assertEqual(guardian.task_title_key(title), shown, "both sides are cut by the same rule")

    def _assert_adopted(self, title, shown):
        """Queue `title`, give Orca a live task named `shown`; the line must adopt it, not mint a second task."""
        self._queue([{"id": "Q1", "seat": "sol", "title": title, "brief": "b.md"}])
        real_orca = self.g.orca

        def orca_with_that_task(*args, **kwargs):
            if args[:2] == ("orchestration", "task-list"):
                self.calls.append(args)
                return {"result": {"tasks": [{"id": "task_live", "status": "ready", "title": shown}]}}
            return real_orca(*args, **kwargs)

        self.g.orca = orca_with_that_task
        self.g._maintenance_step([], self.now)
        creates = [c for c in self.calls if c[:2] == ("orchestration", "task-create")]
        self.assertEqual(creates, [], "the live task is adopted, not duplicated")
        launch = [argv for tag, argv in self.spawned if tag == "launch"]
        self.assertEqual(len(launch), 1)
        self.assertIn("task_live", launch[0])
        self.assertEqual(self.g.state["queue"]["Q1"]["task"], "task_live")

    def test_a_space_at_the_cut_is_trimmed_on_both_sides(self):
        title = ("TASK-NAME-ENGINE-R1: fold keeps our due/hidden/Known (10 item / 4 more words "
                 "changed by abc1234de")
        shown = "TASK-NAME-ENGINE-R1: fold keeps our due/hidden/Known (10 item / 4 more words..."  
        self.assertEqual(title[76], " ", "the case under test: the 77th character is a space")
        self.assertEqual(len(shown), 79, "Orca stores 76 characters plus «...», not 77 plus « ...»")
        self.assertNotIn(" ...", shown)
        self.assertEqual(guardian.task_title_key(title), shown)
        self._assert_adopted(title, shown)

    def test_the_adoption_key_counts_utf16_units_like_orca(self):
        title = "CRIT-18 ONE-ICON-SET: Lucide everywhere, only 🔥 stays (decided earlier!!) — ALL of the brief"
        shown = "CRIT-18 ONE-ICON-SET: Lucide everywhere, only 🔥 stays (decided earlier!!) —..."  
        self.assertEqual(guardian.task_title_key(title), shown)
        self._assert_adopted(title, shown)
        # a cut that lands inside a surrogate pair drops the lone half (Orca's TRg), then trims
        self.assertEqual(guardian.task_title_key("A" * 76 + "🔥 tail"), "A" * 76 + "...")

    def test_a_short_title_is_its_own_key(self):
        self.assertEqual(guardian.task_title_key("PACK audit"), "PACK audit")
        self.assertEqual(guardian.task_title_key("  PACK   audit \n"), "PACK audit", "whitespace is normalised")

    def test_launched_line_closes_when_its_tab_is_gone(self):
        self.g.state["queue"]["Q1"] = {"status": "launched", "handle": "term_dead", "task": "task_old"}
        self.g._maintenance_step([], self.now)
        self.assertEqual(self.g.state["queue"]["Q1"]["status"], "closed")

    def test_launching_line_picks_up_its_handle_from_the_ledger(self):
        self.g.state["queue"]["Q1"] = {"status": "launching", "task": "task_new"}
        self._ledger([{"ok": True, "route": "sol", "handle": "term_alive", "task": "task_new"}])
        self.g._maintenance_step([{"handle": "term_alive", "title": "Working…"}], self.now)
        self.assertEqual(self.g.state["queue"]["Q1"]["status"], "launched")
        self.assertEqual(self.g.state["queue"]["Q1"]["handle"], "term_alive")

    def test_stale_launch_without_ledger_goes_back_to_pending(self):
        """A launcher that died before its ledger row must not leave a ghost line for ever."""
        self.g.state["queue"]["Q1"] = {"status": "launching", "task": "task_ghost",
                                       "seat": "sol", "at": guardian._iso(self.now - 3600)}
        self._ledger([])
        self.g._reconcile_queue([], self.now)
        row = self.g.state["queue"]["Q1"]
        self.assertEqual(row["status"], "pending", "stale launch must be retried, not kept as a ghost")
        self.assertEqual(row["attempts"], 1)
        self.assertIn("stale", row["lastFailure"])

    def test_fresh_launch_is_not_declared_stale(self):
        self.g.state["queue"]["Q1"] = {"status": "launching", "task": "task_fresh",
                                       "seat": "sol", "at": guardian._iso(self.now - 60)}
        self._ledger([])
        self.g._reconcile_queue([], self.now)
        self.assertEqual(self.g.state["queue"]["Q1"]["status"], "launching")

    def test_stale_launch_stays_failed_after_the_silent_budget(self):
        self.g.state["queue"]["Q1"] = {"status": "launching", "task": "task_ghost", "seat": "sol",
                                       "at": guardian._iso(self.now - 3600),
                                       "attempts": guardian.QUEUE_STALE_TRIES - 1}
        self._ledger([])
        self.g._reconcile_queue([], self.now)
        self.assertEqual(self.g.state["queue"]["Q1"]["status"], "failed")

    def test_a_gate_refusal_never_marks_the_line_launching(self):
        self._queue([{"id": "Q1", "seat": "sol", "title": "PACK audit", "brief": "b.md"}])
        hot = {"cpu": 88.0}
        self.g.config.limits = guardian.Limits(max_load=65.0)
        self.g.machine = lambda: guardian.Machine(free_ram_gb=20.0, cpu_percent=hot["cpu"])
        self.g._maintenance_step([], self.now)
        rec = self.g.state["queue"].get("Q1") or {}
        self.assertNotEqual(rec.get("status"), "launching", "a refused launch must not be marked launching")
        self.assertEqual(rec.get("status", "pending"), "pending")
        self.assertEqual(rec.get("attempts", 0), 0, "a gate refusal is not an attempt")
        self.assertEqual([argv for tag, argv in self.spawned if tag == "launch"], [],
                         "nothing is spawned while the gate refuses")
        self.assertTrue(any(row["detail"].startswith("refused: cpu 88 %") for row in self.g.actions),
                        "one «refused: cpu X %» line must be logged: " + repr(self.g.actions))

    def test_a_cpu_light_seat_launches_past_the_cpu_brake_only(self):
        self._queue([{"id": "Q1", "seat": "sol", "title": "PACK audit", "brief": "b.md"},
                     {"id": "Q2", "seat": "free-deepseek", "title": "Luna read", "brief": "c.md"}])
        self.g.config.limits = guardian.Limits(max_load=65.0, cpu_light_seats=("free-deepseek",))
        self.g.machine = lambda: guardian.Machine(free_ram_gb=20.0, cpu_percent=88.0)
        self.g._maintenance_step([], self.now)
        launches = [argv for tag, argv in self.spawned if tag == "launch"]
        self.assertEqual(len(launches), 1, "only the light seat launches: " + repr(launches))
        self.assertIn("free-deepseek", launches[0])
        self.assertEqual(self.g.state["queue"]["Q2"]["status"], "launching")
        self.assertNotEqual((self.g.state["queue"].get("Q1") or {}).get("status"), "launching")

    def test_a_cpu_light_seat_still_obeys_the_ram_brake(self):
        self._queue([{"id": "Q2", "seat": "free-deepseek", "title": "Luna read", "brief": "c.md"}])
        self.g.config.limits = guardian.Limits(max_load=65.0, min_free_ram_gb=6.0, cpu_light_seats=("free-deepseek",))
        self.g.machine = lambda: guardian.Machine(free_ram_gb=2.0, cpu_percent=88.0)
        self.g._maintenance_step([], self.now)
        self.assertEqual([argv for tag, argv in self.spawned if tag == "launch"], [],
                         "RAM below the floor holds even a light seat")

    def test_busy_for_reads_only_the_cpu_line_for_a_light_seat(self):
        limits = guardian.Limits(max_load=65.0, min_free_ram_gb=6.0, cpu_light_seats=("luna",))
        hot = guardian.assess_load(limits, guardian.Machine(free_ram_gb=20.0, cpu_percent=88.0), 0)
        self.assertTrue(hot.busy and hot.cpu_only)
        self.assertFalse(hot.busy_for("luna", limits.cpu_light_seats))
        self.assertTrue(hot.busy_for("sol", limits.cpu_light_seats))
        both = guardian.assess_load(limits, guardian.Machine(free_ram_gb=2.0, cpu_percent=88.0), 0)
        self.assertFalse(both.cpu_only)
        self.assertTrue(both.busy_for("luna", limits.cpu_light_seats))

    def test_the_refused_line_launches_on_the_next_tick_with_the_gate_open(self):
        self._queue([{"id": "Q1", "seat": "sol", "title": "PACK audit", "brief": "b.md"}])
        hot = {"cpu": 88.0}
        self.g.config.limits = guardian.Limits(max_load=65.0)
        self.g.machine = lambda: guardian.Machine(free_ram_gb=20.0, cpu_percent=hot["cpu"])
        self.g._maintenance_step([], self.now)
        hot["cpu"] = 25.0
        self.g._maintenance_step([], self.now + guardian.REFILL_SECONDS)
        self.assertEqual(self.g.state["queue"]["Q1"]["status"], "launching")
        launches = [argv for tag, argv in self.spawned if tag == "launch"]
        self.assertEqual(len(launches), 1, "the line left pending by the refusal launches once the gate opens")
        self.assertIn("launch", launches[0])

    def test_a_launch_refused_by_the_launcher_goes_back_to_pending_at_once(self):
        with open(os.path.join(self.runtime, "launch-Q1.log"), "w", encoding="utf-8") as stream:
            stream.write("REFUSED: Machine busy (CPU 86.7% > 65%) — close finished tabs, do not open new.\n")
        self.g.state["queue"]["Q1"] = {"status": "launching", "task": "task_new", "seat": "sol",
                                       "at": guardian._iso(self.now - 60), "log": "launch-Q1.log", "pid": 4242}
        self.g._launch_procs["Q1"] = _Exited(3)
        self._ledger([])
        self.g._reconcile_queue([], self.now)  # 60 s after the spawn: far below STALE_LAUNCH_SECONDS
        rec = self.g.state["queue"]["Q1"]
        self.assertEqual(rec["status"], "pending", "a refused launch is retried at once, not after 900 s")
        self.assertEqual(rec.get("attempts", 0), 0, "a gate refusal is not an attempt")
        self.assertEqual(rec["lastFailure"], "refused: cpu 86.7 %")
        self.assertTrue(any("refused: cpu 86.7 %" in row["detail"] for row in self.g.actions))

    def test_a_launcher_that_died_without_a_refusal_keeps_the_stale_rule(self):
        """The 900 s rule stays for a real launch that never binds a handle: only an explicit REFUSED reverts."""
        self.g.state["queue"]["Q1"] = {"status": "launching", "task": "task_new", "seat": "sol",
                                       "at": guardian._iso(self.now - 60), "log": "launch-Q1.log", "pid": 4242}
        self.g._launch_procs["Q1"] = _Exited(2)
        self._ledger([])
        self.g._reconcile_queue([], self.now)
        self.assertEqual(self.g.state["queue"]["Q1"]["status"], "launching")

    def test_settled_tabs_trigger_the_reaper(self):
        self.g._maintenance_step([{"handle": "term_a", "title": "Working…"}], self.now)
        reap = [argv for tag, argv in self.spawned if tag == "reap"]
        self.assertEqual(len(reap), 1)
        self.assertIn("reap", reap[0])
        self.assertIn("--apply", reap[0])


if __name__ == "__main__":
    unittest.main()
