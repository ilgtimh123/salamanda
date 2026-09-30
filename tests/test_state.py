from pathlib import Path
import tempfile
import unittest

from salamanda.state import StateDB


class StateTests(unittest.TestCase):
    def test_changed_spec_is_rejected_as_immutable_id_conflict(self):
        with tempfile.TemporaryDirectory() as td:
            db = StateDB(Path(td) / "state.db")
            try:
                r = db.upsert_discovered("r", "TASK-1", "aaa", "agent/TASK-1")
                self.assertEqual(r.status, "pending")
                db.sync_steps("r", "TASK-1", ("one",))
                r2 = db.upsert_discovered("r", "TASK-1", "bbb", "agent/TASK-1")
                self.assertEqual(r2.status, "spec_conflict")
                self.assertEqual(r2.spec_hash, "aaa")
                self.assertIn("immutable task identity", r2.last_error or "")
                self.assertEqual(
                    [row.step_id for row in db.list_steps("r", "TASK-1")],
                    ["one"],
                )
            finally:
                db.close()

    def test_changed_git_task_does_not_replace_running_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            db = StateDB(Path(td) / "state.db")
            try:
                db.upsert_discovered(
                    "r", "TASK-RUN", "original", "agent/TASK-RUN"
                )
                db.sync_steps("r", "TASK-RUN", ("one",))
                self.assertEqual(
                    db.claim_task("r", "TASK-RUN", 3),
                    1,
                )
                db.mark_step_running("r", "TASK-RUN", "one", "unit-one")

                row = db.upsert_discovered(
                    "r", "TASK-RUN", "modified", "agent/TASK-RUN"
                )
                self.assertEqual(row.status, "running")
                self.assertEqual(row.spec_hash, "original")
                self.assertIn(
                    "immutable task identity violation",
                    row.last_error or "",
                )
                self.assertEqual(
                    db.get_step("r", "TASK-RUN", "one").status,
                    "running",
                )
            finally:
                db.close()

    def test_completed_task_identity_mismatch_is_durable_but_not_runnable(self):
        with tempfile.TemporaryDirectory() as td:
            db = StateDB(Path(td) / "state.db")
            try:
                db.upsert_discovered(
                    "r",
                    "TASK-DONE",
                    "original",
                    "agent/TASK-DONE",
                    source_sha="a" * 40,
                    source_path=".agent/tasks/TASK-DONE.md",
                )
                db.sync_steps("r", "TASK-DONE", ("one",))
                db.mark_completed("r", "TASK-DONE", "agent/TASK-DONE")

                row = db.upsert_discovered(
                    "r",
                    "TASK-DONE",
                    "modified",
                    "agent/TASK-DONE",
                    source_sha="b" * 40,
                    source_path=".agent/tasks/TASK-DONE.md",
                )

                self.assertEqual(row.status, "completed")
                self.assertEqual(row.spec_hash, "original")
                self.assertEqual(row.rejection_stage, "immutable_identity")
                self.assertEqual(row.rejection_error_class, "SpecHashMismatch")
                self.assertEqual(row.retriable, 0)
                self.assertIn("post-completion identity mismatch", row.last_error or "")
                self.assertEqual(db.list_ready(3), [])
                self.assertIsNone(db.claim_task("r", "TASK-DONE", 3))
                self.assertEqual(
                    [step.step_id for step in db.list_steps("r", "TASK-DONE")],
                    ["one"],
                )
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

    def test_claim_task_is_atomic_and_only_happens_once(self):
        with tempfile.TemporaryDirectory() as td:
            db = StateDB(Path(td) / "state.db")
            try:
                db.upsert_discovered("r", "TASK-C", "aaa", "agent/TASK-C")
                self.assertEqual(db.claim_task("r", "TASK-C", 3), 1)
                self.assertIsNone(db.claim_task("r", "TASK-C", 3))
                row = db.get_task("r", "TASK-C")
                self.assertEqual(row.status, "running")
                self.assertEqual(row.attempts, 1)
                self.assertEqual(
                    db.get_lifecycle("r", "TASK-C")["lifecycle_stage"],
                    "QUEUED",
                )
            finally:
                db.close()

    def test_lifecycle_and_status_publication_failure_are_durable(self):
        with tempfile.TemporaryDirectory() as td:
            db = StateDB(Path(td) / "state.db")
            try:
                db.upsert_discovered("r", "TASK-LIFE", "aaa", "agent/TASK-LIFE")
                db.mark_lifecycle("r", "TASK-LIFE", "DISPATCHED", "worker submitted")
                db.mark_status_publication_failed(
                    "r",
                    "TASK-LIFE",
                    "RuntimeError",
                    "push rejected",
                )
                lifecycle = db.get_lifecycle("r", "TASK-LIFE")
                self.assertEqual(lifecycle["lifecycle_stage"], "DISPATCHED")
                self.assertEqual(lifecycle["status_publication_status"], "failed")
                self.assertEqual(lifecycle["status_publication_error_class"], "RuntimeError")
                self.assertIn("push rejected", lifecycle["status_publication_error"])

                db.clear_status_publication_error("r", "TASK-LIFE")
                cleared = db.get_lifecycle("r", "TASK-LIFE")
                self.assertEqual(cleared["status_publication_status"], "ok")
                self.assertIsNone(cleared["status_publication_error"])
            finally:
                db.close()

    def test_priority_orders_ready_tasks(self):
        with tempfile.TemporaryDirectory() as td:
            db = StateDB(Path(td) / "state.db")
            try:
                db.upsert_discovered(
                    "r", "TASK-LOW", "aaa", "agent/TASK-LOW", priority=10
                )
                db.upsert_discovered(
                    "r", "TASK-HIGH", "bbb", "agent/TASK-HIGH", priority=100
                )
                ready = db.list_ready(3)
                self.assertEqual(
                    [row.task_id for row in ready],
                    ["TASK-HIGH", "TASK-LOW"],
                )
            finally:
                db.close()

    def test_deferred_running_plan_is_hidden_until_retry_time(self):
        with tempfile.TemporaryDirectory() as td:
            db = StateDB(Path(td) / "state.db")
            try:
                db.upsert_discovered(
                    "r", "TASK-DEFER", "aaa", "agent/TASK-DEFER"
                )
                db.sync_steps("r", "TASK-DEFER", ("retry",))
                self.assertEqual(db.claim_task("r", "TASK-DEFER", 3), 1)
                db.mark_step_running("r", "TASK-DEFER", "retry")
                db.mark_step_pending("r", "TASK-DEFER", "first failure")
                db.defer_running_plan(
                    "r",
                    "TASK-DEFER",
                    3600,
                    "retry later",
                )
                row = db.get_task("r", "TASK-DEFER")
                self.assertEqual(row.status, "running")
                self.assertGreater(row.next_retry_at, 0)
                self.assertEqual(db.list_recoverable_plans(), [])
                db.defer_running_plan(
                    "r",
                    "TASK-DEFER",
                    0,
                    "retry now",
                )
                self.assertEqual(
                    [row.task_id for row in db.list_recoverable_plans()],
                    ["TASK-DEFER"],
                )
            finally:
                db.close()

    def test_publish_pending_is_recoverable_without_reclaiming_task(self):
        with tempfile.TemporaryDirectory() as td:
            db = StateDB(Path(td) / "state.db")
            try:
                db.upsert_discovered(
                    "r", "TASK-PUB", "aaa", "agent/TASK-PUB"
                )
                db.sync_steps("r", "TASK-PUB", ("one",))
                self.assertEqual(db.claim_task("r", "TASK-PUB", 3), 1)
                db.mark_step_running("r", "TASK-PUB", "one")
                db.mark_step_succeeded("r", "TASK-PUB", "one")
                db.mark_publish_pending("r", "TASK-PUB", retry_after=0)
                rows = db.list_recoverable_plans()
                self.assertEqual(
                    [(row.task_id, row.status) for row in rows],
                    [("TASK-PUB", "publish_pending")],
                )
                self.assertIsNone(db.claim_task("r", "TASK-PUB", 3))
                self.assertEqual(db.get_task("r", "TASK-PUB").attempts, 1)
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
