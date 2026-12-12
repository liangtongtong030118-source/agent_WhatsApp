$ErrorActionPreference = 'Continue'
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
$OutputEncoding = [System.Text.UTF8Encoding]::new()
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
& (Join-Path $root '.venv\Scripts\python.exe') -u -m uvicorn backend_api:app --host 0.0.0.0 --port 8000 --log-level info *>> (Join-Path $env:TEMP 'wa_backend.out')
