# Task contract

Tasks are Markdown files with TOML front matter. Put them in `.agent/tasks/*.md` on the configured base branch.

## Required fields

- `id`: globally stable within that repository. Never recycle a completed ID.
- `status`: `pending`, `queued`, or `ready` for runnable work.
- `allowed_paths`: glob allowlist. Salamanda rejects edits outside this set.

## Strongly recommended fields

- `timeout_minutes`: hard timeout for the agent process.
- `base_branch`: branch used to create the worktree.
- `result_branch`: defaults to `agent/<id>`.
- `test_commands`: validation commands. By default Salamanda accepts only configured test command prefixes and rejects shell metacharacters.
- `commit_message`: final commit message.

The Markdown body is the implementation prompt. Include objective, constraints, required outputs, and acceptance criteria.

## Result contract

The worker writes `.agent/results/<TASK-ID>.json` on the result branch. A successful manifest contains task/repo IDs, status, attempt number, timestamps, changed paths, validation commands, and a tail of agent output.

Failed attempts are checkpointed when safe, retried with controller backoff, and expose the prior error to the next attempt.

## Large artifacts

Task files are capped at 512 KiB. Do not put datasets, model weights, videos, archives, or multi-gigabyte outputs directly in task Markdown or normal Git history. Store large artifacts in an appropriate artifact/object store or Git LFS when its limits fit, then put only the immutable reference/checksum in the task/result manifest.
