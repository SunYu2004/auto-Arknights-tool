$ErrorActionPreference = 'Continue'
$Host.UI.RawUI.WindowTitle = 'F07 v1.1 Proxy + AutoResume (Admin) 2606 -> 2607'

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

$py = Join-Path $env:LocalAppData 'Programs\Python\Python310\python.exe'
if (-not (Test-Path $py)) { $py = 'python' }

$f07Dir = Join-Path $root 'F07'
$replExe = Join-Path $f07Dir 'repl-app.exe'
$proxyPy = Join-Path $root 'f07.py'

Write-Host '[F07 v1.1] Starting elevated F07 Proxy (--auto-resume) + Replicator...' -ForegroundColor Cyan

if (-not (Test-Path $replExe)) {
    Write-Host "[F07 v1.1] ERROR: Missing $replExe" -ForegroundColor Red
    exit 1
}

$p2606 = Get-NetTCPConnection -LocalPort 2606 -State Listen -ErrorAction SilentlyContinue
if (-not $p2606) {
    Write-Host '[F07 v1.1] WARNING: Port 2606 (CostBarRuler) is not listening yet.' -ForegroundColor Yellow
}

$p2607 = Get-NetTCPConnection -LocalPort 2607 -State Listen -ErrorAction SilentlyContinue
if ($p2607) {
    Write-Host "[F07 v1.1] ERROR: Port 2607 is already in use by PID $($p2607[0].OwningProcess). Please close it first." -ForegroundColor Red
    exit 1
}

$visibleRepl = Get-Process -Name repl-app -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 }
if ($visibleRepl) {
    Write-Host "[F07 v1.1] Existing visible repl-app (PID $($visibleRepl[0].Id)) detected; not launching a duplicate." -ForegroundColor Yellow
} else {
    Write-Host '[F07 v1.1] Launching elevated F07\repl-app.exe ...' -ForegroundColor Green
    Start-Process -FilePath $replExe -WorkingDirectory $f07Dir
}

Write-Host '[F07 v1.1] Running f07.py --auto-resume in this window (keep this window open)...' -ForegroundColor Green
& $py -B $proxyPy --auto-resume
