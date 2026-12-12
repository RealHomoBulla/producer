# -*- coding: utf-8 -*-
from __future__ import print_function

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
TOOLS = os.path.join(ROOT, "tools")
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

import guardian  # noqa: E402


def _seat(name, prefix, count):
    return guardian.Seat(name=name, title_prefix=prefix, count=count, command="true")


ROSTER = [_seat("lead-content", "LeadC", 1), _seat("lead-design", "LeadD", 1),
          _seat("sonnet-sub-medium", "SonMed", 3), _seat("go-deepseek-high", "GoH", 10), _seat("luna", "Luna", 2)]

CONTENT = {"name": "content", "seat": "lead-content",
           "share": {"sonnet-sub-medium": 1, "go-deepseek-high": 3, "luna": 1},
           "zones": ["docs/content/", "fixtures/packs/", "work/agents/reports/content/"]}
DESIGN = {"name": "design", "seat": "lead-design",
          "share": {"sonnet-sub-medium": 2, "go-deepseek-high": 2},
          "zones": ["packages/web/src/", "docs/ux/", "work/agents/reports/ui/"]}


def _config():
    problems = []
    leads = guardian._parse_leads({"leads": [CONTENT, DESIGN]}, ROSTER, problems)
    assert not problems, problems
    return guardian.GuardianConfig(roster=list(ROSTER), leads=leads)


class ParseLeadsTest(unittest.TestCase):
    def test_default_config_has_no_leads(self):
        self.assertEqual(guardian.GuardianConfig().leads, [])

    def test_valid_rows_become_leads(self):
        problems = []
        leads = guardian._parse_leads({"leads": [CONTENT, DESIGN]}, ROSTER, problems)
        self.assertEqual(problems, [])
        self.assertEqual([lead.name for lead in leads], ["content", "design"])
        content = leads[0]
        self.assertEqual(content.seat, "lead-content")
        self.assertEqual(content.share, {"sonnet-sub-medium": 1, "go-deepseek-high": 3, "luna": 1})
        self.assertEqual(content.zones, ["docs/content/", "fixtures/packs/", "work/agents/reports/content/"])
        self.assertEqual(content.max_unaccepted, 6)
        self.assertEqual(content.batch_max_hours, 3.0)
        self.assertTrue(content.enabled)

    def test_no_table_means_no_leads_and_no_problem(self):
        problems = []
        self.assertEqual(guardian._parse_leads({}, ROSTER, problems), [])
        self.assertEqual(problems, [])

    def test_unknown_lead_seat_drops_the_row_with_a_problem(self):
        problems = []
        leads = guardian._parse_leads({"leads": [dict(CONTENT, seat="lead-nobody")]}, ROSTER, problems)
        self.assertEqual(leads, [])
        self.assertEqual(len(problems), 1)
        self.assertIn("lead-nobody", problems[0])

    def test_unknown_share_seat_drops_the_row_with_a_problem(self):
        problems = []
        leads = guardian._parse_leads({"leads": [dict(CONTENT, share={"ghost": 1})]}, ROSTER, problems)
        self.assertEqual(leads, [])
        self.assertIn("ghost", problems[0])

    def test_share_above_the_seat_count_is_refused(self):
        """A share is carved OUT of a seat, it never adds tabs: 4 of a 3-tab seat is a config mistake."""
        problems = []
        leads = guardian._parse_leads({"leads": [dict(CONTENT, share={"sonnet-sub-medium": 4})]}, ROSTER, problems)
        self.assertEqual(leads, [])
        self.assertIn("sonnet-sub-medium", problems[0])

    def test_share_on_a_zero_seat_is_clamped_not_dropped(self):
        problems = []
        roster = [s for s in ROSTER]
        counts_zero = dict(CONTENT, share={"sonnet-sub-medium": 1, "parked": 1})
        roster.append(_seat("parked", "Park", 0))
        leads = guardian._parse_leads({"leads": [counts_zero]}, roster, problems)
        self.assertEqual([lead.name for lead in leads], ["content"])
        self.assertEqual(leads[0].share["parked"], 0)
        self.assertEqual(problems, [])

    def test_a_lead_seat_is_never_inside_a_share(self):
        """A lead does not launch leads (Orca caps nesting; so do we)."""
        problems = []
        leads = guardian._parse_leads({"leads": [CONTENT, dict(DESIGN, share={"lead-content": 1})]}, ROSTER, problems)
        self.assertEqual([lead.name for lead in leads], ["content"])
        self.assertEqual(len(problems), 1)

    def test_duplicate_name_or_seat_keeps_the_first(self):
        problems = []
        leads = guardian._parse_leads(
            {"leads": [CONTENT, dict(DESIGN, name="content"), dict(DESIGN, seat="lead-content")]}, ROSTER, problems)
        self.assertEqual([(lead.name, lead.seat) for lead in leads], [("content", "lead-content")])
        self.assertEqual(len(problems), 2)

    def test_zones_are_required(self):
        """A lead with no zone prefixes could claim any path: refuse it."""
        problems = []
        self.assertEqual(guardian._parse_leads({"leads": [dict(CONTENT, zones=[])]}, ROSTER, problems), [])
        self.assertEqual(len(problems), 1)


class LaneKeyTest(unittest.TestCase):
    def test_key_is_the_name_before_the_colon(self):
        self.assertEqual(guardian.lane_key("MASTERY-L7: lane L7 of docs/learning/MASTERY_LOOP.md — ALL of the brief"),
                         "mastery-l7")
        self.assertEqual(guardian.lane_key("  RJ-01 :  Reader/Jungle redesign card"), "rj-01")

    def test_title_without_a_colon_is_its_own_key(self):
        self.assertEqual(guardian.lane_key("Next app slice"), "next app slice")

    def test_retired_marker_is_a_different_key(self):
        self.assertNotEqual(guardian.lane_key("[RETIRED gen154 2026-11-11: stale] RJ-01: Reader"),
                            guardian.lane_key("RJ-01: Reader"))


class CallerLeadTest(unittest.TestCase):
    def test_lead_tab_is_known_by_the_launch_ledger(self):
        config = _config()
        ledger = {"term_lead": {"seat": "lead-content", "task": "t", "title": "LeadC"},
                  "term_work": {"seat": "sonnet-sub-medium", "task": "t2", "title": "SonMed"}}
        self.assertEqual(guardian.caller_lead("term_lead", ledger, config), "content")
        self.assertEqual(guardian.caller_lead("term_work", ledger, config), "")
        self.assertEqual(guardian.caller_lead("", ledger, config), "")
        self.assertEqual(guardian.caller_lead("term_unknown", ledger, config), "")


class QueueAddGuardTest(unittest.TestCase):
    def setUp(self):
        self.config = _config()

    def _line(self, **over):
        line = {"id": "c-1", "seat": "sonnet-sub-medium", "title": "CF-U05-WRITE: write the u05 rows",
                "brief": ".runtime/briefs/x.md", "product": "docs/content/u05.jsonl",
                "lead": "content", "zone": ["docs/content/u05.jsonl"]}
        line.update(over)
        return line

    def _problem(self, line, rows=(), state=None, caller=""):
        return guardian.queue_add_problem(line, list(rows), state or {}, self.config, caller_lead=caller)

    def test_a_clean_lane_row_is_accepted(self):
        self.assertEqual(self._problem(self._line(), caller="content"), "")

    def test_a_plain_producer_row_needs_no_lead_and_no_zone(self):
        line = {"id": "p-1", "seat": "luna", "title": "API-ROUTE-9: one route", "brief": "", "product": ""}
        self.assertEqual(self._problem(line), "")

    def test_second_live_row_with_the_same_lane_key_is_refused(self):
        rows = [{"id": "old-1", "seat": "sonnet-sub-medium", "title": "CF-U05-WRITE: first wording"}]
        for status in (None, "launching", "launched"):
            state = {"old-1": {"status": status}} if status else {}
            reason = self._problem(self._line(), rows, state, caller="content")
            self.assertIn("old-1", reason, "status %r must block a duplicate" % (status,))
            self.assertIn("duplicate", reason.lower())

    def test_duplicate_guard_covers_producer_rows_too(self):
        """The real duplicates were Producer rows: the guard is not a lead-only rule."""
        rows = [{"id": "old-1", "seat": "sonnet-sub-xhigh", "title": "MASTERY-L7: lane L7"}]
        line = {"id": "new-1", "seat": "luna", "title": "MASTERY-L7: lane L7 again", "brief": "", "product": ""}
        self.assertIn("old-1", self._problem(line, rows, {"old-1": {"status": "launched"}}))

    def test_closed_or_failed_predecessor_allows_a_relaunch(self):
        rows = [{"id": "old-1", "seat": "sonnet-sub-medium", "title": "CF-U05-WRITE: first wording"}]
        for status in ("closed", "failed"):
            self.assertEqual(self._problem(self._line(), rows, {"old-1": {"status": status}}, caller="content"), "")

    def test_retired_rows_do_not_block(self):
        rows = [{"id": "old-1", "seat": "retired", "title": "CF-U05-WRITE: retired by hand"}]
        self.assertEqual(self._problem(self._line(), rows, {}, caller="content"), "")

    # -- lane rules
    def test_unknown_lane_is_refused(self):
        self.assertIn("motion", self._problem(self._line(lead="motion")))

    def test_seat_outside_the_share_is_refused(self):
        reason = self._problem(self._line(seat="luna", lead="design", zone=["docs/ux/x.md"]), caller="design")
        self.assertIn("luna", reason)

    def test_lane_row_without_a_zone_is_refused(self):
        self.assertIn("zone", self._problem(self._line(zone=[]), caller="content").lower())
        line = self._line()
        del line["zone"]
        self.assertIn("zone", self._problem(line, caller="content").lower())

    def test_zone_outside_the_lane_prefixes_is_refused(self):
        reason = self._problem(self._line(zone=["docs/content/u05.jsonl", "packages/web/src/app/Shell.tsx"]),
                               caller="content")
        self.assertIn("packages/web/src/app/Shell.tsx", reason)

    def test_registers_are_never_a_lane_zone(self):
        for path in ("work/agents/registers/TODO.md", "work/agents/registers/OPEN.md",
                     "work/agents/state/HANDOVER.md", "producer.toml", "tools/guardian.py"):
            self.assertTrue(self._problem(self._line(zone=[path]), caller="content"), path)

    # -- who may add what
    def test_a_lead_cannot_add_a_row_for_another_lane(self):
        reason = self._problem(self._line(lead="design", seat="sonnet-sub-medium", zone=["docs/ux/x.md"]),
                               caller="content")
        self.assertIn("content", reason)

    def test_a_lead_cannot_add_an_untagged_row(self):
        line = self._line()
        del line["lead"]
        self.assertTrue(self._problem(line, caller="content"))

    def test_only_the_producer_queues_a_lead_seat(self):
        line = {"id": "lead-2", "seat": "lead-design", "title": "LEAD-DESIGN-B2: batch 2", "brief": "b.md", "product": ""}
        self.assertEqual(self._problem(line), "")
        self.assertTrue(self._problem(line, caller="content"))

    def test_the_producer_may_add_a_lane_row_for_a_lead(self):
        self.assertEqual(self._problem(self._line(), caller=""), "")


class QueueCliTest(unittest.TestCase):
    def test_queue_add_accepts_lead_flag(self):
        args = guardian.build_parser().parse_args(
            ["queue", "--add", "--seat", "sonnet-sub-medium", "--lead", "content", "--title", "X: y",
             "--zone", "docs/content/x.jsonl"])
        self.assertEqual(args.lead, "content")


if __name__ == "__main__":
    unittest.main()
