"""P3-03: Transactional repair apply, reject, stale base/samples, concurrent/duplicate confirm, rollback, and 0005 migration."""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select, text

from local_engine.ai import MockProviderState, create_mock_provider_app
from local_engine.config import EngineConfig
from local_engine.db.models import PageSnapshot, Project, RuleSet, RuleSetProvenance, RuleSetSample, SourceModel, Website
from local_engine.db.session import create_session_factory, create_sqlite_engine, write_snapshot_atomic
from local_engine.main import create_app
from tests.helpers import FIXTURES_DIR, REPO_ROOT, find_free_port, run_uvicorn_server

P3_REPORT_ARTIFACT = REPO_ROOT / "tests" / "artifacts" / "p3_repair_before_after_report.json"


def _alembic_cfg(db_path: Path) -> Config:
    cfg = Config(str(REPO_ROOT / "apps" / "local-engine" / "alembic.ini"))
    cfg.set_main_option(
        "script_location",
        str(REPO_ROOT / "apps" / "local-engine" / "local_engine" / "db" / "migrations"),
    )
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    return cfg


async def _wait_job(client: httpx.AsyncClient, headers: dict[str, str], job_id: str) -> dict:
    async with client.stream("GET", f"/api/v1/jobs/{job_id}/events", headers=headers) as stream:
        async for _ in stream.aiter_text():
            pass
    return (await client.get(f"/api/v1/jobs/{job_id}", headers=headers)).json()


@pytest.mark.asyncio
async def test_p3_03_apply_reject_stale_duplicate_concurrent_and_rollback(tmp_path: Path) -> None:
    novel_dir = FIXTURES_DIR / "novel_site"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))

    rev_secret = "sk-p3-03-rev-secret"
    rep_secret = "sk-p3-03-rep-secret"
    rev_state = MockProviderState(expected_api_key=rev_secret, models=["mock-review-v1"])
    rep_state = MockProviderState(expected_api_key=rep_secret, models=["mock-repair-v1"])
    rev_port = find_free_port()
    rep_port = find_free_port()

    engine_port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=engine_port, data_dir=tmp_path / "p3-03-data"))
    base = f"http://127.0.0.1:{engine_port}"

    with (
        run_uvicorn_server(create_mock_provider_app(rev_state), host="127.0.0.1", port=rev_port),
        run_uvicorn_server(create_mock_provider_app(rep_state), host="127.0.0.1", port=rep_port),
        run_uvicorn_server(app, host="127.0.0.1", port=engine_port),
    ):
        async with httpx.AsyncClient(base_url=base, timeout=20.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            for pid_name, port_num, model_name, sec, task_name in (
                ("prov-rev", rev_port, "mock-review-v1", rev_secret, "rule_review"),
                ("prov-rep", rep_port, "mock-repair-v1", rep_secret, "rule_repair"),
            ):
                await client.post(
                    "/api/v1/ai/providers",
                    headers=headers,
                    json={
                        "providerId": pid_name,
                        "name": pid_name,
                        "endpoint": f"http://127.0.0.1:{port_num}",
                        "defaultModel": model_name,
                        "apiKey": sec,
                        "timeoutSeconds": 3.0,
                    },
                )
                await client.put(
                    f"/api/v1/ai/bindings/{task_name}",
                    headers=headers,
                    json={"providerId": pid_name, "model": model_name},
                )

            proj = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "P3 事务应用与回滚", "baseUrl": "https://fixture.example.test"},
            )
            pid = proj.json()["project"]["projectId"]
            wid = proj.json()["project"]["websiteId"]
            sid = proj.json()["project"]["sourceId"]
            rev = proj.json()["project"]["revision"]

            init_spec = json.loads(json.dumps(valid_spec))
            init_spec["id"] = sid
            rev = (
                await client.patch(
                    f"/api/v1/projects/{pid}",
                    headers=headers,
                    json={"expectedRevision": rev, "draftSpec": init_spec},
                )
            ).json()["project"]["revision"]

            orig_toc_snap_id = ""
            for st, url, fname in (
                ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
                ("detail", "https://fixture.example.test/book/1001.html", "detail.html"),
                ("toc", "https://fixture.example.test/book/1001/toc.html", "toc.html"),
                ("content", "https://fixture.example.test/book/1001/ch-1.html", "chapter1.html"),
            ):
                cap = (
                    await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={
                            "stage": st,
                            "mode": "manual",
                            "pageUrl": url,
                            "html": (novel_dir / fname).read_text(encoding="utf-8"),
                            "expectedRevision": rev,
                        },
                    )
                ).json()
                rev = cap["projectRevision"]
                if st == "toc":
                    orig_toc_snap_id = cap["snapshot"]["snapshotId"]

            # Save v1 with original toc.html snapshot
            v1 = (
                await client.post(
                    f"/api/v1/sources/{sid}/versions",
                    headers=headers,
                    json={"expectedRevision": rev, "origin": "manual", "changeSummary": "初始可用版本 v1"},
                )
            ).json()
            v1_id = v1["versionId"]
            rev += 1

            # Capture changed TOC -> 4-stage chain fails (before_report)
            cap_changed = (
                await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={
                        "stage": "toc",
                        "mode": "manual",
                        "pageUrl": "https://fixture.example.test/book/1001/toc.html",
                        "html": (novel_dir / "toc_changed.html").read_text(encoding="utf-8"),
                        "expectedRevision": rev,
                    },
                )
            ).json()
            rev = cap_changed["projectRevision"]
            changed_toc_snap_id = cap_changed["snapshot"]["snapshotId"]

            before_assertions = {"expectedBookTitle": "星海漫游指南"}
            before_report = (
                await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid, "keyword": "星海", "assertions": before_assertions},
                )
            ).json()
            assert before_report["ok"] is False

            # Run review
            rev_pre = (
                await client.post(
                    "/api/v1/repairs/preview-payload",
                    headers=headers,
                    json={"projectId": pid, "task": "rule_review", "triggerKind": "chain_test", "testRunId": before_report["runId"]},
                )
            ).json()
            rev_job = await _wait_job(
                client,
                headers,
                (
                    await client.post(
                        "/api/v1/repairs/jobs",
                        headers=headers,
                        json={
                            "projectId": pid,
                            "task": "rule_review",
                            "triggerKind": "chain_test",
                            "testRunId": before_report["runId"],
                            "userConfirmedSend": True,
                            "previewToken": rev_pre["previewToken"],
                            "idempotencyKey": "p303-review-1",
                        },
                    )
                ).json()["jobId"],
            )
            review_id = rev_job["result"]["repairId"]
            review_detail = (await client.get(f"/api/v1/repairs/{review_id}", headers=headers)).json()

            async def _gen_repair(scenario_name: str, idem: str, *, run_id: str | None = None) -> dict:
                target_run_id = run_id or before_report["runId"]
                rep_state.repair_scenario = scenario_name
                pre = (
                    await client.post(
                        "/api/v1/repairs/preview-payload",
                        headers=headers,
                        json={
                            "projectId": pid,
                            "task": "rule_repair",
                            "triggerKind": "chain_test",
                            "testRunId": target_run_id,
                            "reviewRunId": review_id,
                        },
                    )
                ).json()
                done = await _wait_job(
                    client,
                    headers,
                    (
                        await client.post(
                            "/api/v1/repairs/jobs",
                            headers=headers,
                            json={
                                "projectId": pid,
                                "task": "rule_repair",
                                "triggerKind": "chain_test",
                                "testRunId": target_run_id,
                                "reviewRunId": review_id,
                                "userConfirmedSend": True,
                                "previewToken": pre["previewToken"],
                                "idempotencyKey": idem,
                            },
                        )
                    ).json()["jobId"],
                )
                return (await client.get(f"/api/v1/repairs/{done['result']['repairId']}", headers=headers)).json()

            # 1. Retest-failed candidate cannot be applied
            cand_fail = await _gen_repair("repair_retest_fail", "p303-rep-fail")
            assert cand_fail["status"] == "RETEST_FAILED"
            apply_fail = await client.post(
                f"/api/v1/repairs/{cand_fail['repairId']}/apply",
                headers=headers,
                json={"expectedRevision": rev},
            )
            assert apply_fail.status_code == 422
            assert apply_fail.json()["error"]["code"] == "REPAIR_RETEST_FAILED"

            # 2. Reject/discard candidate preserves draft & v1
            cand_reject = await _gen_repair("valid", "p303-rep-reject")
            assert cand_reject["status"] == "REVIEW_REQUIRED"
            disc_resp = await client.post(f"/api/v1/repairs/{cand_reject['repairId']}/discard", headers=headers)
            assert disc_resp.status_code == 200 and disc_resp.json()["status"] == "DISCARDED"
            proj_after_reject = (await client.get(f"/api/v1/projects/{pid}", headers=headers)).json()
            assert proj_after_reject["project"]["revision"] == rev
            assert proj_after_reject["draftSpec"]["toc"]["listSelector"] == "#chapter-list > li > a"
            assert len(proj_after_reject["versions"]) == 1

            # 3. Generate valid candidate A & another candidate S (for stale test after A is applied)
            cand_a = await _gen_repair("valid", "p303-rep-a")
            cand_s = await _gen_repair("valid", "p303-rep-s")
            assert cand_a["status"] == "REVIEW_REQUIRED" and cand_s["status"] == "REVIEW_REQUIRED"

            # Concurrent double-confirm on cand_a: exactly ONE succeeds, the other gets 409!
            r1, r2 = await asyncio.gather(
                client.post(
                    f"/api/v1/repairs/{cand_a['repairId']}/apply",
                    headers=headers,
                    json={"expectedRevision": rev, "changeSummary": "修复改版目录选择器"},
                ),
                client.post(
                    f"/api/v1/repairs/{cand_a['repairId']}/apply",
                    headers=headers,
                    json={"expectedRevision": rev, "changeSummary": "重复并发确认"},
                ),
            )
            statuses = sorted([r1.status_code, r2.status_code])
            assert statuses == [200, 409], f"Expected [200, 409], got {[r1.text, r2.text]}"
            ok_apply = r1 if r1.status_code == 200 else r2
            conflict_apply = r2 if r1.status_code == 200 else r1
            assert conflict_apply.json()["error"]["code"] in (
                "REPAIR_ALREADY_RESOLVED",
                "REPAIR_STALE_BASE_REVISION",
                "REVISION_CONFLICT",
            )

            v2 = ok_apply.json()["appliedVersion"]
            v2_id = v2["versionId"]
            assert v2["version"] == 2
            assert v2["origin"] == "ai_repair"
            assert v2["sourceRepairId"] == cand_a["repairId"]
            assert v2["sampleRefs"]["toc"]["snapshotId"] == changed_toc_snap_id
            rev = ok_apply.json()["project"]["project"]["revision"]

            # Sequential duplicate confirm on cand_a -> 409 REPAIR_ALREADY_RESOLVED
            dup_apply = await client.post(
                f"/api/v1/repairs/{cand_a['repairId']}/apply",
                headers=headers,
                json={"expectedRevision": rev},
            )
            assert dup_apply.status_code == 409
            assert dup_apply.json()["error"]["code"] == "REPAIR_ALREADY_RESOLVED"

            # Stale candidate S (generated at old revision before v2) -> 409 REPAIR_STALE_BASE_REVISION
            stale_apply = await client.post(
                f"/api/v1/repairs/{cand_s['repairId']}/apply",
                headers=headers,
                json={"expectedRevision": rev},
            )
            assert stale_apply.status_code == 409
            assert stale_apply.json()["error"]["code"] == "REPAIR_STALE_BASE_REVISION"

            # Run 4-stage chain test after repair (after_report)
            after_report = (
                await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid, "keyword": "星海", "assertions": before_assertions},
                )
            ).json()
            assert after_report["ok"] is True
            assert after_report["stageSnapshotIds"]["toc"] == changed_toc_snap_id

            # Concurrent manual edit race + snapshot integrity verification on apply
            broken_again_spec = json.loads(json.dumps(v2["spec"]))
            broken_again_spec["toc"]["listSelector"] = "#chapter-list > li > a"
            rev = (
                await client.patch(
                    f"/api/v1/projects/{pid}",
                    headers=headers,
                    json={"expectedRevision": rev, "draftSpec": broken_again_spec},
                )
            ).json()["project"]["revision"]
            fail_run_2 = (
                await client.post("/api/v1/tests/runs", headers=headers, json={"projectId": pid, "keyword": "星海"})
            ).json()
            assert fail_run_2["ok"] is False

            cand_edit_race = await _gen_repair("valid", "p303-rep-race", run_id=fail_run_2["runId"])
            assert cand_edit_race["status"] == "REVIEW_REQUIRED"

            # Concurrent manual edit advances revision -> applying stale cand_edit_race must fail with 409 & preserve manual edit
            edited_spec = json.loads(json.dumps(v2["spec"]))
            edited_spec["name"] = "手工修改后名称"
            manual_edit = (
                await client.patch(
                    f"/api/v1/projects/{pid}",
                    headers=headers,
                    json={"expectedRevision": rev, "name": "手工修改后名称", "draftSpec": edited_spec},
                )
            ).json()
            rev = manual_edit["project"]["revision"]

            race_apply = await client.post(
                f"/api/v1/repairs/{cand_edit_race['repairId']}/apply",
                headers=headers,
                json={"expectedRevision": rev},
            )
            assert race_apply.status_code == 409
            assert race_apply.json()["error"]["code"] == "REPAIR_STALE_BASE_REVISION"
            proj_preserved = (await client.get(f"/api/v1/projects/{pid}", headers=headers)).json()
            assert proj_preserved["draftSpec"]["name"] == "手工修改后名称"
            assert len(proj_preserved["versions"]) == 2

            # Sample integrity check during apply: corrupt/remove bound snapshot file on disk -> 422 SNAPSHOT_UNAVAILABLE & full rollback
            rev = (
                await client.patch(
                    f"/api/v1/projects/{pid}",
                    headers=headers,
                    json={"expectedRevision": rev, "draftSpec": broken_again_spec},
                )
            ).json()["project"]["revision"]
            fail_run_3 = (
                await client.post("/api/v1/tests/runs", headers=headers, json={"projectId": pid, "keyword": "星海"})
            ).json()
            cand_tamper = await _gen_repair("valid", "p303-rep-tamper", run_id=fail_run_3["runId"])
            assert cand_tamper["status"] == "REVIEW_REQUIRED"

            with app.state.session_factory() as db_sess:
                snap_row = db_sess.get(PageSnapshot, changed_toc_snap_id)
                assert snap_row is not None
                snap_file = (tmp_path / "p3-03-data" / "snapshots" / snap_row.rel_path).resolve()
            original_snap_bytes = snap_file.read_bytes()
            try:
                snap_file.write_bytes(b"<html>corrupted</html>")
                tamper_apply = await client.post(
                    f"/api/v1/repairs/{cand_tamper['repairId']}/apply",
                    headers=headers,
                    json={"expectedRevision": rev},
                )
                assert tamper_apply.status_code == 422
                assert tamper_apply.json()["error"]["code"] == "SNAPSHOT_UNAVAILABLE"
                after_tamper_proj = (await client.get(f"/api/v1/projects/{pid}", headers=headers)).json()
                assert after_tamper_proj["project"]["revision"] == rev
                assert len(after_tamper_proj["versions"]) == 2
                cand_tamper_now = (await client.get(f"/api/v1/repairs/{cand_tamper['repairId']}", headers=headers)).json()
                assert cand_tamper_now["status"] == "REVIEW_REQUIRED"
            finally:
                snap_file.write_bytes(original_snap_bytes)

            # 4. Rollback to v1 -> creates immutable v3 (origin="rollback"), restores v1 spec & original toc.html snapshot!
            rb_resp = await client.post(
                f"/api/v1/sources/{sid}/versions/{v1_id}/rollback",
                headers=headers,
                json={"expectedRevision": rev, "expectedCurrentVersionId": v2_id, "reason": "验证回滚恢复 v1"},
            )
            assert rb_resp.status_code == 200
            rb_data = rb_resp.json()
            v3 = rb_data["createdVersion"]
            assert v3["version"] == 3
            assert v3["origin"] == "rollback"
            assert v3["parentVersionId"] == v2_id
            assert v3["restoredFromVersionId"] == v1_id
            assert v3["restoredFromVersion"] == 1
            assert v3["sampleRefs"]["toc"]["snapshotId"] == orig_toc_snap_id
            assert v3["spec"]["toc"]["listSelector"] == "#chapter-list > li > a"

            # 4-stage chain test on rolled-back draft (with restored original toc.html snapshot) passes!
            rb_chain = (
                await client.post("/api/v1/tests/runs", headers=headers, json={"projectId": pid, "keyword": "星海"})
            ).json()
            assert rb_chain["ok"] is True
            assert rb_chain["stageSnapshotIds"]["toc"] == orig_toc_snap_id

            versions_history = (await client.get(f"/api/v1/sources/{sid}/versions", headers=headers)).json()
            assert [v["version"] for v in versions_history] == [3, 2, 1]

            calls_history = (await client.get(f"/api/v1/projects/{pid}/model-calls", headers=headers)).json()
            report_payload = {
                "beforeTestReport": {
                    "runId": before_report["runId"],
                    "ok": before_report["ok"],
                    "keyword": before_report["keyword"],
                    "assertions": before_report["assertions"],
                    "tocStage": before_report["stages"]["toc"],
                    "diagnostics": before_report["diagnostics"],
                },
                "reviewReport": {
                    "repairId": review_detail["repairId"],
                    "model": review_detail["model"],
                    "summary": review_detail["reviewSummary"],
                    "findings": review_detail["reviewFindings"],
                    "suspectedFields": review_detail["suspectedFields"],
                },
                "repairCandidate": {
                    "repairId": cand_a["repairId"],
                    "model": cand_a["model"],
                    "keyword": cand_a["keyword"],
                    "assertions": cand_a["assertions"],
                    "boundSampleRefs": cand_a["boundSampleRefs"],
                    "patches": cand_a["patches"],
                    "diff": cand_a["diff"],
                    "rationale": cand_a["rationale"],
                    "uncertainties": cand_a["uncertainties"],
                    "retestReport": cand_a["retestReport"],
                },
                "afterTestReport": {
                    "runId": after_report["runId"],
                    "ok": after_report["ok"],
                    "keyword": after_report["keyword"],
                    "assertions": after_report["assertions"],
                    "tocStage": after_report["stages"]["toc"],
                    "stageSnapshotIds": after_report["stageSnapshotIds"],
                },
                "rollbackTestReport": {
                    "runId": rb_chain["runId"],
                    "ok": rb_chain["ok"],
                    "stageSnapshotIds": rb_chain["stageSnapshotIds"],
                },
                "versionHistory": [
                    {
                        "version": v["version"],
                        "versionId": v["versionId"],
                        "parentVersionId": v["parentVersionId"],
                        "origin": v["origin"],
                        "sourceRepairId": v["sourceRepairId"],
                        "restoredFromVersionId": v["restoredFromVersionId"],
                        "restoredFromVersion": v["restoredFromVersion"],
                        "changeSummary": v["changeSummary"],
                        "tocSnapshotId": v["sampleRefs"]["toc"]["snapshotId"],
                    }
                    for v in versions_history
                ],
                "modelUsageSummary": calls_history["summary"],
            }
            raw_report = json.dumps(report_payload, ensure_ascii=False, indent=2) + "\n"
            assert rev_secret not in raw_report and rep_secret not in raw_report
            P3_REPORT_ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
            P3_REPORT_ARTIFACT.write_text(raw_report, encoding="utf-8")


@pytest.mark.asyncio
async def test_p3_03_legacy_migrations_to_0005(tmp_path: Path) -> None:
    # 1. Upgrade legacy_v0001_sample.db -> head (0005)
    legacy_dir = tmp_path / "legacy-v1-0005"
    db_dir = legacy_dir / "db"
    db_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(FIXTURES_DIR / "db" / "legacy_v0001_sample.db", db_dir / "studio.db")

    port1 = find_free_port()
    app1 = create_app(EngineConfig(host="127.0.0.1", port=port1, data_dir=legacy_dir))
    with run_uvicorn_server(app1, host="127.0.0.1", port=port1):
        inspector = inspect(app1.state.db_engine)
        assert {"repair_runs", "rule_set_provenance"}.issubset(set(inspector.get_table_names()))

    # 2. Upgrade P2 (0004) DB -> head (0005), verify project opens & rule_set_provenance immutable trigger works
    p2_dir = tmp_path / "p2-0004-0005"
    p2_db = p2_dir / "db" / "studio.db"
    p2_db.parent.mkdir(parents=True, exist_ok=True)
    command.upgrade(_alembic_cfg(p2_db), "0004_p2_jobs_and_events")

    p2_engine = create_sqlite_engine(p2_db)
    P2Session = create_session_factory(p2_engine)
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    with P2Session() as s:
        s.add(Project(id="proj-p2-mig", name="P2 Migrated", kind="novel", revision=1))
        s.flush()
        s.execute(
            text(
                "INSERT INTO websites (id, project_id, base_url, fetch_strategy, created_at) "
                "VALUES (:id, :project_id, :base_url, :fetch_strategy, CURRENT_TIMESTAMP)"
            ),
            {
                "id": "site-p2-mig",
                "project_id": "proj-p2-mig",
                "base_url": "https://fixture.example.test",
                "fetch_strategy": "http",
            },
        )
        src_id = "11111111-2222-4333-8444-555555555555"
        s.add(
            SourceModel(
                id=src_id,
                project_id="proj-p2-mig",
                website_id="site-p2-mig",
                current_version_id="rs-p2-1",
                draft_spec_json=json.dumps(valid_spec, ensure_ascii=False),
                draft_samples_json="{}",
            )
        )
        s.add(
            RuleSet(
                id="rs-p2-1",
                source_id=src_id,
                version=1,
                schema_version=1,
                spec_json=json.dumps(valid_spec, ensure_ascii=False),
                origin="manual",
            )
        )
        s.commit()
    p2_engine.dispose()

    port2 = find_free_port()
    app2 = create_app(EngineConfig(host="127.0.0.1", port=port2, data_dir=p2_dir))
    base2 = f"http://127.0.0.1:{port2}"
    with run_uvicorn_server(app2, host="127.0.0.1", port=port2):
        async with httpx.AsyncClient(base_url=base2) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base2})
            headers = {"Origin": base2, "Authorization": f"Bearer {sess.json()['token']}"}
            detail = await client.get("/api/v1/projects/proj-p2-mig", headers=headers)
            assert detail.status_code == 200
            assert detail.json()["repairs"] == []

            # Rollback endpoint works on migrated v1 (creating v2 rollback provenance)
            rb = await client.post(
                "/api/v1/sources/11111111-2222-4333-8444-555555555555/versions/rs-p2-1/rollback",
                headers=headers,
                json={"expectedRevision": 1, "expectedCurrentVersionId": "rs-p2-1"},
            )
            assert rb.status_code == 200
            new_v2_id = rb.json()["createdVersion"]["versionId"]

            # Verify rule_set_provenance immutability trigger aborts UPDATE
            with sqlite3.connect(p2_db) as conn:
                with pytest.raises(sqlite3.DatabaseError, match="immutable"):
                    conn.execute("UPDATE rule_set_provenance SET change_summary = 'tampered' WHERE rule_set_id = ?", (new_v2_id,))
