"""P4-02: Submission eligibility enforcement, unverified draft version preservation, and public-only package export."""

from __future__ import annotations

import base64
import io
import json
import zipfile
from pathlib import Path

import httpx
import pytest

from core.community import build_community_catalog, validate_community_directory
from local_engine.ai import MockProviderState, create_mock_provider_app
from local_engine.config import EngineConfig
from local_engine.db.models import PageSnapshot
from local_engine.main import create_app
from tests.helpers import FIXTURES_DIR, REPO_ROOT, find_free_port, run_uvicorn_server

SUBMISSION_SAMPLE_ARTIFACT = REPO_ROOT / "tests" / "artifacts" / "p4_submission_package_sample.json"


@pytest.mark.asyncio
async def test_p4_02_submission_eligibility_gates_and_public_only_package(tmp_path: Path) -> None:
    novel_dir = FIXTURES_DIR / "novel_site"
    same_page_dir = FIXTURES_DIR / "novel_site_same_page"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    same_page_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json").read_text(encoding="utf-8"))

    ai_secret = "sk-p4-submission-secret-leak-guard-999"
    mock_state = MockProviderState(
        expected_api_key=ai_secret,
        scenario="valid",
        valid_spec_payload=valid_spec,
    )
    mock_app = create_mock_provider_app(mock_state)
    mock_port = find_free_port()

    data_dir = tmp_path / "p4-02-data"
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=data_dir))
    base_url = f"http://127.0.0.1:{port}"

    with run_uvicorn_server(mock_app, host="127.0.0.1", port=mock_port), run_uvicorn_server(
        app, host="127.0.0.1", port=port
    ):
        async with httpx.AsyncClient(base_url=base_url) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base_url})
            headers = {"Origin": base_url, "Authorization": f"Bearer {sess.json()['token']}"}

            # Configure an AI provider & perform an AI preview call so AI history & credentials exist locally
            await client.post(
                "/api/v1/ai/providers",
                headers=headers,
                json={
                    "providerId": "mock-p4",
                    "name": "Mock P4 Provider",
                    "kind": "openai_compatible",
                    "endpoint": f"http://127.0.0.1:{mock_port}/v1",
                    "defaultModel": "mock-model-v1",
                    "apiKey": ai_secret,
                },
            )
            await client.put(
                "/api/v1/ai/bindings/rule_candidate",
                headers=headers,
                json={"providerId": "mock-p4", "model": "mock-model-v1"},
            )

            # Create project A with only 3 snapshots (missing content) & save unverified formal v1
            p_a = (
                await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={
                        "name": "投稿资格验证站",
                        "baseUrl": "https://fixture.example.test",
                        "initialSpec": valid_spec,
                    },
                )
            ).json()
            pid = p_a["project"]["projectId"]
            wid = p_a["project"]["websiteId"]
            sid = p_a["project"]["sourceId"]
            rev = p_a["project"]["revision"]

            for stage, url, fname in (
                ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
                ("detail", "https://fixture.example.test/book/1001.html", "detail.html"),
                ("toc", "https://fixture.example.test/book/1001/toc.html", "toc.html"),
            ):
                cap = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={
                        "stage": stage,
                        "mode": "manual",
                        "pageUrl": url,
                        "html": (novel_dir / fname).read_text(encoding="utf-8"),
                        "expectedRevision": rev,
                    },
                )
                assert cap.status_code == 200
                rev = cap.json()["projectRevision"]

            # Local unverified formal version saving MUST remain permitted!
            v1_resp = await client.post(
                f"/api/v1/sources/{sid}/versions",
                headers=headers,
                json={"expectedRevision": rev, "origin": "manual", "changeSummary": "未完成全段验证的本地版本"},
            )
            assert v1_resp.status_code == 201
            v1_id = v1_resp.json()["versionId"]
            rev = (await client.get(f"/api/v1/projects/{pid}", headers=headers)).json()["project"]["revision"]

            base_sub_payload = {
                "versionId": v1_id,
                "entryId": "p4-eligibility-novel",
                "revision": 1,
                "displayName": "投稿资格测试书源",
                "contributor": "tester-p4",
                "license": "MIT",
                "changeSummary": "验证发布资格门控与公开字段过滤",
                "originType": "controlled-fixture",
                "targets": [
                    {
                        "adapterId": "legado-3",
                        "targetVersion": "3.26101819",
                        "evidenceType": "controlled-fixture",
                    }
                ],
            }

            # Blocker 1: v1 missing content sample + missing chain test -> preview eligible=False & generate 422
            prev_missing = await client.post(
                f"/api/v1/sources/{sid}/submission-package/preview",
                headers=headers,
                json=base_sub_payload,
            )
            assert prev_missing.status_code == 200
            codes_missing = {d["code"] for d in prev_missing.json()["diagnostics"]}
            assert prev_missing.json()["eligible"] is False
            assert "SUBMISSION_MISSING_STAGE_SAMPLE" in codes_missing
            assert "SUBMISSION_MISSING_CHAIN_TEST" in codes_missing

            gen_blocked = await client.post(
                f"/api/v1/sources/{sid}/submission-package",
                headers=headers,
                json={**base_sub_payload, "userConfirmedPublicFields": True},
            )
            assert gen_blocked.status_code == 422

            # Capture 4th snapshot (content) and run a draft-only chain test, then save formal v2 WITHOUT testing v2
            cap_c = await client.post(
                f"/api/v1/websites/{wid}/capture",
                headers=headers,
                json={
                    "stage": "content",
                    "mode": "manual",
                    "pageUrl": "https://fixture.example.test/book/1001/ch-1.html",
                    "html": (novel_dir / "chapter1.html").read_text(encoding="utf-8"),
                    "expectedRevision": rev,
                },
            )
            assert cap_c.status_code == 200
            rev = cap_c.json()["projectRevision"]

            # Trigger an AI preview + call on search stage so AI history is recorded in SQLite
            ai_prev = (
                await client.post(
                    "/api/v1/rules/generate/preview-payload",
                    headers=headers,
                    json={"projectId": pid, "stage": "search", "task": "rule_candidate"},
                )
            ).json()
            await client.post(
                "/api/v1/rules/generate",
                headers=headers,
                json={
                    "projectId": pid,
                    "stage": "search",
                    "task": "rule_candidate",
                    "userConfirmedSend": True,
                    "previewToken": ai_prev["previewToken"],
                },
            )

            # Run chain test on draft (NOT bound to v2)
            draft_run = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": pid, "keyword": "星海"},
            )
            assert draft_run.status_code == 200 and draft_run.json()["ok"] is True

            v2_resp = await client.post(
                f"/api/v1/sources/{sid}/versions",
                headers=headers,
                json={"expectedRevision": rev, "origin": "manual", "changeSummary": "有四段快照但尚未按正式版本联测"},
            )
            assert v2_resp.status_code == 201
            v2_id = v2_resp.json()["versionId"]
            rev = (await client.get(f"/api/v1/projects/{pid}", headers=headers)).json()["project"]["revision"]

            # Blocker 2: Test run belongs to draft / other version -> SUBMISSION_TEST_RUN_WRONG_VERSION
            prev_wrong_ver = await client.post(
                f"/api/v1/sources/{sid}/submission-package/preview",
                headers=headers,
                json={**base_sub_payload, "versionId": v2_id},
            )
            assert prev_wrong_ver.json()["eligible"] is False
            assert any(d["code"] == "SUBMISSION_TEST_RUN_WRONG_VERSION" for d in prev_wrong_ver.json()["diagnostics"])

            # Blocker 3: Failed chain test bound to v2 (wrong expectedBookTitle assertion)
            fail_v2_run = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={
                    "projectId": pid,
                    "ruleSetId": v2_id,
                    "keyword": "星海",
                    "assertions": {"expectedBookTitle": "不存在的书名"},
                },
            )
            assert fail_v2_run.status_code == 200 and fail_v2_run.json()["ok"] is False
            prev_failed_run = await client.post(
                f"/api/v1/sources/{sid}/submission-package/preview",
                headers=headers,
                json={**base_sub_payload, "versionId": v2_id},
            )
            assert prev_failed_run.json()["eligible"] is False
            assert any(d["code"] == "SUBMISSION_CHAIN_TEST_FAILED" for d in prev_failed_run.json()["diagnostics"])

            # Blocker 4: Passing chain test on v2, but requesting incompatible adapter (code-novel-reader on separate-TOC spec)
            pass_v2_run = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={
                    "projectId": pid,
                    "ruleSetId": v2_id,
                    "keyword": "星海",
                    "assertions": {"expectedBookTitle": "星海漫游指南"},
                },
            )
            assert pass_v2_run.status_code == 200 and pass_v2_run.json()["ok"] is True

            prev_incompat = await client.post(
                f"/api/v1/sources/{sid}/submission-package/preview",
                headers=headers,
                json={
                    **base_sub_payload,
                    "versionId": v2_id,
                    "targets": [
                        {
                            "adapterId": "code-novel-reader",
                            "targetVersion": "0.7.4",
                            "evidenceType": "controlled-fixture",
                        }
                    ],
                },
            )
            assert prev_incompat.json()["eligible"] is False
            assert any(
                d["code"] == "ADAPTER_SEPARATE_TOC_UNSUPPORTED" and d["fieldPath"] == "detail.tocUrl"
                for d in prev_incompat.json()["diagnostics"]
            )

            # Blocker 5: Tampered snapshot file on disk -> SUBMISSION_SNAPSHOT_DIGEST_MISMATCH
            content_snap_id = v2_resp.json()["sampleRefs"]["content"]["snapshotId"]
            with app.state.session_factory() as db_sess:
                snap_row = db_sess.get(PageSnapshot, content_snap_id)
                assert snap_row is not None
                snap_path = (data_dir / "snapshots" / snap_row.rel_path).resolve()
            orig_bytes = snap_path.read_bytes()
            try:
                snap_path.write_bytes(b"<html>tampered</html>")
                prev_tamper = await client.post(
                    f"/api/v1/sources/{sid}/submission-package/preview",
                    headers=headers,
                    json={**base_sub_payload, "versionId": v2_id},
                )
                assert prev_tamper.json()["eligible"] is False
                assert any(
                    d["code"] == "SUBMISSION_SNAPSHOT_DIGEST_MISMATCH"
                    for d in prev_tamper.json()["diagnostics"]
                )
            finally:
                snap_path.write_bytes(orig_bytes)

            # Success path: create a same-page dual-format project, bind 4 snapshots, save formal v1, pass v1 chain test
            p_sp = (
                await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={
                        "name": "同页双格式投稿站",
                        "baseUrl": "https://fixture.example.test",
                        "initialSpec": same_page_spec,
                    },
                )
            ).json()
            sp_pid = p_sp["project"]["projectId"]
            sp_wid = p_sp["project"]["websiteId"]
            sp_sid = p_sp["project"]["sourceId"]
            sp_rev = p_sp["project"]["revision"]

            local_kw = "LOCAL_KEYWORD_SECRET_999"
            local_snippet = "规律的短脉冲"

            for stage, url, fname in (
                ("search", f"https://fixture.example.test/search?q={local_kw}", "search.html"),
                ("detail", "https://fixture.example.test/book/2001.html", "book_and_toc.html"),
                ("toc", "https://fixture.example.test/book/2001.html", "book_and_toc.html"),
                ("content", "https://fixture.example.test/book/2001/ch-1.html", "chapter1.html"),
            ):
                cap = await client.post(
                    f"/api/v1/websites/{sp_wid}/capture",
                    headers=headers,
                    json={
                        "stage": stage,
                        "mode": "manual",
                        "pageUrl": url,
                        "html": (same_page_dir / fname).read_text(encoding="utf-8"),
                        "expectedRevision": sp_rev,
                    },
                )
                assert cap.status_code == 200
                sp_rev = cap.json()["projectRevision"]

            sp_v1 = (
                await client.post(
                    f"/api/v1/sources/{sp_sid}/versions",
                    headers=headers,
                    json={"expectedRevision": sp_rev, "origin": "manual", "changeSummary": "双格式正式版 v1"},
                )
            ).json()
            sp_v1_id = sp_v1["versionId"]

            sp_run = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={
                    "projectId": sp_pid,
                    "ruleSetId": sp_v1_id,
                    "keyword": local_kw,
                    "assertions": {
                        "expectedBookTitle": "轨道回声",
                        "expectedContentSnippet": local_snippet,
                    },
                },
            )
            assert sp_run.status_code == 200 and sp_run.json()["ok"] is True

            dual_req = {
                "versionId": sp_v1_id,
                "entryId": "same-page-dual-demo",
                "revision": 1,
                "displayName": "同页双格式示例书源",
                "contributor": "workbench-user",
                "license": "MIT",
                "changeSummary": "支持 Legado 3 与 Code Novel Reader 的受控夹具规则",
                "originType": "controlled-fixture",
                "targets": [
                    {"adapterId": "legado-3", "targetVersion": "3.26101819", "evidenceType": "controlled-fixture"},
                    {
                        "adapterId": "code-novel-reader",
                        "targetVersion": "0.7.4",
                        "evidenceType": "controlled-fixture",
                    },
                ],
            }

            # Attempt download WITHOUT previewToken -> 422 SUBMISSION_PREVIEW_REQUIRED
            no_prev_token = await client.post(
                f"/api/v1/sources/{sp_sid}/submission-package",
                headers=headers,
                json={**dual_req, "userConfirmedPublicFields": True},
            )
            assert no_prev_token.status_code == 422
            assert no_prev_token.json()["error"]["code"] == "SUBMISSION_PREVIEW_REQUIRED"

            preview_ok = (
                await client.post(
                    f"/api/v1/sources/{sp_sid}/submission-package/preview",
                    headers=headers,
                    json=dual_req,
                )
            ).json()
            assert preview_ok["eligible"] is True
            assert preview_ok["previewToken"]
            assert preview_ok["manifestJson"] and preview_ok["sourceJson"]
            assert len(preview_ok["publicFields"]) >= 8
            assert len(preview_ok["excludedPrivateData"]) == 7
            prev_manifest = json.loads(preview_ok["manifestJson"])
            assert prev_manifest["testEvidence"]["allStagesPassed"] is True
            assert prev_manifest["testEvidence"]["assertionTypes"] == [
                "expectedBookTitle",
                "expectedContentSnippet",
            ]
            assert "keyword" not in prev_manifest["testEvidence"]
            assert "assertionsSummary" not in prev_manifest["testEvidence"]

            # Confirm preview text does NOT leak keyword, expectedContentSnippet, or expectedBookTitle
            preview_dump = json.dumps(preview_ok, ensure_ascii=False)
            for sensitive in (local_kw, local_snippet, "轨道回声", ai_secret):
                assert sensitive not in preview_dump

            # Unknown previewToken -> 409 SUBMISSION_PREVIEW_INVALID_OR_EXPIRED
            bad_tok_resp = await client.post(
                f"/api/v1/sources/{sp_sid}/submission-package",
                headers=headers,
                json={**dual_req, "userConfirmedPublicFields": True, "previewToken": "subprev_invalid_token"},
            )
            assert bad_tok_resp.status_code == 409
            assert bad_tok_resp.json()["error"]["code"] == "SUBMISSION_PREVIEW_INVALID_OR_EXPIRED"

            # Expired previewToken -> 409 SUBMISSION_PREVIEW_EXPIRED
            exp_prev = (
                await client.post(
                    f"/api/v1/sources/{sp_sid}/submission-package/preview",
                    headers=headers,
                    json=dual_req,
                )
            ).json()
            app.state.workbench_service._submission_previews[exp_prev["previewToken"]]["expiresAt"] = 0.0
            exp_resp = await client.post(
                f"/api/v1/sources/{sp_sid}/submission-package",
                headers=headers,
                json={
                    **dual_req,
                    "userConfirmedPublicFields": True,
                    "previewToken": exp_prev["previewToken"],
                    "expectedPreviewDigest": exp_prev["previewDigest"],
                },
            )
            assert exp_resp.status_code == 409
            assert exp_resp.json()["error"]["code"] in (
                "SUBMISSION_PREVIEW_EXPIRED",
                "SUBMISSION_PREVIEW_INVALID_OR_EXPIRED",
            )

            # Modified public field after preview -> 409 SUBMISSION_PREVIEW_STALE
            modified_after_preview = await client.post(
                f"/api/v1/sources/{sp_sid}/submission-package",
                headers=headers,
                json={
                    **dual_req,
                    "changeSummary": "预览后擅自篡改的变更摘要",
                    "userConfirmedPublicFields": True,
                    "previewToken": preview_ok["previewToken"],
                    "expectedPreviewDigest": preview_ok["previewDigest"],
                },
            )
            assert modified_after_preview.status_code == 409
            assert modified_after_preview.json()["error"]["code"] == "SUBMISSION_PREVIEW_STALE"

            # Without userConfirmedPublicFields -> 422 SUBMISSION_CONFIRMATION_REQUIRED
            no_confirm = await client.post(
                f"/api/v1/sources/{sp_sid}/submission-package",
                headers=headers,
                json={
                    **dual_req,
                    "userConfirmedPublicFields": False,
                    "previewToken": preview_ok["previewToken"],
                    "expectedPreviewDigest": preview_ok["previewDigest"],
                },
            )
            assert no_confirm.status_code == 422
            assert no_confirm.json()["error"]["code"] == "SUBMISSION_CONFIRMATION_REQUIRED"

            # Confirmed generation succeeds
            gen_ok = await client.post(
                f"/api/v1/sources/{sp_sid}/submission-package",
                headers=headers,
                json={
                    **dual_req,
                    "userConfirmedPublicFields": True,
                    "previewToken": preview_ok["previewToken"],
                    "expectedPreviewDigest": preview_ok["previewDigest"],
                },
            )
            assert gen_ok.status_code == 200, gen_ok.text
            pkg = gen_ok.json()
            assert pkg["manifestJson"] == preview_ok["manifestJson"]
            assert pkg["sourceJson"] == preview_ok["sourceJson"]

            # Single-use previewToken cannot be replayed after successful generation
            replay_tok = await client.post(
                f"/api/v1/sources/{sp_sid}/submission-package",
                headers=headers,
                json={
                    **dual_req,
                    "userConfirmedPublicFields": True,
                    "previewToken": preview_ok["previewToken"],
                    "expectedPreviewDigest": preview_ok["previewDigest"],
                },
            )
            assert replay_tok.status_code == 409
            assert replay_tok.json()["error"]["code"] == "SUBMISSION_PREVIEW_INVALID_OR_EXPIRED"

            # Verify zero private data leaks (including keyword & expectedContentSnippet) in manifest, source, or ZIP
            combined_text = pkg["manifestJson"] + pkg["sourceJson"]
            for forbidden in (
                ai_secret,
                local_kw,
                local_snippet,
                "轨道回声",
                "主航道校准",
                "静止轨道",
                str(data_dir),
                "snapshots/",
                "profiles/",
                "<html",
                "Cookie:",
            ):
                assert forbidden not in combined_text

            # Extract deterministic ZIP, validate offline, build static catalog, and verify zero leaks in static outputs
            extract_dir = tmp_path / "extracted-pkg"
            with zipfile.ZipFile(io.BytesIO(base64.b64decode(pkg["archiveBase64"])), "r") as zf:
                names = sorted(zf.namelist())
                assert names == [
                    "community/submissions/same-page-dual-demo/r1/manifest.json",
                    "community/submissions/same-page-dual-demo/r1/source.json",
                ]
                zf.extractall(extract_dir)

            val_report = validate_community_directory(extract_dir / "community", allow_empty_baseline=True)
            assert val_report.ok, f"Generated ZIP failed offline validator: {val_report.diagnostics}"

            built_static_dir = tmp_path / "built-from-zip"
            build_res = build_community_catalog(
                extract_dir / "community",
                output_dir=built_static_dir,
                allow_empty_baseline=True,
            )
            assert build_res.entryCount == 1
            static_texts = "\n".join(
                p.read_text(encoding="utf-8")
                for p in built_static_dir.rglob("*.json")
            )
            for forbidden in (local_kw, local_snippet, "轨道回声", ai_secret):
                assert forbidden not in static_texts

            SUBMISSION_SAMPLE_ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
            SUBMISSION_SAMPLE_ARTIFACT.write_text(
                json.dumps(
                    {
                        "entryId": pkg["entryId"],
                        "revision": pkg["revision"],
                        "targetDirectory": pkg["targetDirectory"],
                        "archiveFilename": pkg["archiveFilename"],
                        "archiveSha256": pkg["archiveSha256"],
                        "manifest": json.loads(pkg["manifestJson"]),
                        "source": json.loads(pkg["sourceJson"]),
                        "excludedPrivateData": pkg["excludedPrivateData"],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
