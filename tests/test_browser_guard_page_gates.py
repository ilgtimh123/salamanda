from __future__ import annotations

from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
EXT = ROOT / "extensions" / "salamanda-worker-controller"


class BrowserGuardPageGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.service = (EXT / "service_worker.js").read_text(encoding="utf-8")
        cls.content = (EXT / "content_script.js").read_text(encoding="utf-8")

    def test_content_script_classifies_auth_captcha_and_conversation_limit(self):
        self.assertIn('return "captcha_required"', self.content)
        self.assertIn('return "auth_required"', self.content)
        self.assertIn('return "conversation_limit"', self.content)
        self.assertIn("pageGateReason: pageGateReason()", self.content)

    def test_generic_missing_composer_does_not_trigger_rollover(self):
        generic = self.service.split('if (reason === "composer_missing")', 1)[1].split("current.retry_count", 1)[0]
        self.assertIn('current.runtime_state = "VERIFY"', generic)
        self.assertNotIn("openReplacementTab", generic)

    def test_only_explicit_conversation_limit_can_rollover_for_missing_composer(self):
        block = self.service.split('reason === "conversation_limit"', 1)[1].split('if (reason === "conversation_limit")', 1)[0]
        self.assertIn("openReplacementTab(current)", block)
        self.assertIn("current.pending.rollover_count < 1", block)

    def test_auth_and_captcha_fail_closed_to_waiting_user(self):
        block = self.service.split('if (reason === "auth_required" || reason === "captcha_required")', 1)[1].split(
            'if (\n    reason === "conversation_limit"', 1
        )[0]
        self.assertIn('current.runtime_state = "WAITING_USER"', block)
        self.assertNotIn("scheduleRetry", block)
        self.assertNotIn("openReplacementTab", block)

    def test_post_submission_auth_or_captcha_never_replays(self):
        poll = self.service.split("async function pollWorker", 1)[1].split("async function handleDispatchAlarm", 1)[0]
        self.assertIn('result.pageGateReason === "auth_required"', poll)
        self.assertIn('result.pageGateReason === "captcha_required"', poll)
        self.assertIn('worker.runtime_state = "WAITING_USER"', poll)
        self.assertIn('result.pageGateReason === "conversation_limit" && !result.nonceSeen', poll)
        self.assertIn('worker.runtime_state = "VERIFY"', poll)


if __name__ == "__main__":
    unittest.main()
