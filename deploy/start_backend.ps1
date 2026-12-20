param(
  [string]$BindAddress = '0.0.0.0',
  [int]$Port = 8000,
  [int]$AdminPort = 8501
)
$ErrorActionPreference = 'Continue'
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:BACKEND_PORT = "$Port"
$env:ADMIN_PORT = "$AdminPort"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
$OutputEncoding = [System.Text.UTF8Encoding]::new()
$root = Split-Path -Parent $PSScriptRoot
$logDir = Join-Path $root 'logs'
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$logFile = Join-Path $logDir 'backend.log'
if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 10MB)) {
  Move-Item -LiteralPath $logFile -Destination "$logFile.old" -Force
}
Set-Location $root
& (Join-Path $root '.venv\Scripts\python.exe') -u -m uvicorn backend_api:app --host $BindAddress --port $Port --log-level info *>> $logFile
