from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
import json
import os
import re
import tomllib

from .config import Config, RuntimeProfile


_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TEMPLATE_NAMES = (".env.example", ".env.sample", ".env.template", ".env.dist")
_SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "dist",
    "build",
    "reports",
    "artifacts",
    "__pycache__",
}
_SOURCE_SUFFIXES = {
    ".py",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".jsx",
    ".java",
    ".kt",
    ".go",
    ".rs",
    ".rb",
    ".php",
    ".sh",
    ".bash",
    ".zsh",
}
_ENV_PATTERNS = (
    re.compile(r"\bos\.environ(?:\.get)?\(\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]"),
    re.compile(r"\bos\.environ\[\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]\s*\]"),
    re.compile(r"\bos\.getenv\(\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]"),
    re.compile(r"\bgetenv\(\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]"),
    re.compile(r"\bprocess\.env\.([A-Za-z_][A-Za-z0-9_]*)\b"),
    re.compile(r"\bprocess\.env\[\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]\s*\]"),
    re.compile(r"\bDeno\.env\.get\(\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]"),
    re.compile(r"\bSystem\.getenv\(\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]"),
)


@dataclass(frozen=True)
class EnvironmentIssue:
    kind: str
    name: str
    task_id: str | None = None
    step_id: str | None = None
    profile: str | None = None
    source: str | None = None


@dataclass(frozen=True)
class EnvironmentAudit:
    schema: int
    repo_id: str
    blocking: bool
    profiles_used: tuple[str, ...]
    template_variables: tuple[str, ...]
    referenced_variables: tuple[str, ...]
    configured_variables: tuple[str, ...]
    issues: tuple[EnvironmentIssue, ...]
    tasks_scanned: int
    source_files_scanned: int

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["issues"] = [asdict(issue) for issue in self.issues]
        return data


class _EnvSource:
    def __init__(self, profile: RuntimeProfile) -> None:
        self.profile = profile

    def configured_names(self) -> set[str]:
        names = {key for key, value in os.environ.items() if value != ""}
        names.update(key for key, value in self.profile.environment if value != "")
        if self.profile.env_file is not None and self.profile.env_file.is_file():
            names.update(
                key
                for key, value in _read_env_assignments(self.profile.env_file).items()
                if value != ""
            )
        return names


def _read_env_assignments(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return values
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not _ENV_NAME_RE.fullmatch(key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[:1] == value[-1:] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    return values


def _parse_front_matter(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "+++":
        return {}
    try:
        end = next(index for index in range(1, len(lines)) if lines[index].strip() == "+++")
    except StopIteration:
        return {}
    try:
        meta = tomllib.loads("\n".join(lines[1:end]))
    except tomllib.TOMLDecodeError:
        return {}
    return meta if isinstance(meta, dict) else {}


def _string_array(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    result: list[str] = []
    for item in value:
        name = str(item).strip()
        if _ENV_NAME_RE.fullmatch(name) and name not in result:
            result.append(name)
    return tuple(result)


def _scan_source_references(root: Path) -> tuple[set[str], int]:
    found: set[str] = set()
    scanned = 0
    for path in root.rglob("*"):
        if scanned >= 2500:
            break
        try:
            relative = path.relative_to(root)
        except ValueError:
            continue
        if any(part in _SKIP_DIRS for part in relative.parts[:-1]):
            continue
        if path.is_symlink() or not path.is_file() or path.suffix.lower() not in _SOURCE_SUFFIXES:
            continue
        try:
            if path.stat().st_size > 768 * 1024:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        scanned += 1
        for pattern in _ENV_PATTERNS:
            found.update(pattern.findall(text))
    return found, scanned


def _profile_map(cfg: Config) -> dict[str, RuntimeProfile]:
    return {profile.name: profile for profile in cfg.profiles}


def audit_repository(
    root: Path,
    *,
    repo_id: str,
    task_glob: str,
    cfg: Config,
) -> EnvironmentAudit:
    root = root.resolve()
    profiles = _profile_map(cfg)
    issues: list[EnvironmentIssue] = []
    profiles_used: set[str] = set()
    template_vars: set[str] = set()

    for name in _TEMPLATE_NAMES:
        path = root / name
        if not path.is_file() or path.is_symlink():
            continue
        assignments = _read_env_assignments(path)
        template_vars.update(assignments)
        for key, value in sorted(assignments.items()):
            if value == "":
                issues.append(
                    EnvironmentIssue(
                        kind="unset_template",
                        name=key,
                        source=name,
                    )
                )

    task_files = sorted(root.glob(task_glob))
    tasks_scanned = 0
    required_missing_keys: set[tuple[str, str | None, str | None, str | None]] = set()
    for task_path in task_files:
        meta = _parse_front_matter(task_path)
        if not meta:
            continue
        tasks_scanned += 1
        task_id = str(meta.get("id", task_path.stem)).strip() or task_path.stem
        task_required = _string_array(meta.get("required_env"))
        steps = meta.get("steps")
        if not isinstance(steps, list) or not steps:
            steps = [{"id": None, "profile": "default", "required_env": []}]

        for raw_step in steps:
            if not isinstance(raw_step, dict):
                continue
            step_id_raw = raw_step.get("id")
            step_id = str(step_id_raw).strip() if step_id_raw is not None else None
            profile_name = str(raw_step.get("profile", "default")).strip() or "default"
            profiles_used.add(profile_name)
            profile = profiles.get(profile_name)
            if profile is None:
                issues.append(
                    EnvironmentIssue(
                        kind="missing_profile",
                        name=profile_name,
                        task_id=task_id,
                        step_id=step_id,
                        profile=profile_name,
                    )
                )
                continue

            configured = _EnvSource(profile).configured_names()
            required = tuple(dict.fromkeys((*task_required, *_string_array(raw_step.get("required_env")))))
            for name in required:
                if name in configured:
                    continue
                marker = (name, task_id, step_id, profile_name)
                if marker in required_missing_keys:
                    continue
                required_missing_keys.add(marker)
                issues.append(
                    EnvironmentIssue(
                        kind="missing_required",
                        name=name,
                        task_id=task_id,
                        step_id=step_id,
                        profile=profile_name,
                    )
                )

    referenced_vars, source_files_scanned = _scan_source_references(root)

    configured_union = {key for key, value in os.environ.items() if value != ""}
    for profile in profiles.values():
        configured_union.update(_EnvSource(profile).configured_names())

    for name in sorted(referenced_vars):
        if name not in configured_union:
            issues.append(
                EnvironmentIssue(
                    kind="unset_referenced",
                    name=name,
                    source="source-scan",
                )
            )

    deduped: list[EnvironmentIssue] = []
    seen: set[tuple[str, str, str | None, str | None, str | None, str | None]] = set()
    for issue in issues:
        key = (
            issue.kind,
            issue.name,
            issue.task_id,
            issue.step_id,
            issue.profile,
            issue.source,
        )
        if key not in seen:
            seen.add(key)
            deduped.append(issue)

    blocking = any(issue.kind in {"missing_profile", "missing_required"} for issue in deduped)
    return EnvironmentAudit(
        schema=1,
        repo_id=repo_id,
        blocking=blocking,
        profiles_used=tuple(sorted(profiles_used)),
        template_variables=tuple(sorted(template_vars)),
        referenced_variables=tuple(sorted(referenced_vars)),
        configured_variables=tuple(sorted(configured_union & (template_vars | referenced_vars))),
        issues=tuple(deduped),
        tasks_scanned=tasks_scanned,
        source_files_scanned=source_files_scanned,
    )


def audit_notice(audit: EnvironmentAudit, *, limit: int = 12) -> str | None:
    if not audit.issues:
        return None
    blockers = [issue for issue in audit.issues if issue.kind in {"missing_profile", "missing_required"}]
    warnings = [issue for issue in audit.issues if issue.kind not in {"missing_profile", "missing_required"}]
    parts: list[str] = []
    if blockers:
        labels = []
        for issue in blockers[:limit]:
            if issue.kind == "missing_profile":
                labels.append(f"profile {issue.name}")
            else:
                suffix = f" via {issue.profile}" if issue.profile else ""
                labels.append(f"env {issue.name}{suffix}")
        parts.append("ENVIRONMENT BLOCKED: " + ", ".join(labels))
    if warnings:
        names = sorted({issue.name for issue in warnings})[:limit]
        parts.append("ENVIRONMENT WARNING: unset referenced/template variables: " + ", ".join(names))
    remaining = max(0, len(audit.issues) - min(len(audit.issues), limit))
    if remaining:
        parts.append(f"(+{remaining} more; see local environment audit)")
    return "\n".join(parts)


def write_audit(workspace: Path, audit: EnvironmentAudit) -> Path:
    root = Path(workspace) / "environment_audit"
    if root.is_symlink():
        raise RuntimeError(f"refusing symlinked environment audit directory: {root}")
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{audit.repo_id}.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(audit.to_json(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def load_audit(workspace: Path, repo_id: str) -> dict[str, Any] | None:
    path = Path(workspace) / "environment_audit" / f"{repo_id}.json"
    if not path.is_file() or path.is_symlink():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) else None
