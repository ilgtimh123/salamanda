param(
    [string]$HostId = "win-gpu",
    [string]$DispatchRepo = "https://github.com/nguyen1234asdasd/GPT-DISPATCH.git",
    [string]$Python = "python",
    [string]$TaskName = "Salamanda OOB Supervisor",
    [string]$WorkRoot = "",
    [string[]]$AllowedRoots = @(),
    [string[]]$AllowedExecutables = @(),
    [string[]]$AllowedServices = @("Salamanda Node Agent")
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Source = (Resolve-Path (Join-Path $PSScriptRoot "salamanda_oob_supervisor.py")).Path

if (-not $WorkRoot) {
    $WorkRoot = Join-Path $env:LOCALAPPDATA "SalamandaOOB"
}
$InstallDir = Join-Path $env:LOCALAPPDATA "SalamandaOOB\bin"
$Target = Join-Path $InstallDir "salamanda_oob_supervisor.py"

$PythonPath = (Get-Command $Python -ErrorAction Stop).Source
$GitPath = (Get-Command git.exe -ErrorAction Stop).Source

$env:GIT_TERMINAL_PROMPT = "0"
& $GitPath ls-remote $DispatchRepo HEAD | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "Git credentials cannot read $DispatchRepo from this Windows user."
}

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
New-Item -ItemType Directory -Force -Path $WorkRoot | Out-Null
Copy-Item -Force $Source $Target

if ($AllowedRoots.Count -eq 0) {
    $AllowedRoots = @($RepoRoot, $env:USERPROFILE)
}
if ($AllowedExecutables.Count -eq 0) {
    $AllowedExecutables = @($GitPath, $PythonPath)
    $NodePython = Join-Path $RepoRoot ".venv-node\Scripts\python.exe"
    if (Test-Path $NodePython) {
        $AllowedExecutables += $NodePython
    }
}

$ArgList = @(
    "`"$Target`"",
    "--host-id", "`"$HostId`"",
    "--dispatch-repo", "`"$DispatchRepo`"",
    "--dispatch-branch", "main",
    "--work-root", "`"$WorkRoot`"",
    "--poll-seconds", "15"
)
foreach ($root in $AllowedRoots) {
    $ArgList += @("--allowed-root", "`"$root`"")
}
foreach ($exe in $AllowedExecutables) {
    $ArgList += @("--allow-exec", "`"$exe`"")
}
foreach ($service in $AllowedServices) {
    $ArgList += @("--allowed-service", "`"$service`"")
}

$Action = New-ScheduledTaskAction `
    -Execute $PythonPath `
    -Argument ($ArgList -join " ") `
    -WorkingDirectory $InstallDir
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
    -Description "Independent Git-backed Salamanda break-glass/OOB host executor. No ChatGPT API." `
    -User $env:USERNAME | Out-Null

Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 2
$Info = Get-ScheduledTaskInfo -TaskName $TaskName

Write-Host "OOB supervisor installed: $TaskName"
Write-Host "Host ID: $HostId"
Write-Host "Runtime copy: $Target"
Write-Host "Work root: $WorkRoot"
Write-Host "LastTaskResult: $($Info.LastTaskResult)"
Write-Host "This task is independent of the Salamanda node-agent/controller Python environments."
