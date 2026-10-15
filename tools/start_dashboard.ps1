# Keeps the bet tracker (python -m bot.dashboard) running: starts it at login
# and restarts it if it ever stops. It must be running before games start to
# capture Underdog kickoff lines (Underdog keeps no price history).
$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo
New-Item -ItemType Directory -Force -Path "$repo\logs" | Out-Null
while ($true) {
    $busy = Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue
    if (-not $busy) {
        Add-Content "$repo\logs\dashboard_watchdog.log" "$(Get-Date -Format s) starting dashboard"
        $p = Start-Process -FilePath python -ArgumentList '-m','bot.dashboard' -WorkingDirectory $repo `
             -WindowStyle Hidden -PassThru `
             -RedirectStandardOutput "$repo\logs\dashboard.log" -RedirectStandardError "$repo\logs\dashboard.err.log"
        $p.WaitForExit()
        Add-Content "$repo\logs\dashboard_watchdog.log" "$(Get-Date -Format s) dashboard exited ($($p.ExitCode))"
    }
    Start-Sleep -Seconds 30
}
