from __future__ import annotations

from dataclasses import replace
from typing import Iterable, Sequence

from .context_efficiency import (
    ContextItem,
    ContextPack,
    ContextPacker,
    SafeOptionalCompressor,
    is_canonical_locator,
)


def _normalize_locator(locator: str) -> str:
    return locator.replace("\\", "/").strip().rstrip("/")


def project_policy_locators(repo_full_name: str, policy_paths: Iterable[str]) -> tuple[str, ...]:
    """Build exact raw-authority locators from current project-catalog policy paths."""
    repo = repo_full_name.strip().strip("/")
    if not repo or "/" not in repo:
        raise ValueError("repo_full_name must be owner/name")
    locators: list[str] = []
    seen: set[str] = set()
    for path in policy_paths:
        clean = str(path).replace("\\", "/").strip().lstrip("/")
        if not clean or clean.startswith("../") or "/../" in f"/{clean}":
            raise ValueError(f"unsafe project policy path: {path!r}")
        locator = _normalize_locator(f"repo://{repo}/{clean}")
        if locator not in seen:
            locators.append(locator)
            seen.add(locator)
    return tuple(locators)


def is_authoritative_locator(
    locator: str,
    *,
    raw_required_locators: Iterable[str] = (),
) -> bool:
    """Classify static canonical sources or exact caller-bound raw authority."""
    if is_canonical_locator(locator):
        return True
    normalized = _normalize_locator(locator)
    required = {_normalize_locator(value) for value in raw_required_locators}
    return normalized in required


class PolicyAwareContextPacker(ContextPacker):
    """Context packer that cannot truncate current catalog-bound project policy."""

    def __init__(
        self,
        max_noncanonical_item_tokens: int = 1800,
        *,
        raw_required_locators: Iterable[str] = (),
    ) -> None:
        super().__init__(max_noncanonical_item_tokens=max_noncanonical_item_tokens)
        self.raw_required_locators = tuple(
            _normalize_locator(value) for value in raw_required_locators
        )

    def _bind_authority(self, items: Sequence[ContextItem]) -> tuple[ContextItem, ...]:
        bound: list[ContextItem] = []
        for item in items:
            if is_authoritative_locator(
                item.locator,
                raw_required_locators=self.raw_required_locators,
            ):
                # A stale/explicit false hint cannot downgrade current catalog policy.
                bound.append(replace(item, canonical=True))
            else:
                bound.append(item)
        return tuple(bound)

    def pack(
        self,
        query: str,
        items: Sequence[ContextItem],
        budget_tokens: int = 12000,
    ) -> ContextPack:
        return super().pack(query, self._bind_authority(items), budget_tokens)

    def pack_fail_open(
        self,
        query: str,
        items: Sequence[ContextItem],
        budget_tokens: int = 12000,
    ) -> ContextPack:
        return super().pack_fail_open(query, self._bind_authority(items), budget_tokens)


class PolicyAwareSafeOptionalCompressor(SafeOptionalCompressor):
    """Optional compressor that always bypasses catalog-bound project policy."""

    def __init__(
        self,
        backend=None,
        *,
        raw_required_locators: Iterable[str] = (),
    ) -> None:
        super().__init__(backend)
        self.raw_required_locators = tuple(
            _normalize_locator(value) for value in raw_required_locators
        )

    def compress(self, text: str, locator: str) -> tuple[str, bool]:
        if is_authoritative_locator(
            locator,
            raw_required_locators=self.raw_required_locators,
        ):
            return text, False
        return super().compress(text, locator)
