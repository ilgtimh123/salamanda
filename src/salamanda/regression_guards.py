from __future__ import annotations

import time


def install() -> None:
    """Restore fail-closed semantics exposed by the full integration suite.

    These guards are additive because Salamanda already installs runtime hooks from
    package initialization. They preserve current exact-runner behavior while
    covering two legacy/control-plane transitions that must remain fail-closed.
    """
    from .remote_node import NodeAgentState, _pid_alive
    from .state import StateDB

    if not getattr(NodeAgentState, "_SALAMANDA_LEGACY_HOST_LOSS_GUARD", False):
        original_job_status = NodeAgentState.job_status

        def job_status(self, job_id: str):
            root = self.job_dir(job_id)
            result = self._read_json(root / "result.json")
            request = self._read_json(root / "request.json")
            if result is None and request is not None:
                launch = self._read_json(root / "launch.json") or {}
                process = self._read_json(root / "process.json") or {}
                pid = int(process.get("pid") or launch.get("pid") or 0)
                launched_at = float(launch.get("launched_at") or request.get("accepted_at") or 0)
                # New exact-runner submissions always carry timeout_seconds. A
                # durable request without that execution bound is legacy or
                # incomplete evidence: once startup grace has elapsed and its
                # recorded process is dead, fail closed as LOST instead of
                # inventing a one-hour wait window.
                if (
                    "timeout_seconds" not in request
                    and not _pid_alive(pid)
                    and launched_at
                    and time.time() - launched_at >= 15
                ):
                    return {
                        "schema": 1,
                        "status": "lost",
                        "job_id": job_id,
                        "node_id": self.node.id,
                    }
            return original_job_status(self, job_id)

        NodeAgentState.job_status = job_status
        NodeAgentState._SALAMANDA_LEGACY_HOST_LOSS_GUARD = True

    if not getattr(StateDB, "_SALAMANDA_POLICY_TRANSITION_GUARD", False):
        original_mark_discovery_rejected = StateDB.mark_discovery_rejected

        def mark_discovery_rejected(
            self,
            repo_id: str,
            task_id: str,
            spec_hash: str,
            **kwargs,
        ):
            try:
                existing = self.get_task(repo_id, task_id)
            except KeyError:
                existing = None
            # A task admitted before managed-policy adoption is not a
            # never-dispatched discovery rejection. Invalidate its queued
            # execution snapshot and require GPT reconciliation instead.
            if (
                existing is not None
                and existing.spec_hash == spec_hash
                and existing.status in {"pending", "retry", "waiting_input"}
            ):
                error_message = str(kwargs.get("error_message") or "policy validation changed after task admission")
                self.mark_needs_gpt(repo_id, task_id, error_message)
                return self.get_task(repo_id, task_id)
            return original_mark_discovery_rejected(
                self,
                repo_id,
                task_id,
                spec_hash,
                **kwargs,
            )

        StateDB.mark_discovery_rejected = mark_discovery_rejected
        StateDB._SALAMANDA_POLICY_TRANSITION_GUARD = True
