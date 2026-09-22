from pathlib import Path
import tempfile
import unittest

from salamanda.state import StateDB


class StateTests(unittest.TestCase):
    def test_changed_spec_requeues_nonrunning_task(self):
        with tempfile.TemporaryDirectory() as td:
            db = StateDB(Path(td) / "state.db")
            try:
                r = db.upsert_discovered("r", "TASK-1", "aaa", "agent/TASK-1")
                self.assertEqual(r.status, "pending")
                db.mark_running("r", "TASK-1")
                db.mark_failed("r", "TASK-1", "oops", None)
                r2 = db.upsert_discovered("r", "TASK-1", "bbb", "agent/TASK-1")
                self.assertEqual(r2.status, "pending")
                self.assertEqual(r2.attempts, 0)
            finally:
                db.close()

    def test_recover_running_after_restart(self):
        with tempfile.TemporaryDirectory() as td:
            db = StateDB(Path(td) / "state.db")
            try:
                db.upsert_discovered("r", "TASK-2", "aaa", "agent/TASK-2")
                db.mark_running("r", "TASK-2")
                self.assertEqual(db.recover_running(), 1)
                row = db.get_task("r", "TASK-2")
                self.assertEqual(row.status, "retry")
                self.assertEqual(row.next_retry_at, 0)
                self.assertIn("controller restarted", row.last_error or "")
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
