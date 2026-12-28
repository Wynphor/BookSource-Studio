"""P3-02: Task bindings, failure context preview, structured review/repair, patch/adapter/retest gating, timeout, cancel, and redaction."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from local_engine.ai import MockProviderState, create_mock_provider_app
from local_engine.config import EngineConfig
from local_engine.db.models import ModelCall, RepairRun, RuleSet
from local_engine.main import create_app
from tests.helpers import FIXTURES_DIR, find_free_port, run_uvicorn_server


async def _wait_job_terminal(client: httpx.AsyncClient, headers: dict[str, str], job_id: str) -> dict:
    async with client.stream("GET", f"/api/v1/jobs/{job_id}/events", headers=headers) as stream:
        async for _ in stream.aiter_text():
            pass
    resp = await client.get(f"/api/v1/jobs/{job_id}", headers=headers)
    assert resp.status_code == 200
    return resp.json()


@pytest.mark.asyncio
async def test_p3_02_task_bindings_preview_patch_validation_retest_timeout_and_cancel(tmp_path: Path) -> None:
    novel_dir = FIXTURES_DIR / "novel_site"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))

    # Three distinct providers & secret keys for generation, review, and repair
    gen_secret = "sk-p3-gen-secret-111"
    rev_secret = "sk-p3-rev-secret-222"
    rep_secret = "sk-p3-rep-secret-333"

    gen_state = MockProviderState(expected_api_key=gen_secret, models=["mock-gen-v1"], valid_spec_payload=valid_spec)
    rev_state = MockProviderState(expected_api_key=rev_secret, models=["mock-review-v1"])
    rep_state = MockProviderState(expected_api_key=rep_secret, models=["mock-repair-v1"], timeout_delay_seconds=0.8)

    gen_port = find_free_port()
    rev_port = find_free_port()
    rep_port = find_free_port()

    engine_port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=engine_port, data_dir=tmp_path / "p3-02-data"))
    base = f"http://127.0.0.1:{engine_port}"

    with (
        run_uvicorn_server(create_mock_provider_app(gen_state), host="127.0.0.1", port=gen_port),
        run_uvicorn_server(create_mock_provider_app(rev_state), host="127.0.0.1", port=rev_port),
        run_uvicorn_server(create_mock_provider_app(rep_state), host="127.0.0.1", port=rep_port),
        run_uvicorn_server(app, host="127.0.0.1", port=engine_port),
    ):
        async with httpx.AsyncClient(base_url=base, timeout=20.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            # Register 3 providers & bind 3 distinct tasks
            for pid_name, port_num, model_name, sec, task_name, timeout_s in (
                ("prov-gen", gen_port, "mock-gen-v1", gen_secret, "rule_candidate", 3.0),
                ("prov-review", rev_port, "mock-review-v1", rev_secret, "rule_review", 3.0),
                ("prov-repair", rep_port, "mock-repair-v1", rep_secret, "rule_repair", 0.35),
            ):
                p_resp = await client.post(
                    "/api/v1/ai/providers",
                    headers=headers,
                    json={
                        "providerId": pid_name,
                        "name": f"Provider {pid_name}",
                        "endpoint": f"http://127.0.0.1:{port_num}",
                        "defaultModel": model_name,
                        "apiKey": sec,
                        "timeoutSeconds": timeout_s,
                    },
                )
                assert p_resp.status_code == 200
                assert sec not in p_resp.text
                b_resp = await client.put(
                    f"/api/v1/ai/bindings/{task_name}",
                    headers=headers,
                    json={"providerId": pid_name, "model": model_name},
                )
                assert b_resp.status_code == 200
                assert b_resp.json()["model"] == model_name

            # Create project, upload 4 baseline samples, set valid_novel_v1, test & save v1
            proj = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "P3 审查修复项目", "baseUrl": "https://fixture.example.test"},
            )
            pid = proj.json()["project"]["projectId"]
            wid = proj.json()["project"]["websiteId"]
            sid = proj.json()["project"]["sourceId"]
            rev = proj.json()["project"]["revision"]

            init_spec = json.loads(json.dumps(valid_spec))
            init_spec["id"] = sid
            patch_res = await client.patch(
                f"/api/v1/projects/{pid}",
                headers=headers,
                json={"expectedRevision": rev, "draftSpec": init_spec},
            )
            rev = patch_res.json()["project"]["revision"]

            for st, url, fname in (
                ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
                ("detail", "https://fixture.example.test/book/1001.html", "detail.html"),
                ("toc", "https://fixture.example.test/book/1001/toc.html", "toc.html"),
                ("content", "https://fixture.example.test/book/1001/ch-1.html", "chapter1.html"),
            ):
                cap = await client.post(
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
                assert cap.status_code == 200
                rev = cap.json()["projectRevision"]

            chain_ok = await client.post("/api/v1/tests/runs", headers=headers, json={"projectId": pid, "keyword": "星海"})
            assert chain_ok.status_code == 200 and chain_ok.json()["ok"] is True
            v1_resp = await client.post(
                f"/api/v1/sources/{sid}/versions",
                headers=headers,
                json={"expectedRevision": rev, "origin": "manual"},
            )
            assert v1_resp.status_code == 201
            rev += 1

            # Capture changed TOC structure -> 4-stage chain test fails on toc
            cap_changed = await client.post(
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
            assert cap_changed.status_code == 200
            rev = cap_changed.json()["projectRevision"]
            changed_toc_snap_id = cap_changed.json()["snapshot"]["snapshotId"]

            chain_fail = await client.post("/api/v1/tests/runs", headers=headers, json={"projectId": pid, "keyword": "星海"})
            assert chain_fail.status_code == 200 and chain_fail.json()["ok"] is False
            fail_run_id = chain_fail.json()["runId"]
            assert chain_fail.json()["stages"]["toc"]["ok"] is False

            # Cannot initiate repair from passing stage_debug
            passing_dbg = await client.post(
                "/api/v1/repairs/preview-payload",
                headers=headers,
                json={"projectId": pid, "task": "rule_review", "triggerKind": "stage_debug", "stage": "search"},
            )
            assert passing_dbg.status_code == 422
            assert passing_dbg.json()["error"]["code"] == "SOURCE_TEST_NOT_FAILED"

            # 1. Preview & run rule_review from failed chain_test (routed strictly to prov-review / mock-review-v1)
            rev_prev = await client.post(
                "/api/v1/repairs/preview-payload",
                headers=headers,
                json={
                    "projectId": pid,
                    "task": "rule_review",
                    "triggerKind": "chain_test",
                    "testRunId": fail_run_id,
                    "maxSnippetChars": 2000,
                    "userNote": "目录结构改版",
                },
            )
            assert rev_prev.status_code == 200
            rp = rev_prev.json()
            assert rp["configured"] is True
            assert rp["providerId"] == "prov-review"
            assert rp["model"] == "mock-review-v1"
            assert rp["affectedStages"] == ["toc"]
            assert rp["ruleFields"]["toc"]["listSelector"] == "#chapter-list > li > a"
            assert rp["sampleSnippets"][0]["snapshotId"] == changed_toc_snap_id
            assert "catalog-panel" in rp["sampleSnippets"][0]["htmlSnippet"]
            assert any(d["code"] == "EMPTY_LIST_MATCH" for d in rp["failureDiagnostics"])
            rev_tok = rp["previewToken"]

            # Unconfirmed & tampered preview checks -> 0 calls
            unconf = await client.post(
                "/api/v1/repairs/jobs",
                headers=headers,
                json={
                    "projectId": pid,
                    "task": "rule_review",
                    "triggerKind": "chain_test",
                    "testRunId": fail_run_id,
                    "userConfirmedSend": False,
                    "previewToken": rev_tok,
                },
            )
            assert unconf.status_code == 422
            assert unconf.json()["error"]["code"] == "AI_SEND_CONFIRMATION_REQUIRED"

            tampered = await client.post(
                "/api/v1/repairs/jobs",
                headers=headers,
                json={
                    "projectId": pid,
                    "task": "rule_review",
                    "triggerKind": "chain_test",
                    "testRunId": fail_run_id,
                    "maxSnippetChars": 2000,
                    "userNote": "tampered-note",
                    "userConfirmedSend": True,
                    "previewToken": rev_tok,
                    "idempotencyKey": "rev-tamper-1",
                },
            )
            assert tampered.status_code == 409
            assert tampered.json()["error"]["code"] == "AI_PREVIEW_STALE"
            assert rev_state.chat_completion_calls == 0

            # Submit confirmed rule_review job + duplicate idempotency + token replay check
            rev_job_req = {
                "projectId": pid,
                "task": "rule_review",
                "triggerKind": "chain_test",
                "testRunId": fail_run_id,
                "maxSnippetChars": 2000,
                "userNote": "目录结构改版",
                "userConfirmedSend": True,
                "previewToken": rev_tok,
                "idempotencyKey": "rev-job-1",
            }
            rj1 = await client.post("/api/v1/repairs/jobs", headers=headers, json=rev_job_req)
            assert rj1.status_code == 202
            rj1_id = rj1.json()["jobId"]

            rj1_dup = await client.post("/api/v1/repairs/jobs", headers=headers, json=rev_job_req)
            assert rj1_dup.status_code == 202 and rj1_dup.json()["deduplicated"] is True and rj1_dup.json()["jobId"] == rj1_id

            rj1_replay = await client.post(
                "/api/v1/repairs/jobs",
                headers=headers,
                json={**rev_job_req, "idempotencyKey": "rev-job-OTHER"},
            )
            assert rj1_replay.status_code == 409 and rj1_replay.json()["error"]["code"] == "AI_PREVIEW_ALREADY_CONSUMED"

            rj1_done = await _wait_job_terminal(client, headers, rj1_id)
            assert rj1_done["status"] == "SUCCEEDED"
            review_id = rj1_done["result"]["repairId"]
            assert rev_state.chat_completion_calls == 1
            assert gen_state.chat_completion_calls == 0
            assert rep_state.chat_completion_calls == 0

            review_detail = (await client.get(f"/api/v1/repairs/{review_id}", headers=headers)).json()
            assert review_detail["task"] == "rule_review"
            assert review_detail["status"] == "REVIEW_REQUIRED"
            assert review_detail["reviewFindings"][0]["fieldPath"] == "toc.listSelector"

            # 2. Test rule_repair validation & failure modes (from stage_debug trigger!)
            async def _submit_repair(scenario_name: str, *, idem: str) -> tuple[dict, dict | None]:
                rep_state.repair_scenario = scenario_name
                pre = await client.post(
                    "/api/v1/repairs/preview-payload",
                    headers=headers,
                    json={
                        "projectId": pid,
                        "task": "rule_repair",
                        "triggerKind": "stage_debug",
                        "stage": "toc",
                        "reviewRunId": review_id,
                        "targetAdapters": [{"adapterId": "legado-3", "targetVersion": "3.26101819"}],
                        "maxSnippetChars": 2000,
                    },
                )
                assert pre.status_code == 200
                assert pre.json()["providerId"] == "prov-repair"
                assert pre.json()["model"] == "mock-repair-v1"
                tok = pre.json()["previewToken"]
                job_resp = await client.post(
                    "/api/v1/repairs/jobs",
                    headers=headers,
                    json={
                        "projectId": pid,
                        "task": "rule_repair",
                        "triggerKind": "stage_debug",
                        "stage": "toc",
                        "reviewRunId": review_id,
                        "targetAdapters": [{"adapterId": "legado-3", "targetVersion": "3.26101819"}],
                        "maxSnippetChars": 2000,
                        "userConfirmedSend": True,
                        "previewToken": tok,
                        "idempotencyKey": idem,
                    },
                )
                assert job_resp.status_code == 202
                done = await _wait_job_terminal(client, headers, job_resp.json()["jobId"])
                rep_id = (done.get("result") or {}).get("repairId")
                rep_obj = (await client.get(f"/api/v1/repairs/{rep_id}", headers=headers)).json() if rep_id else None
                return done, rep_obj

            # 2a. Forbidden field mutation -> RETEST_FAILED (REPAIR_FIELD_NOT_ALLOWED)
            _, rep_forbidden = await _submit_repair("repair_forbidden_field", idem="rep-forbid-1")
            assert rep_forbidden is not None
            assert rep_forbidden["status"] == "RETEST_FAILED"
            assert rep_forbidden["patchValid"] is False
            assert rep_forbidden["errorCode"] == "REPAIR_FIELD_NOT_ALLOWED"

            # 2b. Invalid selector (XPath) -> RETEST_FAILED (schemaValid=False)
            _, rep_xpath = await _submit_repair("repair_invalid_selector", idem="rep-xpath-1")
            assert rep_xpath is not None
            assert rep_xpath["status"] == "RETEST_FAILED"
            assert rep_xpath["patchValid"] is True and rep_xpath["schemaValid"] is False

            # 2c. Retest fail -> RETEST_FAILED (retestOk=False)
            _, rep_retest_fail = await _submit_repair("repair_retest_fail", idem="rep-retest-fail-1")
            assert rep_retest_fail is not None
            assert rep_retest_fail["status"] == "RETEST_FAILED"
            assert rep_retest_fail["patchValid"] is True and rep_retest_fail["schemaValid"] is True
            assert rep_retest_fail["adapterValid"] is True and rep_retest_fail["retestOk"] is False

            # 2d. Model timeout -> Job FAILED + RepairRun FAILED (AI_TIMEOUT)
            timeout_job, rep_timeout = await _submit_repair("timeout", idem="rep-timeout-1")
            assert timeout_job["status"] == "FAILED"
            assert timeout_job["errorCode"] == "AI_TIMEOUT"
            assert rep_timeout is not None and rep_timeout["status"] == "FAILED"

            # 2e. Cancel in-flight repair job -> Job CANCELLED, zero RepairRun created, ModelCall CANCELLED
            rep_state.repair_scenario = "valid"
            rep_state.gate_event = threading.Event()
            pre_cancel = await client.post(
                "/api/v1/repairs/preview-payload",
                headers=headers,
                json={"projectId": pid, "task": "rule_repair", "triggerKind": "stage_debug", "stage": "toc"},
            )
            with app.state.session_factory() as db_sess:
                rep_count_before_cancel = len(
                    db_sess.execute(select(RepairRun).where(RepairRun.project_id == pid)).scalars().all()
                )
            cancel_job = await client.post(
                "/api/v1/repairs/jobs",
                headers=headers,
                json={
                    "projectId": pid,
                    "task": "rule_repair",
                    "triggerKind": "stage_debug",
                    "stage": "toc",
                    "userConfirmedSend": True,
                    "previewToken": pre_cancel.json()["previewToken"],
                    "idempotencyKey": "rep-cancel-1",
                },
            )
            assert cancel_job.status_code == 202
            cancel_jid = cancel_job.json()["jobId"]
            await asyncio.sleep(0.15)
            cancel_resp = await client.post(f"/api/v1/jobs/{cancel_jid}/cancel", headers=headers)
            assert cancel_resp.status_code == 200 and cancel_resp.json()["status"] == "CANCELLED"
            rep_state.gate_event.set()
            rep_state.gate_event = None
            await asyncio.sleep(0.2)
            with app.state.session_factory() as db_sess:
                rep_count_after_cancel = len(
                    db_sess.execute(select(RepairRun).where(RepairRun.project_id == pid)).scalars().all()
                )
                assert rep_count_after_cancel == rep_count_before_cancel

            # 2f. Valid repair -> REVIEW_REQUIRED, isolated candidate, retest passes on bound snapshots, original draft untouched
            done_ok, rep_ok = await _submit_repair("valid", idem="rep-valid-1")
            assert done_ok["status"] == "SUCCEEDED"
            assert rep_ok is not None
            assert rep_ok["status"] == "REVIEW_REQUIRED"
            assert rep_ok["patchValid"] is True
            assert rep_ok["schemaValid"] is True
            assert rep_ok["adapterValid"] is True
            assert rep_ok["retestOk"] is True
            assert rep_ok["boundSampleRefs"]["toc"]["snapshotId"] == changed_toc_snap_id
            assert rep_ok["retestReport"]["affectedStages"][0]["ok"] is True
            assert rep_ok["retestReport"]["affectedStages"][0]["snapshotId"] == changed_toc_snap_id
            assert rep_ok["retestReport"]["chainRegression"]["ok"] is True
            assert rep_ok["retestReport"]["chainRegression"]["stageSnapshotIds"]["toc"] == changed_toc_snap_id
            assert any(d["fieldPath"] == "toc.listSelector" for d in rep_ok["diff"])

            # Verify original draft & v1 remained untouched before apply
            proj_now = (await client.get(f"/api/v1/projects/{pid}", headers=headers)).json()
            assert proj_now["draftSpec"]["toc"]["listSelector"] == "#chapter-list > li > a"
            assert proj_now["project"]["currentVersionNumber"] == 1
            with app.state.session_factory() as db_sess:
                assert len(db_sess.execute(select(RuleSet).where(RuleSet.source_id == sid)).scalars().all()) == 1

            # 3. Verify ModelCall usage & full secret redaction
            calls_resp = await client.get(f"/api/v1/projects/{pid}/model-calls", headers=headers)
            assert calls_resp.status_code == 200
            calls_data = calls_resp.json()
            assert calls_data["summary"]["totalCalls"] >= 7
            assert calls_data["summary"]["cancelledCalls"] >= 1
            assert calls_data["summary"]["failedCalls"] >= 1
            assert calls_data["summary"]["totalTokens"] > 0
            serialized_calls = json.dumps(calls_data, ensure_ascii=False)
            for secret in (gen_secret, rev_secret, rep_secret):
                assert secret not in serialized_calls
            for req_rec in rev_state.last_requests + rep_state.last_requests:
                assert "Authorization" not in json.dumps(req_rec)


@pytest.mark.asyncio
async def test_p3_02_same_page_adapter_capability_check_on_repair(tmp_path: Path) -> None:
    sp_dir = FIXTURES_DIR / "novel_site_same_page"
    same_page_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json").read_text(encoding="utf-8"))
    rep_state = MockProviderState(expected_api_key="sk-p3-sp-secret", models=["mock-repair-v1"])
    rep_port = find_free_port()

    engine_port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=engine_port, data_dir=tmp_path / "p3-sp-data"))
    base = f"http://127.0.0.1:{engine_port}"

    with (
        run_uvicorn_server(create_mock_provider_app(rep_state), host="127.0.0.1", port=rep_port),
        run_uvicorn_server(app, host="127.0.0.1", port=engine_port),
    ):
        async with httpx.AsyncClient(base_url=base, timeout=15.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            await client.post(
                "/api/v1/ai/providers",
                headers=headers,
                json={
                    "providerId": "prov-sp",
                    "name": "SamePage Repair",
                    "endpoint": f"http://127.0.0.1:{rep_port}",
                    "defaultModel": "mock-repair-v1",
                    "apiKey": "sk-p3-sp-secret",
                    "timeoutSeconds": 3.0,
                },
            )
            await client.put(
                "/api/v1/ai/bindings/rule_repair",
                headers=headers,
                json={"providerId": "prov-sp", "model": "mock-repair-v1"},
            )

            proj = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "SamePage Adapter Repair", "baseUrl": "https://fixture.example.test"},
            )
            pid = proj.json()["project"]["projectId"]
            wid = proj.json()["project"]["websiteId"]
            sid = proj.json()["project"]["sourceId"]
            rev = proj.json()["project"]["revision"]

            init_spec = json.loads(json.dumps(same_page_spec))
            init_spec["id"] = sid
            rev = (
                await client.patch(
                    f"/api/v1/projects/{pid}",
                    headers=headers,
                    json={"expectedRevision": rev, "draftSpec": init_spec},
                )
            ).json()["project"]["revision"]

            shared_url = "https://fixture.example.test/book/2001.html"
            for st, url, html_text in (
                ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", (sp_dir / "search.html").read_text(encoding="utf-8")),
                ("detail", shared_url, (sp_dir / "book_and_toc.html").read_text(encoding="utf-8")),
                ("toc", shared_url, (sp_dir / "book_and_toc_changed.html").read_text(encoding="utf-8")),
                ("content", "https://fixture.example.test/book/2001/ch-1.html", (sp_dir / "chapter1.html").read_text(encoding="utf-8")),
            ):
                rev = (
                    await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={"stage": st, "mode": "manual", "pageUrl": url, "html": html_text, "expectedRevision": rev},
                    )
                ).json()["projectRevision"]

            fail_run = (
                await client.post("/api/v1/tests/runs", headers=headers, json={"projectId": pid, "keyword": "星海"})
            ).json()
            assert fail_run["ok"] is False

            adapters = [
                {"adapterId": "legado-3", "targetVersion": "3.26101819"},
                {"adapterId": "code-novel-reader", "targetVersion": "0.7.4"},
            ]

            # 1. Item-scope multi-link patch fails code-novel-reader compatibility -> RETEST_FAILED
            rep_state.repair_scenario = "repair_adapter_incompatible"
            p1 = (
                await client.post(
                    "/api/v1/repairs/preview-payload",
                    headers=headers,
                    json={
                        "projectId": pid,
                        "task": "rule_repair",
                        "triggerKind": "chain_test",
                        "testRunId": fail_run["runId"],
                        "targetAdapters": adapters,
                    },
                )
            ).json()
            r1 = (
                await client.post(
                    "/api/v1/repairs",
                    headers=headers,
                    json={
                        "projectId": pid,
                        "task": "rule_repair",
                        "triggerKind": "chain_test",
                        "testRunId": fail_run["runId"],
                        "targetAdapters": adapters,
                        "userConfirmedSend": True,
                        "previewToken": p1["previewToken"],
                    },
                )
            ).json()
            assert r1["status"] == "RETEST_FAILED"
            assert r1["adapterValid"] is False
            cnr_chk = next(c for c in r1["adapterChecks"] if c["adapterId"] == "code-novel-reader")
            assert cnr_chk["ok"] is False
            assert any(d["code"] == "ADAPTER_ITEM_SCOPE_TOC_UNSUPPORTED" for d in cnr_chk["diagnostics"])

            # 2. Explicit anchor scope='self' patch passes BOTH adapters + 4-stage retest -> REVIEW_REQUIRED
            rep_state.repair_scenario = "valid"
            p2 = (
                await client.post(
                    "/api/v1/repairs/preview-payload",
                    headers=headers,
                    json={
                        "projectId": pid,
                        "task": "rule_repair",
                        "triggerKind": "chain_test",
                        "testRunId": fail_run["runId"],
                        "targetAdapters": adapters,
                    },
                )
            ).json()
            r2 = (
                await client.post(
                    "/api/v1/repairs",
                    headers=headers,
                    json={
                        "projectId": pid,
                        "task": "rule_repair",
                        "triggerKind": "chain_test",
                        "testRunId": fail_run["runId"],
                        "targetAdapters": adapters,
                        "userConfirmedSend": True,
                        "previewToken": p2["previewToken"],
                    },
                )
            ).json()
            assert r2["status"] == "REVIEW_REQUIRED"
            assert r2["adapterValid"] is True and r2["retestOk"] is True
            assert all(c["ok"] is True for c in r2["adapterChecks"])


@pytest.mark.asyncio
async def test_p3_02_chain_test_assertions_authoritative_and_content_assertion_retest_fail(tmp_path: Path) -> None:
    """Authoritative chain-test keyword/assertions inheritance & non-empty content violating original assertion."""
    novel_dir = FIXTURES_DIR / "novel_site"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))

    rep_state = MockProviderState(expected_api_key="sk-p3-assert-rep", models=["mock-repair-v1"])
    rep_port = find_free_port()
    engine_port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=engine_port, data_dir=tmp_path / "p3-assert-data"))
    base = f"http://127.0.0.1:{engine_port}"

    chapter_html = (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8' /></head><body>"
        "<article id='chapter'><h1 class='chapter-heading'>第一章 启航信号</h1>"
        "<div class='chapter-intro'><p>本站提示：仅展示排版预告，正文未包含核心校准指令。</p></div>"
        "<div id='chapter-content'><p>凌晨三点，木卫二监听站收到了第七组脉冲波形。</p>"
        "<p>值班员林默启动了主航道校准。</p></div>"
        "</article></body></html>"
    )

    with (
        run_uvicorn_server(create_mock_provider_app(rep_state), host="127.0.0.1", port=rep_port),
        run_uvicorn_server(app, host="127.0.0.1", port=engine_port),
    ):
        async with httpx.AsyncClient(base_url=base, timeout=20.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            await client.post(
                "/api/v1/ai/providers",
                headers=headers,
                json={
                    "providerId": "prov-assert-rep",
                    "name": "Assert Repair",
                    "endpoint": f"http://127.0.0.1:{rep_port}",
                    "defaultModel": "mock-repair-v1",
                    "apiKey": "sk-p3-assert-rep",
                    "timeoutSeconds": 3.0,
                },
            )
            await client.put(
                "/api/v1/ai/bindings/rule_repair",
                headers=headers,
                json={"providerId": "prov-assert-rep", "model": "mock-repair-v1"},
            )

            proj = (
                await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "P3 断言权威性与正文回归", "baseUrl": "https://fixture.example.test"},
                )
            ).json()
            pid = proj["project"]["projectId"]
            wid = proj["project"]["websiteId"]
            sid = proj["project"]["sourceId"]
            rev = proj["project"]["revision"]

            broken_content_spec = json.loads(json.dumps(valid_spec))
            broken_content_spec["id"] = sid
            broken_content_spec["content"]["body"]["selector"] = ".missing-chapter-body"
            rev = (
                await client.patch(
                    f"/api/v1/projects/{pid}",
                    headers=headers,
                    json={"expectedRevision": rev, "draftSpec": broken_content_spec},
                )
            ).json()["project"]["revision"]

            for st, url, html_text in (
                ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", (novel_dir / "search.html").read_text(encoding="utf-8")),
                ("detail", "https://fixture.example.test/book/1001.html", (novel_dir / "detail.html").read_text(encoding="utf-8")),
                ("toc", "https://fixture.example.test/book/1001/toc.html", (novel_dir / "toc.html").read_text(encoding="utf-8")),
                ("content", "https://fixture.example.test/book/1001/ch-1.html", chapter_html),
            ):
                rev = (
                    await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={"stage": st, "mode": "manual", "pageUrl": url, "html": html_text, "expectedRevision": rev},
                    )
                ).json()["projectRevision"]

            v1 = (
                await client.post(
                    f"/api/v1/sources/{sid}/versions",
                    headers=headers,
                    json={"expectedRevision": rev, "origin": "manual", "changeSummary": "基线 v1"},
                )
            ).json()
            v1_id = v1["versionId"]
            rev += 1

            orig_assertions = {
                "expectedBookTitle": "星海漫游指南",
                "expectedContentSnippet": "主航道校准",
            }
            fail_chain = (
                await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid, "keyword": "星海", "assertions": orig_assertions},
                )
            ).json()
            assert fail_chain["ok"] is False
            fail_run_id = fail_chain["runId"]

            # Attempting to override keyword or assertions on chain_test is rejected -> user must re-run chain test first
            override_kw = await client.post(
                "/api/v1/repairs/preview-payload",
                headers=headers,
                json={
                    "projectId": pid,
                    "task": "rule_repair",
                    "triggerKind": "chain_test",
                    "testRunId": fail_run_id,
                    "keyword": "改写搜索词",
                },
            )
            assert override_kw.status_code == 422
            assert override_kw.json()["error"]["code"] == "CHAIN_TEST_CONTEXT_IMMUTABLE"

            override_assert = await client.post(
                "/api/v1/repairs/preview-payload",
                headers=headers,
                json={
                    "projectId": pid,
                    "task": "rule_repair",
                    "triggerKind": "chain_test",
                    "testRunId": fail_run_id,
                    "assertions": {"expectedBookTitle": "星海漫游指南", "expectedContentSnippet": "排版预告"},
                },
            )
            assert override_assert.status_code == 422
            assert override_assert.json()["error"]["code"] == "CHAIN_TEST_CONTEXT_IMMUTABLE"

            # Server authoritatively loads original keyword & full assertions for preview & retest
            preview_resp = await client.post(
                "/api/v1/repairs/preview-payload",
                headers=headers,
                json={
                    "projectId": pid,
                    "task": "rule_repair",
                    "triggerKind": "chain_test",
                    "testRunId": fail_run_id,
                },
            )
            assert preview_resp.status_code == 200
            prev = preview_resp.json()
            assert prev["keyword"] == "星海"
            assert prev["assertions"]["expectedBookTitle"] == "星海漫游指南"
            assert prev["assertions"]["expectedContentSnippet"] == "主航道校准"

            # Candidate extracts non-empty content.body ('.chapter-intro'), passing stage presence but violating original content assertion!
            rep_state.repair_payload = {
                "patches": [{"op": "replace", "fieldPath": "content.body.selector", "value": ".chapter-intro"}],
                "rationale": "Extracted .chapter-intro text block.",
                "uncertainties": ["Verify target chapter phrase assertion."],
            }
            job_resp = await client.post(
                "/api/v1/repairs/jobs",
                headers=headers,
                json={
                    "projectId": pid,
                    "task": "rule_repair",
                    "triggerKind": "chain_test",
                    "testRunId": fail_run_id,
                    "userConfirmedSend": True,
                    "previewToken": prev["previewToken"],
                    "idempotencyKey": "assert-retest-fail-1",
                },
            )
            assert job_resp.status_code == 202
            done = await _wait_job_terminal(client, headers, job_resp.json()["jobId"])
            assert done["status"] == "SUCCEEDED"
            assert done["result"]["status"] == "RETEST_FAILED"
            assert done["result"]["retestOk"] is False

            repair_id = done["result"]["repairId"]
            rep_detail = (await client.get(f"/api/v1/repairs/{repair_id}", headers=headers)).json()
            assert rep_detail["status"] == "RETEST_FAILED"
            assert rep_detail["retestOk"] is False
            assert rep_detail["canApply"] is False
            assert rep_detail["retestReport"]["affectedStages"][0]["stage"] == "content"
            assert rep_detail["retestReport"]["affectedStages"][0]["ok"] is True
            chain_reg = rep_detail["retestReport"]["chainRegression"]
            assert chain_reg["ok"] is False
            assert chain_reg["keyword"] == "星海"
            assert chain_reg["assertions"]["expectedContentSnippet"] == "主航道校准"
            assert any(
                d["code"] == "ASSERTION_FAILED"
                and d["fieldPath"] == "content.body"
                and "主航道校准" in d["message"]
                for d in chain_reg["diagnostics"]
            )

            # Apply must fail and preserve formal versions + project revision + draft spec
            apply_resp = await client.post(
                f"/api/v1/repairs/{repair_id}/apply",
                headers=headers,
                json={"expectedRevision": rev},
            )
            assert apply_resp.status_code == 422
            assert apply_resp.json()["error"]["code"] == "REPAIR_RETEST_FAILED"

            proj_now = (await client.get(f"/api/v1/projects/{pid}", headers=headers)).json()
            assert proj_now["project"]["revision"] == rev
            assert proj_now["project"]["currentVersionId"] == v1_id
            assert len(proj_now["versions"]) == 1
            assert proj_now["draftSpec"]["content"]["body"]["selector"] == ".missing-chapter-body"


@pytest.mark.asyncio
async def test_p3_02_cross_provider_exact_payload_binding_staleness_and_redaction(tmp_path: Path) -> None:
    """Two mock providers: single structured payload equality, reviewFindings preview/binding, staleness & redaction."""
    novel_dir = FIXTURES_DIR / "novel_site"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))

    rev_secret = "sk-cross-rev-secret-901"
    rep_secret = "sk-cross-rep-secret-902"
    inline_secret = "sk-inline-leak-token-903"

    rev_state = MockProviderState(expected_api_key=rev_secret, models=["mock-review-cross"])
    rep_state = MockProviderState(expected_api_key=rep_secret, models=["mock-repair-cross-v1", "mock-repair-cross-v2"])
    rep_state_alt = MockProviderState(expected_api_key=rep_secret, models=["mock-repair-cross-v1"])

    rev_port = find_free_port()
    rep_port = find_free_port()
    rep_alt_port = find_free_port()
    engine_port = find_free_port()
    data_dir = tmp_path / "p3-cross-data"
    app = create_app(EngineConfig(host="127.0.0.1", port=engine_port, data_dir=data_dir))
    base = f"http://127.0.0.1:{engine_port}"

    with (
        run_uvicorn_server(create_mock_provider_app(rev_state), host="127.0.0.1", port=rev_port),
        run_uvicorn_server(create_mock_provider_app(rep_state), host="127.0.0.1", port=rep_port),
        run_uvicorn_server(create_mock_provider_app(rep_state_alt), host="127.0.0.1", port=rep_alt_port),
        run_uvicorn_server(app, host="127.0.0.1", port=engine_port),
    ):
        async with httpx.AsyncClient(base_url=base, timeout=20.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            for pid_name, port_num, model_name, sec, task_name in (
                ("prov-cross-rev", rev_port, "mock-review-cross", rev_secret, "rule_review"),
                ("prov-cross-rep", rep_port, "mock-repair-cross-v1", rep_secret, "rule_repair"),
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

            proj = (
                await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "Cross Provider Payload Binding", "baseUrl": "https://fixture.example.test"},
                )
            ).json()
            pid = proj["project"]["projectId"]
            wid = proj["project"]["websiteId"]
            sid = proj["project"]["sourceId"]
            rev = proj["project"]["revision"]

            init_spec = json.loads(json.dumps(valid_spec))
            init_spec["id"] = sid
            rev = (
                await client.patch(
                    f"/api/v1/projects/{pid}",
                    headers=headers,
                    json={"expectedRevision": rev, "draftSpec": init_spec},
                )
            ).json()["project"]["revision"]

            changed_toc_with_secret = (
                f"<!-- debug auth: Bearer {inline_secret} -->\n"
                + (novel_dir / "toc_changed.html").read_text(encoding="utf-8")
            )
            for st, url, html_text in (
                ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", (novel_dir / "search.html").read_text(encoding="utf-8")),
                ("detail", "https://fixture.example.test/book/1001.html", (novel_dir / "detail.html").read_text(encoding="utf-8")),
                ("toc", "https://fixture.example.test/book/1001/toc.html", changed_toc_with_secret),
                ("content", "https://fixture.example.test/book/1001/ch-1.html", (novel_dir / "chapter1.html").read_text(encoding="utf-8")),
            ):
                rev = (
                    await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={"stage": st, "mode": "manual", "pageUrl": url, "html": html_text, "expectedRevision": rev},
                    )
                ).json()["projectRevision"]

            fail_chain = (
                await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid, "keyword": "星海", "assertions": {"expectedBookTitle": "星海漫游指南"}},
                )
            ).json()
            assert fail_chain["ok"] is False
            fail_run_id = fail_chain["runId"]

            # Step 1: Run review on prov-cross-rev and compare preview requestPayload == received payload field-by-field
            rev_prev = (
                await client.post(
                    "/api/v1/repairs/preview-payload",
                    headers=headers,
                    json={
                        "projectId": pid,
                        "task": "rule_review",
                        "triggerKind": "chain_test",
                        "testRunId": fail_run_id,
                        "userNote": f"排查令牌 {rev_secret} 与 Bearer {inline_secret}",
                    },
                )
            ).json()
            assert rev_secret not in json.dumps(rev_prev, ensure_ascii=False)
            assert inline_secret not in json.dumps(rev_prev, ensure_ascii=False)
            assert "***REDACTED***" in (rev_prev["userNote"] or "")

            rev_job = await _wait_job_terminal(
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
                            "testRunId": fail_run_id,
                            "userNote": f"排查令牌 {rev_secret} 与 Bearer {inline_secret}",
                            "userConfirmedSend": True,
                            "previewToken": rev_prev["previewToken"],
                            "idempotencyKey": "cross-rev-1",
                        },
                    )
                ).json()["jobId"],
            )
            assert rev_job["status"] == "SUCCEEDED"
            review_id = rev_job["result"]["repairId"]
            assert len(rev_state.last_requests) == 1
            assert rev_prev["requestPayload"] == rev_state.last_requests[0]["payload"]

            # Step 2: Preview rule_repair referencing reviewRunId on prov-cross-rep
            rep_prev_1 = (
                await client.post(
                    "/api/v1/repairs/preview-payload",
                    headers=headers,
                    json={
                        "projectId": pid,
                        "task": "rule_repair",
                        "triggerKind": "chain_test",
                        "testRunId": fail_run_id,
                        "reviewRunId": review_id,
                        "userNote": f"携带密钥 {rep_secret}",
                    },
                )
            ).json()
            assert rep_prev_1["providerId"] == "prov-cross-rep"
            assert rep_prev_1["model"] == "mock-repair-cross-v1"
            assert rep_prev_1["reviewSummary"]
            assert len(rep_prev_1["reviewFindings"]) == 1
            assert rep_prev_1["requestPayload"]["reviewFindings"] == rep_prev_1["reviewFindings"]
            assert rep_prev_1["requestPayload"]["reviewSummary"] == rep_prev_1["reviewSummary"]
            assert rep_secret not in json.dumps(rep_prev_1, ensure_ascii=False)
            tok_1 = rep_prev_1["previewToken"]

            # 2a. Changing sent field (userNote) invalidates tok_1 -> 409 AI_PREVIEW_STALE
            stale_note = await client.post(
                "/api/v1/repairs",
                headers=headers,
                json={
                    "projectId": pid,
                    "task": "rule_repair",
                    "triggerKind": "chain_test",
                    "testRunId": fail_run_id,
                    "reviewRunId": review_id,
                    "userNote": "changed userNote content",
                    "userConfirmedSend": True,
                    "previewToken": tok_1,
                },
            )
            assert stale_note.status_code == 409 and stale_note.json()["error"]["code"] == "AI_PREVIEW_STALE"

            # 2b. Changing target model invalidates tok_1 -> 409 AI_PREVIEW_STALE
            await client.put(
                "/api/v1/ai/bindings/rule_repair",
                headers=headers,
                json={"providerId": "prov-cross-rep", "model": "mock-repair-cross-v2"},
            )
            stale_model = await client.post(
                "/api/v1/repairs",
                headers=headers,
                json={
                    "projectId": pid,
                    "task": "rule_repair",
                    "triggerKind": "chain_test",
                    "testRunId": fail_run_id,
                    "reviewRunId": review_id,
                    "userNote": f"携带密钥 {rep_secret}",
                    "userConfirmedSend": True,
                    "previewToken": tok_1,
                },
            )
            assert stale_model.status_code == 409 and stale_model.json()["error"]["code"] == "AI_PREVIEW_STALE"

            # 2c. Changing target endpoint invalidates new preview -> 409 AI_PREVIEW_STALE
            rep_prev_ep = (
                await client.post(
                    "/api/v1/repairs/preview-payload",
                    headers=headers,
                    json={
                        "projectId": pid,
                        "task": "rule_repair",
                        "triggerKind": "chain_test",
                        "testRunId": fail_run_id,
                        "reviewRunId": review_id,
                        "userNote": "ep check",
                    },
                )
            ).json()
            await client.post(
                "/api/v1/ai/providers",
                headers=headers,
                json={
                    "providerId": "prov-cross-rep",
                    "name": "prov-cross-rep",
                    "endpoint": f"http://127.0.0.1:{rep_alt_port}",
                    "defaultModel": "mock-repair-cross-v2",
                    "apiKey": rep_secret,
                    "timeoutSeconds": 3.0,
                },
            )
            stale_ep = await client.post(
                "/api/v1/repairs",
                headers=headers,
                json={
                    "projectId": pid,
                    "task": "rule_repair",
                    "triggerKind": "chain_test",
                    "testRunId": fail_run_id,
                    "reviewRunId": review_id,
                    "userNote": "ep check",
                    "userConfirmedSend": True,
                    "previewToken": rep_prev_ep["previewToken"],
                },
            )
            assert stale_ep.status_code == 409 and stale_ep.json()["error"]["code"] == "AI_PREVIEW_STALE"

            # Restore primary endpoint and test preview confirmation expiration (TTL)
            await client.post(
                "/api/v1/ai/providers",
                headers=headers,
                json={
                    "providerId": "prov-cross-rep",
                    "name": "prov-cross-rep",
                    "endpoint": f"http://127.0.0.1:{rep_port}",
                    "defaultModel": "mock-repair-cross-v2",
                    "apiKey": rep_secret,
                    "timeoutSeconds": 3.0,
                },
            )
            orig_ttl = app.state.workbench_service._ai_preview_ttl_seconds
            app.state.workbench_service._ai_preview_ttl_seconds = 0.15
            try:
                rep_prev_exp = (
                    await client.post(
                        "/api/v1/repairs/preview-payload",
                        headers=headers,
                        json={
                            "projectId": pid,
                            "task": "rule_repair",
                            "triggerKind": "chain_test",
                            "testRunId": fail_run_id,
                            "reviewRunId": review_id,
                        },
                    )
                ).json()
                await asyncio.sleep(0.25)
                stale_ttl = await client.post(
                    "/api/v1/repairs",
                    headers=headers,
                    json={
                        "projectId": pid,
                        "task": "rule_repair",
                        "triggerKind": "chain_test",
                        "testRunId": fail_run_id,
                        "reviewRunId": review_id,
                        "userConfirmedSend": True,
                        "previewToken": rep_prev_exp["previewToken"],
                    },
                )
                assert stale_ttl.status_code == 409 and stale_ttl.json()["error"]["code"] == "AI_PREVIEW_STALE"
                assert rep_state.chat_completion_calls == 0
                assert rep_state_alt.chat_completion_calls == 0
            finally:
                app.state.workbench_service._ai_preview_ttl_seconds = orig_ttl

            # Step 3: Re-preview and execute -> exact field-by-field equality between preview.requestPayload and sent payload
            rep_prev_final = (
                await client.post(
                    "/api/v1/repairs/preview-payload",
                    headers=headers,
                    json={
                        "projectId": pid,
                        "task": "rule_repair",
                        "triggerKind": "chain_test",
                        "testRunId": fail_run_id,
                        "reviewRunId": review_id,
                        "userNote": f"终版修复 {rep_secret} & Bearer {inline_secret}",
                    },
                )
            ).json()
            assert "***REDACTED***" in (rep_prev_final["userNote"] or "")
            rep_done = await _wait_job_terminal(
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
                            "testRunId": fail_run_id,
                            "reviewRunId": review_id,
                            "userNote": f"终版修复 {rep_secret} & Bearer {inline_secret}",
                            "userConfirmedSend": True,
                            "previewToken": rep_prev_final["previewToken"],
                            "idempotencyKey": "cross-rep-final-1",
                        },
                    )
                ).json()["jobId"],
            )
            assert rep_done["status"] == "SUCCEEDED"
            assert len(rep_state.last_requests) == 1
            sent_payload = rep_state.last_requests[0]["payload"]
            assert rep_prev_final["requestPayload"] == sent_payload

            rep_detail = (await client.get(f"/api/v1/repairs/{rep_done['result']['repairId']}", headers=headers)).json()
            assert rep_detail["sentPreview"]["requestPayload"] == sent_payload
            assert rep_detail["providerId"] == "prov-cross-rep"
            assert rep_detail["model"] == "mock-repair-cross-v2"

            # Check zero raw secrets in sent payloads, API responses, and SQLite tables
            calls_resp = (await client.get(f"/api/v1/projects/{pid}/model-calls", headers=headers)).json()
            serialized = json.dumps(
                {"calls": calls_resp, "repair": rep_detail, "revSent": rev_state.last_requests, "repSent": rep_state.last_requests},
                ensure_ascii=False,
            )
            for secret in (rev_secret, rep_secret, inline_secret):
                assert secret not in serialized

            with sqlite3.connect(data_dir / "db" / "studio.db") as conn:
                db_dump = json.dumps(
                    conn.execute("SELECT sent_preview_json, review_findings_json, rationale, uncertainties_json FROM repair_runs").fetchall(),
                    ensure_ascii=False,
                )
                for secret in (rev_secret, rep_secret, inline_secret):
                    assert secret not in db_dump
