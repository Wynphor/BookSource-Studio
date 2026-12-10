param(
    [string]$DatabaseUrl = "",
    [string]$StorageBackend = "",
    [string]$StorageDir = "",
    [string]$WorkerId = "",
    [int]$LeaseSeconds = 30,
    [switch]$DisableStorageCleanup,
    [double]$StorageCleanupIntervalSeconds = 0,
    [int]$StorageCleanupBatchSize = 0,
    [switch]$RunStorageCleanup,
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
if ($DisableStorageCleanup) {
    $env:BSS_CLOUD_STORAGE_CLEANUP_ENABLED = "false"
}
if ($StorageCleanupIntervalSeconds -gt 0) {
    $env:BSS_CLOUD_STORAGE_CLEANUP_INTERVAL_SECONDS = "$StorageCleanupIntervalSeconds"
}
if ($StorageCleanupBatchSize -gt 0) {
    $env:BSS_CLOUD_STORAGE_CLEANUP_BATCH_SIZE = "$StorageCleanupBatchSize"
}

$argsList = @(
    "-m", "cloud_api.worker",
    "--database-url", $env:BSS_CLOUD_DATABASE_URL,
    "--storage-backend", $env:BSS_CLOUD_STORAGE_BACKEND,
    "--lease-seconds", "$LeaseSeconds"
)
if ($env:BSS_CLOUD_STORAGE_BACKEND -eq "local") {
    $argsList += @("--storage-dir", $env:BSS_CLOUD_STORAGE_DIR)
}
if ($WorkerId) {
    $argsList += @("--worker-id", $WorkerId)
}
if ($DisableStorageCleanup) {
    $argsList += "--disable-storage-cleanup"
}
if ($StorageCleanupIntervalSeconds -gt 0) {
    $argsList += @("--storage-cleanup-interval-seconds", "$StorageCleanupIntervalSeconds")
}
if ($StorageCleanupBatchSize -gt 0) {
    $argsList += @("--storage-cleanup-batch-size", "$StorageCleanupBatchSize")
}
if ($RunStorageCleanup) {
    $argsList += "--run-storage-cleanup"
}
if ($Once) {
    $argsList += "--once"
}

& $VenvPython @argsList
exit $LASTEXITCODE
