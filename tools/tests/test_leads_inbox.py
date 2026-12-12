# -*- coding: utf-8 -*-
from __future__ import print_function

import importlib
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

QUEUE_STATE = {
    "c-1": {"status": "launched", "task": "task_c1", "seat": "sonnet-sub-medium", "lead": "content"},
    "d-1": {"status": "closed", "task": "task_d1", "seat": "sonnet-sub-medium", "lead": "design"},
    "p-1": {"status": "launched", "task": "task_p1", "seat": "luna", "lead": ""},
    "old": {"status": "closed", "task": "task_old", "seat": "luna"},
    "lead-b1": {"status": "launched", "task": "task_lead", "seat": "lead-content", "lead": ""},
}


def _msg(msg_id, task, kind="worker_done"):
    return {"id": msg_id, "type": kind, "from": "term_x", "subject": "s", "body": "b",
            "payload": {"taskId": task, "dispatchId": "ctx_" + msg_id}}


def _row(line, lane, msg_id=None):
    return {"line": line, "id": msg_id or "msg_%d" % line, "type": "worker_done", "lead": lane}


class LeadModuleCase(unittest.TestCase):
    def setUp(self):
        self.lead = importlib.import_module("lead")  # ImportError = RED: tools/lead.py does not exist yet
        self.tmp = tempfile.mkdtemp(prefix="leads-inbox-")

    def tearDown(self):
        shutil.rmtree(getattr(self, "tmp", ""), ignore_errors=True)


class TagTest(LeadModuleCase):
    def test_worker_done_of_a_lane_row_is_tagged(self):
        self.assertEqual(self.lead.tag_for(_msg("m1", "task_c1"), QUEUE_STATE), "content")
        self.assertEqual(self.lead.tag_for(_msg("m2", "task_d1"), QUEUE_STATE), "design")

    def test_producer_rows_and_old_records_are_not_tagged(self):
        self.assertEqual(self.lead.tag_for(_msg("m1", "task_p1"), QUEUE_STATE), "")
        self.assertEqual(self.lead.tag_for(_msg("m2", "task_old"), QUEUE_STATE), "")
        self.assertEqual(self.lead.tag_for(_msg("m3", "task_unknown"), QUEUE_STATE), "")

    def test_the_leads_own_batch_delivery_goes_to_the_producer(self):
        """A lead reports UP with one worker_done per batch: that one is never routed back to a lane."""
        self.assertEqual(self.lead.tag_for(_msg("m1", "task_lead"), QUEUE_STATE), "")

    def test_questions_and_escalations_stay_with_the_producer(self):
        for kind in ("question", "escalation", "status", "ask"):
            self.assertEqual(self.lead.tag_for(_msg("m1", "task_c1", kind), QUEUE_STATE), "", kind)

    def test_payload_as_a_json_string_or_missing_is_tolerated(self):
        message = _msg("m1", "task_c1")
        message["payload"] = json.dumps(message["payload"])
        self.assertEqual(self.lead.tag_for(message, QUEUE_STATE), "content")
        self.assertEqual(self.lead.tag_for({"id": "m2", "type": "worker_done"}, QUEUE_STATE), "")
        self.assertEqual(self.lead.tag_for(_msg("m3", "task_c1"), {"c-1": "garbage"}), "")


class OwnerTest(LeadModuleCase):
    def test_live_lane_owns_its_row(self):
        self.assertEqual(self.lead.owner(_row(10, "content"), {"content"}, {"content": 4}), "content")

    def test_row_of_a_dead_or_switched_off_lane_falls_to_the_producer(self):
        self.assertEqual(self.lead.owner(_row(10, "content"), set(), {"content": 4}), "")
        self.assertEqual(self.lead.owner(_row(10, "content"), {"design"}, {}), "")

    def test_row_the_lead_already_acked_stays_the_leads(self):
        """Accepted before the lead died: it will be in the batch report, the Producer must not accept it twice."""
        self.assertEqual(self.lead.owner(_row(3, "content"), set(), {"content": 4}), "content")
        self.assertEqual(self.lead.owner(_row(4, "content"), set(), {"content": 4}), "content")

    def test_untagged_row_is_the_producers(self):
        self.assertEqual(self.lead.owner({"line": 9, "id": "m", "type": "worker_done"}, {"content"}, {}), "")
        self.assertEqual(self.lead.owner(_row(9, ""), {"content"}, {}), "")

    def test_producer_rows_keep_order_and_drop_only_lane_owned(self):
        rows = [_row(1, ""), _row(2, "content"), _row(3, "design"), _row(4, "content"), _row(5, "")]
        seen = self.lead.producer_rows(rows, {"content"}, {"content": 0, "design": 0})
        self.assertEqual([row["line"] for row in seen], [1, 3, 5])

    def test_unread_is_the_lane_after_its_cursor(self):
        rows = [_row(1, "content"), _row(2, "design"), _row(3, "content"), _row(4, ""), _row(5, "content")]
        self.assertEqual([row["line"] for row in self.lead.unread(rows, "content", 1)], [3, 5])
        self.assertEqual(self.lead.unread(rows, "content", 5), [])
        self.assertEqual([row["line"] for row in self.lead.unread(rows, "design", 0)], [2])


class CursorTest(LeadModuleCase):
    def test_missing_cursor_reads_zero(self):
        self.assertEqual(self.lead.read_cursor(self.tmp, "content"), 0)

    def test_roundtrip_and_file_shape(self):
        self.lead.write_cursor(self.tmp, "content", 7, "msg_7")
        self.assertEqual(self.lead.read_cursor(self.tmp, "content"), 7)
        with open(os.path.join(self.tmp, "leads", "content.cursor"), encoding="utf-8") as stream:
            self.assertEqual(stream.read().split(), ["7", "msg_7"])
        self.assertEqual(self.lead.read_cursor(self.tmp, "design"), 0, "one cursor per lane")

    def test_cursor_never_moves_backwards(self):
        self.lead.write_cursor(self.tmp, "content", 7, "msg_7")
        with self.assertRaises(ValueError):
            self.lead.write_cursor(self.tmp, "content", 5, "msg_5")
        self.assertEqual(self.lead.read_cursor(self.tmp, "content"), 7)

    def test_garbage_cursor_reads_zero(self):
        os.makedirs(os.path.join(self.tmp, "leads"))
        with open(os.path.join(self.tmp, "leads", "content.cursor"), "w", encoding="utf-8") as stream:
            stream.write("not a number\n")
        self.assertEqual(self.lead.read_cursor(self.tmp, "content"), 0)


class DrainerTagTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="leads-drain-")
        self.log = os.path.join(self.tmp, "actionable.jsonl")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_append_writes_the_lane_tag(self):
        import drain_mailbox
        lanes = {"m1": "content", "m2": ""}
        rows = drain_mailbox.append_actionable(self.log, None, [_msg("m1", "task_c1"), _msg("m2", "task_p1")],
                                               run="run_test", tagger=lambda message: lanes[message["id"]])
        self.assertEqual([row.get("lead") for row in rows], ["content", ""])
        with open(self.log, encoding="utf-8") as stream:
            on_disk = [json.loads(line) for line in stream]
        self.assertEqual([row.get("lead") for row in on_disk], ["content", ""])
        self.assertEqual([row["line"] for row in on_disk], [1, 2])

    def test_a_tagger_that_raises_never_loses_the_delivery(self):
        import drain_mailbox

        def broken(message):
            raise RuntimeError("guardian-state.json unreadable")

        rows = drain_mailbox.append_actionable(self.log, None, [_msg("m1", "task_c1")], run="run_test", tagger=broken)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].get("lead"), "", "an untaggable delivery is the Producer's — logged, never dropped")

    def test_without_a_tagger_rows_are_untagged_as_today(self):
        import drain_mailbox
        rows = drain_mailbox.append_actionable(self.log, None, [_msg("m1", "task_c1")], run="run_test")
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0].get("lead"))


if __name__ == "__main__":
    unittest.main()
