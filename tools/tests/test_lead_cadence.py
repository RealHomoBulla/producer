import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import lead_cadence as cadence
import guardian

class CadenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / ".runtime").mkdir()
        (self.root / "template.md").write_text("date={date} batch={batch}")
        self.config = {"lanes": [{"lane": "testing", "time": "01:00", "template": "template.md"}]}
        self.write(".runtime/lead_cadence.json", self.config)
        self.rows = []
    def write(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))
    def run_at(self, day=26, hour=2):
        def enqueue(row):
            self.rows.append(row)
            return True
        return cadence.run_once(self.root, dt.datetime(2026, 11, day, hour, tzinfo=dt.timezone.utc), enqueue=enqueue)
    def test_due_and_once_daily(self):
        self.run_at()
        self.assertEqual(len(self.rows), 1)
        self.assertEqual((self.root / self.rows[0]["brief"]).read_text(), "date=2026-11-26 batch=1")
        self.run_at()
        self.assertEqual(len(self.rows), 1)
    def test_not_due(self):
        self.run_at(hour=0)
        self.assertEqual(self.rows, [])
    def test_already_queued(self):
        path = self.root / "work/agents/registers/WORKER_QUEUE.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"id": "existing", "seat": "lead-testing", "lead": "testing"}) + "\n")
        self.run_at()
        self.assertEqual(self.rows, [])
    def test_lane_off(self):
        self.write(".runtime/leads.json", {"lanes": {"testing": False}})
        self.run_at()
        self.assertEqual(self.rows, [])
    def test_continuous_waits_for_close_then_next_day(self):
        self.config["lanes"][0]["time"] = "continuous"
        self.write(".runtime/lead_cadence.json", self.config)
        path = self.root / "work/agents/registers/WORKER_QUEUE.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"id": "previous", "seat": "lead-testing"}) + "\n")
        self.run_at()
        self.assertEqual(self.rows, [])
        self.write(".runtime/guardian-state.json", {"queue": {"previous": {"status": "closed"}}})
        self.run_at()
        self.assertEqual(len(self.rows), 1)
        self.assertIn("batch-2", self.rows[0]["id"])

    def test_continuous_does_not_replace_failed_batch(self):
        self.config["lanes"][0]["time"] = "continuous"
        self.write(".runtime/lead_cadence.json", self.config)
        path = self.root / "work/agents/registers/WORKER_QUEUE.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"id": "previous", "seat": "lead-testing"}) + "\n")
        self.write(".runtime/guardian-state.json", {"queue": {"previous": {"status": "failed"}}})
        self.run_at()
        self.assertEqual(self.rows, [])

    def test_real_queue_writer_and_lead_guard(self):
        config = guardian.load_config()
        if not any(lead.name == "testing" for lead in config.leads):
            self.skipTest("needs a configured [[leads]] row named testing")
        with patch.object(guardian.paths, "PROJECT", self.root), \
             patch.object(guardian, "runtime_dir", return_value=self.root / ".runtime"), \
             patch.object(guardian, "load_config", return_value=config), \
             patch.dict("os.environ", {"ORCA_TERMINAL_HANDLE": ""}):
            now = dt.datetime(2026, 11, 26, 2, tzinfo=dt.timezone.utc)
            self.assertEqual(cadence.run_once(self.root, now), 1)
            self.assertEqual(cadence.run_once(self.root, now), 0)
        rows = cadence.queue_rows(self.root / guardian.WORKER_QUEUE)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["seat"], rows[0]["lead"]), ("lead-testing", "testing"))
        self.assertTrue(guardian.queue_add_problem(rows[0], [], {}, config, caller_lead="testing"))

if __name__ == "__main__": unittest.main()
