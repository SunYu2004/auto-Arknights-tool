# One use only. Must match this exact preflight, including creation times.
$ErrorActionPreference = 'Stop'
$dir = 'E:\Arknights-Tools\CostBarRuler\ArknightsCostBarRuler'
$ruler = Join-Path $dir 'ruler-app.exe'
$repl = 'E:\Arknights-Tools\OperationReplicator\repl-app.exe'
$state = Join-Path $PSScriptRoot 'Recover-20261230-1210.log'
function Record-Outcome([string]$message) {
    Add-Content -LiteralPath $state -Encoding utf8 -Value ("$(Get-Date -Format o) $message")
}
function Confirm-ExactProcess([int]$number,[string]$time,[string]$exe) {
    $p = Get-Process -Id $number
    if ($p.StartTime.ToString('yyyy-MM-dd HH:mm:ss.fff') -ne "2026-12-30 $time" -or $p.Path -ne $exe) {
        throw "Identity mismatch for $number"
    }
    return $p
}
try {
    $old = Confirm-ExactProcess 29644 '11:35:36.523' $ruler
    $active = Confirm-ExactProcess 14700 '12:04:18.972' $ruler
    $keep = Confirm-ExactProcess 23032 '12:08:25.911' $repl
    $stale = @(
        Confirm-ExactProcess 30244 '08:52:57.446' $repl
        Confirm-ExactProcess 20448 '11:35:50.450' $repl
        Confirm-ExactProcess 3000 '11:46:17.456' $repl
    )
    if ($old.MainWindowHandle -ne 0 -or -not $keep.Responding) { throw 'Window state changed' }
    $listener = Get-NetTCPConnection -LocalPort 2606 -State Listen -LocalAddress 127.0.0.1
    if ($listener.OwningProcess -ne $old.Id) {throw 'Listener changed'}
    foreach ($p in $stale) {
        if ($p.Responding) { throw "Old instance now responding: $($p.Id)" }
    }
    Record-Outcome 'Verified. Keeping 23032, game and AFA.'
    foreach ($p in $stale + @($old,$active)) {
        if ($p.HasExited) { continue }
        if ($p.Id -eq 14700 -and $p.CloseMainWindow()) { [void]$p.WaitForExit(1800) }
        if (-not $p.HasExited) { Stop-Process -InputObject $p -Force }
        if (-not $p.WaitForExit(4000)) { throw "Process did not stop: $($p.Id)" }
        Record-Outcome "Closed $($p.Id)"
    }
    Start-Sleep -Milliseconds 600
    if (Get-Process -Name ruler-app -ErrorAction SilentlyContinue) { throw 'Another ruler is active' }
    $fresh = Start-Process -FilePath $ruler -WorkingDirectory $dir -PassThru
    Record-Outcome "Launched ruler $($fresh.Id)"
    exit 0
} catch {
    Record-Outcome $_.Exception.Message
    exit 1
}
