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
from local_engine.db.models import PageSnapshot, Project, RuleSet, RuleSetSample, SourceModel, Website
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
