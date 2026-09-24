from __future__ import annotations

from typing import Any
import os
import time

from . import webapp_v06 as _base
from .environment_audit import load_audit
from .policy_v2 import POLICY_NAME, POLICY_VERSION
from .repository_manager_v062 import RepositoryRegistry


def _remove_get_repository_api(app) -> None:
    kept = []
    for route in app.router.routes:
        path = getattr(route, "path", None)
        methods = set(getattr(route, "methods", ()) or ())
        if path == "/api/repositories" and "GET" in methods:
            continue
        kept.append(route)
    app.router.routes[:] = kept


def create_app(cfg):
    # Reuse the hardened v0.6.1 dashboard implementation while substituting the
    # policy-v2 registry class for all mutation closures it creates.
    previous = _base.RepositoryRegistry
    _base.RepositoryRegistry = RepositoryRegistry
    try:
        app = _base.create_app(cfg)
    finally:
        _base.RepositoryRegistry = previous

    app.version = "0.6.2"
    _remove_get_repository_api(app)
    registry = RepositoryRegistry(cfg.controller.workspace_root, cfg.repos)

    @app.get("/api/repositories")
    def api_repositories_v062() -> dict[str, Any]:
        rows = _base._repo_rows(cfg, registry)
        for row in rows:
            audit = load_audit(cfg.controller.workspace_root, row["id"])
            row["environment"] = audit
            row["environment_blocked"] = bool(audit and audit.get("blocking"))
            row["environment_issue_count"] = len(audit.get("issues", [])) if audit else 0
        return {
            "generated_at": time.time(),
            "policy": {
                "rule": POLICY_NAME,
                "version": POLICY_VERSION,
                "sha256": registry.policy_hash,
                "salamanda_detail_sha256": registry.detail_hash,
            },
            "repositories": rows,
        }

    return app


def run_dashboard(cfg, *, host: str | None = None, port: int | None = None) -> None:
    try:
        import uvicorn
    except ImportError as exc:
        raise RuntimeError("Dashboard dependencies are not installed. Run: pip install '.[dashboard]'") from exc
    bind_host = host or os.environ.get("SALAMANDA_WEB_HOST", "127.0.0.1")
    bind_port = int(port or os.environ.get("SALAMANDA_WEB_PORT", "8770"))
    uvicorn.run(create_app(cfg), host=bind_host, port=bind_port, log_level="info", access_log=False)
