from __future__ import annotations

"""Bind node-agent child execution to the exact installed Salamanda source file.

The persistent node-agent previously launched children with
``python -m salamanda.remote_job_runner``.  On Windows, that leaves module
resolution to a second interpreter startup.  If the node-agent process and the
child resolve ``salamanda`` from different import locations, the HTTP agent can
be current while the durable job runner is stale.

This installer replaces only ``NodeAgentState.submit`` and preserves the wire
protocol/state layout.  The child is launched with the exact
``remote_job_runner.py`` sibling of the ``remote_node.py`` module imported by
the node-agent, and launch provenance is persisted beside the job.
"""

from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import time
from typing import Any


def install() -> None:
    from . import remote_node as rn

    if getattr(rn.NodeAgentState, "_SALAMANDA_EXACT_RUNNER_LAUNCH", False):
        return

    runner_file = Path(rn.__file__).with_name("remote_job_runner.py").resolve()
    if not runner_file.is_file():
        raise RuntimeError(f"remote job runner source is missing: {runner_file}")

    def submit(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if int(payload.get("schema", 0)) != rn.PROTOCOL_SCHEMA:
            return 400, {"error": "unsupported protocol schema"}
        job_id = str(payload.get("job_id", ""))
        if not rn.JOB_ID_RE.match(job_id):
            return 400, {"error": "invalid job_id"}
        argv = payload.get("argv")
        if not isinstance(argv, list) or not argv or not all(
            isinstance(value, str) and value for value in argv
        ):
            return 400, {"error": "argv must be a non-empty string array"}
        resources = payload.get("resources") or {}
        if not isinstance(resources, dict):
            return 400, {"error": "resources must be an object"}

        with self._lock:
            existing = self.job_status(job_id)
            if existing is not None:
                return 200, existing
            if not self._fits(resources):
                return 409, {"error": "node capacity is currently insufficient"}

            root = self.job_dir(job_id)
            temp = root.with_name(root.name + ".prepare")
            shutil.rmtree(temp, ignore_errors=True)
            temp.mkdir(parents=True, exist_ok=False)
            workspace = temp / "workspace"
            try:
                rn._safe_extract_bundle(
                    str(payload.get("bundle_b64", "")),
                    workspace,
                    self.cfg.execution.max_bundle_bytes,
                )
                request_payload = dict(payload)
                request_payload.pop("bundle_b64", None)
                request_payload["node_id"] = self.node.id
                request_payload["accepted_at"] = time.time()
                request_payload["max_log_tail_bytes"] = self.cfg.execution.max_log_tail_bytes
                request_payload["runner_source"] = str(runner_file)
                request_payload["runner_python"] = sys.executable
                (temp / "request.json").write_text(
                    json.dumps(request_payload, ensure_ascii=False), encoding="utf-8"
                )
                os.replace(temp, root)
            except Exception:
                shutil.rmtree(temp, ignore_errors=True)
                raise

            creationflags = 0
            start_new_session = os.name != "nt"
            if os.name == "nt":
                creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
                    subprocess, "CREATE_NO_WINDOW", 0
                )
            proc = subprocess.Popen(
                [sys.executable, str(runner_file), str(root)],
                cwd=self.root,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=start_new_session,
                creationflags=creationflags,
            )
            (root / "launch.json").write_text(
                json.dumps(
                    {
                        "pid": proc.pid,
                        "launched_at": time.time(),
                        "python": sys.executable,
                        "runner_source": str(runner_file),
                        "launch_mode": "exact-source-file",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            return 202, {
                "schema": 1,
                "status": "accepted",
                "job_id": job_id,
                "node_id": self.node.id,
                "pid": proc.pid,
            }

    rn.NodeAgentState.submit = submit
    rn.NodeAgentState._SALAMANDA_EXACT_RUNNER_LAUNCH = True
