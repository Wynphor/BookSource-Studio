"""P1-02: Persistence across restarts, immutable versions, stale test tracking, concurrency, and failure/retry consistency."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect

from local_engine.config import EngineConfig
from local_engine.db.models import PageSnapshot, Project, RuleSet
from local_engine.db.session import create_session_factory, create_sqlite_engine
from local_engine.main import create_app
from tests.helpers import FIXTURES_DIR, REPO_ROOT, find_free_port, run_uvicorn_server


def _alembic_cfg(db_path: Path) -> Config:
    cfg = Config(str(REPO_ROOT / "apps" / "local-engine" / "alembic.ini"))
    cfg.set_main_option(
        "script_location",
        str(REPO_ROOT / "apps" / "local-engine" / "local_engine" / "db" / "migrations"),
    )
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    return cfg


def test_p1_02_migration_0003_and_immutable_rule_sets_trigger(tmp_path: Path) -> None:
    legacy_copy = tmp_path / "legacy_p1_upgrade.db"
    shutil.copy2(FIXTURES_DIR / "db" / "legacy_v0001_sample.db", legacy_copy)
    command.upgrade(_alembic_cfg(legacy_copy), "head")

    engine = create_sqlite_engine(legacy_copy)
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert {
        "projects",
        "websites",
        "source_models",
        "rule_sets",
        "page_snapshots",
        "rule_set_samples",
        "test_runs",
        "test_results",
        "exports",
        "ai_providers",
        "model_bindings",
        "model_calls",
        "rule_candidates",
    }.issubset(tables)

    SessionLocal = create_session_factory(engine)
    with SessionLocal() as session:
        proj = session.get(Project, "proj-legacy-1")
        snap = session.get(PageSnapshot, "snap-legacy-1")
        rs = session.get(RuleSet, "rs-legacy-1")
        assert proj is not None and proj.name == "Legacy Novel Project"
        assert snap is not None and snap.input_kind == "manual"
        assert rs is not None and rs.version == 1
    engine.dispose()

    # Verify SQLite trigger prevents mutating committed rule_sets rows
    conn = sqlite3.connect(legacy_copy)
    try:
        with pytest.raises(sqlite3.DatabaseError, match="immutable"):
            conn.execute("UPDATE rule_sets SET spec_json = '{}' WHERE id = 'rs-legacy-1'")
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_p1_02_restart_persistence_stale_status_and_concurrency_conflicts(tmp_path: Path) -> None:
    data_dir = tmp_path / "studio-data"
    novel_dir = FIXTURES_DIR / "novel_site"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))

    port1 = find_free_port()
    app1 = create_app(EngineConfig(host="127.0.0.1", port=port1, data_dir=data_dir))
    base1 = f"http://127.0.0.1:{port1}"

    with run_uvicorn_server(app1, host="127.0.0.1", port=port1):
        async with httpx.AsyncClient(base_url=base1) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base1})
            headers = {"Origin": base1, "Authorization": f"Bearer {sess.json()['token']}"}

            created = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "Persistence Novel", "baseUrl": "https://fixture.example.test", "initialSpec": valid_spec},
            )
            assert created.status_code == 201
            detail = created.json()
            project_id = detail["project"]["projectId"]
            website_id = detail["project"]["websiteId"]
            source_id = detail["project"]["sourceId"]
            rev = detail["project"]["revision"]
            assert detail["project"]["verificationStatus"] == "UNTESTED"

            stage_inputs = [
                ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
                ("detail", "https://fixture.example.test/book/1001.html", "detail.html"),
                ("toc", "https://fixture.example.test/book/1001/toc.html", "toc.html"),
                ("content", "https://fixture.example.test/book/1001/ch-1.html", "chapter1.html"),
            ]
            for st, url, fname in stage_inputs:
                cap = await client.post(
                    f"/api/v1/websites/{website_id}/capture",
                    headers=headers,
                    json={
                        "stage": st,
                        "mode": "manual",
                        "pageUrl": url,
                        "html": (novel_dir / fname).read_text(encoding="utf-8"),
                        "expectedRevision": rev,
                    },
                )
                assert cap.status_code == 200, cap.text
                rev = cap.json()["projectRevision"]

            # Run 4-stage chain test -> PASSED
            run1 = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": project_id, "keyword": "星海"},
            )
            assert run1.status_code == 200, run1.text
            assert run1.json()["ok"] is True
            assert run1.json()["isStale"] is False

            # Save immutable version v1
            v1_resp = await client.post(
                f"/api/v1/sources/{source_id}/versions",
                headers=headers,
                json={"expectedRevision": rev, "expectedParentVersionId": None, "origin": "manual"},
            )
            assert v1_resp.status_code == 201, v1_resp.text
            v1_id = v1_resp.json()["versionId"]
            rev += 1

            # Edit draft rule -> marks old test run STALE (SPEC_CHANGED) while old run remains readable
            edited_spec = json.loads(json.dumps(valid_spec))
            edited_spec["id"] = source_id
            edited_spec["name"] = "Persistence Novel Edited"
            patch_ok = await client.patch(
                f"/api/v1/projects/{project_id}",
                headers=headers,
                json={"expectedRevision": rev, "name": "Persistence Novel Edited", "draftSpec": edited_spec},
            )
            assert patch_ok.status_code == 200
            assert patch_ok.json()["project"]["verificationStatus"] == "STALE"
            assert patch_ok.json()["latestTestRun"]["isStale"] is True
            assert "SPEC_CHANGED" in patch_ok.json()["latestTestRun"]["staleReasons"]
            rev = patch_ok.json()["project"]["revision"]

            # Concurrent PATCH with stale revision -> 409 REVISION_CONFLICT
            stale_patch = await client.patch(
                f"/api/v1/projects/{project_id}",
                headers=headers,
                json={"expectedRevision": rev - 1, "name": "Stale Overwrite"},
            )
            assert stale_patch.status_code == 409
            assert stale_patch.json()["error"]["code"] == "REVISION_CONFLICT"

            # Re-run test and save v2, plus concurrent version conflict check
            run2 = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": project_id, "keyword": "星海"},
            )
            assert run2.status_code == 200 and run2.json()["ok"] is True

            v2_resp = await client.post(
                f"/api/v1/sources/{source_id}/versions",
                headers=headers,
                json={"expectedRevision": rev, "expectedParentVersionId": v1_id, "origin": "manual"},
            )
            assert v2_resp.status_code == 201
            assert v2_resp.json()["version"] == 2
            assert v2_resp.json()["parentVersionId"] == v1_id
            rev += 1

            stale_ver = await client.post(
                f"/api/v1/sources/{source_id}/versions",
                headers=headers,
                json={"expectedParentVersionId": v1_id, "origin": "manual"},
            )
            assert stale_ver.status_code == 409
            assert stale_ver.json()["error"]["code"] == "VERSION_CONFLICT"

            cap_toc2 = await client.post(
                f"/api/v1/websites/{website_id}/capture",
                headers=headers,
                json={
                    "stage": "toc",
                    "mode": "manual",
                    "pageUrl": "https://fixture.example.test/book/1001/toc.html",
                    "html": (novel_dir / "toc.html").read_text(encoding="utf-8") + "\n<!-- updated -->",
                    "expectedRevision": rev,
                },
            )
            assert cap_toc2.status_code == 200
            assert cap_toc2.json()["verificationStatus"] == "STALE"
            rev = cap_toc2.json()["projectRevision"]

            # Regression 4: Replace content sample with new HTML; v1 test MUST still use v1-bound old content snapshot,
            # while draft test MUST use the new content snapshot, and reports clearly tag target + snapshot IDs.
            v1_detail = await client.get(f"/api/v1/projects/{project_id}", headers=headers)
            v1_entry = [v for v in v1_detail.json()["versions"] if v["version"] == 1][0]
            old_content_snap_id = v1_entry["sampleRefs"]["content"]["snapshotId"]

            new_content_html = (
                "<!doctype html><html><body><article id='chapter'>"
                "<h1 class='chapter-heading'>新版第一章</h1>"
                "<div id='chapter-content'><p>新版第二卷第一章正文内容</p></div>"
                "</article></body></html>"
            )
            cap_content2 = await client.post(
                f"/api/v1/websites/{website_id}/capture",
                headers=headers,
                json={
                    "stage": "content",
                    "mode": "manual",
                    "pageUrl": "https://fixture.example.test/book/1001/ch-1.html",
                    "html": new_content_html,
                    "expectedRevision": rev,
                },
            )
            assert cap_content2.status_code == 200
            new_content_snap_id = cap_content2.json()["snapshot"]["snapshotId"]
            assert new_content_snap_id != old_content_snap_id

            run_v1 = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": project_id, "ruleSetId": v1_id, "keyword": "星海"},
            )
            assert run_v1.status_code == 200, run_v1.text
            run_v1_data = run_v1.json()
            assert run_v1_data["targetKind"] == "version"
            assert run_v1_data["targetVersionNumber"] == 1
            assert run_v1_data["stageSnapshotIds"]["content"] == old_content_snap_id
            assert run_v1_data["stages"]["content"]["snapshotId"] == old_content_snap_id
            assert "木卫二监听站" in run_v1_data["stages"]["content"]["extracted"]["body"]

            run_draft = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": project_id, "keyword": "星海"},
            )
            assert run_draft.status_code == 200, run_draft.text
            run_draft_data = run_draft.json()
            assert run_draft_data["targetKind"] == "draft"
            assert run_draft_data["targetVersionNumber"] is None
            assert run_draft_data["stageSnapshotIds"]["content"] == new_content_snap_id
            assert run_draft_data["stages"]["content"]["snapshotId"] == new_content_snap_id
            assert "新版第二卷第一章正文内容" in run_draft_data["stages"]["content"]["extracted"]["body"]

            # Missing bound sample on version -> 422 VERSION_MISSING_BOUND_SAMPLES
            empty_proj = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "Incomplete Version Project", "baseUrl": "https://fixture.example.test", "initialSpec": valid_spec},
            )
            empty_sid = empty_proj.json()["project"]["sourceId"]
            empty_pid = empty_proj.json()["project"]["projectId"]
            incomplete_ver = await client.post(
                f"/api/v1/sources/{empty_sid}/versions",
                headers=headers,
                json={"expectedRevision": 1, "origin": "manual"},
            )
            assert incomplete_ver.status_code == 201
            missing_bound_run = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": empty_pid, "ruleSetId": incomplete_ver.json()["versionId"], "keyword": "星海"},
            )
            assert missing_bound_run.status_code == 422
            assert missing_bound_run.json()["error"]["code"] == "VERSION_MISSING_BOUND_SAMPLES"
            assert missing_bound_run.json()["error"]["fieldPath"] == "ruleSet.samples.search"

            # Unavailable snapshot file on disk for v1 -> 422 VERSION_SNAPSHOT_UNAVAILABLE
            old_snap_file = next((data_dir / "snapshots").rglob(f"*{old_content_snap_id}.html"))
            old_snap_file.unlink()
            unavail_run = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": project_id, "ruleSetId": v1_id, "keyword": "星海"},
            )
            assert unavail_run.status_code == 422
            assert unavail_run.json()["error"]["code"] == "VERSION_SNAPSHOT_UNAVAILABLE"
            assert unavail_run.json()["error"]["fieldPath"] == "ruleSet.samples.content"

    # Restart simulation: brand new FastAPI app on same data_dir
    port2 = find_free_port()
    app2 = create_app(EngineConfig(host="127.0.0.1", port=port2, data_dir=data_dir))
    base2 = f"http://127.0.0.1:{port2}"
    with run_uvicorn_server(app2, host="127.0.0.1", port=port2):
        async with httpx.AsyncClient(base_url=base2) as client2:
            sess2 = await client2.post("/api/v1/system/local-session", headers={"Origin": base2})
            headers2 = {"Origin": base2, "Authorization": f"Bearer {sess2.json()['token']}"}

            listing = await client2.get("/api/v1/projects", headers=headers2)
            assert listing.status_code == 200
            assert len(listing.json()) == 2
            assert any(item["projectId"] == project_id for item in listing.json())

            reopened = await client2.get(f"/api/v1/projects/{project_id}", headers=headers2)
            assert reopened.status_code == 200
            body = reopened.json()
            assert body["project"]["name"] == "Persistence Novel Edited"
            assert body["project"]["verificationStatus"] == "PASSED"
            assert body["latestTestRun"]["targetKind"] == "draft"
            assert len(body["versions"]) == 2
            assert body["versions"][0]["version"] == 2
            assert body["versions"][1]["version"] == 1
            # Immutable v1 kept original name while v2 has edited name
            assert body["versions"][1]["spec"]["name"] == "示例小说站"
            assert body["versions"][0]["spec"]["name"] == "Persistence Novel Edited"


@pytest.mark.asyncio
async def test_p1_02_save_failure_rollback_and_retry_consistency(tmp_path: Path) -> None:
    data_dir = tmp_path / "retry-data"
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=data_dir))
    base = f"http://127.0.0.1:{port}"

    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=base) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            created = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "Retry Consistency", "baseUrl": "https://fixture.example.test"},
            )
            detail = created.json()
            project_id = detail["project"]["projectId"]
            website_id = detail["project"]["websiteId"]
            source_id = detail["project"]["sourceId"]
            rev = detail["project"]["revision"]

            # Inject transient DB commit failure during snapshot capture
            orig_factory = app.state.workbench_service._session_factory

            class _FailingSessionProxy:
                def __init__(self, inner) -> None:
                    self._inner = inner

                def __enter__(self):
                    self._inner.__enter__()
                    return self

                def __exit__(self, exc_type, exc, tb):
                    return self._inner.__exit__(exc_type, exc, tb)

                def __getattr__(self, name):
                    return getattr(self._inner, name)

                def commit(self):
                    raise RuntimeError("Simulated SQLite write failure")

            app.state.workbench_service._session_factory = lambda: _FailingSessionProxy(orig_factory())
            try:
                fail_cap = await client.post(
                    f"/api/v1/websites/{website_id}/capture",
                    headers=headers,
                    json={
                        "stage": "search",
                        "mode": "manual",
                        "pageUrl": "https://fixture.example.test/search?q=x",
                        "html": "<html><body><div class='book-card'></div></body></html>",
                        "expectedRevision": rev,
                    },
                )
                assert fail_cap.status_code == 500
            finally:
                app.state.workbench_service._session_factory = orig_factory

            # Verify zero orphan snapshot files & unchanged revision
            snap_files = list((data_dir / "snapshots").rglob("*.html"))
            assert snap_files == [], f"Orphan snapshot file leaked after failed commit: {snap_files}"
            after_fail = await client.get(f"/api/v1/projects/{project_id}", headers=headers)
            assert after_fail.json()["project"]["revision"] == rev
            assert after_fail.json()["stageSnapshots"] == {}

            # Retry exact same capture -> succeeds cleanly
            retry_cap = await client.post(
                f"/api/v1/websites/{website_id}/capture",
                headers=headers,
                json={
                    "stage": "search",
                    "mode": "manual",
                    "pageUrl": "https://fixture.example.test/search?q=x",
                    "html": "<html><body><div class='book-card'></div></body></html>",
                    "expectedRevision": rev,
                },
            )
            assert retry_cap.status_code == 200
            rev = retry_cap.json()["projectRevision"]
            assert len(list((data_dir / "snapshots").rglob("*.html"))) == 1

            # Inject failure during version save & verify rollback + retry
            app.state.workbench_service._session_factory = lambda: _FailingSessionProxy(orig_factory())
            try:
                fail_ver = await client.post(
                    f"/api/v1/sources/{source_id}/versions",
                    headers=headers,
                    json={"expectedRevision": rev, "origin": "manual"},
                )
                assert fail_ver.status_code == 500
            finally:
                app.state.workbench_service._session_factory = orig_factory

            after_ver_fail = await client.get(f"/api/v1/projects/{project_id}", headers=headers)
            assert after_ver_fail.json()["project"]["revision"] == rev
            assert after_ver_fail.json()["versions"] == []

            retry_ver = await client.post(
                f"/api/v1/sources/{source_id}/versions",
                headers=headers,
                json={"expectedRevision": rev, "origin": "manual"},
            )
            assert retry_ver.status_code == 201
            assert retry_ver.json()["version"] == 1
