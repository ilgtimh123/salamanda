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

if (-not $env:SALAMANDA_NODE_TOKEN) {
    throw "SALAMANDA_NODE_TOKEN is not set in this user environment. Set it first; never store the token in Git/config.toml."
}

$Venv = Join-Path $RepoRoot ".venv-node"
$VenvPython = Join-Path $Venv "Scripts\python.exe"

if (-not (Test-Path $VenvPython)) {
    & $Python -m venv $Venv
}
& $VenvPython -m pip install --disable-pip-version-check -q -U pip
& $VenvPython -m pip install --disable-pip-version-check -q -e $RepoRoot

# Validate that the node configuration and token are usable before installing
# persistence. This command deliberately does not start the long-running server.
& $VenvPython -c "from salamanda.config import load_config; c=load_config(r'$ConfigPath'); n=c.execution.node('$NodeId'); assert n.mode == 'remote-http'; print('node-config-ok', n.id, n.listen_host, n.listen_port)"
if ($LASTEXITCODE -ne 0) {
    throw "Salamanda node configuration validation failed."
}

$ActionArgs = "-m salamanda --config `"$ConfigPath`" node-agent --node-id `"$NodeId`""
$Action = New-ScheduledTaskAction -Execute $VenvPython -Argument $ActionArgs -WorkingDirectory $RepoRoot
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
