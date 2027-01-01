param(
    [int]$Port = 18420,
    [string]$DataDir = ".\data",
    [switch]$Lan,
    [switch]$NoVerifySsl
)

$ErrorActionPreference = "Stop"
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$RepoRoot = Split-Path -Parent $PSScriptRoot
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$WebDist = Join-Path $RepoRoot "apps\web\dist"

if (-not (Test-Path $VenvPython)) {
    throw "Virtual environment not found at $VenvPython."
}

$env:PYTHONPATH = "$RepoRoot;$RepoRoot\apps\local-engine"
$env:BSS_PORT = "$Port"
$env:BSS_HOST = if ($Lan) { "0.0.0.0" } else { "127.0.0.1" }
$env:BSS_DATA_DIR = $DataDir
$env:BSS_WEB_DIST = if (Test-Path $WebDist) { $WebDist } else { "" }
$env:BSS_VERIFY_SSL = if ($NoVerifySsl) { "0" } else { "1" }

Write-Host "BookSource Studio V2 running at http://127.0.0.1:$Port/"
if ($Lan) {
    $lanIps = & $VenvPython -c "import sys; sys.path.insert(0, r'$RepoRoot\apps\local-engine'); from local_engine.legado_phone import detect_lan_ipv4_candidates; print('\n'.join(detect_lan_ipv4_candidates()))"
    if ($lanIps) {
        Write-Host "LAN access enabled (0.0.0.0:$Port):"
        foreach ($ip in ($lanIps -split "`r?`n")) {
            if ($ip.Trim()) { Write-Host "  -> http://$($ip.Trim()):$Port/" }
        }
    }
    Write-Host "Tip: If phone cannot reach the LAN URL, allow inbound TCP port $Port in Windows Firewall."
}
Write-Host "Press Ctrl+C to stop."

& $VenvPython -c @"
import os, uvicorn
from pathlib import Path
from local_engine.config import EngineConfig
from local_engine.main import create_app

web_dist = Path(os.environ['BSS_WEB_DIST']) if os.environ.get('BSS_WEB_DIST') else None
cfg = EngineConfig(
    host=os.environ.get('BSS_HOST', '127.0.0.1'),
    port=int(os.environ['BSS_PORT']),
    data_dir=Path(os.environ['BSS_DATA_DIR']),
    web_dist_dir=web_dist,
    verify_ssl=(os.environ.get('BSS_VERIFY_SSL', '1') == '1'),
)
uvicorn.run(create_app(cfg), host=cfg.host, port=cfg.port, log_level='info')
"@
