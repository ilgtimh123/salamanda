import json
import re
import unittest
from collections import Counter
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
EXT = ROOT / "extensions" / "salamanda-worker-controller"


class BrowserGuardControllerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = json.loads((EXT / "manifest.json").read_text(encoding="utf-8"))
        cls.defaults = json.loads((EXT / "workers.json").read_text(encoding="utf-8"))
        service_name = cls.manifest["background"]["service_worker"]
        cls.service_worker = (EXT / service_name).read_text(encoding="utf-8")
        cls.content_script = (EXT / "content_script.js").read_text(encoding="utf-8")
        cls.options_js = (EXT / "options.js").read_text(encoding="utf-8")
        cls.options_html = (EXT / "options.html").read_text(encoding="utf-8")

    def test_required_assets_exist(self):
        required = {
            "manifest.json",
            "workers.json",
            "guard_service_worker.js",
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
        self.assertEqual("Salamanda Guard Controller", self.manifest["name"])
        self.assertEqual("guard_service_worker.js", self.manifest["background"]["service_worker"])
        self.assertEqual("module", self.manifest["background"]["type"])
        for permission in ("alarms", "storage", "tabs", "scripting"):
            self.assertIn(permission, self.manifest["permissions"])
        self.assertIn("https://chatgpt.com/*", self.manifest["host_permissions"])

    def test_exactly_ten_unique_guard_slots(self):
        guards = self.defaults["workers"]
        ids = [guard["worker_id"] for guard in guards]
        self.assertEqual(
            ["G00", "G06", "G12", "G18", "G24", "G30", "G36", "G42", "G48", "G54"],
            ids,
        )
        self.assertEqual(10, len(set(ids)))

    def test_guards_map_two_to_each_current_factory_worker(self):
        guards = self.defaults["workers"]
        expected_workers = {"W00", "W12", "W24", "W36", "W48"}
        counts = Counter(guard["factory_worker_id"] for guard in guards)
        self.assertEqual(expected_workers, set(counts))
        self.assertTrue(all(counts[worker] == 2 for worker in expected_workers))
        for worker in expected_workers:
            roles = {
                guard["guard_role"]
                for guard in guards
                if guard["factory_worker_id"] == worker
            }
            self.assertEqual({"primary", "backup"}, roles)

    def test_default_guard_schedules_are_independent_and_staggered(self):
        guards = self.defaults["workers"]
        anchors = [guard["anchor_time"] for guard in guards]
        self.assertEqual(10, len(set(anchors)))
        minutes = []
        for anchor in anchors:
            match = re.fullmatch(r"00:(\d{2})", anchor)
            self.assertIsNotNone(match, anchor)
            minutes.append(int(match.group(1)))
        self.assertEqual(list(range(0, 60, 6)), minutes)
        self.assertTrue(all(guard["interval_minutes"] == 60 for guard in guards))

    def test_guard_prompt_has_no_independent_factory_authority(self):
        self.assertIn("guard itself is NOT a Factory worker", self.service_worker)
        self.assertIn("Candidate Factory worker identity", self.service_worker)
        self.assertIn("CURRENT Core roster still contains it", self.service_worker)
        self.assertIn("Shift/lease protocol authorizes", self.service_worker)
        self.assertIn("another session/shift is fresh", self.service_worker)
        self.assertIn("do not duplicate work", self.service_worker)
        self.assertIn("Salamanda executors perform machine work", self.service_worker)
        self.assertNotIn("Salamanda worker ${", self.service_worker)

    def test_prompt_is_only_a_bootloader(self):
        self.assertIn("GPT-CONTROL-CORE/BOOTSTRAP.md", self.service_worker)
        self.assertIn("current Core + canonical GPT-DISPATCH", self.service_worker)
        for project in ("Wiki3D", "VietSubWord", "AFF"):
            self.assertNotIn(project, self.service_worker)

    def test_scheduler_uses_one_shot_alarm_per_guard(self):
        self.assertIn('const DISPATCH_PREFIX = "dispatch:"', self.service_worker)
        self.assertIn("chrome.alarms.create(`${DISPATCH_PREFIX}${guardId}`", self.service_worker)
        self.assertIn("chrome.alarms.create(`${DISPATCH_PREFIX}${slot.worker_id}`", self.service_worker)
        self.assertIn("computeNextRunMs", self.service_worker)
        self.assertNotIn("setInterval(", self.service_worker)
        self.assertNotIn("setInterval(", self.content_script)
        self.assertEqual(30_000, self._const_int("RETRY_DELAY_MS"))
        self.assertEqual(30_000, self._const_int("POLL_DELAY_MS"))

    def _const_int(self, name):
        match = re.search(rf"const {name} = ([\d_]+);", self.service_worker)
        self.assertIsNotNone(match, name)
        return int(match.group(1).replace("_", ""))

    def test_legacy_bindings_migrate_by_anchor_not_fake_worker_id(self):
        self.assertIn('const LEGACY_STORAGE_KEY = "salamanda_worker_controller_v1"', self.service_worker)
        self.assertIn("oldByAnchor", self.service_worker)
        self.assertIn("oldByAnchor.get(base.anchor_time)", self.service_worker)
        self.assertIn('controller_role: "wake_guard_only"', self.service_worker)

    def test_dispatch_is_idempotency_aware(self):
        self.assertIn("crypto.randomUUID()", self.service_worker)
        self.assertIn("Browser guard nonce:", self.service_worker)
        self.assertIn('result.reason === "already_submitted"', self.service_worker)
        self.assertIn("nonceSeen(nonce)", self.content_script)
        self.assertIn("confirmSubmitted", self.content_script)

    def test_ui_distinguishes_guard_from_factory_worker(self):
        self.assertIn("guard.factory_worker_id", self.options_js)
        self.assertIn("guard.guard_role", self.options_js)
        self.assertIn("Guard → Factory worker", self.options_html)
        self.assertIn("không phải Factory worker", self.options_html)
        self.assertIn("SALAMANDA_BIND_TAB", self.options_js)
        self.assertIn("SALAMANDA_RUN_NOW", self.options_js)

    def test_tab_ownership_and_rollover_are_bounded(self):
        self.assertIn("anotherSlotUsingTab", self.service_worker)
        self.assertIn('reason: "tab_already_bound"', self.service_worker)
        self.assertIn("pending.rollover_count >= 1", self.service_worker)
        self.assertIn("current.pending.rollover_count < 1", self.service_worker)
        self.assertIn('runtime_state = "WAITING_USER"', self.service_worker)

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
