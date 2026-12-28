"""Cloud-04: End-to-end novel pipeline via Worker concurrency, idempotency, crash recovery, cancel race, and dual export."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from adapters.base import build_default_registry
from cloud_api.config import CloudConfig
from cloud_api.db.models import CloudJob, CloudJobEvent, CloudTestResult, CloudTestRun
from cloud_api.main import create_cloud_app
from cloud_api.sqlite_exporter import export_sqlite_to_package
from cloud_api.worker import CloudWorker, WorkerSimulatedCrashError
from core.source_spec import SourceSpec
from local_engine.db.models import (
    ContentPageAlias,
    PageSnapshot,
    Project,
    RuleSet,
    RuleSetContentPage,
    RuleSetSample,
    SourceModel,
    Website,
)
from local_engine.db.session import (
    create_session_factory as create_sqlite_session_factory,
    create_sqlite_engine,
    run_migrations as run_sqlite_migrations,
    write_snapshot_atomic,
)
from tests.helpers import FIXTURES_DIR, REPO_ROOT

WORKER_E2E_ARTIFACT = REPO_ROOT / "tests" / "artifacts" / "p4_cloud_worker_e2e_report.json"


def _create_same_page_sqlite_fixture(tmp_path: Path) -> tuple[Path, Path, dict]:
    db_path = tmp_path / "local-export" / "db" / "studio.db"
    snaps_dir = tmp_path / "local-export" / "snapshots"
    run_sqlite_migrations(db_path)
    engine = create_sqlite_engine(db_path)
    sf = create_sqlite_session_factory(engine)

    spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json").read_text(encoding="utf-8"))
    sp_dir = FIXTURES_DIR / "novel_site_same_page"
    now = datetime.now(timezone.utc)
    pid, wid, sid, rs1 = "sp-proj-1", "sp-site-1", "sp-src-1", "sp-rs-v1"
    with sf() as sqs:
        sqs.add(Project(id=pid, name="云端同页小说全链路站", kind="novel", revision=1, created_at=now, updated_at=now))
        sqs.add(Website(id=wid, project_id=pid, base_url="https://fixture.example.test", fetch_strategy="http", created_at=now))
        sqs.add(
            SourceModel(
                id=sid,
                project_id=pid,
                website_id=wid,
                current_version_id=rs1,
                draft_spec_json=json.dumps(spec, ensure_ascii=False),
                draft_samples_json="{}",
                draft_updated_at=now,
                created_at=now,
            )
        )
        sqs.flush()
        sqs.add(
            RuleSet(
                id=rs1,
                source_id=sid,
                version=1,
                schema_version=1,
                spec_json=json.dumps(spec, ensure_ascii=False),
                parent_version_id=None,
                origin="manual",
                created_at=now,
            )
        )
        sqs.flush()
        for st, fname, purl in (
            ("search", "search.html", "https://fixture.example.test/search?q=%E8%BD%A8%E9%81%93"),
            ("detail", "book_and_toc.html", "https://fixture.example.test/book/2001.html"),
            ("toc", "book_and_toc.html", "https://fixture.example.test/book/2001.html"),
            ("content", "chapter1.html", "https://fixture.example.test/book/2001/ch-1.html"),
        ):
            rel = f"{pid}/{st}.html"
            _, sha, bsz = write_snapshot_atomic(snaps_dir, rel, (sp_dir / fname).read_bytes())
            sn_id = f"sp-snap-{st}"
            sqs.add(
                PageSnapshot(
                    id=sn_id,
                    website_id=wid,
                    stage=st,
                    status="captured",
                    rel_path=rel,
                    sha256=sha,
                    byte_size=bsz,
                    encoding="utf-8",
                    page_url=purl,
                    input_kind="fixture",
                    captured_at=now,
                )
            )
            sqs.flush()
            sqs.add(RuleSetSample(rule_set_id=rs1, stage=st, snapshot_id=sn_id))
        sqs.commit()
    engine.dispose()
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
    return db_path, snaps_dir, spec


@pytest.mark.asyncio
async def test_cloud_04_worker_pipeline_concurrency_recovery_cancel_and_dual_export(
    tmp_path: Path, cloud_database_url: str
) -> None:
    sqlite_db, snaps_dir, spec = _create_same_page_sqlite_fixture(tmp_path)
    app = create_cloud_app(
        CloudConfig(
            database_url=cloud_database_url,
            storage_dir=tmp_path / "cloud-storage",
            signing_secret="cloud-04-e2e-secret",
            worker_lease_seconds=20,
        )
    )
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://cloud.test") as client:
            # Register & login owner
            await client.post(
                "/api/v1/auth/register",
                json={"username": "e2e_user", "password": "StrongPassword!9"},
            )
            login = await client.post(
                "/api/v1/auth/login",
                json={"username": "e2e_user", "password": "StrongPassword!9"},
            )
            headers = {"Authorization": f"Bearer {login.json()['token']}"}

            # 1. Local read-only SQLite export -> ProjectPackageV1 -> upload -> preview -> confirm -> PostgreSQL + Private Storage
            exported_pkg, _export_meta = export_sqlite_to_package(
                sqlite_path=sqlite_db,
                snapshots_dir=snaps_dir,
                include_samples=True,
            )
            pkg_dict = exported_pkg.model_dump(mode="json")
            up = await client.post("/api/v1/import/uploads", headers=headers, json={"package": pkg_dict})
            assert up.status_code == 201, up.text
            upload_id = up.json()["uploadId"]

            prev = await client.post(
                "/api/v1/import/package/preview",
                headers=headers,
                json={"uploadId": upload_id},
            )
            assert prev.status_code == 200, prev.text
            prev_data = prev.json()
            assert prev_data["scope"]["sampleFilesCount"] == 4

            conf = await client.post(
                "/api/v1/import/package/confirm",
                headers=headers,
                json={"uploadId": upload_id, "previewToken": prev_data["previewToken"]},
            )
            assert conf.status_code == 201, conf.text
            proj_detail = conf.json()["project"]
            pid = proj_detail["project"]["projectId"]
            sid = proj_detail["project"]["sourceId"]
            rs_id = proj_detail["project"]["currentVersionId"]
            assert rs_id is not None

            # 2. Full 4-stage novel chain test via independent CloudWorker + idempotency dedup
            job_req = {
                "sourceId": sid,
                "ruleSetId": rs_id,
                "keyword": "轨道",
                "assertions": {
                    "expectedBookTitle": "轨道回声",
                    "expectedFirstChapterTitle": "第一章 静止轨道",
                    "expectedContentSnippet": "规律的短脉冲",
                },
                "idempotencyKey": "e2e-chain-1",
            }
            j1_resp = await client.post("/api/v1/tests/jobs", headers=headers, json=job_req)
            assert j1_resp.status_code == 202
            j1_id = j1_resp.json()["jobId"]
            assert j1_resp.json()["deduplicated"] is False

            # Same idempotencyKey while queued deduplicates cleanly
            j1_dup = await client.post("/api/v1/tests/jobs", headers=headers, json=job_req)
            assert j1_dup.status_code == 202
            assert j1_dup.json()["jobId"] == j1_id
            assert j1_dup.json()["deduplicated"] is True

            # Same idempotencyKey with different payload -> 409 IDEMPOTENCY_CONFLICT
            bad_dup = await client.post(
                "/api/v1/tests/jobs",
                headers=headers,
                json={**job_req, "keyword": "冲突关键词"},
            )
            assert bad_dup.status_code == 409
            assert bad_dup.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

            # Execute via Worker
            worker_a = CloudWorker(
                session_factory=app.state.session_factory,
                storage=app.state.storage,
                worker_id="worker-alpha",
            )
            assert worker_a.run_once() == "SUCCEEDED"

            j1_done = (await client.get(f"/api/v1/jobs/{j1_id}", headers=headers)).json()
            assert j1_done["status"] == "SUCCEEDED"
            assert j1_done["workerId"] == "worker-alpha"
            test_run_id = j1_done["result"]["testRunId"]

            # Fetch TestRun & verify all 4 novel stages succeeded with expected extracted fields
            run_dto = (await client.get(f"/api/v1/tests/runs/{test_run_id}", headers=headers)).json()
            assert run_dto["ok"] is True
            assert set(run_dto["stages"].keys()) == {"search", "detail", "toc", "content"}
            for st_name in ("search", "detail", "toc", "content"):
                assert run_dto["stages"][st_name]["ok"] is True
            assert run_dto["stages"]["detail"]["extracted"]["title"] == "轨道回声"
            assert run_dto["stages"]["toc"]["extracted"][0]["title"] == "第一章 静止轨道"
            assert "规律的短脉冲" in run_dto["stages"]["content"]["extracted"]["body"]

            # Verify SSE Last-Event-ID resume skips already received events cleanly
            sse_full = await client.get(f"/api/v1/jobs/{j1_id}/events", headers=headers)
            assert sse_full.status_code == 200 and "event: succeeded" in sse_full.text
            last_seq = j1_done["lastSeq"]
            sse_tail = await client.get(
                f"/api/v1/jobs/{j1_id}/events",
                headers={**headers, "Last-Event-ID": str(last_seq - 1)},
            )
            assert sse_tail.status_code == 200
            assert f"id: {last_seq}" in sse_tail.text
            assert "id: 1\n" not in sse_tail.text

            # 3. Retry after transient failure with the SAME idempotencyKey
            retry_req = {**job_req, "idempotencyKey": "e2e-retry-1"}
            jr_resp = await client.post("/api/v1/tests/jobs", headers=headers, json=retry_req)
            assert jr_resp.status_code == 202
            jr_id = jr_resp.json()["jobId"]

            def _raise_transient(_jid: str, _att: int) -> None:
                raise RuntimeError("Transient worker failure before DB write")

            failing_worker = CloudWorker(
                session_factory=app.state.session_factory,
                storage=app.state.storage,
                worker_id="worker-transient-fail",
                fail_before_commit_hook=_raise_transient,
            )
            assert failing_worker.run_once() == "FAILED"
            jr_failed = (await client.get(f"/api/v1/jobs/{jr_id}", headers=headers)).json()
            assert jr_failed["status"] == "FAILED"

            # Re-submit with SAME idempotencyKey -> re-queues the same jobId cleanly
            jr_requeue = await client.post("/api/v1/tests/jobs", headers=headers, json=retry_req)
            assert jr_requeue.status_code == 202
            assert jr_requeue.json()["jobId"] == jr_id
            assert jr_requeue.json()["status"] == "QUEUED"
            assert jr_requeue.json()["deduplicated"] is True

            assert worker_a.run_once() == "SUCCEEDED"
            jr_succeeded = (await client.get(f"/api/v1/jobs/{jr_id}", headers=headers)).json()
            assert jr_succeeded["status"] == "SUCCEEDED"
            assert jr_succeeded["attemptCount"] == 2

            # 4. Interruption / Crash recovery via expired lease reclaim
            crash_req = {**job_req, "idempotencyKey": "e2e-crash-recover-1"}
            jc_id = (await client.post("/api/v1/tests/jobs", headers=headers, json=crash_req)).json()["jobId"]

            def _simulate_crash(_jid: str, _att: int) -> None:
                raise WorkerSimulatedCrashError("Simulated process kill mid-flight")

            crashing_worker = CloudWorker(
                session_factory=app.state.session_factory,
                storage=app.state.storage,
                worker_id="worker-crashed",
                lease_seconds=15,
                fail_before_commit_hook=_simulate_crash,
            )
            assert crashing_worker.run_once() == "CRASH_SIMULATED"
            jc_mid = (await client.get(f"/api/v1/jobs/{jc_id}", headers=headers)).json()
            assert jc_mid["status"] == "RUNNING" and jc_mid["workerId"] == "worker-crashed"

            # Expire the lease in PostgreSQL (simulating 15s timeout after worker death)
            with app.state.session_factory() as session:
                row = session.get(CloudJob, jc_id)
                assert row is not None
                row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
                session.commit()

            worker_b = CloudWorker(
                session_factory=app.state.session_factory,
                storage=app.state.storage,
                worker_id="worker-recovery-b",
            )
            assert worker_b.run_once() == "SUCCEEDED"
            jc_recovered = (await client.get(f"/api/v1/jobs/{jc_id}", headers=headers)).json()
            assert jc_recovered["status"] == "SUCCEEDED"
            assert jc_recovered["workerId"] == "worker-recovery-b"
            assert jc_recovered["attemptCount"] == 2
            assert any(ev["eventType"] == "lease_expired_requeued" for ev in jc_recovered["events"])

            # 4b. Live Lease Handover Race: Worker A times out -> Worker B claims & runs -> stale Worker A resumes & exits -> Worker B completes cleanly!
            handover_req = {**job_req, "idempotencyKey": "e2e-lease-handover-1"}
            jhand_id = (await client.post("/api/v1/tests/jobs", headers=headers, json=handover_req)).json()["jobId"]

            a_started = threading.Event()
            a_resume = threading.Event()
            b_started = threading.Event()
            b_resume = threading.Event()
            handover_outcomes: dict[str, str | None] = {}

            def _pause_handover_a(_jid: str, _att: int) -> None:
                a_started.set()
                a_resume.wait(timeout=15.0)

            def _pause_handover_b(_jid: str, _att: int) -> None:
                b_started.set()
                b_resume.wait(timeout=15.0)

            worker_handover_a = CloudWorker(
                session_factory=app.state.session_factory,
                storage=app.state.storage,
                worker_id="worker-handover-a",
                lease_seconds=15,
                mid_execution_hook=_pause_handover_a,
            )
            worker_handover_b = CloudWorker(
                session_factory=app.state.session_factory,
                storage=app.state.storage,
                worker_id="worker-handover-b",
                lease_seconds=30,
                mid_execution_hook=_pause_handover_b,
            )

            t_ha = threading.Thread(
                target=lambda: handover_outcomes.__setitem__("workerA", worker_handover_a.run_once()),
                daemon=True,
            )
            t_ha.start()
            assert a_started.wait(timeout=5.0)

            # Force Worker A's lease to expire while A is stalled
            with app.state.session_factory() as session:
                h_row = session.get(CloudJob, jhand_id)
                assert h_row is not None
                h_row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
                session.commit()

            t_hb = threading.Thread(
                target=lambda: handover_outcomes.__setitem__("workerB", worker_handover_b.run_once()),
                daemon=True,
            )
            t_hb.start()
            assert b_started.wait(timeout=5.0)

            # Unpause stale Worker A while Worker B is still RUNNING -> A MUST detect LEASE_LOST and exit without writing CANCELLED or results!
            a_resume.set()
            t_ha.join(timeout=10.0)
            assert handover_outcomes["workerA"] == "LEASE_LOST"

            # Inspect PostgreSQL WHILE Worker B is still paused in RUNNING
            with app.state.session_factory() as session:
                mid_job = session.get(CloudJob, jhand_id)
                assert mid_job is not None
                assert mid_job.status == "RUNNING"
                assert mid_job.worker_id == "worker-handover-b"
                assert mid_job.attempt_count == 2
                assert mid_job.cancel_requested is False
                mid_events = session.execute(
                    select(CloudJobEvent).where(CloudJobEvent.job_id == jhand_id).order_by(CloudJobEvent.seq.asc())
                ).scalars().all()
                assert not any(ev.event_type == "cancelled" for ev in mid_events)
                assert (
                    session.execute(select(CloudTestRun).where(CloudTestRun.job_id == jhand_id)).scalars().all() == []
                )

            # Unpause Worker B -> completes cleanly with single TestRun & single terminal event
            b_resume.set()
            t_hb.join(timeout=10.0)
            assert handover_outcomes["workerB"] == "SUCCEEDED"

            jhand_done = (await client.get(f"/api/v1/jobs/{jhand_id}", headers=headers)).json()
            assert jhand_done["status"] == "SUCCEEDED"
            assert jhand_done["workerId"] == "worker-handover-b"
            assert jhand_done["attemptCount"] == 2
            handover_event_types = [ev["eventType"] for ev in jhand_done["events"]]
            assert "cancelled" not in handover_event_types
            assert handover_event_types.count("succeeded") == 1
            with app.state.session_factory() as session:
                handover_runs = session.execute(
                    select(CloudTestRun).where(CloudTestRun.job_id == jhand_id)
                ).scalars().all()
                assert len(handover_runs) == 1 and handover_runs[0].ok is True
                handover_results = session.execute(
                    select(CloudTestResult).where(CloudTestResult.test_run_id == handover_runs[0].id)
                ).scalars().all()
                assert len(handover_results) == 4 and all(r.ok for r in handover_results)

            # 5. Cancel while running -> zero TestRun / TestResult rows written
            cancel_req = {**job_req, "idempotencyKey": "e2e-cancel-race-1"}
            jcancel_id = (await client.post("/api/v1/tests/jobs", headers=headers, json=cancel_req)).json()["jobId"]

            worker_started = threading.Event()
            allow_commit = threading.Event()

            def _pause_mid_flight(_jid: str, _att: int) -> None:
                worker_started.set()
                allow_commit.wait(timeout=10.0)

            pausing_worker = CloudWorker(
                session_factory=app.state.session_factory,
                storage=app.state.storage,
                worker_id="worker-cancel-test",
                mid_execution_hook=_pause_mid_flight,
            )
            t_cancel = threading.Thread(target=pausing_worker.run_once, daemon=True)
            t_cancel.start()
            assert worker_started.wait(timeout=5.0)

            cancel_resp = await client.post(f"/api/v1/jobs/{jcancel_id}/cancel", headers=headers)
            assert cancel_resp.status_code == 200
            allow_commit.set()
            t_cancel.join(timeout=10.0)

            jcancel_done = (await client.get(f"/api/v1/jobs/{jcancel_id}", headers=headers)).json()
            assert jcancel_done["status"] == "CANCELLED"
            assert jcancel_done["result"] is None
            with app.state.session_factory() as session:
                runs_for_cancelled = session.execute(
                    select(CloudTestRun).where(CloudTestRun.job_id == jcancel_id)
                ).scalars().all()
                assert runs_for_cancelled == []

            # 6. Two concurrent Workers claiming a batch of 6 jobs cleanly via FOR UPDATE SKIP LOCKED
            batch_job_ids: list[str] = []
            for idx in range(6):
                jb = await client.post(
                    "/api/v1/tests/jobs",
                    headers=headers,
                    json={**job_req, "idempotencyKey": f"concurrent-batch-{idx}"},
                )
                assert jb.status_code == 202
                batch_job_ids.append(jb.json()["jobId"])

            w1 = CloudWorker(
                session_factory=app.state.session_factory,
                storage=app.state.storage,
                worker_id="concurrent-worker-1",
                stage_delay_seconds=0.05,
            )
            w2 = CloudWorker(
                session_factory=app.state.session_factory,
                storage=app.state.storage,
                worker_id="concurrent-worker-2",
                stage_delay_seconds=0.05,
            )
            t1 = threading.Thread(target=w1.run_until_empty, kwargs={"max_jobs": 20}, daemon=True)
            t2 = threading.Thread(target=w2.run_until_empty, kwargs={"max_jobs": 20}, daemon=True)
            t1.start()
            t2.start()
            t1.join(timeout=20.0)
            t2.join(timeout=20.0)

            worker_assignments: dict[str, str] = {}
            for bid in batch_job_ids:
                bd = (await client.get(f"/api/v1/jobs/{bid}", headers=headers)).json()
                assert bd["status"] == "SUCCEEDED"
                assert bd["attemptCount"] == 1
                worker_assignments[bid] = bd["workerId"]
            with app.state.session_factory() as session:
                batch_runs = session.execute(
                    select(CloudTestRun).where(CloudTestRun.job_id.in_(batch_job_ids))
                ).scalars().all()
                assert len(batch_runs) == 6
                for br in batch_runs:
                    res_rows = session.execute(
                        select(CloudTestResult).where(CloudTestResult.test_run_id == br.id)
                    ).scalars().all()
                    assert len(res_rows) == 4 and all(r.ok for r in res_rows)

            # 7. Versioned dual-adapter export & download byte-for-byte parity
            registry = build_default_registry()
            parsed_spec = SourceSpec.model_validate(spec)
            exports_summary: dict[str, dict] = {}
            for adapter_id, target_ver in (
                ("legado-3", "3.26101819"),
                ("code-novel-reader", "0.7.4"),
            ):
                exp_resp = await client.post(
                    f"/api/v1/sources/{sid}/export",
                    headers=headers,
                    json={"ruleSetId": rs_id, "adapterId": adapter_id, "targetVersion": target_ver},
                )
                assert exp_resp.status_code == 200, exp_resp.text
                exp_dto = exp_resp.json()
                dl_resp = await client.get(f"/api/v1/exports/{exp_dto['exportId']}/download", headers=headers)
                assert dl_resp.status_code == 200

                expected_artifact = registry.get(adapter_id).export(parsed_spec, target_ver)  # type: ignore[union-attr]
                assert dl_resp.text == expected_artifact.content
                assert exp_dto["sha256"] == expected_artifact.sha256
                exports_summary[adapter_id] = {
                    "exportId": exp_dto["exportId"],
                    "targetVersion": target_ver,
                    "filename": exp_dto["filename"],
                    "sha256": exp_dto["sha256"],
                    "matchesDirectAdapter": True,
                }

            WORKER_E2E_ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
            WORKER_E2E_ARTIFACT.write_text(
                json.dumps(
                    {
                        "importedProjectId": pid,
                        "ruleSetId": rs_id,
                        "primaryChainTest": {
                            "jobId": j1_id,
                            "testRunId": test_run_id,
                            "ok": run_dto["ok"],
                            "bookTitle": run_dto["stages"]["detail"]["extracted"]["title"],
                            "firstChapterTitle": run_dto["stages"]["toc"]["extracted"][0]["title"],
                            "contentSnippetMatched": "规律的短脉冲" in run_dto["stages"]["content"]["extracted"]["body"],
                        },
                        "idempotencyRetry": {
                            "jobId": jr_id,
                            "attemptCount": jr_succeeded["attemptCount"],
                            "status": jr_succeeded["status"],
                        },
                        "crashLeaseRecovery": {
                            "jobId": jc_id,
                            "attemptCount": jc_recovered["attemptCount"],
                            "recoveredBy": jc_recovered["workerId"],
                            "status": jc_recovered["status"],
                        },
                        "leaseHandoverRace": {
                            "jobId": jhand_id,
                            "workerAOutcome": handover_outcomes["workerA"],
                            "workerBOutcome": handover_outcomes["workerB"],
                            "finalStatus": jhand_done["status"],
                            "finalWorkerId": jhand_done["workerId"],
                            "finalAttemptCount": jhand_done["attemptCount"],
                            "testRunCount": 1,
                            "cancelledEventPresent": False,
                        },
                        "cancelZeroWrite": {
                            "jobId": jcancel_id,
                            "status": jcancel_done["status"],
                            "testRunRowsCreated": 0,
                        },
                        "concurrentWorkers": {
                            "jobCount": len(batch_job_ids),
                            "distinctWorkersObserved": sorted(set(worker_assignments.values())),
                            "assignments": worker_assignments,
                        },
                        "exports": exports_summary,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
    finally:
        app.state.engine.dispose()


def _create_paginated_sqlite_fixture(tmp_path: Path) -> tuple[Path, Path, dict]:
    db_path = tmp_path / "paginated-export" / "db" / "studio.db"
    snaps_dir = tmp_path / "paginated-export" / "snapshots"
    run_sqlite_migrations(db_path)
    engine = create_sqlite_engine(db_path)
    sf = create_sqlite_session_factory(engine)

    spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_paginated_v1.json").read_text(encoding="utf-8"))
    pg_dir = FIXTURES_DIR / "novel_site_paginated"
    now = datetime.now(timezone.utc)
    pid, wid, sid, rs1 = "pg-proj-1", "pg-site-1", "pg-src-1", "pg-rs-v1"
    p1_html = (pg_dir / "book" / "1001" / "ch-1-p1.html").read_text(encoding="utf-8").replace(
        "sub/ch-1-p2.html", "/book/1001/p2-alias.html"
    )
    p2_html = (pg_dir / "book" / "1001" / "sub" / "ch-1-p2.html").read_bytes()

    with sf() as sqs:
        sqs.add(Project(id=pid, name="云端分页小说全链路站", kind="novel", revision=1, created_at=now, updated_at=now))
        sqs.add(Website(id=wid, project_id=pid, base_url="https://fixture.example.test", fetch_strategy="http", created_at=now))
        sqs.add(
            SourceModel(
                id=sid,
                project_id=pid,
                website_id=wid,
                current_version_id=rs1,
                draft_spec_json=json.dumps(spec, ensure_ascii=False),
                draft_samples_json="{}",
                draft_updated_at=now,
                created_at=now,
            )
        )
        sqs.flush()
        sqs.add(
            RuleSet(
                id=rs1,
                source_id=sid,
                version=1,
                schema_version=1,
                spec_json=json.dumps(spec, ensure_ascii=False),
                parent_version_id=None,
                origin="manual",
                created_at=now,
            )
        )
        sqs.flush()
        for st, raw_bytes, purl in (
            ("search", (pg_dir / "search.html").read_bytes(), "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7"),
            ("detail", (pg_dir / "detail.html").read_bytes(), "https://fixture.example.test/book/1001.html"),
            ("toc", (pg_dir / "toc.html").read_bytes(), "https://fixture.example.test/book/1001/toc.html"),
            ("content", p1_html.encode("utf-8"), "https://fixture.example.test/book/1001/ch-1-p1.html"),
        ):
            rel = f"{pid}/{st}.html"
            _, sha, bsz = write_snapshot_atomic(snaps_dir, rel, raw_bytes)
            sn_id = f"pg-snap-{st}"
            sqs.add(
                PageSnapshot(
                    id=sn_id,
                    website_id=wid,
                    stage=st,
                    status="captured",
                    rel_path=rel,
                    sha256=sha,
                    byte_size=bsz,
                    encoding="utf-8",
                    page_url=purl,
                    input_kind="fixture",
                    captured_at=now,
                )
            )
            sqs.flush()
            sqs.add(RuleSetSample(rule_set_id=rs1, stage=st, snapshot_id=sn_id))

        p2_rel = f"{pid}/content-p2.html"
        _, p2_sha, p2_bsz = write_snapshot_atomic(snaps_dir, p2_rel, p2_html)
        p2_snap_id = "pg-snap-content-p2"
        sqs.add(
            PageSnapshot(
                id=p2_snap_id,
                website_id=wid,
                stage="content",
                status="captured",
                rel_path=p2_rel,
                sha256=p2_sha,
                byte_size=p2_bsz,
                encoding="utf-8",
                page_url="https://fixture.example.test/book/1001/sub/ch-1-p2.html",
                input_kind="fixture",
                captured_at=now,
            )
        )
        sqs.flush()
        sqs.add(
            ContentPageAlias(
                snapshot_id=p2_snap_id,
                requested_url="https://fixture.example.test/book/1001/p2-alias.html",
            )
        )
        sqs.add(RuleSetContentPage(rule_set_id=rs1, page_index=2, snapshot_id=p2_snap_id))
        sqs.commit()
    engine.dispose()
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
    return db_path, snaps_dir, spec


@pytest.mark.asyncio
async def test_cloud_04_paginated_sqlite_import_and_worker_replay(
    tmp_path: Path, cloud_database_url: str
) -> None:
    sqlite_db, snaps_dir, _spec = _create_paginated_sqlite_fixture(tmp_path)
    app = create_cloud_app(
        CloudConfig(
            database_url=cloud_database_url,
            storage_dir=tmp_path / "cloud-storage-pg",
            signing_secret="cloud-04-paginated-secret",
            worker_lease_seconds=20,
        )
    )
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://cloud.test") as client:
            await client.post(
                "/api/v1/auth/register",
                json={"username": "pg_user", "password": "StrongPassword!9"},
            )
            login = await client.post(
                "/api/v1/auth/login",
                json={"username": "pg_user", "password": "StrongPassword!9"},
            )
            headers = {"Authorization": f"Bearer {login.json()['token']}"}

            exported_pkg, export_meta = export_sqlite_to_package(
                sqlite_path=sqlite_db,
                snapshots_dir=snaps_dir,
                include_samples=True,
            )
            assert export_meta["sourceSchemaRevision"] == "0014_snapshot_retention"
            assert len(exported_pkg.versions) == 1
            assert exported_pkg.versions[0].contentPageSnapshotRefs == ["pg-snap-content-p2"]
            p2_entry = next(s for s in exported_pkg.samples if s.sourceSnapshotId == "pg-snap-content-p2")
            assert p2_entry.requestedUrl == "https://fixture.example.test/book/1001/p2-alias.html"

            pkg_dict = exported_pkg.model_dump(mode="json")
            up = await client.post("/api/v1/import/uploads", headers=headers, json={"package": pkg_dict})
            assert up.status_code == 201, up.text
            upload_id = up.json()["uploadId"]

            prev = await client.post(
                "/api/v1/import/package/preview",
                headers=headers,
                json={"uploadId": upload_id},
            )
            assert prev.status_code == 200, prev.text
            prev_data = prev.json()
            assert prev_data["scope"]["sampleRefsCount"] == 5
            assert prev_data["scope"]["sampleFilesCount"] == 5

            conf = await client.post(
                "/api/v1/import/package/confirm",
                headers=headers,
                json={"uploadId": upload_id, "previewToken": prev_data["previewToken"]},
            )
            assert conf.status_code == 201, conf.text
            proj_detail = conf.json()["project"]
            pid = proj_detail["project"]["projectId"]
            sid = proj_detail["project"]["sourceId"]
            rs_id = proj_detail["project"]["currentVersionId"]
            assert len(proj_detail["versions"][0]["contentPageRefs"]) == 1
            assert (
                proj_detail["versions"][0]["contentPageRefs"][0]["requestedUrl"]
                == "https://fixture.example.test/book/1001/p2-alias.html"
            )

            job_resp = await client.post(
                "/api/v1/tests/jobs",
                headers=headers,
                json={
                    "sourceId": sid,
                    "ruleSetId": rs_id,
                    "keyword": "星海",
                    "assertions": {
                        "expectedBookTitle": "星海远航",
                        "expectedFirstChapterTitle": "第一章 启航",
                        "expectedContentSnippet": "星舰在晨雾",
                        "expectedContinuationSnippet": "ALPHA-CONTINUE-99",
                        "forbiddenNextChapterSnippet": "BETA-CHAPTER2-FORBIDDEN",
                    },
                    "idempotencyKey": "pg-cloud-replay-1",
                },
            )
            assert job_resp.status_code == 202, job_resp.text
            job_id = job_resp.json()["jobId"]

            worker = CloudWorker(
                session_factory=app.state.session_factory,
                storage=app.state.storage,
                worker_id="worker-paginated",
            )
            assert worker.run_once() == "SUCCEEDED"

            done_job = (await client.get(f"/api/v1/jobs/{job_id}", headers=headers)).json()
            assert done_job["status"] == "SUCCEEDED"
            run_id = done_job["result"]["testRunId"]

            run_dto = (await client.get(f"/api/v1/tests/runs/{run_id}", headers=headers)).json()
            assert run_dto["ok"] is True
            assert run_dto["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
            assert len(run_dto["contentPageRefs"]) == 1
            assert (
                run_dto["contentPageRefs"][0]["requestedUrl"]
                == "https://fixture.example.test/book/1001/p2-alias.html"
            )
            content_pag = run_dto["stages"]["content"]["pagination"]
            assert content_pag is not None
            assert content_pag["pagesMerged"] == 2
            assert content_pag["stopReason"] == "NEXT_CHAPTER_BOUNDARY"
            assert content_pag["pages"][1]["requestedUrl"] == "https://fixture.example.test/book/1001/p2-alias.html"
            assert "ALPHA-CONTINUE-99" in run_dto["stages"]["content"]["extracted"]["body"]
            assert "BETA-CHAPTER2-FORBIDDEN" not in run_dto["stages"]["content"]["extracted"]["body"]

            reexport_resp = await client.post(
                f"/api/v1/projects/{pid}/package/export",
                headers=headers,
                json={"includeSamples": True},
            )
            assert reexport_resp.status_code == 200, reexport_resp.text
            reexport_pkg = reexport_resp.json()
            assert len(reexport_pkg["versions"][0]["contentPageSnapshotRefs"]) == 1
            re_cp_id = reexport_pkg["versions"][0]["contentPageSnapshotRefs"][0]
            re_cp_sample = next(s for s in reexport_pkg["samples"] if s["sourceSnapshotId"] == re_cp_id)
            assert re_cp_sample["requestedUrl"] == "https://fixture.example.test/book/1001/p2-alias.html"

            leg_exp = await client.post(
                f"/api/v1/sources/{sid}/export",
                headers=headers,
                json={"ruleSetId": rs_id, "adapterId": "legado-3", "targetVersion": "3.26101819"},
            )
            assert leg_exp.status_code == 200, leg_exp.text
            assert json.loads(leg_exp.json()["content"])[0]["ruleContent"]["nextContentUrl"] == "@css:a.next-page@href"

            cnr_exp = await client.post(
                f"/api/v1/sources/{sid}/export",
                headers=headers,
                json={"ruleSetId": rs_id, "adapterId": "code-novel-reader", "targetVersion": "0.7.4"},
            )
            assert cnr_exp.status_code == 422
            assert cnr_exp.json()["error"]["code"] in (
                "ADAPTER_CONTENT_PAGINATION_UNSUPPORTED",
                "ADAPTER_SEPARATE_TOC_UNSUPPORTED",
            )
    finally:
        app.state.engine.dispose()


def _create_redirect_boundary_sqlite_fixture(tmp_path: Path) -> tuple[Path, Path]:
    db_path = tmp_path / "redir-boundary" / "db" / "studio.db"
    snaps_dir = tmp_path / "redir-boundary" / "snapshots"
    run_sqlite_migrations(db_path)
    engine = create_sqlite_engine(db_path)
    sf = create_sqlite_session_factory(engine)

    spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_paginated_v1.json").read_text(encoding="utf-8"))
    spec["id"] = "44444444-4444-4444-8444-444444444444"
    pg_dir = FIXTURES_DIR / "novel_site_paginated"
    now = datetime.now(timezone.utc)
    pid, wid, sid, rs1 = "rb-proj-1", "rb-site-1", "rb-src-1", "rb-rs-v1"
    p1_html = (pg_dir / "book" / "1001" / "ch-1-p1.html").read_text(encoding="utf-8").replace(
        "sub/ch-1-p2.html", "/book/1001/next-alias.html"
    )
    ch2_bytes = (pg_dir / "book" / "1001" / "ch-2-p1.html").read_bytes()

    with sf() as sqs:
        sqs.add(Project(id=pid, name="云端重定向边界测试", kind="novel", revision=1, created_at=now, updated_at=now))
        sqs.add(Website(id=wid, project_id=pid, base_url="https://fixture.example.test", fetch_strategy="http", created_at=now))
        sqs.add(
            SourceModel(
                id=sid,
                project_id=pid,
                website_id=wid,
                current_version_id=rs1,
                draft_spec_json=json.dumps(spec, ensure_ascii=False),
                draft_samples_json="{}",
                draft_updated_at=now,
                created_at=now,
            )
        )
        sqs.flush()
        sqs.add(
            RuleSet(
                id=rs1,
                source_id=sid,
                version=1,
                schema_version=1,
                spec_json=json.dumps(spec, ensure_ascii=False),
                parent_version_id=None,
                origin="manual",
                created_at=now,
            )
        )
        sqs.flush()
        for st, raw_bytes, purl in (
            ("search", (pg_dir / "search.html").read_bytes(), "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7"),
            ("detail", (pg_dir / "detail.html").read_bytes(), "https://fixture.example.test/book/1001.html"),
            ("toc", (pg_dir / "toc.html").read_bytes(), "https://fixture.example.test/book/1001/toc.html"),
            ("content", p1_html.encode("utf-8"), "https://fixture.example.test/book/1001/ch-1-p1.html"),
        ):
            rel = f"{pid}/{st}.html"
            _, sha, bsz = write_snapshot_atomic(snaps_dir, rel, raw_bytes)
            sn_id = f"rb-snap-{st}"
            sqs.add(
                PageSnapshot(
                    id=sn_id,
                    website_id=wid,
                    stage=st,
                    status="captured",
                    rel_path=rel,
                    sha256=sha,
                    byte_size=bsz,
                    encoding="utf-8",
                    page_url=purl,
                    input_kind="fixture",
                    captured_at=now,
                )
            )
            sqs.flush()
            sqs.add(RuleSetSample(rule_set_id=rs1, stage=st, snapshot_id=sn_id))

        ch2_rel = f"{pid}/next-alias-ch2.html"
        _, ch2_sha, ch2_bsz = write_snapshot_atomic(snaps_dir, ch2_rel, ch2_bytes)
        ch2_snap_id = "rb-snap-ch2-redir"
        sqs.add(
            PageSnapshot(
                id=ch2_snap_id,
                website_id=wid,
                stage="content",
                status="captured",
                rel_path=ch2_rel,
                sha256=ch2_sha,
                byte_size=ch2_bsz,
                encoding="utf-8",
                page_url="https://fixture.example.test/book/1001/ch-2-p1.html",
                input_kind="fixture",
                captured_at=now,
            )
        )
        sqs.flush()
        sqs.add(ContentPageAlias(snapshot_id=ch2_snap_id, requested_url="https://fixture.example.test/book/1001/next-alias.html"))
        sqs.add(RuleSetContentPage(rule_set_id=rs1, page_index=2, snapshot_id=ch2_snap_id))
        sqs.commit()
    engine.dispose()
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
    return db_path, snaps_dir


@pytest.mark.asyncio
async def test_cloud_04_redirect_boundary_and_selective_package_consistency(
    tmp_path: Path, cloud_database_url: str
) -> None:
    import os
    import subprocess
    import sys

    ok_db, ok_snaps, _ = _create_paginated_sqlite_fixture(tmp_path / "ok-proj")
    rb_db, rb_snaps = _create_redirect_boundary_sqlite_fixture(tmp_path / "rb-proj")

    app = create_cloud_app(
        CloudConfig(
            database_url=cloud_database_url,
            storage_dir=tmp_path / "cloud-storage-selective",
            signing_secret="cloud-04-selective-secret",
            worker_lease_seconds=20,
        )
    )
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://cloud.test") as client:
            await client.post("/api/v1/auth/register", json={"username": "sel_user", "password": "StrongPassword!9"})
            login = await client.post("/api/v1/auth/login", json={"username": "sel_user", "password": "StrongPassword!9"})
            headers = {"Authorization": f"Bearer {login.json()['token']}"}

            # 1) Redirect-onto-boundary blocked on Cloud check & export; ordinary intra-chapter redirect allowed
            rb_pkg, _ = export_sqlite_to_package(sqlite_path=rb_db, snapshots_dir=rb_snaps, include_samples=True)
            rb_prev = (
                await client.post("/api/v1/import/package/preview", headers=headers, json={"package": rb_pkg.model_dump(mode="json")})
            ).json()
            rb_conf = (
                await client.post(
                    "/api/v1/import/package/confirm",
                    headers=headers,
                    json={"package": rb_pkg.model_dump(mode="json"), "previewToken": rb_prev["previewToken"]},
                )
            ).json()["project"]
            rb_sid = rb_conf["project"]["sourceId"]
            rb_rs = rb_conf["project"]["currentVersionId"]

            rb_chk = await client.post(
                "/api/v1/adapters/legado-3/check",
                headers=headers,
                json={"ruleSetId": rb_rs, "targetVersion": "3.26101819"},
            )
            assert rb_chk.status_code == 200
            assert rb_chk.json()["ok"] is False
            assert any(
                d["code"] == "ADAPTER_LEGADO_REDIRECT_BOUNDARY_UNSUPPORTED"
                and d["fieldPath"] == "content.pagination.nextPageUrl"
                for d in rb_chk.json()["diagnostics"]
            )
            rb_exp = await client.post(
                f"/api/v1/sources/{rb_sid}/export",
                headers=headers,
                json={"ruleSetId": rb_rs, "adapterId": "legado-3", "targetVersion": "3.26101819"},
            )
            assert rb_exp.status_code == 422
            assert rb_exp.json()["error"]["code"] == "ADAPTER_LEGADO_REDIRECT_BOUNDARY_UNSUPPORTED"
            assert rb_exp.json()["error"]["fieldPath"] == "content.pagination.nextPageUrl"

            ok_pkg, _ = export_sqlite_to_package(sqlite_path=ok_db, snapshots_dir=ok_snaps, include_samples=True)
            ok_prev = (
                await client.post("/api/v1/import/package/preview", headers=headers, json={"package": ok_pkg.model_dump(mode="json")})
            ).json()
            ok_conf = (
                await client.post(
                    "/api/v1/import/package/confirm",
                    headers=headers,
                    json={"package": ok_pkg.model_dump(mode="json"), "previewToken": ok_prev["previewToken"]},
                )
            ).json()["project"]
            ok_pid = ok_conf["project"]["projectId"]
            ok_sid = ok_conf["project"]["sourceId"]
            ok_rs = ok_conf["project"]["currentVersionId"]

            ok_chk = await client.post(
                "/api/v1/adapters/legado-3/check",
                headers=headers,
                json={"ruleSetId": ok_rs, "targetVersion": "3.26101819"},
            )
            assert ok_chk.status_code == 200 and ok_chk.json()["ok"] is True

            # 2) Three selective package export & import modes (both SQLite CLI and Cloud API)
            # Mode A: Page-1 only via SQLite CLI --snapshot-id
            cli_out = tmp_path / "cli-p1-only.json"
            env = dict(os.environ)
            env["PYTHONUTF8"] = "1"
            cli_proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "export_sqlite_to_package.py"),
                    "--sqlite-path",
                    str(ok_db),
                    "--snapshots-dir",
                    str(ok_snaps),
                    "--include-samples",
                    "--snapshot-id",
                    "pg-snap-content",
                    "--output",
                    str(cli_out),
                    "--json",
                ],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            assert cli_proc.returncode == 0, cli_proc.stderr
            cli_meta = json.loads(cli_proc.stdout)
            assert cli_meta["sampleCount"] == 1
            assert cli_meta["versionReplayScopes"]["1"] == "PARTIAL_SAMPLES_ONLY"
            assert len(cli_meta["exportDiagnostics"]) >= 1
            cli_pkg = json.loads(cli_out.read_text(encoding="utf-8"))
            assert [s["sourceSnapshotId"] for s in cli_pkg["samples"]] == ["pg-snap-content"]
            assert cli_pkg["versions"][0]["stageSnapshotRefs"] == {"content": "pg-snap-content"}
            assert cli_pkg["versions"][0]["contentPageSnapshotRefs"] == []
            assert cli_pkg["versions"][0]["omittedStageBindings"] == ["search", "detail", "toc"]
            assert cli_pkg["versions"][0]["omittedContentPageCount"] == 1
            assert cli_pkg["versions"][0]["replayScope"] == "PARTIAL_SAMPLES_ONLY"

            prev_cli = await client.post("/api/v1/import/package/preview", headers=headers, json={"package": cli_pkg})
            assert prev_cli.status_code == 200, prev_cli.text
            assert prev_cli.json()["diagnostics"] == cli_pkg["exportDiagnostics"]
            conf_cli = await client.post(
                "/api/v1/import/package/confirm",
                headers=headers,
                json={"package": cli_pkg, "previewToken": prev_cli.json()["previewToken"]},
            )
            assert conf_cli.status_code == 201
            assert conf_cli.json()["importedSnapshotCount"] == 1

            # Mode A2: Cloud selective primary-only (4 stages without continuation p2)
            cloud_refs = ok_conf["versions"][0]["sampleRefs"]
            primary_4_ids = [cloud_refs[s]["snapshotId"] for s in ("search", "detail", "toc", "content")]
            all_5_ids = [*primary_4_ids, ok_conf["versions"][0]["contentPageRefs"][0]["snapshotId"]]

            exp_partial = (
                await client.post(
                    f"/api/v1/projects/{ok_pid}/package/export",
                    headers=headers,
                    json={"includeSamples": True, "snapshotIds": primary_4_ids},
                )
            ).json()
            assert len(exp_partial["samples"]) == 4
            assert exp_partial["versions"][0]["contentPageSnapshotRefs"] == []
            assert exp_partial["versions"][0]["omittedStageBindings"] == []
            assert exp_partial["versions"][0]["omittedContentPageCount"] == 1
            assert exp_partial["versions"][0]["replayScope"] == "PARTIAL_SAMPLES_ONLY"
            assert len(exp_partial["exportDiagnostics"]) >= 1
            prev_partial = await client.post("/api/v1/import/package/preview", headers=headers, json={"package": exp_partial})
            assert prev_partial.status_code == 200
            assert prev_partial.json()["diagnostics"] == exp_partial["exportDiagnostics"]
            conf_partial = await client.post(
                "/api/v1/import/package/confirm",
                headers=headers,
                json={"package": exp_partial, "previewToken": prev_partial.json()["previewToken"]},
            )
            assert conf_partial.status_code == 201
            assert conf_partial.json()["importedSnapshotCount"] == 4

            # Mode B: No samples
            exp_none = (
                await client.post(
                    f"/api/v1/projects/{ok_pid}/package/export",
                    headers=headers,
                    json={"includeSamples": False},
                )
            ).json()
            assert exp_none["samplesIncluded"] is False
            assert exp_none["samples"] == []
            assert exp_none["versions"][0]["stageSnapshotRefs"] == {}
            assert exp_none["versions"][0]["contentPageSnapshotRefs"] == []
            assert exp_none["versions"][0]["omittedStageBindings"] == ["search", "detail", "toc", "content"]
            assert exp_none["versions"][0]["omittedContentPageCount"] == 1
            assert exp_none["versions"][0]["replayScope"] == "NO_SAMPLES"
            prev_none = await client.post("/api/v1/import/package/preview", headers=headers, json={"package": exp_none})
            assert prev_none.status_code == 200
            conf_none = await client.post(
                "/api/v1/import/package/confirm",
                headers=headers,
                json={"package": exp_none, "previewToken": prev_none.json()["previewToken"]},
            )
            assert conf_none.status_code == 201
            assert conf_none.json()["importedSnapshotCount"] == 0

            # Mode C: Full paginated samples + worker replay
            exp_full = (
                await client.post(
                    f"/api/v1/projects/{ok_pid}/package/export",
                    headers=headers,
                    json={"includeSamples": True, "snapshotIds": all_5_ids},
                )
            ).json()
            assert len(exp_full["samples"]) == 5
            assert exp_full["versions"][0]["omittedStageBindings"] == []
            assert exp_full["versions"][0]["omittedContentPageCount"] == 0
            assert exp_full["versions"][0]["replayScope"] == "FULL_CHAPTER_REPLAYABLE"
            assert exp_full["exportDiagnostics"] == []
            prev_full = await client.post("/api/v1/import/package/preview", headers=headers, json={"package": exp_full})
            assert prev_full.status_code == 200
            assert prev_full.json()["diagnostics"] == []
            conf_full = (
                await client.post(
                    "/api/v1/import/package/confirm",
                    headers=headers,
                    json={"package": exp_full, "previewToken": prev_full.json()["previewToken"]},
                )
            ).json()
            assert conf_full["importedSnapshotCount"] == 5

            re_job = (
                await client.post(
                    "/api/v1/tests/jobs",
                    headers=headers,
                    json={
                        "sourceId": conf_full["project"]["project"]["sourceId"],
                        "ruleSetId": conf_full["project"]["project"]["currentVersionId"],
                        "keyword": "星海",
                        "assertions": {"expectedContinuationSnippet": "ALPHA-CONTINUE-99"},
                        "idempotencyKey": "selective-full-replay-1",
                    },
                )
            ).json()["jobId"]
            worker = CloudWorker(
                session_factory=app.state.session_factory,
                storage=app.state.storage,
                worker_id="worker-selective-full",
            )
            assert worker.run_once() == "SUCCEEDED"
            re_run = (
                await client.get(
                    f"/api/v1/tests/runs/{(await client.get(f'/api/v1/jobs/{re_job}', headers=headers)).json()['result']['testRunId']}",
                    headers=headers,
                )
            ).json()
            assert re_run["ok"] is True
            assert re_run["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"

            # Negative checks: empty snapshot selection + dangling stageSnapshotRefs / contentPageSnapshotRefs
            empty_sel = await client.post(
                f"/api/v1/projects/{ok_pid}/package/export",
                headers=headers,
                json={"includeSamples": True, "snapshotIds": []},
            )
            assert empty_sel.status_code == 422
            assert empty_sel.json()["error"]["code"] == "EMPTY_SNAPSHOT_SELECTION"

            dangling_stage_pkg = json.loads(json.dumps(exp_full))
            dangling_stage_pkg["versions"][0]["stageSnapshotRefs"]["toc"] = "missing-toc-snap-id"
            bad_stage_prev = await client.post("/api/v1/import/package/preview", headers=headers, json={"package": dangling_stage_pkg})
            assert bad_stage_prev.status_code == 422
            assert bad_stage_prev.json()["error"]["code"] == "MISSING_STAGE_SNAPSHOT"

            dangling_cp_pkg = json.loads(json.dumps(exp_full))
            dangling_cp_pkg["versions"][0]["contentPageSnapshotRefs"].append("missing-cp-snap-id")
            bad_cp_prev = await client.post("/api/v1/import/package/preview", headers=headers, json={"package": dangling_cp_pkg})
            assert bad_cp_prev.status_code == 422
            assert bad_cp_prev.json()["error"]["code"] == "MISSING_CONTINUATION_SNAPSHOT"
    finally:
        app.state.engine.dispose()


def _create_non_adjacent_3ch_sqlite_fixture(tmp_path: Path) -> tuple[Path, Path]:
    db_path = tmp_path / "non-adjacent" / "db" / "studio.db"
    snaps_dir = tmp_path / "non-adjacent" / "snapshots"
    run_sqlite_migrations(db_path)
    engine = create_sqlite_engine(db_path)
    sf = create_sqlite_session_factory(engine)

    spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_paginated_v1.json").read_text(encoding="utf-8"))
    spec["id"] = "55555555-5555-4555-8555-555555555555"
    pg_dir = FIXTURES_DIR / "novel_site_paginated"
    now = datetime.now(timezone.utc)
    pid, wid, sid, rs1 = "na-proj-1", "na-site-1", "na-src-1", "na-rs-v1"

    toc_3ch = (
        "<html><body><ul id='chapter-list'>"
        "<li><a href='/book/1001/ch-1-p1.html'>第一章</a></li>"
        "<li><a href='/book/1001/ch-2-p1.html'>第二章</a></li>"
        "<li><a href='/book/1001/ch-3-p1.html'>第三章</a></li>"
        "</ul></body></html>"
    )
    p1_jump_ch3 = (pg_dir / "book" / "1001" / "ch-1-p1.html").read_text(encoding="utf-8").replace(
        "sub/ch-1-p2.html", "/book/1001/ch-3-p1.html"
    )

    with sf() as sqs:
        sqs.add(Project(id=pid, name="云端跨章跳转测试", kind="novel", revision=1, created_at=now, updated_at=now))
        sqs.add(Website(id=wid, project_id=pid, base_url="https://fixture.example.test", fetch_strategy="http", created_at=now))
        sqs.add(
            SourceModel(
                id=sid,
                project_id=pid,
                website_id=wid,
                current_version_id=rs1,
                draft_spec_json=json.dumps(spec, ensure_ascii=False),
                draft_samples_json="{}",
                draft_updated_at=now,
                created_at=now,
            )
        )
        sqs.flush()
        sqs.add(
            RuleSet(
                id=rs1,
                source_id=sid,
                version=1,
                schema_version=1,
                spec_json=json.dumps(spec, ensure_ascii=False),
                parent_version_id=None,
                origin="manual",
                created_at=now,
            )
        )
        sqs.flush()
        for st, raw_bytes, purl in (
            ("search", (pg_dir / "search.html").read_bytes(), "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7"),
            ("detail", (pg_dir / "detail.html").read_bytes(), "https://fixture.example.test/book/1001.html"),
            ("toc", toc_3ch.encode("utf-8"), "https://fixture.example.test/book/1001/toc.html"),
            ("content", p1_jump_ch3.encode("utf-8"), "https://fixture.example.test/book/1001/ch-1-p1.html"),
        ):
            rel = f"{pid}/{st}.html"
            _, sha, bsz = write_snapshot_atomic(snaps_dir, rel, raw_bytes)
            sn_id = f"na-snap-{st}"
            sqs.add(
                PageSnapshot(
                    id=sn_id,
                    website_id=wid,
                    stage=st,
                    status="captured",
                    rel_path=rel,
                    sha256=sha,
                    byte_size=bsz,
                    encoding="utf-8",
                    page_url=purl,
                    input_kind="fixture",
                    captured_at=now,
                )
            )
            sqs.flush()
            sqs.add(RuleSetSample(rule_set_id=rs1, stage=st, snapshot_id=sn_id))
        sqs.commit()
    engine.dispose()
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
    return db_path, snaps_dir


def _create_missing_p3_sqlite_fixture(tmp_path: Path) -> tuple[Path, Path]:
    db_path = tmp_path / "missing-p3" / "db" / "studio.db"
    snaps_dir = tmp_path / "missing-p3" / "snapshots"
    run_sqlite_migrations(db_path)
    engine = create_sqlite_engine(db_path)
    sf = create_sqlite_session_factory(engine)

    spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_paginated_v1.json").read_text(encoding="utf-8"))
    spec["id"] = "66666666-6666-4666-8666-666666666666"
    pg_dir = FIXTURES_DIR / "novel_site_paginated"
    now = datetime.now(timezone.utc)
    pid, wid, sid, rs1 = "mp3-proj-1", "mp3-site-1", "mp3-src-1", "mp3-rs-v1"

    p2_points_p3 = (
        "<html><body><div id='chapter-content'><p>SECOND-PAGE-UNIQUE-99</p></div>"
        "<a class='next-page' href='/book/1001/sub/ch-1-p3.html'>下一页</a></body></html>"
    )

    with sf() as sqs:
        sqs.add(Project(id=pid, name="云端缺第三页重放标签测试", kind="novel", revision=1, created_at=now, updated_at=now))
        sqs.add(Website(id=wid, project_id=pid, base_url="https://fixture.example.test", fetch_strategy="http", created_at=now))
        sqs.add(
            SourceModel(
                id=sid,
                project_id=pid,
                website_id=wid,
                current_version_id=rs1,
                draft_spec_json=json.dumps(spec, ensure_ascii=False),
                draft_samples_json="{}",
                draft_updated_at=now,
                created_at=now,
            )
        )
        sqs.flush()
        sqs.add(
            RuleSet(
                id=rs1,
                source_id=sid,
                version=1,
                schema_version=1,
                spec_json=json.dumps(spec, ensure_ascii=False),
                parent_version_id=None,
                origin="manual",
                created_at=now,
            )
        )
        sqs.flush()
        for st, raw_bytes, purl in (
            ("search", (pg_dir / "search.html").read_bytes(), "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7"),
            ("detail", (pg_dir / "detail.html").read_bytes(), "https://fixture.example.test/book/1001.html"),
            ("toc", (pg_dir / "toc.html").read_bytes(), "https://fixture.example.test/book/1001/toc.html"),
            ("content", (pg_dir / "book" / "1001" / "ch-1-p1.html").read_bytes(), "https://fixture.example.test/book/1001/ch-1-p1.html"),
        ):
            rel = f"{pid}/{st}.html"
            _, sha, bsz = write_snapshot_atomic(snaps_dir, rel, raw_bytes)
            sn_id = f"mp3-snap-{st}"
            sqs.add(
                PageSnapshot(
                    id=sn_id,
                    website_id=wid,
                    stage=st,
                    status="captured",
                    rel_path=rel,
                    sha256=sha,
                    byte_size=bsz,
                    encoding="utf-8",
                    page_url=purl,
                    input_kind="fixture",
                    captured_at=now,
                )
            )
            sqs.flush()
            sqs.add(RuleSetSample(rule_set_id=rs1, stage=st, snapshot_id=sn_id))

        p2_rel = f"{pid}/content-p2.html"
        _, p2_sha, p2_bsz = write_snapshot_atomic(snaps_dir, p2_rel, p2_points_p3.encode("utf-8"))
        p2_snap_id = "mp3-snap-content-p2"
        sqs.add(
            PageSnapshot(
                id=p2_snap_id,
                website_id=wid,
                stage="content",
                status="captured",
                rel_path=p2_rel,
                sha256=p2_sha,
                byte_size=p2_bsz,
                encoding="utf-8",
                page_url="https://fixture.example.test/book/1001/sub/ch-1-p2.html",
                input_kind="fixture",
                captured_at=now,
            )
        )
        sqs.flush()
        sqs.add(RuleSetContentPage(rule_set_id=rs1, page_index=2, snapshot_id=p2_snap_id))
        sqs.commit()
    engine.dispose()
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
    return db_path, snaps_dir


@pytest.mark.asyncio
async def test_cloud_04_non_adjacent_chapter_stop_and_missing_p3_replay_scope(
    tmp_path: Path, cloud_database_url: str
) -> None:
    import os
    import subprocess
    import sys

    na_db, na_snaps = _create_non_adjacent_3ch_sqlite_fixture(tmp_path / "na-proj")
    mp3_db, mp3_snaps = _create_missing_p3_sqlite_fixture(tmp_path / "mp3-proj")

    app = create_cloud_app(
        CloudConfig(
            database_url=cloud_database_url,
            storage_dir=tmp_path / "cloud-storage-p3-guard",
            signing_secret="cloud-04-p3-guard-secret",
            worker_lease_seconds=20,
        )
    )
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://cloud.test") as client:
            await client.post("/api/v1/auth/register", json={"username": "p3_user", "password": "StrongPassword!9"})
            login = await client.post("/api/v1/auth/login", json={"username": "p3_user", "password": "StrongPassword!9"})
            headers = {"Authorization": f"Bearer {login.json()['token']}"}

            # 1) Non-adjacent Ch1 -> Ch3 jump blocked cleanly by Cloud adapter check & export
            na_pkg, _ = export_sqlite_to_package(sqlite_path=na_db, snapshots_dir=na_snaps, include_samples=True)
            na_prev = (
                await client.post("/api/v1/import/package/preview", headers=headers, json={"package": na_pkg.model_dump(mode="json")})
            ).json()
            na_conf = (
                await client.post(
                    "/api/v1/import/package/confirm",
                    headers=headers,
                    json={"package": na_pkg.model_dump(mode="json"), "previewToken": na_prev["previewToken"]},
                )
            ).json()["project"]
            na_sid = na_conf["project"]["sourceId"]
            na_rs = na_conf["project"]["currentVersionId"]

            na_chk = await client.post(
                "/api/v1/adapters/legado-3/check",
                headers=headers,
                json={"ruleSetId": na_rs, "targetVersion": "3.26101819"},
            )
            assert na_chk.status_code == 200
            assert na_chk.json()["ok"] is False
            assert any(
                d["code"] == "ADAPTER_LEGADO_NON_ADJACENT_CHAPTER_BOUNDARY_UNSUPPORTED"
                and d["fieldPath"] == "content.pagination.nextPageUrl"
                for d in na_chk.json()["diagnostics"]
            )
            na_exp = await client.post(
                f"/api/v1/sources/{na_sid}/export",
                headers=headers,
                json={"ruleSetId": na_rs, "adapterId": "legado-3", "targetVersion": "3.26101819"},
            )
            assert na_exp.status_code == 422
            assert na_exp.json()["error"]["code"] == "ADAPTER_LEGADO_NON_ADJACENT_CHAPTER_BOUNDARY_UNSUPPORTED"
            assert na_exp.json()["error"]["fieldPath"] == "content.pagination.nextPageUrl"

            # 2) Page 1 + Page 2 packaged, but Page 2 points to missing Page 3 -> SQLite CLI, Cloud export, & import preview
            cli_out = tmp_path / "mp3-cli.json"
            env = dict(os.environ)
            env["PYTHONUTF8"] = "1"
            cli_proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "export_sqlite_to_package.py"),
                    "--sqlite-path",
                    str(mp3_db),
                    "--snapshots-dir",
                    str(mp3_snaps),
                    "--include-samples",
                    "--output",
                    str(cli_out),
                    "--json",
                ],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            assert cli_proc.returncode == 0, cli_proc.stderr
            cli_meta = json.loads(cli_proc.stdout)
            assert cli_meta["sampleCount"] == 5
            assert cli_meta["versionReplayScopes"]["1"] == "PARTIAL_SAMPLES_ONLY"
            assert any("MISSING_NEXT_PAGE" in d and "ch-1-p3.html" in d for d in cli_meta["exportDiagnostics"])

            mp3_cli_pkg = json.loads(cli_out.read_text(encoding="utf-8"))
            assert mp3_cli_pkg["versions"][0]["omittedStageBindings"] == []
            assert mp3_cli_pkg["versions"][0]["omittedContentPageCount"] == 0
            assert mp3_cli_pkg["versions"][0]["replayScope"] == "PARTIAL_SAMPLES_ONLY"
            assert any("MISSING_NEXT_PAGE" in d and "ch-1-p3.html" in d for d in mp3_cli_pkg["exportDiagnostics"])

            prev_mp3 = await client.post("/api/v1/import/package/preview", headers=headers, json={"package": mp3_cli_pkg})
            assert prev_mp3.status_code == 200, prev_mp3.text
            assert any("MISSING_NEXT_PAGE" in d and "ch-1-p3.html" in d for d in prev_mp3.json()["diagnostics"])
            conf_mp3 = (
                await client.post(
                    "/api/v1/import/package/confirm",
                    headers=headers,
                    json={"package": mp3_cli_pkg, "previewToken": prev_mp3.json()["previewToken"]},
                )
            ).json()["project"]
            mp3_pid = conf_mp3["project"]["projectId"]

            cloud_mp3_exp = (
                await client.post(
                    f"/api/v1/projects/{mp3_pid}/package/export",
                    headers=headers,
                    json={"includeSamples": True},
                )
            ).json()
            assert len(cloud_mp3_exp["samples"]) == 5
            assert cloud_mp3_exp["versions"][0]["replayScope"] == "PARTIAL_SAMPLES_ONLY"
            assert any("MISSING_NEXT_PAGE" in d and "ch-1-p3.html" in d for d in cloud_mp3_exp["exportDiagnostics"])

            # Tampering declared replayScope to FULL_CHAPTER_REPLAYABLE is caught at import preview via actual replay!
            tampered_pkg = json.loads(json.dumps(cloud_mp3_exp))
            tampered_pkg["exportDiagnostics"] = []
            tampered_pkg["versions"][0]["replayScope"] = "FULL_CHAPTER_REPLAYABLE"
            prev_tampered = await client.post("/api/v1/import/package/preview", headers=headers, json={"package": tampered_pkg})
            assert prev_tampered.status_code == 200
            assert any("MISSING_NEXT_PAGE" in d and "ch-1-p3.html" in d for d in prev_tampered.json()["diagnostics"])
            assert any("PARTIAL_SAMPLES_ONLY" in d and "FULL_CHAPTER_REPLAYABLE" in d for d in prev_tampered.json()["diagnostics"])
    finally:
        app.state.engine.dispose()
