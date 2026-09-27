from __future__ import annotations

from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
SERVICE_WORKER = ROOT / "extensions" / "salamanda-worker-controller" / "service_worker.js"


class BrowserGuardHardeningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SERVICE_WORKER.read_text(encoding="utf-8")

    def test_retry_and_poll_alarms_have_30_second_floor(self):
        self.assertIn("const MIN_ALARM_DELAY_MS = 30_000;", self.source)
        self.assertIn("const RETRY_DELAY_MS = MIN_ALARM_DELAY_MS;", self.source)
        self.assertIn("const POLL_DELAY_MS = MIN_ALARM_DELAY_MS;", self.source)
        self.assertIn("const POLL_RUNNING_MS = MIN_ALARM_DELAY_MS;", self.source)
        self.assertGreaterEqual(self.source.count("Math.max(MIN_ALARM_DELAY_MS"), 2)
        self.assertNotRegex(self.source, r"const RETRY_DELAY_MS = (?:15|20)_000")
        self.assertNotRegex(self.source, r"const POLL_DELAY_MS = (?:15|20)_000")

    def test_shared_state_external_entrypoints_are_serialized(self):
        self.assertIn("let controllerOperationQueue = Promise.resolve();", self.source)
        self.assertIn("function serializeControllerOperation(operation)", self.source)
        self.assertIn("chrome.alarms.onAlarm.addListener", self.source)
        self.assertIn("chrome.tabs.onRemoved.addListener", self.source)
        self.assertIn("chrome.runtime.onMessage.addListener", self.source)
        self.assertGreaterEqual(self.source.count("serializeControllerOperation("), 7)
        self.assertIn("void serializeControllerOperation(initialize);", self.source)

    def test_alarm_callback_awaits_actual_mutation_inside_serializer(self):
        match = re.search(
            r"chrome\.alarms\.onAlarm\.addListener\(\(alarm\) => \{(?P<body>.*?)\n\}\);",
            self.source,
            re.S,
        )
        self.assertIsNotNone(match)
        body = match.group("body")
        self.assertIn("serializeControllerOperation(async () =>", body)
        self.assertIn("await handleDispatchAlarm", body)
        self.assertIn("await handleRetryAlarm", body)
        self.assertIn("await pollWorker", body)


if __name__ == "__main__":
    unittest.main()
