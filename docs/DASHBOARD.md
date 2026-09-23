# Salamanda Dashboard v0.5

The dashboard is an observability and safe-control surface for a single-user Salamanda server. It is deliberately separate from the controller process.

## Start

Install the optional web dependencies:

```bash
pip install -e '.[dashboard]'
salamanda --config config.toml web
```

Default bind:

```text
http://127.0.0.1:8765
```

The production installer enables `salamanda-web.service` alongside the controller.

## Pages

- **Overview** — server metrics, running/queued/stalled/needs-GPT counts, repositories and resource groups.
- **Tasks** — searchable/filterable task table.
- **Task detail** — steps, health/progress, live journal/artifact log tail, local artifacts and immutable instruction snapshot.
- **Attention** — `NEEDS_GPT`, failed/spec conflicts and health `STALLED/UNKNOWN` conditions.
- **GPT summary** — compact machine-readable `/api/gpt/summary` endpoint.

## Live data

`/api/events` is an SSE stream used for counts and server metrics. Task detail pages additionally refresh task/log JSON while open.

## Controls

The web UI intentionally exposes only narrow state transitions:

- pause/resume **new dispatch**;
- cancel a task only while it is still `pending`/`retry`;
- retry result publication only while `publish_pending`.

It does **not** accept arbitrary shell commands and does not offer a force-kill button. Existing running/recovery/publication work continues when new dispatch is paused.

## Network safety

There is no RBAC because this deployment is single-user. That does not mean the dashboard should be exposed to the public Internet.

The default service binds to `127.0.0.1`. Recommended access patterns:

- SSH port forwarding;
- Tailscale/WireGuard with an explicit bind override;
- a private LAN with firewall rules.

Do not bind to `0.0.0.0` on an Internet-facing host without adding an authentication/reverse-proxy layer.
