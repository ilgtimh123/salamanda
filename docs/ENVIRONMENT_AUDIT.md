# Environment audit

Salamanda audits repository runtime prerequisites after every clone/fetch/scan and before a pending task can be atomically claimed for execution.

The audit is host-local knowledge. It does not publish secret values to Git, task results, status branches, or the dashboard.

## What is inspected

Salamanda inspects four sources:

1. runtime profiles configured in the local Salamanda `config.toml`;
2. explicit `required_env` declarations in task front matter and individual steps;
3. common environment-template files such as `.env.example`, `.env.sample`, `.env.template`, and `.env.dist`;
4. bounded static references to environment variables in common source files, for example `os.environ.get("NAME")` and `process.env.NAME`.

Template/source discovery is advisory. Explicit task requirements and missing runtime profiles are blocking.

## Task declarations

A task can declare variables required by every step:

```toml
required_env = ["DATASET_ROOT"]
```

A step can declare additional profile-specific variables:

```toml
[[steps]]
id = "corpus-test"
argv = ["python", "scripts/run.py"]
profile = "project"
required_env = ["VIDEO_ROOT"]
```

The environment audit resolves required variables against the exact runtime profile selected by the step. Values may come from the Salamanda process environment, the profile `environment` table, or the profile `env_file`.

## Blocking semantics

These conditions block new task claims while keeping the task at zero attempts:

- a referenced step profile does not exist on the host;
- an explicit `required_env` variable has no non-empty value in the selected profile environment.

The atomic claim gate uses a separate `repo_environment_blocked:<repo-id>` control. This is intentionally distinct from dashboard fail-closed suspension.

Once a later scan proves that all blocking inputs are present, the environment block is cleared automatically and queued tasks can be claimed normally.

## Advisory warnings

An empty variable found only in an environment template, or an environment reference found by static source scanning, is reported as a warning but does not independently block dispatch. Static discovery cannot reliably know whether every reference is mandatory at runtime.

To make an input deterministic and blocking, declare it in `required_env`.

## Evidence

The latest sanitized audit is written locally under:

```text
<workspace>/environment_audit/<repo-id>.json
```

Only variable names, profile names, task/step identifiers, issue classes, and scan counts are stored. Environment values are never included.

Repository Manager also receives a compact `ENVIRONMENT BLOCKED` or `ENVIRONMENT WARNING` notice through the repository scan status so missing inputs are visible immediately after the clone/scan.
