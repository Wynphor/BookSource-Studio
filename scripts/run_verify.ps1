$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"

Write-Host "=== 1. Pytest (Core + Slim Local Engine) ==="
& $VenvPython -m pytest -q
if ($LASTEXITCODE -ne 0) { throw "Pytest failed" }

Write-Host "=== 2. Frontend Typecheck & Build ==="
Push-Location (Join-Path $RepoRoot "apps\web")
try {
    npm run typecheck
    if ($LASTEXITCODE -ne 0) { throw "vue-tsc failed" }
    npm run build
    if ($LASTEXITCODE -ne 0) { throw "vite build failed" }
} finally {
    Pop-Location
}

Write-Host "=== ALL CHECKS PASSED ==="
