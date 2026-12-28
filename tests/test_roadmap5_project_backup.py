"""Local project backup acceptance using offline paginated novel fixtures."""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import text
from sqlalchemy.orm import Session

from helpers import FIXTURES_DIR, REPO_ROOT, WEB_DIST_DIR, find_free_port, run_uvicorn_server
from local_engine.config import EngineConfig
from local_engine.main import create_app


SITE = "https://fixture.example.test"
BOOK = f"{SITE}/book/1001.html"
PREVIEW = "/api/v1/projects/restore/preview"
CONFIRM = "/api/v1/projects/restore/confirm"


def _result(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def _authenticate(client, origin: str) -> None:
    client.headers["Origin"] = origin
    token = _result(client.post("/api/v1/system/local-session"))["token"]
    client.headers["Authorization"] = f"Bearer {token}"


def _project_with_versions(client):
    spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_paginated_v1.json").read_text(encoding="utf-8"))
    created = _result(client.post(
        "/api/v1/projects",
        json={"name": "分页备份验收", "bookUrl": BOOK, "initialSpec": spec},
    ), 201)["project"]

    root = FIXTURES_DIR / "novel_site_paginated"
    revision = created["revision"]
    sample_paths = (
        ("search", "/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
        ("detail", "/book/1001.html", "detail.html"),
        ("toc", "/book/1001/toc.html", "toc.html"),
        ("content", "/book/1001/ch-1-p1.html", "book/1001/ch-1-p1.html"),
        ("content", "/book/1001/sub/ch-1-p2.html", "book/1001/sub/ch-1-p2.html"),
    )
    for stage, url_path, fixture in sample_paths:
        body = {
            "stage": stage, "mode": "manual", "pageUrl": f"{SITE}{url_path}",
            "html": (root / fixture).read_text(encoding="utf-8"), "expectedRevision": revision,
        }
        if fixture.endswith("ch-1-p2.html"):
            # Keep requested URL evidence so the restored page can satisfy the previous page's link.
            body["contentPageRole"] = "continuation"
            body["requestedUrl"] = body["pageUrl"]
            body["pageUrl"] += "?redirected=1"
        capture = _result(client.post(f"/api/v1/websites/{created['websiteId']}/capture", json=body))
        revision = capture["projectRevision"]

    source = f"/api/v1/sources/{created['sourceId']}/versions"
    v1 = _result(client.post(source, json={"expectedRevision": revision, "changeSummary": "初版"}), 201)
    detail_url = f"/api/v1/projects/{created['projectId']}"
    revision = _result(client.get(detail_url))["project"]["revision"]
    _result(client.post(
        f"{source}/{v1['versionId']}/rollback",
        json={"expectedRevision": revision, "expectedCurrentVersionId": v1["versionId"], "reason": "验证版本关系"},
    ))
    revision = _result(client.get(detail_url))["project"]["revision"]
    spec["name"] = "尚未发布的草稿"
    return _result(client.patch(detail_url, json={"expectedRevision": revision, "draftSpec": spec}))


@pytest.fixture
def studio(tmp_path):
    app = create_app(EngineConfig(data_dir=tmp_path, credential_backend="session_memory"))
    with TestClient(app, base_url="http://127.0.0.1:18420") as client:
        _authenticate(client, "http://127.0.0.1:18420")
        yield client, _project_with_versions(client)


def _request_body(backup, preview):
    return {
        "package": backup, "targetProjectId": preview["targetProjectId"], "previewToken": preview["previewToken"],
    }


def _snapshot_files(data_dir):
    return {
        path.relative_to(data_dir): path.read_bytes()
        for path in (data_dir / "snapshots").rglob("*") if path.is_file()
    }


@pytest.mark.parametrize("include_samples", [False, True], ids=["default", "selected"])
def test_backup_restore_round_trip(studio, include_samples):
    client, source = studio
    project = source["project"]
    source_path = f"/api/v1/projects/{project['projectId']}"
    options = _result(client.get(f"{source_path}/backup/samples"))
    assert len(options) == 5
    assert any("v1 续页 2" in option["usage"] for option in options)
    payload = {"snapshotIds": [option["snapshotId"] for option in options]} if include_samples else {}
    generated = _result(client.post(f"{source_path}/backup", json=payload))
    package = generated["backup"]["projectPackage"]
    assert generated["scope"]["sampleCount"] == (5 if include_samples else 0)
    assert package["samplesIncluded"] is include_samples
    expected_scope = "FULL_CHAPTER_REPLAYABLE" if include_samples else "NO_SAMPLES"
    for row in [generated["scope"]["draft"], *generated["scope"]["versions"]]:
        assert row["replayScope"] == expected_scope
        assert row["missingStages"] == ([] if include_samples else ["search", "detail", "toc", "content"])
        assert row["includedContentPages"] == int(include_samples)
        assert row["omittedContentPages"] == int(not include_samples)

    preview = _result(client.post(PREVIEW, json={"package": generated["backup"]}))
    assert preview["scope"] == generated["scope"]
    assert len(_result(client.get("/api/v1/projects"))) == 1
    body = _request_body(generated["backup"], preview)
    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(lambda _: client.post(CONFIRM, json=body), range(2)))
    new_project_id = _result(responses[0])["projectId"]
    assert _result(responses[1])["projectId"] == new_project_id == preview["targetProjectId"]
    assert len(_result(client.get("/api/v1/projects"))) == 2
    new = _result(client.get(f"/api/v1/projects/{new_project_id}"))
    new_source_id = new["project"]["sourceId"]
    assert new_project_id != project["projectId"]
    assert new["project"]["websiteId"] != project["websiteId"]
    assert new_source_id != project["sourceId"]
    assert new["project"]["entryBookUrl"] == BOOK
    assert new["project"]["currentVersionNumber"] == 2
    assert new["project"]["verificationStatus"] == "UNTESTED"
    assert new["draftSpec"] == {**source["draftSpec"], "id": new_source_id}
    versions = _result(client.get(f"/api/v1/sources/{new_source_id}/versions"))
    latest, historical = versions
    old_latest, old_historical = source["versions"]
    assert [v["version"] for v in versions] == [2, 1]
    assert latest["parentVersionId"] == latest["restoredFromVersionId"] == historical["versionId"]
    assert latest["changeSummary"] == old_latest["changeSummary"]
    assert historical["versionId"] != old_historical["versionId"]
    assert historical["spec"] == {**old_historical["spec"], "id": new_source_id}
    assert historical["createdAt"] == old_historical["createdAt"]

    run = client.post("/api/v1/tests/runs", json={
        "projectId": new_project_id, "ruleSetId": historical["versionId"], "keyword": "星海",
        "assertions": {
            "expectedBookTitle": "星海远航", "expectedContinuationSnippet": "ALPHA-CONTINUE-99",
            "forbiddenNextChapterSnippet": "BETA-CHAPTER2-FORBIDDEN", "expectedMinContentPages": 2,
        },
    })
    if include_samples:
        assert historical["sampleRefs"] == latest["sampleRefs"] == new["stageSnapshots"]
        assert historical["contentPageRefs"] == latest["contentPageRefs"] == new["contentContinuationSnapshots"]
        for stage, sample in historical["sampleRefs"].items():
            assert sample["snapshotId"] != old_historical["sampleRefs"][stage]["snapshotId"]
            assert sample["sha256"] == old_historical["sampleRefs"][stage]["sha256"]
        assert historical["contentPageRefs"][0]["requestedUrl"] == old_historical["contentPageRefs"][0]["requestedUrl"]
        report = _result(run)
        assert report["ok"] is True
        assert report["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
        assert report["stages"]["content"]["pagination"]["pagesMerged"] == 2
    else:
        assert historical["sampleRefs"] == new["stageSnapshots"] == {}
        assert historical["contentPageRefs"] == new["contentContinuationSnapshots"] == []
        assert _result(run, 422)["error"]["code"] == "VERSION_MISSING_BOUND_SAMPLES"
    assert _result(client.get(source_path)) == source


def test_restore_rejects_tampering_and_cleans_failed_commit(studio, tmp_path, monkeypatch):
    client, source = studio
    source_url = f"/api/v1/projects/{source['project']['projectId']}"
    samples = _result(client.get(f"{source_url}/backup/samples"))
    # A subset with every primary sample shows the concrete missing continuation.
    primary_ids = [sample["snapshotId"] for sample in samples if not any("续页" in role for role in sample["usage"])]
    partial = _result(client.post(f"{source_url}/backup", json={"snapshotIds": primary_ids}))
    assert partial["scope"]["versions"][0]["replayScope"] == "PARTIAL_SAMPLES_ONLY"
    assert partial["scope"]["versions"][0]["includedContentPages"] == 0
    assert partial["scope"]["versions"][0]["omittedContentPages"] == 1

    backup = _result(client.post(f"{source_url}/backup", json={"snapshotIds": [s["snapshotId"] for s in samples]}))["backup"]
    preview = _result(client.post(PREVIEW, json={"package": backup}))
    before_files = _snapshot_files(tmp_path)
    before_dir = set((tmp_path / "snapshots").iterdir())
    tables = (
        "projects", "websites", "source_models", "rule_sets", "rule_set_provenance", "page_snapshots",
        "rule_set_samples", "rule_set_content_pages", "source_draft_content_pages", "content_page_aliases",
    )

    def counts():
        with client.app.state.session_factory() as session:
            return [session.scalar(text(f"SELECT COUNT(*) FROM {table}")) for table in tables]

    before_counts = counts()

    changed = copy.deepcopy(backup)
    changed["projectPackage"]["projectName"] = "预览后替换的备份"
    assert _result(client.post(CONFIRM, json=_request_body(changed, preview)), 409)["error"]["code"] == "PREVIEW_MISMATCH"
    changed = copy.deepcopy(backup)
    changed["projectPackage"]["samples"][0]["sha256"] = "0" * 64
    assert _result(client.post(PREVIEW, json={"package": changed}), 422)["error"]["code"] == "OBJECT_DIGEST_MISMATCH"
    changed = copy.deepcopy(backup)
    changed["projectPackage"]["versions"][0]["stageSnapshotRefs"]["detail"] = changed["draftBindings"]["stageSnapshotRefs"]["toc"]
    assert _result(client.post(PREVIEW, json={"package": changed}), 422)["error"]["code"] == "INVALID_LOCAL_BACKUP"
    changed = copy.deepcopy(backup)
    changed["projectPackage"]["versions"][0]["spec"]["name"] = "篡改正式规则"
    assert _result(client.post(PREVIEW, json={"package": changed}), 422)["error"]["code"] == "INVALID_LOCAL_BACKUP"

    def fail_commit(_session):
        assert len(_snapshot_files(tmp_path)) == 10
        raise RuntimeError("injected failure before SQLite commit")

    with monkeypatch.context() as patch:
        patch.setattr(Session, "commit", fail_commit)
        failure = client.post(CONFIRM, json=_request_body(backup, preview))
    assert _result(failure, 500)["error"]["code"] == "RESTORE_WRITE_FAILED"
    assert _result(client.get(source_url)) == source
    assert len(_result(client.get("/api/v1/projects"))) == 1
    assert _snapshot_files(tmp_path) == before_files
    assert set((tmp_path / "snapshots").iterdir()) == before_dir
    assert counts() == before_counts

    restored = _result(client.post(CONFIRM, json=_request_body(backup, preview)))
    assert restored["projectId"] == preview["targetProjectId"]
    assert len(_result(client.get("/api/v1/projects"))) == 2
    assert len(_snapshot_files(tmp_path)) == 10


def test_backup_keeps_invalid_draft_and_excludes_local_only_data(studio, tmp_path):
    client, source = studio
    source_url = f"/api/v1/projects/{source['project']['projectId']}"
    draft = copy.deepcopy(source["draftSpec"])
    draft["content"]["body"]["selector"] = "["
    updated = _result(client.patch(source_url, json={
        "expectedRevision": source["project"]["revision"], "draftSpec": draft,
    }))
    api_key = "bss-backup-private-fixture-key"
    _result(client.post("/api/v1/ai/providers", json={
        "name": "仅本机 Provider", "kind": "openai_compatible", "endpoint": "https://ai.example.test",
        "apiKey": api_key, "providerId": "backup-test", "defaultModel": "fixture-model",
    }))
    (tmp_path / "profiles" / "profile-marker.txt").write_text("local-profile-marker", encoding="utf-8")
    (tmp_path / "diagnostics.log").write_text("local-log-marker", encoding="utf-8")
    payload = _result(client.post(f"{source_url}/backup", json={}))
    wire = json.dumps(payload["backup"], ensure_ascii=False)
    for private in (api_key, "local-profile-marker", "local-log-marker", "credentialRef", "relPath", "仅本机 Provider"):
        assert private not in wire

    backup = payload["backup"]
    preview = _result(client.post(PREVIEW, json={"package": backup}))
    assert preview["scope"]["draftStatus"] == "INVALID"
    restored = _result(client.post(CONFIRM, json=_request_body(backup, preview)))
    target = _result(client.get(f"/api/v1/projects/{restored['projectId']}"))
    assert target["draftSpec"] == {**updated["draftSpec"], "id": target["project"]["sourceId"]}
    assert target["draftValidation"]["valid"] is False

    for private_value in (api_key, r"C:\private\studio\snapshot.html"):
        changed = copy.deepcopy(backup)
        changed["projectPackage"]["draftSpec"]["name"] = private_value
        assert _result(client.post(PREVIEW, json={"package": changed}), 422)["error"]["code"] == "INVALID_LOCAL_BACKUP"


def test_workbench_contract_and_legacy_cli_package(studio, tmp_path, monkeypatch):
    client, _ = studio
    runtime_schema = _result(client.get("/openapi.json"))
    checked_in_schema = json.loads((REPO_ROOT / "packages/api-contracts/openapi.json").read_text(encoding="utf-8"))
    assert runtime_schema == checked_in_schema
    response_schema = runtime_schema["paths"][PREVIEW]["post"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert response_schema["$ref"].endswith("/ProjectRestorePreviewResponse")
    legacy_db = FIXTURES_DIR / "db" / "legacy_v0001_sample.db"
    before = hashlib.sha256(legacy_db.read_bytes()).hexdigest()
    output = tmp_path / "legacy-package.json"
    command = [
        sys.executable, "scripts/export_sqlite_to_package.py", "--sqlite-path", str(legacy_db),
        "--output", str(output), "--json",
    ]
    result = subprocess.run(command, cwd=REPO_ROOT, check=True, capture_output=True, encoding="utf-8")
    meta = json.loads(result.stdout)
    assert meta["sourceSchemaRevision"] == "0001_initial_p0"
    assert meta["sourceDbSha256"] == hashlib.sha256(legacy_db.read_bytes()).hexdigest() == before
    package = json.loads(output.read_text(encoding="utf-8"))
    assert package["packageVersion"] == 1 and "backupVersion" not in package

    monkeypatch.syspath_prepend(str(REPO_ROOT / "apps/cloud-api"))
    from cloud_api.config import CloudAppError
    from cloud_api.schemas import ProjectPackageV1
    from cloud_api.sync_package import parse_and_validate_package

    parsed, _ = parse_and_validate_package(package)
    assert isinstance(parsed, ProjectPackageV1)
    assert parsed.model_dump(mode="json") == package
    with pytest.raises(CloudAppError) as forbidden:
        parse_and_validate_package({**package, "browserProfiles": []})
    assert forbidden.value.code == "FORBIDDEN_SYNC_FIELD"

    preview = _result(client.post(PREVIEW, json={"package": package}))
    restored = _result(client.post(CONFIRM, json=_request_body(package, preview)))
    assert _result(client.get(f"/api/v1/projects/{restored['projectId']}"))["versions"]


def test_workbench_backup_and_restore_ui(tmp_path):
    assert (WEB_DIST_DIR / "index.html").is_file(), "Build Vue before this Playwright test."
    port = find_free_port()
    origin = f"http://127.0.0.1:{port}"
    app = create_app(EngineConfig(port=port, data_dir=tmp_path, web_dist_dir=WEB_DIST_DIR, credential_backend="session_memory"))
    with run_uvicorn_server(app, port=port), httpx.Client(base_url=origin) as client:
        _authenticate(client, origin)
        source = _project_with_versions(client)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(accept_downloads=True)
            page.goto(f"{origin}/#/workbench?view=all&projectId={source['project']['projectId']}")
            backup_panel = page.get_by_test_id("local-project-backup-panel")
            for selected in (False, True):
                backup_panel.get_by_text("备份当前项目", exact=True).click()
                if selected:
                    page.get_by_test_id("load-backup-samples-btn").click()
                    checkboxes = backup_panel.get_by_role("checkbox")
                    expect(checkboxes).to_have_count(5)
                    for checkbox in checkboxes.all():
                        checkbox.check()
                page.get_by_test_id("preview-backup-btn").click()
                expected = "已验证整章可回放" if selected else "无样本，无法回放"
                expect(page.get_by_test_id("project-backup-preview")).to_contain_text(expected)
                with page.expect_download() as downloaded:
                    page.get_by_test_id("download-project-backup-btn").click()
                saved = tmp_path / f"backup-{selected}.json"
                downloaded.value.save_as(saved)
                if not selected:
                    backup_panel.get_by_text("从文件恢复为新项目", exact=True).click()
                page.get_by_test_id("project-restore-file").set_input_files(saved)
                page.get_by_test_id("preview-restore-btn").click()
                expect(page.get_by_test_id("project-restore-preview")).to_contain_text(expected)
                page.get_by_test_id("confirm-restore-btn").click()
                expect(page.get_by_test_id("project-restore-success")).to_be_visible()
                expect(page.get_by_test_id("version-item-v1")).to_be_visible()
                if not selected:
                    history = page.get_by_test_id("version-item-v1")
                    expect(history).to_contain_text("无绑定样本，无法离线回放")
                    history.get_by_text("查看版本规则", exact=True).click()
                    expect(history.locator("pre")).to_contain_text("分章续页小说测试站")
                    # Select the original project for the explicit-sample backup.
                    page.get_by_test_id(f"select-project-btn-{source['project']['projectId']}").click()
                    expect(page.get_by_test_id("version-item-v1")).to_contain_text("快照数：4")
                else:
                    expect(page.get_by_test_id("version-item-v1")).to_contain_text("续页：1 页")
                    page.get_by_test_id("chain-target-select").select_option(label="正式版本 v1 (绑定快照)")
                    page.get_by_test_id("chain-expected-continuation-snippet-input").fill("ALPHA-CONTINUE-99")
                    page.get_by_test_id("chain-forbidden-next-chapter-snippet-input").fill("BETA-CHAPTER2-FORBIDDEN")
                    page.get_by_test_id("chain-keyword-input").fill("星海")
                    page.get_by_test_id("run-chain-test-btn").click()
                    expect(page.get_by_test_id("latest-test-run-content-scope")).to_contain_text("已验证整章通过（共 2 页）")
            browser.close()
