param(
    [int]$Port = 18420,
    [string]$DataDir = ".\data",
    [string]$AllowedCrossOrigin = "",
    [switch]$PrintPairingCode
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$WebDist = Join-Path $RepoRoot "apps\web\dist"

if (-not (Test-Path $VenvPython)) {
    throw "Virtual environment not found at $VenvPython. Run 'python -m uv sync' first."
}

$env:PYTHONPATH = "$RepoRoot;$RepoRoot\apps\local-engine"
$env:BSS_PORT = "$Port"
$env:BSS_DATA_DIR = $DataDir
$env:BSS_WEB_DIST = if (Test-Path $WebDist) { $WebDist } else { "" }
$env:BSS_ALLOWED_CROSS_ORIGIN = $AllowedCrossOrigin
$env:BSS_PRINT_PAIRING = if ($PrintPairingCode) { "1" } else { "0" }

Write-Host "Starting BookSource Studio Local Engine at http://127.0.0.1:$Port/#/workbench"
Write-Host "Press Ctrl+C to stop."

& $VenvPython -c @"
import os, uvicorn
from pathlib import Path
from local_engine.config import EngineConfig
from local_engine.main import create_app

cross = [os.environ['BSS_ALLOWED_CROSS_ORIGIN']] if os.environ.get('BSS_ALLOWED_CROSS_ORIGIN') else []
web_dist = Path(os.environ['BSS_WEB_DIST']) if os.environ.get('BSS_WEB_DIST') else None
cfg = EngineConfig(
    host='127.0.0.1',
    port=int(os.environ['BSS_PORT']),
    data_dir=Path(os.environ['BSS_DATA_DIR']),
    web_dist_dir=web_dist,
    allowed_cross_origins=cross,
)
app = create_app(cfg)
if os.environ.get('BSS_PRINT_PAIRING') == '1':
    code = app.state.pairing_manager.issue_code()
    print(f'[PAIRING_CODE] {code}', flush=True)
uvicorn.run(app, host=cfg.host, port=cfg.port, log_level='info')
"@
