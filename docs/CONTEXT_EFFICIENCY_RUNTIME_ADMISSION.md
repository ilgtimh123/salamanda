# Context-efficiency runtime admission

This layer wires the already-merged context-efficiency substrate into Salamanda's legacy-agent retry prompt without changing canonical task intent.

## Activation

Set `SALAMANDA_CONTEXT_EFFICIENCY=1` in the Salamanda controller environment. The default remains disabled. Removing the variable restores the pre-admission prompt path.

## Runtime scope

Only `previous_error` retry context is compacted. The task body, hard rules, task identity, branch identity and allowed paths remain exact raw prompt content.

The runtime resolver accepts compact retry context only when all of these hold:

- the source is non-canonical;
- locator identity matches;
- the compact record was built from the current raw SHA-256;
- the compact text SHA-256 is intact;
- required diagnostic markers from the raw source remain present.

Any missing, stale, corrupt or semantically lossy compact record falls back to the exact current raw text. Core/Dispatch/canonical locators always use raw text.

## Evidence

`scripts/context_efficiency_admission.py` executes the production modules and records:

- raw vs selected retry token estimates;
- baseline vs optimized worker-prompt estimates;
- deterministic decision-equivalence for a critical stale-authority diagnostic;
- canonical no-loss behavior;
- missing/stale/corrupt/lossy fallback behavior.

`.github/workflows/context_efficiency_admission.yml` runs the benchmark and unit regressions on the self-hosted runner. It then deliberately mutates the stale-source resolver in the CI workspace and requires the admission benchmark to fail, proving the harness can detect a broken safety rule.

This evidence supports runtime admission only. It does not replace raw Factory acceptance evidence and it does not by itself authorize a Core control-law change.
