$ErrorActionPreference = 'Continue'
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
$OutputEncoding = [System.Text.UTF8Encoding]::new()
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
& (Join-Path $root '.venv\Scripts\python.exe') -m streamlit run admin_ui.py --server.port 8501 --server.address 0.0.0.0 --browser.gatherUsageStats false --server.headless true *>> (Join-Path $env:TEMP 'wa_admin.out')
