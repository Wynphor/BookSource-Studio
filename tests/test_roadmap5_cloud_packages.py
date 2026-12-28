"""Cloud project package workbench acceptance using offline fixtures and the real Worker."""

from __future__ import annotations

import json
import os
import uuid

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright

from helpers import REPO_ROOT, WEB_DIST_DIR, find_free_port, run_uvicorn_server
from local_engine.config import EngineConfig
from local_engine.main import create_app
from test_roadmap5_cloud_chain_jobs import _authorize, _login, _ok
from test_roadmap5_project_backup import _authenticate, _project_with_versions

UPLOAD = "/api/v1/import/uploads"
PREVIEW = "/api/v1/import/package/preview"
CONFIRM = "/api/v1/import/package/confirm"
ASSERTIONS = {
    "expectedBookTitle": "星海远航",
    "expectedContinuationSnippet": "ALPHA-CONTINUE-99",
    "forbiddenNextChapterSnippet": "BETA-CHAPTER2-FORBIDDEN",
    "expectedMinContentPages": 2,
}


def test_cloud_package_workbench_round_trip(tmp_path, monkeypatch):
    if not os.environ.get("BSS_CLOUD_TEST_DATABASE_URL"):
        pytest.skip("Requires a marked ephemeral PostgreSQL database for package and Worker acceptance.")
    monkeypatch.syspath_prepend(str(REPO_ROOT / "apps/cloud-api"))
    from cloud_api.config import CloudConfig
    from cloud_api.db.safety import verify_test_env_or_raise
    from cloud_api.main import create_cloud_app
    from cloud_api.worker import CloudWorker

    database_url = verify_test_env_or_raise()
    assert (WEB_DIST_DIR / "index.html").is_file(), "Build Vue before cloud package Playwright tests."
    local_port, cloud_port = find_free_port(), find_free_port()
    origin, cloud_origin = (f"http://127.0.0.1:{port}" for port in (local_port, cloud_port))
    local_app = create_app(EngineConfig(
        port=local_port, data_dir=tmp_path / "local", web_dist_dir=WEB_DIST_DIR, credential_backend="session_memory",
    ))
    cloud_app = create_cloud_app(CloudConfig(
        database_url=database_url, storage_dir=tmp_path / "cloud", allowed_origins=[origin],
    ))
    contract = REPO_ROOT / "packages/api-contracts/cloud-openapi.json"
    assert cloud_app.openapi() == json.loads(contract.read_text(encoding="utf-8"))

    with (
        run_uvicorn_server(local_app, port=local_port),
        run_uvicorn_server(cloud_app, port=cloud_port),
        httpx.Client(base_url=origin) as local,
        httpx.Client(base_url=cloud_origin) as cloud,
        sync_playwright() as playwright,
    ):
        _authenticate(local, origin)
        original = _project_with_versions(local)
        original_id = original["project"]["projectId"]
        original_path = f"/api/v1/projects/{original_id}"
        source_backup_path = f"{original_path}/backup"
        options = _ok(local.get(f"{source_backup_path}/samples"))
        backup = _ok(local.post(source_backup_path, json={"snapshotIds": [row["snapshotId"] for row in options]}))["backup"]
        bare_no_samples = _ok(local.post(source_backup_path, json={}))["backup"]["projectPackage"]
        assert backup["entryBookUrl"] and len(backup["draftBindings"]["contentPageSnapshotRefs"]) == 1
        wrapped_file, bare_file = tmp_path / "local-backup.json", tmp_path / "no-samples.json"
        wrapped_file.write_text(json.dumps(backup, ensure_ascii=False), encoding="utf-8")
        bare_file.write_text(json.dumps(bare_no_samples, ensure_ascii=False), encoding="utf-8")

        suffix = uuid.uuid4().hex[:10]
        alice = f"package_alice_{suffix}"
        owner = _authorize(cloud, alice)
        stranger = _authorize(cloud, f"package_bob_{suffix}")
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(accept_downloads=True)
        page.goto(f"{origin}/#/cloud")
        _login(page, alice, cloud_origin)

        import_panel = page.get_by_test_id("cloud-package-import")
        import_panel.get_by_text("导入云端项目包", exact=True).click()
        file_input = page.get_by_test_id("cloud-package-file")
        preview_button = page.get_by_test_id("cloud-package-preview")
        confirm_button = page.get_by_test_id("cloud-package-confirm")
        preflight = page.get_by_test_id("cloud-package-file-scope")
        import_preview = page.get_by_test_id("cloud-package-import-preview")
        upload_requests = []
        page.on("request", lambda request: upload_requests.append(request) if request.url.endswith(UPLOAD) else None)

        file_input.set_input_files(bare_file)
        expect(preflight).to_contain_text("ProjectPackageV1")
        expect(preflight).to_contain_text("0 份样本")
        assert not upload_requests
        with page.expect_response(lambda response: response.url.endswith(PREVIEW)) as no_sample_preview:
            preview_button.click()
        no_sample_preview = no_sample_preview.value.json()
        assert no_sample_preview["scope"]["sampleFilesCount"] == 0
        assert no_sample_preview["versionReplayScopes"] == {"1": "NO_SAMPLES", "2": "NO_SAMPLES"}
        expect(import_preview).to_contain_text("包内没有样本，无法离线回放")
        expect(import_preview).to_contain_text("已知缺失续页 1 份")

        file_input.set_input_files(wrapped_file)
        expect(preflight).to_contain_text("LocalProjectBackupV1")
        expect(preflight).to_contain_text("5 份样本")
        expect(page.get_by_test_id("cloud-package-local-only")).to_contain_text("entryBookUrl")
        expect(page.get_by_test_id("cloud-package-local-only")).to_contain_text("draftBindings")
        expect(confirm_button).to_have_count(0)
        assert len(upload_requests) == 1
        with page.expect_response(lambda response: response.url.endswith(PREVIEW)) as full_preview:
            preview_button.click()
        preview_response = full_preview.value
        assert preview_response.ok
        previewed_source = preview_response.request.post_data_json
        preview_body = preview_response.json()
        assert previewed_source["uploadId"] and previewed_source["importKey"]
        assert upload_requests[-1].post_data_json == {"package": backup["projectPackage"]}
        assert preview_body["scope"]["ruleVersionCount"] == 2 and preview_body["scope"]["sampleFilesCount"] == 5
        assert preview_body["versionReplayScopes"] == {"1": "FULL_CHAPTER_REPLAYABLE", "2": "FULL_CHAPTER_REPLAYABLE"}
        expect(import_preview).to_contain_text("整章可回放")
        expect(import_preview).to_contain_text("正文续页 1 份 · 已知缺失续页 0 份")

        confirmation = {**previewed_source, "previewToken": preview_body["previewToken"]}
        replacement = {**backup["projectPackage"], "projectName": "替换过的内容"}
        replaced = _ok(cloud.post(UPLOAD, headers=owner, json={"package": replacement}), 201)
        response = cloud.post(CONFIRM, headers=owner, json={**confirmation, "uploadId": replaced["uploadId"]})
        assert _ok(response, 409)["error"]["code"] == "PREVIEW_MISMATCH"
        response = cloud.post(CONFIRM, headers=stranger, json=confirmation)
        assert _ok(response, 403)["error"]["code"] == "FORBIDDEN"
        response = cloud.post(CONFIRM, headers=stranger, json={
            "package": backup["projectPackage"], "importKey": confirmation["importKey"],
            "previewToken": confirmation["previewToken"],
        })
        assert _ok(response, 403)["error"]["code"] == "PREVIEW_OWNER_MISMATCH"
        for headers in (owner, stranger):
            assert _ok(cloud.get("/api/v1/projects", headers=headers)) == []
        assert _ok(local.get(original_path)) == original

        created = []

        def lose_confirm_response(route):
            response = route.fetch()
            assert response.status == 201
            created.append(response.json())
            route.abort()

        page.route(f"**{CONFIRM}", lose_confirm_response, times=1)
        confirm_button.click()
        expect(page.get_by_test_id("cloud-package-import-error")).to_be_visible()
        cloud_project = created[0]["project"]
        cloud_id = cloud_project["project"]["projectId"]
        assert cloud_id != original_id
        assert created[0]["importedSnapshotCount"] == 5
        with page.expect_response(lambda response: response.url.endswith(CONFIRM) and response.status == 409) as duplicate:
            confirm_button.click()
        assert duplicate.value.request.post_data_json == confirmation
        expect(page.get_by_test_id("cloud-package-import-result")).to_contain_text("此包已导入")
        assert [row["projectId"] for row in _ok(cloud.get("/api/v1/projects", headers=owner))] == [cloud_id]
        page.get_by_test_id("cloud-package-open-imported").click()
        expect(page.get_by_test_id("cloud-project-summary")).to_contain_text(original["project"]["name"])

        # Existing imports without an explicit key share the same content-based fingerprint.
        repeat = _ok(cloud.post(PREVIEW, headers=owner, json={"package": backup["projectPackage"]}))
        assert repeat["alreadyImported"] and repeat["existingProjectId"] == cloud_id
        version = next(row for row in cloud_project["versions"] if row["version"] == 1)
        job = _ok(cloud.post("/api/v1/tests/jobs", headers=owner, json={
            "sourceId": cloud_project["project"]["sourceId"], "ruleSetId": version["ruleSetId"],
            "keyword": "星海", "assertions": ASSERTIONS, "idempotencyKey": f"package-{suffix}",
        }), 202)
        worker = CloudWorker(session_factory=cloud_app.state.session_factory, storage=cloud_app.state.storage)
        assert worker.run_once() == "SUCCEEDED"
        ready = _ok(cloud.get(f"/api/v1/jobs/{job['jobId']}", headers=owner))
        report = _ok(cloud.get(f"/api/v1/tests/runs/{ready['result']['testRunId']}", headers=owner))
        assert report["ok"] and report["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
        assert report["stages"]["content"]["pagination"]["pagesMerged"] == 2

        # A snapshot with no formal rule binding remains selectable, but is excluded unless chosen.
        website_id = cloud_project["project"]["websiteId"]
        extra = _ok(cloud.post(f"/api/v1/websites/{website_id}/snapshots", headers=owner, json={
            "stage": "detail", "pageUrl": "https://fixture.example.test/unused.html", "html": "<p>Unused</p>",
        }), 201)
        package_path = f"/api/v1/projects/{cloud_id}/package"
        response = cloud.get(f"{package_path}/samples", headers=stranger)
        assert _ok(response, 403)["error"]["code"] == "FORBIDDEN"
        export_panel = page.get_by_test_id("cloud-package-export")
        export_panel.get_by_text("导出云端项目包", exact=True).click()
        prepare = page.get_by_test_id("cloud-package-prepare")
        scope = page.get_by_test_id("cloud-package-export-preview")
        with page.expect_response(lambda response: response.url.endswith(f"{package_path}/export")) as no_sample_export:
            prepare.click()
        assert no_sample_export.value.request.post_data_json == {"includeSamples": False, "snapshotIds": []}
        assert no_sample_export.value.json()["samples"] == []
        expect(scope).to_contain_text("缺少回放样本")

        export_panel.get_by_text("选择样本及续页（可选）", exact=True).click()
        expect(export_panel.get_by_text("v1 正文续页 2", exact=False)).to_be_visible()
        choices = page.get_by_test_id("cloud-package-sample-choice")
        expect(choices).to_have_count(6)
        for checkbox in choices.all():
            if checkbox.get_attribute("value") != extra["snapshotId"]:
                checkbox.check()
        expect(page.get_by_test_id("cloud-package-download")).to_have_count(0)
        prepare.click()
        expect(scope).to_contain_text("5 份样本")
        expect(scope).to_contain_text("整章可回放")
        saved = tmp_path / "downloaded-cloud-package.json"
        with page.expect_download() as download:
            page.get_by_test_id("cloud-package-download").click()
        download.value.save_as(saved)
        downloaded = json.loads(saved.read_text(encoding="utf-8"))
        assert downloaded["packageVersion"] == 1 and "backupVersion" not in downloaded
        sample_ids = {sample["sourceSnapshotId"] for sample in downloaded["samples"]}
        assert len(sample_ids) == 5 and extra["snapshotId"] not in sample_ids
        for row in downloaded["versions"]:
            assert {*row["stageSnapshotRefs"].values(), *row["contentPageSnapshotRefs"]} == sample_ids

        page.goto(f"{origin}/#/workbench?view=all&projectId={original_id}")
        page.get_by_text("从文件恢复为新项目", exact=True).click()
        page.get_by_test_id("project-restore-file").set_input_files(saved)
        page.get_by_test_id("preview-restore-btn").click()
        expect(page.get_by_test_id("project-restore-preview")).to_contain_text("已验证整章可回放")
        page.get_by_test_id("confirm-restore-btn").click()
        expect(page.get_by_test_id("project-restore-success")).to_be_visible()
        restored_id, = {row["projectId"] for row in _ok(local.get("/api/v1/projects"))} - {original_id}
        assert restored_id not in (original_id, cloud_id)
        restored = _ok(local.get(f"/api/v1/projects/{restored_id}"))
        restored_v1 = next(row for row in restored["versions"] if row["version"] == 1)
        original_v1 = next(row for row in original["versions"] if row["version"] == 1)
        assert restored_v1["spec"] == {**original_v1["spec"], "id": restored["project"]["sourceId"]}
        assert restored_v1["versionId"] not in (original_v1["versionId"], version["ruleSetId"])
        local_report = _ok(local.post("/api/v1/tests/runs", json={
            "projectId": restored_id, "ruleSetId": restored_v1["versionId"], "keyword": "星海", "assertions": ASSERTIONS,
        }))
        assert local_report["ok"] and local_report["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
        assert local_report["stages"]["content"]["pagination"]["pagesMerged"] == 2
        assert _ok(local.get(original_path)) == original
        browser.close()
