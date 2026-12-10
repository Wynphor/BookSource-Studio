"""Acceptance for manual cloud package synchronization and conflict handling."""

from __future__ import annotations

import copy
import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

from core.source_spec import canonical_spec_sha256
from helpers import FIXTURES_DIR, REPO_ROOT, WEB_DIST_DIR, find_free_port, run_static_server, run_uvicorn_server
from local_engine.config import EngineConfig
from local_engine.main import create_app
from test_roadmap5_cloud_chain_jobs import _authorize, _login, _ok
from test_roadmap5_cloud_packages import ASSERTIONS, CONFIRM, PREVIEW, UPLOAD
from test_roadmap5_project_backup import SITE, _authenticate, _project_with_versions


def _local_packages(local):
    project = _project_with_versions(local)["project"]
    path = f"/api/v1/projects/{project['projectId']}"

    def backup(*, include_samples=True):
        choices = _ok(local.get(f"{path}/backup/samples"))
        ids = [row["snapshotId"] for row in choices] if include_samples else []
        return _ok(local.post(f"{path}/backup", json={"snapshotIds": ids}))["backup"]

    initial = backup()
    initial_without_samples = backup(include_samples=False)
    revision = project["revision"]
    root = FIXTURES_DIR / "novel_site_paginated"
    detail_html = (root / "detail.html").read_text(encoding="utf-8") + "<!-- new capture for v3 -->"
    capture = _ok(local.post(f"/api/v1/websites/{project['websiteId']}/capture", json={
        "stage": "detail", "mode": "manual", "pageUrl": f"{SITE}/book/1001.html",
        "html": detail_html, "expectedRevision": revision,
    }))
    detail = _ok(local.get(path))
    updated = _ok(local.patch(path, json={
        "expectedRevision": capture["projectRevision"],
        "draftSpec": {**detail["draftSpec"], "name": "本地第三版草稿"},
    }))
    _ok(local.post(f"/api/v1/sources/{project['sourceId']}/versions", json={
        "expectedRevision": updated["project"]["revision"], "changeSummary": "本地追加第三版",
    }), 201)
    return initial["projectPackage"], initial_without_samples["projectPackage"], backup()


def _upload(api, headers, package):
    return _ok(api.post(UPLOAD, headers=headers, json={"package": package}), 201)["uploadId"]


def _import(api, headers, package, key=None):
    request = {"uploadId": _upload(api, headers, package), "importKey": key}
    preview = _ok(api.post(PREVIEW, headers=headers, json=request))
    return _ok(api.post(CONFIRM, headers=headers, json={**request, "previewToken": preview["previewToken"]}), 201)["project"]


def _sync_preview(api, headers, path, package):
    upload_id = _upload(api, headers, package)
    result = _ok(api.post(f"{path}/package/sync/preview", headers=headers, json={"uploadId": upload_id}))
    return result, {"uploadId": upload_id, "previewToken": result["previewToken"], "targetStateSha256": result["targetStateSha256"]}


@pytest.fixture
def studio(tmp_path, monkeypatch):
    if not os.environ.get("BSS_CLOUD_TEST_DATABASE_URL"):
        pytest.skip("Requires a marked ephemeral PostgreSQL database for package synchronization.")
    monkeypatch.syspath_prepend(str(REPO_ROOT / "apps/cloud-api"))
    from cloud_api.config import CloudConfig
    from cloud_api.db.safety import verify_test_env_or_raise
    from cloud_api.main import create_cloud_app

    local = create_app(EngineConfig(data_dir=tmp_path / "local", credential_backend="session_memory"))
    with TestClient(local, base_url="http://127.0.0.1:18420") as client:
        _authenticate(client, "http://127.0.0.1:18420")
        packages = _local_packages(client)

    database_url = verify_test_env_or_raise()
    assert (WEB_DIST_DIR / "index.html").is_file(), "Build Vue before running the cloud package workbench."
    with run_static_server(WEB_DIST_DIR) as web_origin:
        port = find_free_port()
        cloud_origin = f"http://127.0.0.1:{port}"
        app = create_cloud_app(CloudConfig(
            database_url=database_url, storage_dir=tmp_path / "storage", allowed_origins=[web_origin],
        ))
        contract = REPO_ROOT / "packages/api-contracts/cloud-openapi.json"
        assert app.openapi() == json.loads(contract.read_text(encoding="utf-8"))
        with run_uvicorn_server(app, port=port), httpx.Client(base_url=cloud_origin) as api:
            suffix = uuid.uuid4().hex[:10]
            username = f"sync_{suffix}"
            owner = _authorize(api, username)
            initial = _import(api, owner, packages[0])
            project_path = f"/api/v1/projects/{initial['project']['projectId']}"
            yield app, web_origin, cloud_origin, api, username, owner, initial, project_path, packages


def test_cloud_package_sync_appends_atomically_and_preserves_replay(studio):
    app, _, _, api, _, owner, original, path, (initial, without_samples, updated) = studio
    from cloud_api.worker import CloudWorker

    project_id = original["project"]["projectId"]
    owner_id = original["project"]["ownerId"]
    source_id = original["project"]["sourceId"]
    old_v1 = next(version for version in original["versions"] if version["version"] == 1)
    worker = CloudWorker(session_factory=app.state.session_factory, storage=app.state.storage)

    def replay(version_id, key):
        job = _ok(api.post("/api/v1/tests/jobs", headers=owner, json={
            "sourceId": source_id, "ruleSetId": version_id, "keyword": "星海", "assertions": ASSERTIONS,
            "idempotencyKey": key,
        }), 202)
        assert worker.run_once() == "SUCCEEDED"
        done = _ok(api.get(f"/api/v1/jobs/{job['jobId']}", headers=owner))
        return _ok(api.get(f"/api/v1/tests/runs/{done['result']['testRunId']}", headers=owner))

    saved_report = replay(old_v1["ruleSetId"], "history-before-sync")
    assert saved_report["ok"] and saved_report["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
    before = _ok(api.get(path, headers=owner))
    decorated = copy.deepcopy(without_samples)
    decorated["exportedAt"] = "2030-01-01T00:00:00Z"
    decorated["exportDiagnostics"].append("诊断文字有变化")
    preview, _ = _sync_preview(api, owner, path, decorated)
    assert preview["status"] == "UNCHANGED" and not preview["previewToken"]
    assert preview["packageChanges"]["sampleChanges"] == []

    partial = copy.deepcopy(initial)
    keep_ids = {row["sourceSnapshotId"] for row in partial["samples"] if row["stage"] == "search"}
    partial["samples"] = [row for row in partial["samples"] if row["sourceSnapshotId"] in keep_ids]
    for version in partial["versions"]:
        version["stageSnapshotRefs"] = {"search": version["stageSnapshotRefs"]["search"]}
        version["omittedStageBindings"] = ["detail", "toc", "content"]
        version["omittedContentPageCount"] = len(version["contentPageSnapshotRefs"])
        version["contentPageSnapshotRefs"] = []
    preview, _ = _sync_preview(api, owner, path, partial)
    assert preview["status"] == "UNCHANGED" and preview["packageChanges"]["sampleChanges"] == []

    changed_binding = copy.deepcopy(initial)
    v3_local = next(row for row in updated["projectPackage"]["versions"] if row["version"] == 3)
    new_id = v3_local["stageSnapshotRefs"]["detail"]
    new_sample = next(row for row in updated["projectPackage"]["samples"] if row["sourceSnapshotId"] == new_id)
    changed_binding["samples"].append(new_sample)
    changed_binding["versions"][0]["stageSnapshotRefs"]["detail"] = new_id
    preview, _ = _sync_preview(api, owner, path, changed_binding)
    assert preview["conflicts"] == [{"code": "VERSION_SAMPLE_CONFLICT", "versions": [1]}]
    assert not preview["previewToken"]

    preview, confirm = _sync_preview(api, owner, path, updated["projectPackage"])
    assert preview["status"] == "PACKAGE_CHANGED" and preview["baselineStatus"] == "MATCHED"
    assert preview["packageChanges"]["addedVersions"] == [3]
    assert preview["packageChanges"]["sampleChanges"] == [{
        "version": 3, "stages": ["content", "detail", "search", "toc"], "continuationPages": True,
    }]
    assert confirm["previewToken"] and not preview["conflicts"]
    _, reuploaded = _sync_preview(api, owner, path, updated["projectPackage"])
    assert reuploaded["uploadId"] != confirm["uploadId"]

    root = app.state.storage.root_dir / "owners" / owner_id / "projects" / project_id / "snapshots"
    original_files = {path.name: path.read_bytes() for path in root.iterdir()}
    importer = app.state.cloud_service.importer

    def fail_before_commit():
        assert len(list(root.iterdir())) == len(original_files) + 1
        raise RuntimeError("simulated sync failure")

    with pytest.raises(RuntimeError, match="simulated sync failure"):
        importer.confirm_package_sync(
            owner_id, project_id, upload_id=confirm["uploadId"], preview_token=confirm["previewToken"],
            target_state_sha256=confirm["targetStateSha256"], _fail_before_commit_hook=fail_before_commit,
        )
    assert {path.name: path.read_bytes() for path in root.iterdir()} == original_files
    assert _ok(api.get(path, headers=owner)) == before

    def confirm_in_worker(_):
        return importer.confirm_package_sync(
            owner_id, project_id, upload_id=confirm["uploadId"], preview_token=confirm["previewToken"],
            target_state_sha256=confirm["targetStateSha256"],
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(confirm_in_worker, range(2)))
    assert sorted(result.alreadyApplied for result in results) == [False, True]
    assert {result.appendedVersionCount for result in results} == {1}
    assert {result.addedSnapshotCount for result in results} == {1}
    assert {result.revision for result in results} == {original["project"]["revision"] + 1}
    repeat = _ok(api.post(f"{path}/package/sync/confirm", headers=owner, json=confirm))
    assert repeat["alreadyApplied"] and repeat["revision"] == results[0].revision
    second_upload = _ok(api.post(f"{path}/package/sync/confirm", headers=owner, json=reuploaded))
    assert second_upload == repeat
    new = _ok(api.get(path, headers=owner))
    assert new["project"]["currentVersionNumber"] == 3
    assert new["draftSpec"]["name"] == "本地第三版草稿"
    assert new["versions"][1:] == original["versions"]
    assert new["versions"][0]["parentVersionId"] == original["versions"][0]["ruleSetId"]
    assert new["versions"][0]["sampleRefs"]["detail"]["snapshotId"] != old_v1["sampleRefs"]["detail"]["snapshotId"]
    assert len(list(root.iterdir())) == len(original_files) + 1
    assert _ok(api.get(f"/api/v1/tests/runs/{saved_report['testRunId']}", headers=owner)) == saved_report
    for version, key in ((old_v1, "old-after-sync"), (new["versions"][0], "new-after-sync")):
        report = replay(version["ruleSetId"], key)
        assert report["ok"] and report["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
        assert report["stages"]["content"]["pagination"]["pagesMerged"] == 2
    stable, _ = _sync_preview(api, owner, path, updated["projectPackage"])
    assert stable["status"] == "UNCHANGED" and not stable["previewToken"]


def test_cloud_package_sync_conflicts_and_browser_fork(studio, tmp_path):
    app, web, cloud, api, username, owner, original, path, (initial, _, updated) = studio
    from cloud_api.db.models import CloudProject

    stranger = _authorize(api, username + "_b")
    changed_rule = copy.deepcopy(initial)
    changed_rule["versions"][0]["spec"]["name"] = "同版异内容"
    changed_rule["versions"][0]["specSha256"] = canonical_spec_sha256(changed_rule["versions"][0]["spec"])
    collision, _ = _sync_preview(api, owner, path, changed_rule)
    assert collision["status"] == "PACKAGE_CHANGED"
    assert collision["conflicts"] == [{"code": "VERSION_CONTENT_CONFLICT", "versions": [1]}]
    assert not collision["previewToken"]

    _, confirm = _sync_preview(api, owner, path, updated["projectPackage"])
    assert confirm["previewToken"]
    for suffix, body in (("preview", {"uploadId": confirm["uploadId"]}), ("confirm", confirm)):
        response = api.post(f"{path}/package/sync/{suffix}", headers=stranger, json=body)
        assert _ok(response, 403)["error"]["code"] == "FORBIDDEN"
    stolen_upload = _upload(api, stranger, initial)
    response = api.post(f"{path}/package/sync/preview", headers=owner, json={"uploadId": stolen_upload})
    assert _ok(response, 403)["error"]["code"] == "FORBIDDEN"
    swapped = {**confirm, "uploadId": _upload(api, owner, changed_rule)}
    response = api.post(f"{path}/package/sync/confirm", headers=owner, json=swapped)
    assert _ok(response, 409)["error"]["code"] == "PREVIEW_MISMATCH"
    legacy = _import(api, owner, initial, "old-import-without-baseline")
    legacy_id = legacy["project"]["projectId"]
    legacy_path = f"/api/v1/projects/{legacy_id}"
    with app.state.session_factory() as session:
        session.get(CloudProject, legacy_id).package_sync_baseline_json = None
        session.commit()
    response = api.post(f"{legacy_path}/package/sync/confirm", headers=owner, json=confirm)
    assert _ok(response, 409)["error"]["code"] == "PREVIEW_MISMATCH"
    untracked, _ = _sync_preview(api, owner, legacy_path, updated["projectPackage"])
    assert untracked["status"] == "NO_BASELINE" and untracked["baselineStatus"] == "MISSING"
    assert untracked["packageChanges"]["addedVersions"] == [3] and not untracked["previewToken"]
    other_source = {**updated["projectPackage"], "sourceProjectId": "unrelated-project"}
    unknown, _ = _sync_preview(api, owner, path, other_source)
    assert unknown["status"] == "NO_BASELINE" and unknown["baselineStatus"] == "DIFFERENT_SOURCE"
    assert not unknown["previewToken"]

    # A cloud version publication changes the target even though project metadata is untouched.
    old_v2 = original["versions"][0]
    cloud_v3_spec = {**old_v2["spec"], "name": "云端独立第三版"}
    _ok(api.post(f"/api/v1/sources/{original['project']['sourceId']}/versions", headers=owner, json={
        "spec": cloud_v3_spec,
        "stageSnapshotIds": {stage: snap["snapshotId"] for stage, snap in old_v2["sampleRefs"].items()},
    }), 201)
    response = api.post(f"{path}/package/sync/confirm", headers=owner, json=confirm)
    assert _ok(response, 409)["error"]["code"] == "SYNC_TARGET_CHANGED"
    cloud_state = _ok(api.get(path, headers=owner))
    assert cloud_state["project"]["revision"] == original["project"]["revision"] + 1
    assert cloud_state["versions"][0]["spec"]["name"] == "云端独立第三版"
    only_cloud, _ = _sync_preview(api, owner, path, initial)
    assert only_cloud["status"] == "CLOUD_CHANGED" and not only_cloud["previewToken"]

    filepath = tmp_path / "diverged-local-backup.json"
    filepath.write_text(json.dumps(updated, ensure_ascii=False), encoding="utf-8")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page()
        project_id = original["project"]["projectId"]
        page.goto(f"{web}/#/cloud")
        _login(page, username, cloud)
        page.get_by_test_id(f"cloud-project-{project_id}").click()
        panel = page.get_by_test_id("cloud-package-sync")
        panel.get_by_text("从项目包更新此项目", exact=True).click()
        panel.get_by_test_id("cloud-package-file").set_input_files(filepath)
        expect(panel.get_by_test_id("cloud-package-file-scope")).to_contain_text("LocalProjectBackupV1")
        panel.get_by_test_id("cloud-package-preview").click()
        preview = panel.get_by_test_id("cloud-package-sync-preview")
        expect(preview).to_contain_text("项目包与云端均有变化")
        expect(preview).to_contain_text("项目包相对基线")
        expect(preview).to_contain_text("云端相对基线")
        expect(preview).to_contain_text("v3 样本引用变化")
        expect(panel.get_by_test_id("cloud-package-sync-conflicts")).to_contain_text("同一版本号的正式规则或版本关系不同（v3）")
        expect(panel.get_by_test_id("cloud-package-sync-confirm")).to_have_count(0)
        panel.get_by_test_id("cloud-package-keep-cloud").click()
        expect(panel.get_by_test_id("cloud-package-sync-result")).to_contain_text("已保留当前云端项目")
        assert _ok(api.get(path, headers=owner)) == cloud_state
        panel.get_by_test_id("cloud-package-preview").click()
        panel.get_by_test_id("cloud-package-save-as").click()
        expect(panel.get_by_test_id("cloud-package-import-preview")).to_contain_text("另存为新项目预览")
        with page.expect_response(lambda response: response.url.endswith(CONFIRM) and response.status == 201) as saved:
            panel.get_by_test_id("cloud-package-confirm").click()
        fork = saved.value.json()["project"]
        fork_id = fork["project"]["projectId"]
        assert fork_id not in (project_id, legacy_id)
        assert fork["versions"][0]["spec"]["name"] == "本地第三版草稿"
        panel.get_by_test_id("cloud-package-open-imported").click()
        expect(page).to_have_url(f"{web}/#/cloud?projectId={fork_id}")
        assert _ok(api.get(path, headers=owner)) == cloud_state
        browser.close()
