"""Regression tests for scripts/run_p0_verify.ps1 exit-code propagation and clean temp export."""

from __future__ import annotations

import subprocess
from pathlib import Path

from tests.helpers import REPO_ROOT


def test_run_p0_verify_stops_on_intermediate_failure_and_propagates_exit_code(tmp_path: Path) -> None:
    marker_file = tmp_path / "invocations.log"
    stub_npm = tmp_path / "stub_npm.cmd"
    stub_npm.write_text(
        "@echo off\n"
        f"echo %* >> \"{marker_file}\"\n"
        "if \"%1 %2\"==\"run typecheck\" exit /b 42\n"
        "exit /b 0\n",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [
            "powershell",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(REPO_ROOT / "scripts" / "run_p0_verify.ps1"),
            "-NpmExe",
            str(stub_npm),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )

    assert proc.returncode == 42, f"Expected exit code 42, got {proc.returncode}; stderr={proc.stderr}"
    invocations = marker_file.read_text(encoding="utf-8").splitlines()
    assert any("run generate" in line for line in invocations)
    assert any("run typecheck" in line for line in invocations)
    assert not any("run build" in line for line in invocations), "Script must stop immediately after typecheck fails"
    assert not (REPO_ROOT / ".tmp-export-data").exists()
