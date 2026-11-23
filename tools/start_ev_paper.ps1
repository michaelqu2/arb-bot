# Keeps the +EV paper test (python -m bot.ev_paper) running: starts it at
# login and restarts it if it stops. Runs on the PC because Pinnacle's free
# feed refuses the AWS server. Places NO orders.
$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo
New-Item -ItemType Directory -Force -Path "$repo\logs" | Out-Null
while ($true) {
    Add-Content "$repo\logs\ev_paper_watchdog.log" "$(Get-Date -Format s) starting ev_paper"
    $p = Start-Process -FilePath python -ArgumentList '-m','bot.ev_paper' -WorkingDirectory $repo `
         -WindowStyle Hidden -PassThru `
         -RedirectStandardOutput "$repo\logs\ev_paper.out.log" -RedirectStandardError "$repo\logs\ev_paper.log"
    $p.WaitForExit()
    Add-Content "$repo\logs\ev_paper_watchdog.log" "$(Get-Date -Format s) ev_paper exited ($($p.ExitCode))"
    Start-Sleep -Seconds 60
}
