from pathlib import Path
import tempfile
import unittest

from salamanda.task import parse_task


class TaskParseTests(unittest.TestCase):
    def test_parse_task(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "T.md"
            p.write_text(
                """+++\nid = "ABC-001"\nstatus = "pending"\ntimeout_minutes = 5\nallowed_paths = ["src/**"]\ntest_commands = ["python -m unittest"]\n+++\n# Goal\nDo it.\n""",
                encoding="utf-8",
            )
            t = parse_task(p)
            self.assertEqual(t.id, "ABC-001")
            self.assertTrue(t.is_pending)
            self.assertEqual(t.result_branch, "agent/ABC-001")
            self.assertEqual(t.allowed_paths, ("src/**",))
            self.assertIn("# Goal", t.body)

    def test_reject_invalid_id(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "T.md"
            p.write_text('+++\nid = "x"\nallowed_paths=["**"]\n+++\nbody\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                parse_task(p)


if __name__ == "__main__":
    unittest.main()
