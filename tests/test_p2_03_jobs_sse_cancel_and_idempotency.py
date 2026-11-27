"""P2-03: Queryable jobs, SSE progress & reconnect resume, idempotency, AI one-time confirmation, and cancel consistency."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest
from sqlalchemy import select

from local_engine.ai import MockProviderState, create_mock_provider_app
from local_engine.config import EngineConfig
from local_engine.db.models import Job, ModelCall, PageSnapshot, Project, RuleCandidate
from local_engine.main import create_app
from tests.helpers import FIXTURES_DIR, REPO_ROOT, find_free_port, run_uvicorn_server, wait_for_port

JOB_EVIDENCE_ARTIFACT = REPO_ROOT / "tests" / "artifacts" / "p2_job_reconnect_and_cancel_evidence.json"


def _parse_sse_frames(raw_text: str) -> list[dict]:
    events = []
    for block in raw_text.replace("\r\n", "\n").split("\n\n"):
        if not block.strip() or block.strip().startswith(":"):
            continue
        data_lines = [line[5:].lstrip() for line in block.split("\n") if line.startswith("data:")]
        if data_lines:
            events.append(json.loads("\n".join(data_lines)))
    return events


@pytest.mark.asyncio
async def test_p2_03_capture_job_sse_reconnect_idempotency_and_cancel(tmp_path: Path) -> None:
    novel_dir = FIXTURES_DIR / "novel_site"
    search_bytes = (novel_dir / "search.html").read_bytes()

    gate_event = threading.Event()
    fetch_count = 0
    fetch_started = threading.Event()

    class GatedSiteHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            nonlocal fetch_count
            path = urlparse(self.path).path
            if path == "/gated-search":
                fetch_count += 1
                fetch_started.set()
                gate_event.wait(timeout=5.0)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(search_bytes)))
                self.end_headers()
                try:
                    self.wfile.write(search_bytes)
                except OSError:
                    pass
                return
            self.send_response(404)
            self.end_headers()

    site_port = find_free_port()
    httpd = ThreadingHTTPServer(("127.0.0.1", site_port), GatedSiteHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    wait_for_port("127.0.0.1", site_port)

    data_dir = tmp_path / "jobs-data"
    port = find_free_port()
    app = create_app(
        EngineConfig(
            host="127.0.0.1",
            port=port,
            data_dir=data_dir,
            runtime_mode="controlled_test",
            allowed_fetch_hosts=[f"127.0.0.1:{site_port}"],
        )
    )
    base = f"http://127.0.0.1:{port}"
    site_url = f"http://127.0.0.1:{site_port}"

    try:
        with run_uvicorn_server(app, host="127.0.0.1", port=port):
            async with httpx.AsyncClient(base_url=base, timeout=15.0) as client:
                sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
                headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

                proj = await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "Job SSE Project", "baseUrl": "https://fixture.example.test"},
                )
                pid = proj.json()["project"]["projectId"]
                wid = proj.json()["project"]["websiteId"]
                rev = proj.json()["project"]["revision"]

                # 1. Start capture job + verify duplicate idempotencyKey returns same jobId & runs once
                idem_key = "capture-search-idem-1"
                j1 = await client.post(
                    f"/api/v1/websites/{wid}/capture/jobs",
                    headers=headers,
                    json={
                        "stage": "search",
                        "mode": "http",
                        "pageUrl": f"{site_url}/gated-search",
                        "expectedRevision": rev,
                        "idempotencyKey": idem_key,
                    },
                )
                assert j1.status_code == 202, j1.text
                job1_id = j1.json()["jobId"]
                assert j1.json()["deduplicated"] is False

                j1_dup = await client.post(
                    f"/api/v1/websites/{wid}/capture/jobs",
                    headers=headers,
                    json={
                        "stage": "search",
                        "mode": "http",
                        "pageUrl": f"{site_url}/gated-search",
                        "expectedRevision": rev,
                        "idempotencyKey": idem_key,
                    },
                )
                assert j1_dup.status_code == 202
                assert j1_dup.json()["jobId"] == job1_id
                assert j1_dup.json()["deduplicated"] is True

                assert fetch_started.wait(timeout=3.0), "Capture fetch should have started"

                # 2. Connect SSE, read initial events, disconnect mid-stream, release gate, reconnect via Last-Event-ID
                first_chunk_events: list[dict] = []
                async with client.stream("GET", f"/api/v1/jobs/{job1_id}/events", headers=headers) as stream_resp:
                    assert stream_resp.status_code == 200
                    buf = ""
                    async for text_chunk in stream_resp.aiter_text():
                        buf += text_chunk
                        parsed = _parse_sse_frames(buf)
                        if parsed:
                            first_chunk_events = parsed
                            if any(ev["progress"] >= 45 for ev in first_chunk_events):
                                break

                assert len(first_chunk_events) >= 2
                disconnect_seq = first_chunk_events[-1]["seq"]

                # Release gated upstream HTTP response while disconnected
                gate_event.set()

                # Reconnect using Last-Event-ID header to resume exact remaining events
                resumed_events: list[dict] = []
                async with client.stream(
                    "GET",
                    f"/api/v1/jobs/{job1_id}/events",
                    headers={**headers, "Last-Event-ID": str(disconnect_seq)},
                ) as resume_resp:
                    assert resume_resp.status_code == 200
                    full_buf = ""
                    async for text_chunk in resume_resp.aiter_text():
                        full_buf += text_chunk
                    resumed_events = _parse_sse_frames(full_buf)

                assert resumed_events, "Expected remaining SSE events after reconnect"
                assert all(ev["seq"] > disconnect_seq for ev in resumed_events)
                assert resumed_events[-1]["status"] == "SUCCEEDED"
                assert fetch_count == 1

                # Poll GET /jobs/{id} confirms identical state & snapshot bound
                polled_1 = await client.get(f"/api/v1/jobs/{job1_id}", headers=headers)
                assert polled_1.status_code == 200
                assert polled_1.json()["status"] == "SUCCEEDED"
                assert polled_1.json()["result"]["stage"] == "search"

                after_job1_proj = await client.get(f"/api/v1/projects/{pid}", headers=headers)
                rev_after_j1 = after_job1_proj.json()["project"]["revision"]
                assert rev_after_j1 == rev + 1
                assert len(list((data_dir / "snapshots").rglob("*.html"))) == 1

                # 3. Cancel in-flight capture job and verify zero side effects
                gate_event.clear()
                fetch_started.clear()
                j2 = await client.post(
                    f"/api/v1/websites/{wid}/capture/jobs",
                    headers=headers,
                    json={
                        "stage": "detail",
                        "mode": "http",
                        "pageUrl": f"{site_url}/gated-search",
                        "expectedRevision": rev_after_j1,
                        "idempotencyKey": "capture-detail-cancel-1",
                    },
                )
                assert j2.status_code == 202
                job2_id = j2.json()["jobId"]
                assert fetch_started.wait(timeout=3.0)

                cancel_resp = await client.post(f"/api/v1/jobs/{job2_id}/cancel", headers=headers)
                assert cancel_resp.status_code == 200
                assert cancel_resp.json()["status"] == "CANCELLED"

                # Release gated handler late and ensure job remains CANCELLED with zero DB/disk changes
                gate_event.set()
                await asyncio.sleep(0.25)

                polled_2 = await client.get(f"/api/v1/jobs/{job2_id}", headers=headers)
                assert polled_2.status_code == 200
                assert polled_2.json()["status"] == "CANCELLED"

                after_cancel_proj = await client.get(f"/api/v1/projects/{pid}", headers=headers)
                assert after_cancel_proj.json()["project"]["revision"] == rev_after_j1
                assert "detail" not in after_cancel_proj.json()["stageSnapshots"]
                assert len(list((data_dir / "snapshots").rglob("*.html"))) == 1

                with app.state.session_factory() as db_sess:
                    snaps = db_sess.execute(select(PageSnapshot)).scalars().all()
                    assert len(snaps) == 1

                JOB_EVIDENCE_ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
                JOB_EVIDENCE_ARTIFACT.write_text(
                    json.dumps(
                        {
                            "captureJobId": job1_id,
                            "disconnectSeq": disconnect_seq,
                            "beforeDisconnectEvents": first_chunk_events,
                            "afterReconnectEvents": resumed_events,
                            "cancelledJob": polled_2.json(),
                            "snapshotFilesCountAfterCancel": len(list((data_dir / "snapshots").rglob("*.html"))),
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )
    finally:
        gate_event.set()
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.asyncio
async def test_p2_03_ai_job_confirmation_no_duplicate_retry_cancel_and_restart_recovery(tmp_path: Path) -> None:
    novel_dir = FIXTURES_DIR / "novel_site"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    mock_state = MockProviderState(
        expected_api_key="sk-p2-job-secret",
        scenario="valid",
        timeout_delay_seconds=1.2,
        valid_spec_payload=valid_spec,
    )
    mock_app = create_mock_provider_app(mock_state)
    mock_port = find_free_port()

    data_dir = tmp_path / "ai-jobs-data"
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=data_dir))
    base = f"http://127.0.0.1:{port}"

    with run_uvicorn_server(mock_app, host="127.0.0.1", port=mock_port), run_uvicorn_server(
        app, host="127.0.0.1", port=port
    ):
        async with httpx.AsyncClient(base_url=base, timeout=15.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            await client.post(
                "/api/v1/ai/providers",
                headers=headers,
                json={
                    "providerId": "mock-p2",
                    "name": "Mock P2 AI",
                    "endpoint": f"http://127.0.0.1:{mock_port}",
                    "defaultModel": "mock-novel-v1",
                    "apiKey": "sk-p2-job-secret",
                    "timeoutSeconds": 3.0,
                },
            )
            await client.put(
                "/api/v1/ai/bindings/rule_candidate",
                headers=headers,
                json={"providerId": "mock-p2", "model": "mock-novel-v1"},
            )

            proj = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "AI Job Project", "baseUrl": "https://fixture.example.test"},
            )
            pid = proj.json()["project"]["projectId"]
            wid = proj.json()["project"]["websiteId"]
            rev = proj.json()["project"]["revision"]

            await client.post(
                f"/api/v1/websites/{wid}/capture",
                headers=headers,
                json={
                    "stage": "search",
                    "mode": "manual",
                    "pageUrl": "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7",
                    "html": (novel_dir / "search.html").read_text(encoding="utf-8"),
                    "expectedRevision": rev,
                },
            )

            pre1 = await client.post(
                "/api/v1/rules/generate/preview-payload",
                headers=headers,
                json={"projectId": pid, "stage": "search", "maxSnippetChars": 500},
            )
            tok1 = pre1.json()["previewToken"]

            # Unconfirmed AI job rejected before queueing
            unconf = await client.post(
                "/api/v1/rules/generate/jobs",
                headers=headers,
                json={"projectId": pid, "stage": "search", "userConfirmedSend": False, "previewToken": tok1},
            )
            assert unconf.status_code == 422
            assert unconf.json()["error"]["code"] == "AI_SEND_CONFIRMATION_REQUIRED"
            assert mock_state.chat_completion_calls == 0

            # Submit confirmed AI job + duplicate idempotencyKey + different key with same token
            ai_job = await client.post(
                "/api/v1/rules/generate/jobs",
                headers=headers,
                json={
                    "projectId": pid,
                    "stage": "search",
                    "maxSnippetChars": 500,
                    "userConfirmedSend": True,
                    "previewToken": tok1,
                    "idempotencyKey": "ai-job-idem-1",
                },
            )
            assert ai_job.status_code == 202
            ai_job_id = ai_job.json()["jobId"]

            ai_job_dup = await client.post(
                "/api/v1/rules/generate/jobs",
                headers=headers,
                json={
                    "projectId": pid,
                    "stage": "search",
                    "maxSnippetChars": 500,
                    "userConfirmedSend": True,
                    "previewToken": tok1,
                    "idempotencyKey": "ai-job-idem-1",
                },
            )
            assert ai_job_dup.status_code == 202
            assert ai_job_dup.json()["jobId"] == ai_job_id
            assert ai_job_dup.json()["deduplicated"] is True

            # Re-submitting same confirmed previewToken under a NEW idempotencyKey must be rejected (no double charge!)
            ai_job_replay = await client.post(
                "/api/v1/rules/generate/jobs",
                headers=headers,
                json={
                    "projectId": pid,
                    "stage": "search",
                    "maxSnippetChars": 500,
                    "userConfirmedSend": True,
                    "previewToken": tok1,
                    "idempotencyKey": "ai-job-idem-OTHER",
                },
            )
            assert ai_job_replay.status_code == 409
            assert ai_job_replay.json()["error"]["code"] == "AI_PREVIEW_ALREADY_CONSUMED"

            # Wait for SSE completion
            async with client.stream("GET", f"/api/v1/jobs/{ai_job_id}/events", headers=headers) as stream:
                async for _ in stream.aiter_text():
                    pass

            done_job = await client.get(f"/api/v1/jobs/{ai_job_id}", headers=headers)
            assert done_job.json()["status"] == "SUCCEEDED"
            assert mock_state.chat_completion_calls == 1

            # Cancel slow AI job mid-flight -> no candidate added
            mock_state.scenario = "timeout"
            pre2 = await client.post(
                "/api/v1/rules/generate/preview-payload",
                headers=headers,
                json={"projectId": pid, "stage": "search", "maxSnippetChars": 500},
            )
            tok2 = pre2.json()["previewToken"]
            slow_ai = await client.post(
                "/api/v1/rules/generate/jobs",
                headers=headers,
                json={
                    "projectId": pid,
                    "stage": "search",
                    "maxSnippetChars": 500,
                    "userConfirmedSend": True,
                    "previewToken": tok2,
                    "idempotencyKey": "ai-job-cancel-1",
                },
            )
            assert slow_ai.status_code == 202
            slow_id = slow_ai.json()["jobId"]
            await asyncio.sleep(0.15)
            cancelled = await client.post(f"/api/v1/jobs/{slow_id}/cancel", headers=headers)
            assert cancelled.status_code == 200
            assert cancelled.json()["status"] == "CANCELLED"
            await asyncio.sleep(0.3)

            with app.state.session_factory() as db_sess:
                cands = db_sess.execute(select(RuleCandidate).where(RuleCandidate.project_id == pid)).scalars().all()
                assert len(cands) == 1

            # Simulate interrupted RUNNING job left over in DB -> restart recovers it as FAILED (ENGINE_RESTARTED)
            with app.state.session_factory() as db_sess:
                from datetime import datetime, timezone
                now = datetime.now(timezone.utc)
                db_sess.add(
                    Job(
                        id="interrupted-job-1",
                        project_id=pid,
                        operation="capture_snapshot",
                        status="RUNNING",
                        progress=50,
                        message="running before crash",
                        created_at=now,
                        updated_at=now,
                    )
                )
                db_sess.commit()

    port2 = find_free_port()
    app2 = create_app(EngineConfig(host="127.0.0.1", port=port2, data_dir=data_dir))
    with app2.state.session_factory() as db_sess:
        recovered = db_sess.get(Job, "interrupted-job-1")
        assert recovered is not None
        assert recovered.status == "FAILED"
        assert recovered.error_code == "ENGINE_RESTARTED"
    app2.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_p2_03_atomic_transaction_rollback_on_terminal_write_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    novel_dir = FIXTURES_DIR / "novel_site"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    mock_state = MockProviderState(
        expected_api_key="sk-p2-rollback-secret",
        scenario="valid",
        valid_spec_payload=valid_spec,
    )
    mock_app = create_mock_provider_app(mock_state)
    mock_port = find_free_port()

    data_dir = tmp_path / "atomic-rollback-data"
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=data_dir))
    base = f"http://127.0.0.1:{port}"

    with run_uvicorn_server(mock_app, host="127.0.0.1", port=mock_port), run_uvicorn_server(
        app, host="127.0.0.1", port=port
    ):
        async with httpx.AsyncClient(base_url=base, timeout=15.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            proj = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "Atomic Rollback Project", "baseUrl": "https://fixture.example.test"},
            )
            pid = proj.json()["project"]["projectId"]
            wid = proj.json()["project"]["websiteId"]
            initial_rev = proj.json()["project"]["revision"]

            # 1. Inject terminal-state write failure into capture job -> entire transaction & disk file must roll back
            orig_write_terminal = app.state.job_manager._write_terminal_in_tx

            def _boom_terminal(*args, **kwargs):
                raise RuntimeError("injected terminal-state write failure")

            monkeypatch.setattr(app.state.job_manager, "_write_terminal_in_tx", _boom_terminal)

            cap_job = await client.post(
                f"/api/v1/websites/{wid}/capture/jobs",
                headers=headers,
                json={
                    "stage": "search",
                    "mode": "manual",
                    "pageUrl": "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7",
                    "html": (novel_dir / "search.html").read_text(encoding="utf-8"),
                    "expectedRevision": initial_rev,
                    "idempotencyKey": "atomic-cap-fail-1",
                },
            )
            assert cap_job.status_code == 202
            cap_job_id = cap_job.json()["jobId"]

            async with client.stream("GET", f"/api/v1/jobs/{cap_job_id}/events", headers=headers) as stream:
                async for _ in stream.aiter_text():
                    pass

            cap_polled = await client.get(f"/api/v1/jobs/{cap_job_id}", headers=headers)
            assert cap_polled.json()["status"] == "FAILED"
            assert cap_polled.json()["errorCode"] == "JOB_INTERNAL_ERROR"

            proj_after_cap_fail = await client.get(f"/api/v1/projects/{pid}", headers=headers)
            assert proj_after_cap_fail.json()["project"]["revision"] == initial_rev
            assert "search" not in proj_after_cap_fail.json()["stageSnapshots"]
            assert list((data_dir / "snapshots").rglob("*.html")) == []

            with app.state.session_factory() as db_sess:
                assert db_sess.execute(select(PageSnapshot)).scalars().all() == []

            # 2. Restore helper, upload sample normally, then inject terminal failure into AI candidate job
            monkeypatch.setattr(app.state.job_manager, "_write_terminal_in_tx", orig_write_terminal)
            cap_ok = await client.post(
                f"/api/v1/websites/{wid}/capture",
                headers=headers,
                json={
                    "stage": "search",
                    "mode": "manual",
                    "pageUrl": "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7",
                    "html": (novel_dir / "search.html").read_text(encoding="utf-8"),
                    "expectedRevision": initial_rev,
                },
            )
            assert cap_ok.status_code == 200

            await client.post(
                "/api/v1/ai/providers",
                headers=headers,
                json={
                    "providerId": "mock-rollback",
                    "name": "Mock Rollback AI",
                    "endpoint": f"http://127.0.0.1:{mock_port}",
                    "defaultModel": "mock-novel-v1",
                    "apiKey": "sk-p2-rollback-secret",
                    "timeoutSeconds": 3.0,
                },
            )
            await client.put(
                "/api/v1/ai/bindings/rule_candidate",
                headers=headers,
                json={"providerId": "mock-rollback", "model": "mock-novel-v1"},
            )

            pre = await client.post(
                "/api/v1/rules/generate/preview-payload",
                headers=headers,
                json={"projectId": pid, "stage": "search", "maxSnippetChars": 500},
            )
            tok = pre.json()["previewToken"]

            monkeypatch.setattr(app.state.job_manager, "_write_terminal_in_tx", _boom_terminal)
            ai_fail_job = await client.post(
                "/api/v1/rules/generate/jobs",
                headers=headers,
                json={
                    "projectId": pid,
                    "stage": "search",
                    "maxSnippetChars": 500,
                    "userConfirmedSend": True,
                    "previewToken": tok,
                    "idempotencyKey": "atomic-ai-fail-1",
                },
            )
            assert ai_fail_job.status_code == 202
            ai_job_id = ai_fail_job.json()["jobId"]

            async with client.stream("GET", f"/api/v1/jobs/{ai_job_id}/events", headers=headers) as stream:
                async for _ in stream.aiter_text():
                    pass

            ai_polled = await client.get(f"/api/v1/jobs/{ai_job_id}", headers=headers)
            assert ai_polled.json()["status"] == "FAILED"
            assert ai_polled.json()["errorCode"] == "JOB_INTERNAL_ERROR"
            assert mock_state.chat_completion_calls == 1

            with app.state.session_factory() as db_sess:
                assert db_sess.execute(select(RuleCandidate).where(RuleCandidate.project_id == pid)).scalars().all() == []
                assert db_sess.execute(select(ModelCall).where(ModelCall.project_id == pid)).scalars().all() == []


@pytest.mark.asyncio
async def test_p2_03_ai_repreview_new_attempt_after_failure_and_idempotency_conflict(tmp_path: Path) -> None:
    novel_dir = FIXTURES_DIR / "novel_site"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    mock_state = MockProviderState(
        expected_api_key="sk-p2-retry-secret",
        scenario="invalid_json",
        valid_spec_payload=valid_spec,
    )
    mock_app = create_mock_provider_app(mock_state)
    mock_port = find_free_port()

    data_dir = tmp_path / "ai-retry-idem-data"
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=data_dir))
    base = f"http://127.0.0.1:{port}"

    with run_uvicorn_server(mock_app, host="127.0.0.1", port=mock_port), run_uvicorn_server(
        app, host="127.0.0.1", port=port
    ):
        async with httpx.AsyncClient(base_url=base, timeout=15.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            await client.post(
                "/api/v1/ai/providers",
                headers=headers,
                json={
                    "providerId": "mock-retry",
                    "name": "Mock Retry AI",
                    "endpoint": f"http://127.0.0.1:{mock_port}",
                    "defaultModel": "mock-novel-v1",
                    "apiKey": "sk-p2-retry-secret",
                    "timeoutSeconds": 3.0,
                },
            )
            await client.put(
                "/api/v1/ai/bindings/rule_candidate",
                headers=headers,
                json={"providerId": "mock-retry", "model": "mock-novel-v1"},
            )

            proj = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "AI Retry Idempotency Project", "baseUrl": "https://fixture.example.test"},
            )
            pid = proj.json()["project"]["projectId"]
            wid = proj.json()["project"]["websiteId"]
            rev = proj.json()["project"]["revision"]

            # Capture idempotency conflict check when payload differs
            cap_req_a = {
                "stage": "search",
                "mode": "manual",
                "pageUrl": "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7",
                "html": (novel_dir / "search.html").read_text(encoding="utf-8"),
                "expectedRevision": rev,
                "idempotencyKey": "cap-key-1",
            }
            cap_a = await client.post(f"/api/v1/websites/{wid}/capture/jobs", headers=headers, json=cap_req_a)
            assert cap_a.status_code == 202
            async with client.stream("GET", f"/api/v1/jobs/{cap_a.json()['jobId']}/events", headers=headers) as st:
                async for _ in st.aiter_text():
                    pass

            cap_conflict = await client.post(
                f"/api/v1/websites/{wid}/capture/jobs",
                headers=headers,
                json={**cap_req_a, "pageUrl": "https://fixture.example.test/search?q=other"},
            )
            assert cap_conflict.status_code == 409
            assert cap_conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"

            # Attempt 1: fails due to invalid JSON from mock provider
            pre1 = await client.post(
                "/api/v1/rules/generate/preview-payload",
                headers=headers,
                json={"projectId": pid, "stage": "search", "maxSnippetChars": 500},
            )
            tok1 = pre1.json()["previewToken"]
            digest1 = pre1.json()["previewDigest"]

            req1 = {
                "projectId": pid,
                "stage": "search",
                "maxSnippetChars": 500,
                "userConfirmedSend": True,
                "previewToken": tok1,
                "idempotencyKey": "ai-attempt-1",
            }
            j1 = await client.post("/api/v1/rules/generate/jobs", headers=headers, json=req1)
            assert j1.status_code == 202
            j1_id = j1.json()["jobId"]

            async with client.stream("GET", f"/api/v1/jobs/{j1_id}/events", headers=headers) as stream:
                async for _ in stream.aiter_text():
                    pass

            j1_done = await client.get(f"/api/v1/jobs/{j1_id}", headers=headers)
            assert j1_done.json()["status"] == "FAILED"
            assert mock_state.chat_completion_calls == 1

            # Duplicate submit of confirmation #1 -> returns same job1, provider still called 1x
            j1_dup = await client.post("/api/v1/rules/generate/jobs", headers=headers, json=req1)
            assert j1_dup.status_code == 202
            assert j1_dup.json()["jobId"] == j1_id
            assert j1_dup.json()["deduplicated"] is True
            assert mock_state.chat_completion_calls == 1

            # Reusing idempotencyKey "ai-attempt-1" with different parameters -> 409 IDEMPOTENCY_KEY_CONFLICT
            j1_conflict = await client.post(
                "/api/v1/rules/generate/jobs",
                headers=headers,
                json={**req1, "failureContext": "tampered"},
            )
            assert j1_conflict.status_code == 409
            assert j1_conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"

            # Attempt 2: switch provider to valid, re-preview identical content -> same digest, NEW previewToken -> NEW job!
            mock_state.scenario = "valid"
            pre2 = await client.post(
                "/api/v1/rules/generate/preview-payload",
                headers=headers,
                json={"projectId": pid, "stage": "search", "maxSnippetChars": 500},
            )
            tok2 = pre2.json()["previewToken"]
            digest2 = pre2.json()["previewDigest"]
            assert digest2 == digest1
            assert tok2 != tok1

            # Reusing old key "ai-attempt-1" with new previewToken tok2 must also be rejected as IDEMPOTENCY_KEY_CONFLICT
            old_key_conflict = await client.post(
                "/api/v1/rules/generate/jobs",
                headers=headers,
                json={**req1, "previewToken": tok2},
            )
            assert old_key_conflict.status_code == 409
            assert old_key_conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"

            req2 = {
                "projectId": pid,
                "stage": "search",
                "maxSnippetChars": 500,
                "userConfirmedSend": True,
                "previewToken": tok2,
                "idempotencyKey": "ai-attempt-2",
            }
            j2 = await client.post("/api/v1/rules/generate/jobs", headers=headers, json=req2)
            assert j2.status_code == 202
            j2_id = j2.json()["jobId"]
            assert j2_id != j1_id
            assert j2.json()["deduplicated"] is False

            async with client.stream("GET", f"/api/v1/jobs/{j2_id}/events", headers=headers) as stream:
                async for _ in stream.aiter_text():
                    pass

            j2_done = await client.get(f"/api/v1/jobs/{j2_id}", headers=headers)
            assert j2_done.json()["status"] == "SUCCEEDED"
            assert mock_state.chat_completion_calls == 2

            # Duplicate submit of confirmation #2 -> returns same job2, provider still called 2x total
            j2_dup = await client.post("/api/v1/rules/generate/jobs", headers=headers, json=req2)
            assert j2_dup.status_code == 202
            assert j2_dup.json()["jobId"] == j2_id
            assert j2_dup.json()["deduplicated"] is True
            assert mock_state.chat_completion_calls == 2

            with app.state.session_factory() as db_sess:
                cands = db_sess.execute(select(RuleCandidate).where(RuleCandidate.project_id == pid)).scalars().all()
                assert len(cands) == 1
