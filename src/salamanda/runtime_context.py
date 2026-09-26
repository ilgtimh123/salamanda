from __future__ import annotations

from dataclasses import dataclass
import re

from .context_efficiency import (
    ToolOutputCompactor,
    estimate_tokens,
    is_canonical_locator,
    sha256_text,
)

_DIAGNOSTIC_RE = re.compile(
    r"\b(error|failed|failure|fatal|exception|traceback|assert|warning|warn|denied|blocked)\b",
    re.I,
)


@dataclass(frozen=True)
class CompactContextRecord:
    raw_locator: str
    raw_sha256: str
    compact_text: str
    compact_sha256: str
    required_markers: tuple[str, ...] = ()


@dataclass(frozen=True)
class ContextSelection:
    text: str
    raw_locator: str
    raw_sha256: str
    used_compact: bool
    reason: str
    raw_estimated_tokens: int
    selected_estimated_tokens: int

    @property
    def reduction_tokens(self) -> int:
        return max(0, self.raw_estimated_tokens - self.selected_estimated_tokens)

    @property
    def reduction_ratio(self) -> float:
        if self.raw_estimated_tokens <= 0:
            return 0.0
        return self.reduction_tokens / self.raw_estimated_tokens


def diagnostic_markers(text: str, limit: int = 32) -> tuple[str, ...]:
    markers: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        clean = line.strip()
        if clean and _DIAGNOSTIC_RE.search(clean) and clean not in seen:
            markers.append(clean)
            seen.add(clean)
            if len(markers) >= limit:
                break
    return tuple(markers)


def build_compact_record(
    raw_text: str,
    raw_locator: str,
    *,
    compactor: ToolOutputCompactor | None = None,
    required_markers: tuple[str, ...] | None = None,
) -> CompactContextRecord:
    tool = compactor or ToolOutputCompactor(head_lines=12, tail_lines=12, diagnostic_lines=48)
    compacted = tool.compact(raw_text, raw_locator)
    markers = diagnostic_markers(raw_text) if required_markers is None else required_markers
    return CompactContextRecord(
        raw_locator=raw_locator,
        raw_sha256=compacted.raw_sha256,
        compact_text=compacted.compact_text,
        compact_sha256=sha256_text(compacted.compact_text),
        required_markers=tuple(markers),
    )


class VerifiedContextResolver:
    """Resolve compact context without allowing it to outrank current raw truth.

    Canonical sources and sources explicitly declared authoritative by their caller
    always use raw text. The explicit flag is required for dynamic authority such as
    project-local policy paths loaded from FactoryOS PROJECT_CATALOG; those filenames
    must not be hard-coded into this package. Non-authoritative compact records are
    accepted only when locator identity, current raw digest, compact digest and
    required diagnostic markers all validate.
    """

    @staticmethod
    def _selection(raw_text: str, raw_locator: str, text: str, used: bool, reason: str) -> ContextSelection:
        return ContextSelection(
            text=text,
            raw_locator=raw_locator,
            raw_sha256=sha256_text(raw_text),
            used_compact=used,
            reason=reason,
            raw_estimated_tokens=estimate_tokens(raw_text),
            selected_estimated_tokens=estimate_tokens(text),
        )

    def resolve(
        self,
        raw_text: str,
        raw_locator: str,
        record: CompactContextRecord | None,
        *,
        authoritative: bool = False,
    ) -> ContextSelection:
        if authoritative:
            return self._selection(raw_text, raw_locator, raw_text, False, "AUTHORITATIVE_RAW")
        if is_canonical_locator(raw_locator):
            return self._selection(raw_text, raw_locator, raw_text, False, "CANONICAL_RAW")
        if record is None:
            return self._selection(raw_text, raw_locator, raw_text, False, "MISSING_COMPACT_RAW")
        if record.raw_locator != raw_locator:
            return self._selection(raw_text, raw_locator, raw_text, False, "LOCATOR_MISMATCH_RAW")
        if record.raw_sha256 != sha256_text(raw_text):
            return self._selection(raw_text, raw_locator, raw_text, False, "STALE_SOURCE_RAW")
        if not record.compact_text.strip():
            return self._selection(raw_text, raw_locator, raw_text, False, "EMPTY_COMPACT_RAW")
        if record.compact_sha256 != sha256_text(record.compact_text):
            return self._selection(raw_text, raw_locator, raw_text, False, "CORRUPT_COMPACT_RAW")
        if any(marker not in record.compact_text for marker in record.required_markers):
            return self._selection(raw_text, raw_locator, raw_text, False, "LOSSY_REQUIRED_MARKER_RAW")
        return self._selection(raw_text, raw_locator, record.compact_text, True, "VERIFIED_COMPACT")


def select_runtime_context(
    raw_text: str,
    raw_locator: str,
    *,
    enabled: bool,
    cached_record: CompactContextRecord | None = None,
    authoritative: bool = False,
) -> ContextSelection:
    resolver = VerifiedContextResolver()
    if not enabled:
        return resolver._selection(raw_text, raw_locator, raw_text, False, "DISABLED_RAW")
    if authoritative:
        return resolver.resolve(raw_text, raw_locator, cached_record, authoritative=True)
    if is_canonical_locator(raw_locator):
        return resolver.resolve(raw_text, raw_locator, cached_record)
    record = cached_record if cached_record is not None else build_compact_record(raw_text, raw_locator)
    return resolver.resolve(raw_text, raw_locator, record)
