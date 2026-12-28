"""P1-03: Heuristic candidates, manual OpenAI-compatible provider, error resilience, and XSS safety."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from local_engine.ai import MockProviderState, create_mock_provider_app
from local_engine.config import EngineConfig
from local_engine.db.models import AiProvider, ModelCall
from local_engine.main import create_app
from tests.helpers import FIXTURES_DIR, find_free_port, run_uvicorn_server


@pytest.mark.asyncio
async def test_p1_03_heuristics_and_manual_workflow_without_ai(tmp_path: Path) -> None:
    novel_dir = FIXTURES_DIR / "novel_site"
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "heuristics-data"))
    base = f"http://127.0.0.1:{port}"

    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=base) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            proj = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "启发式示例站", "baseUrl": "https://fixture.example.test"},
            )
            assert proj.status_code == 201
            detail = proj.json()
            pid = detail["project"]["projectId"]
            wid = detail["project"]["websiteId"]
            sid = detail["project"]["sourceId"]
            rev = detail["project"]["revision"]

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

            # Preview payload shows unconfigured AI cleanly
            pre = await client.post(
                "/api/v1/rules/generate/preview-payload",
                headers=headers,
                json={"projectId": pid, "stage": "search"},
            )
            assert pre.status_code == 200
            assert pre.json()["configured"] is False

            # Attempting AI generation without provider returns structured 422 without blocking manual workflow
            no_ai = await client.post(
                "/api/v1/rules/generate",
                headers=headers,
                json={"projectId": pid, "stage": "search", "userConfirmedSend": True},
            )
            assert no_ai.status_code == 422
            assert no_ai.json()["error"]["code"] == "AI_PROVIDER_NOT_CONFIGURED"

            # Heuristic candidate generation + user confirmation
            cand_resp = await client.post(
                f"/api/v1/websites/{wid}/analyze",
                headers=headers,
                json={"stage": "all"},
            )
            assert cand_resp.status_code == 200
            cand = cand_resp.json()
            assert cand["origin"] == "heuristic"
            assert cand["schemaValid"] is True
            assert cand["status"] == "REVIEW_REQUIRED"
            assert len(cand["diff"]) > 0

            applied = await client.post(
                f"/api/v1/rules/candidates/{cand['candidateId']}/apply",
                headers=headers,
                json={"expectedRevision": rev},
            )
            assert applied.status_code == 200
            rev = applied.json()["project"]["revision"]

            # Full 4-stage chain test passes with heuristic-applied spec
            chain = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": pid, "keyword": "星海"},
            )
            assert chain.status_code == 200
            assert chain.json()["ok"] is True

            ver = await client.post(
                f"/api/v1/sources/{sid}/versions",
                headers=headers,
                json={"expectedRevision": rev, "origin": "heuristic"},
            )
            assert ver.status_code == 201

            exp = await client.post(
                f"/api/v1/sources/{sid}/export",
                headers=headers,
                json={"versionId": ver.json()["versionId"], "adapterId": "legado-3", "targetVersion": "3.26101819"},
            )
            assert exp.status_code == 200
            exported_json = json.loads(exp.json()["content"])
            assert exported_json[0]["bookSourceUrl"] == "https://fixture.example.test"


@pytest.mark.asyncio
async def test_p1_03_manual_openai_provider_and_failure_resilience(tmp_path: Path) -> None:
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    secret_key = "sk-p1-controlled-secret-98765"
    mock_state = MockProviderState(
        expected_api_key=secret_key,
        scenario="valid",
        timeout_delay_seconds=0.8,
        valid_spec_payload=valid_spec,
    )
    mock_app = create_mock_provider_app(mock_state)
    mock_port = find_free_port()

    engine_port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=engine_port, data_dir=tmp_path / "ai-engine"))
    base = f"http://127.0.0.1:{engine_port}"
    novel_dir = FIXTURES_DIR / "novel_site"

    with run_uvicorn_server(mock_app, host="127.0.0.1", port=mock_port), run_uvicorn_server(
        app, host="127.0.0.1", port=engine_port
    ):
        async with httpx.AsyncClient(base_url=base) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            # Configure provider & binding
            prov_resp = await client.post(
                "/api/v1/ai/providers",
                headers=headers,
                json={
                    "providerId": "mock-openai",
                    "name": "Controlled Mock OpenAI",
                    "endpoint": f"http://127.0.0.1:{mock_port}",
                    "defaultModel": "mock-novel-v1",
                    "apiKey": secret_key,
                    "timeoutSeconds": 0.35,
                },
            )
            assert prov_resp.status_code == 200
            assert secret_key not in prov_resp.text
            assert prov_resp.json()["hasCredential"] is True

            val_resp = await client.post("/api/v1/ai/providers/mock-openai/validate", headers=headers)
            assert val_resp.status_code == 200
            assert val_resp.json()["ok"] is True
            assert "mock-novel-v1" in val_resp.json()["availableModels"]

            bind_resp = await client.put(
                "/api/v1/ai/bindings/rule_candidate",
                headers=headers,
                json={"providerId": "mock-openai", "model": "mock-novel-v1"},
            )
            assert bind_resp.status_code == 200

            # Verify secret never stored in SQLite ai_providers
            with app.state.session_factory() as db_sess:
                row = db_sess.get(AiProvider, "mock-openai")
                assert row is not None
                assert secret_key not in row.endpoint and secret_key not in row.credential_ref

            # Create project & upload 4 samples
            proj = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "AI Provider Project", "baseUrl": "https://fixture.example.test"},
            )
            pid = proj.json()["project"]["projectId"]
            wid = proj.json()["project"]["websiteId"]
            sid = proj.json()["project"]["sourceId"]
            rev = proj.json()["project"]["revision"]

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
                rev = cap.json()["projectRevision"]

            # Preview snippet + spec + context + target provider/endpoint/model before sending
            preview = await client.post(
                "/api/v1/rules/generate/preview-payload",
                headers=headers,
                json={
                    "projectId": pid,
                    "stage": "search",
                    "maxSnippetChars": 500,
                    "failureContext": "Check book list cards",
                },
            )
            assert preview.status_code == 200
            preview_data = preview.json()
            assert preview_data["configured"] is True
            assert preview_data["previewToken"]
            assert preview_data["providerEndpoint"] == f"http://127.0.0.1:{mock_port}"
            assert preview_data["model"] == "mock-novel-v1"
            assert preview_data["failureContext"] == "Check book list cards"
            assert preview_data["currentSpec"]["baseUrl"] == "https://fixture.example.test"
            assert "星海漫游指南" in preview_data["htmlSnippet"]
            preview_token = preview_data["previewToken"]

            # Unconfirmed call rejected without touching mock provider
            calls_before = mock_state.chat_completion_calls
            unconf = await client.post(
                "/api/v1/rules/generate",
                headers=headers,
                json={"projectId": pid, "stage": "search", "userConfirmedSend": False, "previewToken": preview_token},
            )
            assert unconf.status_code == 422
            assert unconf.json()["error"]["code"] == "AI_SEND_CONFIRMATION_REQUIRED"
            assert mock_state.chat_completion_calls == calls_before

            # Regression 1a: Switching stage after previewing search -> 409 AI_PREVIEW_STALE, provider NOT called
            stale_stage = await client.post(
                "/api/v1/rules/generate",
                headers=headers,
                json={
                    "projectId": pid,
                    "stage": "content",
                    "userConfirmedSend": True,
                    "previewToken": preview_token,
                    "failureContext": "Check book list cards",
                },
            )
            assert stale_stage.status_code == 409
            assert stale_stage.json()["error"]["code"] == "AI_PREVIEW_STALE"
            assert mock_state.chat_completion_calls == calls_before

            # Confirmed valid call with matching previewToken -> produces REVIEW_REQUIRED candidate, discard leaves draft untouched
            mock_state.valid_spec_payload = {
                **valid_spec,
                "search": {
                    **valid_spec["search"],
                    "author": {"selector": ".missing-author", "extract": "text", "scope": "item"},
                },
            }
            gen_ok = await client.post(
                "/api/v1/rules/generate",
                headers=headers,
                json={
                    "projectId": pid,
                    "stage": "search",
                    "maxSnippetChars": 500,
                    "userConfirmedSend": True,
                    "previewToken": preview_token,
                    "failureContext": "Check book list cards",
                },
            )
            assert gen_ok.status_code == 200
            assert gen_ok.json()["ok"] is True
            assert mock_state.chat_completion_calls == calls_before + 1
            cand1 = gen_ok.json()["candidate"]
            assert cand1["status"] == "REVIEW_REQUIRED"
            assert cand1["schemaValid"] is True
            stage_preview = cand1["stagePreviews"]["search"]
            assert stage_preview["ok"] is True
            assert stage_preview["matchCount"] > 0
            assert stage_preview["needsManualReview"] is True
            assert any(d["code"] == "OPTIONAL_FIELD_UNMATCHED" and d["fieldPath"] == "search.author"
                       for d in stage_preview["diagnostics"])
            mock_state.valid_spec_payload = valid_spec

            disc = await client.post(f"/api/v1/rules/candidates/{cand1['candidateId']}/discard", headers=headers)
            assert disc.status_code == 200 and disc.json()["status"] == "DISCARDED"

            # Failure modes: invalid_json, invalid_schema, timeout
            for scenario_name, expected_err in (
                ("invalid_json", "AI_INVALID_JSON"),
                ("invalid_schema", "AI_INVALID_SCHEMA"),
                ("timeout", "AI_TIMEOUT"),
            ):
                mock_state.scenario = scenario_name
                bad_gen = await client.post(
                    "/api/v1/rules/generate",
                    headers=headers,
                    json={
                        "projectId": pid,
                        "stage": "search",
                        "maxSnippetChars": 500,
                        "userConfirmedSend": True,
                        "previewToken": preview_token,
                        "failureContext": "Check book list cards",
                    },
                )
                assert bad_gen.status_code == 200
                assert bad_gen.json()["ok"] is False
                assert bad_gen.json()["errorCode"] == expected_err

            # Regression 1b: Replacing search sample invalidates old previewToken -> 409 AI_PREVIEW_STALE, 0 provider calls
            mock_state.scenario = "valid"
            calls_before_sample = mock_state.chat_completion_calls
            cap_search_new = await client.post(
                f"/api/v1/websites/{wid}/capture",
                headers=headers,
                json={
                    "stage": "search",
                    "mode": "manual",
                    "pageUrl": "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7",
                    "html": (novel_dir / "search.html").read_text(encoding="utf-8") + "\n<!-- new sample -->",
                    "expectedRevision": rev,
                },
            )
            assert cap_search_new.status_code == 200
            rev = cap_search_new.json()["projectRevision"]
            stale_sample_gen = await client.post(
                "/api/v1/rules/generate",
                headers=headers,
                json={
                    "projectId": pid,
                    "stage": "search",
                    "maxSnippetChars": 500,
                    "userConfirmedSend": True,
                    "previewToken": preview_token,
                    "failureContext": "Check book list cards",
                },
            )
            assert stale_sample_gen.status_code == 409
            assert stale_sample_gen.json()["error"]["code"] == "AI_PREVIEW_STALE"
            assert mock_state.chat_completion_calls == calls_before_sample

            # Regression 1c: Re-preview, then edit draft spec -> 409 AI_PREVIEW_STALE, 0 provider calls
            preview2 = await client.post(
                "/api/v1/rules/generate/preview-payload",
                headers=headers,
                json={"projectId": pid, "stage": "search", "maxSnippetChars": 500},
            )
            token2 = preview2.json()["previewToken"]
            patch_draft = await client.patch(
                f"/api/v1/projects/{pid}",
                headers=headers,
                json={"expectedRevision": rev, "name": "Draft Modified Before Send"},
            )
            assert patch_draft.status_code == 200
            rev = patch_draft.json()["project"]["revision"]
            stale_draft_gen = await client.post(
                "/api/v1/rules/generate",
                headers=headers,
                json={
                    "projectId": pid,
                    "stage": "search",
                    "maxSnippetChars": 500,
                    "userConfirmedSend": True,
                    "previewToken": token2,
                },
            )
            assert stale_draft_gen.status_code == 409
            assert stale_draft_gen.json()["error"]["code"] == "AI_PREVIEW_STALE"
            assert mock_state.chat_completion_calls == calls_before_sample

            # Regression 1d: Re-preview, then modify Provider endpoint / model -> 409 AI_PREVIEW_STALE, 0 provider calls
            preview3 = await client.post(
                "/api/v1/rules/generate/preview-payload",
                headers=headers,
                json={"projectId": pid, "stage": "search", "maxSnippetChars": 500},
            )
            token3 = preview3.json()["previewToken"]
            mod_prov = await client.post(
                "/api/v1/ai/providers",
                headers=headers,
                json={
                    "providerId": "mock-openai",
                    "name": "Controlled Mock OpenAI",
                    "endpoint": f"http://127.0.0.1:{mock_port}/alt",
                    "defaultModel": "mock-repair-v1",
                    "apiKey": secret_key,
                    "timeoutSeconds": 0.35,
                },
            )
            assert mod_prov.status_code == 200
            mod_bind = await client.put(
                "/api/v1/ai/bindings/rule_candidate",
                headers=headers,
                json={"providerId": "mock-openai", "model": "mock-repair-v1"},
            )
            assert mod_bind.status_code == 200
            stale_prov_gen = await client.post(
                "/api/v1/rules/generate",
                headers=headers,
                json={
                    "projectId": pid,
                    "stage": "search",
                    "maxSnippetChars": 500,
                    "userConfirmedSend": True,
                    "previewToken": token3,
                },
            )
            assert stale_prov_gen.status_code == 409
            assert stale_prov_gen.json()["error"]["code"] == "AI_PREVIEW_STALE"
            assert mock_state.chat_completion_calls == calls_before_sample

            # Restore endpoint for valid generation + Regression 2 (stale candidate base_revision check)
            await client.post(
                "/api/v1/ai/providers",
                headers=headers,
                json={
                    "providerId": "mock-openai",
                    "name": "Controlled Mock OpenAI",
                    "endpoint": f"http://127.0.0.1:{mock_port}",
                    "defaultModel": "mock-novel-v1",
                    "apiKey": secret_key,
                    "timeoutSeconds": 0.35,
                },
            )
            await client.put(
                "/api/v1/ai/bindings/rule_candidate",
                headers=headers,
                json={"providerId": "mock-openai", "model": "mock-novel-v1"},
            )

            # Verify model_calls audit table scrubbed any secret
            with app.state.session_factory() as db_sess:
                calls = db_sess.execute(select(ModelCall).where(ModelCall.project_id == pid)).scalars().all()
                assert len(calls) == 4
                for c in calls:
                    if c.error_message:
                        assert secret_key not in c.error_message

            # Generate fresh heuristic + AI candidates at current rev, then save a manual edit advancing rev
            heur_cand = await client.post(f"/api/v1/websites/{wid}/analyze", headers=headers, json={"stage": "all"})
            assert heur_cand.status_code == 200
            heur_id = heur_cand.json()["candidateId"]

            preview4 = await client.post(
                "/api/v1/rules/generate/preview-payload",
                headers=headers,
                json={"projectId": pid, "stage": "search", "maxSnippetChars": 500},
            )
            gen_stale_target = await client.post(
                "/api/v1/rules/generate",
                headers=headers,
                json={
                    "projectId": pid,
                    "stage": "search",
                    "maxSnippetChars": 500,
                    "userConfirmedSend": True,
                    "previewToken": preview4.json()["previewToken"],
                },
            )
            assert gen_stale_target.status_code == 200
            ai_stale_id = gen_stale_target.json()["candidate"]["candidateId"]

            manual_spec = json.loads(json.dumps(valid_spec))
            manual_spec["id"] = sid
            manual_spec["name"] = "手工优先修改"
            manual_patch = await client.patch(
                f"/api/v1/projects/{pid}",
                headers=headers,
                json={"expectedRevision": rev, "name": "手工优先修改", "draftSpec": manual_spec},
            )
            assert manual_patch.status_code == 200
            rev = manual_patch.json()["project"]["revision"]

            # Neither stale heuristic nor stale AI candidate may overwrite newer manual edit
            for stale_cand_id in (heur_id, ai_stale_id):
                stale_apply = await client.post(
                    f"/api/v1/rules/candidates/{stale_cand_id}/apply",
                    headers=headers,
                    json={"expectedRevision": rev},
                )
                assert stale_apply.status_code == 409
                assert stale_apply.json()["error"]["code"] == "CANDIDATE_STALE_BASE_REVISION"
                assert stale_apply.json()["error"]["fieldPath"] == "baseRevision"

            cur_detail = await client.get(f"/api/v1/projects/{pid}", headers=headers)
            assert cur_detail.json()["draftSpec"]["name"] == "手工优先修改"

            # Re-preview & generate AI candidate at latest rev and apply cleanly
            preview5 = await client.post(
                "/api/v1/rules/generate/preview-payload",
                headers=headers,
                json={"projectId": pid, "stage": "search", "maxSnippetChars": 500},
            )
            gen2 = await client.post(
                "/api/v1/rules/generate",
                headers=headers,
                json={
                    "projectId": pid,
                    "stage": "search",
                    "maxSnippetChars": 500,
                    "userConfirmedSend": True,
                    "previewToken": preview5.json()["previewToken"],
                },
            )
            cand2_id = gen2.json()["candidate"]["candidateId"]
            applied = await client.post(
                f"/api/v1/rules/candidates/{cand2_id}/apply",
                headers=headers,
                json={"expectedRevision": rev},
            )
            assert applied.status_code == 200
            rev = applied.json()["project"]["revision"]

            # Even after AI errors, manual chain test, version save, and export succeed
            chain = await client.post("/api/v1/tests/runs", headers=headers, json={"projectId": pid, "keyword": "星海"})
            assert chain.status_code == 200 and chain.json()["ok"] is True
            ver = await client.post(
                f"/api/v1/sources/{sid}/versions",
                headers=headers,
                json={"expectedRevision": rev, "origin": "ai"},
            )
            assert ver.status_code == 201
            exp = await client.post(
                f"/api/v1/sources/{sid}/export",
                headers=headers,
                json={"versionId": ver.json()["versionId"], "adapterId": "legado-3", "targetVersion": "3.26101819"},
            )
            assert exp.status_code == 200
            assert "legado3-" in exp.json()["filename"]
