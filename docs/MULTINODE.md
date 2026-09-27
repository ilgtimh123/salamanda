# Salamanda Multi-Node Execution

Salamanda keeps one canonical controller and can execute step-mode work on multiple physical machines. The browser/ChatGPT guard layer is only a wake-up transport; it is not part of execution placement.

## Recommended topology for the current two-machine setup

```text
ChatGPT guard tabs
        |
        | wake/reason
        v
Linux server (24/7)
Salamanda controller + local CPU executor
        |
        +---------------- authenticated node protocol ----------------+
                                                                     |
                                                                     v
                                                        Windows workstation
                                                        node-agent
                                                        Xeon / 32 GB / RTX 2080 8 GB
```

The Linux server remains the only controller and canonical scheduler. Do not run a second independent Salamanda controller on Windows. Windows runs only `salamanda node-agent`.

## Placement model

Task steps already name a runtime `profile`. Multi-node routing deliberately extends profiles instead of adding physical host names to every task.

Examples:

```toml
[[steps]]
id = "crawl"
argv = ["python", "crawl.py"]
profile = "cpu-any"
resource_group = "network"
idempotent = true

[[steps]]
id = "vision"
argv = ["python", "infer.py"]
profile = "gpu-win-heavy"
resource_group = "gpu-heavy"
idempotent = true
```

`cpu-any` may run on either compatible machine and normally prefers the server. `gpu-win-heavy` requires the Windows CUDA node. GPT does not need to choose a machine manually.

Profiles can constrain:

- placement: `local`, `auto`, or `remote`;
- operating system;
- capability labels such as `cuda`, `browser`, `desktop`, `ffmpeg`;
- minimum CPU admission budget;
- minimum available RAM;
- GPU requirement;
- minimum available VRAM;
- GPU slot count;
- preferred node;
- data-locality node(s);
- strict locality;
- whether small worktree changes are synchronized back.

## Resource accounting

There are two distinct controls:

1. `resource_group` limits logical concurrency classes such as `gpu-heavy`, `disk-heavy`, or `network`.
2. node admission checks the actual destination capacity: CPU budget, available RAM, GPU presence, free VRAM, and GPU slots.

For the RTX 2080 node, use one `gpu_slot` for heavy CUDA/VLM work unless a workload has been measured safe for concurrent GPU execution. This prevents two models from independently assuming the full 8 GB VRAM is available.

Node RAM is based on current free physical memory minus `reserve_ram_mb` and current Salamanda reservations. The example keeps a larger reserve on Windows so Chrome, drivers and interactive desktop work are not starved.

## WAITING_RESOURCE behavior

An unavailable machine is a scheduling condition, not a task failure.

Before a node-routed step consumes a step attempt, Salamanda probes compatible nodes. If none is currently available, the task remains a recoverable running plan with `WAITING_RESOURCE` in its durable reason and a short retry time. The controller thread returns to the pool so unrelated CPU work can continue.

Therefore:

- Windows powered off -> GPU work waits; CPU/server work continues;
- insufficient VRAM -> GPU work waits; it is not marked failed;
- Windows comes online later -> the next retry can claim it;
- no step retry budget is consumed merely because hardware is unavailable.

Once a remote job has actually been submitted, its deterministic job ID and durable node-placement are treated as an execution identity. Network uncertainty is reconciled against that same node/job rather than blindly executing the operation on another machine.

## Remote execution protocol

The controller talks to the node-agent through four authenticated endpoints:

```text
GET    /v1/health
POST   /v1/jobs
GET    /v1/jobs/<job-id>
DELETE /v1/jobs/<job-id>
```

Authentication uses a bearer secret from `token_env`. The secret is never stored in task files or committed configuration.

A remote job directory contains durable request, launch/process metadata, stdout and final result. Submitting the same deterministic job ID returns the existing job/result, making controller retries idempotency-aware.

## Worktree transfer and large data

Remote execution uses a bounded worktree snapshot without `.git`. The default example caps compressed code/worktree transfer at 64 MiB and caps synchronized changed files at 64 MiB.

This is intentional. Do **not** route multi-GB video datasets through GitHub or repeatedly copy them controller -> Windows -> controller.

For large media/model workloads:

- keep the data on the machine that owns it;
- use a locality profile such as `video-local-win`;
- pass a node-local path or artifact locator to the step;
- use `sync_back = false` when the large output should remain node-local;
- synchronize only metadata, manifests, hashes, reports, or small derived artifacts through the controller/Git result path.

A bundle that exceeds the configured bound fails closed instead of silently moving huge data.

## Security

The node-agent executes already-authorized Salamanda step argv. Treat it as a privileged execution service.

Production requirements:

- generate a long random `SALAMANDA_NODE_TOKEN` and set the same value in the Linux controller environment and Windows user/service environment;
- never commit that token;
- expose the Windows port only to the server/LAN/VPN; the installer can create a LocalSubnet firewall rule;
- prefer a private LAN, WireGuard/Tailscale-style private network, or an authenticated TLS reverse proxy if traffic crosses an untrusted network;
- do not expose the raw node-agent port to the public Internet;
- keep `work_root` on persistent storage so durable job identity survives reboot;
- remote profile secrets belong in the node-agent environment, not in transferred task metadata.

## Windows installation

1. Clone/update the Salamanda repository on Windows.
2. Copy `config.example.toml` to a local `config.toml` and replace `WINDOWS_PC_IP` with the workstation address visible from the server.
3. Set a secret in the Windows user environment, for example in PowerShell:

```powershell
[Environment]::SetEnvironmentVariable("SALAMANDA_NODE_TOKEN", "<LONG-RANDOM-SECRET>", "User")
$env:SALAMANDA_NODE_TOKEN = [Environment]::GetEnvironmentVariable("SALAMANDA_NODE_TOKEN", "User")
```

4. Run from the Salamanda repository:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_windows_node.ps1 -ConfigPath .\config.toml -NodeId win-gpu -OpenLocalSubnetFirewall
```

The installer creates `.venv-node`, installs Salamanda editable, validates the selected node, registers an `AtLogOn` persistent Windows task with automatic restart, and starts the node-agent. This OS task does **not** contact ChatGPT and consumes no model quota.

For manual foreground diagnostics:

```powershell
.\.venv-node\Scripts\python.exe -m salamanda --config .\config.toml node-agent --node-id win-gpu
```

## Linux controller setup

Set the same token in the environment used by `salamanda.service`, install/update Salamanda, then verify:

```bash
salamanda --config config.toml nodes
```

Healthy output should show both `server-linux` and `win-gpu` online, with current available CPU/RAM and RTX 2080 VRAM on the Windows node.

After that, existing step tasks can opt into `cpu-any`, `gpu-win`, `gpu-win-heavy`, or `browser-win` profiles. Existing tasks using `default` remain local and preserve pre-multi-node behavior.

## Failure semantics

- **Node unavailable before dispatch:** `WAITING_RESOURCE`, no step attempt consumed.
- **Remote capacity changes between probe and submit:** try another compatible node if no execution may have started; otherwise reconcile the prepared identity.
- **Network failure after submit:** do not blindly move the job; query/reconcile the deterministic ID on the selected node.
- **Controller restart:** attempt directory retains node placement; remote job state is queried again.
- **Node reboot:** persistent job directory/result survives and can be reconciled.
- **Lost execution handle:** existing step idempotency rules decide whether a retry is safe; non-idempotent uncertainty remains fail-closed for GPT/human verification.
- **Large/unsafe sync delta:** fail closed with an explicit sync error instead of partially applying output.

## Scaling beyond two machines

Add another `[[nodes]]` entry and capability profile. The task contract does not change. Future GPU nodes can advertise larger VRAM and higher priority; CPU-only nodes can join the same `cpu-any` pool. The scheduler ranks compatible online nodes rather than hard-coding Windows/Linux branches into GPT prompts.
