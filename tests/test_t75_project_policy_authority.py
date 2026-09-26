from __future__ import annotations

import unittest

from salamanda.context_authority import (
    PolicyAwareContextPacker,
    PolicyAwareSafeOptionalCompressor,
    is_authoritative_locator,
    project_policy_locators,
)
from salamanda.context_efficiency import ContextItem, is_canonical_locator
from salamanda.runtime_context import build_compact_record, select_runtime_context


class T75ProjectPolicyAuthorityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = "nguyen1234asdasd/aff"
        self.policy_path = "GPT_MUST_READ_BEFORE_DOING.md"
        self.locator = f"repo://{self.repo}/{self.policy_path}"
        self.raw_required = project_policy_locators(self.repo, [self.policy_path])

    def test_runtime_context_catalog_policy_is_raw_when_declared_authoritative(self) -> None:
        raw = "MUST READ\n" + ("policy detail\n" * 200)
        compact = build_compact_record(raw, self.locator)
        self.assertNotEqual(compact.compact_text, raw)
        selected = select_runtime_context(
            raw,
            self.locator,
            enabled=True,
            cached_record=compact,
            authoritative=True,
        )
        self.assertEqual(selected.text, raw)
        self.assertFalse(selected.used_compact)
        self.assertEqual(selected.reason, "AUTHORITATIVE_RAW")

    def test_dynamic_policy_filename_does_not_need_static_canonical_marker(self) -> None:
        locator = "repo://example/project/policies/FUTURE_POLICY_NAME_42.md"
        raw_required = project_policy_locators(
            "example/project", ["policies/FUTURE_POLICY_NAME_42.md"]
        )
        self.assertFalse(is_canonical_locator(locator))
        self.assertTrue(
            is_authoritative_locator(locator, raw_required_locators=raw_required)
        )

    def test_authoritative_runtime_flag_outranks_valid_cached_compact(self) -> None:
        raw = "line\n" * 1000
        locator = "runtime://project-policy/current"
        compact = build_compact_record(raw, locator)
        selected = select_runtime_context(
            raw,
            locator,
            enabled=True,
            cached_record=compact,
            authoritative=True,
        )
        self.assertEqual(selected.reason, "AUTHORITATIVE_RAW")
        self.assertEqual(selected.raw_sha256, compact.raw_sha256)
        self.assertFalse(selected.used_compact)

    def test_context_packer_never_truncates_current_catalog_policy(self) -> None:
        raw = "AUTHORITATIVE PROJECT POLICY\n" + (
            "must obey current project policy\n" * 80
        )
        pack = PolicyAwareContextPacker(
            max_noncanonical_item_tokens=64,
            raw_required_locators=self.raw_required,
        ).pack(
            "project policy",
            [ContextItem(self.locator, raw, kind="project_policy")],
            budget_tokens=1024,
        )
        self.assertEqual(len(pack.items), 1)
        item = pack.items[0]
        self.assertTrue(item.canonical)
        self.assertFalse(item.truncated)
        self.assertEqual(item.text, raw)

    def test_oversized_catalog_policy_is_omitted_not_truncated(self) -> None:
        raw = "RAW POLICY\n" + ("critical authority detail\n" * 500)
        pack = PolicyAwareContextPacker(
            max_noncanonical_item_tokens=64,
            raw_required_locators=self.raw_required,
        ).pack(
            "policy",
            [ContextItem(self.locator, raw, kind="project_policy")],
            budget_tokens=128,
        )
        self.assertEqual(pack.items, ())
        self.assertIn(self.locator, pack.omitted_locators)

    def test_explicit_false_cannot_downgrade_current_catalog_policy(self) -> None:
        raw = "CURRENT POLICY MUST REMAIN RAW"
        pack = PolicyAwareContextPacker(
            raw_required_locators=self.raw_required,
        ).pack(
            "policy",
            [ContextItem(self.locator, raw, canonical=False)],
            budget_tokens=256,
        )
        self.assertTrue(pack.items[0].canonical)
        self.assertFalse(pack.items[0].truncated)
        self.assertEqual(pack.items[0].text, raw)

    def test_lossy_compressor_bypasses_current_catalog_policy(self) -> None:
        raw = "AUTHORITATIVE PROJECT POLICY: never mutate main directly"
        compressor = PolicyAwareSafeOptionalCompressor(
            lambda _text: "lossy summary",
            raw_required_locators=self.raw_required,
        )
        value, changed = compressor.compress(raw, self.locator)
        self.assertEqual(value, raw)
        self.assertFalse(changed)

    def test_unlisted_project_source_remains_non_authoritative(self) -> None:
        source = f"repo://{self.repo}/src/app.py"
        self.assertFalse(
            is_authoritative_locator(source, raw_required_locators=self.raw_required)
        )

    def test_policy_locator_builder_rejects_parent_traversal(self) -> None:
        with self.assertRaises(ValueError):
            project_policy_locators(self.repo, ["../outside.md"])


if __name__ == "__main__":
    unittest.main()
