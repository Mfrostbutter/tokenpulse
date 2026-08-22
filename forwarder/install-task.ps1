# Register the TokenPulse forwarder as a Windows scheduled task.
#
# Run `.\run-forwarder.ps1 -SaveToken` first, from a shell that has the
# Infisical machine identity loaded. The task cannot reach Infisical itself:
# it does not inherit an interactive shell's environment.
#
#   .\forwarder\install-task.ps1
#   .\forwarder\install-task.ps1 -Remove

[CmdletBinding()]
param(
    [string]$TaskName = "TokenPulse Forwarder",
    [string]$Url      = "http://192.168.1.50:8770",
    [switch]$Remove
)

$ErrorActionPreference = "Stop"
$script = Join-Path $PSScriptRoot "run-forwarder.ps1"

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "removed existing task"
}
if ($Remove) { exit 0 }

if (-not (Test-Path $script)) { throw "missing $script" }
$cache = "$env:LOCALAPPDATA\tokenpulse\ingest.tok"
if (-not (Test-Path $cache) -and -not $env:TOKENPULSE_INGEST_TOKEN) {
    throw "no token cache at $cache. Run: .\forwarder\run-forwarder.ps1 -SaveToken"
}

# conhost --headless: Windows Terminal ignores -WindowStyle Hidden and would
# otherwise pop a visible tab for the long-running forwarder.
$action = New-ScheduledTaskAction -Execute "conhost.exe" `
    -Argument "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$script`" -Url `"$Url`""

$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME

# Long running: no execution time limit, restart on failure, one instance only.
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -RestartInterval (New-TimeSpan -Minutes 5) -RestartCount 999 `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings `
    -Description "Pushes local Claude Code token usage to the TokenPulse daemon." | Out-Null

Start-ScheduledTask -TaskName $TaskName
Write-Host "registered and started '$TaskName' -> $Url"
