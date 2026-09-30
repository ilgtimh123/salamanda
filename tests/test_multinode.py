from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import json
import os
import sys
import tempfile
import threading
import unittest
from urllib import error as urlerror
from urllib import request as urlrequest

from salamanda.config import ExecutionConfig, NodeConfig, RuntimeProfile, load_config
from salamanda.multinode import MultiNodeExecutor, NodeHealth, NodeScheduler, _normal_os
from salamanda.remote_node import NodeAgentServer, NodeAgentState
from salamanda.task import StepSpec
from salamanda import plan_worker


class MultiNodeSchedulerTests(unittest.TestCase):
    def setUp(self):
        NodeScheduler._reservations.clear()
        self.server = NodeConfig(
            id="server-linux",
            mode="local",
            os="linux",
            capabilities=("cpu", "network", "git"),
            cpu_cores=12,
            ram_mb=32768,
            reserve_ram_mb=4096,
            priority=20,
        )
        self.windows = NodeConfig(
            id="win-gpu",
            mode="remote-http",
            endpoint="http://127.0.0.1:9",
            token_env="SALAMANDA_TEST_NODE_TOKEN",
            os="windows",
            capabilities=("cpu", "cuda", "browser", "desktop"),
            cpu_cores=10,
            ram_mb=32768,
            reserve_ram_mb=8192,
            gpu=True,
            vram_mb=8192,
            gpu_slots=1,
            priority=10,
        )
        self.config = ExecutionConfig(nodes=(self.server, self.windows))

    def _health(self):
        return {
            "server-linux": NodeHealth(
                node_id="server-linux",
                mode="local",
                online=True,
                os="linux",
                capabilities=self.server.capabilities,
                cpu_cores=12,
                available_cpu_cores=10,
                ram_mb=32768,
                available_ram_mb=24000,
                gpu=False,
                vram_mb=0,
                available_vram_mb=0,
                gpu_slots=0,
                available_gpu_slots=0,
                active_jobs=1,
            ),
            "win-gpu": NodeHealth(
                node_id="win-gpu",
                mode="remote-http",
                online=True,
                os="windows",
                capabilities=self.windows.capabilities,
                cpu_cores=10,
                available_cpu_cores=8,
                ram_mb=32768,
                available_ram_mb=22000,
                gpu=True,
                vram_mb=8192,
                available_vram_mb=7600,
                gpu_slots=1,
                available_gpu_slots=1,
                active_jobs=0,
            ),
        }

    def test_gpu_profile_routes_only_to_windows_gpu(self):
        scheduler = NodeScheduler(self.config)
        health = self._health()
        scheduler.health = lambda node: health[node.id]
        profile = RuntimeProfile(
            name="gpu-win",
            placement="remote",
            node_os=("windows",),
            node_capabilities=("cuda",),
            min_cpu_cores=4,
            min_ram_mb=8192,
            requires_gpu=True,
            min_vram_mb=6144,
            gpu_slots=1,
            prefer_node="win-gpu",
        )
        ranked = scheduler.ranked(profile)
        self.assertEqual([item.node.id for item in ranked], ["win-gpu"])

    def test_cpu_profile_prefers_server_but_can_spill_to_windows(self):
        scheduler = NodeScheduler(self.config)
        health = self._health()
        scheduler.health = lambda node: health[node.id]
        profile = RuntimeProfile(
            name="cpu-any",
            placement="auto",
            node_capabilities=("cpu",),
            min_cpu_cores=2,
            min_ram_mb=2048,
            prefer_node="server-linux",
        )
        ranked = scheduler.ranked(profile)
        self.assertEqual(ranked[0].node.id, "server-linux")
        health["server-linux"] = replace(health["server-linux"], online=False)
        ranked = scheduler.ranked(profile)
        self.assertEqual(ranked[0].node.id, "win-gpu")

    def test_insufficient_vram_is_not_compatible(self):
        scheduler = NodeScheduler(self.config)
        health = self._health()
        health["win-gpu"] = replace(health["win-gpu"], available_vram_mb=3000)
        scheduler.health = lambda node: health[node.id]
        profile = RuntimeProfile(
            name="too-heavy",
            placement="remote",
            node_os=("windows",),
            node_capabilities=("cuda",),
            requires_gpu=True,
            min_vram_mb=6000,
            gpu_slots=1,
        )
        self.assertEqual(scheduler.ranked(profile), [])

    def test_strict_locality_fences_other_compatible_nodes(self):
        scheduler = NodeScheduler(self.config)
        health = self._health()
        scheduler.health = lambda node: health[node.id]
        profile = RuntimeProfile(
            name="data-on-win",
            placement="auto",
            node_capabilities=("cpu",),
            locality_nodes=("win-gpu",),
            strict_locality=True,
        )
        self.assertEqual([x.node.id for x in scheduler.ranked(profile)], ["win-gpu"])


class MultiNodeConfigTests(unittest.TestCase):
    def test_remote_windows_paths_are_not_resolved_on_linux_controller(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.toml"
            path.write_text(
                """
[controller]
workspace_root = "./work"

[execution]
backend = "direct"

[[nodes]]
id = "server"
mode = "local"
os = "linux"
capabilities = ["cpu"]

[[nodes]]
id = "win"
mode = "remote-http"
endpoint = "http://127.0.0.1:8781"
token_env = "SALAMANDA_TEST_NODE_TOKEN"
os = "windows"
capabilities = ["cpu", "cuda"]
gpu = true
vram_mb = 8192
gpu_slots = 1
work_root = "D:/salamanda-node"

[profiles.gpu]
placement = "remote"
node_os = ["windows"]
node_capabilities = ["cuda"]
requires_gpu = true
min_vram_mb = 4096
path_prepend = ["D:/AI/venv/Scripts"]
prefer_node = "win"

[[repos]]
id = "demo"
url = "https://github.com/example/demo.git"
""".strip()
                + "\n",
                encoding="utf-8",
            )
            cfg = load_config(path)
            self.assertEqual(cfg.profile("gpu").path_prepend, ("D:/AI/venv/Scripts",))
            self.assertEqual(cfg.execution.node("win").work_root, "D:/salamanda-node")


class _FakeState:
    def __init__(self):
        self.deferred = None
        self.task = SimpleNamespace(status="running")
        self.step = SimpleNamespace(
            status="pending",
            attempts=0,
            exit_code=None,
        )

    def get_task(self, repo_id, task_id):
        return self.task

    def get_step(self, repo_id, task_id, step_id):
        return self.step

    def defer_running_plan(self, repo_id, task_id, retry_after, reason):
        self.deferred = (repo_id, task_id, retry_after, reason)


class MultiNodeWaitingResourceTests(unittest.TestCase):
    def test_offline_gpu_defers_without_consuming_step_attempt(self):
        os.environ["SALAMANDA_TEST_NODE_TOKEN"] = "unit-test-token"
        node = NodeConfig(
            id="win-gpu",
            mode="remote-http",
            endpoint="http://127.0.0.1:1",
            token_env="SALAMANDA_TEST_NODE_TOKEN",
            os="windows",
            capabilities=("cuda",),
            gpu=True,
            vram_mb=8192,
            gpu_slots=1,
        )
        execution = ExecutionConfig(
            nodes=(node,),
            remote_request_timeout_seconds=2,
            remote_poll_seconds=1.0,
        )
        profile = RuntimeProfile(
            name="gpu-win",
            placement="remote",
            node_os=("windows",),
            node_capabilities=("cuda",),
            requires_gpu=True,
            min_vram_mb=4096,
            gpu_slots=1,
        )
        step = StepSpec(
            id="infer",
            argv=("python", "infer.py"),
            cwd=".",
            depends_on=(),
            resource_group="gpu-heavy",
            profile="gpu-win",
            timeout_minutes=30,
            idempotent=True,
            max_attempts=3,
            retry_delay_seconds=0,
            success_exit_codes=(0,),
        )
        task = SimpleNamespace(
            id="TASK-GPU",
            steps=(step,),
            result_branch="agent/TASK-GPU",
        )
        cfg = SimpleNamespace(
            execution=execution,
            profile=lambda name: profile,
        )
        state = _FakeState()
        result = plan_worker.execute_plan_task(
            cfg,
            SimpleNamespace(id="demo"),
            object(),
            task,
            state,
            1,
            object(),
        )
        self.assertFalse(result.completed)
        self.assertIsNotNone(state.deferred)
        self.assertIn("WAITING_RESOURCE", state.deferred[3])
        self.assertEqual(state.step.attempts, 0)


class MultiNodeRuntimeIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.token_name = "SALAMANDA_TEST_NODE_TOKEN"
        os.environ[self.token_name] = "runtime-secret"
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.agent_node = NodeConfig(
            id="test-node",
            mode="remote-http",
            endpoint="http://127.0.0.1:1",
            token_env=self.token_name,
            os=_normal_os(),
            capabilities=("cpu", "runtime-test"),
            cpu_cores=4,
            ram_mb=16384,
            reserve_ram_mb=0,
            priority=1,
            work_root=str(self.root / "agent"),
            listen_host="127.0.0.1",
            listen_port=0,
        )
        self.cfg = SimpleNamespace(
            execution=ExecutionConfig(
                backend="direct",
                nodes=(self.agent_node,),
                remote_poll_seconds=0.1,
                remote_lost_grace_seconds=3,
                remote_request_timeout_seconds=2,
                max_bundle_bytes=4 * 1024 * 1024,
                max_sync_bytes=4 * 1024 * 1024,
            )
        )
        state = NodeAgentState(self.cfg, self.agent_node)
        self.server = NodeAgentServer(("127.0.0.1", 0), state)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        self.controller_node = replace(
            self.agent_node,
            endpoint=f"http://{host}:{port}",
        )

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.temp.cleanup()

    def test_auth_is_required(self):
        host, port = self.server.server_address
        with self.assertRaises(urlerror.HTTPError) as ctx:
            urlrequest.urlopen(f"http://{host}:{port}/v1/health", timeout=2)
        self.assertEqual(ctx.exception.code, 401)

    def test_remote_execution_is_durable_idempotent_and_syncs_delta(self):
        execution = replace(self.cfg.execution, nodes=(self.controller_node,))
        executor = MultiNodeExecutor(execution)
        profile = RuntimeProfile(
            name="remote-test",
            placement="remote",
            node_os=(_normal_os(),),
            node_capabilities=("runtime-test",),
            min_cpu_cores=1,
            min_ram_mb=0,
            sync_back=True,
        )
        worktree = self.root / "controller-worktree"
        worktree.mkdir()
        (worktree / "input.txt").write_text("source\n", encoding="utf-8")
        step = StepSpec(
            id="remote",
            argv=(
                sys.executable,
                "-c",
                "from pathlib import Path; Path('output.txt').write_text('remote-ok', encoding='utf-8')",
            ),
            cwd=".",
            depends_on=(),
            resource_group="default",
            profile="remote-test",
            timeout_minutes=2,
            idempotent=True,
            max_attempts=2,
            retry_delay_seconds=0,
            success_exit_codes=(0,),
        )
        log = self.root / "attempt" / "stdout.log"
        job_id = "salamanda-mn-runtime-test-a1.service"
        result = executor.run_or_resume(
            worktree=worktree,
            step=step,
            timeout_seconds=30,
            log_path=log,
            env_extra={"SALAMANDA_TEST": "1"},
            profile=profile,
            unit_name=job_id,
            resume=False,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual((worktree / "output.txt").read_text(encoding="utf-8"), "remote-ok")

        # Repeating the same deterministic job id must observe the existing
        # durable result, not create a second process/operation.
        result2 = executor.run_or_resume(
            worktree=worktree,
            step=step,
            timeout_seconds=30,
            log_path=log,
            env_extra={"SALAMANDA_TEST": "1"},
            profile=profile,
            unit_name=job_id,
            resume=True,
        )
        self.assertEqual(result2.returncode, 0)
        jobs = [path for path in (self.root / "agent" / "jobs").iterdir() if path.is_dir()]
        self.assertEqual([path.name for path in jobs], [job_id])
        status = json.loads((jobs[0] / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(status["status"], "completed")

    def test_remote_health_payload_is_mirrored_for_health_monitor(self):
        log = self.root / "attempt" / "stdout.log"
        payload = {
            "remote_health": {
                "path": "reports/progress.json",
                "status": "ok",
                "mtime": 200.0,
                "payload": {"processed": 4, "total": 74},
            }
        }

        MultiNodeExecutor._mirror_remote_health(log, payload)

        mirrored = log.parent / "remote-health-worktree" / "reports" / "progress.json"
        self.assertEqual(
            json.loads(mirrored.read_text(encoding="utf-8")),
            {"processed": 4, "total": 74},
        )
        self.assertEqual(mirrored.stat().st_mtime, 200.0)


if __name__ == "__main__":
    unittest.main()
