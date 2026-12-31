$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

$pyw = Join-Path $env:LocalAppData 'Programs\Python\Python310\pythonw.exe'
$py = Join-Path $env:LocalAppData 'Programs\Python\Python310\python.exe'
if (-not (Test-Path $pyw)) { $pyw = $py }
if (-not (Test-Path $pyw)) { $pyw = 'python' }

$hub = Join-Path $root 'f07_hub.py'
& $pyw -B $hub
