from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SIM = ROOT / "tests" / "browser_worker_controller_runtime_sim.mjs"


class BrowserWorkerControllerRuntimeSimulationTests(unittest.TestCase):
    def test_mv3_worker_controller_runtime_simulation(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node.js is unavailable; MV3 runtime simulation requires node")

        completed = subprocess.run(
            [node, str(SIM)],
            cwd=ROOT,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=30,
            check=False,
        )
        self.assertEqual(
            completed.returncode,
            0,
            msg=f"MV3 runtime simulation failed:\n{completed.stdout}",
        )
        self.assertIn("runtime simulation: PASS", completed.stdout)


if __name__ == "__main__":
    unittest.main()
