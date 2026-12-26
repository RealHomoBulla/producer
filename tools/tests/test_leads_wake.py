# -*- coding: utf-8 -*-
r"""Guardian._lead_step(others, now)         one pass over the configured leads (called from the autonomy tick)
Guardian._lead_tab(lead, others)         -> (handle, launched_epoch) of the live lead tab, or None
guardian.leads_on(runtime, lane="")      -> bool: `.runtime/leads.json` ({"enabled": bool, "lanes": {lane: bool}});
a missing file = ON
guardian.command_leads(args)             `guardian.py leads on|off|status [--lane <lane>]`
guardian.LEAD_NUDGE_SECONDS / LEAD_IDLE_SECONDS / LEAD_ROTATE_ASK_SECONDS / LEAD_ROTATE_MAX_ASKS
guardian.LEAD_WAKE_TEXT                  the limit-reset line for a lead (names the lane state page)"""
from __future__ import print_function

import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
TOOLS = os.path.join(ROOT, "tools")
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

import guardian  # noqa: E402

IDLE_SCREEN = "❯ \n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"
BUSY_SCREEN = "✻ Reading the batch… (48s · ↓ 3.9k tokens)\n  esc to interrupt\n"
LIMIT_SCREEN = "Claude usage limit reached; try again in 2 hours\n❯ \n"
LEAD = {"handle": "term_lead", "title": "LeadC · LEAD-CONTENT-B1"}
WORKER = {"handle": "term_w", "title": "SonMed · CF-U05"}


def _seat(name, prefix, count):
    return guardian.Seat(name=name, title_prefix=prefix, count=count, command="true")


class LeadWakeCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="leads-wake-")
        self.project = os.path.join(self.tmp, "project")
        self.runtime = os.path.join(self.tmp, "runtime")
        os.makedirs(os.path.join(self.project, "work", "agents", "registers"))
        os.makedirs(os.path.join(self.runtime, "mailbox"))
        self.now = 1_000_000.0
        self.typed = []
        self.screens = {"term_lead": (IDLE_SCREEN, ""), "term_w": (BUSY_SCREEN, "")}
        roster = [_seat("lead-content", "LeadC", 1), _seat("sonnet-sub-medium", "SonMed", 2)]
        lead = guardian.Lead(name="content", seat="lead-content", share={"sonnet-sub-medium": 1},
                             zones=["docs/content/"], batch_max_hours=3.0)
        self.g = guardian.Guardian(guardian.GuardianConfig(roster=roster, leads=[lead]), orca=lambda *a, **k: {},
                                   runtime=self.runtime, project=self.project, clock=lambda: self.now,
                                   sleep=lambda seconds: None)
        self.g._view = lambda handle, fresh=False: self.screens.get(handle, ("", ""))
        self.g._type = lambda handle, text: self.typed.append((handle, text)) or True  # True = the line was sent
        with open(os.path.join(self.runtime, "worker-launches.jsonl"), "w", encoding="utf-8") as stream:
            stream.write(json.dumps({"ok": True, "route": "lead-content", "handle": "term_lead", "task": "task_lead"}) + "\n")
            stream.write(json.dumps({"ok": True, "route": "sonnet-sub-medium", "handle": "term_w", "task": "task_w"}) + "\n")
        self.g.state["queue"]["lead-b1"] = {"status": "launched", "task": "task_lead", "seat": "lead-content",
                                            "handle": "term_lead", "lead": "", "at": guardian._iso(self.now - 600)}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _inbox(self, count):
        with open(os.path.join(self.runtime, "mailbox", "actionable.jsonl"), "w", encoding="utf-8") as stream:
            for n in range(1, count + 1):
                stream.write(json.dumps({"line": n, "id": "msg_%d" % n, "type": "worker_done", "lead": "content"}) + "\n")

    def _lane_worker_live(self):
        self.g.state["queue"]["c-1"] = {"status": "launched", "task": "task_w", "seat": "sonnet-sub-medium",
                                        "handle": "term_w", "lead": "content", "zone": ["docs/content/c-1"]}

    def _lead_lines(self):
        return [text for handle, text in self.typed if handle == "term_lead"]

    def _incidents(self):
        return [str(row.get("kind")) for row in self.g.state.get("incidents", [])]

    def _step(self, others=None):
        self.g._lead_step([LEAD, WORKER] if others is None else others, self.now)


class LeadTabTest(LeadWakeCase):
    def test_lead_tab_is_found_with_its_start_time(self):
        handle, started = self.g._lead_tab(self.g.config.leads[0], [LEAD, WORKER])
        self.assertEqual(handle, "term_lead")
        self.assertAlmostEqual(started, self.now - 600, delta=2)

    def test_no_live_tab_means_none(self):
        self.assertIsNone(self.g._lead_tab(self.g.config.leads[0], [WORKER]))


class DeliveryNudgeTest(LeadWakeCase):
    def test_unread_deliveries_wake_an_idle_lead_once(self):
        self._lane_worker_live()
        self._inbox(3)
        self._step()
        lines = self._lead_lines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("GUARDIAN LEAD content:"), lines[0])
        self.assertIn("3", lines[0])
        self.assertIn("lead.py inbox", lines[0])
        self.now += 60
        self._step()
        self.assertEqual(len(self._lead_lines()), 1, "not again inside LEAD_NUDGE_SECONDS")
        self.now += guardian.LEAD_NUDGE_SECONDS
        self._step()
        self.assertEqual(len(self._lead_lines()), 2, "still unread after the window: asked again")

    def test_a_working_lead_is_not_interrupted(self):
        self._lane_worker_live()
        self._inbox(1)
        self.screens["term_lead"] = (BUSY_SCREEN, "")
        self._step()
        self.assertEqual(self._lead_lines(), [])

    def test_a_draft_in_the_composer_is_never_typed_over(self):
        self._lane_worker_live()
        self._inbox(1)
        self.screens["term_lead"] = (IDLE_SCREEN, "half a sentence the owner is typing")
        self._step()
        self.assertEqual(self._lead_lines(), [])

    def test_nothing_unread_and_workers_running_means_silence(self):
        self._lane_worker_live()
        self._step()
        self.assertEqual(self._lead_lines(), [], "a lead waiting for its workers has ended its turn: that is correct")

    def test_only_the_lead_tab_is_typed_into(self):
        self._lane_worker_live()
        self._inbox(2)
        self._step()
        self.assertEqual({handle for handle, _text in self.typed}, {"term_lead"})


class IdleNudgeTest(LeadWakeCase):
    def test_empty_lane_asks_the_lead_to_refill_or_close_the_batch(self):
        """Nothing running, nothing queued, nothing unread, the batch not delivered: the lead forgot its lane."""
        self.g.changed_at["term_lead"] = self.now - guardian.LEAD_IDLE_SECONDS - 1
        self.g.screens["term_lead"] = guardian._screen_digest(IDLE_SCREEN)
        self._step([LEAD])
        lines = self._lead_lines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("GUARDIAN LEAD content:"))
        self.assertIn("worker_done", lines[0])

    def test_not_before_the_idle_window(self):
        self.g.changed_at["term_lead"] = self.now - 30
        self.g.screens["term_lead"] = guardian._screen_digest(IDLE_SCREEN)
        self._step([LEAD])
        self.assertEqual(self._lead_lines(), [])

    def test_lead_is_not_reported_to_the_producer_as_an_idle_worker(self):
        """`Worker idle: … — wake or close it` about a lead tab invites the Producer to close a waiting lead."""
        self.g.changed_at["term_lead"] = self.now - 86400
        self.g.screens["term_lead"] = guardian._screen_digest(IDLE_SCREEN)
        idle = [handle for handle, _minutes in self.g._idle_workers([LEAD], self.now)]
        self.assertNotIn("term_lead", idle)


class RotationTest(LeadWakeCase):
    def _age(self, hours):
        self.g.state["queue"]["lead-b1"]["at"] = guardian._iso(self.now - hours * 3600.0)

    def test_batch_older_than_batch_max_hours_gets_rotate_now(self):
        self._age(3.1)
        self._step([LEAD])
        lines = self._lead_lines()
        self.assertEqual(len(lines), 1)
        self.assertIn("ROTATE NOW", lines[0])
        self.assertIn("worker_done", lines[0])
        self.assertIn("work/agents/state/leads/content.md", lines[0])

    def test_younger_batch_is_left_alone(self):
        self._age(2.9)
        self._lane_worker_live()
        self._step()
        self.assertEqual(self._lead_lines(), [])

    def test_rotate_is_re_asked_at_most_max_asks_then_an_incident(self):
        self._age(3.1)
        for _ in range(guardian.LEAD_ROTATE_MAX_ASKS + 2):
            self._step([LEAD])
            self.now += guardian.LEAD_ROTATE_ASK_SECONDS + 1
        rotate = [line for line in self._lead_lines() if "ROTATE NOW" in line]
        self.assertEqual(len(rotate), guardian.LEAD_ROTATE_MAX_ASKS)
        self.assertIn("lead-rotate-ignored", self._incidents())

    def test_rotation_is_not_asked_while_the_lead_is_busy(self):
        self._age(3.1)
        self.screens["term_lead"] = (BUSY_SCREEN, "")
        self._step([LEAD])
        self.assertEqual(self._lead_lines(), [])


class LimitWakeTest(LeadWakeCase):
    def test_a_limited_lead_sleeps_as_a_lead_and_wakes_with_the_lead_line(self):
        self.screens["term_lead"] = (LIMIT_SCREEN, "")
        for _ in range(self.g.config.limit_confirm_ticks):
            self.g._view_cache = {}
            self.g._check_workers_for_limits([LEAD], self.now)
            self.now += 60
        entry = self.g.state["sleeping"].get("term_lead")
        self.assertTrue(entry, "the lead tab showed a limit for limit_confirm_ticks ticks")
        self.assertEqual(entry.get("kind"), "lead")
        self.now = float(entry["wakeAt"]) + 1
        self.screens["term_lead"] = (IDLE_SCREEN, "")
        self.g._check_workers_for_limits([LEAD], self.now)
        lines = self._lead_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0], guardian.LEAD_WAKE_TEXT.format(lane="content"))
        self.assertIn("work/agents/state/leads/content.md", lines[0])
        self.assertNotEqual(lines[0], guardian.WORKER_WAKE_TEXT)

    def test_a_sleeping_lead_gets_no_nudges(self):
        self._lane_worker_live()
        self._inbox(2)
        self.g.state["sleeping"]["term_lead"] = {"kind": "lead", "wakeAt": self.now + 3600, "since": self.now}
        self._step()
        self.assertEqual(self._lead_lines(), [])


class AbsentLeadTest(LeadWakeCase):
    def test_dead_lead_with_live_lane_workers_is_an_incident_for_the_producer(self):
        self._lane_worker_live()
        self._step([WORKER])  # the lead tab is gone
        self.assertIn("lead-absent", self._incidents())
        self.assertEqual(self.typed, [], "nothing is typed anywhere: the Producer learns it from its own nudge")

    def test_dead_lead_with_an_empty_lane_is_not_an_incident(self):
        self.g.state["queue"]["lead-b1"]["status"] = "closed"
        self._step([])
        self.assertNotIn("lead-absent", self._incidents())

    def test_producer_nudge_names_the_absent_lead(self):
        self._lane_worker_live()
        self._step([WORKER])
        text = self.g._nudge_text(self.g._seat_status([WORKER]), [])
        self.assertIn("content", text)
        self.assertIn("lead", text.lower())


class KillSwitchTest(LeadWakeCase):
    def _off(self, lanes=None):
        with open(os.path.join(self.runtime, "leads.json"), "w", encoding="utf-8") as stream:
            json.dump({"enabled": lanes is not None, "lanes": lanes or {}}, stream)

    def test_missing_file_is_on(self):
        self.assertTrue(guardian.leads_on(self.runtime))
        self.assertTrue(guardian.leads_on(self.runtime, "content"))

    def test_global_off_and_per_lane_off(self):
        self._off()
        self.assertFalse(guardian.leads_on(self.runtime))
        self.assertFalse(guardian.leads_on(self.runtime, "content"))
        self._off({"content": False})
        self.assertTrue(guardian.leads_on(self.runtime))
        self.assertFalse(guardian.leads_on(self.runtime, "content"))
        self.assertTrue(guardian.leads_on(self.runtime, "design"))

    def test_broken_file_is_off(self):
        with open(os.path.join(self.runtime, "leads.json"), "w", encoding="utf-8") as stream:
            stream.write("{not json")
        self.assertFalse(guardian.leads_on(self.runtime))

    def test_off_tells_a_live_lead_to_stop_exactly_once_and_then_stays_silent(self):
        self._lane_worker_live()
        self._inbox(2)
        self._off()
        self._step()
        lines = self._lead_lines()
        self.assertEqual(len(lines), 1)
        self.assertIn("LEADS OFF", lines[0])
        self.assertIn("worker_done", lines[0])
        for _ in range(3):
            self.now += guardian.LEAD_NUDGE_SECONDS + 1
            self._step()
        self.assertEqual(len(self._lead_lines()), 1)

    def test_cli_has_the_switch(self):
        parser = guardian.build_parser()
        self.assertEqual(parser.parse_args(["leads", "off"]).action, "off")
        self.assertEqual(parser.parse_args(["leads", "off", "--lane", "content"]).lane, "content")
        self.assertEqual(parser.parse_args(["leads", "status"]).action, "status")
        self.assertTrue(callable(guardian.command_leads))


if __name__ == "__main__":
    unittest.main()
