from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from salamanda.policy_guard import validate_managed_task_safety


def write_task(path: Path, *, authorized: bool = False) -> None:
    extra = (
        'destructive_authorized = true\n'
        'recovery_plan = "Restore the repository worktree from the pinned Git commit and verified backup."\n'
        if authorized
        else ""
    )
    path.write_text(
        "+++\n"
        "id = \"TASK-001\"\n"
        "[policy]\n"
        "acknowledged = true\n"
        f"{extra}"
        "+++\n",
        encoding="utf-8",
    )


class ManagedPolicyGuardTests(unittest.TestCase):
    def test_split_rm_flags_are_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "task.md"
            write_task(path)
            task = SimpleNamespace(
                allowed_paths=("build/**",),
                steps=(SimpleNamespace(argv=("rm", "-r", "-f", "build/cache")),),
            )
            with self.assertRaisesRegex(ValueError, "destructive command"):
                validate_managed_task_safety(path, task)

    def test_authorized_destructive_step_requires_and_accepts_recovery_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "task.md"
            write_task(path, authorized=True)
            task = SimpleNamespace(
                allowed_paths=("build/**",),
                steps=(SimpleNamespace(argv=("rm", "-r", "-f", "build/cache")),),
            )
            validate_managed_task_safety(path, task)

    def test_allowed_paths_cannot_escape_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "task.md"
            write_task(path)
            task = SimpleNamespace(
                allowed_paths=("../outside/**",),
                steps=(SimpleNamespace(argv=("python3", "-c", "print(1)")),),
            )
            with self.assertRaisesRegex(ValueError, "inside the repository"):
                validate_managed_task_safety(path, task)


if __name__ == "__main__":
    unittest.main()
