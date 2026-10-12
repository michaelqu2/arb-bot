# Keeps bot.main and bot.live_detector alive; keeps the PC awake while running.
$repo = 'C:\Users\Michael\Downloads\arb-bot'
$py   = 'C:\Users\Michael\AppData\Local\Microsoft\WindowsApps\python.exe'
$wlog = Join-Path $repo 'logs\watchdog.log'
Add-Type -Namespace W -Name P -MemberDefinition '[DllImport("kernel32.dll")] public static extern uint SetThreadExecutionState(uint f);'
function Log($m) { "$(Get-Date -Format s) $m" | Add-Content $wlog }
Log "watchdog started (pid $PID)"
while ($true) {
    [W.P]::SetThreadExecutionState([uint32]'0x80000001') | Out-Null   # CONTINUOUS | SYSTEM_REQUIRED
    $procs = Get-CimInstance Win32_Process -Filter "Name like 'python%'"
    foreach ($mod in 'bot.main', 'bot.live_detector') {
        $alive = $procs | Where-Object { $_.CommandLine -match [regex]::Escape("-m $mod") + '\s*$' }
        if (-not $alive) {
            $ts = Get-Date -Format 'yyyyMMdd_HHmmss'
            $name = $mod -replace '^bot\.', ''
            $p = Start-Process -FilePath $py -ArgumentList '-u', '-m', $mod -WorkingDirectory $repo -WindowStyle Hidden `
                 -RedirectStandardOutput "$repo\logs\${name}_$ts.log" -RedirectStandardError "$repo\logs\${name}_$ts.err.log" -PassThru
            Log "$mod was not running - restarted as pid $($p.Id)"
        }
    }
    Start-Sleep -Seconds 120
}
