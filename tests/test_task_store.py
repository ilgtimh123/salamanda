from pathlib import Path
import tempfile
import unittest

from salamanda.task import parse_task
from salamanda.task_store import TaskStore


class TaskStoreTests(unittest.TestCase):
    def test_snapshot_survives_original_task_removal(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "source.md"
            source.write_text(
                "+++\nid = \"TASK-001\"\nallowed_paths=[\"**\"]\n"
                "[[steps]]\nid=\"one\"\nargv=[\"true\"]\n+++\nbody\n",
                encoding="utf-8",
            )
            task = parse_task(source)
            store = TaskStore(root / "store")
            stored_path = store.persist("demo", task)
            source.unlink()

            recovered = store.load("demo", task.id, task.spec_hash)
            self.assertIsNotNone(recovered)
            self.assertEqual(recovered.spec_hash, task.spec_hash)
            self.assertEqual(recovered.steps[0].id, "one")
            self.assertTrue(stored_path.exists())

    def test_snapshot_hash_conflict_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            first = root / "first.md"
            first.write_text(
                "+++\nid = \"TASK-001\"\nallowed_paths=[\"**\"]\n"
                "[[steps]]\nid=\"one\"\nargv=[\"true\"]\n+++\none\n",
                encoding="utf-8",
            )
            second = root / "second.md"
            second.write_text(
                "+++\nid = \"TASK-001\"\nallowed_paths=[\"**\"]\n"
                "[[steps]]\nid=\"one\"\nargv=[\"true\"]\n+++\ntwo\n",
                encoding="utf-8",
            )
            store = TaskStore(root / "store")
            store.persist("demo", parse_task(first))
            with self.assertRaisesRegex(RuntimeError, "snapshot conflict"):
                store.persist("demo", parse_task(second))


if __name__ == "__main__":
    unittest.main()
