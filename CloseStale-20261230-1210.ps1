$ErrorActionPreference='Stop'
$logPath=Join-Path $PSScriptRoot 'Recover-20261230-1210.log'
$expected=@{3000='11:46:17.456';20448='11:35:50.450';30244='08:52:57.446'}
foreach ($idOld in $expected.Keys) {
  try {
    $pr=Get-Process -Id $idOld -ErrorAction SilentlyContinue
    if (-not $pr) { continue }
    if ($pr.Path -ne 'E:\Arknights-Tools\OperationReplicator\repl-app.exe' -or $pr.StartTime.ToString('yyyy-MM-dd HH:mm:ss.fff') -ne ('2026-12-30 '+$expected[$idOld]) -or $pr.Responding) {throw 'Identity or window changed; skipped'}
    Add-Content -LiteralPath $logPath -Encoding utf8 -Value "Old $idOld exited=$($pr.HasExited) threads=$($pr.Threads.Count)"
    Stop-Process -Id $idOld -Force -ErrorAction Stop
    $done=$pr.WaitForExit(2000)
    Add-Content -LiteralPath $logPath -Encoding utf8 -Value "Old $idOld wait=$done"
  } catch { Add-Content -LiteralPath $logPath -Encoding utf8 -Value "Old $idOld $($_.Exception.Message)" }
}
