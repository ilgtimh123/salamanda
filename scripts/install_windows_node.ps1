param(
    [string]$ConfigPath = "",
    [string]$NodeId = "win-gpu",
    [string]$Python = "python",
    [string]$TaskName = "Salamanda Node Agent",
    [switch]$OpenLocalSubnetFirewall,
    [switch]$SkipAcceptance,
    [int]$AcceptanceTimeoutSeconds = 45
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

if (-not $ConfigPath) {
    $ConfigPath = Join-Path $RepoRoot "config.toml"
}
$ConfigPath = (Resolve-Path $ConfigPath).Path

$Venv = Join-Path $RepoRoot ".venv-node"
$VenvPython = Join-Path $Venv "Scripts\python.exe"
$NodeRunner = (Resolve-Path (Join-Path $PSScriptRoot "run_windows_node.ps1")).Path

if (-not (Test-Path $VenvPython)) {
    & $Python -m venv $Venv
}
& $VenvPython -m pip install --disable-pip-version-check -q -U pip
& $VenvPython -m pip install --disable-pip-version-check -q -e $RepoRoot

# Resolve the token variable from the actual node configuration instead of
# assuming SALAMANDA_NODE_TOKEN. This supports multiple/custom remote nodes.
$TokenEnvName = (& $VenvPython -c "from salamanda.config import load_config; n=load_config(r'$ConfigPath').execution.node('$NodeId'); assert n.mode == 'remote-http'; assert n.token_env; print(n.token_env)").Trim()
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($TokenEnvName)) {
    throw "Salamanda node configuration validation failed or token_env is missing."
}
if ($TokenEnvName -notmatch '^[A-Za-z_][A-Za-z0-9_]*$') {
    throw "Unsafe node token environment variable name: $TokenEnvName"
}

$NodeToken = [Environment]::GetEnvironmentVariable($TokenEnvName, "Process")
if ([string]::IsNullOrWhiteSpace($NodeToken)) {
    $NodeToken = [Environment]::GetEnvironmentVariable($TokenEnvName, "User")
}
if ([string]::IsNullOrWhiteSpace($NodeToken)) {
    throw "$TokenEnvName is not set. Set it before installation; never store the token in Git/config.toml."
}
if ($NodeToken.Length -lt 24 -or $NodeToken -notmatch '^[-A-Za-z0-9._~+/=]+$') {
    throw "$TokenEnvName must be at least 24 characters and contain only token-safe characters."
}

# Persist the secret in the current Windows user's environment. The Scheduled
# Task action does not contain the secret; run_windows_node.ps1 loads this value
# explicitly at every logon/restart and exposes it only to the node process tree.
[Environment]::SetEnvironmentVariable($TokenEnvName, $NodeToken, "User")
[Environment]::SetEnvironmentVariable($TokenEnvName, $NodeToken, "Process")

# Validate that the node configuration and runtime entrypoint are usable before
# installing persistence. No secret value is printed.
& $VenvPython -c "from salamanda.config import load_config; c=load_config(r'$ConfigPath'); n=c.execution.node('$NodeId'); assert n.mode == 'remote-http'; print('node-config-ok', n.id, n.listen_host, n.listen_port, n.token_env)"
if ($LASTEXITCODE -ne 0) {
    throw "Salamanda node configuration validation failed."
}

$PowerShellExe = (Get-Command powershell.exe -ErrorAction Stop).Source
$ActionArgs = "-NoProfile -ExecutionPolicy Bypass -File `"$NodeRunner`" -ConfigPath `"$ConfigPath`" -NodeId `"$NodeId`" -PythonPath `"$VenvPython`" -TokenEnvName `"$TokenEnvName`""
$Action = New-ScheduledTaskAction -Execute $PowerShellExe -Argument $ActionArgs -WorkingDirectory $RepoRoot
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -RestartCount 99 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero)

try {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
} catch {}

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Description "Persistent Salamanda Windows GPU/desktop execution node. No ChatGPT/API wakeups." `
    -User $env:USERNAME | Out-Null

if ($OpenLocalSubnetFirewall) {
    $nodePort = & $VenvPython -c "from salamanda.config import load_config; print(load_config(r'$ConfigPath').execution.node('$NodeId').listen_port)"
    try {
        Get-NetFirewallRule -DisplayName "Salamanda Node Agent" -ErrorAction SilentlyContinue | Remove-NetFirewallRule
        New-NetFirewallRule `
            -DisplayName "Salamanda Node Agent" `
            -Direction Inbound `
            -Action Allow `
            -Protocol TCP `
            -LocalPort ([int]$nodePort) `
            -RemoteAddress LocalSubnet | Out-Null
        Write-Host "Firewall opened only for LocalSubnet TCP/$nodePort."
    } catch {
        Write-Warning "Could not update Windows Firewall (run PowerShell as Administrator if needed): $($_.Exception.Message)"
    }
}

Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 2
$Info = Get-ScheduledTaskInfo -TaskName $TaskName
Write-Host "Installed: $TaskName"
Write-Host "LastTaskResult: $($Info.LastTaskResult)"
Write-Host "Node: $NodeId"
Write-Host "Config: $ConfigPath"
Write-Host "Python: $VenvPython"
Write-Host "Token variable persisted for this Windows user: $TokenEnvName (value hidden)"
Write-Host "The task runs the local node-agent only; it does not call ChatGPT or consume model quota."

if (-not $SkipAcceptance) {
    Write-Host "Running end-to-end Salamanda node acceptance..."
    & $VenvPython -m salamanda --config $ConfigPath nodes-acceptance --node-id $NodeId --timeout-seconds $AcceptanceTimeoutSeconds
    if ($LASTEXITCODE -ne 0) {
        throw "Windows node-agent was installed but failed end-to-end acceptance. Check endpoint/firewall/token/GPU driver before production use."
    }
    Write-Host "Acceptance PASS: remote spawn, sync-back and configured GPU probe are operational."
} else {
    Write-Warning "Acceptance was skipped. Run 'salamanda --config config.toml nodes-acceptance --node-id $NodeId' before production use."
}
