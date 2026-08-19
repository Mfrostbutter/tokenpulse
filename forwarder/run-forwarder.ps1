# Run the TokenPulse forwarder on a workstation.
#
# Token resolution, in order:
#   1. $env:TOKENPULSE_INGEST_TOKEN
#   2. a DPAPI-encrypted cache file, readable only by this user on this machine
#   3. Infisical, when the machine identity is present in the environment
#
# The cache exists because a scheduled task does not inherit an interactive
# shell's environment, and persisting the Infisical machine identity to the
# registry to work around that would put a far more powerful credential on disk
# than the LAN-scoped ingest token it would be fetching.
#
# First-time setup, from a shell that has the Infisical identity loaded:
#     .\forwarder\run-forwarder.ps1 -SaveToken
#
# Then register the scheduled task:
#     .\forwarder\install-task.ps1

[CmdletBinding()]
param(
    [string]$Url         = $(if ($env:TOKENPULSE_URL) { $env:TOKENPULSE_URL } else { "http://192.168.1.50:8770" }),
    [string]$Provider    = "claude-code",
    [int]   $IntervalSec = 60,
    [string]$SecretName  = "TOKENPULSE_INGEST_TOKEN",
    [string]$SecretPath  = "/",
    [string]$Python      = "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe",
    [string]$CachePath   = "$env:LOCALAPPDATA\tokenpulse\ingest.tok",
    [switch]$SaveToken,
    [switch]$Once
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot

function Get-TokenFromInfisical {
    foreach ($name in @("INFISICAL_HOST", "INFISICAL_PROJECT_ID",
                        "INFISICAL_MACHINE_IDENTITY_CLIENT_ID",
                        "INFISICAL_MACHINE_IDENTITY_CLIENT_SECRET")) {
        if (-not (Get-Item "env:$name" -ErrorAction SilentlyContinue)) { return $null }
    }
    $env:MSYS_NO_PATHCONV = "1"
    $login = & infisical login --method=universal-auth `
        --client-id="$env:INFISICAL_MACHINE_IDENTITY_CLIENT_ID" `
        --client-secret="$env:INFISICAL_MACHINE_IDENTITY_CLIENT_SECRET" `
        --domain="$env:INFISICAL_HOST/api" --silent --plain
    if (-not $login) { return $null }
    $value = & infisical secrets get $SecretName --plain --silent `
        --token="$login" --domain="$env:INFISICAL_HOST/api" `
        --projectId="$env:INFISICAL_PROJECT_ID" --env=prod --path="$SecretPath"
    if ($value) { return $value.Trim() }
    return $null
}

function Get-TokenFromCache {
    if (-not (Test-Path $CachePath)) { return $null }
    try {
        # DPAPI: decryptable only by this user on this machine.
        $secure = Get-Content $CachePath | ConvertTo-SecureString
        $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
        try   { return [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr) }
        finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
    } catch {
        Write-Warning "token cache unreadable: $_"
        return $null
    }
}

if ($SaveToken) {
    $value = Get-TokenFromInfisical
    if (-not $value) { throw "could not fetch $SecretName from Infisical" }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $CachePath) | Out-Null
    ConvertTo-SecureString $value -AsPlainText -Force |
        ConvertFrom-SecureString |
        Set-Content -Path $CachePath -Encoding ascii
    Write-Host "saved DPAPI-encrypted token cache to $CachePath"
    exit 0
}

if (-not (Test-Path $Python)) { throw "python not found at $Python" }

# Single instance. Stop-ScheduledTask kills this wrapper but orphans the
# python child, and an orphan running old code fights the new one, wiping its
# quotas on every alternate push.
Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
    Where-Object { $_.CommandLine -match "tokenpulse-forward" -and $_.ProcessId -ne $PID } |
    ForEach-Object {
        Write-Host "stopping stale forwarder pid $($_.ProcessId)"
        try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop } catch {}
    }

$ingest = $env:TOKENPULSE_INGEST_TOKEN
if (-not $ingest) { $ingest = Get-TokenFromCache }
if (-not $ingest) { $ingest = Get-TokenFromInfisical }
if (-not $ingest) {
    throw "no ingest token. Run with -SaveToken from a shell that has the Infisical identity."
}

# Handed to the child through the environment, never argv, so it stays out of
# the process list.
$env:TOKENPULSE_INGEST_TOKEN = $ingest

$forwarderArgs = @(
    (Join-Path $repo "forwarder\tokenpulse-forward.py"),
    "--url", $Url,
    "--provider", $Provider,
    "--interval", $IntervalSec
)
if ($Once) { $forwarderArgs += "--once" }

Write-Host "starting forwarder -> $Url (provider $Provider, every ${IntervalSec}s)"
& $Python @forwarderArgs
