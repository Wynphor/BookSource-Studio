param(
    [string]$PythonExe = ".venv\Scripts\python.exe",
    [string]$NpmExe = "npm"
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

function Invoke-CheckedCommand {
    param(
        [string]$Executable,
        [string[]]$Arguments,
        [string]$Label
    )
    $global:LASTEXITCODE = 0
    & $Executable @Arguments
    $code = $LASTEXITCODE
    if ($code -ne 0) {
        [Console]::Error.WriteLine("Step failed ($Label) with exit code $code.")
        exit $code
    }
}

Write-Host "=== 1. Sync contracts & legacy DB fixture ==="
Invoke-CheckedCommand -Executable $PythonExe -Arguments @("scripts\export_contracts.py") -Label "export_contracts.py"
Invoke-CheckedCommand -Executable $PythonExe -Arguments @("scripts\generate_legacy_db.py") -Label "generate_legacy_db.py"

Push-Location packages\api-contracts
try {
    Invoke-CheckedCommand -Executable $NpmExe -Arguments @("run", "generate") -Label "api-contracts generate"
}
finally {
    Pop-Location
}

Write-Host "=== 2. Typecheck & build Vue 3 frontend (root + subpath) ==="
Push-Location apps\web
try {
    Invoke-CheckedCommand -Executable $NpmExe -Arguments @("run", "typecheck") -Label "web typecheck"
    Invoke-CheckedCommand -Executable $NpmExe -Arguments @("run", "build") -Label "web build"
    $env:VITE_BASE_PATH = "/booksource-studio/"
    try {
        Invoke-CheckedCommand -Executable $NpmExe -Arguments @("run", "build:subpath") -Label "web build:subpath"
    }
    finally {
        Remove-Item Env:VITE_BASE_PATH -ErrorAction SilentlyContinue
    }
}
finally {
    Pop-Location
}

Write-Host "=== 3. Run P0, P1, P2, and P3 verification pytest suites ==="
Invoke-CheckedCommand -Executable $PythonExe -Arguments @("-m", "pytest", "-v") -Label "pytest"
