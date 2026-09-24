from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any
import re
import subprocess
import tomllib


TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
EVALUATOR_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
STEP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
RESOURCE_GROUP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


@dataclass(frozen=True)
class EvaluatorSpec:
    id: str
    type: str
    severity: str
    config: dict[str, Any]


@dataclass(frozen=True)
class HealthSpec:
    path: str
    stale_after_seconds: int
    startup_grace_seconds: int
    poll_seconds: float
    progress_key: str | None
    total_key: str | None
    phase_key: str | None
    progress_stale_after_seconds: int | None
    status_publish_seconds: int


@dataclass(frozen=True)
class StepSpec:
    id: str
    argv: tuple[str, ...]
    cwd: str
    depends_on: tuple[str, ...]
    resource_group: str
    profile: str
    timeout_minutes: int | None
    idempotent: bool
    max_attempts: int
    retry_delay_seconds: int
    success_exit_codes: tuple[int, ...]
    health: HealthSpec | None = None
    when_step: str | None = None
    when_exit_codes: tuple[int, ...] = ()


@dataclass(frozen=True)
class TaskSpec:
    id: str
    status: str
    priority: int
    timeout_minutes: int | None
    base_branch: str | None
    result_branch: str
    allowed_paths: tuple[str, ...]
    test_commands: tuple[str, ...]
    evaluators: tuple[EvaluatorSpec, ...]
    steps: tuple[StepSpec, ...]
    commit_message: str
    body: str
    source_path: Path
    spec_hash: str

    @property
    def is_pending(self) -> bool:
        return self.status.lower() in {"pending", "queued", "ready"}

    @property
    def execution_mode(self) -> str:
        return "steps" if self.steps else "legacy_agent"


def _parse_evaluators(path: Path, raw: Any) -> tuple[EvaluatorSpec, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError(f"{path}: evaluators must be an array of TOML tables")

    items: list[EvaluatorSpec] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"{path}: evaluators[{i}] must be a table")

        evaluator_id = str(item.get("id", "")).strip()
        if not EVALUATOR_ID_RE.match(evaluator_id):
            raise ValueError(f"{path}: invalid evaluator id {evaluator_id!r}")
        if evaluator_id in seen:
            raise ValueError(f"{path}: duplicate evaluator id {evaluator_id!r}")
        seen.add(evaluator_id)

        evaluator_type = str(item.get("type", "")).strip()
        if not evaluator_type:
            raise ValueError(f"{path}: evaluator {evaluator_id!r} missing type")

        severity = str(item.get("severity", "error")).strip().lower()
        if severity not in {"error", "warning"}:
            raise ValueError(
                f"{path}: evaluator {evaluator_id!r} severity must be 'error' or 'warning'"
            )

        config = {
            str(key): value
            for key, value in item.items()
            if key not in {"id", "type", "severity"}
        }
        items.append(
            EvaluatorSpec(
                id=evaluator_id,
                type=evaluator_type,
                severity=severity,
                config=config,
            )
        )
    return tuple(items)


def _validate_relative_dir(path: Path, value: str, *, field: str) -> str:
    candidate = Path(value)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError(f"{path}: {field} must be a safe relative path")
    return value or "."


def _validate_git_branch(path: Path, value: str, *, field: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError(f"{path}: {field} cannot be empty")
    try:
        proc = subprocess.run(
            ["git", "check-ref-format", "--branch", value],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"{path}: unable to validate {field}: {exc}") from exc
    if proc.returncode != 0:
        raise ValueError(f"{path}: unsafe {field} {value!r}")
    return value


def _validate_step_graph(path: Path, steps: tuple[StepSpec, ...]) -> None:
    ids = {step.id for step in steps}
    for step in steps:
        missing = sorted(set(step.depends_on) - ids)
        if missing:
            raise ValueError(
                f"{path}: step {step.id!r} has missing dependencies: {', '.join(missing)}"
            )
        if step.id in step.depends_on:
            raise ValueError(f"{path}: step {step.id!r} cannot depend on itself")
        if step.when_step is not None:
            if step.when_step not in ids:
                raise ValueError(
                    f"{path}: step {step.id!r} condition references "
                    f"missing step {step.when_step!r}"
                )
            if step.when_step not in step.depends_on:
                raise ValueError(
                    f"{path}: step {step.id!r} conditional source "
                    f"{step.when_step!r} must also appear in depends_on"
                )

    visiting: set[str] = set()
    visited: set[str] = set()
    by_id = {step.id: step for step in steps}

    def visit(step_id: str) -> None:
        if step_id in visited:
            return
        if step_id in visiting:
            raise ValueError(f"{path}: cycle detected in step dependencies at {step_id!r}")
        visiting.add(step_id)
        for dep in by_id[step_id].depends_on:
            visit(dep)
        visiting.remove(step_id)
        visited.add(step_id)

    for step in steps:
        visit(step.id)


def _parse_health(path: Path, step_id: str, raw: Any) -> HealthSpec | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: step {step_id!r} health must be a table")

    health_type = str(raw.get("type", "json_file")).strip()
    if health_type != "json_file":
        raise ValueError(
            f"{path}: step {step_id!r} health.type currently supports only 'json_file'"
        )

    health_path = str(raw.get("path", "")).strip()
    candidate = Path(health_path)
    if not health_path or candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError(
            f"{path}: step {step_id!r} health.path must be a safe relative path"
        )

    stale_after = int(raw.get("stale_after_seconds", 0))
    if stale_after < 1 or stale_after > 7 * 24 * 3600:
        raise ValueError(
            f"{path}: step {step_id!r} health.stale_after_seconds must be 1..604800"
        )

    startup_grace = int(raw.get("startup_grace_seconds", min(60, stale_after)))
    if startup_grace < 0 or startup_grace > 7 * 24 * 3600:
        raise ValueError(
            f"{path}: step {step_id!r} health.startup_grace_seconds must be 0..604800"
        )

    poll_seconds = float(raw.get("poll_seconds", 5.0))
    if poll_seconds < 0.5 or poll_seconds > 300:
        raise ValueError(
            f"{path}: step {step_id!r} health.poll_seconds must be 0.5..300"
        )

    progress_stale_raw = raw.get("progress_stale_after_seconds")
    progress_stale = (
        int(progress_stale_raw) if progress_stale_raw is not None else None
    )
    if progress_stale is not None and (progress_stale < 1 or progress_stale > 7 * 24 * 3600):
        raise ValueError(
            f"{path}: step {step_id!r} health.progress_stale_after_seconds must be 1..604800"
        )

    status_publish = int(raw.get("status_publish_seconds", 300))
    if status_publish < 30 or status_publish > 3600:
        raise ValueError(
            f"{path}: step {step_id!r} health.status_publish_seconds must be 30..3600"
        )

    def optional_key(name: str) -> str | None:
        value = raw.get(name)
        if value is None:
            return None
        value = str(value).strip()
        if not value:
            raise ValueError(
                f"{path}: step {step_id!r} health.{name} cannot be empty"
            )
        return value

    return HealthSpec(
        path=health_path,
        stale_after_seconds=stale_after,
        startup_grace_seconds=startup_grace,
        poll_seconds=poll_seconds,
        progress_key=optional_key("progress_key"),
        total_key=optional_key("total_key"),
        phase_key=optional_key("phase_key"),
        progress_stale_after_seconds=progress_stale,
        status_publish_seconds=status_publish,
    )


def _parse_steps(path: Path, raw: Any) -> tuple[StepSpec, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError(f"{path}: steps must be an array of TOML tables")
    if len(raw) > 128:
        raise ValueError(f"{path}: at most 128 steps are allowed per task")

    items: list[StepSpec] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"{path}: steps[{i}] must be a table")

        step_id = str(item.get("id", "")).strip()
        if not STEP_ID_RE.match(step_id):
            raise ValueError(f"{path}: invalid step id {step_id!r}")
        if step_id in seen:
            raise ValueError(f"{path}: duplicate step id {step_id!r}")
        seen.add(step_id)

        argv_raw = item.get("argv")
        if (
            not isinstance(argv_raw, list)
            or not argv_raw
            or not all(isinstance(value, str) and value != "" for value in argv_raw)
        ):
            raise ValueError(f"{path}: step {step_id!r} argv must be a non-empty string array")
        argv = tuple(argv_raw)
        if "\x00" in "".join(argv):
            raise ValueError(f"{path}: step {step_id!r} argv contains NUL")

        cwd = _validate_relative_dir(
            path,
            str(item.get("cwd", ".")),
            field=f"step {step_id!r} cwd",
        )
        deps_raw = item.get("depends_on", [])
        if not isinstance(deps_raw, list) or not all(isinstance(x, str) for x in deps_raw):
            raise ValueError(f"{path}: step {step_id!r} depends_on must be a string array")
        depends_on = tuple(deps_raw)

        resource_group = str(item.get("resource_group", "default")).strip()
        if not RESOURCE_GROUP_RE.match(resource_group):
            raise ValueError(f"{path}: invalid resource_group {resource_group!r}")

        profile = str(item.get("profile", "default")).strip()
        if not RESOURCE_GROUP_RE.match(profile):
            raise ValueError(f"{path}: invalid profile {profile!r}")

        health = _parse_health(path, step_id, item.get("health"))

        timeout = item.get("timeout_minutes")
        timeout = int(timeout) if timeout is not None else None
        if timeout is not None and timeout <= 0:
            raise ValueError(f"{path}: step {step_id!r} timeout_minutes must be > 0")

        max_attempts = int(item.get("max_attempts", 1))
        if max_attempts < 1 or max_attempts > 20:
            raise ValueError(f"{path}: step {step_id!r} max_attempts must be 1..20")

        retry_delay_seconds = int(item.get("retry_delay_seconds", 0))
        if retry_delay_seconds < 0 or retry_delay_seconds > 86400:
            raise ValueError(
                f"{path}: step {step_id!r} retry_delay_seconds must be 0..86400"
            )

        exit_codes_raw = item.get("success_exit_codes", [0])
        if (
            not isinstance(exit_codes_raw, list)
            or not exit_codes_raw
            or not all(isinstance(code, int) for code in exit_codes_raw)
        ):
            raise ValueError(
                f"{path}: step {step_id!r} success_exit_codes must be a non-empty integer array"
            )
        success_exit_codes = tuple(dict.fromkeys(int(code) for code in exit_codes_raw))

        when_raw = item.get("when")
        when_step: str | None = None
        when_exit_codes: tuple[int, ...] = ()
        if when_raw is not None:
            if not isinstance(when_raw, dict):
                raise ValueError(
                    f"{path}: step {step_id!r} when must be a table"
                )
            when_step = str(when_raw.get("step", "")).strip()
            codes_raw = when_raw.get("exit_codes")
            if (
                not STEP_ID_RE.match(when_step)
                or not isinstance(codes_raw, list)
                or not codes_raw
                or not all(isinstance(code, int) for code in codes_raw)
            ):
                raise ValueError(
                    f"{path}: step {step_id!r} when requires "
                    "step and non-empty integer exit_codes"
                )
            when_exit_codes = tuple(
                dict.fromkeys(int(code) for code in codes_raw)
            )

        items.append(
            StepSpec(
                id=step_id,
                argv=argv,
                cwd=cwd,
                depends_on=depends_on,
                resource_group=resource_group,
                profile=profile,
                timeout_minutes=timeout,
                idempotent=bool(item.get("idempotent", False)),
                max_attempts=max_attempts,
                retry_delay_seconds=retry_delay_seconds,
                success_exit_codes=success_exit_codes,
                health=health,
                when_step=when_step,
                when_exit_codes=when_exit_codes,
            )
        )

    result = tuple(items)
    _validate_step_graph(path, result)
    return result


def parse_task(path: str | Path) -> TaskSpec:
    path = Path(path)
    if path.stat().st_size > 512 * 1024:
        raise ValueError(f"{path}: task file exceeds 512 KiB limit")
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "+++":
        raise ValueError(f"{path}: task must start with TOML front matter delimiter +++")

    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "+++")
    except StopIteration as exc:
        raise ValueError(f"{path}: missing closing +++ front matter delimiter") from exc

    meta_text = "\n".join(lines[1:end])
    meta = tomllib.loads(meta_text)
    body = "\n".join(lines[end + 1 :]).strip() + "\n"

    task_id = str(meta.get("id", "")).strip()
    if not TASK_ID_RE.match(task_id):
        raise ValueError(f"{path}: invalid id {task_id!r}")

    status = str(meta.get("status", "pending"))
    priority = int(meta.get("priority", 50))
    timeout = meta.get("timeout_minutes")
    timeout = int(timeout) if timeout is not None else None
    base_branch = str(meta["base_branch"]).strip() if "base_branch" in meta else None
    if base_branch is not None:
        base_branch = _validate_git_branch(path, base_branch, field="base_branch")
    result_branch = _validate_git_branch(
        path,
        str(meta.get("result_branch", f"agent/{task_id}")),
        field="result_branch",
    )
    allowed_paths = tuple(str(x) for x in meta.get("allowed_paths", ["**"]))
    test_commands = tuple(str(x) for x in meta.get("test_commands", []))
    evaluators = _parse_evaluators(path, meta.get("evaluators"))
    steps = _parse_steps(path, meta.get("steps"))
    commit_message = str(meta.get("commit_message", f"agent({task_id}): complete task"))

    if not allowed_paths:
        raise ValueError(f"{path}: allowed_paths cannot be empty")
    if timeout is not None and timeout <= 0:
        raise ValueError(f"{path}: timeout_minutes must be > 0")

    digest = sha256(text.encode("utf-8")).hexdigest()
    return TaskSpec(
        id=task_id,
        status=status,
        priority=priority,
        timeout_minutes=timeout,
        base_branch=base_branch,
        result_branch=result_branch,
        allowed_paths=allowed_paths,
        test_commands=test_commands,
        evaluators=evaluators,
        steps=steps,
        commit_message=commit_message,
        body=body,
        source_path=path,
        spec_hash=digest,
    )