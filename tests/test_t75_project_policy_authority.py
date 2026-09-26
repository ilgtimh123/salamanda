from __future__ import annotations

import unittest

from salamanda.context_authority import (
    PolicyAwareContextPacker,
    PolicyAwareSafeOptionalCompressor,
    is_authoritative_locator,
    project_policy_locators,
)
from salamanda.context_efficiency import ContextItem, is_canonical_locator


class T75ProjectPolicyAuthorityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = "nguyen1234asdasd/aff"
        self.policy_path = "GPT_MUST_READ_BEFORE_DOING.md"
        self.policy_locator = f"repo://{self.repo}/{self.policy_path}"
        self.raw_required = project_policy_locators(self.repo, [self.policy_path])

    def test_dynamic_catalog_policy_is_raw_authoritative_without_filename_hardcoding(self) -> None:
        # Static Core/Dispatch classification is not the source of project-policy
        # authority. Current catalog policy paths are supplied explicitly.
        self.assertFalse(is_canonical_locator(self.policy_locator))
        self.assertTrue(
            is_authoritative_locator(
                self.policy_locator,
                raw_required_locators=self.raw_required,
            )
        )

    def test_context_packer_does_not_bound_or_truncate_current_project_policy(self) -> None:
        raw = "AUTHORITATIVE PROJECT POLICY\n" + ("must obey current project policy\n" * 80)
        pack = PolicyAwareContextPacker(
            max_noncanonical_item_tokens=64,
            raw_required_locators=self.raw_required,
        ).pack(
            "project policy",
            [ContextItem(self.policy_locator, raw, kind="project_policy")],
            budget_tokens=1024,
        )
        self.assertEqual(len(pack.items), 1)
        item = pack.items[0]
        self.assertTrue(item.canonical)
        self.assertFalse(item.truncated)
        self.assertEqual(item.text, raw)

    def test_explicit_false_cannot_downgrade_catalog_policy_authority(self) -> None:
        raw = "CURRENT POLICY MUST REMAIN RAW"
        pack = PolicyAwareContextPacker(
            raw_required_locators=self.raw_required,
        ).pack(
            "policy",
            [ContextItem(self.policy_locator, raw, canonical=False)],
            budget_tokens=256,
        )
        self.assertEqual(pack.items[0].text, raw)
        self.assertTrue(pack.items[0].canonical)
        self.assertFalse(pack.items[0].truncated)

    def test_optional_lossy_compressor_refuses_current_project_policy(self) -> None:
        raw = "AUTHORITATIVE PROJECT POLICY: never mutate main directly"
        compressor = PolicyAwareSafeOptionalCompressor(
            lambda _text: "lossy summary",
            raw_required_locators=self.raw_required,
        )
        value, changed = compressor.compress(raw, self.policy_locator)
        self.assertEqual(value, raw)
        self.assertFalse(changed)

    def test_unlisted_project_file_remains_eligible_for_bounded_context(self) -> None:
        source = f"repo://{self.repo}/src/app.py"
        self.assertFalse(
            is_authoritative_locator(source, raw_required_locators=self.raw_required)
        )

    def test_policy_locator_builder_rejects_parent_traversal(self) -> None:
        with self.assertRaises(ValueError):
            project_policy_locators(self.repo, ["../outside.md"])


if __name__ == "__main__":
    unittest.main()
