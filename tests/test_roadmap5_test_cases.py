"""Acceptance for persisted local test cases and immutable chain reports."""

from __future__ import annotations

import json

import httpx
from alembic import command
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

from helpers import FIXTURES_DIR, REPO_ROOT, WEB_DIST_DIR, find_free_port, run_uvicorn_server
from local_engine.config import EngineConfig
from local_engine.db.session import _alembic_config
from local_engine.main import create_app


ORIGIN = "http://127.0.0.1:18420"
SITE = "https://fixture.example.test"
BOOK = f"{SITE}/book/1001.html"
ASSERTIONS = {
    "expectedBookTitle": "星海远航",
    "expectedContentSnippet": "星舰在晨雾中",
    "expectedContinuationSnippet": "ALPHA-CONTINUE-99",
    "forbiddenNextChapterSnippet": "BETA-CHAPTER2-FORBIDDEN",
    "expectedMinContentPages": 2,
}


def _result(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def _authenticate(client, origin=ORIGIN):
    client.headers["Origin"] = origin
    session = _result(client.post("/api/v1/system/local-session"))
    client.headers["Authorization"] = f"Bearer {session['token']}"


def _seed_project(client, *, include_search=True):
    spec = json.loads((FIXTURES_DIR / "specs/valid_novel_paginated_v1.json").read_text(encoding="utf-8"))
    project = _result(client.post(
        "/api/v1/projects", json={"name": "联测用例分页夹具", "bookUrl": BOOK, "initialSpec": spec},
    ), 201)["project"]
    revision = project["revision"]
    samples = [
        ("detail", BOOK, "detail.html", "primary"),
        ("toc", f"{SITE}/book/1001/toc.html", "toc.html", "primary"),
        ("content", f"{SITE}/book/1001/ch-1-p1.html", "book/1001/ch-1-p1.html", "primary"),
        ("content", f"{SITE}/book/1001/sub/ch-1-p2.html", "book/1001/sub/ch-1-p2.html", "continuation"),
    ]
    if include_search:
        samples.insert(0, ("search", f"{SITE}/search?q=%E6%98%9F%E6%B5%B7", "search.html", "primary"))
    for stage, url, fixture, role in samples:
        html = (FIXTURES_DIR / "novel_site_paginated" / fixture).read_text(encoding="utf-8")
        captured = _result(client.post(f"/api/v1/websites/{project['websiteId']}/capture", json={
            "stage": stage, "pageUrl": url, "mode": "manual", "html": html, "expectedRevision": revision,
            **({"contentPageRole": role} if stage == "content" else {}),
        }))
        revision = captured["projectRevision"]
    version = _result(client.post(
        f"/api/v1/sources/{project['sourceId']}/versions", json={"expectedRevision": revision},
    ), 201)
    return project["projectId"], version


def _run_case(client, path, case, version=None):
    return client.post(f"{path}/{case['caseId']}/runs", json={
        "expectedRevision": case["revision"], "ruleSetId": version,
    })


def _check_chapter(run):
    assert run["ok"] is True
    assert run["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
    assert run["stages"]["content"]["pagination"]["pagesMerged"] == 2
    assert {key: run["assertions"][key] for key in ASSERTIONS} == ASSERTIONS


def test_four_stage_saved_case_reopens_and_replays_bound_chapter(tmp_path):
    config = EngineConfig(data_dir=tmp_path, credential_backend="session_memory")
    with TestClient(create_app(config), base_url=ORIGIN) as client:
        _authenticate(client)
        project_id, v1 = _seed_project(client)
        old_run = _result(client.post("/api/v1/tests/runs", json={"projectId": project_id, "keyword": "星海"}))
        assert old_run["ok"]

    # Exercise the additive migration against an existing report from the previous schema.
    command.downgrade(_alembic_config(tmp_path / "db/studio.db"), "0012_snapshot_sample_format")
    project_path = f"/api/v1/projects/{project_id}"
    path = f"{project_path}/test-cases"
    with TestClient(create_app(config), base_url=ORIGIN) as client:
        _authenticate(client)
        assert _result(client.get(f"/api/v1/tests/runs/{old_run['runId']}")) == old_run
        saved = _result(client.post(path, json={
            "name": " 四段分页 ", "chainMode": "full_chain", "keyword": " 星海 ", "assertions": ASSERTIONS,
        }), 201)
        assert (saved["name"], saved["keyword"], saved["bookUrl"]) == ("四段分页", "星海", None)

    with TestClient(create_app(config), base_url=ORIGIN) as client:
        _authenticate(client)
        assert _result(client.get(path)) == [saved]
        revision = _result(client.get(project_path))["project"]["revision"]
        _result(client.request("DELETE", f"{project_path}/content-pages", json={"expectedRevision": revision}))
        draft = _result(_run_case(client, path, saved))
        assert draft["targetKind"] == "draft"
        assert not draft["ok"] and draft["contentVerificationScope"] == "FAILED"
        assert any(
            diagnostic["code"] == "ASSERTION_FAILED" and diagnostic["fieldPath"] == "content.pagination.nextPageUrl"
            for diagnostic in draft["diagnostics"]
        )
        assert not draft["contentPageRefs"]

        report = _result(_run_case(client, path, saved, v1["versionId"]))
        _check_chapter(report)
        assert report["testCase"] == {"caseId": saved["caseId"], "name": saved["name"]}
        assert report["keyword"] == "星海"
        assert report["targetKind"] == "version" and report["ruleSetId"] == v1["versionId"]
        assert report["sampleRefs"] == v1["sampleRefs"]
        assert report["contentPageRefs"] == v1["contentPageRefs"]
        assert _result(client.get(f"/api/v1/tests/runs/{report['runId']}")) == report


def test_book_case_scope_and_history_survive_edit_and_delete(tmp_path):
    config = EngineConfig(data_dir=tmp_path, credential_backend="session_memory")
    with TestClient(create_app(config), base_url=ORIGIN) as client:
        _authenticate(client)
        project_id, v1 = _seed_project(client, include_search=False)
        other_id, other_version = _seed_project(client, include_search=False)
        path = f"/api/v1/projects/{project_id}/test-cases"
        other_path = f"/api/v1/projects/{other_id}/test-cases"
        case_input = {
            "name": "三段分页", "chainMode": "book_url", "bookUrl": BOOK, "assertions": ASSERTIONS,
        }
        saved = _result(client.post(path, json=case_input), 201)
        assert _result(client.get(other_path)) == []
        book_draft = _result(_run_case(client, path, saved))
        book_version = _result(_run_case(client, path, saved, v1["versionId"]))
        for report, target in ((book_draft, "draft"), (book_version, "version")):
            _check_chapter(report)
            assert report["entryBookUrl"] == BOOK
            assert report["chainMode"] == "book_url" and report["targetKind"] == target
            assert report["stageStatuses"]["search"] == "UNVERIFIED"
            assert report["unverifiedStages"] == ["search"]
            assert "search" not in report["stageSnapshotIds"]

        wrong_version = _result(_run_case(client, path, saved, other_version["versionId"]), 404)
        assert wrong_version["error"]["code"] == "RULE_VERSION_NOT_FOUND"
        update = {
            **case_input, "name": "新名称", "expectedRevision": saved["revision"],
            "assertions": {"expectedBookTitle": "新断言"},
        }
        foreign_case = f"{other_path}/{saved['caseId']}"
        for response in (
            _run_case(client, other_path, saved),
            client.put(foreign_case, json=update),
            client.delete(foreign_case),
        ):
            assert _result(response, 404)["error"]["code"] == "TEST_CASE_NOT_FOUND"

        case_path = f"{path}/{saved['caseId']}"
        updated = _result(client.put(case_path, json=update))
        assert updated["revision"] == saved["revision"] + 1 and updated["name"] == "新名称"
        assert _result(_run_case(client, path, saved), 409)["error"]["code"] == "TEST_CASE_REVISION_CONFLICT"
        assert _result(client.put(case_path, json=update), 409)["error"]["code"] == "TEST_CASE_REVISION_CONFLICT"
        after_edit = _result(_run_case(client, path, updated))
        assert not after_edit["ok"]
        assert after_edit["assertions"]["expectedBookTitle"] == "新断言"
        assert after_edit["testCase"]["name"] == "新名称"
        assert client.delete(case_path).status_code == 204
        assert _result(client.get(path)) == []

        reports = _result(client.get(f"/api/v1/projects/{project_id}"))["testRuns"]
        assert reports == [after_edit, book_version, book_draft]
        for report in reports:
            assert _result(client.get(f"/api/v1/tests/runs/{report['runId']}")) == report
        assert _result(_run_case(client, path, updated), 404)["error"]["code"] == "TEST_CASE_NOT_FOUND"

        full = _result(client.post(path, json={"name": "缺搜索样本", "keyword": "星海"}), 201)
        draft_error = _result(_run_case(client, path, full), 422)["error"]
        formal_error = _result(_run_case(client, path, full, v1["versionId"]), 422)["error"]
        assert (draft_error["code"], draft_error["fieldPath"]) == ("MISSING_STAGE_SAMPLES", "samples.search")
        assert (formal_error["code"], formal_error["fieldPath"]) == ("VERSION_MISSING_BOUND_SAMPLES", "ruleSet.samples.search")
        assert len(_result(client.get(f"/api/v1/projects/{project_id}"))["testRuns"]) == 3
        schema = json.loads((REPO_ROOT / "packages/api-contracts/openapi.json").read_text(encoding="utf-8"))
        assert _result(client.get("/openapi.json")) == schema


def test_workbench_can_load_run_edit_and_delete_saved_case(tmp_path):
    assert (WEB_DIST_DIR / "index.html").is_file(), "Build Vue before this Playwright test."
    port = find_free_port()
    origin = f"http://127.0.0.1:{port}"
    app = create_app(EngineConfig(port=port, data_dir=tmp_path, web_dist_dir=WEB_DIST_DIR, credential_backend="session_memory"))
    with run_uvicorn_server(app, port=port), httpx.Client(base_url=origin) as client:
        _authenticate(client, origin)
        project_id, version = _seed_project(client)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page()
            page.goto(f"{origin}/#/workbench?view=all&projectId={project_id}")
            case_name = page.get_by_test_id("chain-case-name")
            expected_title = page.get_by_test_id("chain-expected-title-input")
            case_name.fill("工作台四段")
            expected_title.fill(ASSERTIONS["expectedBookTitle"])
            page.get_by_test_id("chain-expected-continuation-snippet-input").fill(ASSERTIONS["expectedContinuationSnippet"])
            page.get_by_test_id("chain-forbidden-next-chapter-snippet-input").fill(ASSERTIONS["forbiddenNextChapterSnippet"])
            page.get_by_text("更多联测断言", exact=True).click()
            page.get_by_test_id("chain-min-pages-input").fill("2")
            page.get_by_test_id("chain-case-create-btn").click()
            expect(page.get_by_test_id("chain-export-notice")).to_contain_text("已保存用例")
            case_select = page.get_by_test_id("chain-case-select")
            saved_id = case_select.input_value()

            page.reload()
            case_select.select_option(saved_id)
            expect(expected_title).to_have_value(ASSERTIONS["expectedBookTitle"])
            expect(page.get_by_test_id("chain-min-pages-input")).to_have_value("2")
            page.get_by_test_id("chain-target-select").select_option(version["versionId"])
            page.get_by_test_id("run-chain-test-btn").click()
            expect(page.get_by_test_id("latest-test-run-content-scope")).to_contain_text("已验证整章通过（共 2 页）")
            expect(page.get_by_test_id("test-run-case-name")).to_contain_text("工作台四段")
            report = _result(client.get(f"/api/v1/projects/{project_id}"))["latestTestRun"]
            assert report["testCase"]["caseId"] == saved_id

            case_name.fill("工作台改名")
            expected_title.fill("不匹配的书名")
            expect(page.get_by_test_id("chain-case-unsaved")).to_be_visible()
            page.get_by_test_id("chain-case-update-btn").click()
            expect(page.get_by_test_id("chain-case-unsaved")).to_have_count(0)
            page.get_by_test_id("chain-target-select").select_option("")
            page.get_by_test_id("run-chain-test-btn").click()
            expect(page.get_by_test_id("test-run-case-name")).to_contain_text("工作台改名")
            expect(page.get_by_test_id("latest-test-run-ok")).to_have_text("失败")
            page.once("dialog", lambda dialog: dialog.accept())
            page.get_by_test_id("chain-case-delete-btn").click()
            expect(case_select.locator("option")).to_have_count(1)

            page.get_by_test_id("chain-history-select").select_option(report["runId"])
            expect(page.get_by_test_id("test-run-case-name")).to_contain_text("工作台四段")
            expect(page.get_by_test_id("latest-test-run-target")).to_contain_text("正式版本 v1")
            expect(page.get_by_test_id("latest-test-run-assertions")).to_contain_text(ASSERTIONS["expectedBookTitle"])
            expect(page.get_by_test_id("latest-test-run-content-scope")).to_contain_text("已验证整章通过（共 2 页）")
            browser.close()
