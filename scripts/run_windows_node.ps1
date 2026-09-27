param(
    [Parameter(Mandatory = $true)][string]$ConfigPath,
    [Parameter(Mandatory = $true)][string]$NodeId,
    [Parameter(Mandatory = $true)][string]$PythonPath,
    [Parameter(Mandatory = $true)][string]$TokenEnvName
)

$ErrorActionPreference = "Stop"

if ($TokenEnvName -notmatch '^[A-Za-z_][A-Za-z0-9_]*$') {
    throw "Unsafe Salamanda node token environment variable name."
}

# Scheduled Tasks may inherit an older process environment. Read the canonical
# per-user value explicitly on every node-agent start, then expose it only to
# this process tree. The token is never placed in task arguments or config.toml.
$Token = [Environment]::GetEnvironmentVariable($TokenEnvName, "User")
if ([string]::IsNullOrWhiteSpace($Token)) {
    $Token = [Environment]::GetEnvironmentVariable($TokenEnvName, "Process")
}
if ([string]::IsNullOrWhiteSpace($Token)) {
    throw "Persistent Salamanda node token is missing from the Windows user environment."
}
[Environment]::SetEnvironmentVariable($TokenEnvName, $Token, "Process")

& $PythonPath -m salamanda --config $ConfigPath node-agent --node-id $NodeId
exit $LASTEXITCODE
