import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CONTENT = (ROOT / "extensions" / "salamanda-worker-controller" / "content_script.js").read_text(encoding="utf-8")


class BrowserCompletionFallbackTests(unittest.TestCase):
    def test_nonce_detection_scans_exact_text_nodes_across_full_dom(self):
        self.assertIn("function findNonceTextNode(nonce)", CONTENT)
        self.assertIn("document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT)", CONTENT)
        self.assertIn("return Boolean(findNonceTextNode(nonce))", CONTENT)

    def test_observed_chatgpt_user_dom_is_supported(self):
        self.assertIn("USER_MESSAGE_SELECTORS", CONTENT)
        self.assertIn("[data-user-message-bubble='true']", CONTENT)
        self.assertIn("[data-content-search-unit-key$=':user']", CONTENT)
        self.assertIn("function userMessageForNonce(nonce)", CONTENT)

    def test_observed_chatgpt_turn_root_is_supported(self):
        self.assertIn("TURN_ROOT_SELECTORS", CONTENT)
        self.assertIn("[data-turn-key]", CONTENT)
        self.assertIn("[data-content-search-turn-key]", CONTENT)
        self.assertIn("function promptTurnForNonce(nonce)", CONTENT)

    def test_observed_assistant_message_marker_is_supported(self):
        self.assertIn("[data-markdown-text-style='assistant-message']", CONTENT)
        self.assertIn("function turnHasAssistantContent(turnRoot)", CONTENT)
        self.assertIn("turnRoot && turnHasAssistantContent(turnRoot)", CONTENT)

    def test_completion_keeps_fail_closed_dom_order_fallback(self):
        self.assertIn("function comesAfter(referenceNode, candidateNode)", CONTENT)
        self.assertIn("function assistantEvidenceAfterNonce(nonce)", CONTENT)
        self.assertIn("comesAfter(nonceNode, candidate)", CONTENT)
        self.assertNotIn("return nonceSeen(nonce) && !isGenerating()", CONTENT)


if __name__ == "__main__":
    unittest.main()
