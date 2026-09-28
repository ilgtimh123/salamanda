import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CONTENT = (ROOT / "extensions" / "salamanda-worker-controller" / "content_script.js").read_text(encoding="utf-8")


class BrowserCompletionFallbackTests(unittest.TestCase):
    def test_nonce_detection_scans_exact_text_nodes_across_full_dom(self):
        self.assertIn("function findNonceTextNode(nonce)", CONTENT)
        self.assertIn("document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT)", CONTENT)
        self.assertIn("if (findNonceTextNode(nonce)) return true", CONTENT)

    def test_nonce_detection_keeps_structured_turn_fallback(self):
        self.assertIn("CONVERSATION_TURN_SELECTORS", CONTENT)
        self.assertIn("function conversationTurnNodes()", CONTENT)
        self.assertIn("conversationTurnNodes().some", CONTENT)

    def test_completion_requires_assistant_evidence_after_nonce_in_dom_order(self):
        self.assertIn("ASSISTANT_CONTENT_SELECTORS", CONTENT)
        self.assertIn("function comesAfter(referenceNode, candidateNode)", CONTENT)
        self.assertIn("function assistantEvidenceAfterNonce(nonce)", CONTENT)
        self.assertIn("comesAfter(nonceNode, candidate)", CONTENT)
        self.assertIn("return assistantEvidenceAfterNonce(nonce)", CONTENT)

    def test_completion_fallback_remains_fail_closed(self):
        self.assertIn('return role === "assistant"', CONTENT)
        self.assertNotIn("visiblePageText().includes(nonce)", CONTENT)
        self.assertNotIn("return nonceSeen(nonce) && !isGenerating()", CONTENT)


if __name__ == "__main__":
    unittest.main()
