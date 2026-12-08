# Starts the Telegram gateway and keeps it running (Windows).
#
#   powershell -ExecutionPolicy Bypass -File scripts\start-gateway.ps1
#
# - Restarts the gateway if it stops (after a crash or a long network outage).
# - Makes sure the public HTTPS address (Tailscale Funnel) points at it.
# - Only one gateway can use the Telegram login: if one is already running,
#   this script waits and takes over when it stops.
#
# To start it automatically when you sign in to Windows (run once):
#   $a = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-WindowStyle Hidden -ExecutionPolicy Bypass -File `"$PWD\scripts\start-gateway.ps1`"" -WorkingDirectory $PWD
#   Register-ScheduledTask -TaskName "RetroKidsTV Gateway" -Action $a -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME)
# To remove it:  Unregister-ScheduledTask -TaskName "RetroKidsTV Gateway"

$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$port = 8787
$logDir = Join-Path $root "data"
New-Item -ItemType Directory -Force $logDir | Out-Null
$log = Join-Path $logDir "gateway.log"

$tailscale = "C:\Program Files\Tailscale\tailscale.exe"
if (Test-Path $tailscale) {
    # Idempotent: keeps the same https://<machine>.<tailnet>.ts.net address.
    & $tailscale funnel --bg $port | Out-Null
}

# Restart with a growing pause (10 s, 20 s, 40 s ... up to 10 min) if it keeps stopping;
# back to 10 s once a run has lasted 10 minutes. No tight restart loops.
$wait = 10
while ($true) {
    Add-Content $log "$(Get-Date -Format s) starting gateway" -Encoding utf8
    $started = Get-Date
    & python -m app.gateway 2>&1 | ForEach-Object { "$_" } | Add-Content $log -Encoding utf8
    if (((Get-Date) - $started).TotalMinutes -ge 10) { $wait = 10 } else { $wait = [Math]::Min($wait * 2, 600) }
    Add-Content $log "$(Get-Date -Format s) gateway stopped (exit $LASTEXITCODE), restarting in $wait s" -Encoding utf8
    Start-Sleep -Seconds $wait
}
