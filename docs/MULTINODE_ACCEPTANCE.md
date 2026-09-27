# Salamanda Multi-Node Production Acceptance

Use this after installing or updating a remote execution node. `salamanda nodes` only proves that health/capacity can be read. `salamanda nodes-acceptance` proves that the execution path actually works.

## What the acceptance command verifies

For every selected enabled node it verifies:

1. authenticated health endpoint is reachable;
2. observed operating system matches the configured node OS;
3. a node configured with GPU is actually detected with a GPU;
4. a real remote child process can be launched;
5. stdout from that process can be observed by the controller;
6. a changed file can be synchronized back through the normal delta protocol;
7. the acceptance job can be cleaned up;
8. on configured GPU nodes, `nvidia-smi` executes successfully and reports GPU data.

The command does not mutate Salamanda task state and does not call ChatGPT.

## Windows workstation

The Windows installer runs acceptance by default after the Scheduled Task starts:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_windows_node.ps1 `
  -ConfigPath .\config.toml `
  -NodeId win-gpu `
  -OpenLocalSubnetFirewall
```

A successful installation ends with:

```text
Acceptance PASS: remote spawn, sync-back and configured GPU probe are operational.
```

If network/firewall setup must be completed separately, installation can temporarily use `-SkipAcceptance`, but the node must not be treated as production-ready until the acceptance command passes.

## Linux controller

After Windows acceptance passes locally, run the same check from the Linux controller. This verifies the real network path from controller to workstation:

```bash
salamanda --config config.toml nodes-acceptance --node-id win-gpu --timeout-seconds 45
```

Expected top-level result:

```json
{
  "schema": 1,
  "ready": true,
  "nodes": [
    {
      "node_id": "win-gpu",
      "ready": true,
      "checks": {
        "health": "pass",
        "remote_spawn_and_sync": "pass",
        "nvidia_smi": "pass"
      }
    }
  ]
}
```

Then verify all enabled nodes together:

```bash
salamanda --config config.toml nodes-acceptance --timeout-seconds 45
```

Only after this returns `ready: true` should the Windows GPU node be admitted for production dispatch.

## Failure interpretation

- health fails: endpoint, token, firewall, node process or address is wrong/unavailable;
- runtime OS mismatch: the configured physical identity does not match the process that answered;
- spawn/sync fails: node-agent is reachable but the actual remote execution path is broken;
- GPU configured but not detected: driver/runtime or node configuration is wrong;
- `nvidia-smi` fails: GPU health metadata alone is insufficient; do not route CUDA work yet;
- timeout: the node may be overloaded or the remote process path is stuck; do not consume real work until resolved.

Acceptance jobs use deterministic bounded temporary workspaces and are cleaned after verification. They request only one CPU core, 64 MiB RAM, and no VRAM reservation for the GPU diagnostic command.
