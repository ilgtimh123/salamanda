import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SERVICE_WORKER = (ROOT / "extensions" / "salamanda-worker-controller" / "service_worker.js").read_text(encoding="utf-8")
OPTIONS = (ROOT / "extensions" / "salamanda-worker-controller" / "options.js").read_text(encoding="utf-8")


class BrowserManualReconcileTests(unittest.TestCase):
    def test_refresh_invokes_manual_reconcile_before_render(self):
        self.assertIn('type: "SALAMANDA_RECONCILE_NOW"', OPTIONS)
        refresh_start = OPTIONS.index('$("#refresh").addEventListener')
        refresh_body = OPTIONS[refresh_start:]
        self.assertIn('await reconcilePending()', refresh_body)

        reconcile_start = OPTIONS.index('async function reconcilePending')
        reconcile_end = OPTIONS.index('$("#workers").addEventListener', reconcile_start)
        reconcile_body = OPTIONS[reconcile_start:reconcile_end]
        self.assertLess(
            reconcile_body.index('SALAMANDA_RECONCILE_NOW'),
            reconcile_body.index('await render()'),
        )

    def test_manual_reconcile_probes_submitted_running_and_verify(self):
        self.assertIn('async function manualReconcilePendingWorkers()', SERVICE_WORKER)
        self.assertIn('["SUBMITTED", "RUNNING", "VERIFY"]', SERVICE_WORKER)
        self.assertIn('type: "SALAMANDA_GET_STATUS"', SERVICE_WORKER)

    def test_manual_reconcile_recovers_only_from_nonce_and_assistant_evidence(self):
        start = SERVICE_WORKER.index('async function manualReconcilePendingWorkers()')
        end = SERVICE_WORKER.index('async function handleDispatchAlarm', start)
        body = SERVICE_WORKER[start:end]
        self.assertIn('result.nonceSeen && result.responseAfterNonce', body)
        self.assertIn('worker.runtime_state = "IDLE"', body)
        self.assertIn('worker.pending.status = "OBSERVED_COMPLETE"', body)
        self.assertNotIn('SALAMANDA_DISPATCH_PROMPT', body)
        self.assertNotIn('dispatchAttempt(', body)
        self.assertNotIn('openReplacementTab(', body)

    def test_ambiguous_manual_probe_never_replays_prompt(self):
        start = SERVICE_WORKER.index('async function manualReconcilePendingWorkers()')
        end = SERVICE_WORKER.index('async function handleDispatchAlarm', start)
        body = SERVICE_WORKER[start:end]
        self.assertIn('manual reconcile will not replay the prompt', body)
        self.assertIn('worker.runtime_state = "VERIFY"', body)
        self.assertIn('worker.runtime_state = "SUBMITTED"', body)


if __name__ == "__main__":
    unittest.main()
