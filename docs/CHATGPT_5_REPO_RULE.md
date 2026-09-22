# Five-chat / five-repository operating rule

This rule keeps ChatGPT context bounded while Salamanda keeps execution state durable in Git.

## Slot model

Use at most five active project chats. Each chat owns exactly one repository slot:

| Slot | Default repository | Responsibility |
|---|---|---|
| Chat A | `telehub` | TeleHub work only |
| Chat B | `AI-comment` | AI-comment work only |
| Chat C | `training` | Model/data-curation work only |
| Chat D | `aff` | Affiliate pipeline work only |
| Chat E | `AI-dance` | AI-dance work only |

The mapping is operational policy, not a hard-coded product limit. Change the registry if a different five repos are active.

## Rules every chat must follow

1. **One chat, one repository.** Do not carry implementation state for another repo in the same chat unless a cross-repo task is explicitly declared.
2. **Git is the durable memory.** A chat must not rely on its transcript as the only source of task state. Before delegating work, write a task file under `.agent/tasks/`.
3. **Every task is executable.** It must contain a unique ID, objective, allowed paths, timeout, acceptance criteria, validation commands, and a result branch.
4. **Every task names its result.** The expected destination is `agent/<TASK-ID>` plus `.agent/results/<TASK-ID>.json` on that branch.
5. **No vague "continue" tasks.** State exactly what remains, what counts as done, and what must not change.
6. **Before issuing a successor task, inspect the predecessor result branch/result manifest.** Do not assume the local worker succeeded merely because time elapsed.
7. **Conversation rotation is allowed.** When a chat becomes too long, write/update `.agent/chat/HANDOFF.md` in that repo with current goal, important decisions, open tasks, branch/commit IDs, known failures, and next actions. The replacement chat reads Git first and continues from that handoff.
8. **Cross-repo work uses dependencies, not shared chat context.** Split it into one task per repo and write explicit dependency/commit references in the task bodies.
9. **ChatGPT does not wait in the background.** The server-side controller owns waiting, retries, execution, test, and push. A later ChatGPT turn reviews Git state.
10. **Never put secrets in task files.** Refer to server-side environment variables or secret stores by name only.

## Canonical flow

```text
Chat A (TeleHub)
  -> pushes .agent/tasks/TELEHUB-....md to main
  -> ends/continues other discussion

Salamanda
  -> fetches TeleHub on its next scan
  -> claims task in SQLite
  -> creates isolated worktree + agent branch
  -> runs configured agent
  -> verifies changed paths
  -> runs acceptance tests
  -> writes result manifest
  -> commit + push branch immediately

Later Chat A
  -> reads result branch/result manifest
  -> reviews diff/test outcome
  -> creates next task only if needed
```

## Handoff template

```md
# Chat handoff

- Repo: owner/name
- Current objective:
- Last reviewed main commit:
- Active task IDs:
- Result branches:
- Decisions that must be preserved:
- Known failure/output:
- Next action:
```

This structure is intentionally transcript-independent: a fresh chat can recover by reading the repository.
