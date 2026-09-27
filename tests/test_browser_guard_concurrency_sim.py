from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


class BrowserGuardConcurrencySimulationTests(unittest.TestCase):
    def test_shared_state_updates_are_serialized(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is unavailable")
        proc = subprocess.run(
            [node, str(ROOT / "tests" / "browser_guard_concurrency_sim.mjs")],
            cwd=ROOT,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("browser guard concurrency simulation: PASS", proc.stdout)


if __name__ == "__main__":
    unittest.main()
