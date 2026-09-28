import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CONTENT = (ROOT / "extensions" / "salamanda-worker-controller" / "content_script.js").read_text(encoding="utf-8")


class BrowserCompletionFallbackTests(unittest.TestCase):
    def test_nonce_detection_falls_back_to_conversation_turns(self):
        self.assertIn("CONVERSATION_TURN_SELECTORS", CONTENT)
        self.assertIn("function conversationTurnNodes()", CONTENT)
        self.assertIn("conversationTurnNodes().some", CONTENT)

    def test_completion_fallback_requires_assistant_markup_after_nonce(self):
        self.assertIn("ASSISTANT_CONTENT_SELECTORS", CONTENT)
        self.assertIn("function turnLooksAssistant(node)", CONTENT)
        self.assertIn("nodes.slice(nonceNodeIndex + 1).some", CONTENT)
        self.assertIn("turnLooksAssistant(node)", CONTENT)

    def test_fallback_remains_fail_closed(self):
        self.assertIn('return role === "assistant"', CONTENT)
        self.assertNotIn("visiblePageText().includes(nonce)", CONTENT)


if __name__ == "__main__":
    unittest.main()
