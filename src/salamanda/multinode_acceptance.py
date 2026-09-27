from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
import base64
import os
import re
import tempfile
import time
from typing import Any

from .config import ExecutionConfig, NodeConfig
from .multinode import build_worktree_bundle, http_json, NodeScheduler


_MARKER_FILE = "SALAMANDA_ACCEPTANCE_OK"
_MARKER_STDOUT = "SALAMANDA_ACCEPTANCE_STDOUT"


def _job_id(node_id: str, suffix: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", node_id).strip("-") or "node"
    return f"accept-{safe}-{suffix}-{int(time.time() * 1000)}-{os.getpid()}"


def _wait_job(
    execution: ExecutionConfig,
    node: NodeConfig,
    job_id: str,
    *,
    timeout_seconds: int,
) -> dict[str, Any]:
    deadline = time.time() + max(1, timeout_seconds)
    while True:
        _, payload = http_json(
            node,
            "GET",
            f"/v1/jobs/{job_id}",
            timeout=execution.remote_request_timeout_seconds,
        )
        status = str(payload.get("status", "unknown"))
        if status == "completed":
            return payload
        if status == "lost":
            raise RuntimeError(f"node {node.id} lost acceptance job {job_id}")
        if status not in {"accepted", "starting", "running"}:
            raise RuntimeError(
                f"node {node.id} returned unexpected acceptance status {status!r}"
            )
        if time.time() >= deadline:
            raise TimeoutError(
                f"node {node.id} acceptance job {job_id} exceeded {timeout_seconds}s"
            )
        time.sleep(min(max(execution.remote_poll_seconds, 0.05), 1.0))


def _submit_probe(
    execution: ExecutionConfig,
    node: NodeConfig,
    *,
    argv: list[str],
    suffix: str,
    timeout_seconds: int,
    expect_stdout: str | None = None,
    expect_delta_file: bool = False,
    require_gpu: bool = False,
) -> dict[str, Any]:
    job_id = _job_id(node.id, suffix)
    with tempfile.TemporaryDirectory(prefix="salamanda-accept-") as td:
        worktree = Path(td)
        (worktree / "seed.txt").write_text("acceptance\n", encoding="utf-8")
        payload = {
            "schema": 1,
            "job_id": job_id,
            "argv": argv,
            "cwd": ".",
            "timeout_seconds": max(1, timeout_seconds),
            "environment": {"SALAMANDA_ACCEPTANCE": "1"},
            "path_prepend": [],
            "resources": {
                "cpu_cores": 1,
                "ram_mb": 64,
                "gpu": bool(require_gpu),
                "vram_mb": 0,
                "gpu_slots": 0,
            },
            "sync_back": True,
            "max_sync_bytes": min(execution.max_sync_bytes, 1024 * 1024),
            "bundle_b64": build_worktree_bundle(
                worktree,
                min(execution.max_bundle_bytes, 1024 * 1024),
            ),
        }
        try:
            http_json(
                node,
                "POST",
                "/v1/jobs",
                payload=payload,
                timeout=max(execution.remote_request_timeout_seconds, 30),
            )
            result = _wait_job(
                execution,
                node,
                job_id,
                timeout_seconds=timeout_seconds,
            )
            if int(result.get("returncode", 1)) != 0:
                raise RuntimeError(
                    f"node {node.id} acceptance command failed rc={result.get('returncode')}: "
                    f"{str(result.get('output_tail', ''))[-2000:]}"
                )
            output = str(result.get("output_tail", ""))
            if expect_stdout and expect_stdout not in output:
                raise RuntimeError(
                    f"node {node.id} acceptance stdout marker was not observed"
                )
            if expect_delta_file:
                delta = result.get("delta")
                if not isinstance(delta, dict):
                    raise RuntimeError(f"node {node.id} acceptance delta is missing")
                matched = False
                for item in delta.get("changed", []):
                    if not isinstance(item, dict) or item.get("path") != "acceptance.txt":
                        continue
                    try:
                        data = base64.b64decode(
                            str(item.get("content_b64", "")), validate=True
                        ).decode("utf-8", errors="replace")
                    except Exception as exc:
                        raise RuntimeError(
                            f"node {node.id} acceptance delta is invalid"
                        ) from exc
                    matched = _MARKER_FILE in data
                    break
                if not matched:
                    raise RuntimeError(
                        f"node {node.id} did not synchronize acceptance.txt back"
                    )
            return result
        finally:
            try:
                http_json(
                    node,
                    "DELETE",
                    f"/v1/jobs/{job_id}",
                    timeout=execution.remote_request_timeout_seconds,
                )
            except Exception:
                pass


def accept_remote_node(
    execution: ExecutionConfig,
    node: NodeConfig,
    *,
    timeout_seconds: int = 30,
    verify_gpu_command: bool = True,
) -> dict[str, Any]:
    scheduler = NodeScheduler(execution)
    health = scheduler.health(node)
    report: dict[str, Any] = {
        "node_id": node.id,
        "mode": node.mode,
        "health": asdict(health),
        "checks": {},
        "ready": False,
    }
    if not health.online:
        report["error"] = health.detail or "node is offline"
        return report
    if node.os and health.os != node.os:
        report["error"] = (
            f"runtime OS mismatch: configured={node.os!r} observed={health.os!r}"
        )
        return report
    if node.gpu and not health.gpu:
        report["error"] = "node is configured with GPU but runtime GPU detection failed"
        return report

    report["checks"]["health"] = "pass"
    if node.mode == "local":
        report["checks"]["local_capacity"] = "pass"
        report["ready"] = True
        return report
    if node.mode != "remote-http":
        report["error"] = f"unsupported node mode for acceptance: {node.mode!r}"
        return report

    if health.os == "windows":
        smoke_argv = [
            "cmd.exe",
            "/d",
            "/s",
            "/c",
            f"echo {_MARKER_STDOUT} & > acceptance.txt echo {_MARKER_FILE}",
        ]
    else:
        smoke_argv = [
            "/bin/sh",
            "-c",
            f"printf '{_MARKER_STDOUT}\\n'; printf '{_MARKER_FILE}\\n' > acceptance.txt",
        ]

    _submit_probe(
        execution,
        node,
        argv=smoke_argv,
        suffix="exec",
        timeout_seconds=timeout_seconds,
        expect_stdout=_MARKER_STDOUT,
        expect_delta_file=True,
    )
    report["checks"]["remote_spawn_and_sync"] = "pass"

    if node.gpu and verify_gpu_command:
        gpu_result = _submit_probe(
            execution,
            node,
            argv=[
                "nvidia-smi",
                "--query-gpu=name,memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ],
            suffix="gpu",
            timeout_seconds=timeout_seconds,
            require_gpu=True,
        )
        gpu_output = str(gpu_result.get("output_tail", "")).strip()
        if not gpu_output:
            raise RuntimeError(f"node {node.id} nvidia-smi returned no GPU data")
        report["checks"]["nvidia_smi"] = "pass"
        report["gpu_probe"] = gpu_output[-2000:]

    report["ready"] = True
    return report


def run_acceptance(
    execution: ExecutionConfig,
    *,
    node_ids: list[str] | None = None,
    timeout_seconds: int = 30,
    verify_gpu_command: bool = True,
) -> dict[str, Any]:
    selected = set(node_ids or [])
    reports: list[dict[str, Any]] = []
    for node in execution.nodes:
        if not node.enabled:
            continue
        if selected and node.id not in selected:
            continue
        try:
            reports.append(
                accept_remote_node(
                    execution,
                    node,
                    timeout_seconds=timeout_seconds,
                    verify_gpu_command=verify_gpu_command,
                )
            )
        except Exception as exc:
            reports.append(
                {
                    "node_id": node.id,
                    "mode": node.mode,
                    "ready": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
    missing = sorted(selected - {item["node_id"] for item in reports})
    for node_id in missing:
        reports.append(
            {
                "node_id": node_id,
                "mode": "unknown",
                "ready": False,
                "error": "requested node id is not configured/enabled",
            }
        )
    return {
        "schema": 1,
        "ready": bool(reports) and all(bool(item.get("ready")) for item in reports),
        "nodes": reports,
    }
