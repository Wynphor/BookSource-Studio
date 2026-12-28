"""Local snapshot retention acceptance with temporary databases and offline HTML."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from helpers import FIXTURES_DIR, REPO_ROOT, WEB_DIST_DIR, find_free_port, run_uvicorn_server
from local_engine.config import EngineConfig
from local_engine.db.models import Job, PageSnapshot, PendingSnapshotDeletion, RepairRun, SourceModel
from local_engine.main import create_app


ORIGIN = "http://127.0.0.1:18420"
SITE = "https://fixture.example.test"
FIXTURE = FIXTURES_DIR / "novel_site_paginated"
CASES = {
    "search": ("/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
    "detail": ("/book/1001.html", "detail.html"),
    "toc": ("/book/1001/toc.html", "toc.html"),
    "content": ("/book/1001/ch-1-p1.html", "book/1001/ch-1-p1.html"),
    "continuation": ("/book/1001/sub/ch-1-p2.html", "book/1001/sub/ch-1-p2.html"),
}
ASSERTIONS = {
    "expectedBookTitle": "星海远航",
    "expectedContinuationSnippet": "ALPHA-CONTINUE-99",
    "forbiddenNextChapterSnippet": "BETA-CHAPTER2-FORBIDDEN",
    "expectedMinContentPages": 2,
}


def _data(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def _auth(client, origin=ORIGIN):
    client.headers["Origin"] = origin
    session = _data(client.post("/api/v1/system/local-session"))
    client.headers["Authorization"] = f"Bearer {session['token']}"


def _create(client):
    spec = json.loads((FIXTURES_DIR / "specs/valid_novel_paginated_v1.json").read_text(encoding="utf-8"))
    return _data(client.post("/api/v1/projects", json={
        "name": "快照保留期夹具", "baseUrl": SITE, "initialSpec": spec,
    }), 201)["project"]


def _capture(client, project, role="search"):
    suffix, fixture = CASES[role]
    return _data(client.post(f"/api/v1/websites/{project['websiteId']}/capture", json={
        "stage": "content" if role == "continuation" else role,
        "contentPageRole": "continuation" if role == "continuation" else "primary",
        "mode": "manual", "pageUrl": SITE + suffix,
        "html": (FIXTURE / fixture).read_text(encoding="utf-8"),
    }))["snapshot"]


def _stamp(session_factory, snapshots, *, age=60):
    with session_factory() as session:
        session.execute(update(PageSnapshot).where(
            PageSnapshot.id.in_([sample["snapshotId"] for sample in snapshots])
        ).values(captured_at=datetime.now(timezone.utc) - timedelta(days=age)))
        session.commit()


def _paths(app, tmp_path, snapshots):
    with app.state.session_factory() as session:
        return {
            snap["snapshotId"]: tmp_path / "snapshots" / session.get(PageSnapshot, snap["snapshotId"]).rel_path
            for snap in snapshots
        }


def _settings(client, project, days):
    return _data(client.put(f"/api/v1/projects/{project['projectId']}/snapshot-retention", json={"retentionDays": days}))


def _preview(client, project):
    return _data(client.post(f"/api/v1/projects/{project['projectId']}/snapshot-cleanup/preview"))


def _confirm(client, project, preview, status=200):
    return _data(client.post(f"/api/v1/projects/{project['projectId']}/snapshot-cleanup/confirm", json={
        "previewId": preview["previewId"],
    }), status)


def _chapter(client, project, version_id=None):
    result = _data(client.post("/api/v1/tests/runs", json={
        "projectId": project["projectId"], "ruleSetId": version_id, "keyword": "星海", "assertions": ASSERTIONS,
    }))
    assert result["ok"]
    assert result["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
    assert result["stages"]["content"]["pagination"]["pagesMerged"] == 2
    return result


def _snapshot_status(client, snapshot):
    return client.get(f"/api/v1/snapshots/{snapshot['snapshotId']}").status_code


def test_retention_persists_and_keeps_bound_history_and_backup(tmp_path):
    config = EngineConfig(data_dir=tmp_path, credential_backend="session_memory")
    app = create_app(config)
    with TestClient(app, base_url=ORIGIN) as client:
        _auth(client)
        project = _create(client)
        historic = {role: _capture(client, project, role) for role in CASES}
        # Capture timestamps are part of the immutable report, so backdate before the run.
        _stamp(app.state.session_factory, historic.values())
        old_run = _chapter(client, project)

        formal_page = _capture(client, project, "continuation")
        formal_search = _capture(client, project)
        v1 = _data(client.post(f"/api/v1/sources/{project['sourceId']}/versions", json={"origin": "manual"}), 201)
        expired = _capture(client, project)
        recent = _capture(client, project)
        draft = _capture(client, project)
        repair_only = _capture(client, project, "continuation")
        draft_page = _capture(client, project, "continuation")
        _stamp(app.state.session_factory, (formal_page, formal_search, expired, draft, draft_page, repair_only))

        with app.state.session_factory() as session:
            # A review's stored continuation reference has no foreign key and no live binding.
            session.add(RepairRun(
                id=str(uuid.uuid4()), project_id=project["projectId"], source_id=project["sourceId"],
                task="rule_review", trigger_kind="stage_debug", status="REVIEW_REQUIRED",
                base_revision=project["revision"], base_spec_sha256="a" * 64, bound_samples_fingerprint="b" * 64,
                sent_preview_json=json.dumps({"contentPageRefs": [{"snapshotId": repair_only["snapshotId"]}]}),
            ))
            session.commit()

        expired_file = _paths(app, tmp_path, (expired,))[expired["snapshotId"]]
        default_preview = _preview(client, project)
        assert default_preview["retentionDays"] is None
        assert default_preview["eligibleCount"] == 0
        assert _confirm(client, project, default_preview)["removedSnapshotCount"] == 0
        assert expired_file.is_file()
        assert _settings(client, project, 30)["retentionDays"] == 30

    with TestClient(create_app(config), base_url=ORIGIN) as client:
        _auth(client)
        plan = _preview(client, project)
        assert plan["retentionDays"] == 30
        assert plan["eligibleCount"] == 1 and plan["estimatedBytes"] == expired["byteSize"]
        assert plan["retainedByAgeCount"] == 1
        protected = {item["snapshotId"]: item["reasons"] for item in plan["protectedSnapshots"]}
        assert protected[historic["search"]["snapshotId"]] == ["testRuns"]
        assert protected[historic["continuation"]["snapshotId"]] == ["testRuns"]
        assert protected[formal_page["snapshotId"]] == ["versions"]
        assert protected[draft["snapshotId"]] == ["draft"]
        assert protected[repair_only["snapshotId"]] == ["repairs"]

        result = _confirm(client, project, plan)
        assert result == {
            "removedSnapshotCount": 1, "releasedBytes": expired["byteSize"], "skippedCount": 0, "pendingFileCount": 0,
        }
        assert not expired_file.exists()
        assert _snapshot_status(client, expired) == 404
        for sample in (*historic.values(), formal_page, formal_search, draft, draft_page, recent, repair_only):
            assert _snapshot_status(client, sample) == 200
        old_report = _data(client.get(f"/api/v1/tests/runs/{old_run['runId']}"))
        assert old_report["contentPageRefs"] == old_run["contentPageRefs"]
        assert old_report["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
        replay = _chapter(client, project, v1["versionId"])
        assert replay["stageSnapshotIds"]["search"] == formal_search["snapshotId"]
        assert replay["contentPageRefs"][0]["snapshotId"] == formal_page["snapshotId"]

        path = f"/api/v1/projects/{project['projectId']}/backup"
        ids = {item["snapshotId"] for item in _data(client.get(f"{path}/samples"))}
        assert expired["snapshotId"] not in ids
        _data(client.post(path, json={"snapshotIds": [expired["snapshotId"]]}), 404)
        backup = _data(client.post(path, json={"snapshotIds": sorted(ids)}))["backup"]
        package = backup["projectPackage"]
        assert {item["sourceSnapshotId"] for item in package["samples"]} == ids
        for binding in [backup["draftBindings"], *package["versions"]]:
            assert set(binding["stageSnapshotRefs"].values()) | set(binding["contentPageSnapshotRefs"]) <= ids
        api_contract = json.loads((REPO_ROOT / "packages/api-contracts/openapi.json").read_text(encoding="utf-8"))
        assert _data(client.get("/openapi.json")) == api_contract


def test_cleanup_rechecks_bindings_tasks_policy_and_preview_scope(tmp_path):
    app = create_app(EngineConfig(data_dir=tmp_path, credential_backend="session_memory"))
    with TestClient(app, base_url=ORIGIN) as client:
        _auth(client)
        project, other = _create(client), _create(client)
        newly_bound, eligible, unsafe, _ = [_capture(client, project) for _ in range(4)]
        foreign, _ = [_capture(client, other) for _ in range(2)]
        _stamp(app.state.session_factory, (newly_bound, eligible, unsafe, foreign))
        paths = _paths(app, tmp_path, (newly_bound, eligible, unsafe, foreign))
        outside = tmp_path / "outside.html"
        outside.write_bytes(paths[unsafe["snapshotId"]].read_bytes())
        job_id = str(uuid.uuid4())
        with app.state.session_factory() as session:
            session.get(PageSnapshot, unsafe["snapshotId"]).rel_path = "../outside.html"
            session.add(Job(id=job_id, project_id=project["projectId"], operation="rule_repair", status="RUNNING"))
            session.commit()
        _settings(client, project, 14)
        active_plan = _preview(client, project)
        assert active_plan["eligibleCount"] == 0
        assert all("activeTasks" in item["reasons"] for item in active_plan["protectedSnapshots"])
        with app.state.session_factory() as session:
            session.get(Job, job_id).status = "SUCCEEDED"
            session.commit()

        plan = _preview(client, project)
        assert plan["eligibleCount"] == 2 and plan["unsafePathCount"] == 1
        assert _confirm(client, other, plan, 409)["error"]["code"] == "SNAPSHOT_CLEANUP_PREVIEW_REQUIRED"
        _settings(client, project, None)
        assert _confirm(client, project, plan)["removedSnapshotCount"] == 0
        assert paths[eligible["snapshotId"]].is_file()
        _settings(client, project, 14)
        assert _confirm(client, project, plan)["removedSnapshotCount"] == 0
        plan = _preview(client, project)

        # Move the draft binding after preview and create another expired candidate outside the plan.
        unplanned = _capture(client, project)
        _stamp(app.state.session_factory, (unplanned,))
        with app.state.session_factory() as session:
            source = session.get(SourceModel, project["sourceId"])
            source.draft_samples_json = json.dumps({"search": newly_bound["snapshotId"]})
            session.commit()

        result = _confirm(client, project, plan)
        assert result["removedSnapshotCount"] == 1 and result["skippedCount"] == 1
        _capture(client, project)
        assert _confirm(client, project, plan)["removedSnapshotCount"] == 0
        assert _snapshot_status(client, eligible) == 404
        for sample in (newly_bound, unplanned, foreign):
            assert _snapshot_status(client, sample) == 200
        assert outside.read_bytes() == paths[unsafe["snapshotId"]].read_bytes()


def test_cleanup_db_and_file_failure_retries_are_durable(tmp_path, monkeypatch):
    config = EngineConfig(data_dir=tmp_path, credential_backend="session_memory")
    app = create_app(config)
    with TestClient(app, base_url=ORIGIN) as client:
        _auth(client)
        project = _create(client)
        locked, removable, protected = [_capture(client, project) for _ in range(3)]
        _stamp(app.state.session_factory, (locked, removable, protected))
        _settings(client, project, 7)
        paths = _paths(app, tmp_path, (locked, removable, protected))
        plan = _preview(client, project)
        assert plan["eligibleCount"] == 2

        def fail_commit(_session):
            raise OperationalError("COMMIT", {}, RuntimeError("simulated database failure"))

        with monkeypatch.context() as patch:
            patch.setattr(Session, "commit", fail_commit)
            assert _confirm(client, project, plan, 500)["error"]["code"] == "SNAPSHOT_CLEANUP_DB_FAILED"
        assert all(path.is_file() for path in paths.values())
        assert _snapshot_status(client, locked) == _snapshot_status(client, removable) == 200

        original_unlink = Path.unlink

        def refuse_locked_file(path, *args, **kwargs):
            if path == paths[locked["snapshotId"]]:
                raise PermissionError("simulated file in use")
            return original_unlink(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", refuse_locked_file)
            result = _confirm(client, project, plan)
            assert result["removedSnapshotCount"] == 2 and result["pendingFileCount"] == 1
            assert result["releasedBytes"] == removable["byteSize"]
            assert _confirm(client, project, plan) == {
                "removedSnapshotCount": 0, "releasedBytes": 0, "skippedCount": 0, "pendingFileCount": 1,
            }
        assert paths[locked["snapshotId"]].is_file()
        assert not paths[removable["snapshotId"]].exists()
        assert _snapshot_status(client, locked) == 404
        assert _snapshot_status(client, protected) == 200
        with app.state.session_factory() as session:
            assert session.scalars(select(PendingSnapshotDeletion.snapshot_id)).all() == [locked["snapshotId"]]

    with TestClient(create_app(config), base_url=ORIGIN) as client:
        _auth(client)
        plan_after_restart = _preview(client, project)
        assert plan_after_restart["pendingFileCount"] == 1 and plan_after_restart["eligibleCount"] == 0
        locked_path = paths[locked["snapshotId"]]
        original = locked_path.read_bytes()
        replacement = b"unrelated file"
        locked_path.write_bytes(replacement)
        assert _confirm(client, project, plan_after_restart)["pendingFileCount"] == 1
        assert locked_path.read_bytes() == replacement
        locked_path.write_bytes(original)
        finished = _confirm(client, project, plan_after_restart)
        assert finished["releasedBytes"] == locked["byteSize"] and finished["pendingFileCount"] == 0
        assert not paths[locked["snapshotId"]].exists()
        assert _confirm(client, project, plan_after_restart)["releasedBytes"] == 0
        assert _snapshot_status(client, protected) == 200


def test_workbench_previews_and_confirms_retention_cleanup(tmp_path):
    assert (WEB_DIST_DIR / "index.html").is_file(), "Build Vue before this Playwright test."
    port = find_free_port()
    origin = f"http://127.0.0.1:{port}"
    app = create_app(EngineConfig(port=port, data_dir=tmp_path, web_dist_dir=WEB_DIST_DIR, credential_backend="session_memory"))
    with run_uvicorn_server(app, port=port), httpx.Client(base_url=origin) as client:
        _auth(client, origin)
        project = _create(client)
        expired, protected = [_capture(client, project) for _ in range(2)]
        _stamp(app.state.session_factory, (expired, protected))
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page()
            page.goto(f"{origin}/#/workbench?view=all&projectId={project['projectId']}")
            days = page.get_by_test_id("snapshot-retention-days")
            expect(days).to_have_value("")
            days.fill("10")
            with page.expect_response(lambda response: (
                response.request.method == "PUT" and response.url.endswith("/snapshot-retention") and response.ok
            )):
                page.get_by_test_id("save-snapshot-retention").click()
            page.reload()
            expect(days).to_have_value("10")

            page.get_by_test_id("preview-snapshot-cleanup").click()
            summary = page.get_by_test_id("snapshot-cleanup-preview")
            expect(summary).to_contain_text("可清理 1 份快照")
            expect(summary).to_contain_text("预计释放")
            summary.get_by_text("查看受保护快照及原因").click()
            expect(summary).to_contain_text("草稿绑定")
            assert _snapshot_status(client, expired) == 200
            page.get_by_test_id("confirm-snapshot-cleanup").click()
            expect(page.get_by_test_id("snapshot-cleanup-result")).to_contain_text("已移除 1 份快照记录")
            assert _snapshot_status(client, expired) == 404
            assert _snapshot_status(client, protected) == 200
            browser.close()
