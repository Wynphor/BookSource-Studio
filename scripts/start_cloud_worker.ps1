param(
    [string]$DatabaseUrl = "",
    [string]$StorageDir = ".\data\cloud-storage",
    [string]$WorkerId = "",
    [int]$LeaseSeconds = 30,
    [switch]$Once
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
$env:BSS_CLOUD_STORAGE_DIR = $StorageDir

$argsList = @("-m", "cloud_api.worker", "--database-url", $env:BSS_CLOUD_DATABASE_URL, "--storage-dir", $StorageDir, "--lease-seconds", "$LeaseSeconds")
if ($WorkerId) {
    $argsList += @("--worker-id", $WorkerId)
}
if ($Once) {
    $argsList += "--once"
}

& $VenvPython @argsList
exit $LASTEXITCODE
