from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import os


class _PreflightLocalProxy:
    """Preserve mature local preflight even when an auto profile lands locally."""

    def __init__(self, inner, preflight):
        self.inner = inner
        self.preflight = preflight
        self.supports_reattach = inner.supports_reattach

    def make_unit_name(self, *args, **kwargs):
        return self.inner.make_unit_name(*args, **kwargs)

    def cleanup(self, *args, **kwargs):
        return self.inner.cleanup(*args, **kwargs)

    def run_or_resume(self, *, worktree, step, profile, **kwargs):
        self.preflight(worktree, step, profile)
        return self.inner.run_or_resume(
            worktree=worktree,
            step=step,
            profile=profile,
            **kwargs,
        )


def _ordered_steps(task):
    by_id = {step.id: step for step in task.steps}
    remaining = set(by_id)
    completed: set[str] = set()
    ordered = []
    while remaining:
        ready = [
            step.id
            for step in task.steps
            if step.id in remaining and set(step.depends_on) <= completed
        ]
        if not ready:
            return list(task.steps)
        for step_id in ready:
            ordered.append(by_id[step_id])
            completed.add(step_id)
            remaining.remove(step_id)
    return ordered


def install() -> None:
    """Install the additive multi-node execution bridge.

    Existing local Direct/Systemd execution remains the default. Multi-node
    routing activates only when [[nodes]] exists in config, and node starvation
    is converted into a durable deferred running-plan instead of a task failure.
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
        # Executable/PATH validation belongs to the eventual selected node, but
        # cwd containment and argument safety remain controller-side invariants.
        cwd = executor_module._safe_cwd(Path(worktree), step.cwd)
        if "\x00" in "".join(step.argv):
            raise ValueError(f"step {step.id} argv contains NUL")
        executable = step.argv[0]
        relative = Path(executable)
        if not Path(executable).is_absolute() and any(sep in executable for sep in ("/", "\\")):
            if ".." in relative.parts:
                raise ValueError(
                    f"step {step.id} executable path may not contain '..': {executable!r}"
                )
        return {
            "cwd": str(cwd),
            "executable": f"node-preflight:{step.argv[0]}",
        }

    def build_executor(config):
        if getattr(config, "nodes", ()):
            from .multinode import MultiNodeExecutor

            multi = MultiNodeExecutor(config)
            multi.local = _PreflightLocalProxy(multi.local, original_preflight)
            return multi
        return original_build(config)

    executor_module.preflight_step = preflight_step
    executor_module.build_executor = build_executor

    # Correct live-capacity accounting before any node scheduler/agent imports
    # copy the helper. Actual free RAM/VRAM already reflects allocations made by
    # running jobs, while reservations protect capacity that may not have been
    # physically committed yet. Use the minimum of those two headrooms instead
    # of subtracting reservations from live free memory a second time.
    from . import multinode as multinode_module

    def detect_local_health(node, reservations=None):
        total_ram, free_ram = multinode_module._memory_info_mb()
        gpu_detected, total_vram, free_vram = multinode_module._nvidia_memory_mb()
        reservations = reservations or {}
        cpu_reserved = sum(int(item.get("cpu", 0)) for item in reservations.values())
        ram_reserved = sum(int(item.get("ram", 0)) for item in reservations.values())
        vram_reserved = sum(int(item.get("vram", 0)) for item in reservations.values())
        gpu_slots_reserved = sum(int(item.get("gpu_slots", 0)) for item in reservations.values())

        cpu_total = node.cpu_cores or (os.cpu_count() or 1)
        ram_total = node.ram_mb or total_ram
        configured_ram_headroom = max(0, ram_total - node.reserve_ram_mb - ram_reserved)
        live_ram_headroom = max(0, (free_ram or ram_total) - node.reserve_ram_mb)
        ram_available = min(configured_ram_headroom, live_ram_headroom)

        gpu = bool(node.gpu or gpu_detected)
        vram_total = node.vram_mb or total_vram
        configured_vram_headroom = max(0, vram_total - vram_reserved)
        live_vram_headroom = max(0, free_vram if gpu_detected else vram_total)
        vram_available = min(configured_vram_headroom, live_vram_headroom) if gpu else 0
        gpu_slots = node.gpu_slots if node.gpu_slots > 0 else (1 if gpu else 0)

        actual_os = multinode_module._normal_os()
        expected_os = multinode_module._normal_os(node.os) if node.os else actual_os
        os_matches = actual_os == expected_os
        return multinode_module.NodeHealth(
            node_id=node.id,
            mode=node.mode,
            online=os_matches,
            os=actual_os,
            capabilities=tuple(sorted(set(node.capabilities))),
            cpu_cores=cpu_total,
            available_cpu_cores=max(0, cpu_total - cpu_reserved),
            ram_mb=ram_total,
            available_ram_mb=ram_available,
            gpu=gpu,
            vram_mb=vram_total,
            available_vram_mb=vram_available,
            gpu_slots=gpu_slots,
            available_gpu_slots=max(0, gpu_slots - gpu_slots_reserved),
            active_jobs=len(reservations),
            observed_at=multinode_module.time.time(),
            detail=None if os_matches else f"configured os={expected_os} but runtime os={actual_os}",
        )

    multinode_module.detect_local_health = detect_local_health

    # plan_worker imports these symbols by value. Import it only after executor
    # hooks are active, then wrap execution at the task boundary so an offline
    # Windows/GPU node never burns a step attempt or becomes NEEDS_GPT merely
    # because hardware is unavailable.
    from . import plan_worker as plan_worker_module

    NodeScheduler = multinode_module.NodeScheduler
    original_execute_plan_task = plan_worker_module.execute_plan_task

    def execute_plan_task(
        cfg,
        repo_cfg,
        repo,
        task,
        state,
        attempts_before,
        resources,
    ):
        if not getattr(cfg.execution, "nodes", ()) or not task.steps:
            return original_execute_plan_task(
                cfg,
                repo_cfg,
                repo,
                task,
                state,
                attempts_before,
                resources,
            )

        task_row = state.get_task(repo_cfg.id, task.id)
        if task_row.status != "publish_pending":
            scheduler = NodeScheduler(cfg.execution)
            for step in _ordered_steps(task):
                row = state.get_step(repo_cfg.id, task.id, step.id)
                if row.status in {"succeeded", "skipped"}:
                    continue
                if row.status == "running":
                    # A running step already owns a persisted execution handle /
                    # node-placement. Recovery must reconcile that exact handle.
                    break
                if row.status in {"failed", "needs_gpt"} and row.attempts >= step.max_attempts:
                    break
                dependencies_ready = all(
                    state.get_step(repo_cfg.id, task.id, dep).status in {"succeeded", "skipped"}
                    for dep in step.depends_on
                )
                if not dependencies_ready:
                    break
                if step.when_step is not None:
                    source = state.get_step(repo_cfg.id, task.id, step.when_step)
                    if source.exit_code not in step.when_exit_codes:
                        # The mature plan worker will mark this step skipped and
                        # continue; do not reserve hardware for a branch not taken.
                        continue
                profile = cfg.profile(step.profile)
                if profile.placement != "local":
                    ranked = scheduler.ranked(profile)
                    if not ranked:
                        retry_after = max(5, min(60, int(cfg.execution.remote_poll_seconds * 5)))
                        reason = (
                            f"WAITING_RESOURCE: no compatible online node for step {step.id!r} "
                            f"profile={profile.name!r}; gpu={profile.requires_gpu} "
                            f"ram_mb={profile.min_ram_mb} vram_mb={profile.min_vram_mb} "
                            f"os={list(profile.node_os)} capabilities={list(profile.node_capabilities)}"
                        )
                        state.defer_running_plan(
                            repo_cfg.id,
                            task.id,
                            retry_after,
                            reason,
                        )
                        return plan_worker_module.WorkResult(
                            completed=False,
                            error=reason,
                            branch=task.result_branch,
                        )
                break

        return original_execute_plan_task(
            cfg,
            repo_cfg,
            repo,
            task,
            state,
            attempts_before,
            resources,
        )

    plan_worker_module.execute_plan_task = execute_plan_task
    executor_module._SALAMANDA_MULTINODE_HOOKS = True
