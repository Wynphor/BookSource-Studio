param(
    [int]$Port = 18420,
    [string]$DataDir = ".\data",
    [string]$AllowedCrossOrigin = "",
    [switch]$PrintPairingCode,
    [switch]$SnapshotCleanupEnabled,
    [double]$SnapshotCleanupIntervalSeconds = 0
)

$ErrorActionPreference = "Stop"
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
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
if ($SnapshotCleanupEnabled) {
    $env:BSS_SNAPSHOT_CLEANUP_ENABLED = "1"
} elseif (-not $env:BSS_SNAPSHOT_CLEANUP_ENABLED) {
    $env:BSS_SNAPSHOT_CLEANUP_ENABLED = "0"
}
if ($SnapshotCleanupIntervalSeconds -gt 0) {
    $env:BSS_SNAPSHOT_CLEANUP_INTERVAL_SECONDS = "$SnapshotCleanupIntervalSeconds"
} elseif (-not $env:BSS_SNAPSHOT_CLEANUP_INTERVAL_SECONDS) {
    $env:BSS_SNAPSHOT_CLEANUP_INTERVAL_SECONDS = "3600"
}

Write-Host "Starting BookSource Studio Local Engine at http://127.0.0.1:$Port/#/workbench"
Write-Host "Press Ctrl+C to stop."

& $VenvPython -c @"
import os, uvicorn
from pathlib import Path
from local_engine.config import EngineConfig
from local_engine.main import create_app

cross = [os.environ['BSS_ALLOWED_CROSS_ORIGIN']] if os.environ.get('BSS_ALLOWED_CROSS_ORIGIN') else []
web_dist = Path(os.environ['BSS_WEB_DIST']) if os.environ.get('BSS_WEB_DIST') else None
cleanup_enabled = os.environ.get('BSS_SNAPSHOT_CLEANUP_ENABLED', '0').strip().lower() in ('1', 'true', 'yes', 'on')
cleanup_interval = float(os.environ.get('BSS_SNAPSHOT_CLEANUP_INTERVAL_SECONDS', '3600'))
cfg = EngineConfig(
    host='127.0.0.1',
    port=int(os.environ['BSS_PORT']),
    data_dir=Path(os.environ['BSS_DATA_DIR']),
    web_dist_dir=web_dist,
    allowed_cross_origins=cross,
    snapshot_cleanup_enabled=cleanup_enabled,
    snapshot_cleanup_interval_seconds=cleanup_interval,
)
app = create_app(cfg)
if os.environ.get('BSS_PRINT_PAIRING') == '1':
    code = app.state.pairing_manager.issue_code()
    print(f'[PAIRING_CODE] {code}', flush=True)
uvicorn.run(app, host=cfg.host, port=cfg.port, log_level='info')
"@
