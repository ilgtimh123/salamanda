import json
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
EXT = ROOT / "extensions" / "salamanda-worker-controller"
MANIFEST = json.loads((EXT / "manifest.json").read_text(encoding="utf-8"))
OPTIONS = (EXT / "options.js").read_text(encoding="utf-8")
OPTIONS_HTML = (EXT / "options.html").read_text(encoding="utf-8")


class BrowserRuntimeGuardTests(unittest.TestCase):
    def test_extension_version_bumped_for_runtime_cutover(self):
        self.assertEqual("0.2.0", MANIFEST["version"])

    def test_unknown_message_is_classified_as_runtime_mismatch(self):
        self.assertIn('result?.reason === "unknown_message"', OPTIONS)
        self.assertIn("runtime mismatch", OPTIONS)
        self.assertIn("không phải lỗi worker", OPTIONS)

    def test_operator_can_reload_extension_runtime_without_rebinding_tabs(self):
        self.assertIn('id="reload-runtime"', OPTIONS_HTML)
        self.assertIn('$("#reload-runtime").addEventListener', OPTIONS)
        self.assertIn("chrome.runtime.reload()", OPTIONS)
        self.assertIn("Các tab ChatGPT và binding trong storage được giữ nguyên", OPTIONS)

    def test_controller_open_performs_probe_only_reconcile(self):
        self.assertIn('await reconcilePending({ silent: true })', OPTIONS)
        self.assertIn('type: "SALAMANDA_RECONCILE_NOW"', OPTIONS)
        self.assertNotIn('type: "SALAMANDA_DISPATCH_PROMPT"', OPTIONS)

    def test_legacy_saigon_timezone_alias_is_not_reported_as_mismatch(self):
        self.assertIn('["Asia/Saigon", "Asia/Ho_Chi_Minh"]', OPTIONS)
        self.assertIn("timezonesEquivalent", OPTIONS)
        self.assertIn("alias tương đương", OPTIONS)


if __name__ == "__main__":
    unittest.main()
