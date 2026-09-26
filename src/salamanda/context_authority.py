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
    """Build exact raw-authority locators from the current project catalog.

    Policy identity is supplied by the caller from the authoritative catalog rather
    than inferred from policy filenames.  This keeps newly named policy files safe
    without teaching the context subsystem project-specific names.
    """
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
    """Return True for static canonical sources or caller-bound raw authority.

    Dynamic project policy is intentionally exact-locator based.  The caller must
    derive these locators from the current authoritative project catalog/policy
    generation; this module never guesses authority from filenames.
    """
    if is_canonical_locator(locator):
        return True
    normalized = _normalize_locator(locator)
    required = {_normalize_locator(value) for value in raw_required_locators}
    return normalized in required


class PolicyAwareContextPacker(ContextPacker):
    """ContextPacker that treats catalog-bound project policy as raw-authoritative."""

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
                # Explicit False is not allowed to downgrade current catalog policy.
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
        # Bind authority before entering the inherited fail-open path so an internal
        # packer error cannot downgrade a policy item back to ordinary context.
        return super().pack_fail_open(query, self._bind_authority(items), budget_tokens)


class PolicyAwareSafeOptionalCompressor(SafeOptionalCompressor):
    """Optional compressor that never compresses catalog-bound project policy."""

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
