from __future__ import annotations

import argparse
import json
import logging

from .config import default_config_path, load_config
from .controller import Controller
from .state import StateDB


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="salamanda")
    p.add_argument("--config", default=str(default_config_path()), help="Path to config.toml")
    p.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="Run continuously")
    sub.add_parser("once", help="Scan all repos once and process currently-ready tasks")
    sub.add_parser("scan", help="Scan all repos without waiting for the normal stagger")
    sub.add_parser("status", help="Print state database as JSON")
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

    controller = Controller(cfg)
    if args.command == "run":
        controller.run_forever()
    elif args.command == "once":
        controller.run_once()
    elif args.command == "scan":
        try:
            controller.scan_all()
        finally:
            controller.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
