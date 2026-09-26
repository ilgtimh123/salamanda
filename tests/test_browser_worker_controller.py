import json
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
EXT = ROOT / "extensions" / "salamanda-worker-controller"


class BrowserWorkerControllerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = json.loads((EXT / "manifest.json").read_text(encoding="utf-8"))
        cls.defaults = json.loads((EXT / "workers.json").read_text(encoding="utf-8"))
        cls.service_worker = (EXT / "service_worker.js").read_text(encoding="utf-8")
        cls.content_script = (EXT / "content_script.js").read_text(encoding="utf-8")
        cls.options_js = (EXT / "options.js").read_text(encoding="utf-8")

    def test_required_assets_exist(self):
        required = {
            "manifest.json",
            "workers.json",
            "service_worker.js",
            "content_script.js",
            "options.html",
            "options.js",
            "launcher.html",
            "launcher.js",
            "ui.css",
            "README.md",
        }
        self.assertTrue(EXT.is_dir())
        self.assertEqual([], sorted(name for name in required if not (EXT / name).is_file()))

    def test_manifest_v3_and_chatgpt_scope(self):
        self.assertEqual(3, self.manifest["manifest_version"])
        self.assertEqual("service_worker.js", self.manifest["background"]["service_worker"])
        self.assertEqual("module", self.manifest["background"]["type"])
        self.assertIn("alarms", self.manifest["permissions"])
        self.assertIn("storage", self.manifest["permissions"])
        self.assertIn("tabs", self.manifest["permissions"])
        self.assertIn("scripting", self.manifest["permissions"])
        self.assertIn("https://chatgpt.com/*", self.manifest["host_permissions"])
        self.assertEqual("launcher.html", self.manifest["action"]["default_popup"])

    def test_exactly_ten_unique_workers(self):
        workers = self.defaults["workers"]
        ids = [worker["worker_id"] for worker in workers]
        self.assertEqual(
            ["W00", "W06", "W12", "W18", "W24", "W30", "W36", "W42", "W48", "W54"],
            ids,
        )
        self.assertEqual(10, len(ids))
        self.assertEqual(10, len(set(ids)))

    def test_default_schedules_are_independent_and_staggered(self):
        workers = self.defaults["workers"]
        anchors = [worker["anchor_time"] for worker in workers]
        self.assertEqual(10, len(set(anchors)))
        minutes = []
        for anchor in anchors:
            match = re.fullmatch(r"00:(\d{2})", anchor)
            self.assertIsNotNone(match, anchor)
            minutes.append(int(match.group(1)))
        self.assertEqual(list(range(0, 60, 6)), minutes)
        self.assertTrue(all(worker["interval_minutes"] == 60 for worker in workers))
        self.assertTrue(all(worker["enabled"] for worker in workers))

    def test_scheduler_uses_alarm_per_worker_not_background_tab_interval(self):
        self.assertIn('const DISPATCH_PREFIX = "dispatch:"', self.service_worker)
        self.assertIn("chrome.alarms.create(`${DISPATCH_PREFIX}${workerId}`", self.service_worker)
        self.assertIn("chrome.alarms.create(`${DISPATCH_PREFIX}${worker.worker_id}`", self.service_worker)
        self.assertIn("computeNextRunMs", self.service_worker)
        self.assertNotIn("setInterval(", self.service_worker)
        self.assertNotIn("setInterval(", self.content_script)

    def test_dispatch_is_idempotency_aware(self):
        self.assertIn("crypto.randomUUID()", self.service_worker)
        self.assertIn("Browser dispatch nonce:", self.service_worker)
        self.assertIn('result.reason === "already_submitted"', self.service_worker)
        self.assertIn("nonceSeen(nonce)", self.content_script)
        self.assertIn("confirmSubmitted", self.content_script)
        self.assertIn("max_retries", (EXT / "workers.json").read_text(encoding="utf-8"))

    def test_prompt_is_only_a_bootloader(self):
        self.assertIn("GPT-CONTROL-CORE/BOOTSTRAP.md", self.service_worker)
        self.assertIn("current Core + canonical GPT-DISPATCH", self.service_worker)
        self.assertNotIn("Wiki3D", self.service_worker)
        self.assertNotIn("VietSubWord", self.service_worker)
        self.assertNotIn("AFF", self.service_worker)

    def test_ui_can_bind_any_visible_chatgpt_tab(self):
        self.assertIn("chrome.tabs.query({})", self.options_js)
        self.assertIn("SALAMANDA_BIND_TAB", self.options_js)
        self.assertIn("SALAMANDA_OPEN_ALL_UNBOUND", self.options_js)
        self.assertIn("SALAMANDA_REPLACE_TAB", self.options_js)
        self.assertIn("SALAMANDA_RUN_NOW", self.options_js)

    def test_rollover_is_bounded_and_pending_survives_tab_recovery(self):
        self.assertIn("pending.rollover_count >= 1", self.service_worker)
        self.assertIn("current.pending.rollover_count < 1", self.service_worker)
        self.assertIn('runtime_state = "WAITING_USER"', self.service_worker)
        self.assertIn('worker.ever_bound ? "TAB_MISSING" : "UNBOUND"', self.service_worker)

        dispatch = self.service_worker.split("async function dispatchAttempt", 1)[1]
        self.assertLess(
            dispatch.index("const pending = preparePending"),
            dispatch.index("let tab = await getTab"),
            "pending slot must be durable before tab-loss/discard recovery schedules a retry",
        )

    def test_restart_reconciles_dispatch_retry_and_poll_alarms(self):
        reconcile = self.service_worker.split("async function reconcileSchedules", 1)[1].split(
            "function buildBootPrompt", 1
        )[0]
        self.assertIn("alarm.name.startsWith(DISPATCH_PREFIX)", reconcile)
        self.assertIn("alarm.name.startsWith(RETRY_PREFIX)", reconcile)
        self.assertIn("alarm.name.startsWith(POLL_PREFIX)", reconcile)
        self.assertIn("scheduleRetry(worker.worker_id", reconcile)
        self.assertIn("schedulePoll(worker.worker_id", reconcile)

    def test_tab_ownership_is_exclusive(self):
        self.assertIn("anotherWorkerUsingTab", self.service_worker)
        self.assertIn('reason: "tab_already_bound"', self.service_worker)

    def test_user_draft_is_never_overwritten(self):
        self.assertIn("composerText(composer).trim()", self.content_script)
        self.assertIn('reason: "composer_not_empty"', self.content_script)
        self.assertIn("automation will not overwrite it", self.content_script)
        self.assertIn('reason === "composer_not_empty"', self.service_worker)

    def test_completion_requires_assistant_response_after_nonce(self):
        self.assertIn("function responseAfterNonce", self.content_script)
        self.assertIn("responseAfterNonce: responseAfterNonce(message.nonce)", self.content_script)
        self.assertIn("result.nonceSeen && result.responseAfterNonce", self.service_worker)
        self.assertIn("MAX_STATUS_POLLS", self.service_worker)

    def test_content_script_can_be_reinjected_after_extension_reload(self):
        self.assertIn("chrome.scripting.executeScript", self.service_worker)
        self.assertIn('files: ["content_script.js"]', self.service_worker)


if __name__ == "__main__":
    unittest.main()
