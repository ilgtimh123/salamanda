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
                db.sync_steps("r", "TASK-1", ("one",))
                db.mark_step_running("r", "TASK-1", "one")
                db.mark_step_succeeded("r", "TASK-1", "one")
                db.mark_running("r", "TASK-1")
                db.mark_failed("r", "TASK-1", "oops", None)
                r2 = db.upsert_discovered("r", "TASK-1", "bbb", "agent/TASK-1")
                self.assertEqual(r2.status, "pending")
                self.assertEqual(r2.attempts, 0)
                self.assertEqual(db.list_steps("r", "TASK-1"), [])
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

    def test_step_plan_running_state_is_preserved_for_reattach(self):
        with tempfile.TemporaryDirectory() as td:
            db = StateDB(Path(td) / "state.db")
            try:
                db.upsert_discovered("r", "TASK-R", "aaa", "agent/TASK-R")
                db.sync_steps("r", "TASK-R", ("long",))
                db.mark_running("r", "TASK-R")
                db.mark_step_running(
                    "r",
                    "TASK-R",
                    "long",
                    "salamanda-task-r-long.service",
                )
                self.assertEqual(db.recover_running(), 0)
                self.assertEqual(db.get_task("r", "TASK-R").status, "running")
                self.assertEqual(
                    db.get_step("r", "TASK-R", "long").status,
                    "running",
                )
                running = db.list_running_plans()
                self.assertEqual(
                    [(row.repo_id, row.task_id) for row in running],
                    [("r", "TASK-R")],
                )
            finally:
                db.close()

    def test_step_lifecycle_is_persisted(self):
        with tempfile.TemporaryDirectory() as td:
            db = StateDB(Path(td) / "state.db")
            try:
                db.upsert_discovered("r", "TASK-3", "aaa", "agent/TASK-3")
                db.sync_steps("r", "TASK-3", ("a", "b"))
                self.assertEqual(db.get_step("r", "TASK-3", "a").status, "pending")

                attempt = db.mark_step_running("r", "TASK-3", "a", "unit-a")
                self.assertEqual(attempt, 1)
                running = db.get_step("r", "TASK-3", "a")
                self.assertEqual(running.status, "running")
                self.assertEqual(running.unit_name, "unit-a")

                db.mark_step_succeeded("r", "TASK-3", "a")
                self.assertEqual(db.get_step("r", "TASK-3", "a").status, "succeeded")
                self.assertEqual(len(db.snapshot()["steps"]), 2)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
