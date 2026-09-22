from pathlib import Path
import tempfile
import unittest

from salamanda.task import parse_task


class TaskParseTests(unittest.TestCase):
    def test_parse_task(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "T.md"
            p.write_text(
                """+++
id = "ABC-001"
status = "pending"
timeout_minutes = 5
allowed_paths = ["src/**"]
test_commands = ["python -m unittest"]

[[steps]]
id = "prepare"
argv = ["python3", "-c", "print('ok')"]
cwd = "."
idempotent = true
max_attempts = 2
success_exit_codes = [0, 2]

[[steps]]
id = "verify"
argv = ["python3", "-c", "print('verify')"]
depends_on = ["prepare"]
resource_group = "cpu-light"
when = { step = "prepare", exit_codes = [0, 2] }
+++
# Goal
Do it.
""",
                encoding="utf-8",
            )
            t = parse_task(p)
            self.assertEqual(t.id, "ABC-001")
            self.assertTrue(t.is_pending)
            self.assertEqual(t.execution_mode, "steps")
            self.assertEqual(t.result_branch, "agent/ABC-001")
            self.assertEqual(t.allowed_paths, ("src/**",))
            self.assertEqual([step.id for step in t.steps], ["prepare", "verify"])
            self.assertEqual(t.steps[1].depends_on, ("prepare",))
            self.assertEqual(t.steps[1].when_step, "prepare")
            self.assertEqual(t.steps[1].when_exit_codes, (0, 2))
            self.assertTrue(t.steps[0].idempotent)
            self.assertEqual(t.steps[0].max_attempts, 2)
            self.assertEqual(t.steps[0].success_exit_codes, (0, 2))
            self.assertIn("# Goal", t.body)

    def test_reject_invalid_id(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "T.md"
            p.write_text(
                '+++\nid = "x"\nallowed_paths=["**"]\n+++\nbody\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                parse_task(p)

    def test_reject_step_cycle_and_unsafe_cwd(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            cycle = root / "cycle.md"
            cycle.write_text(
                """+++
id = "TASK-CYCLE"
allowed_paths = ["**"]

[[steps]]
id = "a"
argv = ["true"]
depends_on = ["b"]

[[steps]]
id = "b"
argv = ["true"]
depends_on = ["a"]
+++
body
""",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "cycle"):
                parse_task(cycle)

            unsafe = root / "unsafe.md"
            unsafe.write_text(
                """+++
id = "TASK-UNSAFE"
allowed_paths = ["**"]

[[steps]]
id = "a"
argv = ["true"]
cwd = "../outside"
+++
body
""",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "safe relative path"):
                parse_task(unsafe)


if __name__ == "__main__":
    unittest.main()
