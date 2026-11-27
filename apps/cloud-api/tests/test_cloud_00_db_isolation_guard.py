"""Cloud-00: Verification database isolation guard, simulated runtime probe & credential redaction."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid

import psycopg
import pytest
from sqlalchemy.engine.url import make_url

from cloud_api.config import DEFAULT_CLOUD_DATABASE_URL
from cloud_api.db.safety import (
    SIMULATED_RUNTIME_DB_PREFIX,
    UnsafeTestDatabaseError,
    assert_isolated_verification_database,
    drop_ephemeral_verification_db,
    redact_database_url,
)
from tests.helpers import REPO_ROOT

ISOLATION_GUARD_ARTIFACT = REPO_ROOT / "tests" / "artifacts" / "p4_cloud_db_isolation_report.json"


def _run_direct_pytest_probe(*, test_url: str | None, run_id: str | None, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    sub_env = os.environ.copy()
    if test_url is None:
        sub_env.pop("BSS_CLOUD_TEST_DATABASE_URL", None)
    else:
        sub_env["BSS_CLOUD_TEST_DATABASE_URL"] = test_url
    if run_id is None:
        sub_env.pop("BSS_CLOUD_VERIFY_RUN_ID", None)
    else:
        sub_env["BSS_CLOUD_VERIFY_RUN_ID"] = run_id
    if extra_env:
        sub_env.update(extra_env)
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "apps/cloud-api/tests/test_cloud_02_pg_migrations_and_sqlite_import.py",
            "-q",
        ],
        cwd=str(REPO_ROOT),
        env=sub_env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_cloud_00_isolated_probe_and_runtime_refusal_preserve_markers_and_redact_credentials(
    cloud_database_url: str,
) -> None:
    active_run_id = os.environ.get("BSS_CLOUD_VERIFY_RUN_ID", "").strip()
    assert active_run_id, "BSS_CLOUD_VERIFY_RUN_ID must be set by verification harness."

    # 1. Credential redaction on unreachable verification & business DB URLs (rejected before write)
    secret_pw = "SuperSecretPgPass_999"
    unreachable_verify = f"postgresql+psycopg://baduser:{secret_pw}@127.0.0.1:59999/bss_cloud_verify_deadbeef"
    assert secret_pw not in redact_database_url(unreachable_verify)
    with pytest.raises(UnsafeTestDatabaseError) as conn_exc:
        assert_isolated_verification_database(unreachable_verify, expected_run_id="deadbeef")
    assert "UNSAFE_TEST_DATABASE" in str(conn_exc.value)
    assert secret_pw not in str(conn_exc.value)
    assert "***" in str(conn_exc.value)

    business_secret = "ProdBizSecret_777"
    business_url = f"postgresql+psycopg://biz_svc:{business_secret}@192.0.2.254:5432/prod_business_db"
    with pytest.raises(UnsafeTestDatabaseError) as biz_exc:
        assert_isolated_verification_database(business_url, expected_run_id=active_run_id)
    assert "UNSAFE_TEST_DATABASE" in str(biz_exc.value)
    assert business_secret not in str(biz_exc.value)

    proc_biz = _run_direct_pytest_probe(test_url=business_url, run_id=active_run_id)
    biz_out = proc_biz.stdout + "\n" + proc_biz.stderr
    assert proc_biz.returncode == 4
    assert "UNSAFE_TEST_DATABASE" in biz_out
    assert business_secret not in biz_out

    # 2. Real runtime DB (bss_cloud) participates ONLY in pre-connection rejection — NEVER queried or written
    real_runtime_url = (
        os.environ.get("BSS_CLOUD_REAL_RUNTIME_URL", "").strip()
        or make_url(cloud_database_url).set(database="bss_cloud").render_as_string(hide_password=False)
    )
    real_pw = make_url(real_runtime_url).password or ""
    with pytest.raises(UnsafeTestDatabaseError) as real_exc:
        assert_isolated_verification_database(real_runtime_url, expected_run_id=active_run_id)
    assert "UNSAFE_TEST_DATABASE" in str(real_exc.value)
    if real_pw:
        assert real_pw not in str(real_exc.value)

    proc_real = _run_direct_pytest_probe(
        test_url=real_runtime_url,
        run_id=active_run_id,
        extra_env={"BSS_CLOUD_DATABASE_URL": real_runtime_url},
    )
    real_out = proc_real.stdout + "\n" + proc_real.stderr
    assert proc_real.returncode == 4
    assert "UNSAFE_TEST_DATABASE" in real_out
    if real_pw:
        assert real_pw not in real_out

    # 3. Direct pytest checks for missing/mismatched run_id & unset BSS_CLOUD_TEST_DATABASE_URL
    proc_no_run_id = _run_direct_pytest_probe(test_url=cloud_database_url, run_id=None)
    assert proc_no_run_id.returncode == 4
    assert "UNSAFE_TEST_DATABASE" in (proc_no_run_id.stdout + "\n" + proc_no_run_id.stderr)

    proc_mismatch_run_id = _run_direct_pytest_probe(test_url=cloud_database_url, run_id="deadbeef1234")
    assert proc_mismatch_run_id.returncode == 4
    assert "UNSAFE_TEST_DATABASE" in (proc_mismatch_run_id.stdout + "\n" + proc_mismatch_run_id.stderr)

    proc_unset = _run_direct_pytest_probe(test_url=None, run_id=active_run_id)
    assert proc_unset.returncode == 4
    assert "UNSAFE_TEST_DATABASE" in (proc_unset.stdout + "\n" + proc_unset.stderr)

    # 4. Ephemeral simulated-runtime DB receives sentinel row, rejects direct pytest, and keeps sentinel intact
    sim_runtime_url = os.environ.get("BSS_CLOUD_SIM_RUNTIME_URL", "").strip()
    assert sim_runtime_url, "BSS_CLOUD_SIM_RUNTIME_URL must be provisioned for simulated runtime negative probe."
    sim_parsed = make_url(sim_runtime_url)
    assert sim_parsed.database == f"{SIMULATED_RUNTIME_DB_PREFIX}{active_run_id}"
    sim_pw = sim_parsed.password or ""
    sim_conninfo = sim_parsed.set(drivername="postgresql").render_as_string(hide_password=False)

    marker_id = f"sim-sentinel-{uuid.uuid4().hex}"
    marker_payload = "do-not-truncate-or-drop-simulated-runtime-db"
    with psycopg.connect(sim_conninfo, autocommit=True, connect_timeout=5) as sconn:
        purpose_row = sconn.execute(
            "SELECT run_id, purpose FROM _bss_cloud_verify_marker WHERE run_id = %s",
            (active_run_id,),
        ).fetchone()
        assert purpose_row == (active_run_id, "ephemeral_simulated_runtime")
        sconn.execute(
            """
            CREATE TABLE IF NOT EXISTS _bss_sim_runtime_sentinel (
                marker_id TEXT PRIMARY KEY,
                payload TEXT NOT NULL
            )
            """
        )
        sconn.execute(
            "INSERT INTO _bss_sim_runtime_sentinel (marker_id, payload) VALUES (%s, %s)",
            (marker_id, marker_payload),
        )

    proc_sim = _run_direct_pytest_probe(test_url=sim_runtime_url, run_id=active_run_id)
    sim_out = proc_sim.stdout + "\n" + proc_sim.stderr
    assert proc_sim.returncode == 4
    assert "UNSAFE_TEST_DATABASE" in sim_out
    if sim_pw:
        assert sim_pw not in sim_out

    with psycopg.connect(sim_conninfo, connect_timeout=5) as sconn:
        survived = sconn.execute(
            "SELECT payload FROM _bss_sim_runtime_sentinel WHERE marker_id = %s",
            (marker_id,),
        ).fetchone()
        assert survived is not None and survived[0] == marker_payload

    # 5. Cleanup safety guard refuses non-ephemeral DB, wrong run_id, and redacts credentials on failure
    with pytest.raises(UnsafeTestDatabaseError):
        drop_ephemeral_verification_db(real_runtime_url, "bss_cloud", expected_run_id=active_run_id)

    verify_db_name = make_url(cloud_database_url).database or ""
    with pytest.raises(UnsafeTestDatabaseError):
        drop_ephemeral_verification_db(real_runtime_url, verify_db_name, expected_run_id="deadbeef0000")

    clean_secret = "CleanupFailSecret_555"
    bad_cleanup_admin = f"postgresql+psycopg://admin:{clean_secret}@127.0.0.1:59999/bss_cloud"
    with pytest.raises(UnsafeTestDatabaseError) as clean_exc:
        drop_ephemeral_verification_db(bad_cleanup_admin, "bss_cloud_verify_deadbeef", expected_run_id="deadbeef")
    assert clean_secret not in str(clean_exc.value)
    assert "***" in str(clean_exc.value)

    ISOLATION_GUARD_ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ISOLATION_GUARD_ARTIFACT.write_text(
        json.dumps(
            {
                "runId": active_run_id,
                "activeVerificationDb": verify_db_name,
                "simulatedRuntimeDb": sim_parsed.database,
                "realRuntimeProbeNeverWritten": True,
                "realRuntimeRejectedExitCode": proc_real.returncode,
                "businessUrlRejectedExitCode": proc_biz.returncode,
                "missingRunIdRejectedExitCode": proc_no_run_id.returncode,
                "mismatchedRunIdRejectedExitCode": proc_mismatch_run_id.returncode,
                "unsetTestUrlRejectedExitCode": proc_unset.returncode,
                "simulatedRuntimeRejectedExitCode": proc_sim.returncode,
                "simulatedRuntimeMarkerPreserved": True,
                "cleanupFailureRedactsCredentials": True,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
