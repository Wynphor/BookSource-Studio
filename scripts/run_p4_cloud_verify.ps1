param(
    [string]$PythonExe = ".venv\Scripts\python.exe",
    [string]$AdminDatabaseUrl = "",
    [bool]$AutoStartDocker = $true
)

$ErrorActionPreference = "Stop"
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

if (-not (Test-Path $PythonExe)) {
    throw "Virtual environment python not found at $PythonExe."
}

$AdminUrl = if ($AdminDatabaseUrl) {
    $AdminDatabaseUrl
} elseif ($env:BSS_CLOUD_DATABASE_URL) {
    $env:BSS_CLOUD_DATABASE_URL
} else {
    "postgresql+psycopg://bss_cloud:bss_cloud_dev_pw@127.0.0.1:54329/bss_cloud"
}

$env:PYTHONPATH = "$RepoRoot;$RepoRoot\apps\cloud-api;$RepoRoot\apps\local-engine"

Write-Host "=== 1. Check PostgreSQL driver (psycopg) ==="
& $PythonExe -c "import psycopg; print('psycopg version:', psycopg.__version__)"
if ($LASTEXITCODE -ne 0) {
    Write-Error "Missing psycopg in venv. Run: python -m uv pip install --python .venv\Scripts\python.exe 'psycopg[binary]>=3.2.0'"
    exit $LASTEXITCODE
}

Write-Host "=== 2. Check / start PostgreSQL target (credentials redacted) ==="
function Test-PgEndpoint {
    param([string]$TargetUrl)
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $py = "import sys, psycopg; from cloud_api.db.safety import redact_database_url; from sqlalchemy.engine.url import make_url; u = sys.argv[1]; r = redact_database_url(u); pg = make_url(u).set(drivername='postgresql', database='postgres').render_as_string(hide_password=False); c = psycopg.connect(pg, connect_timeout=2); print(f'Connected to {r}: ' + c.execute('SELECT version()').fetchone()[0]); c.close()"
        $out = & $PythonExe -c $py $TargetUrl 2>&1
        $code = $LASTEXITCODE
        if ($code -eq 0) {
            Write-Host ($out | Out-String).Trim()
            return $true
        }
        return $false
    }
    finally {
        $ErrorActionPreference = $prev
    }
}

$pgReachable = Test-PgEndpoint -TargetUrl $AdminUrl
if (-not $pgReachable -and $AutoStartDocker) {
    $prevErr = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $dockerVer = docker info --format '{{.ServerVersion}}' 2>$null
    $dockerExit = $LASTEXITCODE
    $ErrorActionPreference = $prevErr
    if ($dockerExit -ne 0 -or -not $dockerVer) {
        $dockerExe = "C:\Program Files\Docker\Docker\Docker Desktop.exe"
        if (Test-Path $dockerExe) {
            Write-Host "Starting Docker Desktop daemon..."
            Start-Process $dockerExe
            for ($j = 0; $j -lt 30; $j++) {
                Start-Sleep -Seconds 3
                $ErrorActionPreference = "Continue"
                $dockerVer = docker info --format '{{.ServerVersion}}' 2>$null
                $dockerExit = $LASTEXITCODE
                $ErrorActionPreference = $prevErr
                if ($dockerExit -eq 0 -and $dockerVer) {
                    Write-Host "Docker daemon ready: $dockerVer"
                    break
                }
            }
        }
    }

    Write-Host "Starting apps/cloud-api/docker-compose.yml..."
    docker compose -f apps/cloud-api/docker-compose.yml up -d
    if ($LASTEXITCODE -eq 0) {
        for ($i = 0; $i -lt 25; $i++) {
            if (Test-PgEndpoint -TargetUrl $AdminUrl) {
                $pgReachable = $true
                break
            }
            Start-Sleep -Seconds 2
        }
    }
}

if (-not $pgReachable) {
    $redactedAdmin = & $PythonExe -c "import sys; from cloud_api.db.safety import redact_database_url; print(redact_database_url(sys.argv[1]))" $AdminUrl
    Write-Error "PostgreSQL is unreachable at $redactedAdmin. Start Docker Desktop or pass -AdminDatabaseUrl to a running PostgreSQL instance."
    exit 1
}

Write-Host "=== 3. Provision isolated verification DB and simulated-runtime probe DB ==="
$provPy = "import json, sys; from cloud_api.db.safety import create_ephemeral_verification_db, create_ephemeral_simulated_runtime_db, redact_database_url; tu, db, rid = create_ephemeral_verification_db(sys.argv[1]); su, sdb, _ = create_ephemeral_simulated_runtime_db(sys.argv[1], run_id=rid); print(json.dumps({'testUrl': tu, 'dbName': db, 'simUrl': su, 'simDbName': sdb, 'runId': rid, 'redactedTestUrl': redact_database_url(tu), 'redactedSimUrl': redact_database_url(su), 'redactedAdminUrl': redact_database_url(sys.argv[1])}))"
$provJson = & $PythonExe -c $provPy $AdminUrl
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$prov = $provJson | ConvertFrom-Json
$EphemeralDbName = $prov.dbName
$SimRuntimeDbName = $prov.simDbName
$RunId = $prov.runId
Write-Host "Provisioned ephemeral verification DB: $($prov.redactedTestUrl) (run_id=$RunId)"
Write-Host "Provisioned simulated runtime probe DB: $($prov.redactedSimUrl) (run_id=$RunId)"

$prevTestUrl = $env:BSS_CLOUD_TEST_DATABASE_URL
$prevRunId = $env:BSS_CLOUD_VERIFY_RUN_ID
$prevSimUrl = $env:BSS_CLOUD_SIM_RUNTIME_URL
$prevRealUrl = $env:BSS_CLOUD_REAL_RUNTIME_URL

$exitCode = 1
$cleanupErrors = @()
try {
    $env:BSS_CLOUD_TEST_DATABASE_URL = $prov.testUrl
    $env:BSS_CLOUD_VERIFY_RUN_ID = $RunId
    $env:BSS_CLOUD_SIM_RUNTIME_URL = $prov.simUrl
    $env:BSS_CLOUD_REAL_RUNTIME_URL = $AdminUrl

    Write-Host "=== 4. Verify guard & run Alembic upgrade head ONLY on ephemeral verification DB ==="
    $migPy = "import os; from cloud_api.config import DEFAULT_CLOUD_DATABASE_URL; from cloud_api.db.safety import assert_isolated_verification_database; from cloud_api.db.session import run_cloud_migrations; u = os.environ['BSS_CLOUD_TEST_DATABASE_URL']; rid = os.environ['BSS_CLOUD_VERIFY_RUN_ID']; db, vr = assert_isolated_verification_database(u, expected_run_id=rid, require_run_id=True, forbidden_urls=[DEFAULT_CLOUD_DATABASE_URL, os.environ.get('BSS_CLOUD_DATABASE_URL', ''), os.environ.get('BSS_CLOUD_SIM_RUNTIME_URL', ''), os.environ.get('BSS_CLOUD_REAL_RUNTIME_URL', '')]); run_cloud_migrations(u, 'head'); print(f'Cloud migrations at head on isolated DB {db} (run_id={vr}).')"
    & $PythonExe -c $migPy
    if ($LASTEXITCODE -ne 0) {
        $exitCode = $LASTEXITCODE
    } else {
        Write-Host "=== 5. Run P4 Cloud verification pytest suite against isolated DB ==="
        & $PythonExe -m pytest apps/cloud-api/tests -v
        $exitCode = $LASTEXITCODE
        if ($exitCode -eq 0) {
            Write-Host "=== 5b. Run Roadmap 5 cloud workbench/jobs/packages/sync suites against isolated DB ==="
            & $PythonExe -m pytest tests/test_roadmap5_cloud_workbench.py tests/test_roadmap5_cloud_chain_jobs.py tests/test_roadmap5_cloud_packages.py tests/test_roadmap5_cloud_package_sync.py -v
            $exitCode = $LASTEXITCODE
        }
    }
}
finally {
    Write-Host "=== 6. Cleanup ephemeral DBs '$EphemeralDbName' & '$SimRuntimeDbName' ==="
    $prevErr = $ErrorActionPreference
    $ErrorActionPreference = "Continue"

    $dropVerOut = & $PythonExe -c "import sys; from cloud_api.db.safety import drop_ephemeral_verification_db; drop_ephemeral_verification_db(sys.argv[1], sys.argv[2], expected_run_id=sys.argv[3])" $AdminUrl $EphemeralDbName $RunId 2>&1
    if ($LASTEXITCODE -ne 0) {
        $msg = (($dropVerOut | Out-String).Trim()) -replace '(://[^:/@\s]+:)([^@/\s]+)(@)', '${1}***${3}'
        $cleanupErrors += "Failed dropping $EphemeralDbName : $msg"
    }

    $dropSimOut = & $PythonExe -c "import sys; from cloud_api.db.safety import drop_ephemeral_simulated_runtime_db; drop_ephemeral_simulated_runtime_db(sys.argv[1], sys.argv[2], expected_run_id=sys.argv[3])" $AdminUrl $SimRuntimeDbName $RunId 2>&1
    if ($LASTEXITCODE -ne 0) {
        $msg = (($dropSimOut | Out-String).Trim()) -replace '(://[^:/@\s]+:)([^@/\s]+)(@)', '${1}***${3}'
        $cleanupErrors += "Failed dropping $SimRuntimeDbName : $msg"
    }

    $listPy = "import json, sys; from cloud_api.db.safety import list_ephemeral_dbs_for_run; print(json.dumps(list_ephemeral_dbs_for_run(sys.argv[1], run_id=sys.argv[2])))"
    $remOut = & $PythonExe -c $listPy $AdminUrl $RunId 2>&1
    $remCode = $LASTEXITCODE
    $remainingList = @()
    if ($remCode -ne 0) {
        $msg = (($remOut | Out-String).Trim()) -replace '(://[^:/@\s]+:)([^@/\s]+)(@)', '${1}***${3}'
        $cleanupErrors += "Failed querying remaining DBs for run_id=${RunId}: $msg"
    } else {
        $parsedRem = (($remOut | Out-String).Trim()) | ConvertFrom-Json
        $remainingList = @($parsedRem)
        if ($remainingList.Count -gt 0) {
            $cleanupErrors += "Residual ephemeral DBs remain after drop: " + ($remainingList -join ", ")
        }
    }

    $reportObj = @{
        runId = $RunId
        verificationDb = $EphemeralDbName
        simulatedRuntimeDb = $SimRuntimeDbName
        realRuntimeRefusedTarget = $prov.redactedAdminUrl
        remainingEphemeralDbs = $remainingList
        cleanupSucceeded = ($cleanupErrors.Count -eq 0)
        cleanupErrors = $cleanupErrors
    } | ConvertTo-Json -Depth 4

    New-Item -ItemType Directory -Force -Path "$RepoRoot\tests\artifacts" | Out-Null
    Set-Content -Path "$RepoRoot\tests\artifacts\p4_cloud_cleanup_report.json" -Value $reportObj -Encoding UTF8

    $ErrorActionPreference = $prevErr

    if ($null -eq $prevTestUrl) { Remove-Item Env:BSS_CLOUD_TEST_DATABASE_URL -ErrorAction SilentlyContinue } else { $env:BSS_CLOUD_TEST_DATABASE_URL = $prevTestUrl }
    if ($null -eq $prevRunId) { Remove-Item Env:BSS_CLOUD_VERIFY_RUN_ID -ErrorAction SilentlyContinue } else { $env:BSS_CLOUD_VERIFY_RUN_ID = $prevRunId }
    if ($null -eq $prevSimUrl) { Remove-Item Env:BSS_CLOUD_SIM_RUNTIME_URL -ErrorAction SilentlyContinue } else { $env:BSS_CLOUD_SIM_RUNTIME_URL = $prevSimUrl }
    if ($null -eq $prevRealUrl) { Remove-Item Env:BSS_CLOUD_REAL_RUNTIME_URL -ErrorAction SilentlyContinue } else { $env:BSS_CLOUD_REAL_RUNTIME_URL = $prevRealUrl }

    if ($cleanupErrors.Count -gt 0) {
        Write-Host ("CLEANUP_ERROR: " + ($cleanupErrors -join " | "))
        if ($exitCode -eq 0) { $exitCode = 1 }
    } else {
        Write-Host "Cleanup verified: remainingEphemeralDbs=[] for run_id=$RunId."
    }
}

exit $exitCode