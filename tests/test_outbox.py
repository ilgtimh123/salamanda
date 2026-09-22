from pathlib import Path
import tempfile
import unittest

from salamanda.outbox import Publication, ResultOutbox


class OutboxTests(unittest.TestCase):
    def test_stage_load_and_remove_publication(self):
        with tempfile.TemporaryDirectory() as td:
            outbox = ResultOutbox(Path(td) / "outbox")
            publication = Publication(
                final_status="completed",
                payload={"task_id": "TASK-1", "status": "completed"},
                summary="done\n",
                commit_message="task: done",
                preserve_worktree_changes=True,
            )
            path = outbox.stage("repo", "TASK-1", publication)
            self.assertTrue(path.exists())
            loaded = outbox.load("repo", "TASK-1")
            self.assertEqual(loaded, publication)
            self.assertEqual(loaded.publish_attempts, 0)
            self.assertEqual(
                outbox.record_publish_failure("repo", "TASK-1"),
                1,
            )
            self.assertEqual(
                outbox.load("repo", "TASK-1").publish_attempts,
                1,
            )
            outbox.remove("repo", "TASK-1")
            self.assertIsNone(outbox.load("repo", "TASK-1"))


if __name__ == "__main__":
    unittest.main()
