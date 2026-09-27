from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import json
import os
import sys
import tempfile
import threading
import time
import unittest

from salamanda.config import ExecutionConfig, NodeConfig, RuntimeProfile
from salamanda.executor import ExecutionLost
from salamanda.multinode import MultiNodeExecutor
from salamanda.remote_node import NodeAgentServer, NodeAgentState
from salamanda.task import StepSpec


class MultiNodeRestartFaultInjectionTests(unittest.TestCase):
    def setUp(self):
        self.token_name = "SALAMANDA_RESTART_FAULT_TOKEN"
        os.environ[self.token_name] = "restart-fault-secret"
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.agent_node = NodeConfig(
            id="restart-node",
            mode="remote-http",
            endpoint="http://127.0.0.1:1",
            token_env=self.token_name,
            os="linux",
            capabilities=("cpu", "restart-test"),
            cpu_cores=4,
            ram_mb=16384,
            reserve_ram_mb=0,
            priority=1,
            work_root=str(self.root / "agent"),
            listen_host="127.0.0.1",
            listen_port=0,
        )
        self.execution = ExecutionConfig(
            backend="direct",
            nodes=(self.agent_node,),
            remote_poll_seconds=0.1,
            remote_lost_grace_seconds=3,
            # Health detection can legitimately include an nvidia-smi probe on
            # a GPU-capable runner. The fault being injected is the deliberate
            # agent restart below, not an artificially tiny health timeout.
            remote_request_timeout_seconds=5,
            max_bundle_bytes=4 * 1024 * 1024,
            max_sync_bytes=4 * 1024 * 1024,
        )
        self.cfg = SimpleNamespace(execution=self.execution)
        self.server = None
        self.thread = None

    def tearDown(self):
        if self.server is not None:
            try:
                self.server.shutdown()
            except Exception:
                pass
            try:
                self.server.server_close()
            except Exception:
                pass
        if self.thread is not None:
            self.thread.join(timeout=3)
        self.temp.cleanup()
        os.environ.pop(self.token_name, None)

    def _start_server(self, port: int = 0):
        state = NodeAgentState(self.cfg, self.agent_node)
        server = NodeAgentServer(("127.0.0.1", port), state)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.server = server
        self.thread = thread
        return server, thread

    @staticmethod
    def _wait_for(predicate, timeout=8.0, interval=0.05):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return
            time.sleep(interval)
        raise AssertionError("timed out waiting for fault-injection condition")

    def test_controller_survives_agent_restart_without_duplicate_remote_job(self):
        server, thread = self._start_server()
        host, port = server.server_address
        controller_node = replace(self.agent_node, endpoint=f"http://{host}:{port}")
        execution = replace(self.execution, nodes=(controller_node,))
        executor = MultiNodeExecutor(execution)
        profile = RuntimeProfile(
            name="restart-test",
            placement="remote",
            node_os=("linux",),
            node_capabilities=("restart-test",),
            min_cpu_cores=1,
            min_ram_mb=0,
            sync_back=True,
        )
        worktree = self.root / "controller-worktree"
        worktree.mkdir()
        (worktree / "input.txt").write_text("source\n", encoding="utf-8")
        step = StepSpec(
            id="remote-restart",
            argv=(
                sys.executable,
                "-c",
                (
                    "from pathlib import Path; import time; "
                    "Path('started.txt').write_text('started', encoding='utf-8'); "
                    "time.sleep(2.0); "
                    "Path('output.txt').write_text('survived-agent-restart', encoding='utf-8')"
                ),
            ),
            cwd=".",
            depends_on=(),
            resource_group="default",
            profile="restart-test",
            timeout_minutes=2,
            idempotent=True,
            max_attempts=2,
            retry_delay_seconds=0,
            success_exit_codes=(0,),
        )
        log_path = self.root / "attempt" / "stdout.log"
        job_id = "salamanda-restart-fault-a1.service"
        outcome: dict[str, object] = {}

        def run_controller():
            try:
                outcome["result"] = executor.run_or_resume(
                    worktree=worktree,
                    step=step,
                    timeout_seconds=20,
                    log_path=log_path,
                    env_extra={},
                    profile=profile,
                    unit_name=job_id,
                    resume=False,
                )
            except BaseException as exc:  # captured for assertion in the test thread
                outcome["error"] = exc

        controller_thread = threading.Thread(target=run_controller, daemon=True)
        controller_thread.start()
        job_root = self.root / "agent" / "jobs" / job_id
        self._wait_for(lambda: (job_root / "launch.json").is_file(), timeout=8)

        # Kill only the node-agent control-plane listener. The detached remote
        # job runner continues, modeling service restart/network-plane loss.
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        self.server = None
        self.thread = None
        time.sleep(0.45)

        # Recreate agent state from the same durable work_root and listen on the
        # exact same endpoint. Controller polling must reconnect within grace.
        restarted, _ = self._start_server(port=port)
        self.assertEqual(restarted.server_address[1], port)

        controller_thread.join(timeout=12)
        self.assertFalse(controller_thread.is_alive(), "controller did not converge after agent restart")
        self.assertNotIn("error", outcome, repr(outcome.get("error")))
        result = outcome.get("result")
        self.assertIsNotNone(result)
        self.assertEqual(getattr(result, "returncode", None), 0)
        self.assertEqual(
            (worktree / "output.txt").read_text(encoding="utf-8"),
            "survived-agent-restart",
        )

        jobs = [p for p in (self.root / "agent" / "jobs").iterdir() if p.is_dir()]
        self.assertEqual([p.name for p in jobs], [job_id])
        status = json.loads((job_root / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(status["status"], "completed")

    def test_full_host_loss_becomes_execution_lost_not_blind_replay(self):
        server, _ = self._start_server()
        host, port = server.server_address
        controller_node = replace(self.agent_node, endpoint=f"http://{host}:{port}")
        execution = replace(self.execution, nodes=(controller_node,))
        executor = MultiNodeExecutor(execution)

        job_id = "salamanda-host-loss-a1.service"
        job_root = self.root / "agent" / "jobs" / job_id
        job_root.mkdir(parents=True)
        (job_root / "request.json").write_text(
            json.dumps({
                "schema": 1,
                "job_id": job_id,
                "accepted_at": time.time() - 60,
                "resources": {"cpu_cores": 1, "ram_mb": 0, "vram_mb": 0, "gpu_slots": 0},
            }),
            encoding="utf-8",
        )
        # PID 2**30 should not identify a live process on the test host; old
        # launch time bypasses the short STARTING grace and yields durable LOST.
        (job_root / "launch.json").write_text(
            json.dumps({"pid": 2**30, "launched_at": time.time() - 60}),
            encoding="utf-8",
        )

        state = server.state
        status = state.job_status(job_id)
        self.assertEqual(status["status"], "lost")

        worktree = self.root / "host-loss-worktree"
        worktree.mkdir()
        log_path = self.root / "host-loss" / "stdout.log"
        with self.assertRaises(ExecutionLost):
            executor._poll_remote(  # deliberate white-box recovery assertion
                node=controller_node,
                unit_name=job_id,
                worktree=worktree,
                log_path=log_path,
                started_at=time.time(),
            )

        # Recovery inspection must not create a second operation/job directory.
        jobs = [p.name for p in (self.root / "agent" / "jobs").iterdir() if p.is_dir()]
        self.assertEqual(jobs, [job_id])
        self.assertFalse((job_root / "result.json").exists())


if __name__ == "__main__":
    unittest.main()
