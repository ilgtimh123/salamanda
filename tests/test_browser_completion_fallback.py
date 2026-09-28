import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CONTENT = (ROOT / "extensions" / "salamanda-worker-controller" / "content_script.js").read_text(encoding="utf-8")


class BrowserCompletionFallbackTests(unittest.TestCase):
    def test_nonce_detection_uses_full_dom_not_bounded_prefix(self):
        self.assertIn("function fullPageText()", CONTENT)
        self.assertIn("return fullPageText().includes(nonce)", CONTENT)
        self.assertNotIn("visiblePageText().includes(nonce)", CONTENT)

    def test_nonce_detection_still_uses_structured_turns_first(self):
        self.assertIn("CONVERSATION_TURN_SELECTORS", CONTENT)
        self.assertIn("function conversationTurnNodes()", CONTENT)
        self.assertIn("conversationTurnNodes().some", CONTENT)

    def test_completion_fallback_requires_assistant_evidence_after_nonce(self):
        self.assertIn("ASSISTANT_CONTENT_SELECTORS", CONTENT)
        self.assertIn("ASSISTANT_ACTION_SELECTORS", CONTENT)
        self.assertIn("function exactNonceElement(nonce)", CONTENT)
        self.assertIn("function assistantEvidenceAfterNonce(nonce)", CONTENT)
        self.assertIn("nodeFollows(origin, candidate)", CONTENT)
        self.assertIn("return assistantEvidenceAfterNonce(nonce)", CONTENT)

    def test_fallback_remains_fail_closed(self):
        self.assertIn('return role === "assistant"', CONTENT)
        self.assertIn("Page text alone is never", CONTENT)
        self.assertNotIn("return fullPageText().includes(nonce) &&", CONTENT)


if __name__ == "__main__":
    unittest.main()
