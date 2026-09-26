from __future__ import annotations

import ast
import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence


_WORD_RE = re.compile(r"[A-Za-z0-9_./:-]+")
_ERROR_RE = re.compile(r"\b(error|failed|failure|fatal|exception|traceback|assert|warning|warn)\b", re.I)
_SECRET_RE = re.compile(
    r"(?i)(authorization:\s*bearer\s+\S+|(?:api[_-]?key|token|password|secret|cookie)\s*[:=]\s*[^\s,;]+)"
)

# These are authority/evidence-bearing sources. They may be selected or quoted,
# but never lossy-compressed or semantically substituted by this module.
_CANONICAL_MARKERS = (
    "GPT-CONTROL-CORE",
    "GPT-DISPATCH",
    "SYSTEM_MANIFEST.json",
    "BOOTSTRAP.md",
    "SCHEDULED_TASK_CONTRACT.md",
    "CURRENT_SHIFT.json",
    "/requests/",
    "/work_orders/",
    "/checkpoints/",
    "/protocols/",
    "/schemas/",
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def estimate_tokens(text: str) -> int:
    """Cheap, deterministic token estimate for budgeting/telemetry.

    This intentionally avoids model-specific tokenizers. Four UTF-8-ish characters
    per token is a planning approximation, rounded up so an empty string costs 0.
    """
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4))


def redact_secrets(text: str) -> str:
    return _SECRET_RE.sub("[REDACTED]", text)


def is_canonical_locator(locator: str) -> bool:
    normalized = locator.replace("\\", "/")
    padded = f"/{normalized.strip('/')}"
    return any(marker in normalized or marker in padded for marker in _CANONICAL_MARKERS)


def _query_terms(query: str) -> set[str]:
    return {m.group(0).lower() for m in _WORD_RE.finditer(query) if len(m.group(0)) > 1}


@dataclass(frozen=True)
class ContextItem:
    locator: str
    text: str
    kind: str = "source"
    priority: int = 0
    canonical: bool | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @property
    def resolved_canonical(self) -> bool:
        return is_canonical_locator(self.locator) if self.canonical is None else self.canonical

    @property
    def digest(self) -> str:
        return sha256_text(self.text)


@dataclass(frozen=True)
class PackedItem:
    locator: str
    kind: str
    text: str
    digest: str
    score: float
    canonical: bool
    original_chars: int
    packed_chars: int
    truncated: bool


@dataclass(frozen=True)
class ContextPack:
    query: str
    budget_tokens: int
    estimated_tokens: int
    items: tuple[PackedItem, ...]
    omitted_locators: tuple[str, ...]
    fallback_used: bool = False

    def as_prompt(self) -> str:
        chunks: list[str] = []
        for item in self.items:
            chunks.append(
                f"### {item.locator}\n"
                f"kind={item.kind}; canonical={str(item.canonical).lower()}; "
                f"sha256={item.digest}\n{item.text}"
            )
        return "\n\n".join(chunks)

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "budget_tokens": self.budget_tokens,
            "estimated_tokens": self.estimated_tokens,
            "items": [asdict(item) for item in self.items],
            "omitted_locators": list(self.omitted_locators),
            "fallback_used": self.fallback_used,
        }


class ContextPacker:
    """Lexical + priority selective context packer with exact-source provenance.

    It never summarizes canonical items. Non-canonical items may be bounded by a
    deterministic head/tail excerpt; their full digest/locator remain attached.
    """

    def __init__(self, max_noncanonical_item_tokens: int = 1800) -> None:
        if max_noncanonical_item_tokens < 64:
            raise ValueError("max_noncanonical_item_tokens must be >= 64")
        self.max_noncanonical_item_tokens = max_noncanonical_item_tokens

    @staticmethod
    def _score(item: ContextItem, terms: set[str]) -> float:
        haystack = f"{item.locator}\n{item.kind}\n{item.text}".lower()
        hits = sum(1 for term in terms if term in haystack)
        locator_hits = sum(1 for term in terms if term in item.locator.lower())
        canonical_bonus = 2.0 if item.resolved_canonical else 0.0
        return float(item.priority * 5 + hits * 2 + locator_hits * 4) + canonical_bonus

    @staticmethod
    def _bounded_excerpt(text: str, max_chars: int) -> tuple[str, bool]:
        if len(text) <= max_chars:
            return text, False
        if max_chars < 96:
            return text[:max_chars], True
        marker = "\n...[bounded context excerpt; retrieve raw source by locator+sha256]...\n"
        remaining = max_chars - len(marker)
        head = max(48, int(remaining * 0.65))
        tail = max(32, remaining - head)
        return text[:head] + marker + text[-tail:], True

    def pack(self, query: str, items: Sequence[ContextItem], budget_tokens: int = 12000) -> ContextPack:
        if budget_tokens < 128:
            raise ValueError("budget_tokens must be >= 128")
        terms = _query_terms(query)
        ranked = sorted(
            items,
            key=lambda item: (-self._score(item, terms), item.locator, item.digest),
        )
        budget_chars = budget_tokens * 4
        used = 0
        packed: list[PackedItem] = []
        omitted: list[str] = []
        for item in ranked:
            canonical = item.resolved_canonical
            score = self._score(item, terms)
            raw = redact_secrets(item.text)
            if canonical:
                candidate = raw
                truncated = False
            else:
                cap = min(self.max_noncanonical_item_tokens * 4, max(0, budget_chars - used))
                candidate, truncated = self._bounded_excerpt(raw, cap) if cap else ("", True)
            if not candidate:
                omitted.append(item.locator)
                continue
            cost = len(candidate)
            if used + cost > budget_chars:
                # Canonical truth is never truncated to make it appear complete.
                # If it does not fit, omit it and force the caller to retrieve raw.
                omitted.append(item.locator)
                continue
            packed.append(
                PackedItem(
                    locator=item.locator,
                    kind=item.kind,
                    text=candidate,
                    digest=item.digest,
                    score=score,
                    canonical=canonical,
                    original_chars=len(item.text),
                    packed_chars=len(candidate),
                    truncated=truncated,
                )
            )
            used += cost
        prompt = "\n\n".join(item.text for item in packed)
        return ContextPack(
            query=query,
            budget_tokens=budget_tokens,
            estimated_tokens=estimate_tokens(prompt),
            items=tuple(packed),
            omitted_locators=tuple(omitted),
        )

    def pack_fail_open(self, query: str, items: Sequence[ContextItem], budget_tokens: int = 12000) -> ContextPack:
        try:
            return self.pack(query, items, budget_tokens)
        except Exception:
            # Fail open to exact raw material, never to an invented/partial semantic state.
            packed = tuple(
                PackedItem(
                    locator=item.locator,
                    kind=item.kind,
                    text=redact_secrets(item.text),
                    digest=item.digest,
                    score=0.0,
                    canonical=item.resolved_canonical,
                    original_chars=len(item.text),
                    packed_chars=len(item.text),
                    truncated=False,
                )
                for item in items
            )
            return ContextPack(
                query=query,
                budget_tokens=budget_tokens,
                estimated_tokens=sum(estimate_tokens(item.text) for item in items),
                items=packed,
                omitted_locators=(),
                fallback_used=True,
            )


@dataclass(frozen=True)
class RepoMapEntry:
    path: str
    symbols: tuple[str, ...] = ()
    headings: tuple[str, ...] = ()
    json_keys: tuple[str, ...] = ()

    def render(self) -> str:
        details: list[str] = []
        if self.symbols:
            details.append("symbols=" + ", ".join(self.symbols))
        if self.headings:
            details.append("headings=" + " | ".join(self.headings))
        if self.json_keys:
            details.append("keys=" + ", ".join(self.json_keys))
        suffix = f" :: {'; '.join(details)}" if details else ""
        return self.path + suffix


class RepoMapper:
    DEFAULT_IGNORES = {
        ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
        ".mypy_cache", ".ruff_cache", "dist", "build", "artifacts",
    }

    def __init__(self, ignore_dirs: Iterable[str] | None = None) -> None:
        self.ignore_dirs = set(ignore_dirs or self.DEFAULT_IGNORES)

    @staticmethod
    def _python_symbols(text: str) -> tuple[str, ...]:
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return ()
        out: list[str] = []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                out.append(node.name)
        return tuple(out[:40])

    @staticmethod
    def _markdown_headings(text: str) -> tuple[str, ...]:
        headings = [line.lstrip("#").strip() for line in text.splitlines() if line.startswith("#")]
        return tuple(headings[:24])

    @staticmethod
    def _json_keys(text: str) -> tuple[str, ...]:
        try:
            value = json.loads(text)
        except Exception:
            return ()
        if isinstance(value, dict):
            return tuple(sorted(str(k) for k in value.keys())[:40])
        return ()

    def build(self, root: Path, budget_tokens: int = 2400) -> str:
        root = root.resolve()
        entries: list[RepoMapEntry] = []
        for path in sorted(root.rglob("*")):
            if any(part in self.ignore_dirs for part in path.parts):
                continue
            if not path.is_file():
                continue
            try:
                rel = path.relative_to(root).as_posix()
            except ValueError:
                continue
            symbols: tuple[str, ...] = ()
            headings: tuple[str, ...] = ()
            keys: tuple[str, ...] = ()
            if path.suffix.lower() in {".py", ".md", ".json"} and path.stat().st_size <= 1_000_000:
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    text = ""
                if path.suffix.lower() == ".py":
                    symbols = self._python_symbols(text)
                elif path.suffix.lower() == ".md":
                    headings = self._markdown_headings(text)
                elif path.suffix.lower() == ".json":
                    keys = self._json_keys(text)
            entries.append(RepoMapEntry(rel, symbols, headings, keys))

        max_chars = budget_tokens * 4
        output: list[str] = []
        used = 0
        for entry in entries:
            rendered = entry.render()
            cost = len(rendered) + 1
            if used + cost > max_chars:
                output.append(f"... ({len(entries) - len(output)} additional files omitted by repo-map budget)")
                break
            output.append(rendered)
            used += cost
        return "\n".join(output)


@dataclass(frozen=True)
class CompactedOutput:
    raw_locator: str
    raw_sha256: str
    raw_chars: int
    compact_text: str
    compact_chars: int
    estimated_raw_tokens: int
    estimated_compact_tokens: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ToolOutputCompactor:
    def __init__(self, head_lines: int = 20, tail_lines: int = 20, diagnostic_lines: int = 80) -> None:
        self.head_lines = head_lines
        self.tail_lines = tail_lines
        self.diagnostic_lines = diagnostic_lines

    def compact(self, raw: str, raw_locator: str) -> CompactedOutput:
        redacted = redact_secrets(raw)
        lines = redacted.splitlines()
        diagnostics = [line for line in lines if _ERROR_RE.search(line)][: self.diagnostic_lines]
        selected: list[str] = []
        seen: set[str] = set()
        for line in [*lines[: self.head_lines], *diagnostics, *lines[-self.tail_lines :]]:
            if line not in seen:
                selected.append(line)
                seen.add(line)
        omitted = max(0, len(lines) - len(selected))
        compact = "\n".join(selected)
        if omitted:
            compact += f"\n...[{omitted} raw lines omitted; retrieve {raw_locator}; sha256={sha256_text(raw)}]..."
        return CompactedOutput(
            raw_locator=raw_locator,
            raw_sha256=sha256_text(raw),
            raw_chars=len(raw),
            compact_text=compact,
            compact_chars=len(compact),
            estimated_raw_tokens=estimate_tokens(raw),
            estimated_compact_tokens=estimate_tokens(compact),
        )


@dataclass(frozen=True)
class CondensedTrajectory:
    goal: str
    decisions: tuple[str, ...]
    completed: tuple[str, ...]
    failures: tuple[str, ...]
    blockers: tuple[str, ...]
    evidence: tuple[str, ...]
    next_action: str
    recent_events: tuple[Mapping[str, Any], ...]
    source_event_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "recent_events": [dict(event) for event in self.recent_events],
        }


class TrajectoryCondenser:
    """Structured trajectory compaction; raw event storage remains caller-owned."""

    def __init__(self, keep_recent: int = 8, max_each: int = 24) -> None:
        self.keep_recent = keep_recent
        self.max_each = max_each

    @staticmethod
    def _values(events: Sequence[Mapping[str, Any]], key: str) -> list[str]:
        values: list[str] = []
        for event in events:
            value = event.get(key)
            if value is None:
                continue
            if isinstance(value, (list, tuple)):
                values.extend(str(v) for v in value if v)
            elif value:
                values.append(str(value))
        return values

    @staticmethod
    def _dedupe(values: Sequence[str], limit: int) -> tuple[str, ...]:
        out: list[str] = []
        seen: set[str] = set()
        for value in values:
            clean = redact_secrets(value.strip())
            if clean and clean not in seen:
                out.append(clean)
                seen.add(clean)
            if len(out) >= limit:
                break
        return tuple(out)

    def condense(self, events: Sequence[Mapping[str, Any]], goal: str = "") -> CondensedTrajectory:
        recent = tuple(dict(event) for event in events[-self.keep_recent :])
        goal_value = goal or next(iter(self._values(events, "goal")), "")
        next_actions = self._values(events, "next_action")
        return CondensedTrajectory(
            goal=redact_secrets(goal_value),
            decisions=self._dedupe(self._values(events, "decision") + self._values(events, "decisions"), self.max_each),
            completed=self._dedupe(self._values(events, "completed"), self.max_each),
            failures=self._dedupe(self._values(events, "failure") + self._values(events, "failures"), self.max_each),
            blockers=self._dedupe(self._values(events, "blocker") + self._values(events, "blockers"), self.max_each),
            evidence=self._dedupe(self._values(events, "evidence") + self._values(events, "evidence_refs"), self.max_each),
            next_action=redact_secrets(next_actions[-1]) if next_actions else "",
            recent_events=recent,
            source_event_count=len(events),
        )


@dataclass(frozen=True)
class MemoryFact:
    fact_id: str
    subject: str
    predicate: str
    value: str
    source_locator: str
    valid_from: str
    valid_to: str | None = None
    supersedes: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @property
    def active(self) -> bool:
        return self.valid_to is None


class TemporalMemory:
    """Small provenance-first temporal memory suitable as a local fallback.

    It intentionally does not overwrite canonical state. It indexes facts and
    returns their source locators so callers can re-fetch authoritative records.
    """

    def __init__(self) -> None:
        self._facts: dict[str, MemoryFact] = {}

    def add(self, fact: MemoryFact) -> None:
        if fact.fact_id in self._facts:
            raise ValueError(f"duplicate fact_id: {fact.fact_id}")
        self._facts[fact.fact_id] = fact

    def supersede(self, old_fact_id: str, new_fact: MemoryFact, valid_to: str) -> None:
        old = self._facts[old_fact_id]
        self._facts[old_fact_id] = MemoryFact(
            **{**asdict(old), "valid_to": valid_to}
        )
        self.add(new_fact)

    def query(self, text: str, active_only: bool = True, limit: int = 20) -> tuple[MemoryFact, ...]:
        terms = _query_terms(text)
        scored: list[tuple[int, MemoryFact]] = []
        for fact in self._facts.values():
            if active_only and not fact.active:
                continue
            haystack = f"{fact.subject} {fact.predicate} {fact.value} {fact.source_locator}".lower()
            score = sum(1 for term in terms if term in haystack)
            if score or not terms:
                scored.append((score, fact))
        scored.sort(key=lambda pair: (-pair[0], pair[1].fact_id))
        return tuple(fact for _, fact in scored[:limit])

    def dump_json(self) -> str:
        return json.dumps([asdict(fact) for fact in sorted(self._facts.values(), key=lambda f: f.fact_id)], ensure_ascii=False, indent=2)


@dataclass(frozen=True)
class TokenRecord:
    source_class: str
    locator: str
    estimated_tokens: int
    chars: int
    canonical: bool
    cached: bool = False


class TokenLedger:
    def __init__(self) -> None:
        self.records: list[TokenRecord] = []

    def add_text(self, source_class: str, locator: str, text: str, *, canonical: bool | None = None, cached: bool = False) -> TokenRecord:
        clean = redact_secrets(text)
        record = TokenRecord(
            source_class=source_class,
            locator=locator,
            estimated_tokens=estimate_tokens(clean),
            chars=len(clean),
            canonical=is_canonical_locator(locator) if canonical is None else canonical,
            cached=cached,
        )
        self.records.append(record)
        return record

    def summary(self) -> dict[str, Any]:
        by_class: dict[str, int] = {}
        total = 0
        for record in self.records:
            total += record.estimated_tokens
            by_class[record.source_class] = by_class.get(record.source_class, 0) + record.estimated_tokens
        return {
            "estimated_tokens": total,
            "by_source_class": dict(sorted(by_class.items())),
            "record_count": len(self.records),
        }


class SafeOptionalCompressor:
    """Adapter for LLMLingua-like compressors with canonical fail-closed semantics."""

    def __init__(self, backend: Callable[[str], str] | None = None) -> None:
        self.backend = backend

    def compress(self, text: str, locator: str) -> tuple[str, bool]:
        if is_canonical_locator(locator):
            return text, False
        if self.backend is None:
            return text, False
        try:
            compressed = self.backend(text)
        except Exception:
            return text, False
        if not isinstance(compressed, str) or not compressed.strip():
            return text, False
        return compressed, compressed != text


@dataclass(frozen=True)
class ModelRoutingDecision:
    requested_surface: str
    preferred_model: str
    escalation_model: str
    selectable: bool
    reason: str


class ModelRouter:
    """Advisory routing only; it never claims to change the ChatGPT model itself."""

    TERRA_SURFACES = {"work", "codex", "api"}

    def choose(self, surface: str, *, risk: str = "normal", complexity: str = "normal") -> ModelRoutingDecision:
        normalized_surface = surface.strip().lower().replace(" ", "_")
        high = risk.lower() in {"high", "critical"} or complexity.lower() in {"high", "xhigh", "max"}
        if normalized_surface in self.TERRA_SURFACES:
            if high:
                return ModelRoutingDecision(surface, "gpt-5.6-sol", "gpt-5.6-sol", True, "High-risk/complex reasoning stays on Sol.")
            return ModelRoutingDecision(surface, "gpt-5.6-terra", "gpt-5.6-sol", True, "Terra balances capability and cost; escalate to Sol when needed.")
        return ModelRoutingDecision(
            surface,
            "gpt-5.6-sol",
            "gpt-5.6-sol",
            False,
            "GPT-5.6 Terra is not selectable in standard ChatGPT conversations/Scheduled Tasks; routing must occur in Work, Codex or API.",
        )


class ContextEfficiencyEngine:
    """Facade combining repo-map/retrieval/compression/memory/telemetry primitives."""

    def __init__(self) -> None:
        self.packer = ContextPacker()
        self.repo_mapper = RepoMapper()
        self.output_compactor = ToolOutputCompactor()
        self.trajectory = TrajectoryCondenser()
        self.memory = TemporalMemory()
        self.ledger = TokenLedger()
        self.model_router = ModelRouter()

    def build_pack(self, query: str, items: Sequence[ContextItem], budget_tokens: int = 12000) -> ContextPack:
        for item in items:
            self.ledger.add_text(item.kind, item.locator, item.text, canonical=item.resolved_canonical)
        return self.packer.pack_fail_open(query, items, budget_tokens)
