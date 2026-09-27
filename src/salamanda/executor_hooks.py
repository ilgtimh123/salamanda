from __future__ import annotations

from pathlib import Path


def install() -> None:
    """Install the additive multi-node execution bridge.

    The mature local Direct/Systemd executors remain unchanged. When nodes are
    configured, build_executor returns MultiNodeExecutor; otherwise all legacy
    behavior is byte-for-byte equivalent at the call boundary.
    """
    from . import executor as executor_module

    if getattr(executor_module, "_SALAMANDA_MULTINODE_HOOKS", False):
        return

    original_build = executor_module.build_executor
    original_preflight = executor_module.preflight_step
    executor_module._salamanda_local_preflight_step = original_preflight

    def preflight_step(worktree, step, profile):
        if getattr(profile, "placement", "local") == "local":
            return original_preflight(worktree, step, profile)
        # The controller still validates cwd containment before dispatch, but
        # executable/PATH/env-file validation belongs to the selected node.
        cwd = executor_module._safe_cwd(Path(worktree), step.cwd)
        if "\x00" in "".join(step.argv):
            raise ValueError(f"step {step.id} argv contains NUL")
        return {
            "cwd": str(cwd),
            "executable": f"node-preflight:{step.argv[0]}",
        }

    def build_executor(config):
        if getattr(config, "nodes", ()):
            from .multinode import MultiNodeExecutor

            return MultiNodeExecutor(config)
        return original_build(config)

    executor_module.preflight_step = preflight_step
    executor_module.build_executor = build_executor
    executor_module._SALAMANDA_MULTINODE_HOOKS = True
