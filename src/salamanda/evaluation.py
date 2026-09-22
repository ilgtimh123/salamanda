from __future__ import annotations

from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any, Iterable
import csv
import json
import re

from .task import EvaluatorSpec


@dataclass(frozen=True)
class EvaluationResult:
    id: str
    type: str
    status: str
    severity: str
    message: str
    evidence: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class EvaluationReport:
    verdict: str
    results: tuple[EvaluationResult, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "counts": {
                status: sum(1 for item in self.results if item.status == status)
                for status in ("PASS", "WARN", "FAIL", "UNKNOWN")
            },
            "results": [item.to_dict() for item in self.results],
        }


def _safe_path(worktree: Path, relative: str) -> Path:
    candidate = Path(relative)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError(f"unsafe evaluator path: {relative!r}")
    root = worktree.resolve()
    resolved = (worktree / candidate).resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError(f"evaluator path escapes worktree: {relative!r}")
    return resolved


def _lookup(value: Any, key: str) -> Any:
    current = value
    if key in {"", "$"}:
        return current
    for part in key.removeprefix("$.").split("."):
        if isinstance(current, dict):
            if part not in current:
                raise KeyError(part)
            current = current[part]
        elif isinstance(current, list):
            current = current[int(part)]
        else:
            raise KeyError(part)
    return current


def _public_actual(value: Any, expose: bool) -> Any:
    """Keep evaluator evidence useful without publishing arbitrary file values."""
    if expose:
        return value
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return "<redacted>"


def _compare(actual: Any, op: str, expected: Any) -> bool:
    if op == "eq":
        return actual == expected
    if op == "ne":
        return actual != expected
    if op == "gt":
        return actual > expected
    if op == "gte":
        return actual >= expected
    if op == "lt":
        return actual < expected
    if op == "lte":
        return actual <= expected
    if op == "contains":
        return expected in actual
    raise ValueError(f"unsupported comparison operator: {op!r}")


def _outcome(spec: EvaluatorSpec, passed: bool, message: str, evidence: dict[str, Any]) -> EvaluationResult:
    status = "PASS" if passed else ("WARN" if spec.severity == "warning" else "FAIL")
    return EvaluationResult(spec.id, spec.type, status, spec.severity, message, evidence)


def _unknown(spec: EvaluatorSpec, message: str, evidence: dict[str, Any] | None = None) -> EvaluationResult:
    return EvaluationResult(spec.id, spec.type, "UNKNOWN", spec.severity, message, evidence or {})


def _evaluate_one(worktree: Path, spec: EvaluatorSpec) -> EvaluationResult:
    cfg = spec.config
    if spec.type == "file_exists":
        path = _safe_path(worktree, str(cfg["path"]))
        exists = path.exists()
        return _outcome(spec, exists, f"{cfg['path']}: {'exists' if exists else 'missing'}", {"path": str(cfg["path"]), "exists": exists})

    if spec.type == "file_size":
        path = _safe_path(worktree, str(cfg["path"]))
        if not path.is_file():
            return _unknown(spec, f"{cfg['path']}: file missing", {"path": str(cfg["path"])})
        size = path.stat().st_size
        min_bytes = int(cfg.get("min_bytes", 0))
        max_bytes = cfg.get("max_bytes")
        passed = size >= min_bytes and (max_bytes is None or size <= int(max_bytes))
        return _outcome(
            spec,
            passed,
            f"{cfg['path']}: {size} bytes",
            {"path": str(cfg["path"]), "size_bytes": size, "min_bytes": min_bytes, "max_bytes": max_bytes},
        )

    if spec.type == "json_value":
        path = _safe_path(worktree, str(cfg["path"]))
        if not path.is_file():
            return _unknown(spec, f"{cfg['path']}: JSON file missing", {"path": str(cfg["path"])})
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            actual = _lookup(payload, str(cfg.get("key", "$")))
            expected = cfg.get("expected")
            op = str(cfg.get("op", "eq"))
            passed = _compare(actual, op, expected)
            public_actual = _public_actual(
                actual,
                bool(cfg.get("publish_actual", False)),
            )
            key_label = str(cfg.get("key", "$"))
            message = (
                f"{cfg['path']}::{key_label} {op} {expected!r}; "
                f"actual={public_actual!r}"
            )
            return _outcome(
                spec,
                passed,
                message,
                {
                    "path": str(cfg["path"]),
                    "key": key_label,
                    "op": op,
                    "expected": expected,
                    "actual": public_actual,
                },
            )
        except (OSError, UnicodeError, json.JSONDecodeError, KeyError, IndexError, ValueError, TypeError) as exc:
            return _unknown(spec, f"{cfg['path']}: cannot evaluate JSON: {exc}", {"path": str(cfg["path"])})

    if spec.type == "regex":
        path = _safe_path(worktree, str(cfg["path"]))
        if not path.is_file():
            return _unknown(spec, f"{cfg['path']}: text file missing", {"path": str(cfg["path"])})
        max_bytes = int(cfg.get("max_read_bytes", 1_000_000))
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                text = handle.read(max_bytes + 1)
            if len(text.encode("utf-8", errors="replace")) > max_bytes:
                return _unknown(spec, f"{cfg['path']}: exceeds max_read_bytes={max_bytes}", {"path": str(cfg["path"])})
            pattern = str(cfg["pattern"])
            flags = re.MULTILINE
            matched = re.search(pattern, text, flags) is not None
            expect_match = bool(cfg.get("expect_match", True))
            passed = matched == expect_match
            return _outcome(
                spec,
                passed,
                f"{cfg['path']}: regex {'matched' if matched else 'did not match'}",
                {"path": str(cfg["path"]), "pattern": pattern, "matched": matched, "expect_match": expect_match},
            )
        except (OSError, re.error) as exc:
            return _unknown(spec, f"{cfg['path']}: cannot evaluate regex: {exc}", {"path": str(cfg["path"])})

    if spec.type == "glob_count":
        pattern = str(cfg["pattern"])
        if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            raise ValueError(f"unsafe evaluator glob: {pattern!r}")
        count = sum(1 for item in worktree.glob(pattern) if item.exists())
        min_count = int(cfg.get("min_count", 0))
        max_count = cfg.get("max_count")
        passed = count >= min_count and (max_count is None or count <= int(max_count))
        return _outcome(
            spec,
            passed,
            f"{pattern}: {count} matches",
            {"pattern": pattern, "count": count, "min_count": min_count, "max_count": max_count},
        )

    if spec.type == "csv_rows":
        path = _safe_path(worktree, str(cfg["path"]))
        if not path.is_file():
            return _unknown(spec, f"{cfg['path']}: CSV file missing", {"path": str(cfg["path"])})
        try:
            with path.open("r", encoding="utf-8", newline="") as handle:
                rows = sum(1 for _ in csv.reader(handle))
            if bool(cfg.get("header", True)) and rows:
                rows -= 1
            min_rows = int(cfg.get("min_rows", 0))
            max_rows = cfg.get("max_rows")
            passed = rows >= min_rows and (max_rows is None or rows <= int(max_rows))
            return _outcome(
                spec,
                passed,
                f"{cfg['path']}: {rows} data rows",
                {"path": str(cfg["path"]), "rows": rows, "min_rows": min_rows, "max_rows": max_rows},
            )
        except (OSError, csv.Error, UnicodeError) as exc:
            return _unknown(spec, f"{cfg['path']}: cannot evaluate CSV: {exc}", {"path": str(cfg["path"])})

    if spec.type == "sha256":
        path = _safe_path(worktree, str(cfg["path"]))
        if not path.is_file():
            return _unknown(spec, f"{cfg['path']}: file missing", {"path": str(cfg["path"])})
        hasher = sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                hasher.update(chunk)
        digest = hasher.hexdigest()
        expected = str(cfg["expected"]).lower()
        return _outcome(
            spec,
            digest == expected,
            f"{cfg['path']}: sha256={digest}",
            {"path": str(cfg["path"]), "actual": digest, "expected": expected},
        )

    return _unknown(spec, f"unsupported evaluator type: {spec.type!r}")


def run_evaluators(worktree: Path, specs: Iterable[EvaluatorSpec]) -> EvaluationReport:
    results: list[EvaluationResult] = []
    for spec in specs:
        try:
            results.append(_evaluate_one(worktree, spec))
        except (KeyError, TypeError, ValueError) as exc:
            results.append(_unknown(spec, f"invalid evaluator configuration: {exc}"))

    fatal = any(item.severity == "error" and item.status in {"FAIL", "UNKNOWN"} for item in results)
    warning = any(
        item.status == "WARN" or (item.severity == "warning" and item.status == "UNKNOWN")
        for item in results
    )
    verdict = "FAIL" if fatal else ("WARN" if warning else "PASS")
    return EvaluationReport(verdict=verdict, results=tuple(results))


def render_summary(task_id: str, repo_id: str, status: str, report: EvaluationReport, tests: list[str]) -> str:
    lines = [
        f"# Salamanda result: {task_id}",
        "",
        f"- Repository: `{repo_id}`",
        f"- Status: **{status}**",
        f"- Evaluation verdict: **{report.verdict}**",
        "",
        "## Evaluations",
        "",
    ]
    if report.results:
        lines += ["| ID | Type | Status | Severity | Evidence |", "|---|---|---|---|---|"]
        for item in report.results:
            message = item.message.replace("|", "\\|").replace("\n", " ")
            lines.append(f"| `{item.id}` | `{item.type}` | **{item.status}** | {item.severity} | {message} |")
    else:
        lines.append("No task-defined evaluators.")

    lines += ["", "## Validation commands", ""]
    if tests:
        for command in tests:
            lines.append(f"- `{command}`")
    else:
        lines.append("No validation commands requested.")
    lines.append("")
    return "\n".join(lines)
)} {op} "
                    f"{expected!r}; actual={public_actual!r}"
                ),
                {
                    "path": str(cfg["path"]),
                    "key": str(cfg.get("key", "$")),
                    "op": op,
                    "expected": expected,
                    "actual": public_actual,
                },
            )
        except (OSError, UnicodeError, json.JSONDecodeError, KeyError, IndexError, ValueError, TypeError) as exc:
            return _unknown(spec, f"{cfg['path']}: cannot evaluate JSON: {exc}", {"path": str(cfg["path"])})

    if spec.type == "regex":
        path = _safe_path(worktree, str(cfg["path"]))
        if not path.is_file():
            return _unknown(spec, f"{cfg['path']}: text file missing", {"path": str(cfg["path"])})
        max_bytes = int(cfg.get("max_read_bytes", 1_000_000))
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                text = handle.read(max_bytes + 1)
            if len(text.encode("utf-8", errors="replace")) > max_bytes:
                return _unknown(spec, f"{cfg['path']}: exceeds max_read_bytes={max_bytes}", {"path": str(cfg["path"])})
            pattern = str(cfg["pattern"])
            flags = re.MULTILINE
            matched = re.search(pattern, text, flags) is not None
            expect_match = bool(cfg.get("expect_match", True))
            passed = matched == expect_match
            return _outcome(
                spec,
                passed,
                f"{cfg['path']}: regex {'matched' if matched else 'did not match'}",
                {"path": str(cfg["path"]), "pattern": pattern, "matched": matched, "expect_match": expect_match},
            )
        except (OSError, re.error) as exc:
            return _unknown(spec, f"{cfg['path']}: cannot evaluate regex: {exc}", {"path": str(cfg["path"])})

    if spec.type == "glob_count":
        pattern = str(cfg["pattern"])
        if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            raise ValueError(f"unsafe evaluator glob: {pattern!r}")
        count = sum(1 for item in worktree.glob(pattern) if item.exists())
        min_count = int(cfg.get("min_count", 0))
        max_count = cfg.get("max_count")
        passed = count >= min_count and (max_count is None or count <= int(max_count))
        return _outcome(
            spec,
            passed,
            f"{pattern}: {count} matches",
            {"pattern": pattern, "count": count, "min_count": min_count, "max_count": max_count},
        )

    if spec.type == "csv_rows":
        path = _safe_path(worktree, str(cfg["path"]))
        if not path.is_file():
            return _unknown(spec, f"{cfg['path']}: CSV file missing", {"path": str(cfg["path"])})
        try:
            with path.open("r", encoding="utf-8", newline="") as handle:
                rows = sum(1 for _ in csv.reader(handle))
            if bool(cfg.get("header", True)) and rows:
                rows -= 1
            min_rows = int(cfg.get("min_rows", 0))
            max_rows = cfg.get("max_rows")
            passed = rows >= min_rows and (max_rows is None or rows <= int(max_rows))
            return _outcome(
                spec,
                passed,
                f"{cfg['path']}: {rows} data rows",
                {"path": str(cfg["path"]), "rows": rows, "min_rows": min_rows, "max_rows": max_rows},
            )
        except (OSError, csv.Error, UnicodeError) as exc:
            return _unknown(spec, f"{cfg['path']}: cannot evaluate CSV: {exc}", {"path": str(cfg["path"])})

    if spec.type == "sha256":
        path = _safe_path(worktree, str(cfg["path"]))
        if not path.is_file():
            return _unknown(spec, f"{cfg['path']}: file missing", {"path": str(cfg["path"])})
        hasher = sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                hasher.update(chunk)
        digest = hasher.hexdigest()
        expected = str(cfg["expected"]).lower()
        return _outcome(
            spec,
            digest == expected,
            f"{cfg['path']}: sha256={digest}",
            {"path": str(cfg["path"]), "actual": digest, "expected": expected},
        )

    return _unknown(spec, f"unsupported evaluator type: {spec.type!r}")


def run_evaluators(worktree: Path, specs: Iterable[EvaluatorSpec]) -> EvaluationReport:
    results: list[EvaluationResult] = []
    for spec in specs:
        try:
            results.append(_evaluate_one(worktree, spec))
        except (KeyError, TypeError, ValueError) as exc:
            results.append(_unknown(spec, f"invalid evaluator configuration: {exc}"))

    fatal = any(item.severity == "error" and item.status in {"FAIL", "UNKNOWN"} for item in results)
    warning = any(
        item.status == "WARN" or (item.severity == "warning" and item.status == "UNKNOWN")
        for item in results
    )
    verdict = "FAIL" if fatal else ("WARN" if warning else "PASS")
    return EvaluationReport(verdict=verdict, results=tuple(results))


def render_summary(task_id: str, repo_id: str, status: str, report: EvaluationReport, tests: list[str]) -> str:
    lines = [
        f"# Salamanda result: {task_id}",
        "",
        f"- Repository: `{repo_id}`",
        f"- Status: **{status}**",
        f"- Evaluation verdict: **{report.verdict}**",
        "",
        "## Evaluations",
        "",
    ]
    if report.results:
        lines += ["| ID | Type | Status | Severity | Evidence |", "|---|---|---|---|---|"]
        for item in report.results:
            message = item.message.replace("|", "\\|").replace("\n", " ")
            lines.append(f"| `{item.id}` | `{item.type}` | **{item.status}** | {item.severity} | {message} |")
    else:
        lines.append("No task-defined evaluators.")

    lines += ["", "## Validation commands", ""]
    if tests:
        for command in tests:
            lines.append(f"- `{command}`")
    else:
        lines.append("No validation commands requested.")
    lines.append("")
    return "\n".join(lines)
