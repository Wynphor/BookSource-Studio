param(
    [int]$Port = 18520,
    [string]$HostAddress = "127.0.0.1",
    [string]$DatabaseUrl = "",
    [string]$StorageBackend = "",
    [string]$StorageDir = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"

if (-not (Test-Path $VenvPython)) {
    throw "Virtual environment not found at $VenvPython. Run 'python -m uv sync' first."
}

$env:PYTHONPATH = "$RepoRoot;$RepoRoot\apps\cloud-api;$RepoRoot\apps\local-engine"
if ($DatabaseUrl) {
    $env:BSS_CLOUD_DATABASE_URL = $DatabaseUrl
} elseif (-not $env:BSS_CLOUD_DATABASE_URL) {
    $env:BSS_CLOUD_DATABASE_URL = "postgresql+psycopg://bss_cloud:bss_cloud_dev_pw@127.0.0.1:54329/bss_cloud"
}
if ($StorageBackend) {
    $env:BSS_CLOUD_STORAGE_BACKEND = $StorageBackend
} elseif (-not $env:BSS_CLOUD_STORAGE_BACKEND) {
    $env:BSS_CLOUD_STORAGE_BACKEND = "local"
}
if ($StorageDir) {
    $env:BSS_CLOUD_STORAGE_DIR = $StorageDir
} elseif (-not $env:BSS_CLOUD_STORAGE_DIR) {
    $env:BSS_CLOUD_STORAGE_DIR = ".\data\cloud-storage"
}
$env:BSS_CLOUD_HOST = $HostAddress
$env:BSS_CLOUD_PORT = "$Port"

Write-Host "Starting BookSource Studio Cloud API at http://${HostAddress}:$Port/api/v1/system/health (storage=$($env:BSS_CLOUD_STORAGE_BACKEND))"
Write-Host "Press Ctrl+C to stop."

& $VenvPython -c @"
import os, uvicorn
from cloud_api.config import CloudConfig
from cloud_api.main import create_cloud_app

cfg = CloudConfig(
    host=os.environ['BSS_CLOUD_HOST'],
    port=int(os.environ['BSS_CLOUD_PORT']),
    database_url=os.environ['BSS_CLOUD_DATABASE_URL'],
)
app = create_cloud_app(cfg)
uvicorn.run(app, host=cfg.host, port=cfg.port, log_level='info')
"@
