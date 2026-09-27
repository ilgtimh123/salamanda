from __future__ import annotations

from pathlib import Path
import unittest


class WindowsNodeImportBoundaryTests(unittest.TestCase):
    def test_cli_does_not_import_linux_controller_at_module_scope(self):
        source = (Path(__file__).parents[1] / "src" / "salamanda" / "cli.py").read_text(
            encoding="utf-8"
        )
        prefix = source.split("def main()", 1)[0]
        self.assertNotIn("managed_controller_v062", prefix)
        self.assertIn("if args.command == \"node-agent\"", source)
        self.assertIn("from .managed_controller_v062 import ManagedController", source)

    def test_node_agent_modules_do_not_import_controller_or_fcntl(self):
        root = Path(__file__).parents[1] / "src" / "salamanda"
        combined = "\n".join(
            (root / name).read_text(encoding="utf-8")
            for name in ("remote_node.py", "remote_job_runner.py", "multinode.py")
        )
        self.assertNotIn("import fcntl", combined)
        self.assertNotIn("managed_controller", combined)


if __name__ == "__main__":
    unittest.main()
