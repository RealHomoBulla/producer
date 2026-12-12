# -*- coding: utf-8 -*-
r"""The Guardian never edits producer.toml and never closes a lead: the pool only makes a lead-seat row WAIT."""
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
LIMIT_SCREEN = "Claude usage limit reached; try again in 2 hours\n❯ \n"
TAB = {"content": {"handle": "term_lc", "title": "LeadC · LEAD-CONTENT-B2"},
       "design": {"handle": "term_ld", "title": "LeadD · LEAD-DESIGN-B3"},
       "testing": {"handle": "term_lt", "title": "LeadQA · LEAD-TESTING-B1"}}
SEAT = {"content": "lead-content", "design": "lead-design", "testing": "lead-testing"}
WORKER = {"handle": "term_w", "title": "SonMed · CF-U05"}


def _seat(name, prefix, count):
    return guardian.Seat(name=name, title_prefix=prefix, count=count, command="true")


def _roster(testing=1):
    return [_seat("lead-content", "LeadC", 1), _seat("lead-design", "LeadD", 1),
            _seat("lead-testing", "LeadQA", testing), _seat("sonnet-sub-medium", "SonMed", 3)]


def _leads():
    return [guardian.Lead(name=lane, seat=SEAT[lane], share={"sonnet-sub-medium": 1}, zones=["docs/%s/" % lane])
            for lane in ("content", "design", "testing")]


TOML = """[guardian]
producer_command = "claude --x"

[[roster]]
name = "lead-content"
title_prefix = "LeadC"
count = 1
command = "claude --lead"

[[roster]]
name = "lead-design"
title_prefix = "LeadD"
count = 1
command = "claude --lead"

[[roster]]
name = "lead-testing"
title_prefix = "LeadQA"
count = 1
command = "claude --lead"

[[roster]]
name = "sonnet-sub-medium"
title_prefix = "SonMed"
count = 3
command = "claude --sonnet"

[[leads]]
name = "content"
seat = "lead-content"
share = { "sonnet-sub-medium" = 1 }
zones = ["docs/content/"]

[[leads]]
name = "design"
seat = "lead-design"
share = { "sonnet-sub-medium" = 1 }
zones = ["docs/ux/"]

[[leads]]
name = "testing"
seat = "lead-testing"
share = { "sonnet-sub-medium" = 1 }
zones = ["tests/"]
"""


class PoolCase(unittest.TestCase):
    pool = 2

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="leads-pool-")
        self.project = os.path.join(self.tmp, "project")
        self.runtime = os.path.join(self.tmp, "runtime")
        os.makedirs(os.path.join(self.project, "work", "agents", "registers"))
        os.makedirs(os.path.join(self.runtime, "mailbox"))
        self.now = 1_000_000.0
        self.created = []
        self.typed = []
        self.screens = {}

        def fake_orca(*args, **kwargs):
            if args[:2] == ("orchestration", "task-list"):
                return {"result": {"tasks": []}}
            if args[:2] == ("orchestration", "task-create"):
                self.created.append(args[args.index("--task-title") + 1])
                return {"result": {"task": {"id": "task_%d" % len(self.created)}}}
            return {}

        self.g = guardian.Guardian(
            guardian.GuardianConfig(roster=self.roster(), leads=_leads(), lead_pool=self.pool), orca=fake_orca,
            runtime=self.runtime, project=self.project, clock=lambda: self.now, sleep=lambda seconds: None)
        self.g._spawn = lambda argv, tag, now, **kwargs: True
        self.g.load_verdict = lambda live_workers: guardian.LoadVerdict()
        self.g._view = lambda handle, fresh=False: self.screens.get(handle, (IDLE_SCREEN, ""))
        self.g._type = lambda handle, text: self.typed.append((handle, text))
        self._old_resolve = guardian.paths.resolve_run
        guardian.paths.resolve_run = lambda *a, **k: "run_test"

    def tearDown(self):
        guardian.paths.resolve_run = self._old_resolve
        shutil.rmtree(self.tmp, ignore_errors=True)

    def roster(self):
        return _roster()

    # ------------------------------------------------------------ fixtures
    def _queue(self, rows):
        with open(os.path.join(self.project, guardian.WORKER_QUEUE), "w", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")

    def _lead_alive(self, lane):
        tab = TAB[lane]
        with open(os.path.join(self.runtime, "worker-launches.jsonl"), "a", encoding="utf-8") as stream:
            stream.write(json.dumps({"ok": True, "route": SEAT[lane], "handle": tab["handle"],
                                     "task": "task_" + lane}) + "\n")
        self.g.state["queue"]["lead-" + lane] = {"status": "launched", "task": "task_" + lane, "seat": SEAT[lane],
                                                 "handle": tab["handle"], "lead": "", "title": "LEAD-%s-B1: batch"
                                                 % lane.upper(), "at": guardian._iso(self.now - 600)}

    def _lead_row(self, lane, n=2):
        return {"id": "%s-b%d" % (lane, n), "seat": SEAT[lane], "title": "LEAD-%s-B%d: batch %d" % (lane.upper(), n, n),
                "brief": "b.md"}

    def _refill(self, others):
        self.g.state["maintAt"]["refill"] = 0.0
        self.g._refill_step(others, self.now)

    def _incidents(self):
        return [str(row.get("kind")) for row in self.g.state.get("incidents", [])]


# ---------------------------------------------------------------- config
class PoolConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="leads-pool-cfg-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _load(self, extra=""):
        with open(os.path.join(self.tmp, "producer.toml"), "w", encoding="utf-8") as stream:
            stream.write(TOML + extra)
        return guardian.load_config(self.tmp)

    def test_default_is_the_sum_of_the_lead_seat_counts(self):
        config = self._load()
        self.assertEqual(config.lead_pool, 3, "three lead seats at count 1 = today's behaviour")
        self.assertEqual(config.problems, [])

    def test_explicit_value_is_read(self):
        config = self._load("\n[lead_pool]\nlive = 2\n")
        self.assertEqual(config.lead_pool, 2)
        self.assertEqual(config.problems, [])

    def test_bad_values_are_a_problem_and_keep_the_default(self):
        for raw in ("0", "-1", '"two"'):
            with self.subTest(raw=raw):
                config = self._load("\n[lead_pool]\nlive = %s\n" % raw)
                self.assertEqual(config.lead_pool, 3)
                self.assertTrue(any("lead_pool" in problem for problem in config.problems), config.problems)

    def test_missing_table_and_direct_construction_use_the_default(self):
        config = guardian.GuardianConfig(roster=_roster(testing=0), leads=_leads())
        self.assertEqual(config.lead_pool, 2, "count 0 on lead-testing: the default pool is 1 + 1 + 0")
        self.assertEqual(guardian.GuardianConfig().lead_pool, 0, "no leads, no pool")


# ---------------------------------------------------------------- launch
class PoolLaunchTest(PoolCase):
    def test_third_lead_row_waits_with_the_reason(self):
        self._lead_alive("content")
        self._lead_alive("design")
        self._queue([self._lead_row("testing", 1)])
        self._refill([TAB["content"], TAB["design"]])
        self.assertEqual(self.created, [])
        self.assertEqual(self.g.state.get("queueWait", {}).get("testing-b1"), "lead pool full (2 live)")

    def test_launches_after_one_lead_tab_closes(self):
        self._lead_alive("content")
        self._lead_alive("design")
        self._queue([self._lead_row("testing", 1)])
        self._refill([TAB["content"], TAB["design"]])
        self.assertEqual(self.created, [])
        self.now += 120
        self._refill([TAB["content"]])  # the design lead closed its batch
        self.assertEqual(self.created, ["LEAD-TESTING-B1: batch 1"])
        self.assertNotIn("testing-b1", self.g.state.get("queueWait", {}), "a launched row carries no wait reason")

    def test_a_producer_row_on_a_free_seat_is_never_held(self):
        self._lead_alive("content")
        self._lead_alive("design")
        self._queue([self._lead_row("testing", 1),
                     {"id": "p-1", "seat": "sonnet-sub-medium", "title": "P-ROW: producer work"}])
        self._refill([TAB["content"], TAB["design"]])
        self.assertEqual(self.created, ["P-ROW: producer work"])
        self.assertNotIn("p-1", self.g.state.get("queueWait", {}))

    def test_two_lead_rows_of_one_lane_never_both_launch(self):
        self._queue([self._lead_row("content", 1), self._lead_row("content", 2)])
        self._refill([])
        self.now += 120
        self._refill([])
        self.assertEqual(self.created, ["LEAD-CONTENT-B1: batch 1"], "lead-content has one seat: one lead tab")

    def test_leads_off_means_no_lead_launches(self):
        with open(os.path.join(self.runtime, "leads.json"), "w", encoding="utf-8") as stream:
            json.dump({"enabled": False}, stream)
        self._queue([self._lead_row("testing", 1), self._lead_row("design", 1)])
        self._refill([])
        self.assertEqual(self.created, [])


class PoolZeroSeatTest(PoolCase):
    pool = 3

    def roster(self):
        return _roster(testing=0)

    def test_a_lead_seat_at_count_zero_still_never_launches(self):
        """The pool is a cap on top of the seat counts, never a reason to open a seat the Producer switched off."""
        self._queue([self._lead_row("testing", 1)])
        self._refill([])
        self.assertEqual(self.created, [])


# ---------------------------------------------------------------- dry lane
class DryLaneTest(PoolCase):
    def setUp(self):
        super().setUp()
        self._lead_alive("design")
        self._queue([self._lead_row("testing", 1), self._lead_row("content", 3)])
        self.g.changed_at["term_ld"] = self.now - guardian.LEAD_IDLE_SECONDS - 1
        self.g.screens["term_ld"] = guardian._screen_digest(IDLE_SCREEN)

    def _step(self, others=None):
        self.g._lead_step([TAB["design"]] if others is None else others, self.now)

    def _walk(self, seconds, others=None):
        """Ticks of 60 s; the lead screen does not change (the fake does not echo typed text)."""
        end = self.now + seconds
        while self.now < end:
            self._step(others)
            self.now += 60
        self._step(others)

    def _lane_worker_live(self):
        with open(os.path.join(self.runtime, "worker-launches.jsonl"), "a", encoding="utf-8") as stream:
            stream.write(json.dumps({"ok": True, "route": "sonnet-sub-medium", "handle": "term_w", "task": "w"}) + "\n")
        self.g.state["queue"]["d-1"] = {"status": "launched", "task": "w", "seat": "sonnet-sub-medium",
                                        "handle": "term_w", "lead": "design", "zone": ["docs/design/d-1"]}

    def test_incident_after_1200_s_idle_after_the_nudge(self):
        self._step()
        self.assertTrue(any("nothing is running in your lane" in text for _h, text in self.typed), self.typed)
        self.assertNotIn("lead-lane-dry", self._incidents())
        self._walk(guardian.LEAD_SWITCH_IDLE_SECONDS - 120)
        self.assertNotIn("lead-lane-dry", self._incidents(), "not before LEAD_SWITCH_IDLE_SECONDS")
        self._walk(180)
        self.assertIn("lead-lane-dry", self._incidents())
        self.assertEqual(guardian.LEAD_SWITCH_IDLE_SECONDS, 1200.0)

    def test_none_while_a_lane_tab_is_live(self):
        self._lane_worker_live()
        self._walk(guardian.LEAD_SWITCH_IDLE_SECONDS + 600, [TAB["design"], WORKER])
        self.assertNotIn("lead-lane-dry", self._incidents())

    def test_none_with_unread_rows(self):
        with open(os.path.join(self.runtime, "mailbox", "actionable.jsonl"), "w", encoding="utf-8") as stream:
            stream.write(json.dumps({"line": 1, "id": "msg_1", "type": "worker_done", "lead": "design"}) + "\n")
        self._walk(guardian.LEAD_SWITCH_IDLE_SECONDS + 600)
        self.assertNotIn("lead-lane-dry", self._incidents())

    def test_none_while_the_lead_sleeps_on_a_limit(self):
        self._step()  # the idle nudge opens the episode
        self.g.state["sleeping"]["term_ld"] = {"kind": "lead", "wakeAt": self.now + 7200, "since": self.now}
        self.screens["term_ld"] = (LIMIT_SCREEN, "")
        self._walk(guardian.LEAD_SWITCH_IDLE_SECONDS + 600)
        self.assertNotIn("lead-lane-dry", self._incidents())

    def test_once_per_episode(self):
        self._walk(guardian.LEAD_SWITCH_IDLE_SECONDS * 3)
        self.assertEqual(self._incidents().count("lead-lane-dry"), 1)
        # A lane row appears and launches (the lead woke up): the episode ends ...
        self._lane_worker_live()
        self._walk(120, [TAB["design"], WORKER])
        del self.g.state["queue"]["d-1"]
        # ... and the next dry spell is a new episode with its own incident.
        self._walk(guardian.LEAD_SWITCH_IDLE_SECONDS + 600)
        self.assertEqual(self._incidents().count("lead-lane-dry"), 2)

    def test_the_producer_nudge_names_the_dry_lead_and_the_parked_lanes(self):
        self._walk(guardian.LEAD_SWITCH_IDLE_SECONDS + 120)
        text = self.g._nudge_text(self.g._seat_status([TAB["design"]]), [])
        self.assertIn("Lead design dry", text)
        self.assertIn("close its batch", text)
        self.assertIn("parked: content 1 lead rows, testing 1 lead rows", text)


# ---------------------------------------------------------------- start-prompt pointer
class PromptPointerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="leads-pool-prompt-")
        self.project = guardian.Path(self.tmp)
        roles = self.project / "work" / "agents" / "orca" / "roles"
        (roles / "practices").mkdir(parents=True)
        (roles / "ROLE_DISPATCH.md").write_text("# dispatch\n", encoding="utf-8")
        for role in ("engineering", "testing"):
            (roles / "practices" / (role + ".md")).write_text("Do the %s practice." % role, encoding="utf-8")
        self.roles = roles

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_lead_engineering_with_its_page_gets_the_pointer(self):
        (self.roles / "ENGINEERING_LEAD.md").write_text("# engineering lead\n", encoding="utf-8")
        self.assertEqual(guardian.lead_role_page(self.project, "lead-engineering"),
                         "work/agents/orca/roles/ENGINEERING_LEAD.md")
        prompt = guardian._practice_prompt(self.project, {}, "lead-engineering", "")
        self.assertTrue(prompt.endswith(" Follow work/agents/orca/roles/ENGINEERING_LEAD.md."), prompt)

    def test_without_the_page_there_is_no_pointer(self):
        self.assertEqual(guardian.lead_role_page(self.project, "lead-engineering"), "")
        self.assertEqual(guardian.lead_role_page(self.project, "sonnet-sub-medium"), "")
        prompt = guardian._practice_prompt(self.project, {}, "lead-engineering", "")
        self.assertNotIn("Follow ", prompt)
        self.assertNotIn("_LEAD.md", prompt)

    def test_lead_testing_text_is_unchanged(self):
        (self.roles / "TESTING_LEAD.md").write_text("# testing lead\n", encoding="utf-8")
        self.assertEqual(guardian.lead_role_page(self.project, "lead-testing"), "work/agents/orca/roles/TESTING_LEAD.md")
        self.assertEqual(guardian._practice_prompt(self.project, {}, "lead-testing", ""),
                         "Practice role (testing): Do the testing practice. Read work/agents/orca/roles/ROLE_DISPATCH.md"
                         " and put the selected practice, check and proof in each helper brief."
                         " Follow work/agents/orca/roles/TESTING_LEAD.md.")


# ---------------------------------------------------------------- status
class StatusLineTest(unittest.TestCase):
    def test_status_line_counts_live_leads_and_parked_lead_rows(self):
        config = guardian.GuardianConfig(roster=_roster(), leads=_leads(), lead_pool=2)
        state = {"queue": {
            "lead-content": {"status": "launched", "seat": "lead-content", "handle": "term_lc"},
            "lead-design": {"status": "launching", "seat": "lead-design"},
            "old-testing": {"status": "closed", "seat": "lead-testing", "handle": "term_old"},
            "w-1": {"status": "launched", "seat": "sonnet-sub-medium", "handle": "term_w", "lead": "content"},
        }}
        items = [{"id": "lead-content", "seat": "lead-content"}, {"id": "lead-design", "seat": "lead-design"},
                 {"id": "old-testing", "seat": "lead-testing"}, {"id": "testing-b2", "seat": "lead-testing"},
                 {"id": "content-b3", "seat": "lead-content"}, {"id": "p-1", "seat": "sonnet-sub-medium"}]
        self.assertEqual(guardian.lead_pool_status_line(config, state, items),
                         "leads: 2/2 live (content, design); parked lead rows: content 1, testing 1")


if __name__ == "__main__":
    unittest.main()
