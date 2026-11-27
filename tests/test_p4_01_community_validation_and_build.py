"""P4-01: Offline community validation, deterministic static build, dual-format export, and negative rejections."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from core.community import build_community_catalog, validate_community_directory
from core.source_spec import canonical_spec_sha256
from tests.helpers import FIXTURES_DIR, REPO_ROOT

COMMUNITY_DIR = REPO_ROOT / "community"
WEB_PUBLIC_COMMUNITY_DIR = REPO_ROOT / "apps" / "web" / "public" / "community"
REPORT_ARTIFACT = REPO_ROOT / "tests" / "artifacts" / "p4_community_validation_report.json"


def _copy_community_seed(dest: Path) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copytree(COMMUNITY_DIR / "submissions", dest / "submissions")
    shutil.copy2(COMMUNITY_DIR / "takedowns.json", dest / "takedowns.json")
    return dest


def _run_validate_cli(
    community_dir: Path,
    baseline_index: Path | None = None,
    *,
    allow_empty_baseline: bool = True,
) -> subprocess.CompletedProcess[str]:
    cmd = [
        sys.executable,
        str(REPO_ROOT / "scripts" / "validate_community.py"),
        "--community-dir",
        str(community_dir),
        "--json",
    ]
    if baseline_index is not None:
        cmd.extend(["--baseline-index", str(baseline_index)])
    elif allow_empty_baseline:
        cmd.append("--allow-empty-baseline")
    return subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, check=False)


def _rewrite_manifest_with_spec(manifest_path: Path, source_path: Path, spec_obj: dict, manifest_obj: dict) -> None:
    source_path.write_text(json.dumps(spec_obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    spec_sha = canonical_spec_sha256(spec_obj)
    manifest_obj["specSha256"] = spec_sha
    manifest_obj["testEvidence"]["specSha256"] = spec_sha
    manifest_path.write_text(json.dumps(manifest_obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def test_p4_01_repo_community_validation_and_deterministic_dual_build(tmp_path: Path) -> None:
    report = validate_community_directory(COMMUNITY_DIR, baseline_index_path=COMMUNITY_DIR / "index.json")
    assert report.ok, f"Repository community/ failed validation: {report.diagnostics}"
    assert len(report.submissions) == 2

    out_a = tmp_path / "build-a"
    out_b = tmp_path / "build-b"
    res_a = build_community_catalog(COMMUNITY_DIR, output_dir=out_a, allow_empty_baseline=True)
    res_b = build_community_catalog(COMMUNITY_DIR, output_dir=out_b, allow_empty_baseline=True)

    assert res_a.ok and res_b.ok
    assert res_a.entryCount == 2
    assert res_a.indexSha256 == res_b.indexSha256
    assert res_a.catalogSha256 == res_b.catalogSha256
    assert [(f.path, f.sha256, f.byteSize) for f in res_a.files] == [
        (f.path, f.sha256, f.byteSize) for f in res_b.files
    ]

    index_obj = json.loads((out_a / "index.json").read_text(encoding="utf-8"))
    assert index_obj["indexVersion"] == 1
    assert len(index_obj["entries"]) == 2
    by_id = {e["id"]: e for e in index_obj["entries"]}

    # Verify same-page entry exports BOTH Legado 3 and Code Novel Reader deterministically matching golden fixtures
    sp = by_id["fixture-novel-same-page"]
    assert sp["revision"] == 1
    assert sorted(sp["adapters"]) == ["code-novel-reader", "legado-3"]
    target_by_adapter = {t["adapterId"]: t for t in sp["targets"]}
    cnr_text = (out_a / target_by_adapter["code-novel-reader"]["path"]).read_text(encoding="utf-8")
    assert cnr_text == (FIXTURES_DIR / "golden" / "code-novel-reader-sample.json").read_text(encoding="utf-8")
    assert hashlib.sha256(cnr_text.encode("utf-8")).hexdigest() == target_by_adapter["code-novel-reader"]["sha256"]

    leg_sp_bytes = (out_a / target_by_adapter["legado-3"]["path"]).read_bytes()
    assert hashlib.sha256(leg_sp_bytes).hexdigest() == target_by_adapter["legado-3"]["sha256"]

    # Verify single-page fixture matches Legado golden fixture
    ns = by_id["fixture-novel-site"]
    ns_leg = ns["targets"][0]
    assert (out_a / ns_leg["path"]).read_text(encoding="utf-8") == (
        FIXTURES_DIR / "golden" / "legado-3-sample.json"
    ).read_text(encoding="utf-8")

    # Verify CLI determinism script exits 0 and matches apps/web/public/community/
    build_cli = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "build_community.py"),
            "--community-dir",
            str(COMMUNITY_DIR),
            "--baseline-index",
            str(COMMUNITY_DIR / "index.json"),
            "--output-dir",
            str(tmp_path / "cli-out"),
            "--verify-determinism",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert build_cli.returncode == 0, build_cli.stderr
    cli_payload = json.loads(build_cli.stdout)
    assert cli_payload["indexSha256"] == res_a.indexSha256

    if (WEB_PUBLIC_COMMUNITY_DIR / "index.json").is_file():
        pub_sha = hashlib.sha256((WEB_PUBLIC_COMMUNITY_DIR / "index.json").read_bytes()).hexdigest()
        assert pub_sha == res_a.indexSha256

    # Verify r1 publish -> r1 takedown -> r2 publish full lifecycle + stale r1 artifact cleanup in output & web sync dirs
    lc_seed = _copy_community_seed(tmp_path / "lifecycle-seed")
    lc_out = tmp_path / "lifecycle-out"
    lc_web = tmp_path / "lifecycle-web"
    b1 = build_community_catalog(
        lc_seed,
        output_dir=lc_out,
        allow_empty_baseline=True,
        sync_web_public_dir=lc_web,
    )
    assert b1.entryCount == 2
    assert (lc_out / "sources" / "fixture-novel-same-page" / "r1" / "source.json").is_file()
    assert (lc_out / "downloads" / "fixture-novel-same-page" / "r1" / "legado-3-3.26101819.json").is_file()
    assert (lc_out / "packages" / "fixture-novel-same-page" / "r1" / "fixture-novel-same-page-r1.community-import.json").is_file()
    assert (lc_web / "packages" / "fixture-novel-same-page" / "r1" / "fixture-novel-same-page-r1.community-import.json").is_file()
    idx1_snap = tmp_path / "lc-index-r1.json"
    shutil.copy2(lc_out / "index.json", idx1_snap)

    # Takedown fixture-novel-same-page r1 -> incremental rebuild over stale lc_out / lc_web must completely purge r1 artifacts
    (lc_seed / "takedowns.json").write_text(
        json.dumps(
            [
                {
                    "id": "fixture-novel-same-page",
                    "lastRevision": 1,
                    "reason": "r1 规则紧急下架测试",
                    "reference": "issue#42",
                    "delistedAt": "2026-11-26T01:00:00Z",
                }
            ],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    b_td = build_community_catalog(
        lc_seed,
        output_dir=lc_out,
        baseline_index_path=idx1_snap,
        sync_web_public_dir=lc_web,
    )
    assert b_td.entryCount == 1
    assert b_td.takedownCount == 1
    td_idx = json.loads((lc_out / "index.json").read_text(encoding="utf-8"))
    assert [e["id"] for e in td_idx["entries"]] == ["fixture-novel-site"]
    assert not list((lc_out).glob("*/fixture-novel-same-page/**/*"))
    assert not list((lc_web).glob("*/fixture-novel-same-page/**/*"))
    idx_td_snap = tmp_path / "lc-index-td1.json"
    shutil.copy2(lc_out / "index.json", idx_td_snap)

    # Plant stale r1 artifacts explicitly in lc_out and lc_web before publishing r2, then rebuild incrementally
    (lc_out / "sources" / "fixture-novel-same-page" / "r1").mkdir(parents=True, exist_ok=True)
    (lc_out / "sources" / "fixture-novel-same-page" / "r1" / "stale.json").write_text("{}", encoding="utf-8")
    (lc_web / "downloads" / "fixture-novel-same-page" / "r1").mkdir(parents=True, exist_ok=True)
    (lc_web / "downloads" / "fixture-novel-same-page" / "r1" / "stale.json").write_text("{}", encoding="utf-8")

    r2_dir = lc_seed / "submissions" / "fixture-novel-same-page" / "r2"
    shutil.copytree(FIXTURES_DIR / "community" / "fixture-novel-same-page-r2", r2_dir)
    b2 = build_community_catalog(
        lc_seed,
        output_dir=lc_out,
        baseline_index_path=idx_td_snap,
        sync_web_public_dir=lc_web,
    )
    assert b2.entryCount == 2
    assert b2.takedownCount == 1
    for root_dir in (lc_out, lc_web):
        r2_idx = json.loads((root_dir / "index.json").read_text(encoding="utf-8"))
        r2_sp = next(e for e in r2_idx["entries"] if e["id"] == "fixture-novel-same-page")
        assert r2_sp["revision"] == 2
        assert [r["revision"] for r in r2_sp["revisions"]] == [2]
        assert not (root_dir / "sources" / "fixture-novel-same-page" / "r1").exists()
        assert not (root_dir / "downloads" / "fixture-novel-same-page" / "r1").exists()
        assert not (root_dir / "packages" / "fixture-novel-same-page" / "r1").exists()
        assert (root_dir / "sources" / "fixture-novel-same-page" / "r2" / "source.json").is_file()
        assert (root_dir / "downloads" / "fixture-novel-same-page" / "r2" / "legado-3-3.26101819.json").is_file()
        assert (root_dir / "downloads" / "fixture-novel-same-page" / "r2" / "code-novel-reader-0.7.4.json").is_file()
        assert (
            root_dir
            / "packages"
            / "fixture-novel-same-page"
            / "r2"
            / "fixture-novel-same-page-r2.community-import.json"
        ).is_file()
        # Verify public index & artifacts contain NO raw keyword / snippet / assertionsSummary
        raw_text_dump = (root_dir / "index.json").read_text(encoding="utf-8")
        assert "assertionsSummary" not in raw_text_dump
        assert '"keyword"' not in raw_text_dump


def test_p4_01_negative_validation_cases_return_nonzero_with_diagnostics(tmp_path: Path) -> None:
    baseline_dir = tmp_path / "baseline"
    _copy_community_seed(baseline_dir)
    build_community_catalog(baseline_dir, allow_empty_baseline=True)
    baseline_index = baseline_dir / "index.json"

    negative_results: list[dict] = []

    def _expect_reject(
        case_name: str,
        mutate_fn,
        use_baseline: bool = False,
        *,
        allow_empty_baseline: bool = True,
        baseline_override: Path | None = None,
    ) -> None:
        case_dir = _copy_community_seed(tmp_path / f"neg-{case_name}")
        mutate_fn(case_dir)
        base_arg = baseline_override if baseline_override is not None else (baseline_index if use_baseline else None)
        proc = _run_validate_cli(case_dir, base_arg, allow_empty_baseline=allow_empty_baseline)
        assert proc.returncode != 0, f"Expected non-zero exit code for {case_name}, got 0: {proc.stdout}"
        payload = json.loads(proc.stdout)
        assert payload["ok"] is False
        assert len(payload["diagnostics"]) >= 1
        negative_results.append(
            {
                "case": case_name,
                "exitCode": proc.returncode,
                "codes": [d["code"] for d in payload["diagnostics"]],
                "diagnostics": payload["diagnostics"][:3],
            }
        )

    # 1. Invalid SourceSpec schema / selector
    def _bad_schema(d: Path) -> None:
        sp = d / "submissions" / "fixture-novel-site" / "r1" / "source.json"
        mp = d / "submissions" / "fixture-novel-site" / "r1" / "manifest.json"
        spec = json.loads(sp.read_text(encoding="utf-8"))
        manifest = json.loads(mp.read_text(encoding="utf-8"))
        spec["search"]["listSelector"] = "//div[@class='bad']"
        _rewrite_manifest_with_spec(mp, sp, spec, manifest)

    _expect_reject("invalid-schema-selector", _bad_schema)

    # 2. Duplicate ID / duplicate Source UUID
    def _dup_uuid(d: Path) -> None:
        clone_r1 = d / "submissions" / "duplicate-entry-clone" / "r1"
        shutil.copytree(d / "submissions" / "fixture-novel-site" / "r1", clone_r1)
        mp = clone_r1 / "manifest.json"
        manifest = json.loads(mp.read_text(encoding="utf-8"))
        manifest["id"] = "duplicate-entry-clone"
        mp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    _expect_reject("duplicate-source-uuid", _dup_uuid)

    # 3. Same revision content mutated without bumping revision
    def _mutate_same_rev(d: Path) -> None:
        sp = d / "submissions" / "fixture-novel-site" / "r1" / "source.json"
        mp = d / "submissions" / "fixture-novel-site" / "r1" / "manifest.json"
        spec = json.loads(sp.read_text(encoding="utf-8"))
        manifest = json.loads(mp.read_text(encoding="utf-8"))
        spec["name"] = "同版本偷改名称"
        _rewrite_manifest_with_spec(mp, sp, spec, manifest)

    _expect_reject("same-revision-content-mutated", _mutate_same_rev, use_baseline=True)

    # 4. Version regression (entry removed without takedown)
    def _version_regression(d: Path) -> None:
        shutil.rmtree(d / "submissions" / "fixture-novel-site")

    _expect_reject("version-regression", _version_regression, use_baseline=True)

    # 5. Missing license
    def _missing_license(d: Path) -> None:
        mp = d / "submissions" / "fixture-novel-site" / "r1" / "manifest.json"
        manifest = json.loads(mp.read_text(encoding="utf-8"))
        del manifest["license"]
        mp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    _expect_reject("missing-license", _missing_license)

    # 6. Incompatible target adapter (separate TOC page claiming code-novel-reader 0.7.4)
    def _incompatible_target(d: Path) -> None:
        mp = d / "submissions" / "fixture-novel-site" / "r1" / "manifest.json"
        manifest = json.loads(mp.read_text(encoding="utf-8"))
        manifest["targets"].append(
            {
                "adapterId": "code-novel-reader",
                "targetVersion": "0.7.4",
                "compatibilityStatus": "fixture-verified",
                "evidenceType": "controlled-fixture",
            }
        )
        mp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    _expect_reject("incompatible-target", _incompatible_target)

    # 7. Corrupted JSON file
    def _corrupted_file(d: Path) -> None:
        sp = d / "submissions" / "fixture-novel-site" / "r1" / "source.json"
        sp.write_text("{corrupted json", encoding="utf-8")

    _expect_reject("corrupted-file", _corrupted_file)

    # 8. Non-allowed public field & forbidden private content
    def _non_public_field(d: Path) -> None:
        mp = d / "submissions" / "fixture-novel-site" / "r1" / "manifest.json"
        manifest = json.loads(mp.read_text(encoding="utf-8"))
        manifest["rawHtmlSnapshot"] = "<html><body>leak</body></html>"
        manifest["changeSummary"] = "C:\\Users\\Alice\\secrets\\sk-12345678"
        mp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    _expect_reject("non-public-and-private-content", _non_public_field)

    # 9. Out-of-bounds symlink / unexpected file in submission dir
    def _unexpected_or_oob(d: Path) -> None:
        extra = d / "submissions" / "fixture-novel-site" / "r1" / "cookies.txt"
        extra.write_text("session=secret", encoding="utf-8")
        outside = tmp_path / "outside-secret.json"
        outside.write_text("{}", encoding="utf-8")
        link_path = d / "submissions" / "fixture-novel-site" / "r1" / "escape.json"
        try:
            os.symlink(outside, link_path)
        except OSError:
            pass

    _expect_reject("unexpected-or-oob-path", _unexpected_or_oob)

    # 10. Omitting both --baseline-index and --allow-empty-baseline must fail with BASELINE_REQUIRED
    _expect_reject("missing-baseline-flag", lambda _d: None, use_baseline=False, allow_empty_baseline=False)

    # 11. Specifying a nonexistent --baseline-index path must exit non-zero (MISSING_BASELINE_INDEX)
    _expect_reject(
        "nonexistent-baseline-file",
        lambda _d: None,
        baseline_override=tmp_path / "does-not-exist-index.json",
    )

    # 12. Tampered baseline index catalogSha256 must fail with TAMPERED_BASELINE_INDEX
    tampered_baseline = tmp_path / "tampered-baseline.json"
    tampered_obj = json.loads(baseline_index.read_text(encoding="utf-8"))
    tampered_obj["catalogSha256"] = "0" * 64
    tampered_baseline.write_text(json.dumps(tampered_obj, ensure_ascii=False, indent=2), encoding="utf-8")
    _expect_reject("tampered-baseline-digest", lambda _d: None, baseline_override=tampered_baseline)

    # 13 & 14. Removing or downgrading an existing takedown record compared to baseline must fail
    td_base_dir = _copy_community_seed(tmp_path / "td-baseline-seed")
    (td_base_dir / "takedowns.json").write_text(
        json.dumps(
            [
                {
                    "id": "fixture-novel-site",
                    "lastRevision": 1,
                    "reason": "baseline takedown",
                    "reference": "issue#99",
                    "delistedAt": "2026-11-26T02:00:00Z",
                }
            ],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    td_base_out = tmp_path / "td-baseline-out"
    build_community_catalog(td_base_dir, output_dir=td_base_out, allow_empty_baseline=True)
    td_base_idx = td_base_out / "index.json"

    _expect_reject(
        "takedown-record-removed",
        lambda d: (d / "takedowns.json").write_text("[]\n", encoding="utf-8"),
        baseline_override=td_base_idx,
    )

    # Lowering takedown lastRevision compared to baseline (lastRevision=2 -> lastRevision=1) must fail
    td_reg_dir = _copy_community_seed(tmp_path / "td-reg-baseline-seed")
    (td_reg_dir / "takedowns.json").write_text(
        json.dumps(
            [
                {
                    "id": "fixture-novel-site",
                    "lastRevision": 2,
                    "reason": "baseline takedown rev 2",
                    "reference": "issue#100",
                    "delistedAt": "2026-11-26T03:00:00Z",
                }
            ],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    td_reg_out = tmp_path / "td-reg-baseline-out"
    build_community_catalog(td_reg_dir, output_dir=td_reg_out, allow_empty_baseline=True)
    td_reg_idx = td_reg_out / "index.json"

    _expect_reject(
        "takedown-revision-regression",
        lambda d: (d / "takedowns.json").write_text(
            json.dumps(
                [
                    {
                        "id": "fixture-novel-site",
                        "lastRevision": 1,
                        "reason": "downgraded lastRevision",
                        "reference": "issue#100",
                        "delistedAt": "2026-11-26T03:00:00Z",
                    }
                ],
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        ),
        baseline_override=td_reg_idx,
    )

    assert any("NON_PUBLIC_FIELD_FORBIDDEN" in r["codes"] for r in negative_results)
    assert any("FORBIDDEN_PUBLIC_CONTENT" in r["codes"] for r in negative_results)
    assert any("LICENSE_MISSING" in r["codes"] for r in negative_results)
    assert any("SAME_REVISION_CONTENT_MUTATED" in r["codes"] for r in negative_results)
    assert any("VERSION_REGRESSION" in r["codes"] for r in negative_results)
    assert any("ADAPTER_SEPARATE_TOC_UNSUPPORTED" in r["codes"] for r in negative_results)
    assert any("INVALID_JSON" in r["codes"] for r in negative_results)
    assert any("DUPLICATE_SOURCE_UUID" in r["codes"] for r in negative_results)
    assert any("BASELINE_REQUIRED" in r["codes"] for r in negative_results)
    assert any("MISSING_BASELINE_INDEX" in r["codes"] for r in negative_results)
    assert any("TAMPERED_BASELINE_INDEX" in r["codes"] for r in negative_results)
    assert any("TAKEDOWN_RECORD_REMOVED" in r["codes"] for r in negative_results)
    assert any("TAKEDOWN_REVISION_REGRESSION" in r["codes"] for r in negative_results)
    assert any(
        any(c in ("UNEXPECTED_SUBMISSION_FILE", "SYMLINK_FORBIDDEN", "PATH_OUT_OF_BOUNDS") for c in r["codes"])
        for r in negative_results
    )

    # 15. Trusted PR regular-file extractor must reject symlinks cleanly
    pr_mock = tmp_path / "pr-mock-community"
    _copy_community_seed(pr_mock)
    outside_target = tmp_path / "outside-secret.txt"
    outside_target.write_text("secret", encoding="utf-8")
    symlink_candidate = pr_mock / "submissions" / "fixture-novel-site" / "r1" / "leak.json"
    symlink_created = False
    try:
        os.symlink(outside_target, symlink_candidate)
        symlink_created = True
    except OSError:
        symlink_created = False
    if symlink_created:
        ext_proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "extract_pr_community_data.py"),
                "--pr-community-dir",
                str(pr_mock),
                "--output-dir",
                str(tmp_path / "pr-extracted"),
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert ext_proc.returncode != 0
        assert "SYMLINK_FORBIDDEN" in ext_proc.stderr

    REPORT_ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    REPORT_ARTIFACT.write_text(
        json.dumps(
            {
                "validBuildEntryCount": 2,
                "negativeCaseCount": len(negative_results),
                "negativeCases": negative_results,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def test_p4_01_consecutive_releases_git_workflow_and_takedown_immutability(tmp_path: Path) -> None:
    """Verify protected-branch state.json across consecutive PRs, takedowns, raw deletion, hostile PRs, and Pages re-runs."""
    pr_wf = (REPO_ROOT / ".github" / "workflows" / "community-pr-validate.yml").read_text(encoding="utf-8")
    pages_wf = (REPO_ROOT / ".github" / "workflows" / "pages-deploy.yml").read_text(encoding="utf-8")
    pr_gate_src = (REPO_ROOT / "scripts" / "pr_validate_gate.py").read_text(encoding="utf-8")
    assert "pull_request_target:" in pr_wf
    assert "community/state.json" in pr_wf
    assert "scripts/pr_validate_gate.py" in pr_wf
    assert "--baseline-state" in pr_gate_src
    assert "--candidate-state" in pr_gate_src
    assert "--baseline-state community/state.json --candidate-state community/state.json" in pages_wf

    def _git(repo_dir: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert proc.returncode == 0, f"git {' '.join(args)} failed:\n{proc.stdout}\n{proc.stderr}"
        return proc.stdout.strip()

    def _run_pr_workflow_pipeline(
        base_checkout: Path,
        head_checkout: Path,
        work_dir: Path,
    ) -> tuple[int, dict, dict | None]:
        extracted = work_dir / "pr-community"
        ext = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "extract_pr_community_data.py"),
                "--pr-community-dir",
                str(head_checkout / "community"),
                "--output-dir",
                str(extracted),
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        if ext.returncode != 0:
            return ext.returncode, {"ok": False, "extractError": ext.stderr}, None

        base_state = base_checkout / "community" / "state.json"
        cand_state = extracted / "state.json"
        val_proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "validate_community.py"),
                "--community-dir",
                str(extracted),
                "--baseline-state",
                str(base_state),
                "--candidate-state",
                str(cand_state),
                "--json",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        val_payload = json.loads(val_proc.stdout)
        if val_proc.returncode != 0:
            return val_proc.returncode, val_payload, None

        built_dir = work_dir / "pr-built"
        bld_proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "build_community.py"),
                "--community-dir",
                str(extracted),
                "--baseline-state",
                str(base_state),
                "--candidate-state",
                str(cand_state),
                "--output-dir",
                str(built_dir),
                "--verify-determinism",
                "--json",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        bld_payload = json.loads(bld_proc.stdout)
        return bld_proc.returncode, val_payload, bld_payload

    def _checkout_pinned(repo_dir: Path, rev_sha: str, dest: Path) -> Path:
        subprocess.run(
            ["git", "clone", "--no-checkout", str(repo_dir), str(dest)],
            capture_output=True,
            text=True,
            check=True,
        )
        _git(dest, "checkout", rev_sha)
        return dest

    # C1: Initialize isolated Git repo and bootstrap initial r1 release + state.json
    repo = tmp_path / "git-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "P4 Tester")
    _git(repo, "config", "user.email", "p4-tester@example.test")

    _copy_community_seed(repo / "community")
    init_build = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "build_community.py"),
            "--community-dir",
            str(repo / "community"),
            "--allow-empty-baseline",
            "--write-state",
            str(repo / "community" / "state.json"),
            "--verify-determinism",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert init_build.returncode == 0, init_build.stderr
    _git(repo, "add", "community")
    _git(repo, "commit", "-m", "C1: bootstrap r1 community catalog & state.json")
    c1_sha = _git(repo, "rev-parse", "HEAD")
    c1_old_index_bytes = (repo / "community" / "index.json").read_bytes()

    # Record initial r1 digests to verify later retention after raw file deletion
    c1_state_obj = json.loads((repo / "community" / "state.json").read_text(encoding="utf-8"))
    r1_orig_hist = next(e for e in c1_state_obj["entries"] if e["id"] == "fixture-novel-same-page")["revisions"][0]

    # C2 (PR #1 -> merge): Takedown r1 and publish r2, deliberately leaving committed index.json at stale C1 (r1)!
    _git(repo, "checkout", "-b", "pr1-td-r1-pub-r2")
    (repo / "community" / "takedowns.json").write_text(
        json.dumps(
            [
                {
                    "id": "fixture-novel-same-page",
                    "lastRevision": 1,
                    "reason": "r1 规则紧急下架并通过 r2 恢复",
                    "reference": "issue#201",
                    "delistedAt": "2026-11-27T01:00:00Z",
                }
            ],
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    shutil.copytree(
        FIXTURES_DIR / "community" / "fixture-novel-same-page-r2",
        repo / "community" / "submissions" / "fixture-novel-same-page" / "r2",
    )
    base_c1_dir = _checkout_pinned(repo, c1_sha, tmp_path / "chk-c1")
    upd_s2 = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "validate_community.py"),
            "--community-dir",
            str(repo / "community"),
            "--baseline-state",
            str(base_c1_dir / "community" / "state.json"),
            "--write-state",
            str(repo / "community" / "state.json"),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert upd_s2.returncode == 0, upd_s2.stderr
    _git(repo, "add", "community")
    _git(repo, "commit", "-m", "PR1: takedown r1 and add r2")
    pr1_head_sha = _git(repo, "rev-parse", "HEAD")

    head_pr1_dir = _checkout_pinned(repo, pr1_head_sha, tmp_path / "chk-pr1")
    rc_pr1, _, bld_pr1 = _run_pr_workflow_pipeline(base_c1_dir, head_pr1_dir, tmp_path / "wf-pr1")
    assert rc_pr1 == 0 and bld_pr1 is not None and bld_pr1["entryCount"] == 2
    pr1_built_root = tmp_path / "wf-pr1" / "pr-built"
    assert not (pr1_built_root / "state.json").exists()
    assert not (pr1_built_root / "sources" / "fixture-novel-same-page" / "r1").exists()

    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "pr1-td-r1-pub-r2", "-m", "C2: merge PR1 (stale index.json kept on r1)")
    c2_sha = _git(repo, "rev-parse", "HEAD")
    # Prove main's index.json still reflects old r1 while main's state.json reflects r1 takedown + r2 accepted
    assert (repo / "community" / "index.json").read_bytes() == c1_old_index_bytes
    base_c2_dir = _checkout_pinned(repo, c2_sha, tmp_path / "chk-c2")

    # Hostile PRs against C2 (all validated via exact PR workflow against C2/community/state.json)
    hostile_outcomes: list[dict] = []

    def _run_hostile_branch(name: str, base_sha: str, base_dir: Path, mutate_fn) -> list[str]:
        branch = f"hostile-{name}"
        _git(repo, "checkout", "-B", branch, base_sha)
        mutate_fn(repo / "community")
        _git(repo, "add", "-A", "community")
        _git(repo, "commit", "--allow-empty", "-m", f"Hostile {name}")
        h_sha = _git(repo, "rev-parse", "HEAD")
        head_dir = _checkout_pinned(repo, h_sha, tmp_path / f"chk-{name}")
        rc, payload, _ = _run_pr_workflow_pipeline(base_dir, head_dir, tmp_path / f"wf-{name}")
        assert rc != 0, f"Hostile branch {name} unexpectedly succeeded: {payload}"
        codes = [d["code"] for d in payload.get("diagnostics", [])]
        hostile_outcomes.append({"case": name, "exitCode": rc, "codes": codes})
        _git(repo, "checkout", "main")
        return codes

    # H1: Delete active r2
    h1_codes = _run_hostile_branch(
        "delete-r2",
        c2_sha,
        base_c2_dir,
        lambda c: shutil.rmtree(c / "submissions" / "fixture-novel-same-page" / "r2"),
    )
    assert "VERSION_REGRESSION" in h1_codes

    # H2: Delete existing takedown record
    h2_codes = _run_hostile_branch(
        "delete-takedown",
        c2_sha,
        base_c2_dir,
        lambda c: (c / "takedowns.json").write_text("[]\n", encoding="utf-8"),
    )
    assert "TAKEDOWN_RECORD_REMOVED" in h2_codes

    # H3: Mutate delisted r1 content (recomputing valid specSha256/manifest digests)
    def _mutate_delisted_r1(comm: Path) -> None:
        r1_sp = comm / "submissions" / "fixture-novel-same-page" / "r1" / "source.json"
        r1_mp = comm / "submissions" / "fixture-novel-same-page" / "r1" / "manifest.json"
        spec = json.loads(r1_sp.read_text(encoding="utf-8"))
        manifest = json.loads(r1_mp.read_text(encoding="utf-8"))
        spec["name"] = "偷改已下架的 r1 内容"
        _rewrite_manifest_with_spec(r1_mp, r1_sp, spec, manifest)

    h3_codes = _run_hostile_branch("rewrite-delisted-r1", c2_sha, base_c2_dir, _mutate_delisted_r1)
    assert "SAME_REVISION_CONTENT_MUTATED" in h3_codes

    # H4: Tamper candidate state.json (remove r1 history from candidate ledger)
    def _tamper_cand_state(comm: Path) -> None:
        st_path = comm / "state.json"
        st_obj = json.loads(st_path.read_text(encoding="utf-8"))
        for e in st_obj["entries"]:
            if e["id"] == "fixture-novel-same-page":
                e["revisions"] = [r for r in e["revisions"] if r["revision"] != 1]
        st_path.write_text(json.dumps(st_obj, ensure_ascii=False, indent=2), encoding="utf-8")

    h4_codes = _run_hostile_branch("tamper-candidate-state", c2_sha, base_c2_dir, _tamper_cand_state)
    assert any(c in ("TAMPERED_CANDIDATE_STATE", "CANDIDATE_STATE_MISMATCH") for c in h4_codes)

    # C3 (Legitimate PR #2): Delete delisted r1 raw directory while retaining its digest in state.json!
    _git(repo, "checkout", "-b", "pr2-delete-delisted-r1", c2_sha)
    shutil.rmtree(repo / "community" / "submissions" / "fixture-novel-same-page" / "r1")
    upd_s3 = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "validate_community.py"),
            "--community-dir",
            str(repo / "community"),
            "--baseline-state",
            str(base_c2_dir / "community" / "state.json"),
            "--write-state",
            str(repo / "community" / "state.json"),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert upd_s3.returncode == 0, upd_s3.stderr
    _git(repo, "add", "-A", "community")
    _git(repo, "commit", "-m", "PR2: remove delisted r1 raw files while preserving history digest")
    pr2_head_sha = _git(repo, "rev-parse", "HEAD")

    head_pr2_dir = _checkout_pinned(repo, pr2_head_sha, tmp_path / "chk-pr2")
    rc_pr2, _, _ = _run_pr_workflow_pipeline(base_c2_dir, head_pr2_dir, tmp_path / "wf-pr2")
    assert rc_pr2 == 0
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "pr2-delete-delisted-r1", "-m", "C3: merge PR2")
    c3_sha = _git(repo, "rev-parse", "HEAD")
    base_c3_dir = _checkout_pinned(repo, c3_sha, tmp_path / "chk-c3")

    # Confirm C3 state.json still retains exact r1 hashes even though r1 raw folder is gone
    c3_state_obj = json.loads((repo / "community" / "state.json").read_text(encoding="utf-8"))
    c3_sp_revs = next(e for e in c3_state_obj["entries"] if e["id"] == "fixture-novel-same-page")["revisions"]
    assert c3_sp_revs[0] == r1_orig_hist

    # Hostile PR H5 against C3: re-introduce modified r1 after raw directory had been deleted -> STILL rejected!
    def _reintroduce_mutated_r1(comm: Path) -> None:
        r1_dir = comm / "submissions" / "fixture-novel-same-page" / "r1"
        r1_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(REPO_ROOT / "community" / "submissions" / "fixture-novel-same-page" / "r1", r1_dir, dirs_exist_ok=True)
        spec = json.loads((r1_dir / "source.json").read_text(encoding="utf-8"))
        manifest = json.loads((r1_dir / "manifest.json").read_text(encoding="utf-8"))
        spec["name"] = "删除原文件后偷改再复活的 r1"
        _rewrite_manifest_with_spec(r1_dir / "manifest.json", r1_dir / "source.json", spec, manifest)

    h5_codes = _run_hostile_branch("reintroduce-mutated-r1", c3_sha, base_c3_dir, _reintroduce_mutated_r1)
    assert "SAME_REVISION_CONTENT_MUTATED" in h5_codes

    # C4 (Legitimate PR #3): Publish r3 after r1 raw directory was removed
    _git(repo, "checkout", "-b", "pr3-publish-r3", c3_sha)
    r3_dir = repo / "community" / "submissions" / "fixture-novel-same-page" / "r3"
    shutil.copytree(FIXTURES_DIR / "community" / "fixture-novel-same-page-r2", r3_dir)
    r3_spec = json.loads((r3_dir / "source.json").read_text(encoding="utf-8"))
    r3_man = json.loads((r3_dir / "manifest.json").read_text(encoding="utf-8"))
    r3_spec["name"] = "同页详情目录示例站（受控夹具 v3）"
    r3_man["revision"] = 3
    r3_man["name"] = "同页详情目录示例站（受控夹具 v3）"
    r3_man["changeSummary"] = "连续发布测试：在下架 r1 并清理原文件后发布 r3"
    r3_man["testEvidence"]["sourceVersionNumber"] = 3
    _rewrite_manifest_with_spec(r3_dir / "manifest.json", r3_dir / "source.json", r3_spec, r3_man)

    upd_s4 = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "validate_community.py"),
            "--community-dir",
            str(repo / "community"),
            "--baseline-state",
            str(base_c3_dir / "community" / "state.json"),
            "--write-state",
            str(repo / "community" / "state.json"),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert upd_s4.returncode == 0, upd_s4.stderr
    _git(repo, "add", "community")
    _git(repo, "commit", "-m", "PR3: publish r3 cleanly")
    pr3_head_sha = _git(repo, "rev-parse", "HEAD")

    head_pr3_dir = _checkout_pinned(repo, pr3_head_sha, tmp_path / "chk-pr3")
    rc_pr3, _, _ = _run_pr_workflow_pipeline(base_c3_dir, head_pr3_dir, tmp_path / "wf-pr3")
    assert rc_pr3 == 0
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "pr3-publish-r3", "-m", "C4: merge PR3 (r3)")
    c4_sha = _git(repo, "rev-parse", "HEAD")

    # Pages deploy workflow simulation & same-commit re-run determinism on C4
    pages_chk = _checkout_pinned(repo, c4_sha, tmp_path / "chk-pages-c4")
    pages_runs: list[dict] = []
    for run_idx in (1, 2):
        val_p = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "validate_community.py"),
                "--community-dir",
                str(pages_chk / "community"),
                "--baseline-state",
                str(pages_chk / "community" / "state.json"),
                "--candidate-state",
                str(pages_chk / "community" / "state.json"),
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert val_p.returncode == 0, val_p.stderr
        out_p = tmp_path / f"pages-built-run-{run_idx}"
        bld_p = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "build_community.py"),
                "--community-dir",
                str(pages_chk / "community"),
                "--baseline-state",
                str(pages_chk / "community" / "state.json"),
                "--candidate-state",
                str(pages_chk / "community" / "state.json"),
                "--output-dir",
                str(out_p),
                "--verify-determinism",
                "--json",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert bld_p.returncode == 0, bld_p.stderr
        pages_runs.append(json.loads(bld_p.stdout))

    assert pages_runs[0]["indexSha256"] == pages_runs[1]["indexSha256"]
    assert pages_runs[0]["catalogSha256"] == pages_runs[1]["catalogSha256"]
    assert [(f["path"], f["sha256"]) for f in pages_runs[0]["files"]] == [
        (f["path"], f["sha256"]) for f in pages_runs[1]["files"]
    ]

    final_out = tmp_path / "pages-built-run-1"
    final_idx = json.loads((final_out / "index.json").read_text(encoding="utf-8"))
    sp_final = next(e for e in final_idx["entries"] if e["id"] == "fixture-novel-same-page")
    assert sp_final["revision"] == 3
    assert [r["revision"] for r in sp_final["revisions"]] == [2, 3]
    assert not (final_out / "state.json").exists()
    assert not (final_out / "sources" / "fixture-novel-same-page" / "r1").exists()
    assert not (final_out / "downloads" / "fixture-novel-same-page" / "r1").exists()
    assert not (final_out / "packages" / "fixture-novel-same-page" / "r1").exists()
    assert (final_out / "sources" / "fixture-novel-same-page" / "r2" / "source.json").is_file()
    assert (final_out / "sources" / "fixture-novel-same-page" / "r3" / "source.json").is_file()
    assert (final_out / "packages" / "fixture-novel-same-page" / "r3" / "fixture-novel-same-page-r3.community-import.json").is_file()

    # Verify mirrored web public catalog also excludes state.json and r1
    sync_web_out = tmp_path / "pages-web-public"
    build_community_catalog(
        pages_chk / "community",
        output_dir=final_out,
        baseline_state_path=pages_chk / "community" / "state.json",
        candidate_state_path=pages_chk / "community" / "state.json",
        sync_web_public_dir=sync_web_out,
    )
    assert not (sync_web_out / "state.json").exists()
    assert not (sync_web_out / "sources" / "fixture-novel-same-page" / "r1").exists()

    CONSEC_ARTIFACT = REPO_ROOT / "tests" / "artifacts" / "p4_consecutive_release_report.json"
    CONSEC_ARTIFACT.write_text(
        json.dumps(
            {
                "commits": {"c1": c1_sha, "c2": c2_sha, "c3": c3_sha, "c4": c4_sha},
                "finalIndexSha256": pages_runs[0]["indexSha256"],
                "finalCatalogSha256": pages_runs[0]["catalogSha256"],
                "rerunMatched": pages_runs[0]["indexSha256"] == pages_runs[1]["indexSha256"],
                "c3PreservedDelistedR1SpecSha256": c3_sp_revs[0]["specSha256"],
                "finalSamePageRevisions": [r["revision"] for r in sp_final["revisions"]],
                "hostilePrRejections": hostile_outcomes,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def test_p4_01_github_pages_anti_rollback_and_pr_gate_paths(tmp_path: Path) -> None:
    """Verify Pages anti-rollback gates, non-main workflow_dispatch block, and docs-only vs community PR gate paths."""
    pr_wf = (REPO_ROOT / ".github" / "workflows" / "community-pr-validate.yml").read_text(encoding="utf-8")
    pages_wf = (REPO_ROOT / ".github" / "workflows" / "pages-deploy.yml").read_text(encoding="utf-8")

    # Workflow structural security invariants
    assert "permissions:\n  contents: read\n" in pr_wf
    assert "paths:" not in pr_wf
    assert "scripts/pr_validate_gate.py" in pr_wf
    assert "persist-credentials: false" in pr_wf and "persist-credentials: false" in pages_wf
    assert "cancel-in-progress: false" in pages_wf
    assert "  build-and-deploy:\n    if: ${{ github.ref == 'refs/heads/main' }}\n" in pages_wf
    for env_line in (
        "EVENT_NAME: ${{ github.event_name }}",
        "TRIGGER_REF: ${{ github.ref }}",
        "BUILD_SHA: ${{ github.sha }}",
        "REPO_SLUG: ${{ github.repository }}",
        "GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}",
    ):
        assert env_line in pages_wf, f"Missing expected env binding in pages-deploy.yml: {env_line}"

    # Verify zero direct ${{ ... }} interpolation inside any `run:` shell script block
    run_block_indent: int | None = None
    for line in pages_wf.splitlines():
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        if run_block_indent is not None:
            if stripped and indent <= run_block_indent:
                run_block_indent = None
            else:
                assert "${{" not in line, f"Unsafe GitHub expression directly inside run block: {line}"
                continue
        if stripped.startswith("run:"):
            inline_cmd = stripped[len("run:"):].strip()
            if inline_cmd in {"|", "|-", "|+", ">", ">-", ">+"}:
                run_block_indent = indent
            else:
                assert "${{" not in inline_cmd, f"Unsafe GitHub expression directly in inline run: {line}"

    assert "scripts/pages_deploy_gate.py check-ref" in pages_wf
    assert "scripts/pages_deploy_gate.py bind-artifact" in pages_wf
    verify_cmd = "scripts/pages_deploy_gate.py verify-before-deploy"
    first_verify_idx = pages_wf.index(verify_cmd)
    upload_idx = pages_wf.index("actions/upload-pages-artifact")
    second_verify_idx = pages_wf.index(verify_cmd, upload_idx)
    deploy_idx = pages_wf.index("actions/deploy-pages")
    assert first_verify_idx < upload_idx < second_verify_idx < deploy_idx
    assert pages_wf.count('--expected-commit-sha "$BUILD_SHA"') == 2
    assert pages_wf[first_verify_idx:].count("--state-file community/state.json") == 2

    def _git(cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert proc.returncode == 0, f"git {' '.join(args)} failed:\n{proc.stdout}\n{proc.stderr}"
        return proc.stdout.strip()

    # Initialize bare remote `origin.git` and working repo seeded with scripts/, core/, adapters/, community/
    bare_remote = tmp_path / "origin.git"
    bare_remote.mkdir()
    _git(bare_remote, "init", "--bare", "-b", "main")

    work = tmp_path / "work"
    _git(tmp_path, "clone", str(bare_remote), str(work))
    _git(work, "checkout", "-b", "main")
    _git(work, "config", "user.name", "P4 Gate Tester")
    _git(work, "config", "user.email", "p4-gate@example.test")

    for pkg_dir in ("scripts", "core", "adapters"):
        shutil.copytree(
            REPO_ROOT / pkg_dir,
            work / pkg_dir,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"),
        )
    _copy_community_seed(work / "community")
    init_b = subprocess.run(
        [
            sys.executable,
            str(work / "scripts" / "build_community.py"),
            "--community-dir",
            str(work / "community"),
            "--allow-empty-baseline",
            "--write-state",
            str(work / "community" / "state.json"),
            "--verify-determinism",
        ],
        cwd=str(work),
        capture_output=True,
        text=True,
        check=False,
    )
    assert init_b.returncode == 0, init_b.stderr
    _git(work, "add", ".")
    _git(work, "commit", "-m", "C1: initial r1 release")
    _git(work, "push", "-u", "origin", "main")
    c1_sha = _git(work, "rev-parse", "HEAD")

    live_pages_dir = tmp_path / "live-pages"

    def _run_pages_pipeline(
        *,
        commit_sha: str,
        ref: str,
        event_name: str,
        dist_dir: Path,
        step_dir: Path,
        skip_check_ref: bool = False,
        advance_remote_after_bind_fn=None,
        advance_remote_after_upload_fn=None,
        deploy: bool = True,
    ) -> dict:
        chk = step_dir / "checkout"
        _git(tmp_path, "clone", "--no-checkout", str(bare_remote), str(chk))
        _git(chk, "checkout", commit_sha)

        if not skip_check_ref:
            rc_chk = subprocess.run(
                [
                    sys.executable,
                    str(chk / "scripts" / "pages_deploy_gate.py"),
                    "check-ref",
                    "--event-name",
                    event_name,
                    "--ref",
                    ref,
                    "--build-sha",
                    commit_sha,
                    "--remote-url",
                    str(bare_remote),
                    "--repo-dir",
                    str(chk),
                    "--protected-branch",
                    "main",
                    "--json",
                ],
                cwd=str(chk),
                capture_output=True,
                text=True,
                check=False,
            )
            payload_chk = json.loads(rc_chk.stdout)
            if rc_chk.returncode != 0:
                return {"ok": False, "stage": "check-ref", "exitCode": rc_chk.returncode, **payload_chk}

        if dist_dir.exists():
            shutil.rmtree(dist_dir)
        dist_dir.mkdir(parents=True, exist_ok=True)
        (dist_dir / "index.html").write_text("<html><body>BookSource Studio Pages</body></html>\n", encoding="utf-8")

        bld = subprocess.run(
            [
                sys.executable,
                str(chk / "scripts" / "build_community.py"),
                "--community-dir",
                str(chk / "community"),
                "--baseline-state",
                str(chk / "community" / "state.json"),
                "--candidate-state",
                str(chk / "community" / "state.json"),
                "--output-dir",
                str(dist_dir / "community"),
                "--verify-determinism",
                "--json",
            ],
            cwd=str(chk),
            capture_output=True,
            text=True,
            check=False,
        )
        assert bld.returncode == 0, bld.stderr

        binding_file = dist_dir / "pages-build-binding.json"
        bind_p = subprocess.run(
            [
                sys.executable,
                str(chk / "scripts" / "pages_deploy_gate.py"),
                "bind-artifact",
                "--build-sha",
                commit_sha,
                "--state-file",
                str(chk / "community" / "state.json"),
                "--dist-dir",
                str(dist_dir),
                "--binding-file",
                str(binding_file),
                "--protected-branch",
                "main",
                "--json",
            ],
            cwd=str(chk),
            capture_output=True,
            text=True,
            check=False,
        )
        assert bind_p.returncode == 0, bind_p.stderr
        bind_payload = json.loads(bind_p.stdout)

        if advance_remote_after_bind_fn is not None:
            advance_remote_after_bind_fn()

        def _invoke_verify() -> tuple[int, dict]:
            vp = subprocess.run(
                [
                    sys.executable,
                    str(chk / "scripts" / "pages_deploy_gate.py"),
                    "verify-before-deploy",
                    "--binding-file",
                    str(binding_file),
                    "--dist-dir",
                    str(dist_dir),
                    "--remote-url",
                    str(bare_remote),
                    "--expected-commit-sha",
                    commit_sha,
                    "--state-file",
                    str(chk / "community" / "state.json"),
                    "--repo-dir",
                    str(chk),
                    "--protected-branch",
                    "main",
                    "--json",
                ],
                cwd=str(chk),
                capture_output=True,
                text=True,
                check=False,
            )
            return vp.returncode, json.loads(vp.stdout)

        ver_pre_rc, ver_pre_payload = _invoke_verify()
        if ver_pre_rc != 0:
            return {"ok": False, "stage": "verify-before-upload", "exitCode": ver_pre_rc, **ver_pre_payload}

        if advance_remote_after_upload_fn is not None:
            advance_remote_after_upload_fn()

        ver_post_rc, ver_post_payload = _invoke_verify()
        if ver_post_rc != 0:
            return {"ok": False, "stage": "verify-before-deploy", "exitCode": ver_post_rc, **ver_post_payload}

        if deploy:
            if live_pages_dir.exists():
                shutil.rmtree(live_pages_dir)
            shutil.copytree(dist_dir, live_pages_dir)

        return {"ok": True, "stage": "deployed", "checkoutDir": str(chk), "binding": bind_payload, "verify": ver_post_payload}

    # 1. C1 deploy succeeds while origin/main == C1
    p_c1 = _run_pages_pipeline(
        commit_sha=c1_sha,
        ref="refs/heads/main",
        event_name="push",
        dist_dir=tmp_path / "dist-c1",
        step_dir=tmp_path / "run-c1",
    )
    assert p_c1["ok"] is True
    assert (live_pages_dir / "community" / "packages" / "fixture-novel-same-page" / "r1").is_dir()

    # 2. Prepare C2 (takedown r1 + publish r2) on a helper branch/push -> C2 deploys cleanly and removes r1
    def _push_c2_to_origin_main() -> str:
        _git(work, "checkout", "main")
        (work / "community" / "takedowns.json").write_text(
            json.dumps(
                [
                    {
                        "id": "fixture-novel-same-page",
                        "lastRevision": 1,
                        "reason": "C2 下架 r1 并恢复 r2",
                        "reference": "issue#301",
                        "delistedAt": "2026-11-27T02:00:00Z",
                    }
                ],
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        shutil.copytree(
            FIXTURES_DIR / "community" / "fixture-novel-same-page-r2",
            work / "community" / "submissions" / "fixture-novel-same-page" / "r2",
        )
        val_u = subprocess.run(
            [
                sys.executable,
                str(work / "scripts" / "validate_community.py"),
                "--community-dir",
                str(work / "community"),
                "--baseline-state",
                str(work / "community" / "state.json"),
                "--write-state",
                str(work / "community" / "state.json"),
            ],
            cwd=str(work),
            capture_output=True,
            text=True,
            check=False,
        )
        assert val_u.returncode == 0, val_u.stderr
        _git(work, "add", "community")
        _git(work, "commit", "-m", "C2: takedown r1 and publish r2")
        _git(work, "push", "origin", "main")
        return _git(work, "rev-parse", "HEAD")

    # 3. Race simulation: start building C1 before C2, advance origin/main to C2 mid-build -> pre-deploy gate blocks C1!
    race_holder: dict[str, str] = {}

    def _advance_during_build() -> None:
        race_holder["c2_sha"] = _push_c2_to_origin_main()

    p_c1_race = _run_pages_pipeline(
        commit_sha=c1_sha,
        ref="refs/heads/main",
        event_name="push",
        dist_dir=tmp_path / "dist-c1-race",
        step_dir=tmp_path / "run-c1-race",
        skip_check_ref=True,  # build started while C1 was still main, then origin/main moved to C2 before upload
        advance_remote_after_bind_fn=_advance_during_build,
    )
    c2_sha = race_holder["c2_sha"]
    assert p_c1_race["ok"] is False and p_c1_race["stage"] == "verify-before-upload"
    assert p_c1_race["code"] == "STALE_COMMIT_BLOCKED"

    # Deploy C2 cleanly and confirm r1 is absent while r2 is active
    p_c2_first = _run_pages_pipeline(
        commit_sha=c2_sha,
        ref="refs/heads/main",
        event_name="push",
        dist_dir=tmp_path / "dist-c2-1",
        step_dir=tmp_path / "run-c2-1",
    )
    assert p_c2_first["ok"] is True
    assert not (live_pages_dir / "community" / "sources" / "fixture-novel-same-page" / "r1").exists()
    assert not (live_pages_dir / "community" / "downloads" / "fixture-novel-same-page" / "r1").exists()
    assert not (live_pages_dir / "community" / "packages" / "fixture-novel-same-page" / "r1").exists()
    c2_live_index_before = (live_pages_dir / "community" / "index.json").read_bytes()

    # 4. Attempt stale rerun of C1 after C2 is deployed -> blocked at check-ref AND pre-deploy; r1 stays absent!
    p_c1_stale = _run_pages_pipeline(
        commit_sha=c1_sha,
        ref="refs/heads/main",
        event_name="push",
        dist_dir=tmp_path / "dist-c1-stale",
        step_dir=tmp_path / "run-c1-stale",
    )
    assert p_c1_stale["ok"] is False and p_c1_stale["stage"] == "check-ref"
    assert p_c1_stale["code"] == "STALE_COMMIT_BLOCKED"
    assert (live_pages_dir / "community" / "index.json").read_bytes() == c2_live_index_before
    assert not (live_pages_dir / "community" / "sources" / "fixture-novel-same-page" / "r1").exists()

    # 5. Manual workflow_dispatch on non-main feature branch -> blocked with NON_MAIN_REF_FORBIDDEN
    _git(work, "checkout", "-b", "feature/manual-dispatch-test", c2_sha)
    (work / "docs-note.md").write_text("feature branch change\n", encoding="utf-8")
    _git(work, "add", "docs-note.md")
    _git(work, "commit", "-m", "feature commit")
    _git(work, "push", "-u", "origin", "feature/manual-dispatch-test")
    feat_sha = _git(work, "rev-parse", "HEAD")

    p_non_main = _run_pages_pipeline(
        commit_sha=feat_sha,
        ref="refs/heads/feature/manual-dispatch-test",
        event_name="workflow_dispatch",
        dist_dir=tmp_path / "dist-feat",
        step_dir=tmp_path / "run-feat",
    )
    assert p_non_main["ok"] is False and p_non_main["stage"] == "check-ref"
    assert p_non_main["code"] == "NON_MAIN_REF_FORBIDDEN"

    # 6. Deterministic same-commit workflow_dispatch rerun of current C2 on main -> allowed & identical digests!
    p_c2_rerun = _run_pages_pipeline(
        commit_sha=c2_sha,
        ref="refs/heads/main",
        event_name="workflow_dispatch",
        dist_dir=tmp_path / "dist-c2-2",
        step_dir=tmp_path / "run-c2-2",
    )
    assert p_c2_rerun["ok"] is True
    assert p_c2_rerun["binding"]["indexSha256"] == p_c2_first["binding"]["indexSha256"]
    assert p_c2_rerun["binding"]["catalogSha256"] == p_c2_first["binding"]["catalogSha256"]
    assert p_c2_rerun["binding"]["artifactTreeSha256"] == p_c2_first["binding"]["artifactTreeSha256"]
    assert (tmp_path / "dist-c2-2" / "pages-build-binding.json").read_bytes() == (
        tmp_path / "dist-c2-1" / "pages-build-binding.json"
    ).read_bytes()

    # 6b. Binding-tamper rejections: mutate bindingVersion, protectedBranch, commitSha, stateSha256,
    # catalogSha256, and indexSha256 / artifactTreeSha256 individually -> each must fail with explicit code
    c2_chk = Path(p_c2_rerun["checkoutDir"])

    def _verify_tampered(name: str, mutate_binding_fn) -> dict:
        t_dist = tmp_path / f"dist-tamper-{name}"
        shutil.copytree(tmp_path / "dist-c2-2", t_dist)
        t_bind_path = t_dist / "pages-build-binding.json"
        t_bind = json.loads(t_bind_path.read_text(encoding="utf-8"))
        mutate_binding_fn(t_bind, t_dist)
        t_bind_path.write_text(json.dumps(t_bind, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tp = subprocess.run(
            [
                sys.executable,
                str(c2_chk / "scripts" / "pages_deploy_gate.py"),
                "verify-before-deploy",
                "--binding-file",
                str(t_bind_path),
                "--dist-dir",
                str(t_dist),
                "--remote-url",
                str(bare_remote),
                "--expected-commit-sha",
                c2_sha,
                "--state-file",
                str(c2_chk / "community" / "state.json"),
                "--repo-dir",
                str(c2_chk),
                "--protected-branch",
                "main",
                "--json",
            ],
            cwd=str(c2_chk),
            capture_output=True,
            text=True,
            check=False,
        )
        assert tp.returncode != 0, f"Tampered '{name}' unexpectedly passed"
        return json.loads(tp.stdout)

    tamper_results = {
        "bindingVersion": _verify_tampered("version", lambda b, _d: b.__setitem__("bindingVersion", 2)),
        "protectedBranch": _verify_tampered(
            "branch", lambda b, _d: b.__setitem__("protectedBranch", "feature/manual-dispatch-test")
        ),
        "commitSha": _verify_tampered("commit", lambda b, _d: b.__setitem__("commitSha", c1_sha)),
        "stateSha256": _verify_tampered("state", lambda b, _d: b.__setitem__("stateSha256", "0" * 64)),
        "catalogSha256": _verify_tampered("catalog", lambda b, _d: b.__setitem__("catalogSha256", "f" * 64)),
        "indexSha256": _verify_tampered("index", lambda b, _d: b.__setitem__("indexSha256", "a" * 64)),
        "artifactTreeSha256": _verify_tampered("tree", lambda b, _d: b.__setitem__("artifactTreeSha256", "b" * 64)),
    }
    assert tamper_results["bindingVersion"]["code"] == "BINDING_VERSION_MISMATCH"
    assert tamper_results["protectedBranch"]["code"] == "BINDING_BRANCH_MISMATCH"
    assert tamper_results["commitSha"]["code"] == "BINDING_COMMIT_MISMATCH"
    assert tamper_results["stateSha256"]["code"] == "BINDING_STATE_MISMATCH"
    assert tamper_results["catalogSha256"]["code"] == "BINDING_CATALOG_MISMATCH"
    assert tamper_results["indexSha256"]["code"] == "ARTIFACT_BINDING_MISMATCH"
    assert tamper_results["artifactTreeSha256"]["code"] == "ARTIFACT_BINDING_MISMATCH"

    # 6c. Race simulation after upload succeeds (before deploy-pages): main advances from C2 to C3 during upload
    def _push_c3_to_origin_main() -> str:
        _git(work, "checkout", "main")
        (work / "community" / "RELEASE_NOTE.md").write_text("C3 advances main during upload\n", encoding="utf-8")
        _git(work, "add", "community/RELEASE_NOTE.md")
        _git(work, "commit", "-m", "C3: advance main during pages upload")
        _git(work, "push", "origin", "main")
        return _git(work, "rev-parse", "HEAD")

    upload_race_holder: dict[str, str] = {}

    def _advance_during_upload() -> None:
        upload_race_holder["c3_sha"] = _push_c3_to_origin_main()

    p_c2_upload_race = _run_pages_pipeline(
        commit_sha=c2_sha,
        ref="refs/heads/main",
        event_name="push",
        dist_dir=tmp_path / "dist-c2-upload-race",
        step_dir=tmp_path / "run-c2-upload-race",
        advance_remote_after_upload_fn=_advance_during_upload,
    )
    c3_sha = upload_race_holder["c3_sha"]
    assert p_c2_upload_race["ok"] is False and p_c2_upload_race["stage"] == "verify-before-deploy"
    assert p_c2_upload_race["code"] == "STALE_COMMIT_BLOCKED"
    assert (live_pages_dir / "community" / "index.json").read_bytes() == c2_live_index_before
    assert not (live_pages_dir / "community" / "sources" / "fixture-novel-same-page" / "r1").exists()

    # Current main C3 deploy and deterministic workflow_dispatch rerun still succeed
    p_c3_first = _run_pages_pipeline(
        commit_sha=c3_sha,
        ref="refs/heads/main",
        event_name="push",
        dist_dir=tmp_path / "dist-c3-1",
        step_dir=tmp_path / "run-c3-1",
    )
    assert p_c3_first["ok"] is True
    p_c3_rerun = _run_pages_pipeline(
        commit_sha=c3_sha,
        ref="refs/heads/main",
        event_name="workflow_dispatch",
        dist_dir=tmp_path / "dist-c3-2",
        step_dir=tmp_path / "run-c3-2",
    )
    assert p_c3_rerun["ok"] is True
    assert p_c3_rerun["binding"]["artifactTreeSha256"] == p_c3_first["binding"]["artifactTreeSha256"]

    # 7. PR Gate: Docs-only PR (with sparse-checkout mirroring Actions workflow) -> explicit NO_COMMUNITY_DATA_CHANGES pass!
    _git(work, "checkout", "-b", "pr-docs-only", c3_sha)
    (work / "README-docs-only.md").write_text("# Doc Update\nOnly documentation.\n", encoding="utf-8")
    _git(work, "add", "README-docs-only.md")
    _git(work, "commit", "-m", "PR: docs only update")
    _git(work, "push", "-u", "origin", "pr-docs-only")
    pr_docs_sha = _git(work, "rev-parse", "HEAD")

    base_c2_chk = tmp_path / "pr-base-c2"
    _git(tmp_path, "clone", "--no-checkout", str(bare_remote), str(base_c2_chk))
    _git(base_c2_chk, "checkout", c3_sha)

    pr_docs_sparse = tmp_path / "pr-head-docs-sparse"
    _git(tmp_path, "clone", "--no-checkout", "--sparse", str(bare_remote), str(pr_docs_sparse))
    _git(pr_docs_sparse, "sparse-checkout", "set", "--no-cone", "community/submissions", "community/takedowns.json", "community/state.json")
    _git(pr_docs_sparse, "checkout", pr_docs_sha)

    docs_gate_proc = subprocess.run(
        [
            sys.executable,
            str(base_c2_chk / "scripts" / "pr_validate_gate.py"),
            "--base-repo",
            str(base_c2_chk),
            "--base-sha",
            c3_sha,
            "--pr-repo",
            str(pr_docs_sparse),
            "--head-sha",
            pr_docs_sha,
            "--work-dir",
            str(tmp_path / "wf-gate-docs"),
            "--json",
        ],
        cwd=str(base_c2_chk),
        capture_output=True,
        text=True,
        check=False,
    )
    assert docs_gate_proc.returncode == 0, docs_gate_proc.stderr
    docs_gate_payload = json.loads(docs_gate_proc.stdout)
    assert docs_gate_payload["ok"] is True
    assert docs_gate_payload["mode"] == "NO_COMMUNITY_DATA_CHANGES"
    assert docs_gate_payload["changedPaths"] == ["README-docs-only.md"]

    # 8. PR Gate: Valid community r3 PR vs Hostile PR rewriting delisted r1
    _git(work, "checkout", "-b", "pr-community-r3", c3_sha)
    r3_dir = work / "community" / "submissions" / "fixture-novel-same-page" / "r3"
    shutil.copytree(FIXTURES_DIR / "community" / "fixture-novel-same-page-r2", r3_dir)
    r3_spec = json.loads((r3_dir / "source.json").read_text(encoding="utf-8"))
    r3_man = json.loads((r3_dir / "manifest.json").read_text(encoding="utf-8"))
    r3_spec["name"] = "门禁测试 r3"
    r3_man["revision"] = 3
    r3_man["name"] = "门禁测试 r3"
    r3_man["changeSummary"] = "PR 门禁验证合法新增 r3"
    r3_man["testEvidence"]["sourceVersionNumber"] = 3
    _rewrite_manifest_with_spec(r3_dir / "manifest.json", r3_dir / "source.json", r3_spec, r3_man)
    val_r3_u = subprocess.run(
        [
            sys.executable,
            str(base_c2_chk / "scripts" / "validate_community.py"),
            "--community-dir",
            str(work / "community"),
            "--baseline-state",
            str(base_c2_chk / "community" / "state.json"),
            "--write-state",
            str(work / "community" / "state.json"),
        ],
        cwd=str(work),
        capture_output=True,
        text=True,
        check=False,
    )
    assert val_r3_u.returncode == 0, val_r3_u.stderr
    _git(work, "add", "community")
    _git(work, "commit", "-m", "PR: add valid r3")
    _git(work, "push", "-u", "origin", "pr-community-r3")
    pr_r3_sha = _git(work, "rev-parse", "HEAD")

    pr_r3_sparse = tmp_path / "pr-head-r3-sparse"
    _git(tmp_path, "clone", "--no-checkout", "--sparse", str(bare_remote), str(pr_r3_sparse))
    _git(pr_r3_sparse, "sparse-checkout", "set", "--no-cone", "community/submissions", "community/takedowns.json", "community/state.json")
    _git(pr_r3_sparse, "checkout", pr_r3_sha)

    r3_gate_proc = subprocess.run(
        [
            sys.executable,
            str(base_c2_chk / "scripts" / "pr_validate_gate.py"),
            "--base-repo",
            str(base_c2_chk),
            "--base-sha",
            c3_sha,
            "--pr-repo",
            str(pr_r3_sparse),
            "--head-sha",
            pr_r3_sha,
            "--work-dir",
            str(tmp_path / "wf-gate-r3"),
            "--json",
        ],
        cwd=str(base_c2_chk),
        capture_output=True,
        text=True,
        check=False,
    )
    assert r3_gate_proc.returncode == 0, r3_gate_proc.stderr
    r3_gate_payload = json.loads(r3_gate_proc.stdout)
    assert r3_gate_payload["ok"] is True
    assert r3_gate_payload["mode"] == "COMMUNITY_DATA_VALIDATED"

    # Hostile PR mutating delisted r1 against C3 -> rejected by pr_validate_gate.py!
    _git(work, "checkout", "-b", "pr-hostile-r1-edit", c3_sha)
    bad_r1_sp = work / "community" / "submissions" / "fixture-novel-same-page" / "r1" / "source.json"
    bad_r1_mp = work / "community" / "submissions" / "fixture-novel-same-page" / "r1" / "manifest.json"
    bad_spec = json.loads(bad_r1_sp.read_text(encoding="utf-8"))
    bad_man = json.loads(bad_r1_mp.read_text(encoding="utf-8"))
    bad_spec["name"] = "恶意改写 r1"
    _rewrite_manifest_with_spec(bad_r1_mp, bad_r1_sp, bad_spec, bad_man)
    _git(work, "add", "community")
    _git(work, "commit", "-m", "PR: hostile edit to delisted r1")
    _git(work, "push", "-u", "origin", "pr-hostile-r1-edit")
    pr_bad_sha = _git(work, "rev-parse", "HEAD")

    pr_bad_sparse = tmp_path / "pr-head-bad-sparse"
    _git(tmp_path, "clone", "--no-checkout", "--sparse", str(bare_remote), str(pr_bad_sparse))
    _git(pr_bad_sparse, "sparse-checkout", "set", "--no-cone", "community/submissions", "community/takedowns.json", "community/state.json")
    _git(pr_bad_sparse, "checkout", pr_bad_sha)

    bad_gate_proc = subprocess.run(
        [
            sys.executable,
            str(base_c2_chk / "scripts" / "pr_validate_gate.py"),
            "--base-repo",
            str(base_c2_chk),
            "--base-sha",
            c3_sha,
            "--pr-repo",
            str(pr_bad_sparse),
            "--head-sha",
            pr_bad_sha,
            "--work-dir",
            str(tmp_path / "wf-gate-bad"),
            "--json",
        ],
        cwd=str(base_c2_chk),
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_gate_proc.returncode != 0
    bad_gate_payload = json.loads(bad_gate_proc.stdout)
    assert bad_gate_payload["ok"] is False
    assert any(d["code"] == "SAME_REVISION_CONTENT_MUTATED" for d in bad_gate_payload["diagnostics"])

    GATES_ARTIFACT = REPO_ROOT / "tests" / "artifacts" / "p4_github_gates_report.json"
    GATES_ARTIFACT.write_text(
        json.dumps(
            {
                "commits": {"c1": c1_sha, "c2": c2_sha, "c3": c3_sha, "featureNonMain": feat_sha},
                "staleRerunBlocked": {
                    "code": p_c1_stale["code"],
                    "stage": p_c1_stale["stage"],
                    "r1RemainsAbsent": not (live_pages_dir / "community" / "sources" / "fixture-novel-same-page" / "r1").exists(),
                },
                "mainAdvancedMidBuildBlocked": {
                    "code": p_c1_race["code"],
                    "stage": p_c1_race["stage"],
                },
                "midUploadMainAdvancedBlocked": {
                    "code": p_c2_upload_race["code"],
                    "stage": p_c2_upload_race["stage"],
                },
                "bindingTamperRejections": {k: v["code"] for k, v in tamper_results.items()},
                "nonMainWorkflowDispatchBlocked": {
                    "code": p_non_main["code"],
                    "stage": p_non_main["stage"],
                },
                "c2DeterministicRerunMatched": (
                    p_c2_rerun["binding"]["artifactTreeSha256"] == p_c2_first["binding"]["artifactTreeSha256"]
                ),
                "c3DeterministicRerunMatched": (
                    p_c3_rerun["binding"]["artifactTreeSha256"] == p_c3_first["binding"]["artifactTreeSha256"]
                ),
                "c2Binding": p_c2_first["binding"],
                "c3Binding": p_c3_first["binding"],
                "docsOnlyPrCheck": {
                    "exitCode": docs_gate_proc.returncode,
                    "mode": docs_gate_payload["mode"],
                    "changedPaths": docs_gate_payload["changedPaths"],
                },
                "communityR3PrCheck": {
                    "exitCode": r3_gate_proc.returncode,
                    "mode": r3_gate_payload["mode"],
                    "indexSha256": r3_gate_payload["indexSha256"],
                },
                "communityHostilePrCheck": {
                    "exitCode": bad_gate_proc.returncode,
                    "codes": [d["code"] for d in bad_gate_payload["diagnostics"]],
                },
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
