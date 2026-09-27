from __future__ import annotations

import platform
import unittest
from unittest.mock import patch

from salamanda.config import NodeConfig
from salamanda import multinode


class MultiNodeCapacityTests(unittest.TestCase):
    def test_ram_and_vram_reservations_are_not_double_subtracted_from_live_free(self):
        actual_os = platform.system().lower()
        if actual_os.startswith("win"):
            expected_os = "windows"
        elif actual_os.startswith("linux"):
            expected_os = "linux"
        else:
            expected_os = actual_os
        node = NodeConfig(
            id="node",
            mode="local",
            os=expected_os,
            capabilities=("cpu", "cuda"),
            cpu_cores=12,
            ram_mb=32768,
            reserve_ram_mb=4096,
            gpu=True,
            vram_mb=8192,
            gpu_slots=1,
        )
        reservations = {
            "job": {"cpu": 2, "ram": 8192, "vram": 4096, "gpu_slots": 1}
        }
        with patch.object(multinode, "_memory_info_mb", return_value=(32768, 20000)), patch.object(
            multinode, "_nvidia_memory_mb", return_value=(True, 8192, 4096)
        ):
            health = multinode.detect_local_health(node, reservations)
        # RAM = min(configured 32768-4096-8192=20480,
        #           live 20000-4096=15904) = 15904, not 7712/11808 from double subtraction.
        self.assertEqual(health.available_ram_mb, 15904)
        # VRAM = min(configured 8192-4096, live free 4096) = 4096.
        self.assertEqual(health.available_vram_mb, 4096)
        self.assertEqual(health.available_cpu_cores, 10)
        self.assertEqual(health.available_gpu_slots, 0)

    def test_local_runtime_os_mismatch_fails_node_closed(self):
        actual = multinode._normal_os()
        wrong = "windows" if actual != "windows" else "linux"
        node = NodeConfig(id="bad-local", mode="local", os=wrong, cpu_cores=4, ram_mb=8192)
        with patch.object(multinode, "_memory_info_mb", return_value=(8192, 8192)), patch.object(
            multinode, "_nvidia_memory_mb", return_value=(False, 0, 0)
        ):
            health = multinode.detect_local_health(node, {})
        self.assertFalse(health.online)
        self.assertIn("configured os=", health.detail or "")


if __name__ == "__main__":
    unittest.main()
