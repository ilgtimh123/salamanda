from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import logging
import os

from .config import default_config_path, load_config
from .state import StateDB


DEFAULT_WEB_PORT = 8770


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="salamanda")
    p.add_argument("--config", default=str(default_config_path()), help="Path to config.toml")
    p.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="Run continuously")
    sub.add_parser("once", help="Scan all repos once and process currently-ready tasks")
    sub.add_parser("scan", help="Scan all repos without waiting for the normal stagger")
    sub.add_parser("status", help="Print state database as JSON")
    sub.add_parser("nodes", help="Probe configured execution nodes and print capacity as JSON")
    acceptance = sub.add_parser(
        "nodes-acceptance",
        help="Run end-to-end execution acceptance against configured nodes",
    )
    acceptance.add_argument(
        "--node-id",
        action="append",
        default=None,
        help="Only test this configured node id (repeatable)",
    )
    acceptance.add_argument(
        "--timeout-seconds",
        type=int,
        default=30,
        help="Per acceptance job timeout",
    )
    acceptance.add_argument(
        "--skip-gpu-command",
        action="store_true",
        help="Skip the nvidia-smi execution check on configured GPU nodes",
    )
    web = sub.add_parser("web", help="Run the local Salamanda dashboard")
    web.add_argument("--host", default=os.environ.get("SALAMANDA_WEB_HOST", "127.0.0.1"))
    web.add_argument("--port", type=int, default=int(os.environ.get("SALAMANDA_WEB_PORT", str(DEFAULT_WEB_PORT))))
    node = sub.add_parser(
        "node-agent",
        help="Run a persistent authenticated execution node (Windows or Linux)",
    )
    node.add_argument("--node-id", required=True, help="Configured [[nodes]].id to serve")
    node.add_argument("--host", default=None, help="Override configured listen_host")
    node.add_argument("--port", type=int, default=None, help="Override configured listen_port")
    return p


def main() -> int:
    args = _parser().parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    cfg = load_config(args.config)

    if args.command == "status":
        db = StateDB(cfg.controller.workspace_root / "state.sqlite3")
        try:
            print(json.dumps(db.snapshot(), ensure_ascii=False, indent=2))
        finally:
            db.close()
        return 0

    if args.command == "nodes":
        from .multinode import NodeScheduler

        scheduler = NodeScheduler(cfg.execution)
        payload = []
        for node in cfg.execution.nodes:
            health = scheduler.health(node)
            item = asdict(health)
            item["configured_enabled"] = node.enabled
            item["configured_priority"] = node.priority
            item["endpoint"] = node.endpoint
            payload.append(item)
        print(json.dumps({"schema": 1, "nodes": payload}, ensure_ascii=False, indent=2))
        return 0 if all(item["online"] or not item["configured_enabled"] for item in payload) else 2

    if args.command == "nodes-acceptance":
        from .multinode_acceptance import run_acceptance

        report = run_acceptance(
            cfg.execution,
            node_ids=args.node_id,
            timeout_seconds=max(1, int(args.timeout_seconds)),
            verify_gpu_command=not args.skip_gpu_command,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ready"] else 2

    if args.command == "web":
        # Policy bootstrap performs a temporary metadata clone. Never download
        # large Git LFS payloads merely to install the Salamanda rule files.
        os.environ.setdefault("GIT_LFS_SKIP_SMUDGE", "1")
        from .webapp_v062 import run_dashboard

        run_dashboard(cfg, host=args.host, port=args.port)
        return 0

    if args.command == "node-agent":
        # Keep the Windows node path independent of Linux-only controller
        # modules (notably fcntl/systemd controller ownership).
        from .remote_node import run_node_agent

        run_node_agent(
            cfg,
            args.node_id,
            host=args.host,
            port=args.port,
        )
        return 0

    # Import the controller only for Linux controller commands. This is what
    # allows the same package/config format to run the Windows node-agent.
    from .managed_controller_v062 import ManagedController

    controller = ManagedController(cfg)
    if args.command == "run":
        controller.run_forever()
    elif args.command == "once":
        controller.run_once()
    elif args.command == "scan":
        try:
            controller._sync_managed_repositories()
            controller.scan_all()
        finally:
            controller.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
