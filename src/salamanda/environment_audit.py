from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
import os
import re

from .config import Config, RuntimeProfile
from .executor import build_environment
from .task import TaskSpec, parse_task


ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]{1,127}$")
PY_GET_RE = re.compile(
    r"\bos\.(?:environ\.get|getenv)\(\s*['\"]([A-Z_][A-Z0-9_]*)['\"]\s*(?:,\s*([^\n\)]*))?\)"
)
PY_INDEX_RE = re.compile(
    r"\bos\.environ\s*\[\s*['\"]([A-Z_][A-Z0-9_]*)['\"]\s*\]"
)
JS_DOT_RE = re.compile(r"\bprocess\.env\.([A-Z_][A-Z0-9_]*)\b")
JS_INDEX_RE = re.compile(
    r"\bprocess\.env\s*\[\s*['\"]([A-Z_][A-Z0-9_]*)['\"]\s*\]"
)

ENV_EXAMPLE_NAMES = (
    ".env.example",
    ".env.sample",
    ".env.template",
    "env.example",
)
SOURCE_SUFFIXES = {".py", ".js", ".cjs", ".mjs", ".ts", ".tsx", ".jsx"}
SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "build",
    "dist",
    "reports",
    "artifacts",
    "__pycache__",
}
SYSTEM_ENV_NAMES = {
    "HOME",
    "PATH",
    "PWD",
    "OLDPWD",
    "SHELL",
    "USER",
    "LOGNAME",
    "LANG",
    "TERM",
    "TMPDIR",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    "PYTHONPATH",
}
MAX_SCAN_FILES = 800
MAX_FILE_BYTES = 1_000_000


@dataclass(frozen=True)
class EnvReference:
    name: str
    required: bool
    source: str
    kind: str


def _safe_relative(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except Exception:
        return path.name


def _read_text(path: Path) -> str | None:
    try:
        if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _scan_source_file(root: Path, path: Path) -> list[EnvReference]:
    text = _read_text(path)
    if text is None:
        return []
    source = _safe_relative(root, path)
    refs: dict[tuple[str, str], EnvReference] = {}

    for match in PY_GET_RE.finditer(text):
        name = match.group(1)
        if name in SYSTEM_ENV_NAMES:
            continue
        default_expr = (match.group(2) or "").strip()
        required = not bool(default_expr)
        refs[(name, "python-get")] = EnvReference(
            name=name,
            required=required,
            source=source,
            kind="python-get",
        )
    for match in PY_INDEX_RE.finditer(text):
        name = match.group(1)
        if name in SYSTEM_ENV_NAMES:
            continue
        refs[(name, "python-index")] = EnvReference(
            name=name,
            required=True,
            source=source,
            kind="python-index",
        )
    for pattern, kind in ((JS_DOT_RE, "process-env"), (JS_INDEX_RE, "process-env")):
        for match in pattern.finditer(text):
            name = match.group(1)
            if name in SYSTEM_ENV_NAMES:
                continue
            refs[(name, kind)] = EnvReference(
                name=name,
                required=False,
                source=source,
                kind=kind,
            )
    return list(refs.values())


def _declared_env(root: Path) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    candidates: list[Path] = []
    for name in ENV_EXAMPLE_NAMES:
        direct = root / name
        if direct.is_file():
            candidates.append(direct)
    for folder_name in ("config", "configs"):
        folder = root / folder_name
        if not folder.is_dir():
            continue
        for name in ENV_EXAMPLE_NAMES:
            candidate = folder / name
            if candidate.is_file():
                candidates.append(candidate)

    for path in candidates:
        text = _read_text(path)
        if text is None:
            continue
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if not ENV_NAME_RE.fullmatch(key) or key in SYSTEM_ENV_NAMES:
                continue
            value = value.strip().strip('"').strip("'")
            item = result.setdefault(
                key,
                {"name": key, "sources": [], "example_has_value": False},
            )
            item["sources"].append(_safe_relative(root, path))
            if value:
                item["example_has_value"] = True
    return result


def _iter_source_files(root: Path):
    count = 0
    roots = [root / "scripts", root / "src", root / "app", root / "lib"]
    for base in roots:
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if count >= MAX_SCAN_FILES:
                return
            if not path.is_file() or path.suffix.lower() not in SOURCE_SUFFIXES:
                continue
            if any(part in SKIP_DIRS for part in path.relative_to(root).parts):
                continue
            count += 1
            yield path


def _task_entry_files(root: Path, task: TaskSpec) -> set[Path]:
    files: set[Path] = set()
    root_resolved = root.resolve()
    for step in task.steps:
        cwd = (root / step.cwd).resolve()
        if cwd != root_resolved and root_resolved not in cwd.parents:
            continue
        candidates: list[str] = []
        executable = Path(step.argv[0]).name.lower()
        if executable in {"python", "python3", "python.exe", "python3.exe"} and len(step.argv) > 1:
            candidates.append(step.argv[1])
        elif step.argv[0].endswith(tuple(SOURCE_SUFFIXES)):
            candidates.append(step.argv[0])
        for raw in candidates:
            candidate = Path(raw)
            if candidate.is_absolute() or ".." in candidate.parts:
                continue
            resolved = (cwd / candidate).resolve()
            if resolved != root_resolved and root_resolved not in resolved.parents:
                continue
            if resolved.is_file():
                files.add(resolved)
    return files


def _profile_environment(cfg: Config, name: str) -> tuple[dict[str, str] | None, str | None]:
    try:
        profile = cfg.profile(name)
    except KeyError:
        # `default` is an intrinsic empty profile: load_config() materializes it,
        # but programmatic Config construction is also supported and may leave
        # profiles empty. Preserve the same runtime semantics in both cases.
        if name == "default":
            profile = RuntimeProfile(name="default")
        else:
            return None, f"runtime profile {name!r} is not configured"
    try:
        env = build_environment(profile, {})
    except Exception as exc:
        return None, f"runtime profile {name!r} is invalid: {type(exc).__name__}: {exc}"
    return env, None


def audit_task_environment(cfg: Config, repo_root: Path, task: TaskSpec) -> dict[str, Any]:
    blockers: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    refs_by_file: dict[Path, list[EnvReference]] = {
        path: _scan_source_file(repo_root, path)
        for path in _task_entry_files(repo_root, task)
    }

    for step in task.steps:
        env, profile_error = _profile_environment(cfg, step.profile)
        if profile_error:
            blockers.append(
                {
                    "type": "missing_profile",
                    "step": step.id,
                    "name": step.profile,
                    "message": profile_error,
                }
            )
            continue
        assert env is not None
        entry_files = _task_entry_files(
            repo_root,
            TaskSpec(
                id=task.id,
                status=task.status,
                priority=task.priority,
                timeout_minutes=task.timeout_minutes,
                base_branch=task.base_branch,
                result_branch=task.result_branch,
                allowed_paths=task.allowed_paths,
                test_commands=task.test_commands,
                evaluators=task.evaluators,
                steps=(step,),
                commit_message=task.commit_message,
                body=task.body,
                source_path=task.source_path,
                spec_hash=task.spec_hash,
            ),
        )
        for path in entry_files:
            for ref in refs_by_file.get(path, _scan_source_file(repo_root, path)):
                if env.get(ref.name, "").strip():
                    continue
                blocking = ref.required and ref.kind != "python-get"
                item = {
                    "type": "missing_env" if blocking else "unset_env",
                    "step": step.id,
                    "name": ref.name,
                    "source": ref.source,
                    "message": f"{ref.name} has no value for profile {step.profile!r}",
                }
                if blocking:
                    blockers.append(item)
                else:
                    warnings.append(item)

    def dedupe(items: list[dict[str, str]]) -> list[dict[str, str]]:
        seen: set[tuple[str, str, str]] = set()
        result: list[dict[str, str]] = []
        for item in items:
            key = (item.get("type", ""), item.get("step", ""), item.get("name", ""))
            if key in seen:
                continue
            seen.add(key)
            result.append(item)
        return result

    blockers = dedupe(blockers)
    warnings = dedupe(warnings)
    return {
        "ok": not blockers,
        "blockers": blockers,
        "warnings": warnings,
        "blocking_count": len(blockers),
        "warning_count": len(warnings),
    }


def audit_repository_environment(
    cfg: Config,
    repo_root: Path,
    task_glob: str = ".agent/tasks/*.md",
) -> dict[str, Any]:
    if not (repo_root / ".git").exists():
        return {
            "status": "pending",
            "message": "environment audit pending local clone",
            "warnings": [],
            "warning_count": 0,
            "blocking_count": 0,
            "missing_profiles": [],
            "missing_variables": [],
        }

    declared = _declared_env(repo_root)
    refs: dict[str, list[EnvReference]] = {}
    for path in _iter_source_files(repo_root):
        for ref in _scan_source_file(repo_root, path):
            refs.setdefault(ref.name, []).append(ref)

    tasks: list[TaskSpec] = []
    for path in sorted(repo_root.glob(task_glob)):
        try:
            task = parse_task(path)
        except Exception:
            continue
        if task.is_pending:
            tasks.append(task)

    profile_names = {step.profile for task in tasks for step in task.steps} or {"default"}
    environments: dict[str, dict[str, str]] = {}
    missing_profiles: list[str] = []
    profile_errors: list[str] = []
    for name in sorted(profile_names):
        env, error = _profile_environment(cfg, name)
        if error:
            missing_profiles.append(name)
            profile_errors.append(error)
        elif env is not None:
            environments[name] = env

    def configured(name: str) -> bool:
        if os.environ.get(name, "").strip():
            return True
        return any(env.get(name, "").strip() for env in environments.values())

    warnings: list[dict[str, Any]] = []
    missing_variables: set[str] = set()
    for name, item in sorted(declared.items()):
        if configured(name) or item["example_has_value"]:
            continue
        missing_variables.add(name)
        warnings.append(
            {
                "type": "unset_declared_env",
                "name": name,
                "required": False,
                "sources": sorted(set(item["sources"])),
                "message": f"{name} is declared but has no configured value",
            }
        )

    for name, usages in sorted(refs.items()):
        if configured(name):
            continue
        required = any(ref.required for ref in usages)
        missing_variables.add(name)
        warnings.append(
            {
                "type": "missing_required_env" if required else "unset_referenced_env",
                "name": name,
                "required": required,
                "sources": sorted({ref.source for ref in usages})[:12],
                "message": (
                    f"{name} is referenced without a default and has no configured value"
                    if required
                    else f"{name} is referenced and has no configured value"
                ),
            }
        )

    for error in profile_errors:
        warnings.append(
            {
                "type": "missing_profile",
                "name": error,
                "required": True,
                "sources": [],
                "message": error,
            }
        )

    blocking_count = sum(bool(item.get("required")) for item in warnings)
    return {
        "status": "warning" if warnings else "ok",
        "message": (
            f"{len(warnings)} environment warning(s)"
            if warnings
            else "environment configured"
        ),
        "warnings": warnings,
        "warning_count": len(warnings),
        "blocking_count": blocking_count,
        "missing_profiles": missing_profiles,
        "missing_variables": sorted(missing_variables),
        "profiles": sorted(profile_names),
    }
