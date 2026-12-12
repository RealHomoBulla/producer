# -*- coding: utf-8 -*-
from __future__ import print_function

import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
TOOLS = os.path.join(ROOT, "tools")
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

import guardian  # noqa: E402

LEAD_TAB = {"handle": "term_lead", "title": "LeadC · LEAD-CONTENT-B1"}


def _seat(name, prefix, count):
    return guardian.Seat(name=name, title_prefix=prefix, count=count, command="true")


class LeadRefillTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="leads-refill-")
        self.project = os.path.join(self.tmp, "project")
        self.runtime = os.path.join(self.tmp, "runtime")
        os.makedirs(os.path.join(self.project, "work", "agents", "registers"))
        os.makedirs(os.path.join(self.runtime, "mailbox"))
        self.specs = {}
        self.created = []
        self.spawned = []
        self.now = 1_000_000.0

        def fake_orca(*args, **kwargs):
            if args[:2] == ("orchestration", "task-list"):
                return {"result": {"tasks": []}}
            if args[:2] == ("orchestration", "task-create"):
                title = args[args.index("--task-title") + 1]
                self.specs[title] = args[args.index("--spec") + 1]
                self.created.append(title)
                return {"result": {"task": {"id": "task_%d" % len(self.created)}}}
            return {}

        roster = [_seat("lead-content", "LeadC", 1), _seat("sonnet-sub-medium", "SonMed", 2), _seat("luna", "Luna", 1)]
        lead = guardian.Lead(name="content", seat="lead-content", share={"sonnet-sub-medium": 1, "luna": 1},
                             zones=["docs/content/"], max_unaccepted=2)
        config = guardian.GuardianConfig(roster=roster, leads=[lead],
                                        limits=guardian.Limits(max_workers=8))
        self.g = guardian.Guardian(config, orca=fake_orca,
                                   runtime=self.runtime, project=self.project, clock=lambda: self.now,
                                   sleep=lambda seconds: None)
        self.g._spawn = lambda argv, tag, now, **kwargs: self.spawned.append(argv) or True
        self._old_resolve = guardian.paths.resolve_run
        guardian.paths.resolve_run = lambda *a, **k: "run_test"

    def tearDown(self):
        guardian.paths.resolve_run = self._old_resolve
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------ fixtures
    def _queue(self, rows):
        with open(os.path.join(self.project, guardian.WORKER_QUEUE), "w", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")

    def _lead_alive(self):
        """The lead tab as the Guardian launched it: a ledger row + a `launched` queue record on the lead seat."""
        with open(os.path.join(self.runtime, "worker-launches.jsonl"), "a", encoding="utf-8") as stream:
            stream.write(json.dumps({"ok": True, "route": "lead-content", "handle": "term_lead", "task": "task_lead"}) + "\n")
        self.g.state["queue"]["lead-b1"] = {"status": "launched", "task": "task_lead", "seat": "lead-content",
                                            "handle": "term_lead", "at": guardian._iso(self.now - 600)}

    def _inbox(self, count):
        with open(os.path.join(self.runtime, "mailbox", "actionable.jsonl"), "w", encoding="utf-8") as stream:
            for n in range(1, count + 1):
                stream.write(json.dumps({"line": n, "id": "msg_%d" % n, "type": "worker_done", "lead": "content"}) + "\n")

    def _leads_off(self):
        with open(os.path.join(self.runtime, "leads.json"), "w", encoding="utf-8") as stream:
            json.dump({"enabled": False}, stream)

    def _lane(self, row_id, title, seat="sonnet-sub-medium"):
        return {"id": row_id, "seat": seat, "title": title, "lead": "content", "zone": ["docs/content/%s" % row_id]}

    def _refill(self, others):
        self.g._refill_step(others, self.now)

    # ------------------------------------------------------------ the lead must be alive
    def test_lane_row_waits_while_its_lead_is_not_live(self):
        self._queue([self._lane("c-1", "CF-U05: write"),
                     {"id": "p-1", "seat": "sonnet-sub-medium", "title": "P-ROW: producer work"}])
        self._refill([])
        self.assertEqual(self.created, ["P-ROW: producer work"],
                         "with no lead tab the lane row waits; the Producer row behind it is not hidden")
        self.assertNotIn("c-1", self.g.state["queue"])

    def test_lane_row_launches_while_its_lead_is_live_and_the_record_names_the_lane(self):
        self._lead_alive()
        self._queue([self._lane("c-1", "CF-U05: write")])
        self._refill([LEAD_TAB])
        self.assertEqual(self.created, ["CF-U05: write"])
        self.assertEqual(self.g.state["queue"]["c-1"].get("lead"), "content")
        self.assertEqual(self.g.state["queue"]["c-1"]["status"], "launching")

    def test_spec_delivers_role_tools_to_lead_and_to_specialist_worker(self):
        cards = os.path.join("work", "agents", "orca", "roles", "practices")
        shutil.copytree(os.path.join(ROOT, cards), os.path.join(self.project, cards))
        self._queue([{"id": "batch", "seat": "lead-content", "title": "Content batch", "brief": "batch.md"},
                     {"id": "review", "seat": "luna", "title": "UX review", "practice_role": "ux",
                      "spec": "Walk the first lesson."}])
        self._refill([])
        self.assertIn("batch.md", self.specs["Content batch"])
        self.assertIn("reader of another model family", self.specs["Content batch"])
        self.assertIn("each helper brief", self.specs["Content batch"])
        self.assertIn("Walk the first lesson.", self.specs["UX review"])
        self.assertIn("user's goal", self.specs["UX review"])
        self.assertNotIn("each helper brief", self.specs["UX review"])

    def test_lane_default_specialist_override_and_batch_tester(self):
        project = guardian.Path(ROOT)
        for seat, lane, explicit, expected in [
            ("luna", "testing", "", "untested physical-device"),
            ("sol-medium", "design", "", "Name the primary action"),
            ("sol-medium", "design", "ux", "keyboard focus and accessibility"),
            ("lead-testing", "", "", "roles/TESTING_LEAD.md"),
            ("opus-tester", "", "", "roles/TESTER.md"),
        ]:
            with self.subTest(seat=seat, role=explicit):
                self.assertIn(expected, guardian._practice_prompt(project, {"practice_role": explicit}, seat, lane))
        self.assertIn("ROLE_DISPATCH.md", guardian._practice_prompt(project, {}, "sol-medium", ""))
        # A generic project without the trainer's dispatch index keeps its original spec.
        self.assertEqual(guardian._practice_prompt(guardian.Path(self.project), {}, "sol-medium", ""), "")

    def test_missing_explicit_card_survives_in_task_spec(self):
        self._queue([{"id": "repair", "seat": "luna", "title": "Repair interrupted save",
                      "practice_role": "engineering", "spec": "Reopen the profile."}])
        self._refill([])
        spec = self.specs["Repair interrupted save"]
        self.assertIn("Reopen the profile.", spec)
        self.assertIn("engineering", spec)
        self.assertIn("missing", spec)

    def test_new_practices_reach_worker(self):
        for role, tool in [("engineering", "green replay"), ("operations", "guardian.py status"),
                           ("teaching", "next independent attempt")]:
            with self.subTest(role=role):
                self.assertIn(role, guardian.PRACTICE_ROLES)
                self.assertIn(tool, guardian._practice_prompt(guardian.Path(ROOT), {"practice_role": role},
                                                              "sol", "design"))

    def test_producer_record_has_an_empty_lead(self):
        self._queue([{"id": "p-1", "seat": "luna", "title": "P-ROW: producer work"}])
        self._refill([])
        self.assertEqual(self.g.state["queue"]["p-1"].get("lead"), "")

    # ------------------------------------------------------------ share
    def test_share_caps_the_lane_inside_a_seat(self):
        self._lead_alive()
        self.g.state["queue"]["c-0"] = {"status": "launched", "seat": "sonnet-sub-medium", "lead": "content",
                                        "handle": "term_w", "task": "task_w", "zone": ["docs/content/c-0"]}
        self._queue([self._lane("c-1", "CF-U05: write"), self._lane("c-2", "CF-U06: write")])
        others = [LEAD_TAB, {"handle": "term_w", "title": "SonMed · CF-U04"}]
        self._refill(others)
        self.assertEqual(self.created, [], "share sonnet-sub-medium = 1 and one lane tab is live: the second seat "
                                           "stays free for the Producer, the lane does not take it")

    def test_a_free_share_slot_is_used_even_when_producer_rows_come_first(self):
        """Fairness: the owner with the fewest live tabs in the seat goes first, so a long Producer backlog in
        front of the lane rows cannot starve a lead (and a lead cannot starve the Producer: the cap above)."""
        self._lead_alive()
        with open(os.path.join(self.runtime, "worker-launches.jsonl"), "a", encoding="utf-8") as stream:
            stream.write(json.dumps({"ok": True, "route": "sonnet-sub-medium", "handle": "term_p", "task": "task_p"}) + "\n")
        self.g.state["queue"]["p-0"] = {"status": "launched", "seat": "sonnet-sub-medium", "lead": "",
                                        "handle": "term_p", "task": "task_p", "zone": []}
        self._queue([{"id": "p-1", "seat": "sonnet-sub-medium", "title": "P-ROW-1: producer work"},
                     {"id": "p-2", "seat": "sonnet-sub-medium", "title": "P-ROW-2: producer work"},
                     self._lane("c-1", "CF-U05: write")])
        self._refill([LEAD_TAB, {"handle": "term_p", "title": "SonMed · P-ROW-0"}])
        self.assertEqual(self.created, ["CF-U05: write"])

    def test_tie_is_broken_by_file_order(self):
        self._lead_alive()
        self._queue([{"id": "p-1", "seat": "luna", "title": "P-ROW-1: producer work"},
                     self._lane("c-1", "CF-U05: G2 read", seat="luna")])
        self._refill([LEAD_TAB])
        self.assertEqual(self.created[:1], ["P-ROW-1: producer work"])

    # ------------------------------------------------------------ back-pressure
    def test_unaccepted_deliveries_stop_new_lane_launches(self):
        self._lead_alive()
        self._inbox(2)  # max_unaccepted = 2, the lane cursor does not exist yet -> 2 unread
        self._queue([self._lane("c-1", "CF-U05: write"),
                     {"id": "p-1", "seat": "sonnet-sub-medium", "title": "P-ROW: producer work"}])
        self._refill([LEAD_TAB])
        self.assertEqual(self.created, ["P-ROW: producer work"],
                         "a lead that does not accept gets no more deliveries piled on it")

    def test_acked_deliveries_release_the_back_pressure(self):
        self._lead_alive()
        self._inbox(2)
        os.makedirs(os.path.join(self.runtime, "leads"))
        with open(os.path.join(self.runtime, "leads", "content.cursor"), "w", encoding="utf-8") as stream:
            stream.write("2 msg_2\n")
        self._queue([self._lane("c-1", "CF-U05: write")])
        self._refill([LEAD_TAB])
        self.assertEqual(self.created, ["CF-U05: write"])

    # ------------------------------------------------------------ kill switch
    def test_with_leads_off_a_lane_row_is_a_producer_row(self):
        self._leads_off()
        self._queue([self._lane("c-1", "CF-U05: write")])
        self._refill([])  # no lead tab at all
        self.assertEqual(self.created, ["CF-U05: write"])
        self.assertEqual(self.g.state["queue"]["c-1"].get("lead"), "",
                         "launched with leads OFF = the Producer's delivery, not a lane delivery")

    def test_with_leads_off_a_lead_seat_row_is_not_launched(self):
        self._leads_off()
        self._queue([{"id": "lead-b2", "seat": "lead-content", "title": "LEAD-CONTENT-B2: batch 2", "brief": "b.md"}])
        self._refill([])
        self.assertEqual(self.created, [])

    def test_tagged_lead_row_starts_without_a_live_lead(self):
        self._queue([{"id": "lead-b2", "seat": "lead-content", "lead": "content", "title": "LEAD-CONTENT-B2: batch 2", "brief": "b.md"}])
        self._refill([])
        self.assertEqual(self.created, ["LEAD-CONTENT-B2: batch 2"])

    def test_unknown_lane_tag_is_a_producer_row(self):
        self._queue([{"id": "m-1", "seat": "luna", "title": "MO-99: motion", "lead": "motion", "zone": ["docs/ux/m"]}])
        self._refill([])
        self.assertEqual(self.created, ["MO-99: motion"])
        self.assertEqual(self.g.state["queue"]["m-1"].get("lead"), "")

    # ------------------------------------------------------------ the duplicate launch
    def test_one_pass_never_launches_two_rows_with_one_lane_key(self):
        self._queue([{"id": "a-1", "seat": "sonnet-sub-medium", "title": "MASTERY-L7: lane L7"},
                     {"id": "a-2", "seat": "luna", "title": "MASTERY-L7: lane L7 (chained copy)"}])
        self._refill([])
        self.assertEqual(len(self.created), 1)
        self.assertEqual(self.created[0], "MASTERY-L7: lane L7")

    def test_a_live_row_blocks_a_later_row_with_the_same_lane_key(self):
        self.g.state["queue"]["a-1"] = {"status": "launched", "seat": "sonnet-sub-medium", "lead": "",
                                        "handle": "term_a", "task": "task_a", "zone": [],
                                        "title": "MASTERY-L7: lane L7"}
        with open(os.path.join(self.runtime, "worker-launches.jsonl"), "a", encoding="utf-8") as stream:
            stream.write(json.dumps({"ok": True, "route": "sonnet-sub-medium", "handle": "term_a", "task": "task_a"}) + "\n")
        self._queue([{"id": "a-1", "seat": "sonnet-sub-medium", "title": "MASTERY-L7: lane L7"},
                     {"id": "a-2", "seat": "luna", "title": "MASTERY-L7: lane L7 (chained copy)"}])
        self._refill([{"handle": "term_a", "title": "SonMed · MASTERY-L7"}])
        self.assertEqual(self.created, [])
        view = [row["id"] for row in self.g._queue_pending("luna")]
        self.assertEqual(view, [], "the copy is not pending while the first is live")


if __name__ == "__main__":
    unittest.main()
