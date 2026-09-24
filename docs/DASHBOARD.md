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
http://127.0.0.1:8770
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

All browser mutations must have the same `Origin` as the dashboard. Trusted non-browser clients may instead send:

```text
X-Salamanda-Control: 1
```

This header is an explicit local-control opt-in, not an authentication secret.

## Network safety

There is no RBAC because this deployment is single-user. That does not mean the dashboard should be exposed to the public Internet.

The default service binds to `127.0.0.1` and accepts only these Host values by default:

```text
127.0.0.1
localhost
::1
```

If the dashboard is intentionally accessed through a Tailscale/LAN hostname or address, add it explicitly:

```bash
export SALAMANDA_WEB_ALLOWED_HOSTS="127.0.0.1,localhost,100.64.0.10,my-server.tailnet.ts.net"
```

Recommended access patterns:

- SSH port forwarding;
- Tailscale/WireGuard with an explicit bind and allowed-host override;
- a private LAN with firewall rules.

The Host allowlist and same-origin mutation check protect the local control surface from ordinary CSRF and DNS-rebinding attacks. They are **not** a replacement for authentication if the service is made public.

Do not bind to `0.0.0.0` on an Internet-facing host without adding an authentication/reverse-proxy layer.
