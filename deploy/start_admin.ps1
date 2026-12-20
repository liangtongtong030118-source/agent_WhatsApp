param(
  [string]$BindAddress = '127.0.0.1',
  [int]$Port = 8501,
  [int]$BackendPort = 8000
)
$ErrorActionPreference = 'Continue'
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:BACKEND_PORT = "$BackendPort"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
$OutputEncoding = [System.Text.UTF8Encoding]::new()
$root = Split-Path -Parent $PSScriptRoot
$logDir = Join-Path $root 'logs'
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$logFile = Join-Path $logDir 'admin.log'
if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 10MB)) {
  Move-Item -LiteralPath $logFile -Destination "$logFile.old" -Force
}
Set-Location $root
& (Join-Path $root '.venv\Scripts\python.exe') -m streamlit run admin_ui.py --server.port $Port --server.address $BindAddress --browser.gatherUsageStats false --server.headless true *>> $logFile
