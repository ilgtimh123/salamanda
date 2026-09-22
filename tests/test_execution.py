from pathlib import Path
import tempfile
import unittest

from salamanda.config import ExecutionConfig, RuntimeProfile
from salamanda.executor import SystemdUserExecutor, build_environment
from salamanda.resource import ResourceManager


class ExecutionTests(unittest.TestCase):
    def test_runtime_profile_builds_environment_without_git_secrets(self):
        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / "runtime.env"
            env_file.write_text(
                "TOKEN=local-only\nexport MODE=prod\n",
                encoding="utf-8",
            )
            profile = RuntimeProfile(
                name="demo",
                path_prepend=("/opt/demo/bin",),
                environment=(("STATIC", "yes"),),
                env_file=env_file,
            )
            env = build_environment(
                profile,
                {"SALAMANDA_TASK_ID": "TASK-1"},
                base={"PATH": "/usr/bin"},
            )
            self.assertEqual(env["PATH"], "/opt/demo/bin:/usr/bin")
            self.assertEqual(env["TOKEN"], "local-only")
            self.assertEqual(env["MODE"], "prod")
            self.assertEqual(env["STATIC"], "yes")
            self.assertEqual(env["SALAMANDA_TASK_ID"], "TASK-1")

    def test_systemd_unit_name_is_deterministic_and_safe(self):
        one = SystemdUserExecutor.make_unit_name(
            "AI-comment",
            "TASK/unsafe chars",
            "step:1",
            2,
        )
        two = SystemdUserExecutor.make_unit_name(
            "AI-comment",
            "TASK/unsafe chars",
            "step:1",
            2,
        )
        self.assertEqual(one, two)
        self.assertTrue(one.startswith("salamanda-"))
        self.assertTrue(one.endswith(".service"))
        self.assertNotIn("/", one)
        self.assertNotIn(":", one)
        self.assertLess(len(one), 220)

    def test_resource_manager_enforces_named_group_count(self):
        cfg = ExecutionConfig(
            backend="direct",
            resource_groups=(("default", 2), ("cpu-heavy", 1)),
        )
        manager = ResourceManager(cfg)
        self.assertEqual(manager.snapshot(), {})
        with manager.acquire("cpu-heavy"):
            self.assertEqual(manager.snapshot(), {"cpu-heavy": 1})
        self.assertEqual(manager.snapshot(), {})


if __name__ == "__main__":
    unittest.main()
