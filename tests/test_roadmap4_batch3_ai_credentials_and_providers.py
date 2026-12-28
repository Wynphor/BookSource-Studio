"""Roadmap 4 Batch 3: Windows system credential store, multi-protocol AI providers, and secret isolation."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import io
import json
import logging
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from local_engine.ai import (
    CredentialStoreError,
    ManagedCredentialStore,
    MockProviderState,
    ProviderRouter,
    SecretRedactingFilter,
    WindowsCredentialManagerStore,
    create_mock_anthropic_app,
    create_mock_gemini_app,
    create_mock_provider_app,
)
from local_engine.ai.contracts import InMemoryCredentialStore
from local_engine.config import EngineConfig
from local_engine.db.models import AiProvider, Job, JobEvent, ModelCall, PageSnapshot, RuleCandidate
from local_engine.main import create_app
from local_engine.schemas import RotateCredentialRequest, UpsertProviderRequest
from local_engine.security import EngineAppError
from local_engine.services.workbench import WorkbenchService
from tests.helpers import FIXTURES_DIR, REPO_ROOT, find_free_port, run_uvicorn_server


def _wait_for_port_ready(host: str, port: int, proc: subprocess.Popen[bytes] | subprocess.Popen[str], log_path: Path, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    with httpx.Client(trust_env=False, timeout=1.0) as client:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                log_tail = log_path.read_text(encoding="utf-8", errors="ignore")[-1200:] if log_path.is_file() else ""
                raise RuntimeError(f"Subprocess engine exited early rc={proc.returncode}: {log_tail}")
            try:
                resp = client.get(f"http://{host}:{port}/api/v1/system/health")
                if resp.status_code == 200:
                    return
            except Exception:
                time.sleep(0.1)
    log_tail = log_path.read_text(encoding="utf-8", errors="ignore")[-1200:] if log_path.is_file() else ""
    raise RuntimeError(f"Subprocess engine on {host}:{port} did not become ready within {timeout}s. log={log_tail}")


def _spawn_local_engine_subprocess(
    *,
    port: int,
    data_dir: Path,
    credential_namespace: str,
    credential_backend: str = "windows_credential_manager",
) -> subprocess.Popen[bytes]:
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path = data_dir / f"subprocess-{port}.log"
    script = f"""
import uvicorn
from pathlib import Path
from local_engine.config import EngineConfig
from local_engine.main import create_app

cfg = EngineConfig(
    host="127.0.0.1",
    port={port},
    data_dir=Path({json.dumps(str(data_dir))}),
    credential_backend={json.dumps(credential_backend)},
    credential_namespace={json.dumps(credential_namespace)},
)
app = create_app(cfg)
uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="warning")
""".strip()
    env = {
        **dict(__import__("os").environ),
        "PYTHONPATH": f"{REPO_ROOT};{REPO_ROOT / 'apps' / 'local-engine'}",
        "PYTHONUTF8": "1",
    }
    log_file = open(log_path, "wb")
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    log_file.close()
    _wait_for_port_ready("127.0.0.1", port, proc, log_path)
    return proc


def _stop_subprocess(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)


def _load_novel_samples() -> list[tuple[str, str, str]]:
    novel_dir = FIXTURES_DIR / "novel_site"
    return [
        ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", (novel_dir / "search.html").read_text(encoding="utf-8")),
        ("detail", "https://fixture.example.test/book/1001.html", (novel_dir / "detail.html").read_text(encoding="utf-8")),
        ("toc", "https://fixture.example.test/book/1001/toc.html", (novel_dir / "toc.html").read_text(encoding="utf-8")),
        ("content", "https://fixture.example.test/book/1001/ch-1.html", (novel_dir / "chapter1.html").read_text(encoding="utf-8")),
    ]


@pytest.mark.asyncio
async def test_r4_b3_01_windows_credential_manager_real_restart_rotate_delete_and_legacy_reentry(
    tmp_path: Path,
) -> None:
    assert sys.platform == "win32"
    ok_probe, probe_msg = WindowsCredentialManagerStore.probe_available()
    assert ok_probe, f"Windows Credential Manager unavailable on host: {probe_msg}"

    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    ns = f"BookSourceStudioTest:{uuid.uuid4().hex[:12]}"
    data_dir = tmp_path / "restart-engine"

    init_secret = f"sk-wincred-init-{uuid.uuid4().hex[:8]}"
    rotated_secret = f"sk-wincred-rot-{uuid.uuid4().hex[:8]}"
    reentered_secret = f"sk-wincred-reenter-{uuid.uuid4().hex[:8]}"

    mock_state = MockProviderState(expected_api_key=init_secret, valid_spec_payload=valid_spec)
    mock_port = find_free_port()
    mock_app = create_mock_provider_app(mock_state)

    proc1 = proc2 = proc3 = proc4 = None
    try:
        with run_uvicorn_server(mock_app, host="127.0.0.1", port=mock_port):
            # --- Subprocess #1: create provider, store key in Windows Credential Manager, create project ---
            p1_port = find_free_port()
            proc1 = _spawn_local_engine_subprocess(port=p1_port, data_dir=data_dir, credential_namespace=ns)
            base1 = f"http://127.0.0.1:{p1_port}"
            async with httpx.AsyncClient(base_url=base1, timeout=20.0) as c1:
                sess = await c1.post("/api/v1/system/local-session", headers={"Origin": base1})
                h1 = {"Origin": base1, "Authorization": f"Bearer {sess.json()['token']}"}

                st_resp = await c1.get("/api/v1/ai/credential-store", headers=h1)
                assert st_resp.status_code == 200
                assert st_resp.json()["mode"] == "windows_credential_manager"
                assert st_resp.json()["osBackendAvailable"] is True
                assert st_resp.json()["fallbackActive"] is False

                save_p = await c1.post(
                    "/api/v1/ai/providers",
                    headers=h1,
                    json={
                        "providerId": "wincred-openai",
                        "name": "WinCred Test OpenAI",
                        "kind": "openai_compatible",
                        "endpoint": f"http://127.0.0.1:{mock_port}",
                        "defaultModel": "mock-novel-v1",
                        "apiKey": init_secret,
                        "timeoutSeconds": 5.0,
                    },
                )
                assert save_p.status_code == 200, save_p.text
                assert init_secret not in save_p.text
                pdata = save_p.json()
                assert pdata["credentialMode"] == "windows_credential_manager"
                assert pdata["credentialStatus"] == "configured"
                assert pdata["hasCredential"] is True

                assert (
                    await c1.put(
                        "/api/v1/ai/bindings/rule_candidate",
                        headers=h1,
                        json={"providerId": "wincred-openai", "model": "mock-novel-v1"},
                    )
                ).status_code == 200

                val1 = await c1.post("/api/v1/ai/providers/wincred-openai/validate", headers=h1)
                assert val1.status_code == 200 and val1.json()["ok"] is True

                proj = await c1.post(
                    "/api/v1/projects",
                    headers=h1,
                    json={"name": "WinCred Restart Project", "baseUrl": "https://fixture.example.test"},
                )
                pid = proj.json()["project"]["projectId"]
                wid = proj.json()["project"]["websiteId"]
                rev = proj.json()["project"]["revision"]
                for st_name, page_url, html in _load_novel_samples():
                    cap = await c1.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=h1,
                        json={"stage": st_name, "mode": "manual", "pageUrl": page_url, "html": html, "expectedRevision": rev},
                    )
                    rev = cap.json()["projectRevision"]

            _stop_subprocess(proc1)
            proc1 = None

            # Verify SQLite DB raw bytes never contain the secret plaintext
            db_bytes = (data_dir / "db" / "studio.db").read_bytes()
            assert init_secret.encode("utf-8") not in db_bytes
            targets = WindowsCredentialManagerStore.list_targets(ns)
            assert f"{ns}:cred:wincred-openai" in targets

            # --- Subprocess #2: completely fresh engine process MUST reuse OS credential without re-entering ---
            p2_port = find_free_port()
            proc2 = _spawn_local_engine_subprocess(port=p2_port, data_dir=data_dir, credential_namespace=ns)
            base2 = f"http://127.0.0.1:{p2_port}"
            async with httpx.AsyncClient(base_url=base2, timeout=20.0) as c2:
                sess2 = await c2.post("/api/v1/system/local-session", headers={"Origin": base2})
                h2 = {"Origin": base2, "Authorization": f"Bearer {sess2.json()['token']}"}

                listed2 = await c2.get("/api/v1/ai/providers", headers=h2)
                assert listed2.status_code == 200 and init_secret not in listed2.text
                p2 = listed2.json()[0]
                assert p2["hasCredential"] is True and p2["credentialStatus"] == "configured"

                val2 = await c2.post("/api/v1/ai/providers/wincred-openai/validate", headers=h2)
                assert val2.status_code == 200 and val2.json()["ok"] is True

                prev2 = await c2.post(
                    "/api/v1/rules/generate/preview-payload",
                    headers=h2,
                    json={"projectId": pid, "stage": "search"},
                )
                assert prev2.status_code == 200 and prev2.json()["configured"] is True
                gen2 = await c2.post(
                    "/api/v1/rules/generate",
                    headers=h2,
                    json={
                        "projectId": pid,
                        "stage": "search",
                        "userConfirmedSend": True,
                        "previewToken": prev2.json()["previewToken"],
                    },
                )
                assert gen2.status_code == 200 and gen2.json()["ok"] is True

                # Rotate credential -> server switches expected key -> old key would fail
                rot = await c2.put(
                    "/api/v1/ai/providers/wincred-openai/credential",
                    headers=h2,
                    json={"apiKey": rotated_secret},
                )
                assert rot.status_code == 200 and rot.json()["hasCredential"] is True
                assert rotated_secret not in rot.text

            _stop_subprocess(proc2)
            proc2 = None

            mock_state.expected_api_key = rotated_secret

            # --- Subprocess #3: rotated key works after full process restart, then delete key ---
            p3_port = find_free_port()
            proc3 = _spawn_local_engine_subprocess(port=p3_port, data_dir=data_dir, credential_namespace=ns)
            base3 = f"http://127.0.0.1:{p3_port}"
            async with httpx.AsyncClient(base_url=base3, timeout=20.0) as c3:
                sess3 = await c3.post("/api/v1/system/local-session", headers={"Origin": base3})
                h3 = {"Origin": base3, "Authorization": f"Bearer {sess3.json()['token']}"}

                val3 = await c3.post("/api/v1/ai/providers/wincred-openai/validate", headers=h3)
                assert val3.status_code == 200 and val3.json()["ok"] is True

                del_cred = await c3.delete("/api/v1/ai/providers/wincred-openai/credential", headers=h3)
                assert del_cred.status_code == 200
                assert del_cred.json()["hasCredential"] is False
                assert del_cred.json()["credentialStatus"] == "missing"

                calls_before_del = mock_state.chat_completion_calls
                val_after_del = await c3.post("/api/v1/ai/providers/wincred-openai/validate", headers=h3)
                assert val_after_del.status_code == 200
                assert val_after_del.json()["ok"] is False
                assert val_after_del.json()["errorCode"] == "AI_CREDENTIAL_MISSING"

                prev_after_del = await c3.post(
                    "/api/v1/rules/generate/preview-payload",
                    headers=h3,
                    json={"projectId": pid, "stage": "search"},
                )
                assert prev_after_del.status_code == 200
                assert prev_after_del.json()["configured"] is False
                assert prev_after_del.json()["previewToken"] is None
                assert prev_after_del.json()["configIssueCode"] == "AI_CREDENTIAL_MISSING"

                gen_after_del = await c3.post(
                    "/api/v1/rules/generate",
                    headers=h3,
                    json={
                        "projectId": pid,
                        "stage": "search",
                        "userConfirmedSend": True,
                        "previewToken": prev2.json()["previewToken"],
                    },
                )
                assert gen_after_del.status_code == 422
                assert gen_after_del.json()["error"]["code"] == "AI_CREDENTIAL_MISSING"
                assert mock_state.chat_completion_calls == calls_before_del

            _stop_subprocess(proc3)
            proc3 = None

            # --- Subprocess #4: legacy DB row with empty OS store -> reports missing -> re-enter key -> works ---
            assert WindowsCredentialManagerStore.list_targets(ns) == []
            mock_state.expected_api_key = reentered_secret
            p4_port = find_free_port()
            proc4 = _spawn_local_engine_subprocess(port=p4_port, data_dir=data_dir, credential_namespace=ns)
            base4 = f"http://127.0.0.1:{p4_port}"
            async with httpx.AsyncClient(base_url=base4, timeout=20.0) as c4:
                sess4 = await c4.post("/api/v1/system/local-session", headers={"Origin": base4})
                h4 = {"Origin": base4, "Authorization": f"Bearer {sess4.json()['token']}"}

                listed4 = await c4.get("/api/v1/ai/providers", headers=h4)
                assert listed4.json()[0]["credentialStatus"] == "missing"

                reenter = await c4.put(
                    "/api/v1/ai/providers/wincred-openai/credential",
                    headers=h4,
                    json={"apiKey": reentered_secret},
                )
                assert reenter.status_code == 200 and reenter.json()["hasCredential"] is True

                val4 = await c4.post("/api/v1/ai/providers/wincred-openai/validate", headers=h4)
                assert val4.status_code == 200 and val4.json()["ok"] is True

            _stop_subprocess(proc4)
            proc4 = None

            db_bytes_final = (data_dir / "db" / "studio.db").read_bytes()
            for sec in (init_secret, rotated_secret, reentered_secret):
                assert sec.encode("utf-8") not in db_bytes_final
    finally:
        for p in (proc1, proc2, proc3, proc4):
            if p is not None:
                _stop_subprocess(p)
        WindowsCredentialManagerStore.delete_namespace(ns)
        assert WindowsCredentialManagerStore.list_targets(ns) == []


@pytest.mark.asyncio
async def test_r4_b3_02_credential_store_unavailable_explicit_fallback_and_write_failure(
    tmp_path: Path,
) -> None:
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    synth_key = f"sk-fallback-{uuid.uuid4().hex[:8]}"
    fail_key = f"sk-writefail-{uuid.uuid4().hex[:8]}"

    mock_state = MockProviderState(expected_api_key=synth_key, valid_spec_payload=valid_spec)
    mock_port = find_free_port()
    mock_app = create_mock_provider_app(mock_state)

    # 1. OS backend unavailable -> refuses writes until user explicitly opts into session_memory
    port1 = find_free_port()
    app1 = create_app(EngineConfig(host="127.0.0.1", port=port1, data_dir=tmp_path / "unavail-engine"))
    unavail_store = ManagedCredentialStore(
        backend_preference="auto",
        namespace="BookSourceStudioTest:unavail",
        os_probe=lambda: (False, "Simulated locked/unavailable Windows Vault"),
    )
    router1 = ProviderRouter(unavail_store)
    app1.state.credential_store = unavail_store
    app1.state.ai_provider = router1
    app1.state.workbench_service._credential_store = unavail_store
    app1.state.workbench_service._ai_provider = router1

    log_buf = io.StringIO()
    log_handler = logging.StreamHandler(log_buf)
    log_handler.addFilter(SecretRedactingFilter(unavail_store))
    ai_logger = logging.getLogger("local_engine.ai")
    ai_logger.addHandler(log_handler)

    try:
        with run_uvicorn_server(mock_app, host="127.0.0.1", port=mock_port), run_uvicorn_server(
            app1, host="127.0.0.1", port=port1
        ):
            base1 = f"http://127.0.0.1:{port1}"
            async with httpx.AsyncClient(base_url=base1, timeout=20.0) as c1:
                sess = await c1.post("/api/v1/system/local-session", headers={"Origin": base1})
                h1 = {"Origin": base1, "Authorization": f"Bearer {sess.json()['token']}"}

                st0 = await c1.get("/api/v1/ai/credential-store", headers=h1)
                assert st0.status_code == 200
                assert st0.json()["mode"] == "unavailable"
                assert st0.json()["osBackendAvailable"] is False
                assert st0.json()["errorCode"] == "CREDENTIAL_STORE_UNAVAILABLE"

                # Attempting to save key while unavailable fails cleanly without leaking key or inserting orphan row
                save_fail = await c1.post(
                    "/api/v1/ai/providers",
                    headers=h1,
                    json={
                        "providerId": "fallback-p",
                        "name": "Fallback Provider",
                        "endpoint": f"http://127.0.0.1:{mock_port}",
                        "defaultModel": "mock-novel-v1",
                        "apiKey": synth_key,
                    },
                )
                assert save_fail.status_code == 503
                assert save_fail.json()["error"]["code"] == "CREDENTIAL_STORE_UNAVAILABLE"
                assert synth_key not in save_fail.text
                assert (await c1.get("/api/v1/ai/providers", headers=h1)).json() == []

                # Restoring OS mode while probe still fails stays blocked
                bad_mode = await c1.put(
                    "/api/v1/ai/credential-store/mode",
                    headers=h1,
                    json={"mode": "windows_credential_manager"},
                )
                assert bad_mode.status_code == 503
                assert bad_mode.json()["error"]["code"] == "CREDENTIAL_STORE_UNAVAILABLE"

                # Explicit user opt-in to session_memory unlocks provider creation + validation
                opt_in = await c1.put(
                    "/api/v1/ai/credential-store/mode",
                    headers=h1,
                    json={"mode": "session_memory"},
                )
                assert opt_in.status_code == 200
                assert opt_in.json()["mode"] == "session_memory"
                assert opt_in.json()["fallbackActive"] is True

                save_ok = await c1.post(
                    "/api/v1/ai/providers",
                    headers=h1,
                    json={
                        "providerId": "fallback-p",
                        "name": "Fallback Provider",
                        "endpoint": f"http://127.0.0.1:{mock_port}",
                        "defaultModel": "mock-novel-v1",
                        "apiKey": synth_key,
                    },
                )
                assert save_ok.status_code == 200
                assert save_ok.json()["credentialMode"] == "session_memory"
                assert save_ok.json()["hasCredential"] is True

                val_ok = await c1.post("/api/v1/ai/providers/fallback-p/validate", headers=h1)
                assert val_ok.status_code == 200 and val_ok.json()["ok"] is True

        # 2. Failing OS put_secret -> returns 503 CREDENTIAL_STORE_WRITE_FAILED & leaks zero plaintext
        class _FailingWriteOsStore:
            def put_secret(self, credential_ref: str, secret: str) -> None:
                raise CredentialStoreError("CREDENTIAL_STORE_WRITE_FAILED", f"Win32 write denied for {secret}")

            def get_secret(self, credential_ref: str) -> str | None:
                return None

            def delete_secret(self, credential_ref: str) -> None:
                return None

        port2 = find_free_port()
        app2 = create_app(EngineConfig(host="127.0.0.1", port=port2, data_dir=tmp_path / "writefail-engine"))
        failing_mgr = ManagedCredentialStore(
            backend_preference="windows_credential_manager",
            namespace="BookSourceStudioTest:writefail",
            os_store=_FailingWriteOsStore(),
            os_probe=lambda: (True, None),
        )
        app2.state.credential_store = failing_mgr
        app2.state.workbench_service._credential_store = failing_mgr
        # Share failing_mgr redactor on Router
        router2 = ProviderRouter(failing_mgr)
        app2.state.ai_provider = router2
        app2.state.workbench_service._ai_provider = router2

        with run_uvicorn_server(app2, host="127.0.0.1", port=port2):
            base2 = f"http://127.0.0.1:{port2}"
            async with httpx.AsyncClient(base_url=base2, timeout=20.0) as c2:
                s2 = await c2.post("/api/v1/system/local-session", headers={"Origin": base2})
                h2 = {"Origin": base2, "Authorization": f"Bearer {s2.json()['token']}"}
                wfail = await c2.post(
                    "/api/v1/ai/providers",
                    headers=h2,
                    json={
                        "providerId": "wf-prov",
                        "name": "Write Fail Provider",
                        "endpoint": "https://api.example.test",
                        "defaultModel": "m1",
                        "apiKey": fail_key,
                    },
                )
                assert wfail.status_code == 503
                assert wfail.json()["error"]["code"] == "CREDENTIAL_STORE_WRITE_FAILED"
                assert fail_key not in wfail.text
                assert "***REDACTED***" in wfail.text

        assert synth_key not in log_buf.getvalue()
        assert fail_key not in log_buf.getvalue()
        assert synth_key.encode("utf-8") not in (tmp_path / "unavail-engine" / "db" / "studio.db").read_bytes()
        assert fail_key.encode("utf-8") not in (tmp_path / "writefail-engine" / "db" / "studio.db").read_bytes()
    finally:
        ai_logger.removeHandler(log_handler)


@pytest.mark.asyncio
async def test_r4_b3_03_anthropic_and_gemini_native_protocols_bindings_and_model_listing(
    tmp_path: Path,
) -> None:
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    openai_key = f"sk-oai-{uuid.uuid4().hex[:10]}"
    anthropic_key = f"sk-ant-{uuid.uuid4().hex[:10]}"
    gemini_key = f"AIzaSyMockGeminiKey{uuid.uuid4().hex[:10]}"

    oai_state = MockProviderState(
        expected_api_key=openai_key,
        models=["gpt-4.1-mini"],
        valid_spec_payload=valid_spec,
    )
    ant_state = MockProviderState(
        expected_api_key=anthropic_key,
        models=["claude-sonnet-4-5-mock", "claude-haiku-mock"],
        valid_spec_payload=valid_spec,
    )
    gem_state = MockProviderState(
        expected_api_key=gemini_key,
        models=["gemini-2.5-flash", "gemini-2.5-pro"],
        valid_spec_payload=valid_spec,
    )

    oai_port, ant_port, gem_port = find_free_port(), find_free_port(), find_free_port()
    eng_port = find_free_port()
    app = create_app(
        EngineConfig(
            host="127.0.0.1",
            port=eng_port,
            data_dir=tmp_path / "multiprotocol-engine",
            credential_namespace=f"BookSourceStudioTest:{uuid.uuid4().hex[:12]}",
        )
    )
    base = f"http://127.0.0.1:{eng_port}"

    with run_uvicorn_server(create_mock_provider_app(oai_state), host="127.0.0.1", port=oai_port), run_uvicorn_server(
        create_mock_anthropic_app(ant_state), host="127.0.0.1", port=ant_port
    ), run_uvicorn_server(create_mock_gemini_app(gem_state), host="127.0.0.1", port=gem_port), run_uvicorn_server(
        app, host="127.0.0.1", port=eng_port
    ):
        async with httpx.AsyncClient(base_url=base, timeout=20.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            h = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            kinds = (await client.get("/api/v1/ai/provider-kinds", headers=h)).json()
            assert [k["kind"] for k in kinds] == ["openai_compatible", "anthropic", "gemini"]

            # Save OpenAI, Anthropic (/v1 tolerated), and Gemini (/v1beta tolerated)
            for payload in (
                {
                    "providerId": "p-oai",
                    "name": "OpenAI Native",
                    "kind": "openai_compatible",
                    "endpoint": f"http://127.0.0.1:{oai_port}/v1",
                    "defaultModel": "gpt-4.1-mini",
                    "apiKey": openai_key,
                    "timeoutSeconds": 0.4,
                },
                {
                    "providerId": "p-ant",
                    "name": "Anthropic Native",
                    "kind": "anthropic",
                    "endpoint": f"http://127.0.0.1:{ant_port}",
                    "defaultModel": "claude-sonnet-4-5-mock",
                    "apiKey": anthropic_key,
                    "timeoutSeconds": 0.4,
                },
                {
                    "providerId": "p-gem",
                    "name": "Gemini Native",
                    "kind": "gemini",
                    "endpoint": f"http://127.0.0.1:{gem_port}/v1beta",
                    "defaultModel": "gemini-2.5-flash",
                    "apiKey": gemini_key,
                    "timeoutSeconds": 0.4,
                },
            ):
                r = await client.post("/api/v1/ai/providers", headers=h, json=payload)
                assert r.status_code == 200 and r.json()["kind"] == payload["kind"]

            v_oai = (await client.post("/api/v1/ai/providers/p-oai/validate", headers=h)).json()
            v_ant = (await client.post("/api/v1/ai/providers/p-ant/validate", headers=h)).json()
            v_gem = (await client.post("/api/v1/ai/providers/p-gem/validate", headers=h)).json()
            assert v_oai["ok"] is True and v_oai["availableModels"] == ["gpt-4.1-mini"]
            assert v_ant["ok"] is True and "claude-sonnet-4-5-mock" in v_ant["availableModels"]
            assert v_gem["ok"] is True and v_gem["availableModels"] == ["gemini-2.5-flash", "gemini-2.5-pro"]
            assert "text-embedding-004" not in v_gem["availableModels"]

            # Bind distinct protocols to the 3 AI tasks
            assert (await client.put("/api/v1/ai/bindings/rule_candidate", headers=h, json={"providerId": "p-oai", "model": "gpt-4.1-mini"})).status_code == 200
            assert (await client.put("/api/v1/ai/bindings/rule_review", headers=h, json={"providerId": "p-ant", "model": "claude-sonnet-4-5-mock"})).status_code == 200
            assert (await client.put("/api/v1/ai/bindings/rule_repair", headers=h, json={"providerId": "p-gem", "model": "models/gemini-2.5-flash"})).status_code == 200

            # Project setup with 4 controlled fixtures
            proj = await client.post(
                "/api/v1/projects",
                headers=h,
                json={"name": "Multi-Protocol Novel Project", "baseUrl": "https://fixture.example.test"},
            )
            pid = proj.json()["project"]["projectId"]
            wid = proj.json()["project"]["websiteId"]
            sid = proj.json()["project"]["sourceId"]
            rev = proj.json()["project"]["revision"]
            for st_name, page_url, html in _load_novel_samples():
                cap = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=h,
                    json={"stage": st_name, "mode": "manual", "pageUrl": page_url, "html": html, "expectedRevision": rev},
                )
                rev = cap.json()["projectRevision"]

            # Task 1: rule_candidate via OpenAI-compatible
            cand_prev = (
                await client.post("/api/v1/rules/generate/preview-payload", headers=h, json={"projectId": pid, "stage": "search"})
            ).json()
            assert cand_prev["providerKind"] == "openai_compatible"
            cand_gen = (
                await client.post(
                    "/api/v1/rules/generate",
                    headers=h,
                    json={"projectId": pid, "stage": "search", "userConfirmedSend": True, "previewToken": cand_prev["previewToken"]},
                )
            ).json()
            assert cand_gen["ok"] is True and cand_gen["providerId"] == "p-oai"

            # Re-bind rule_candidate to Anthropic when /v1/models is unsupported (404): manual model name MUST still work
            ant_state.scenario = "models_unsupported"
            v_ant_nolist = (await client.post("/api/v1/ai/providers/p-ant/validate", headers=h)).json()
            assert v_ant_nolist["ok"] is False
            assert v_ant_nolist["errorCode"] == "PROVIDER_LIST_MODELS_UNSUPPORTED"
            assert v_ant_nolist["listModelsSupported"] is False
            ant_state.scenario = "valid"

            assert (await client.put("/api/v1/ai/bindings/rule_candidate", headers=h, json={"providerId": "p-ant", "model": "claude-manual-custom"})).status_code == 200
            ant_cand_prev = (
                await client.post("/api/v1/rules/generate/preview-payload", headers=h, json={"projectId": pid, "stage": "detail"})
            ).json()
            assert ant_cand_prev["providerKind"] == "anthropic" and ant_cand_prev["model"] == "claude-manual-custom"
            ant_cand_gen = (
                await client.post(
                    "/api/v1/rules/generate",
                    headers=h,
                    json={"projectId": pid, "stage": "detail", "userConfirmedSend": True, "previewToken": ant_cand_prev["previewToken"]},
                )
            ).json()
            assert ant_cand_gen["ok"] is True and ant_cand_gen["usage"]["totalTokens"] == 220

            # Task 2 & 3: Break toc selector -> fail chain -> run rule_review via Anthropic -> run rule_repair via Gemini
            broken_spec = json.loads(json.dumps(valid_spec))
            broken_spec["id"] = sid
            broken_spec["toc"]["listSelector"] = ".non-existent-toc"
            upd = await client.patch(
                f"/api/v1/projects/{pid}",
                headers=h,
                json={"expectedRevision": rev, "draftSpec": broken_spec},
            )
            rev = upd.json()["project"]["revision"]
            fail_run = (await client.post("/api/v1/tests/runs", headers=h, json={"projectId": pid, "keyword": "星海"})).json()
            assert fail_run["ok"] is False

            # Simulate adapted toc HTML containing catalog-panel/chapter-row for mock repair to match
            toc_new_html = (
                "<html><body><section id='catalog-panel'>"
                "<div class='chapter-row'><a class='chapter-link' href='/book/1001/ch-1.html'>第一章 初入星海</a></div>"
                "</section></body></html>"
            )
            cap_toc = await client.post(
                f"/api/v1/websites/{wid}/capture",
                headers=h,
                json={"stage": "toc", "mode": "manual", "pageUrl": "https://fixture.example.test/book/1001/toc.html", "html": toc_new_html, "expectedRevision": rev},
            )
            rev = cap_toc.json()["projectRevision"]
            fail_run2 = (await client.post("/api/v1/tests/runs", headers=h, json={"projectId": pid, "keyword": "星海"})).json()
            assert fail_run2["ok"] is False

            rev_prev = (
                await client.post(
                    "/api/v1/repairs/preview-payload",
                    headers=h,
                    json={"projectId": pid, "task": "rule_review", "triggerKind": "chain_test", "testRunId": fail_run2["runId"]},
                )
            ).json()
            assert rev_prev["providerKind"] == "anthropic" and rev_prev["configured"] is True
            rev_res = (
                await client.post(
                    "/api/v1/repairs",
                    headers=h,
                    json={
                        "projectId": pid,
                        "task": "rule_review",
                        "triggerKind": "chain_test",
                        "testRunId": fail_run2["runId"],
                        "userConfirmedSend": True,
                        "previewToken": rev_prev["previewToken"],
                    },
                )
            ).json()
            assert rev_res["status"] == "REVIEW_REQUIRED" and rev_res["providerId"] == "p-ant"
            assert ant_state.last_requests[-1]["protocol"] == "anthropic"

            rep_prev = (
                await client.post(
                    "/api/v1/repairs/preview-payload",
                    headers=h,
                    json={
                        "projectId": pid,
                        "task": "rule_repair",
                        "triggerKind": "chain_test",
                        "testRunId": fail_run2["runId"],
                        "reviewRunId": rev_res["repairId"],
                    },
                )
            ).json()
            assert rep_prev["providerKind"] == "gemini" and rep_prev["configured"] is True
            rep_res = (
                await client.post(
                    "/api/v1/repairs",
                    headers=h,
                    json={
                        "projectId": pid,
                        "task": "rule_repair",
                        "triggerKind": "chain_test",
                        "testRunId": fail_run2["runId"],
                        "reviewRunId": rev_res["repairId"],
                        "userConfirmedSend": True,
                        "previewToken": rep_prev["previewToken"],
                    },
                )
            ).json()
            assert rep_res["status"] == "REVIEW_REQUIRED" and rep_res["providerId"] == "p-gem"
            assert rep_res["retestReport"]["chainRegression"]["ok"] is True
            assert gem_state.last_requests[-1]["protocol"] == "gemini"

            # Protocol error mapping checks on Anthropic & Gemini (401, 429, 529/503, timeout, invalid_json, invalid_schema)
            ant_state.expected_api_key = "different-secret"
            assert (await client.post("/api/v1/ai/providers/p-ant/validate", headers=h)).json()["errorCode"] == "PROVIDER_AUTH_ERROR"
            ant_state.expected_api_key = anthropic_key

            gem_state.expected_api_key = "different-gemini-secret"
            assert (await client.post("/api/v1/ai/providers/p-gem/validate", headers=h)).json()["errorCode"] == "PROVIDER_AUTH_ERROR"
            gem_state.expected_api_key = gemini_key

            await client.put("/api/v1/ai/bindings/rule_candidate", headers=h, json={"providerId": "p-gem", "model": "gemini-2.5-flash"})
            for scen, exp_code in (
                ("rate_limit", "AI_RATE_LIMITED"),
                ("overloaded", "AI_PROVIDER_OVERLOADED"),
                ("invalid_json", "AI_INVALID_JSON"),
                ("invalid_schema", "AI_INVALID_SCHEMA"),
                ("timeout", "AI_TIMEOUT"),
            ):
                gem_state.scenario = scen
                gp = (await client.post("/api/v1/rules/generate/preview-payload", headers=h, json={"projectId": pid, "stage": "search"})).json()
                gr = (
                    await client.post(
                        "/api/v1/rules/generate",
                        headers=h,
                        json={"projectId": pid, "stage": "search", "userConfirmedSend": True, "previewToken": gp["previewToken"]},
                    )
                ).json()
                assert gr["ok"] is False and gr["errorCode"] == exp_code, (scen, gr)


@pytest.mark.asyncio
async def test_r4_b3_04_preview_binding_invalidation_secret_isolation_and_manual_fallback(
    tmp_path: Path,
) -> None:
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    ant_secret = f"sk-ant-iso-{uuid.uuid4().hex[:10]}"
    gem_secret = f"AIzaSyIsoGeminiKey{uuid.uuid4().hex[:10]}"

    ant_state = MockProviderState(expected_api_key=ant_secret, models=["claude-sonnet-iso"], valid_spec_payload=valid_spec)
    gem_state = MockProviderState(expected_api_key=gem_secret, models=["gemini-iso"], valid_spec_payload=valid_spec)
    ant_port, gem_port = find_free_port(), find_free_port()
    eng_port = find_free_port()

    data_dir = tmp_path / "iso-engine"
    app = create_app(
        EngineConfig(
            host="127.0.0.1",
            port=eng_port,
            data_dir=data_dir,
            credential_namespace=f"BookSourceStudioTest:{uuid.uuid4().hex[:12]}",
        )
    )
    base = f"http://127.0.0.1:{eng_port}"

    log_buf = io.StringIO()
    log_handler = logging.StreamHandler(log_buf)
    log_handler.addFilter(SecretRedactingFilter(app.state.credential_store))
    ai_logger = logging.getLogger("local_engine.ai")
    ai_logger.addHandler(log_handler)

    try:
        with run_uvicorn_server(create_mock_anthropic_app(ant_state), host="127.0.0.1", port=ant_port), run_uvicorn_server(
            create_mock_gemini_app(gem_state), host="127.0.0.1", port=gem_port
        ), run_uvicorn_server(app, host="127.0.0.1", port=eng_port):
            async with httpx.AsyncClient(base_url=base, timeout=20.0) as client:
                sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
                h = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

                await client.post(
                    "/api/v1/ai/providers",
                    headers=h,
                    json={
                        "providerId": "iso-ant",
                        "name": "Iso Anthropic",
                        "kind": "anthropic",
                        "endpoint": f"http://127.0.0.1:{ant_port}",
                        "defaultModel": "claude-sonnet-iso",
                        "apiKey": ant_secret,
                    },
                )
                await client.post(
                    "/api/v1/ai/providers",
                    headers=h,
                    json={
                        "providerId": "iso-gem",
                        "name": "Iso Gemini",
                        "kind": "gemini",
                        "endpoint": f"http://127.0.0.1:{gem_port}",
                        "defaultModel": "gemini-iso",
                        "apiKey": gem_secret,
                    },
                )
                await client.put("/api/v1/ai/bindings/rule_candidate", headers=h, json={"providerId": "iso-ant", "model": "claude-sonnet-iso"})

                proj = await client.post(
                    "/api/v1/projects",
                    headers=h,
                    json={"name": "Isolation Source", "baseUrl": "https://fixture.example.test"},
                )
                pid = proj.json()["project"]["projectId"]
                wid = proj.json()["project"]["websiteId"]
                sid = proj.json()["project"]["sourceId"]
                rev = proj.json()["project"]["revision"]
                for st_name, page_url, html in _load_novel_samples():
                    cap = await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=h,
                        json={"stage": st_name, "mode": "manual", "pageUrl": page_url, "html": html, "expectedRevision": rev},
                    )
                    rev = cap.json()["projectRevision"]

                # Preview for Anthropic -> switch model or provider or protocol -> stale with 0 outbound calls
                prev = (await client.post("/api/v1/rules/generate/preview-payload", headers=h, json={"projectId": pid, "stage": "search", "failureContext": "ctx1"})).json()
                tok = prev["previewToken"]

                # Mutate failureContext
                r_ctx = await client.post(
                    "/api/v1/rules/generate",
                    headers=h,
                    json={"projectId": pid, "stage": "search", "userConfirmedSend": True, "previewToken": tok, "failureContext": "ctx2"},
                )
                assert r_ctx.status_code == 409 and r_ctx.json()["error"]["code"] == "AI_PREVIEW_STALE"

                # Switch binding to another model / provider (gemini) -> old token must be stale
                await client.put("/api/v1/ai/bindings/rule_candidate", headers=h, json={"providerId": "iso-gem", "model": "gemini-iso"})
                r_prov = await client.post(
                    "/api/v1/rules/generate",
                    headers=h,
                    json={"projectId": pid, "stage": "search", "userConfirmedSend": True, "previewToken": tok, "failureContext": "ctx1"},
                )
                assert r_prov.status_code == 409 and r_prov.json()["error"]["code"] == "AI_PREVIEW_STALE"
                assert ant_state.chat_completion_calls == 0 and gem_state.chat_completion_calls == 0

                # Valid Gemini confirmation works cleanly
                prev_g = (await client.post("/api/v1/rules/generate/preview-payload", headers=h, json={"projectId": pid, "stage": "search"})).json()
                r_ok = await client.post(
                    "/api/v1/rules/generate",
                    headers=h,
                    json={"projectId": pid, "stage": "search", "userConfirmedSend": True, "previewToken": prev_g["previewToken"]},
                )
                assert r_ok.status_code == 200 and r_ok.json()["ok"] is True

                # When model becomes completely unreachable, manual editing + test + version + dual export MUST succeed
                await client.post(
                    "/api/v1/ai/providers",
                    headers=h,
                    json={
                        "providerId": "iso-gem",
                        "name": "Iso Gemini Broken",
                        "kind": "gemini",
                        "endpoint": "https://unreachable.invalid",
                        "defaultModel": "gemini-iso",
                        "timeoutSeconds": 0.5,
                    },
                )
                manual_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json").read_text(encoding="utf-8"))
                manual_spec["id"] = sid
                same_page_dir = FIXTURES_DIR / "novel_site_same_page"
                for sp_stage, sp_url, sp_file in (
                    ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
                    ("detail", "https://fixture.example.test/book/2001.html", "book_and_toc.html"),
                    ("toc", "https://fixture.example.test/book/2001.html", "book_and_toc.html"),
                    ("content", "https://fixture.example.test/book/2001/ch-1.html", "chapter1.html"),
                ):
                    cap_sp = await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=h,
                        json={
                            "stage": sp_stage,
                            "mode": "manual",
                            "pageUrl": sp_url,
                            "html": (same_page_dir / sp_file).read_text(encoding="utf-8"),
                            "expectedRevision": rev,
                        },
                    )
                    assert cap_sp.status_code == 200
                    rev = cap_sp.json()["projectRevision"]

                upd = await client.patch(f"/api/v1/projects/{pid}", headers=h, json={"expectedRevision": rev, "draftSpec": manual_spec})
                assert upd.status_code == 200
                rev = upd.json()["project"]["revision"]

                chain_ok = await client.post("/api/v1/tests/runs", headers=h, json={"projectId": pid, "keyword": "星海"})
                assert chain_ok.status_code == 200 and chain_ok.json()["ok"] is True
                v1 = await client.post(
                    f"/api/v1/sources/{sid}/versions",
                    headers=h,
                    json={"expectedRevision": rev, "origin": "manual", "changeSummary": "人工无模型兜底版"},
                )
                assert v1.status_code == 201
                v1_id = v1.json()["versionId"]
                assert (
                    await client.post("/api/v1/tests/runs", headers=h, json={"projectId": pid, "ruleSetId": v1_id, "keyword": "星海"})
                ).json()["ok"] is True
                assert (await client.post(f"/api/v1/sources/{sid}/export", headers=h, json={"versionId": v1_id, "adapterId": "legado-3", "targetVersion": "3.26101819"})).status_code == 200
                cnr_exp = await client.post(f"/api/v1/sources/{sid}/export", headers=h, json={"versionId": v1_id, "adapterId": "code-novel-reader", "targetVersion": "0.7.4"})
                assert cnr_exp.status_code == 200, cnr_exp.text

                # Export ProjectPackageV1 & submission package & offline community build -> assert zero secret across all 5 surfaces
                cloud_api_root = str(REPO_ROOT / "apps" / "cloud-api")
                if cloud_api_root not in sys.path:
                    sys.path.insert(0, cloud_api_root)
                from cloud_api.sqlite_exporter import export_sqlite_to_package

                pkg_obj, _exp_meta = export_sqlite_to_package(
                    sqlite_path=data_dir / "db" / "studio.db",
                    snapshots_dir=data_dir / "snapshots",
                    include_samples=True,
                )
                pkg_json = pkg_obj.model_dump_json()

                sub_prev = await client.post(
                    f"/api/v1/sources/{sid}/submission-package/preview",
                    headers=h,
                    json={
                        "versionId": v1_id,
                        "entryId": "iso-manual-fallback",
                        "revision": 1,
                        "displayName": "Isolation Check Source",
                        "contributor": "qa",
                        "license": "MIT",
                        "changeSummary": "Verify zero secret leakage",
                        "originType": "controlled-fixture",
                        "targets": [{"adapterId": "legado-3", "targetVersion": "3.26101819", "evidenceType": "controlled-fixture"}],
                    },
                )
                assert sub_prev.status_code == 200 and sub_prev.json()["eligible"] is True, sub_prev.json()
                sub_gen = await client.post(
                    f"/api/v1/sources/{sid}/submission-package",
                    headers=h,
                    json={
                        "versionId": v1_id,
                        "entryId": "iso-manual-fallback",
                        "revision": 1,
                        "displayName": "Isolation Check Source",
                        "contributor": "qa",
                        "license": "MIT",
                        "changeSummary": "Verify zero secret leakage",
                        "originType": "controlled-fixture",
                        "targets": [{"adapterId": "legado-3", "targetVersion": "3.26101819", "evidenceType": "controlled-fixture"}],
                        "previewToken": sub_prev.json()["previewToken"],
                        "expectedPreviewDigest": sub_prev.json()["previewDigest"],
                        "userConfirmedPublicFields": True,
                    },
                )
                assert sub_gen.status_code == 200
                sub_data = sub_gen.json()

                comm_dir = tmp_path / "iso-community"
                comm_out = tmp_path / "iso-community-out"
                sub_dir = comm_dir / "submissions" / "iso-manual-fallback" / "r1"
                sub_dir.mkdir(parents=True, exist_ok=True)
                (sub_dir / "manifest.json").write_text(sub_data["manifestJson"], encoding="utf-8")
                (sub_dir / "source.json").write_text(sub_data["sourceJson"], encoding="utf-8")
                assert (
                    subprocess.run(
                        [sys.executable, "scripts/validate_community.py", "--community-dir", str(comm_dir), "--allow-empty-baseline"],
                        capture_output=True,
                        text=True,
                        check=False,
                    ).returncode
                    == 0
                )
                assert (
                    subprocess.run(
                        [sys.executable, "scripts/build_community.py", "--community-dir", str(comm_dir), "--output-dir", str(comm_out), "--allow-empty-baseline"],
                        capture_output=True,
                        text=True,
                        check=False,
                    ).returncode
                    == 0
                )
                comm_texts = "\n".join(
                    p.read_text(encoding="utf-8", errors="ignore")
                    for p in list(comm_dir.rglob("*.json")) + list(comm_out.rglob("*.json"))
                )

                api_dump = json.dumps(
                    {
                        "providers": (await client.get("/api/v1/ai/providers", headers=h)).json(),
                        "calls": (await client.get(f"/api/v1/projects/{pid}/model-calls", headers=h)).json(),
                        "sub": sub_data,
                    },
                    ensure_ascii=False,
                )
                db_bytes = (data_dir / "db" / "studio.db").read_bytes()
                logs_text = log_buf.getvalue()
                for secret in (ant_secret, gem_secret):
                    assert secret not in api_dump
                    assert secret not in pkg_json
                    assert secret not in comm_texts
                    assert secret not in logs_text
                    assert secret.encode("utf-8") not in db_bytes
    finally:
        ai_logger.removeHandler(log_handler)


class _FaultyOsStoreWrapper:
    """Test double wrapping WindowsCredentialManagerStore to inject read/put/delete failures."""

    def __init__(self, inner: WindowsCredentialManagerStore | InMemoryCredentialStore) -> None:
        self._inner = inner
        self.fail_delete: bool = False
        self.fail_put: bool = False
        self.fail_read: bool = False

    def put_secret(self, credential_ref: str, secret: str) -> None:
        if self.fail_put:
            raise CredentialStoreError(
                "CREDENTIAL_STORE_WRITE_FAILED",
                f"Simulated Win32 write failure for '{credential_ref}'.",
            )
        self._inner.put_secret(credential_ref, secret)

    def get_secret(self, credential_ref: str) -> str | None:
        if self.fail_read:
            raise CredentialStoreError(
                "CREDENTIAL_STORE_READ_FAILED",
                f"Simulated Win32 read failure for '{credential_ref}'.",
            )
        return self._inner.get_secret(credential_ref)

    def delete_secret(self, credential_ref: str) -> None:
        if self.fail_delete:
            raise CredentialStoreError(
                "CREDENTIAL_STORE_DELETE_FAILED",
                f"Simulated Win32 delete failure for '{credential_ref}'.",
            )
        self._inner.delete_secret(credential_ref)

    def registered_secrets(self) -> list[str]:
        return self._inner.registered_secrets()


class _CommitFailureInjector:
    """Wraps a SQLAlchemy session_factory to arm one-shot session.commit() failures."""

    def __init__(self, base_factory: Any) -> None:
        self._base_factory = base_factory
        self.fail_next_commit: bool = False
        self.on_commit_fail: Any = None

    def __call__(self) -> Any:
        session = self._base_factory()
        orig_commit = session.commit

        def _wrapped_commit() -> None:
            if self.fail_next_commit:
                self.fail_next_commit = False
                if callable(self.on_commit_fail):
                    cb = self.on_commit_fail
                    self.on_commit_fail = None
                    cb()
                raise RuntimeError("Simulated SQLite commit failure")
            orig_commit()

        session.commit = _wrapped_commit
        return session


@pytest.mark.asyncio
async def test_r4_b3_05_cross_mode_credential_and_provider_delete_and_failure_safety(
    tmp_path: Path,
) -> None:
    assert sys.platform == "win32"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    ns_cross = f"BookSourceStudioTest:{uuid.uuid4().hex[:12]}"
    ns_fail = f"BookSourceStudioTest:{uuid.uuid4().hex[:12]}"
    data_dir = tmp_path / "cross-mode-engine"

    os_secret = f"sk-cross-os-{uuid.uuid4().hex[:8]}"
    mem_secret = f"sk-cross-mem-{uuid.uuid4().hex[:8]}"
    os_secret_2 = f"sk-del-os-{uuid.uuid4().hex[:8]}"
    mem_secret_2 = f"sk-del-mem-{uuid.uuid4().hex[:8]}"
    os_secret_3 = f"sk-fail-os-{uuid.uuid4().hex[:8]}"

    mock_state = MockProviderState(expected_api_key=os_secret, valid_spec_payload=valid_spec)
    mock_port = find_free_port()
    mock_app = create_mock_provider_app(mock_state)

    proc1 = proc2 = None
    try:
        with run_uvicorn_server(mock_app, host="127.0.0.1", port=mock_port):
            # --- Subprocess #1: write OS secret, switch to session_memory & write mem secret, delete credential & provider ---
            p1_port = find_free_port()
            proc1 = _spawn_local_engine_subprocess(port=p1_port, data_dir=data_dir, credential_namespace=ns_cross)
            base1 = f"http://127.0.0.1:{p1_port}"
            async with httpx.AsyncClient(base_url=base1, timeout=20.0) as c1:
                sess = await c1.post("/api/v1/system/local-session", headers={"Origin": base1})
                h1 = {"Origin": base1, "Authorization": f"Bearer {sess.json()['token']}"}

                assert (
                    await c1.post(
                        "/api/v1/ai/providers",
                        headers=h1,
                        json={
                            "providerId": "p-cross",
                            "name": "Cross Mode Provider",
                            "kind": "openai_compatible",
                            "endpoint": f"http://127.0.0.1:{mock_port}",
                            "defaultModel": "mock-novel-v1",
                            "apiKey": os_secret,
                        },
                    )
                ).status_code == 200
                assert f"{ns_cross}:cred:p-cross" in WindowsCredentialManagerStore.list_targets(ns_cross)

                v1 = await c1.post("/api/v1/ai/providers/p-cross/validate", headers=h1)
                assert v1.status_code == 200 and v1.json()["ok"] is True

                assert (
                    await c1.put(
                        "/api/v1/ai/bindings/rule_candidate",
                        headers=h1,
                        json={"providerId": "p-cross", "model": "mock-novel-v1"},
                    )
                ).status_code == 200

                proj = await c1.post(
                    "/api/v1/projects",
                    headers=h1,
                    json={"name": "Cross Delete Proj", "baseUrl": "https://fixture.example.test"},
                )
                pid = proj.json()["project"]["projectId"]
                wid = proj.json()["project"]["websiteId"]
                rev = proj.json()["project"]["revision"]
                for st_name, page_url, html in _load_novel_samples():
                    cap = await c1.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=h1,
                        json={"stage": st_name, "mode": "manual", "pageUrl": page_url, "html": html, "expectedRevision": rev},
                    )
                    rev = cap.json()["projectRevision"]

                prev_before_del = await c1.post(
                    "/api/v1/rules/generate/preview-payload",
                    headers=h1,
                    json={"projectId": pid, "stage": "search"},
                )
                assert prev_before_del.status_code == 200 and prev_before_del.json()["configured"] is True
                stale_token = prev_before_del.json()["previewToken"]

                # Switch to session_memory and overwrite secret there too -> both stores now have a copy
                assert (
                    await c1.put("/api/v1/ai/credential-store/mode", headers=h1, json={"mode": "session_memory"})
                ).status_code == 200
                assert (
                    await c1.put(
                        "/api/v1/ai/providers/p-cross/credential",
                        headers=h1,
                        json={"apiKey": mem_secret},
                    )
                ).status_code == 200

                # Delete credential while in session_memory -> must wipe BOTH memory and OS copies
                del_cred = await c1.delete("/api/v1/ai/providers/p-cross/credential", headers=h1)
                assert del_cred.status_code == 200, del_cred.text
                assert del_cred.json()["hasCredential"] is False
                assert f"{ns_cross}:cred:p-cross" not in WindowsCredentialManagerStore.list_targets(ns_cross)

                # Switch back to OS mode -> old OS secret must NOT come back
                assert (
                    await c1.put(
                        "/api/v1/ai/credential-store/mode",
                        headers=h1,
                        json={"mode": "windows_credential_manager"},
                    )
                ).status_code == 200
                p_list = (await c1.get("/api/v1/ai/providers", headers=h1)).json()
                assert p_list[0]["hasCredential"] is False
                assert p_list[0]["credentialStatus"] == "missing"

                calls_before = mock_state.total_requests
                v_after_del = await c1.post("/api/v1/ai/providers/p-cross/validate", headers=h1)
                assert v_after_del.status_code == 200 and v_after_del.json()["ok"] is False
                assert v_after_del.json()["errorCode"] == "AI_CREDENTIAL_MISSING"

                g_after_del = await c1.post(
                    "/api/v1/rules/generate",
                    headers=h1,
                    json={"projectId": pid, "stage": "search", "userConfirmedSend": True, "previewToken": stale_token},
                )
                assert g_after_del.status_code == 422
                assert g_after_del.json()["error"]["code"] == "AI_CREDENTIAL_MISSING"
                assert mock_state.total_requests == calls_before

                # Subcase B: create p-del in OS mode, copy to session_memory, delete provider in session_memory
                assert (
                    await c1.post(
                        "/api/v1/ai/providers",
                        headers=h1,
                        json={
                            "providerId": "p-del",
                            "name": "Provider To Delete",
                            "endpoint": f"http://127.0.0.1:{mock_port}",
                            "defaultModel": "mock-novel-v1",
                            "apiKey": os_secret_2,
                        },
                    )
                ).status_code == 200
                assert (
                    await c1.put("/api/v1/ai/credential-store/mode", headers=h1, json={"mode": "session_memory"})
                ).status_code == 200
                assert (
                    await c1.put("/api/v1/ai/providers/p-del/credential", headers=h1, json={"apiKey": mem_secret_2})
                ).status_code == 200
                assert (await c1.delete("/api/v1/ai/providers/p-del", headers=h1)).status_code == 204
                assert f"{ns_cross}:cred:p-del" not in WindowsCredentialManagerStore.list_targets(ns_cross)

                assert (
                    await c1.put(
                        "/api/v1/ai/credential-store/mode",
                        headers=h1,
                        json={"mode": "windows_credential_manager"},
                    )
                ).status_code == 200
                recreate = await c1.post(
                    "/api/v1/ai/providers",
                    headers=h1,
                    json={
                        "providerId": "p-del",
                        "name": "Provider Recreated Without Key",
                        "endpoint": f"http://127.0.0.1:{mock_port}",
                        "defaultModel": "mock-novel-v1",
                    },
                )
                assert recreate.status_code == 200
                assert recreate.json()["hasCredential"] is False
                v_recreate = await c1.post("/api/v1/ai/providers/p-del/validate", headers=h1)
                assert v_recreate.status_code == 200 and v_recreate.json()["ok"] is False
                assert v_recreate.json()["errorCode"] == "AI_CREDENTIAL_MISSING"
                assert mock_state.total_requests == calls_before

            _stop_subprocess(proc1)
            proc1 = None

            # --- Subprocess #2: restart engine -> p-cross & p-del still have no credential, 0 outbound calls ---
            p2_port = find_free_port()
            proc2 = _spawn_local_engine_subprocess(port=p2_port, data_dir=data_dir, credential_namespace=ns_cross)
            base2 = f"http://127.0.0.1:{p2_port}"
            async with httpx.AsyncClient(base_url=base2, timeout=20.0) as c2:
                sess2 = await c2.post("/api/v1/system/local-session", headers={"Origin": base2})
                h2 = {"Origin": base2, "Authorization": f"Bearer {sess2.json()['token']}"}
                plist2 = {row["providerId"]: row for row in (await c2.get("/api/v1/ai/providers", headers=h2)).json()}
                assert plist2["p-cross"]["hasCredential"] is False
                assert plist2["p-del"]["hasCredential"] is False
                v2 = await c2.post("/api/v1/ai/providers/p-cross/validate", headers=h2)
                assert v2.json()["ok"] is False and v2.json()["errorCode"] == "AI_CREDENTIAL_MISSING"
                assert mock_state.total_requests == calls_before
            _stop_subprocess(proc2)
            proc2 = None

            # --- Subcase C: OS delete failure & OS unavailable state preserve retryability & block old secret ---
            app3_port = find_free_port()
            app3 = create_app(EngineConfig(host="127.0.0.1", port=app3_port, data_dir=tmp_path / "fail-delete-engine"))
            real_inner = WindowsCredentialManagerStore(namespace=ns_fail)
            faulty_os = _FaultyOsStoreWrapper(real_inner)
            probe_available = True
            store3 = ManagedCredentialStore(
                backend_preference="windows_credential_manager",
                namespace=ns_fail,
                os_store=faulty_os,
                os_probe=lambda: (probe_available, None if probe_available else "Simulated locked vault"),
            )
            router3 = ProviderRouter(store3)
            app3.state.credential_store = store3
            app3.state.ai_provider = router3
            app3.state.workbench_service._credential_store = store3
            app3.state.workbench_service._ai_provider = router3

            mock_state.expected_api_key = os_secret_3
            with run_uvicorn_server(app3, host="127.0.0.1", port=app3_port):
                base3 = f"http://127.0.0.1:{app3_port}"
                async with httpx.AsyncClient(base_url=base3, timeout=20.0) as c3:
                    sess3 = await c3.post("/api/v1/system/local-session", headers={"Origin": base3})
                    h3 = {"Origin": base3, "Authorization": f"Bearer {sess3.json()['token']}"}
                    assert (
                        await c3.post(
                            "/api/v1/ai/providers",
                            headers=h3,
                            json={
                                "providerId": "p-fail",
                                "name": "Failure Safe Provider",
                                "endpoint": f"http://127.0.0.1:{mock_port}",
                                "defaultModel": "mock-novel-v1",
                                "apiKey": os_secret_3,
                            },
                        )
                    ).status_code == 200
                    assert (await c3.post("/api/v1/ai/providers/p-fail/validate", headers=h3)).json()["ok"] is True

                    # Inject Win32 delete failure
                    faulty_os.fail_delete = True
                    calls_before_c = mock_state.total_requests
                    del_fail = await c3.delete("/api/v1/ai/providers/p-fail", headers=h3)
                    assert del_fail.status_code == 503
                    assert del_fail.json()["error"]["code"] == "CREDENTIAL_STORE_DELETE_FAILED"

                    # Provider row must stay retryable, disabled, unusable (0 outbound calls!)
                    listed3 = (await c3.get("/api/v1/ai/providers", headers=h3)).json()
                    assert len(listed3) == 1
                    assert listed3[0]["providerId"] == "p-fail"
                    assert listed3[0]["enabled"] is False
                    assert listed3[0]["hasCredential"] is False
                    val_blocked = await c3.post("/api/v1/ai/providers/p-fail/validate", headers=h3)
                    assert val_blocked.json()["ok"] is False
                    assert mock_state.total_requests == calls_before_c

                    # Also test switching to session_memory while OS probe is unavailable -> still refuses delete cleanly
                    assert (
                        await c3.put("/api/v1/ai/credential-store/mode", headers=h3, json={"mode": "session_memory"})
                    ).status_code == 200
                    probe_available = False
                    del_unavail = await c3.delete("/api/v1/ai/providers/p-fail", headers=h3)
                    assert del_unavail.status_code == 503

                    # Recover OS store & probe -> retry DELETE succeeds and wipes OS entry
                    faulty_os.fail_delete = False
                    probe_available = True
                    del_retry = await c3.delete("/api/v1/ai/providers/p-fail", headers=h3)
                    assert del_retry.status_code == 204
                    assert f"{ns_fail}:cred:p-fail" not in WindowsCredentialManagerStore.list_targets(ns_fail)
                    assert (await c3.get("/api/v1/ai/providers", headers=h3)).json() == []
    finally:
        if proc1 is not None:
            _stop_subprocess(proc1)
        if proc2 is not None:
            _stop_subprocess(proc2)
        WindowsCredentialManagerStore.delete_namespace(ns_cross)
        WindowsCredentialManagerStore.delete_namespace(ns_fail)


@pytest.mark.asyncio
async def test_r4_b3_06_rule_candidate_unified_redaction_and_secret_candidate_rejection(
    tmp_path: Path,
) -> None:
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    ns = f"BookSourceStudioTest:{uuid.uuid4().hex[:12]}"
    data_dir = tmp_path / "redaction-engine"

    # Distinguishable secrets: auth_secret in auth header, prompt_secret leaked across all 4 prompt inputs
    auth_secret = f"sk-auth-only-{uuid.uuid4().hex[:10]}"
    prompt_secret = f"synth-leaked-token-{uuid.uuid4().hex[:10]}"

    mock_state = MockProviderState(expected_api_key=auth_secret, valid_spec_payload=valid_spec)
    mock_port = find_free_port()
    mock_app = create_mock_provider_app(mock_state)

    port = find_free_port()
    cfg = EngineConfig(
        host="127.0.0.1",
        port=port,
        data_dir=data_dir,
        credential_backend="session_memory",
        credential_namespace=ns,
    )
    app = create_app(cfg)

    log_buf = io.StringIO()
    log_handler = logging.StreamHandler(log_buf)
    root_engine_logger = logging.getLogger("local_engine")
    ai_logger = logging.getLogger("local_engine.ai")
    orig_level = root_engine_logger.level
    root_engine_logger.setLevel(logging.DEBUG)
    root_engine_logger.addHandler(log_handler)

    try:
        with run_uvicorn_server(mock_app, host="127.0.0.1", port=mock_port), run_uvicorn_server(
            app, host="127.0.0.1", port=port
        ):
            base = f"http://127.0.0.1:{port}"
            async with httpx.AsyncClient(base_url=base, timeout=20.0) as client:
                sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
                h = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

                # Register both providers so both auth_secret and prompt_secret are known credentials
                assert (
                    await client.post(
                        "/api/v1/ai/providers",
                        headers=h,
                        json={
                            "providerId": "provider-auth",
                            "name": "Active Auth Provider",
                            "kind": "openai_compatible",
                            "endpoint": f"http://127.0.0.1:{mock_port}",
                            "defaultModel": "mock-novel-v1",
                            "apiKey": auth_secret,
                        },
                    )
                ).status_code == 200
                assert (
                    await client.post(
                        "/api/v1/ai/providers",
                        headers=h,
                        json={
                            "providerId": "provider-other",
                            "name": "Secondary Registered Key",
                            "kind": "openai_compatible",
                            "endpoint": f"http://127.0.0.1:{mock_port}",
                            "defaultModel": "mock-novel-v1",
                            "apiKey": prompt_secret,
                        },
                    )
                ).status_code == 200
                assert (
                    await client.put(
                        "/api/v1/ai/bindings/rule_candidate",
                        headers=h,
                        json={"providerId": "provider-auth", "model": "mock-novel-v1"},
                    )
                ).status_code == 200

                # Create project with draft spec containing prompt_secret + snapshot HTML & URL containing prompt_secret
                dirty_draft = json.loads(json.dumps(valid_spec))
                dirty_draft["name"] = f"Draft-{prompt_secret}"
                dirty_draft["search"]["urlTemplate"] = f"https://fixture.example.test/search?q={{keyword}}&token={prompt_secret}"

                proj = await client.post(
                    "/api/v1/projects",
                    headers=h,
                    json={"name": "Redaction Boundary Proj", "baseUrl": "https://fixture.example.test", "initialSpec": dirty_draft},
                )
                assert proj.status_code in (200, 201), proj.text
                pid = proj.json()["project"]["projectId"]
                wid = proj.json()["project"]["websiteId"]
                rev = proj.json()["project"]["revision"]

                raw_search_url = f"https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7&sid={prompt_secret}"
                raw_search_html = f"<!-- leaked header {prompt_secret} -->\n" + (
                    FIXTURES_DIR / "novel_site" / "search.html"
                ).read_text(encoding="utf-8")
                cap_ids: dict[str, str] = {}
                for st_name, page_url, html in [
                    ("search", raw_search_url, raw_search_html),
                    ("detail", "https://fixture.example.test/book/1001.html", (FIXTURES_DIR / "novel_site" / "detail.html").read_text(encoding="utf-8")),
                    ("toc", "https://fixture.example.test/book/1001/toc.html", (FIXTURES_DIR / "novel_site" / "toc.html").read_text(encoding="utf-8")),
                    ("content", "https://fixture.example.test/book/1001/ch-1.html", (FIXTURES_DIR / "novel_site" / "chapter1.html").read_text(encoding="utf-8")),
                ]:
                    cap = await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=h,
                        json={"stage": st_name, "mode": "manual", "pageUrl": page_url, "html": html, "expectedRevision": rev},
                    )
                    assert cap.status_code in (200, 201), cap.text
                    rev = cap.json()["projectRevision"]
                    cap_ids[st_name] = cap.json()["snapshot"]["snapshotId"]

                # Subcase A: preview + confirm + clean candidate with secret echoed in rationale/uncertainties
                failure_ctx = f"Debug failed token={prompt_secret} and bearer={auth_secret}"
                mock_state.custom_generate_payload = {
                    "candidateSpec": valid_spec,
                    "rationale": f"Saw {prompt_secret} in HTML and {auth_secret} in debug note.",
                    "uncertainties": [f"Verify query token {prompt_secret}"],
                }
                prev1 = await client.post(
                    "/api/v1/rules/generate/preview-payload",
                    headers=h,
                    json={"projectId": pid, "stage": "search", "failureContext": failure_ctx},
                )
                assert prev1.status_code == 200
                p1 = prev1.json()
                assert p1["configured"] is True
                for forbidden in (prompt_secret, auth_secret):
                    assert forbidden not in prev1.text
                assert "***REDACTED***" in p1["pageUrl"]
                assert "***REDACTED***" in p1["htmlSnippet"]
                assert "***REDACTED***" in p1["failureContext"]
                assert "***REDACTED***" in json.dumps(p1["currentSpec"], ensure_ascii=False)

                gen1 = await client.post(
                    "/api/v1/rules/generate",
                    headers=h,
                    json={
                        "projectId": pid,
                        "stage": "search",
                        "failureContext": failure_ctx,
                        "userConfirmedSend": True,
                        "previewToken": p1["previewToken"],
                    },
                )
                assert gen1.status_code == 200, gen1.text
                g1 = gen1.json()
                assert g1["ok"] is True and g1["candidate"] is not None
                for forbidden in (prompt_secret, auth_secret):
                    assert forbidden not in gen1.text
                assert "***REDACTED***" in g1["candidate"]["rationale"]

                # Verify auth header used auth_secret while request body EXACTLY matches preview & has neither secret
                assert mock_state.received_auth_headers[-1] == f"Bearer {auth_secret}"
                sent_payload = mock_state.last_requests[-1]["payload"]
                assert sent_payload["pageUrl"] == p1["pageUrl"]
                assert sent_payload["htmlSnippet"] == p1["htmlSnippet"]
                assert sent_payload["currentSpec"] == p1["currentSpec"]
                assert sent_payload["failureContext"] == p1["failureContext"]
                sent_payload_text = json.dumps(sent_payload, ensure_ascii=False)
                assert prompt_secret not in sent_payload_text
                assert auth_secret not in sent_payload_text

                # Verify raw user-saved snapshot preserved on disk & snapshot API
                snap_content = await client.get(f"/api/v1/snapshots/{cap_ids['search']}", headers=h)
                assert snap_content.status_code == 200
                assert prompt_secret in snap_content.json()["html"]
                assert prompt_secret in snap_content.json()["snapshot"]["pageUrl"]

                # Subcase B: candidateSpec containing secret MUST be rejected in BOTH sync and async job
                leaked_spec = json.loads(json.dumps(valid_spec))
                leaked_spec["search"]["urlTemplate"] = f"https://fixture.example.test/search?q={{keyword}}&api_key={prompt_secret}"
                mock_state.custom_generate_payload = {
                    "candidateSpec": leaked_spec,
                    "rationale": f"Candidate leaked {prompt_secret}",
                    "uncertainties": ["None"],
                }

                cand_count_before = len((await client.get(f"/api/v1/projects/{pid}/candidates", headers=h)).json())

                prev2 = await client.post(
                    "/api/v1/rules/generate/preview-payload",
                    headers=h,
                    json={"projectId": pid, "stage": "search", "failureContext": failure_ctx},
                )
                gen2 = await client.post(
                    "/api/v1/rules/generate",
                    headers=h,
                    json={
                        "projectId": pid,
                        "stage": "search",
                        "failureContext": failure_ctx,
                        "userConfirmedSend": True,
                        "previewToken": prev2.json()["previewToken"],
                    },
                )
                assert gen2.status_code == 200
                g2 = gen2.json()
                assert g2["ok"] is False
                assert g2["candidate"] is None
                assert g2["errorCode"] == "AI_CANDIDATE_SECRET_REJECTED"
                for forbidden in (prompt_secret, auth_secret):
                    assert forbidden not in gen2.text

                # Async job path
                prev3 = await client.post(
                    "/api/v1/rules/generate/preview-payload",
                    headers=h,
                    json={"projectId": pid, "stage": "search", "failureContext": failure_ctx},
                )
                job_start = await client.post(
                    "/api/v1/rules/generate/jobs",
                    headers=h,
                    json={
                        "projectId": pid,
                        "stage": "search",
                        "failureContext": failure_ctx,
                        "userConfirmedSend": True,
                        "previewToken": prev3.json()["previewToken"],
                        "idempotencyKey": f"idem-{uuid.uuid4().hex[:8]}",
                    },
                )
                assert job_start.status_code == 202, job_start.text
                job_id = job_start.json()["jobId"]

                async with client.stream("GET", f"/api/v1/jobs/{job_id}/events", headers=h) as sse_resp:
                    assert sse_resp.status_code == 200
                    ev_text = (await sse_resp.aread()).decode("utf-8")

                jr = await client.get(f"/api/v1/jobs/{job_id}", headers=h)
                assert jr.status_code == 200
                terminal_job = jr.json()
                assert terminal_job["status"] == "FAILED"
                assert terminal_job["errorCode"] == "AI_CANDIDATE_SECRET_REJECTED"
                for forbidden in (prompt_secret, auth_secret):
                    assert forbidden not in json.dumps(terminal_job, ensure_ascii=False)
                    assert forbidden not in ev_text

                cand_count_after = len((await client.get(f"/api/v1/projects/{pid}/candidates", headers=h)).json())
                assert cand_count_after == cand_count_before

                # Subcase C: zero plaintext secret in logs & AI/job SQLite tables
                logs_text = log_buf.getvalue()
                for forbidden in (prompt_secret, auth_secret):
                    assert forbidden not in logs_text

                with app.state.workbench_service._session_factory() as db:
                    for model_cls in (AiProvider, ModelCall, RuleCandidate, Job, JobEvent):
                        rows = db.query(model_cls).all()
                        for row in rows:
                            row_text = json.dumps(
                                {c.name: str(getattr(row, c.name)) for c in row.__table__.columns},
                                ensure_ascii=False,
                            )
                            assert auth_secret not in row_text, f"auth_secret leaked in {model_cls.__tablename__}"
                            assert prompt_secret not in row_text, f"prompt_secret leaked in {model_cls.__tablename__}"
                    # While PageSnapshot retains user-captured raw URL
                    snaps = db.query(PageSnapshot).all()
                    assert any(prompt_secret in s.page_url for s in snaps)
    finally:
        root_engine_logger.removeHandler(log_handler)
        root_engine_logger.setLevel(orig_level)
        WindowsCredentialManagerStore.delete_namespace(ns)


@pytest.mark.asyncio
async def test_r4_b3_07_provider_and_credential_sqlite_commit_failure_consistency(
    tmp_path: Path,
) -> None:
    assert sys.platform == "win32"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    ns = f"BookSourceStudioTest:{uuid.uuid4().hex[:12]}"

    old_key = f"sk-commit-old-{uuid.uuid4().hex[:8]}"
    new_key = f"sk-commit-new-{uuid.uuid4().hex[:8]}"
    rot_key = f"sk-commit-rot-{uuid.uuid4().hex[:8]}"

    old_mock = MockProviderState(expected_api_key=old_key, valid_spec_payload=valid_spec)
    new_mock = MockProviderState(expected_api_key=new_key, valid_spec_payload=valid_spec)
    old_port = find_free_port()
    new_port = find_free_port()

    eng_port = find_free_port()
    app = create_app(
        EngineConfig(
            host="127.0.0.1",
            port=eng_port,
            data_dir=tmp_path / "commit-fail-engine",
            credential_backend="windows_credential_manager",
            credential_namespace=ns,
        )
    )
    injector = _CommitFailureInjector(app.state.workbench_service._session_factory)
    app.state.workbench_service._session_factory = injector

    try:
        with (
            run_uvicorn_server(create_mock_provider_app(old_mock), host="127.0.0.1", port=old_port),
            run_uvicorn_server(create_mock_provider_app(new_mock), host="127.0.0.1", port=new_port),
            run_uvicorn_server(app, host="127.0.0.1", port=eng_port),
        ):
            base = f"http://127.0.0.1:{eng_port}"
            old_url = f"http://127.0.0.1:{old_port}"
            new_url = f"http://127.0.0.1:{new_port}"
            async with httpx.AsyncClient(base_url=base, timeout=20.0) as client:
                sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
                h = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

                # Subcase A: new provider creation SQLite commit fails -> no orphaned OS credential
                injector.fail_next_commit = True
                fail_new = await client.post(
                    "/api/v1/ai/providers",
                    headers=h,
                    json={
                        "providerId": "p-new",
                        "name": "New Commit Fail",
                        "endpoint": new_url,
                        "defaultModel": "mock-novel-v1",
                        "apiKey": new_key,
                    },
                )
                assert fail_new.status_code == 500
                assert new_key not in fail_new.text
                assert (await client.get("/api/v1/ai/providers", headers=h)).json() == []
                assert f"{ns}:cred:p-new" not in WindowsCredentialManagerStore.list_targets(ns)

                # Recreate p-new without apiKey -> must NOT inherit orphaned credential
                probe_new = await client.post(
                    "/api/v1/ai/providers",
                    headers=h,
                    json={
                        "providerId": "p-new",
                        "name": "Retry Without Key",
                        "endpoint": new_url,
                        "defaultModel": "mock-novel-v1",
                    },
                )
                assert probe_new.status_code == 200
                assert probe_new.json()["hasCredential"] is False
                retry_new = await client.post(
                    "/api/v1/ai/providers",
                    headers=h,
                    json={
                        "providerId": "p-new",
                        "name": "Retry With Key",
                        "endpoint": new_url,
                        "defaultModel": "mock-novel-v1",
                        "apiKey": new_key,
                    },
                )
                assert retry_new.status_code == 200
                assert (await client.post("/api/v1/ai/providers/p-new/validate", headers=h)).json()["ok"] is True

                # Subcase B: existing provider update (endpoint + apiKey) SQLite commit fails -> old endpoint + old key preserved
                assert (
                    await client.post(
                        "/api/v1/ai/providers",
                        headers=h,
                        json={
                            "providerId": "p-upd",
                            "name": "Update Target",
                            "endpoint": old_url,
                            "defaultModel": "mock-novel-v1",
                            "apiKey": old_key,
                        },
                    )
                ).status_code == 200
                assert (await client.post("/api/v1/ai/providers/p-upd/validate", headers=h)).json()["ok"] is True
                new_reqs_before = new_mock.total_requests

                injector.fail_next_commit = True
                fail_upd = await client.post(
                    "/api/v1/ai/providers",
                    headers=h,
                    json={
                        "providerId": "p-upd",
                        "name": "Updated Endpoint",
                        "endpoint": new_url,
                        "defaultModel": "mock-novel-v1",
                        "apiKey": new_key,
                    },
                )
                assert fail_upd.status_code == 500
                for s in (old_key, new_key):
                    assert s not in fail_upd.text

                listed = {p["providerId"]: p for p in (await client.get("/api/v1/ai/providers", headers=h)).json()}
                assert listed["p-upd"]["endpoint"] == old_url

                # Subsequent real validation proves old endpoint receives OLD key, NEVER new_key
                val_after_fail = await client.post("/api/v1/ai/providers/p-upd/validate", headers=h)
                assert val_after_fail.status_code == 200 and val_after_fail.json()["ok"] is True
                assert old_mock.received_auth_headers[-1] == f"Bearer {old_key}"
                assert f"Bearer {new_key}" not in old_mock.received_auth_headers
                assert new_mock.total_requests == new_reqs_before

                # Clean retry succeeds against new_mock
                ok_upd = await client.post(
                    "/api/v1/ai/providers",
                    headers=h,
                    json={
                        "providerId": "p-upd",
                        "name": "Updated Endpoint",
                        "endpoint": new_url,
                        "defaultModel": "mock-novel-v1",
                        "apiKey": new_key,
                    },
                )
                assert ok_upd.status_code == 200
                assert (await client.post("/api/v1/ai/providers/p-upd/validate", headers=h)).json()["ok"] is True
                assert new_mock.received_auth_headers[-1] == f"Bearer {new_key}"

                # Subcase C: credential rotation SQLite commit fails -> old key restored, old endpoint never receives rot_key
                assert (
                    await client.post(
                        "/api/v1/ai/providers",
                        headers=h,
                        json={
                            "providerId": "p-rot",
                            "name": "Rotate Target",
                            "endpoint": old_url,
                            "defaultModel": "mock-novel-v1",
                            "apiKey": old_key,
                        },
                    )
                ).status_code == 200
                injector.fail_next_commit = True
                fail_rot = await client.put(
                    "/api/v1/ai/providers/p-rot/credential",
                    headers=h,
                    json={"apiKey": rot_key},
                )
                assert fail_rot.status_code == 500
                assert rot_key not in fail_rot.text

                val_rot_fail = await client.post("/api/v1/ai/providers/p-rot/validate", headers=h)
                assert val_rot_fail.status_code == 200 and val_rot_fail.json()["ok"] is True
                assert old_mock.received_auth_headers[-1] == f"Bearer {old_key}"
                assert f"Bearer {rot_key}" not in old_mock.received_auth_headers

                # Retry rotation after commit recovery succeeds with rotated key
                old_mock.expected_api_key = rot_key
                ok_rot = await client.put(
                    "/api/v1/ai/providers/p-rot/credential",
                    headers=h,
                    json={"apiKey": rot_key},
                )
                assert ok_rot.status_code == 200
                assert (await client.post("/api/v1/ai/providers/p-rot/validate", headers=h)).json()["ok"] is True
                assert old_mock.received_auth_headers[-1] == f"Bearer {rot_key}"
    finally:
        WindowsCredentialManagerStore.delete_namespace(ns)


@pytest.mark.asyncio
async def test_r4_b3_08_durable_delete_failure_quarantine_across_restart_mode_and_workbench_save(
    tmp_path: Path,
) -> None:
    assert sys.platform == "win32"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    ns = f"BookSourceStudioTest:{uuid.uuid4().hex[:12]}"
    data_dir = tmp_path / "durable-quarantine-engine"

    old_secret = f"sk-q-old-{uuid.uuid4().hex[:8]}"
    new_secret = f"sk-q-new-{uuid.uuid4().hex[:8]}"
    old_mock = MockProviderState(expected_api_key=old_secret, valid_spec_payload=valid_spec)
    new_mock = MockProviderState(expected_api_key=new_secret, valid_spec_payload=valid_spec)
    old_port = find_free_port()
    new_port = find_free_port()
    old_url = f"http://127.0.0.1:{old_port}"
    new_url = f"http://127.0.0.1:{new_port}"

    proc1 = proc2 = None
    try:
        with (
            run_uvicorn_server(create_mock_provider_app(old_mock), host="127.0.0.1", port=old_port),
            run_uvicorn_server(create_mock_provider_app(new_mock), host="127.0.0.1", port=new_port),
        ):
            # Engine #1: inject OS delete failure so all 3 deletions return 503
            app1_port = find_free_port()
            app1 = create_app(
                EngineConfig(
                    host="127.0.0.1",
                    port=app1_port,
                    data_dir=data_dir,
                    credential_backend="windows_credential_manager",
                    credential_namespace=ns,
                )
            )
            faulty_os = _FaultyOsStoreWrapper(WindowsCredentialManagerStore(namespace=ns))
            state_kwargs = (
                {"state_path": data_dir / "db" / "credential_state.json"}
                if "state_path" in inspect.signature(ManagedCredentialStore).parameters
                else {}
            )
            store1 = ManagedCredentialStore(
                backend_preference="windows_credential_manager",
                namespace=ns,
                os_store=faulty_os,
                **state_kwargs,
            )
            router1 = ProviderRouter(store1)
            app1.state.credential_store = store1
            app1.state.ai_provider = router1
            app1.state.workbench_service._credential_store = store1
            app1.state.workbench_service._ai_provider = router1

            with run_uvicorn_server(app1, host="127.0.0.1", port=app1_port):
                base1 = f"http://127.0.0.1:{app1_port}"
                async with httpx.AsyncClient(base_url=base1, timeout=20.0) as c1:
                    sess1 = await c1.post("/api/v1/system/local-session", headers={"Origin": base1})
                    h1 = {"Origin": base1, "Authorization": f"Bearer {sess1.json()['token']}"}

                    for pid_name in ("p-cred-del", "p-prov-del", "p-reenter"):
                        assert (
                            await c1.post(
                                "/api/v1/ai/providers",
                                headers=h1,
                                json={
                                    "providerId": pid_name,
                                    "name": pid_name,
                                    "endpoint": old_url,
                                    "defaultModel": "mock-novel-v1",
                                    "apiKey": old_secret,
                                },
                            )
                        ).status_code == 200
                        assert (await c1.post(f"/api/v1/ai/providers/{pid_name}/validate", headers=h1)).json()["ok"] is True

                    assert (
                        await c1.put(
                            "/api/v1/ai/bindings/rule_candidate",
                            headers=h1,
                            json={"providerId": "p-cred-del", "model": "mock-novel-v1"},
                        )
                    ).status_code == 200

                    proj = await c1.post(
                        "/api/v1/projects",
                        headers=h1,
                        json={"name": "Quarantine Proj", "baseUrl": "https://fixture.example.test"},
                    )
                    pid = proj.json()["project"]["projectId"]
                    wid = proj.json()["project"]["websiteId"]
                    rev = proj.json()["project"]["revision"]
                    for st_name, page_url, html in _load_novel_samples():
                        cap = await c1.post(
                            f"/api/v1/websites/{wid}/capture",
                            headers=h1,
                            json={"stage": st_name, "mode": "manual", "pageUrl": page_url, "html": html, "expectedRevision": rev},
                        )
                        rev = cap.json()["projectRevision"]

                    faulty_os.fail_delete = True
                    assert (await c1.delete("/api/v1/ai/providers/p-cred-del/credential", headers=h1)).status_code == 503
                    assert (await c1.delete("/api/v1/ai/providers/p-reenter/credential", headers=h1)).status_code == 503
                    assert (await c1.delete("/api/v1/ai/providers/p-prov-del", headers=h1)).status_code == 503

            old_calls_before = old_mock.total_requests
            new_calls_before = new_mock.total_requests

            # Restart #1 (real subprocess with healthy Windows Credential Manager still holding old_secret!)
            p2_port = find_free_port()
            proc1 = _spawn_local_engine_subprocess(port=p2_port, data_dir=data_dir, credential_namespace=ns)
            base2 = f"http://127.0.0.1:{p2_port}"
            async with httpx.AsyncClient(base_url=base2, timeout=20.0) as c2:
                sess2 = await c2.post("/api/v1/system/local-session", headers={"Origin": base2})
                h2 = {"Origin": base2, "Authorization": f"Bearer {sess2.json()['token']}"}

                listed2 = {p["providerId"]: p for p in (await c2.get("/api/v1/ai/providers", headers=h2)).json()}
                for pid_name in ("p-cred-del", "p-prov-del", "p-reenter"):
                    assert listed2[pid_name]["hasCredential"] is False

                # Switch storage modes back and forth
                assert (await c2.put("/api/v1/ai/credential-store/mode", headers=h2, json={"mode": "session_memory"})).status_code == 200
                assert (
                    await c2.put("/api/v1/ai/credential-store/mode", headers=h2, json={"mode": "windows_credential_manager"})
                ).status_code == 200

                # Exact Workbench save request (enabled: true, new endpoint, omitted apiKey) MUST NOT reactivate old key
                for pid_name in ("p-cred-del", "p-prov-del", "p-reenter"):
                    upd = await c2.post(
                        "/api/v1/ai/providers",
                        headers=h2,
                        json={
                            "providerId": pid_name,
                            "name": f"{pid_name} edited",
                            "kind": "openai_compatible",
                            "endpoint": new_url,
                            "defaultModel": "mock-novel-v1",
                            "timeoutSeconds": 10.0,
                            "enabled": True,
                        },
                    )
                    assert upd.status_code == 200, upd.text
                    assert upd.json()["hasCredential"] is False
                    assert upd.json()["endpoint"] == new_url

                    val = await c2.post(f"/api/v1/ai/providers/{pid_name}/validate", headers=h2)
                    assert val.status_code == 200 and val.json()["ok"] is False
                    assert val.json()["errorCode"] == "AI_CREDENTIAL_PENDING_CLEANUP"

                prev2 = await c2.post(
                    "/api/v1/rules/generate/preview-payload",
                    headers=h2,
                    json={"projectId": pid, "stage": "search"},
                )
                assert prev2.status_code == 200
                assert prev2.json()["configured"] is False
                assert prev2.json()["configIssueCode"] == "AI_CREDENTIAL_PENDING_CLEANUP"

                gen2 = await c2.post(
                    "/api/v1/rules/generate",
                    headers=h2,
                    json={"projectId": pid, "stage": "search", "userConfirmedSend": True, "previewToken": "bogus"},
                )
                assert gen2.status_code == 422
                assert gen2.json()["error"]["code"] == "AI_CREDENTIAL_PENDING_CLEANUP"

            _stop_subprocess(proc1)
            proc1 = None

            # Restart #2 -> still quarantined; ZERO requests to BOTH mock servers throughout!
            p3_port = find_free_port()
            proc2 = _spawn_local_engine_subprocess(port=p3_port, data_dir=data_dir, credential_namespace=ns)
            base3 = f"http://127.0.0.1:{p3_port}"
            async with httpx.AsyncClient(base_url=base3, timeout=20.0) as c3:
                sess3 = await c3.post("/api/v1/system/local-session", headers={"Origin": base3})
                h3 = {"Origin": base3, "Authorization": f"Bearer {sess3.json()['token']}"}

                listed3 = {p["providerId"]: p for p in (await c3.get("/api/v1/ai/providers", headers=h3)).json()}
                for pid_name in ("p-cred-del", "p-prov-del", "p-reenter"):
                    assert listed3[pid_name]["hasCredential"] is False
                    val3 = await c3.post(f"/api/v1/ai/providers/{pid_name}/validate", headers=h3)
                    assert val3.json()["ok"] is False
                    assert val3.json()["errorCode"] == "AI_CREDENTIAL_PENDING_CLEANUP"

                assert old_mock.total_requests == old_calls_before
                assert new_mock.total_requests == new_calls_before

                # Recovery 1: retry provider delete & retry credential delete
                assert (await c3.delete("/api/v1/ai/providers/p-prov-del", headers=h3)).status_code == 204
                assert f"{ns}:cred:p-prov-del" not in WindowsCredentialManagerStore.list_targets(ns)

                del_cred_ok = await c3.delete("/api/v1/ai/providers/p-cred-del/credential", headers=h3)
                assert del_cred_ok.status_code == 200 and del_cred_ok.json()["hasCredential"] is False
                assert f"{ns}:cred:p-cred-del" not in WindowsCredentialManagerStore.list_targets(ns)

                # Recovery 2: explicitly enter new key for p-reenter -> becomes usable against new_mock
                reenter = await c3.put(
                    "/api/v1/ai/providers/p-reenter/credential",
                    headers=h3,
                    json={"apiKey": new_secret},
                )
                assert reenter.status_code == 200 and reenter.json()["hasCredential"] is True
                val_new = await c3.post("/api/v1/ai/providers/p-reenter/validate", headers=h3)
                assert val_new.status_code == 200 and val_new.json()["ok"] is True
                assert old_mock.total_requests == old_calls_before
    finally:
        if proc1 is not None:
            _stop_subprocess(proc1)
        if proc2 is not None:
            _stop_subprocess(proc2)
        WindowsCredentialManagerStore.delete_namespace(ns)


@pytest.mark.asyncio
async def test_r4_b3_09_double_failure_commit_and_credential_recovery_consistency(
    tmp_path: Path,
) -> None:
    assert sys.platform == "win32"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    ns = f"BookSourceStudioTest:{uuid.uuid4().hex[:12]}"
    data_dir = tmp_path / "double-fail-engine"

    old_key = f"sk-dbl-old-{uuid.uuid4().hex[:8]}"
    new_key = f"sk-dbl-new-{uuid.uuid4().hex[:8]}"
    rot_key = f"sk-dbl-rot-{uuid.uuid4().hex[:8]}"

    old_mock = MockProviderState(expected_api_key=old_key, valid_spec_payload=valid_spec)
    new_mock = MockProviderState(expected_api_key=new_key, valid_spec_payload=valid_spec)
    old_port = find_free_port()
    new_port = find_free_port()
    old_url = f"http://127.0.0.1:{old_port}"
    new_url = f"http://127.0.0.1:{new_port}"

    proc_restart = None
    try:
        with (
            run_uvicorn_server(create_mock_provider_app(old_mock), host="127.0.0.1", port=old_port),
            run_uvicorn_server(create_mock_provider_app(new_mock), host="127.0.0.1", port=new_port),
        ):
            app_port = find_free_port()
            app = create_app(
                EngineConfig(
                    host="127.0.0.1",
                    port=app_port,
                    data_dir=data_dir,
                    credential_backend="windows_credential_manager",
                    credential_namespace=ns,
                )
            )
            faulty_os = _FaultyOsStoreWrapper(WindowsCredentialManagerStore(namespace=ns))
            state_kwargs = (
                {"state_path": data_dir / "db" / "credential_state.json"}
                if "state_path" in inspect.signature(ManagedCredentialStore).parameters
                else {}
            )
            store = ManagedCredentialStore(
                backend_preference="windows_credential_manager",
                namespace=ns,
                os_store=faulty_os,
                **state_kwargs,
            )
            router = ProviderRouter(store)
            app.state.credential_store = store
            app.state.ai_provider = router
            app.state.workbench_service._credential_store = store
            app.state.workbench_service._ai_provider = router
            injector = _CommitFailureInjector(app.state.workbench_service._session_factory)
            app.state.workbench_service._session_factory = injector

            with run_uvicorn_server(app, host="127.0.0.1", port=app_port):
                base = f"http://127.0.0.1:{app_port}"
                async with httpx.AsyncClient(base_url=base, timeout=20.0) as c:
                    sess = await c.post("/api/v1/system/local-session", headers={"Origin": base})
                    h = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

                    proj = await c.post(
                        "/api/v1/projects",
                        headers=h,
                        json={"name": "Double Fail Proj", "baseUrl": "https://fixture.example.test"},
                    )
                    pid = proj.json()["project"]["projectId"]
                    wid = proj.json()["project"]["websiteId"]
                    rev = proj.json()["project"]["revision"]
                    for st_name, page_url, html in _load_novel_samples():
                        cap = await c.post(
                            f"/api/v1/websites/{wid}/capture",
                            headers=h,
                            json={"stage": st_name, "mode": "manual", "pageUrl": page_url, "html": html, "expectedRevision": rev},
                        )
                        rev = cap.json()["projectRevision"]

                    # Subcase A: create double failure (commit fails AND delete cleanup fails)
                    def _arm_del_fail() -> None:
                        faulty_os.fail_delete = True

                    injector.fail_next_commit = True
                    injector.on_commit_fail = _arm_del_fail
                    r_create = await c.post(
                        "/api/v1/ai/providers",
                        headers=h,
                        json={
                            "providerId": "p-new",
                            "name": "New Double Fail",
                            "endpoint": new_url,
                            "defaultModel": "mock-novel-v1",
                            "apiKey": new_key,
                        },
                    )
                    assert r_create.status_code == 500
                    assert r_create.json()["error"]["code"] == "PROVIDER_CREDENTIAL_INCONSISTENT"
                    assert new_key not in r_create.text
                    assert "已回滚" not in r_create.text and "已恢复" not in r_create.text
                    faulty_os.fail_delete = False

                    # Subcase B: update double failure (commit fails AND restore put fails)
                    assert (
                        await c.post(
                            "/api/v1/ai/providers",
                            headers=h,
                            json={
                                "providerId": "p-upd",
                                "name": "Existing Provider",
                                "endpoint": old_url,
                                "defaultModel": "mock-novel-v1",
                                "apiKey": old_key,
                            },
                        )
                    ).status_code == 200
                    assert (await c.post("/api/v1/ai/providers/p-upd/validate", headers=h)).json()["ok"] is True
                    assert (
                        await c.put(
                            "/api/v1/ai/bindings/rule_candidate",
                            headers=h,
                            json={"providerId": "p-upd", "model": "mock-novel-v1"},
                        )
                    ).status_code == 200

                    def _arm_put_fail() -> None:
                        faulty_os.fail_put = True

                    injector.fail_next_commit = True
                    injector.on_commit_fail = _arm_put_fail
                    r_upd = await c.post(
                        "/api/v1/ai/providers",
                        headers=h,
                        json={
                            "providerId": "p-upd",
                            "name": "Existing Provider Updated",
                            "endpoint": new_url,
                            "defaultModel": "mock-novel-v1",
                            "apiKey": new_key,
                            "enabled": True,
                        },
                    )
                    assert r_upd.status_code == 500
                    assert r_upd.json()["error"]["code"] == "PROVIDER_CREDENTIAL_INCONSISTENT"
                    assert old_key not in r_upd.text and new_key not in r_upd.text
                    assert "已回滚" not in r_upd.text and "已恢复" not in r_upd.text
                    faulty_os.fail_put = False

                    listed_b = {p["providerId"]: p for p in (await c.get("/api/v1/ai/providers", headers=h)).json()}
                    assert listed_b["p-upd"]["endpoint"] == old_url
                    assert listed_b["p-upd"]["hasCredential"] is False

                    val_b = await c.post("/api/v1/ai/providers/p-upd/validate", headers=h)
                    assert val_b.status_code == 200 and val_b.json()["ok"] is False
                    assert val_b.json()["errorCode"] == "AI_CREDENTIAL_INCONSISTENT"

                    prev_b = await c.post(
                        "/api/v1/rules/generate/preview-payload",
                        headers=h,
                        json={"projectId": pid, "stage": "search"},
                    )
                    assert prev_b.json()["configured"] is False
                    assert prev_b.json()["configIssueCode"] == "AI_CREDENTIAL_INCONSISTENT"

                    gen_b = await c.post(
                        "/api/v1/rules/generate",
                        headers=h,
                        json={"projectId": pid, "stage": "search", "userConfirmedSend": True, "previewToken": "bogus"},
                    )
                    assert gen_b.status_code == 422
                    assert gen_b.json()["error"]["code"] == "AI_CREDENTIAL_INCONSISTENT"

                    # Subcase C: rotate double failure (commit fails AND restore put fails)
                    assert (
                        await c.post(
                            "/api/v1/ai/providers",
                            headers=h,
                            json={
                                "providerId": "p-rot",
                                "name": "Rotate Double Fail",
                                "endpoint": old_url,
                                "defaultModel": "mock-novel-v1",
                                "apiKey": old_key,
                            },
                        )
                    ).status_code == 200
                    assert (await c.post("/api/v1/ai/providers/p-rot/validate", headers=h)).json()["ok"] is True

                    injector.fail_next_commit = True
                    injector.on_commit_fail = _arm_put_fail
                    r_rot = await c.put(
                        "/api/v1/ai/providers/p-rot/credential",
                        headers=h,
                        json={"apiKey": rot_key},
                    )
                    assert r_rot.status_code == 500
                    assert r_rot.json()["error"]["code"] == "PROVIDER_CREDENTIAL_INCONSISTENT"
                    assert rot_key not in r_rot.text
                    assert "已回滚" not in r_rot.text and "已恢复" not in r_rot.text
                    faulty_os.fail_put = False

                    val_c = await c.post("/api/v1/ai/providers/p-rot/validate", headers=h)
                    assert val_c.status_code == 200 and val_c.json()["ok"] is False
                    assert val_c.json()["errorCode"] == "AI_CREDENTIAL_INCONSISTENT"
                    assert f"Bearer {new_key}" not in old_mock.received_auth_headers
                    assert f"Bearer {rot_key}" not in old_mock.received_auth_headers
                    assert new_mock.total_requests == 0

            # Restart fresh engine subprocess -> quarantine persists, 0 requests using inconsistent keys, safe retry works!
            p_rst_port = find_free_port()
            proc_restart = _spawn_local_engine_subprocess(port=p_rst_port, data_dir=data_dir, credential_namespace=ns)
            base_r = f"http://127.0.0.1:{p_rst_port}"
            async with httpx.AsyncClient(base_url=base_r, timeout=20.0) as cr:
                sess_r = await cr.post("/api/v1/system/local-session", headers={"Origin": base_r})
                hr = {"Origin": base_r, "Authorization": f"Bearer {sess_r.json()['token']}"}

                # Recreating p-new without apiKey must remain blocked as inconsistent
                re_new_nokey = await cr.post(
                    "/api/v1/ai/providers",
                    headers=hr,
                    json={
                        "providerId": "p-new",
                        "name": "Recreate No Key",
                        "endpoint": old_url,
                        "defaultModel": "mock-novel-v1",
                    },
                )
                assert re_new_nokey.status_code == 200
                assert re_new_nokey.json()["hasCredential"] is False
                assert (await cr.post("/api/v1/ai/providers/p-new/validate", headers=hr)).json()["errorCode"] == "AI_CREDENTIAL_INCONSISTENT"

                for pid_chk in ("p-upd", "p-rot"):
                    vc = await cr.post(f"/api/v1/ai/providers/{pid_chk}/validate", headers=hr)
                    assert vc.json()["ok"] is False
                    assert vc.json()["errorCode"] == "AI_CREDENTIAL_INCONSISTENT"

                assert (await cr.post("/api/v1/rules/generate", headers=hr, json={"projectId": pid, "stage": "search", "userConfirmedSend": True, "previewToken": "bogus"})).status_code == 422
                assert f"Bearer {new_key}" not in old_mock.received_auth_headers
                assert f"Bearer {rot_key}" not in old_mock.received_auth_headers

                # Safe retries with explicit new keys succeed cleanly
                assert (
                    await cr.post(
                        "/api/v1/ai/providers",
                        headers=hr,
                        json={
                            "providerId": "p-new",
                            "name": "Retry p-new",
                            "endpoint": new_url,
                            "defaultModel": "mock-novel-v1",
                            "apiKey": new_key,
                        },
                    )
                ).status_code == 200
                assert (await cr.post("/api/v1/ai/providers/p-new/validate", headers=hr)).json()["ok"] is True

                assert (
                    await cr.post(
                        "/api/v1/ai/providers",
                        headers=hr,
                        json={
                            "providerId": "p-upd",
                            "name": "Retry p-upd",
                            "endpoint": new_url,
                            "defaultModel": "mock-novel-v1",
                            "apiKey": new_key,
                        },
                    )
                ).status_code == 200
                assert (await cr.post("/api/v1/ai/providers/p-upd/validate", headers=hr)).json()["ok"] is True

                old_mock.expected_api_key = rot_key
                assert (
                    await cr.put("/api/v1/ai/providers/p-rot/credential", headers=hr, json={"apiKey": rot_key})
                ).status_code == 200
                assert (await cr.post("/api/v1/ai/providers/p-rot/validate", headers=hr)).json()["ok"] is True

                assert f"Bearer {new_key}" not in old_mock.received_auth_headers
    finally:
        if proc_restart is not None:
            _stop_subprocess(proc_restart)
        WindowsCredentialManagerStore.delete_namespace(ns)


@pytest.mark.asyncio
async def test_r4_b3_10_session_memory_engine_redacts_readable_persisted_os_secrets(
    tmp_path: Path,
) -> None:
    assert sys.platform == "win32"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    ns = f"BookSourceStudioTest:{uuid.uuid4().hex[:12]}"
    data_dir = tmp_path / "mem-redacts-os-engine"

    os_secret = f"synth-os-vault-{uuid.uuid4().hex[:10]}"
    mem_auth_secret = f"sk-mem-auth-{uuid.uuid4().hex[:10]}"

    mock_state = MockProviderState(expected_api_key=mem_auth_secret, valid_spec_payload=valid_spec)
    mock_port = find_free_port()
    proc1 = None

    log_buf = io.StringIO()
    log_handler = logging.StreamHandler(log_buf)
    root_engine_logger = logging.getLogger("local_engine")
    orig_level = root_engine_logger.level
    root_engine_logger.setLevel(logging.DEBUG)
    root_engine_logger.addHandler(log_handler)

    try:
        with run_uvicorn_server(create_mock_provider_app(mock_state), host="127.0.0.1", port=mock_port):
            mock_url = f"http://127.0.0.1:{mock_port}"

            # Phase 1: persist os_secret in Windows Credential Manager via Engine #1 and stop Engine #1
            p1_port = find_free_port()
            proc1 = _spawn_local_engine_subprocess(
                port=p1_port,
                data_dir=data_dir,
                credential_namespace=ns,
                credential_backend="windows_credential_manager",
            )
            base1 = f"http://127.0.0.1:{p1_port}"
            async with httpx.AsyncClient(base_url=base1, timeout=20.0) as c1:
                s1 = await c1.post("/api/v1/system/local-session", headers={"Origin": base1})
                h1 = {"Origin": base1, "Authorization": f"Bearer {s1.json()['token']}"}
                assert (
                    await c1.post(
                        "/api/v1/ai/providers",
                        headers=h1,
                        json={
                            "providerId": "provider-os",
                            "name": "OS Stored Provider",
                            "endpoint": mock_url,
                            "defaultModel": "mock-novel-v1",
                            "apiKey": os_secret,
                        },
                    )
                ).status_code == 200
            _stop_subprocess(proc1)
            proc1 = None
            assert f"{ns}:cred:provider-os" in WindowsCredentialManagerStore.list_targets(ns)

            # Phase 2: start a fresh Engine #2 directly in session_memory mode
            app2_port = find_free_port()
            app2 = create_app(
                EngineConfig(
                    host="127.0.0.1",
                    port=app2_port,
                    data_dir=data_dir,
                    credential_backend="session_memory",
                    credential_namespace=ns,
                )
            )
            with run_uvicorn_server(app2, host="127.0.0.1", port=app2_port):
                base2 = f"http://127.0.0.1:{app2_port}"
                async with httpx.AsyncClient(base_url=base2, timeout=20.0) as c2:
                    s2 = await c2.post("/api/v1/system/local-session", headers={"Origin": base2})
                    h2 = {"Origin": base2, "Authorization": f"Bearer {s2.json()['token']}"}

                    # Auth still strictly follows session_memory mode (provider-os hasCredential=False)
                    providers2 = {p["providerId"]: p for p in (await c2.get("/api/v1/ai/providers", headers=h2)).json()}
                    assert providers2["provider-os"]["hasCredential"] is False
                    assert providers2["provider-os"]["credentialMode"] == "session_memory"

                    # Save active provider-mem in session_memory with mem_auth_secret
                    assert (
                        await c2.post(
                            "/api/v1/ai/providers",
                            headers=h2,
                            json={
                                "providerId": "provider-mem",
                                "name": "Session Memory Auth Provider",
                                "endpoint": mock_url,
                                "defaultModel": "mock-novel-v1",
                                "apiKey": mem_auth_secret,
                            },
                        )
                    ).status_code == 200
                    assert (
                        await c2.put(
                            "/api/v1/ai/bindings/rule_candidate",
                            headers=h2,
                            json={"providerId": "provider-mem", "model": "mock-novel-v1"},
                        )
                    ).status_code == 200

                    dirty_draft = json.loads(json.dumps(valid_spec))
                    dirty_draft["name"] = f"Draft-{os_secret}"
                    dirty_draft["search"]["urlTemplate"] = f"https://fixture.example.test/search?q={{keyword}}&os={os_secret}"

                    proj = await c2.post(
                        "/api/v1/projects",
                        headers=h2,
                        json={"name": "Mem Redact OS Proj", "baseUrl": "https://fixture.example.test", "initialSpec": dirty_draft},
                    )
                    pid = proj.json()["project"]["projectId"]
                    wid = proj.json()["project"]["websiteId"]
                    rev = proj.json()["project"]["revision"]

                    raw_html = f"<!-- persistent os secret {os_secret} -->\n" + (
                        FIXTURES_DIR / "novel_site" / "search.html"
                    ).read_text(encoding="utf-8")
                    raw_url = f"https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7&key={os_secret}"
                    cap = await c2.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=h2,
                        json={"stage": "search", "mode": "manual", "pageUrl": raw_url, "html": raw_html, "expectedRevision": rev},
                    )
                    assert cap.status_code in (200, 201)
                    snap_id = cap.json()["snapshot"]["snapshotId"]

                    failure_ctx = f"Previous failure had os_secret={os_secret}"
                    mock_state.custom_generate_payload = {
                        "candidateSpec": valid_spec,
                        "rationale": f"Found {os_secret} in snippet and {mem_auth_secret}",
                        "uncertainties": [f"Double-check {os_secret}"],
                    }

                    prev = await c2.post(
                        "/api/v1/rules/generate/preview-payload",
                        headers=h2,
                        json={"projectId": pid, "stage": "search", "failureContext": failure_ctx},
                    )
                    assert prev.status_code == 200
                    pv = prev.json()
                    assert pv["configured"] is True
                    for forbidden in (os_secret, mem_auth_secret):
                        assert forbidden not in prev.text
                    assert "***REDACTED***" in pv["pageUrl"]
                    assert "***REDACTED***" in pv["htmlSnippet"]
                    assert "***REDACTED***" in pv["failureContext"]
                    assert "***REDACTED***" in json.dumps(pv["currentSpec"], ensure_ascii=False)

                    gen_ok = await c2.post(
                        "/api/v1/rules/generate",
                        headers=h2,
                        json={
                            "projectId": pid,
                            "stage": "search",
                            "failureContext": failure_ctx,
                            "userConfirmedSend": True,
                            "previewToken": pv["previewToken"],
                        },
                    )
                    assert gen_ok.status_code == 200 and gen_ok.json()["ok"] is True
                    for forbidden in (os_secret, mem_auth_secret):
                        assert forbidden not in gen_ok.text
                    assert mock_state.received_auth_headers[-1] == f"Bearer {mem_auth_secret}"
                    sent_body = json.dumps(mock_state.last_requests[-1]["payload"], ensure_ascii=False)
                    assert os_secret not in sent_body and mem_auth_secret not in sent_body
                    assert mock_state.last_requests[-1]["payload"]["htmlSnippet"] == pv["htmlSnippet"]

                    # User-saved raw snapshot remains intact & usable for preview
                    raw_snap_resp = await c2.get(f"/api/v1/snapshots/{snap_id}", headers=h2)
                    assert raw_snap_resp.status_code == 200
                    assert os_secret in raw_snap_resp.json()["html"]
                    assert os_secret in raw_snap_resp.json()["snapshot"]["pageUrl"]
                    rule_prev = await c2.post(
                        f"/api/v1/projects/{pid}/debug/stage",
                        headers=h2,
                        json={"stage": "search", "snapshotId": snap_id},
                    )
                    assert rule_prev.status_code == 200 and rule_prev.json()["ok"] is True

                    # Model echoing os_secret inside structured candidateSpec -> REJECTED in sync, async, AND cold persist!
                    leaked_spec = json.loads(json.dumps(valid_spec))
                    leaked_spec["search"]["urlTemplate"] = f"https://fixture.example.test/search?q={{keyword}}&token={os_secret}"
                    mock_state.custom_generate_payload = {
                        "candidateSpec": leaked_spec,
                        "rationale": f"Embedded {os_secret}",
                        "uncertainties": ["None"],
                    }
                    cands_before = len((await c2.get(f"/api/v1/projects/{pid}/candidates", headers=h2)).json())

                    prev_sync = await c2.post(
                        "/api/v1/rules/generate/preview-payload",
                        headers=h2,
                        json={"projectId": pid, "stage": "search", "failureContext": failure_ctx},
                    )
                    gen_rej = await c2.post(
                        "/api/v1/rules/generate",
                        headers=h2,
                        json={
                            "projectId": pid,
                            "stage": "search",
                            "failureContext": failure_ctx,
                            "userConfirmedSend": True,
                            "previewToken": prev_sync.json()["previewToken"],
                        },
                    )
                    assert gen_rej.status_code == 200 and gen_rej.json()["ok"] is False
                    assert gen_rej.json()["errorCode"] == "AI_CANDIDATE_SECRET_REJECTED"
                    assert gen_rej.json()["candidate"] is None
                    assert os_secret not in gen_rej.text

                    prev_async = await c2.post(
                        "/api/v1/rules/generate/preview-payload",
                        headers=h2,
                        json={"projectId": pid, "stage": "search", "failureContext": failure_ctx},
                    )
                    job_start = await c2.post(
                        "/api/v1/rules/generate/jobs",
                        headers=h2,
                        json={
                            "projectId": pid,
                            "stage": "search",
                            "failureContext": failure_ctx,
                            "userConfirmedSend": True,
                            "previewToken": prev_async.json()["previewToken"],
                            "idempotencyKey": f"idem-{uuid.uuid4().hex[:8]}",
                        },
                    )
                    assert job_start.status_code == 202
                    jid = job_start.json()["jobId"]
                    async with c2.stream("GET", f"/api/v1/jobs/{jid}/events", headers=h2) as sse:
                        ev_text = (await sse.aread()).decode("utf-8")
                    job_done = (await c2.get(f"/api/v1/jobs/{jid}", headers=h2)).json()
                    assert job_done["status"] == "FAILED"
                    assert job_done["errorCode"] == "AI_CANDIDATE_SECRET_REJECTED"
                    assert os_secret not in ev_text and os_secret not in json.dumps(job_done, ensure_ascii=False)

                    # Cold candidate persistence path (fresh app instance with NO prior preview/redaction priming!)
                    app_cold = create_app(
                        EngineConfig(
                            host="127.0.0.1",
                            port=find_free_port(),
                            data_dir=data_dir,
                            credential_backend="session_memory",
                            credential_namespace=ns,
                        )
                    )
                    cold_wb = app_cold.state.workbench_service
                    from local_engine.ai.contracts import GenerateResponse, UsageMetrics as AiUsage

                    proj_detail = (await c2.get(f"/api/v1/projects/{pid}", headers=h2)).json()
                    prepared_stub = type(
                        "PreparedStub",
                        (),
                        {
                            "project_id": pid,
                            "source_id": proj_detail["project"]["sourceId"],
                            "base_revision": rev,
                            "stage": "search",
                            "task": "rule_candidate",
                            "cfg": type("CfgStub", (), {"providerId": "provider-mem", "endpoint": mock_url})(),
                            "model_name": "mock-novel-v1",
                            "page_url": pv["pageUrl"],
                            "snap_id": snap_id,
                            "snap_sha": pv["snapshotSha256"],
                            "snippet": pv["htmlSnippet"],
                            "draft_spec": pv["currentSpec"],
                            "current_digest": pv["previewDigest"],
                        },
                    )()
                    cold_res = cold_wb.persist_ai_generation_result(
                        prepared_stub,
                        GenerateResponse(
                            ok=True,
                            providerId="provider-mem",
                            model="mock-novel-v1",
                            candidateSpec=leaked_spec,
                            rationale=f"Cold persist {os_secret}",
                            uncertainties=[],
                            usage=AiUsage(),
                            schemaValid=True,
                        ),
                    )
                    assert cold_res.ok is False
                    assert cold_res.errorCode == "AI_CANDIDATE_SECRET_REJECTED"
                    assert cold_res.candidate is None

                    cands_after = len((await c2.get(f"/api/v1/projects/{pid}/candidates", headers=h2)).json())
                    assert cands_after == cands_before

                    with app2.state.workbench_service._session_factory() as db:
                        for model_cls in (AiProvider, ModelCall, RuleCandidate, Job, JobEvent):
                            for row in db.query(model_cls).all():
                                row_txt = json.dumps(
                                    {c.name: str(getattr(row, c.name)) for c in row.__table__.columns},
                                    ensure_ascii=False,
                                )
                                assert os_secret not in row_txt
                                assert mem_auth_secret not in row_txt
        assert os_secret not in log_buf.getvalue()
        assert mem_auth_secret not in log_buf.getvalue()
    finally:
        root_engine_logger.removeHandler(log_handler)
        root_engine_logger.setLevel(orig_level)
        if proc1 is not None:
            _stop_subprocess(proc1)
        WindowsCredentialManagerStore.delete_namespace(ns)


class _SimulatedCrash(BaseException):
    """Simulates a process crash/interrupt between credential write and SQLite commit."""


@pytest.mark.asyncio
async def test_r4_b3_11_queued_jobs_and_mode_switch_enforce_endpoint_credential_config_version(
    tmp_path: Path,
) -> None:
    assert sys.platform == "win32"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    ns = f"BookSourceStudioTest:{uuid.uuid4().hex[:12]}"
    data_dir = tmp_path / "config-version-engine"

    key_old = f"sk-ver-old-{uuid.uuid4().hex[:8]}"
    key_new = f"sk-ver-new-{uuid.uuid4().hex[:8]}"
    key_rot = f"sk-ver-rot-{uuid.uuid4().hex[:8]}"

    mock_old = MockProviderState(expected_api_key=key_old, valid_spec_payload=valid_spec)
    mock_new = MockProviderState(expected_api_key=key_new, valid_spec_payload=valid_spec)
    old_port = find_free_port()
    new_port = find_free_port()
    old_url = f"http://127.0.0.1:{old_port}"
    new_url = f"http://127.0.0.1:{new_port}"

    eng_port = find_free_port()
    app = create_app(
        EngineConfig(
            host="127.0.0.1",
            port=eng_port,
            data_dir=data_dir,
            credential_backend="windows_credential_manager",
            credential_namespace=ns,
        )
    )

    try:
        with (
            run_uvicorn_server(create_mock_provider_app(mock_old), host="127.0.0.1", port=old_port),
            run_uvicorn_server(create_mock_provider_app(mock_new), host="127.0.0.1", port=new_port),
            run_uvicorn_server(app, host="127.0.0.1", port=eng_port),
        ):
            base = f"http://127.0.0.1:{eng_port}"
            async with httpx.AsyncClient(base_url=base, timeout=20.0) as c:
                s = await c.post("/api/v1/system/local-session", headers={"Origin": base})
                h = {"Origin": base, "Authorization": f"Bearer {s.json()['token']}"}

                assert (
                    await c.post(
                        "/api/v1/ai/providers",
                        headers=h,
                        json={
                            "providerId": "p-ver",
                            "name": "Versioned Provider",
                            "endpoint": old_url,
                            "defaultModel": "mock-novel-v1",
                            "apiKey": key_old,
                        },
                    )
                ).status_code == 200
                for task_name in ("rule_candidate", "rule_review", "rule_repair"):
                    assert (
                        await c.put(
                            f"/api/v1/ai/bindings/{task_name}",
                            headers=h,
                            json={"providerId": "p-ver", "model": "mock-novel-v1"},
                        )
                    ).status_code == 200

                proj = await c.post(
                    "/api/v1/projects",
                    headers=h,
                    json={
                        "name": "Config Version Proj",
                        "baseUrl": "https://fixture.example.test",
                        "initialSpec": valid_spec,
                    },
                )
                pid = proj.json()["project"]["projectId"]
                wid = proj.json()["project"]["websiteId"]
                rev = proj.json()["project"]["revision"]
                snap_ids: dict[str, str] = {}
                for st_name, page_url, html in _load_novel_samples():
                    cap = await c.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=h,
                        json={"stage": st_name, "mode": "manual", "pageUrl": page_url, "html": html, "expectedRevision": rev},
                    )
                    rev = cap.json()["projectRevision"]
                    snap_ids[st_name] = cap.json()["snapshot"]["snapshotId"]

                # Case A: queue rule_candidate job -> hold before dispatch -> update provider to new_url + key_new
                gate_a = threading.Event()
                app.state.job_manager._pre_dispatch_gate = gate_a
                prev_a = await c.post(
                    "/api/v1/rules/generate/preview-payload",
                    headers=h,
                    json={"projectId": pid, "stage": "search"},
                )
                assert prev_a.status_code == 200 and prev_a.json()["configured"] is True
                old_reqs_before_a = mock_old.total_requests
                new_reqs_before_a = mock_new.total_requests
                job_a_resp = await c.post(
                    "/api/v1/rules/generate/jobs",
                    headers=h,
                    json={
                        "projectId": pid,
                        "stage": "search",
                        "userConfirmedSend": True,
                        "previewToken": prev_a.json()["previewToken"],
                        "idempotencyKey": f"idem-a-{uuid.uuid4().hex[:8]}",
                    },
                )
                assert job_a_resp.status_code == 202
                job_a_id = job_a_resp.json()["jobId"]

                assert (
                    await c.post(
                        "/api/v1/ai/providers",
                        headers=h,
                        json={
                            "providerId": "p-ver",
                            "name": "Versioned Provider",
                            "endpoint": new_url,
                            "defaultModel": "mock-novel-v1",
                            "apiKey": key_new,
                        },
                    )
                ).status_code == 200
                gate_a.set()
                app.state.job_manager._pre_dispatch_gate = None

                async with c.stream("GET", f"/api/v1/jobs/{job_a_id}/events", headers=h) as sse_a:
                    _ = await sse_a.aread()
                job_a = (await c.get(f"/api/v1/jobs/{job_a_id}", headers=h)).json()
                assert job_a["status"] == "FAILED"
                assert job_a["errorCode"] == "AI_CONFIG_STALE"
                assert job_a["result"]["requiresReconfirmation"] is True
                assert mock_old.total_requests == old_reqs_before_a
                assert mock_new.total_requests == new_reqs_before_a
                assert f"Bearer {key_new}" not in mock_old.received_auth_headers

                # Prepare a failing toc selector in draft so stage_debug review/repair can be previewed
                broken_spec = json.loads(json.dumps(valid_spec))
                broken_spec["toc"]["listSelector"] = "#does-not-exist-toc li"
                patch_broken = await c.patch(
                    f"/api/v1/projects/{pid}",
                    headers=h,
                    json={"expectedRevision": rev, "draftSpec": broken_spec},
                )
                assert patch_broken.status_code == 200
                rev = patch_broken.json()["project"]["revision"]

                # Case B: queue rule_review job -> hold before dispatch -> rotate key to key_rot
                gate_b = threading.Event()
                app.state.job_manager._pre_dispatch_gate = gate_b
                prev_b = await c.post(
                    "/api/v1/repairs/preview-payload",
                    headers=h,
                    json={
                        "projectId": pid,
                        "task": "rule_review",
                        "triggerKind": "stage_debug",
                        "stage": "toc",
                        "snapshotId": snap_ids["toc"],
                        "targetAdapters": [{"adapterId": "legado-3", "targetVersion": "3.26101819"}],
                    },
                )
                assert prev_b.status_code == 200 and prev_b.json()["configured"] is True
                job_b_resp = await c.post(
                    "/api/v1/repairs/jobs",
                    headers=h,
                    json={
                        "projectId": pid,
                        "task": "rule_review",
                        "triggerKind": "stage_debug",
                        "stage": "toc",
                        "snapshotId": snap_ids["toc"],
                        "targetAdapters": [{"adapterId": "legado-3", "targetVersion": "3.26101819"}],
                        "userConfirmedSend": True,
                        "previewToken": prev_b.json()["previewToken"],
                        "idempotencyKey": f"idem-b-{uuid.uuid4().hex[:8]}",
                    },
                )
                assert job_b_resp.status_code == 202
                job_b_id = job_b_resp.json()["jobId"]

                assert (
                    await c.put("/api/v1/ai/providers/p-ver/credential", headers=h, json={"apiKey": key_rot})
                ).status_code == 200
                gate_b.set()
                app.state.job_manager._pre_dispatch_gate = None

                async with c.stream("GET", f"/api/v1/jobs/{job_b_id}/events", headers=h) as sse_b:
                    _ = await sse_b.aread()
                job_b = (await c.get(f"/api/v1/jobs/{job_b_id}", headers=h)).json()
                assert job_b["status"] == "FAILED"
                assert job_b["errorCode"] == "AI_CONFIG_STALE"
                assert job_b["result"]["requiresReconfirmation"] is True
                assert mock_new.total_requests == new_reqs_before_a
                assert f"Bearer {key_rot}" not in mock_new.received_auth_headers

                # Case C: queue rule_repair job -> hold before dispatch -> switch credential store mode to session_memory
                gate_c = threading.Event()
                app.state.job_manager._pre_dispatch_gate = gate_c
                prev_c = await c.post(
                    "/api/v1/repairs/preview-payload",
                    headers=h,
                    json={
                        "projectId": pid,
                        "task": "rule_repair",
                        "triggerKind": "stage_debug",
                        "stage": "toc",
                        "snapshotId": snap_ids["toc"],
                        "targetAdapters": [{"adapterId": "legado-3", "targetVersion": "3.26101819"}],
                    },
                )
                assert prev_c.status_code == 200 and prev_c.json()["configured"] is True
                job_c_resp = await c.post(
                    "/api/v1/repairs/jobs",
                    headers=h,
                    json={
                        "projectId": pid,
                        "task": "rule_repair",
                        "triggerKind": "stage_debug",
                        "stage": "toc",
                        "snapshotId": snap_ids["toc"],
                        "targetAdapters": [{"adapterId": "legado-3", "targetVersion": "3.26101819"}],
                        "userConfirmedSend": True,
                        "previewToken": prev_c.json()["previewToken"],
                        "idempotencyKey": f"idem-c-{uuid.uuid4().hex[:8]}",
                    },
                )
                assert job_c_resp.status_code == 202
                job_c_id = job_c_resp.json()["jobId"]

                assert (
                    await c.put("/api/v1/ai/credential-store/mode", headers=h, json={"mode": "session_memory"})
                ).status_code == 200
                gate_c.set()
                app.state.job_manager._pre_dispatch_gate = None

                async with c.stream("GET", f"/api/v1/jobs/{job_c_id}/events", headers=h) as sse_c:
                    _ = await sse_c.aread()
                job_c = (await c.get(f"/api/v1/jobs/{job_c_id}", headers=h)).json()
                assert job_c["status"] == "FAILED"
                assert job_c["errorCode"] == "AI_CONFIG_STALE"
                assert job_c["result"]["requiresReconfirmation"] is True
                assert mock_new.total_requests == new_reqs_before_a

                # Case D: switch mode OS(old_url+key_old) -> session_memory(new_url+key_new) -> back to OS
                # Old OS key MUST NEVER be dispatched to new_url!
                assert (
                    await c.put("/api/v1/ai/credential-store/mode", headers=h, json={"mode": "windows_credential_manager"})
                ).status_code == 200
                assert (
                    await c.post(
                        "/api/v1/ai/providers",
                        headers=h,
                        json={
                            "providerId": "p-switch",
                            "name": "Switch Safety Provider",
                            "endpoint": old_url,
                            "defaultModel": "mock-novel-v1",
                            "apiKey": key_old,
                        },
                    )
                ).status_code == 200
                assert (await c.post("/api/v1/ai/providers/p-switch/validate", headers=h)).json()["ok"] is True

                assert (
                    await c.put("/api/v1/ai/credential-store/mode", headers=h, json={"mode": "session_memory"})
                ).status_code == 200
                assert (
                    await c.post(
                        "/api/v1/ai/providers",
                        headers=h,
                        json={
                            "providerId": "p-switch",
                            "name": "Switch Safety Provider",
                            "endpoint": new_url,
                            "defaultModel": "mock-novel-v1",
                            "apiKey": key_new,
                        },
                    )
                ).status_code == 200
                assert (await c.post("/api/v1/ai/providers/p-switch/validate", headers=h)).json()["ok"] is True

                assert (
                    await c.put("/api/v1/ai/credential-store/mode", headers=h, json={"mode": "windows_credential_manager"})
                ).status_code == 200
                listed_sw = {p["providerId"]: p for p in (await c.get("/api/v1/ai/providers", headers=h)).json()}
                assert listed_sw["p-switch"]["endpoint"] == new_url
                assert listed_sw["p-switch"]["hasCredential"] is False

                new_calls_before_sw = mock_new.total_requests
                val_sw = await c.post("/api/v1/ai/providers/p-switch/validate", headers=h)
                assert val_sw.status_code == 200 and val_sw.json()["ok"] is False
                assert val_sw.json()["errorCode"] == "AI_CREDENTIAL_CONFIG_MISMATCH"
                assert mock_new.total_requests == new_calls_before_sw

                assert (
                    await c.put(
                        "/api/v1/ai/bindings/rule_candidate",
                        headers=h,
                        json={"providerId": "p-switch", "model": "mock-novel-v1"},
                    )
                ).status_code == 200
                prev_sw = await c.post(
                    "/api/v1/rules/generate/preview-payload",
                    headers=h,
                    json={"projectId": pid, "stage": "search"},
                )
                assert prev_sw.json()["configured"] is False
                assert prev_sw.json()["configIssueCode"] == "AI_CREDENTIAL_CONFIG_MISMATCH"
                assert f"Bearer {key_old}" not in mock_new.received_auth_headers
                assert f"Bearer {key_new}" not in mock_old.received_auth_headers

                # Explicitly re-entering key_new in OS mode re-binds cleanly to new_url
                assert (
                    await c.put("/api/v1/ai/providers/p-switch/credential", headers=h, json={"apiKey": key_new})
                ).status_code == 200
                assert (await c.post("/api/v1/ai/providers/p-switch/validate", headers=h)).json()["ok"] is True
                assert f"Bearer {key_old}" not in mock_new.received_auth_headers
    finally:
        WindowsCredentialManagerStore.delete_namespace(ns)


@pytest.mark.asyncio
async def test_r4_b3_12_update_interrupt_recovery_and_corrupted_state_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert sys.platform == "win32"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    ns = f"BookSourceStudioTest:{uuid.uuid4().hex[:12]}"
    data_dir = tmp_path / "interrupt-corrupt-engine"

    key_old = f"sk-int-old-{uuid.uuid4().hex[:8]}"
    key_new = f"sk-int-new-{uuid.uuid4().hex[:8]}"
    mock_old = MockProviderState(expected_api_key=key_old, valid_spec_payload=valid_spec)
    mock_new = MockProviderState(expected_api_key=key_new, valid_spec_payload=valid_spec)
    old_port = find_free_port()
    new_port = find_free_port()
    old_url = f"http://127.0.0.1:{old_port}"
    new_url = f"http://127.0.0.1:{new_port}"

    proc2 = proc3 = None
    try:
        with (
            run_uvicorn_server(create_mock_provider_app(mock_old), host="127.0.0.1", port=old_port),
            run_uvicorn_server(create_mock_provider_app(mock_new), host="127.0.0.1", port=new_port),
        ):
            # Subcase A: unhandled crash/interrupt AFTER OS put_secret(key_new) and BEFORE SQLite commit
            app1 = create_app(
                EngineConfig(
                    host="127.0.0.1",
                    port=find_free_port(),
                    data_dir=data_dir,
                    credential_backend="windows_credential_manager",
                    credential_namespace=ns,
                )
            )
            wb1 = app1.state.workbench_service
            from local_engine.schemas import UpsertProviderRequest

            wb1.upsert_provider(
                UpsertProviderRequest(
                    providerId="p-int",
                    name="Interrupt Target",
                    endpoint=old_url,
                    defaultModel="mock-novel-v1",
                    apiKey=key_old,
                )
            )
            assert (await wb1.validate_provider("p-int")).ok is True

            base_sf = wb1._session_factory

            def _crash_on_commit_sf() -> Any:
                sess = base_sf()
                def _crash() -> None:
                    raise _SimulatedCrash("Simulated crash right before SQLite commit")
                sess.commit = _crash
                return sess

            wb1._session_factory = _crash_on_commit_sf
            with pytest.raises(_SimulatedCrash):
                wb1.upsert_provider(
                    UpsertProviderRequest(
                        providerId="p-int",
                        name="Interrupt Updated",
                        endpoint=new_url,
                        defaultModel="mock-novel-v1",
                        apiKey=key_new,
                    )
                )

            # Vault now has key_new physically, while SQLite still points to old_url!
            # Restart Engine #2 -> MUST block old_url from EVER receiving key_new!
            p2_port = find_free_port()
            proc2 = _spawn_local_engine_subprocess(port=p2_port, data_dir=data_dir, credential_namespace=ns)
            base2 = f"http://127.0.0.1:{p2_port}"
            async with httpx.AsyncClient(base_url=base2, timeout=20.0) as c2:
                s2 = await c2.post("/api/v1/system/local-session", headers={"Origin": base2})
                h2 = {"Origin": base2, "Authorization": f"Bearer {s2.json()['token']}"}

                listed2 = {p["providerId"]: p for p in (await c2.get("/api/v1/ai/providers", headers=h2)).json()}
                assert listed2["p-int"]["endpoint"] == old_url
                assert listed2["p-int"]["hasCredential"] is False

                old_calls_a = mock_old.total_requests
                val2 = await c2.post("/api/v1/ai/providers/p-int/validate", headers=h2)
                assert val2.json()["ok"] is False
                assert val2.json()["errorCode"] == "AI_CREDENTIAL_INCONSISTENT"
                assert mock_old.total_requests == old_calls_a
                assert mock_new.total_requests == 0
                assert f"Bearer {key_new}" not in mock_old.received_auth_headers

                # Safe retry completes update & validates on mock_new
                assert (
                    await c2.post(
                        "/api/v1/ai/providers",
                        headers=h2,
                        json={
                            "providerId": "p-int",
                            "name": "Interrupt Recovered",
                            "endpoint": new_url,
                            "defaultModel": "mock-novel-v1",
                            "apiKey": key_new,
                        },
                    )
                ).status_code == 200
                assert (await c2.post("/api/v1/ai/providers/p-int/validate", headers=h2)).json()["ok"] is True
                assert f"Bearer {key_new}" not in mock_old.received_auth_headers
            _stop_subprocess(proc2)
            proc2 = None

            # Subcase B: Corrupted & unreadable credential_state.json -> fail closed!
            state_file = data_dir / "db" / "credential_state.json"
            valid_state_backup = state_file.read_text(encoding="utf-8")
            state_file.write_text("{corrupt json", encoding="utf-8")

            p3_port = find_free_port()
            proc3 = _spawn_local_engine_subprocess(port=p3_port, data_dir=data_dir, credential_namespace=ns)
            base3 = f"http://127.0.0.1:{p3_port}"
            async with httpx.AsyncClient(base_url=base3, timeout=20.0) as c3:
                s3 = await c3.post("/api/v1/system/local-session", headers={"Origin": base3})
                h3 = {"Origin": base3, "Authorization": f"Bearer {s3.json()['token']}"}

                st3 = (await c3.get("/api/v1/ai/credential-store", headers=h3)).json()
                assert st3["errorCode"] == "CREDENTIAL_STATE_CORRUPTED"

                listed3 = {p["providerId"]: p for p in (await c3.get("/api/v1/ai/providers", headers=h3)).json()}
                assert listed3["p-int"]["hasCredential"] is False

                new_calls_b = mock_new.total_requests
                val3 = await c3.post("/api/v1/ai/providers/p-int/validate", headers=h3)
                assert val3.json()["ok"] is False
                assert val3.json()["errorCode"] == "CREDENTIAL_STATE_CORRUPTED"
                assert mock_new.total_requests == new_calls_b

                write_blocked = await c3.post(
                    "/api/v1/ai/providers",
                    headers=h3,
                    json={
                        "providerId": "p-int",
                        "name": "Blocked While Corrupt",
                        "endpoint": old_url,
                        "defaultModel": "mock-novel-v1",
                        "apiKey": key_old,
                    },
                )
                assert write_blocked.status_code == 503
                assert write_blocked.json()["error"]["code"] == "CREDENTIAL_STATE_CORRUPTED"
            _stop_subprocess(proc3)
            proc3 = None

            # Unreadable path (directory replacing state file) -> fails closed too!
            state_file.unlink()
            state_file.mkdir()
            unreadable_store = ManagedCredentialStore(
                backend_preference="windows_credential_manager",
                namespace=ns,
                state_path=state_file,
            )
            assert unreadable_store.status().errorCode == "CREDENTIAL_STATE_CORRUPTED"
            assert unreadable_store.get_secret("cred:p-int") is None
            assert unreadable_store.get_quarantine_state("cred:p-int") == "state_corrupted"

            # Subcase C: State persistence failure blocks BEFORE overwriting Vault!
            state_file.rmdir()
            state_file.write_text(valid_state_backup, encoding="utf-8")

            app4_port = find_free_port()
            app4 = create_app(
                EngineConfig(
                    host="127.0.0.1",
                    port=app4_port,
                    data_dir=data_dir,
                    credential_backend="windows_credential_manager",
                    credential_namespace=ns,
                )
            )
            with run_uvicorn_server(app4, host="127.0.0.1", port=app4_port):
                base4 = f"http://127.0.0.1:{app4_port}"
                async with httpx.AsyncClient(base_url=base4, timeout=20.0) as c4:
                    s4 = await c4.post("/api/v1/system/local-session", headers={"Origin": base4})
                    h4 = {"Origin": base4, "Authorization": f"Bearer {s4.json()['token']}"}

                    # Currently p-int is at new_url with key_new. Fail state persistence when updating to old_url+key_old
                    def _fail_state_save() -> None:
                        raise CredentialStoreError("CREDENTIAL_STATE_PERSISTENCE_FAILED", "Simulated disk full")

                    with monkeypatch.context() as mp:
                        mp.setattr(app4.state.credential_store, "_save_quarantine_state_locked", _fail_state_save)
                        fail_pers = await c4.post(
                            "/api/v1/ai/providers",
                            headers=h4,
                            json={
                                "providerId": "p-int",
                                "name": "Persist Fail",
                                "endpoint": old_url,
                                "defaultModel": "mock-novel-v1",
                                "apiKey": key_old,
                            },
                        )
                        assert fail_pers.status_code == 503
                        assert fail_pers.json()["error"]["code"] == "CREDENTIAL_STATE_PERSISTENCE_FAILED"

                    # Vault was NOT overwritten with key_old; existing new_url + key_new remains intact!
                    val4 = await c4.post("/api/v1/ai/providers/p-int/validate", headers=h4)
                    assert val4.status_code == 200 and val4.json()["ok"] is True
                    assert mock_new.received_auth_headers[-1] == f"Bearer {key_new}"
                    assert f"Bearer {key_old}" not in mock_new.received_auth_headers
    finally:
        if proc2 is not None:
            _stop_subprocess(proc2)
        if proc3 is not None:
            _stop_subprocess(proc3)
        WindowsCredentialManagerStore.delete_namespace(ns)


@pytest.mark.asyncio
async def test_r4_b3_13_cold_start_session_memory_delete_rollback_and_retry(
    tmp_path: Path,
) -> None:
    assert sys.platform == "win32"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    ns = f"BookSourceStudioTest:{uuid.uuid4().hex[:12]}"
    data_dir = tmp_path / "cold-mem-delete-engine"

    os_key = f"sk-cold-os-{uuid.uuid4().hex[:8]}"
    mock_state = MockProviderState(expected_api_key=os_key, valid_spec_payload=valid_spec)
    mock_port = find_free_port()
    mock_url = f"http://127.0.0.1:{mock_port}"

    proc1 = None
    try:
        with run_uvicorn_server(create_mock_provider_app(mock_state), host="127.0.0.1", port=mock_port):
            # Phase 1: store secrets in Windows Credential Manager via Engine #1 and exit
            p1_port = find_free_port()
            proc1 = _spawn_local_engine_subprocess(
                port=p1_port,
                data_dir=data_dir,
                credential_namespace=ns,
                credential_backend="windows_credential_manager",
            )
            base1 = f"http://127.0.0.1:{p1_port}"
            async with httpx.AsyncClient(base_url=base1, timeout=20.0) as c1:
                s1 = await c1.post("/api/v1/system/local-session", headers={"Origin": base1})
                h1 = {"Origin": base1, "Authorization": f"Bearer {s1.json()['token']}"}
                for pid_name in ("p-del-cred", "p-del-prov", "p-read-fail", "p-restore-fail"):
                    assert (
                        await c1.post(
                            "/api/v1/ai/providers",
                            headers=h1,
                            json={
                                "providerId": pid_name,
                                "name": pid_name,
                                "endpoint": mock_url,
                                "defaultModel": "mock-novel-v1",
                                "apiKey": os_key,
                            },
                        )
                    ).status_code == 200
                    assert (await c1.post(f"/api/v1/ai/providers/{pid_name}/validate", headers=h1)).json()["ok"] is True
            _stop_subprocess(proc1)
            proc1 = None

            # Phase 2: Cold start directly in session_memory mode -> commit failure on delete MUST restore OS secret!
            app2_port = find_free_port()
            app2 = create_app(
                EngineConfig(
                    host="127.0.0.1",
                    port=app2_port,
                    data_dir=data_dir,
                    credential_backend="session_memory",
                    credential_namespace=ns,
                )
            )
            injector2 = _CommitFailureInjector(app2.state.workbench_service._session_factory)
            app2.state.workbench_service._session_factory = injector2

            with run_uvicorn_server(app2, host="127.0.0.1", port=app2_port):
                base2 = f"http://127.0.0.1:{app2_port}"
                async with httpx.AsyncClient(base_url=base2, timeout=20.0) as c2:
                    s2 = await c2.post("/api/v1/system/local-session", headers={"Origin": base2})
                    h2 = {"Origin": base2, "Authorization": f"Bearer {s2.json()['token']}"}

                    injector2.fail_next_commit = True
                    r_del_c = await c2.delete("/api/v1/ai/providers/p-del-cred/credential", headers=h2)
                    assert r_del_c.status_code == 500
                    assert r_del_c.json()["error"]["code"] == "PROVIDER_PERSISTENCE_FAILED"
                    assert f"{ns}:cred:p-del-cred" in WindowsCredentialManagerStore.list_targets(ns)

                    injector2.fail_next_commit = True
                    r_del_p = await c2.delete("/api/v1/ai/providers/p-del-prov", headers=h2)
                    assert r_del_p.status_code == 500
                    assert r_del_p.json()["error"]["code"] == "PROVIDER_PERSISTENCE_FAILED"
                    assert f"{ns}:cred:p-del-prov" in WindowsCredentialManagerStore.list_targets(ns)

                    # Switch to OS mode -> both restored OS secrets MUST still validate & work!
                    assert (
                        await c2.put(
                            "/api/v1/ai/credential-store/mode",
                            headers=h2,
                            json={"mode": "windows_credential_manager"},
                        )
                    ).status_code == 200
                    for pid_name in ("p-del-cred", "p-del-prov"):
                        v = await c2.post(f"/api/v1/ai/providers/{pid_name}/validate", headers=h2)
                        assert v.status_code == 200 and v.json()["ok"] is True

                    # Switch back to session_memory & retry clean deletes -> succeed and wipe OS Vault
                    assert (
                        await c2.put("/api/v1/ai/credential-store/mode", headers=h2, json={"mode": "session_memory"})
                    ).status_code == 200
                    assert (await c2.delete("/api/v1/ai/providers/p-del-cred/credential", headers=h2)).status_code == 200
                    assert (await c2.delete("/api/v1/ai/providers/p-del-prov", headers=h2)).status_code == 204
                    assert f"{ns}:cred:p-del-cred" not in WindowsCredentialManagerStore.list_targets(ns)
                    assert f"{ns}:cred:p-del-prov" not in WindowsCredentialManagerStore.list_targets(ns)

            # Phase 3: Cold start in session_memory with OS read failure / restore write failure -> accurate inconsistent state + retry
            app3_port = find_free_port()
            app3 = create_app(
                EngineConfig(
                    host="127.0.0.1",
                    port=app3_port,
                    data_dir=data_dir,
                    credential_backend="session_memory",
                    credential_namespace=ns,
                )
            )
            faulty_os3 = _FaultyOsStoreWrapper(WindowsCredentialManagerStore(namespace=ns))
            state_kwargs = (
                {"state_path": data_dir / "db" / "credential_state.json"}
                if "state_path" in inspect.signature(ManagedCredentialStore).parameters
                else {}
            )
            store3 = ManagedCredentialStore(
                backend_preference="session_memory",
                namespace=ns,
                os_store=faulty_os3,
                **state_kwargs,
            )
            router3 = ProviderRouter(store3)
            app3.state.credential_store = store3
            app3.state.ai_provider = router3
            app3.state.workbench_service._credential_store = store3
            app3.state.workbench_service._ai_provider = router3
            injector3 = _CommitFailureInjector(app3.state.workbench_service._session_factory)
            app3.state.workbench_service._session_factory = injector3

            with run_uvicorn_server(app3, host="127.0.0.1", port=app3_port):
                base3 = f"http://127.0.0.1:{app3_port}"
                async with httpx.AsyncClient(base_url=base3, timeout=20.0) as c3:
                    s3 = await c3.post("/api/v1/system/local-session", headers={"Origin": base3})
                    h3 = {"Origin": base3, "Authorization": f"Bearer {s3.json()['token']}"}

                    # 3a. Snapshot cannot read OS copy before delete + DB commit fails -> PROVIDER_CREDENTIAL_INCONSISTENT
                    faulty_os3.fail_read = True
                    injector3.fail_next_commit = True
                    r_rf = await c3.delete("/api/v1/ai/providers/p-read-fail/credential", headers=h3)
                    faulty_os3.fail_read = False
                    assert r_rf.status_code == 500
                    assert r_rf.json()["error"]["code"] == "PROVIDER_CREDENTIAL_INCONSISTENT"
                    assert "已回滚" not in r_rf.text and "已恢复" not in r_rf.text
                    # Recover & retry -> succeeds
                    assert (await c3.delete("/api/v1/ai/providers/p-read-fail/credential", headers=h3)).status_code == 200
                    assert f"{ns}:cred:p-read-fail" not in WindowsCredentialManagerStore.list_targets(ns)

                    # 3b. Restore write fails after DB delete commit fails -> PROVIDER_CREDENTIAL_INCONSISTENT, retry deletes cleanly
                    def _arm_put_fail() -> None:
                        faulty_os3.fail_put = True

                    injector3.fail_next_commit = True
                    injector3.on_commit_fail = _arm_put_fail
                    r_wf = await c3.delete("/api/v1/ai/providers/p-restore-fail", headers=h3)
                    faulty_os3.fail_put = False
                    assert r_wf.status_code == 500
                    assert r_wf.json()["error"]["code"] == "PROVIDER_CREDENTIAL_INCONSISTENT"
                    assert "已回滚" not in r_wf.text and "已恢复" not in r_wf.text

                    # Verify provider stays retryable & quarantined; retry succeeds and clears DB + OS
                    assert (await c3.delete("/api/v1/ai/providers/p-restore-fail", headers=h3)).status_code == 204
                    assert f"{ns}:cred:p-restore-fail" not in WindowsCredentialManagerStore.list_targets(ns)
    finally:
        if proc1 is not None:
            _stop_subprocess(proc1)
        WindowsCredentialManagerStore.delete_namespace(ns)


@pytest.mark.asyncio
async def test_r4_b3_14_forbid_old_secret_migration_on_endpoint_or_protocol_edit_and_legacy_upgrade(
    tmp_path: Path,
) -> None:
    assert sys.platform == "win32"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    ns = f"BookSourceStudioTest:{uuid.uuid4().hex[:12]}"
    data_dir = tmp_path / "forbid-migration-engine"

    key_old = f"sk-mig-old-{uuid.uuid4().hex[:8]}"
    key_new = f"sk-mig-new-{uuid.uuid4().hex[:8]}"

    mock_old = MockProviderState(expected_api_key=key_old, valid_spec_payload=valid_spec)
    mock_new = MockProviderState(expected_api_key=key_new, valid_spec_payload=valid_spec)
    mock_ant = MockProviderState(expected_api_key=key_old, valid_spec_payload=valid_spec)

    old_port, new_port, ant_port = find_free_port(), find_free_port(), find_free_port()
    old_url = f"http://127.0.0.1:{old_port}"
    new_url = f"http://127.0.0.1:{new_port}"
    ant_url = f"http://127.0.0.1:{ant_port}"

    ant_app = create_mock_anthropic_app(mock_ant)

    @ant_app.middleware("http")
    async def _count_ant_requests(request: Any, call_next: Any) -> Any:
        mock_ant.total_requests += 1
        xk = request.headers.get("x-api-key")
        if xk:
            mock_ant.received_auth_headers.append(xk)
        return await call_next(request)

    proc1 = proc2 = None
    try:
        with (
            run_uvicorn_server(create_mock_provider_app(mock_old), host="127.0.0.1", port=old_port),
            run_uvicorn_server(create_mock_provider_app(mock_new), host="127.0.0.1", port=new_port),
            run_uvicorn_server(ant_app, host="127.0.0.1", port=ant_port),
        ):
            # --- Subcase A: Normal binding blocks keyless endpoint/protocol migration while allowing safe metadata edits ---
            app_a_port = find_free_port()
            app_a = create_app(
                EngineConfig(
                    host="127.0.0.1",
                    port=app_a_port,
                    data_dir=data_dir / "subcase-a",
                    credential_backend="windows_credential_manager",
                    credential_namespace=ns,
                )
            )
            with run_uvicorn_server(app_a, host="127.0.0.1", port=app_a_port):
                base = f"http://127.0.0.1:{app_a_port}"
                async with httpx.AsyncClient(base_url=base, timeout=20.0) as c:
                    s = await c.post("/api/v1/system/local-session", headers={"Origin": base})
                    h = {"Origin": base, "Authorization": f"Bearer {s.json()['token']}"}

                    save_p = await c.post(
                        "/api/v1/ai/providers",
                        headers=h,
                        json={
                            "providerId": "p-mig",
                            "name": "Initial Provider",
                            "kind": "openai_compatible",
                            "endpoint": old_url,
                            "defaultModel": "mock-novel-v1",
                            "apiKey": key_old,
                            "timeoutSeconds": 10.0,
                        },
                    )
                    assert save_p.status_code == 200 and save_p.json()["hasCredential"] is True
                    for task_name in ("rule_candidate", "rule_review", "rule_repair"):
                        assert (
                            await c.put(
                                f"/api/v1/ai/bindings/{task_name}",
                                headers=h,
                                json={"providerId": "p-mig", "model": "mock-novel-v1"},
                            )
                        ).status_code == 200

                    proj = await c.post(
                        "/api/v1/projects",
                        headers=h,
                        json={"name": "Migration Guard Proj", "baseUrl": "https://fixture.example.test", "initialSpec": valid_spec},
                    )
                    pid = proj.json()["project"]["projectId"]
                    wid = proj.json()["project"]["websiteId"]
                    rev = proj.json()["project"]["revision"]
                    snap_ids: dict[str, str] = {}
                    for st_name, page_url, html in _load_novel_samples():
                        cap = await c.post(
                            f"/api/v1/websites/{wid}/capture",
                            headers=h,
                            json={"stage": st_name, "mode": "manual", "pageUrl": page_url, "html": html, "expectedRevision": rev},
                        )
                        rev = cap.json()["projectRevision"]
                        snap_ids[st_name] = cap.json()["snapshot"]["snapshotId"]

                    broken_spec = json.loads(json.dumps(valid_spec))
                    broken_spec["toc"]["listSelector"] = "#does-not-exist-toc li"
                    assert (
                        await c.patch(
                            f"/api/v1/projects/{pid}",
                            headers=h,
                            json={"expectedRevision": rev, "draftSpec": broken_spec},
                        )
                    ).status_code == 200

                    assert (await c.post("/api/v1/ai/providers/p-mig/validate", headers=h)).json()["ok"] is True

                    # Safe edit: same (old_url, openai_compatible), change ONLY name & timeoutSeconds -> keeps credential
                    edit_meta = await c.post(
                        "/api/v1/ai/providers",
                        headers=h,
                        json={
                            "providerId": "p-mig",
                            "name": "Renamed Provider",
                            "kind": "openai_compatible",
                            "endpoint": old_url,
                            "defaultModel": "mock-novel-v1",
                            "timeoutSeconds": 12.0,
                            "enabled": True,
                        },
                    )
                    assert edit_meta.status_code == 200 and edit_meta.json()["hasCredential"] is True
                    assert (await c.post("/api/v1/ai/providers/p-mig/validate", headers=h)).json()["ok"] is True
                    prev_ok = await c.post(
                        "/api/v1/rules/generate/preview-payload",
                        headers=h,
                        json={"projectId": pid, "stage": "search"},
                    )
                    assert prev_ok.status_code == 200 and prev_ok.json()["configured"] is True

                    # Endpoint edit omitting apiKey (exact Workbench enabled=True save shape) -> MUST block!
                    edit_ep = await c.post(
                        "/api/v1/ai/providers",
                        headers=h,
                        json={
                            "providerId": "p-mig",
                            "name": "Edited Endpoint",
                            "kind": "openai_compatible",
                            "endpoint": new_url,
                            "defaultModel": "mock-novel-v1",
                            "timeoutSeconds": 10.0,
                            "enabled": True,
                        },
                    )
                    assert edit_ep.status_code == 200
                    assert edit_ep.json()["hasCredential"] is False
                    assert edit_ep.json()["credentialStatus"] == "missing"

                    val_ep = await c.post("/api/v1/ai/providers/p-mig/validate", headers=h)
                    assert val_ep.status_code == 200 and val_ep.json()["ok"] is False
                    assert val_ep.json()["errorCode"] == "AI_CREDENTIAL_CONFIG_MISMATCH"

                    prev_gen_blk = await c.post(
                        "/api/v1/rules/generate/preview-payload",
                        headers=h,
                        json={"projectId": pid, "stage": "search"},
                    )
                    assert prev_gen_blk.status_code == 200
                    assert prev_gen_blk.json()["configured"] is False
                    assert prev_gen_blk.json()["previewToken"] is None
                    assert prev_gen_blk.json()["configIssueCode"] == "AI_CREDENTIAL_CONFIG_MISMATCH"

                    for task_name in ("rule_review", "rule_repair"):
                        prev_rep_blk = await c.post(
                            "/api/v1/repairs/preview-payload",
                            headers=h,
                            json={
                                "projectId": pid,
                                "task": task_name,
                                "triggerKind": "stage_debug",
                                "stage": "toc",
                                "snapshotId": snap_ids["toc"],
                                "targetAdapters": [{"adapterId": "legado-3", "targetVersion": "3.26101819"}],
                            },
                        )
                        assert prev_rep_blk.status_code == 200
                        assert prev_rep_blk.json()["configured"] is False
                        assert prev_rep_blk.json()["previewToken"] is None
                        assert prev_rep_blk.json()["configIssueCode"] == "AI_CREDENTIAL_CONFIG_MISMATCH"

                    gen_blk = await c.post(
                        "/api/v1/rules/generate",
                        headers=h,
                        json={"projectId": pid, "stage": "search", "userConfirmedSend": True, "previewToken": "bogus"},
                    )
                    assert gen_blk.status_code == 422
                    assert gen_blk.json()["error"]["code"] == "AI_CREDENTIAL_CONFIG_MISMATCH"

                    gen_job_blk = await c.post(
                        "/api/v1/rules/generate/jobs",
                        headers=h,
                        json={"projectId": pid, "stage": "search", "userConfirmedSend": True, "previewToken": "bogus"},
                    )
                    assert gen_job_blk.status_code == 422
                    assert gen_job_blk.json()["error"]["code"] == "AI_CREDENTIAL_CONFIG_MISMATCH"

                    for endpoint_path in ("/api/v1/repairs", "/api/v1/repairs/jobs"):
                        rep_blk = await c.post(
                            endpoint_path,
                            headers=h,
                            json={
                                "projectId": pid,
                                "task": "rule_repair",
                                "triggerKind": "stage_debug",
                                "stage": "toc",
                                "snapshotId": snap_ids["toc"],
                                "targetAdapters": [{"adapterId": "legado-3", "targetVersion": "3.26101819"}],
                                "userConfirmedSend": True,
                                "previewToken": "bogus",
                            },
                        )
                        assert rep_blk.status_code == 422
                        assert rep_blk.json()["error"]["code"] == "AI_CREDENTIAL_CONFIG_MISMATCH"

                    # Switch mode session_memory -> windows_credential_manager -> STILL blocked
                    assert (await c.put("/api/v1/ai/credential-store/mode", headers=h, json={"mode": "session_memory"})).status_code == 200
                    assert (await c.put("/api/v1/ai/credential-store/mode", headers=h, json={"mode": "windows_credential_manager"})).status_code == 200
                    val_rechk = await c.post("/api/v1/ai/providers/p-mig/validate", headers=h)
                    assert val_rechk.json()["ok"] is False and val_rechk.json()["errorCode"] == "AI_CREDENTIAL_CONFIG_MISMATCH"
                    assert mock_new.total_requests == 0
                    assert f"Bearer {key_old}" not in mock_new.received_auth_headers

                    # Revert endpoint back to old_url omitting apiKey -> original binding was preserved, usable again!
                    revert_ep = await c.post(
                        "/api/v1/ai/providers",
                        headers=h,
                        json={
                            "providerId": "p-mig",
                            "name": "Reverted Endpoint",
                            "kind": "openai_compatible",
                            "endpoint": old_url,
                            "defaultModel": "mock-novel-v1",
                            "timeoutSeconds": 10.0,
                            "enabled": True,
                        },
                    )
                    assert revert_ep.status_code == 200 and revert_ep.json()["hasCredential"] is True
                    assert (await c.post("/api/v1/ai/providers/p-mig/validate", headers=h)).json()["ok"] is True

                    # Edit ONLY protocol kind to anthropic on same old_url omitting apiKey -> MUST block!
                    edit_kind = await c.post(
                        "/api/v1/ai/providers",
                        headers=h,
                        json={
                            "providerId": "p-mig",
                            "name": "Protocol Changed",
                            "kind": "anthropic",
                            "endpoint": ant_url,
                            "defaultModel": "claude-sonnet-4-5-mock",
                            "timeoutSeconds": 10.0,
                            "enabled": True,
                        },
                    )
                    assert edit_kind.status_code == 200 and edit_kind.json()["hasCredential"] is False
                    val_kind = await c.post("/api/v1/ai/providers/p-mig/validate", headers=h)
                    assert val_kind.json()["ok"] is False and val_kind.json()["errorCode"] == "AI_CREDENTIAL_CONFIG_MISMATCH"
                    prev_kind = await c.post("/api/v1/rules/generate/preview-payload", headers=h, json={"projectId": pid, "stage": "search"})
                    assert prev_kind.json()["configured"] is False and prev_kind.json()["configIssueCode"] == "AI_CREDENTIAL_CONFIG_MISMATCH"
                    gen_kind = await c.post(
                        "/api/v1/rules/generate",
                        headers=h,
                        json={"projectId": pid, "stage": "search", "userConfirmedSend": True, "previewToken": "bogus"},
                    )
                    assert gen_kind.status_code == 422 and gen_kind.json()["error"]["code"] == "AI_CREDENTIAL_CONFIG_MISMATCH"
                    assert mock_ant.total_requests == 0

            WindowsCredentialManagerStore.delete_namespace(ns)

            # --- Subcase B: Legacy upgrade paths (old state file without bindings, missing state file, unmanaged Vault key) ---
            legacy_dir = data_dir / "legacy-upgrade"
            p1_port = find_free_port()
            proc1 = _spawn_local_engine_subprocess(port=p1_port, data_dir=legacy_dir, credential_namespace=ns)
            base1 = f"http://127.0.0.1:{p1_port}"
            async with httpx.AsyncClient(base_url=base1, timeout=20.0) as c1:
                s1 = await c1.post("/api/v1/system/local-session", headers={"Origin": base1})
                h1 = {"Origin": base1, "Authorization": f"Bearer {s1.json()['token']}"}
                for pid_leg in ("p-leg", "p-leg2"):
                    assert (
                        await c1.post(
                            "/api/v1/ai/providers",
                            headers=h1,
                            json={
                                "providerId": pid_leg,
                                "name": pid_leg,
                                "kind": "openai_compatible",
                                "endpoint": old_url,
                                "defaultModel": "mock-novel-v1",
                                "apiKey": key_old,
                            },
                        )
                    ).status_code == 200
                proj_l = await c1.post(
                    "/api/v1/projects",
                    headers=h1,
                    json={"name": "Legacy Proj", "baseUrl": "https://fixture.example.test", "initialSpec": valid_spec},
                )
                pid_l = proj_l.json()["project"]["projectId"]
                wid_l = proj_l.json()["project"]["websiteId"]
                rev_l = proj_l.json()["project"]["revision"]
                for st_name, page_url, html in _load_novel_samples():
                    cap_l = await c1.post(
                        f"/api/v1/websites/{wid_l}/capture",
                        headers=h1,
                        json={"stage": st_name, "mode": "manual", "pageUrl": page_url, "html": html, "expectedRevision": rev_l},
                    )
                    rev_l = cap_l.json()["projectRevision"]
                assert (
                    await c1.put(
                        "/api/v1/ai/bindings/rule_candidate",
                        headers=h1,
                        json={"providerId": "p-leg", "model": "mock-novel-v1"},
                    )
                ).status_code == 200
            _stop_subprocess(proc1)
            proc1 = None

            # Simulate legacy state file without "bindings" while OS Vault retains key_old
            state_file = legacy_dir / "db" / "credential_state.json"
            state_db = legacy_dir / "db" / "credential_state.db"
            if state_db.exists():
                state_db.unlink()
            state_file.write_text('{"version": 1, "os": {}}', encoding="utf-8")

            p2_port = find_free_port()
            proc2 = _spawn_local_engine_subprocess(port=p2_port, data_dir=legacy_dir, credential_namespace=ns)
            base2 = f"http://127.0.0.1:{p2_port}"
            async with httpx.AsyncClient(base_url=base2, timeout=20.0) as c2:
                s2 = await c2.post("/api/v1/system/local-session", headers={"Origin": base2})
                h2 = {"Origin": base2, "Authorization": f"Bearer {s2.json()['token']}"}

                # Unchanged p-leg & metadata-only edit keep working
                assert (await c2.post("/api/v1/ai/providers/p-leg/validate", headers=h2)).json()["ok"] is True
                assert (
                    await c2.post(
                        "/api/v1/ai/providers",
                        headers=h2,
                        json={
                            "providerId": "p-leg",
                            "name": "Legacy Metadata Edit",
                            "kind": "openai_compatible",
                            "endpoint": old_url,
                            "defaultModel": "mock-novel-v1",
                            "timeoutSeconds": 11.0,
                            "enabled": True,
                        },
                    )
                ).json()["hasCredential"] is True

                # Edit p-leg endpoint to new_url omitting apiKey -> MUST block and anchor old key to old_url!
                leg_upd = await c2.post(
                    "/api/v1/ai/providers",
                    headers=h2,
                    json={
                        "providerId": "p-leg",
                        "name": "Legacy Endpoint Moved",
                        "kind": "openai_compatible",
                        "endpoint": new_url,
                        "defaultModel": "mock-novel-v1",
                        "enabled": True,
                    },
                )
                assert leg_upd.status_code == 200 and leg_upd.json()["hasCredential"] is False
                val_leg = await c2.post("/api/v1/ai/providers/p-leg/validate", headers=h2)
                assert val_leg.json()["ok"] is False and val_leg.json()["errorCode"] == "AI_CREDENTIAL_CONFIG_MISMATCH"
                prev_leg = await c2.post("/api/v1/rules/generate/preview-payload", headers=h2, json={"projectId": pid_l, "stage": "search"})
                assert prev_leg.json()["configured"] is False and prev_leg.json()["configIssueCode"] == "AI_CREDENTIAL_CONFIG_MISMATCH"

                assert (await c2.put("/api/v1/ai/credential-store/mode", headers=h2, json={"mode": "session_memory"})).status_code == 200
                assert (await c2.put("/api/v1/ai/credential-store/mode", headers=h2, json={"mode": "windows_credential_manager"})).status_code == 200
                assert (await c2.post("/api/v1/ai/providers/p-leg/validate", headers=h2)).json()["errorCode"] == "AI_CREDENTIAL_CONFIG_MISMATCH"
                assert mock_new.total_requests == 0
                assert f"Bearer {key_old}" not in mock_new.received_auth_headers

                # Legacy upgrade with NO credential_state.json at all + session_memory edit -> switch back to OS
                if state_file.exists():
                    state_file.unlink()
                assert (await c2.put("/api/v1/ai/credential-store/mode", headers=h2, json={"mode": "session_memory"})).status_code == 200
                assert (
                    await c2.post(
                        "/api/v1/ai/providers",
                        headers=h2,
                        json={
                            "providerId": "p-leg2",
                            "name": "Legacy2 In Memory",
                            "kind": "openai_compatible",
                            "endpoint": new_url,
                            "defaultModel": "mock-novel-v1",
                            "apiKey": key_new,
                        },
                    )
                ).json()["hasCredential"] is True
                assert (await c2.put("/api/v1/ai/credential-store/mode", headers=h2, json={"mode": "windows_credential_manager"})).status_code == 200
                val_leg2 = await c2.post("/api/v1/ai/providers/p-leg2/validate", headers=h2)
                assert val_leg2.json()["ok"] is False and val_leg2.json()["errorCode"] == "AI_CREDENTIAL_CONFIG_MISMATCH"
                assert f"Bearer {key_old}" not in mock_new.received_auth_headers

                # Pre-existing unmanaged OS Vault secret created outside state file + new provider omitting apiKey -> blocked!
                WindowsCredentialManagerStore(namespace=ns).put_secret("cred:p-orphan", key_old)
                orphan_res = await c2.post(
                    "/api/v1/ai/providers",
                    headers=h2,
                    json={
                        "providerId": "p-orphan",
                        "name": "Orphan Provider",
                        "kind": "openai_compatible",
                        "endpoint": new_url,
                        "defaultModel": "mock-novel-v1",
                        "enabled": True,
                    },
                )
                assert orphan_res.status_code == 200 and orphan_res.json()["hasCredential"] is False
                val_orphan = await c2.post("/api/v1/ai/providers/p-orphan/validate", headers=h2)
                assert val_orphan.json()["ok"] is False and val_orphan.json()["errorCode"] == "AI_CREDENTIAL_CONFIG_MISMATCH"
                assert f"Bearer {key_old}" not in mock_new.received_auth_headers
    finally:
        if proc1 is not None:
            _stop_subprocess(proc1)
        if proc2 is not None:
            _stop_subprocess(proc2)
        WindowsCredentialManagerStore.delete_namespace(ns)


@pytest.mark.asyncio
async def test_r4_b3_15_cross_instance_update_quarantine_restart_and_safe_retry(
    tmp_path: Path,
) -> None:
    assert sys.platform == "win32"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    ns = f"BookSourceStudioTest:{uuid.uuid4().hex[:12]}"
    data_dir = tmp_path / "cross-instance-engine"

    key_old = f"sk-xinst-old-{uuid.uuid4().hex[:8]}"
    key_new = f"sk-xinst-new-{uuid.uuid4().hex[:8]}"
    mock_old = MockProviderState(expected_api_key=key_old, valid_spec_payload=valid_spec)
    mock_new = MockProviderState(expected_api_key=key_new, valid_spec_payload=valid_spec)
    old_port, new_port = find_free_port(), find_free_port()
    old_url = f"http://127.0.0.1:{old_port}"
    new_url = f"http://127.0.0.1:{new_port}"

    proc_c = None
    try:
        with (
            run_uvicorn_server(create_mock_provider_app(mock_old), host="127.0.0.1", port=old_port),
            run_uvicorn_server(create_mock_provider_app(mock_new), host="127.0.0.1", port=new_port),
        ):
            port_a, port_b = find_free_port(), find_free_port()
            app_a = create_app(
                EngineConfig(
                    host="127.0.0.1",
                    port=port_a,
                    data_dir=data_dir,
                    credential_backend="windows_credential_manager",
                    credential_namespace=ns,
                )
            )
            app_b = create_app(
                EngineConfig(
                    host="127.0.0.1",
                    port=port_b,
                    data_dir=data_dir,
                    credential_backend="windows_credential_manager",
                    credential_namespace=ns,
                )
            )
            with (
                run_uvicorn_server(app_a, host="127.0.0.1", port=port_a),
                run_uvicorn_server(app_b, host="127.0.0.1", port=port_b),
            ):
                base_a = f"http://127.0.0.1:{port_a}"
                base_b = f"http://127.0.0.1:{port_b}"
                async with (
                    httpx.AsyncClient(base_url=base_a, timeout=20.0) as ca,
                    httpx.AsyncClient(base_url=base_b, timeout=20.0) as cb,
                ):
                    sa = await ca.post("/api/v1/system/local-session", headers={"Origin": base_a})
                    ha = {"Origin": base_a, "Authorization": f"Bearer {sa.json()['token']}"}
                    sb = await cb.post("/api/v1/system/local-session", headers={"Origin": base_b})
                    hb = {"Origin": base_b, "Authorization": f"Bearer {sb.json()['token']}"}

                    assert (
                        await ca.post(
                            "/api/v1/ai/providers",
                            headers=ha,
                            json={
                                "providerId": "p-shared",
                                "name": "Shared Instance Provider",
                                "endpoint": old_url,
                                "defaultModel": "mock-novel-v1",
                                "apiKey": key_old,
                            },
                        )
                    ).status_code == 200
                    assert (
                        await ca.put(
                            "/api/v1/ai/bindings/rule_candidate",
                            headers=ha,
                            json={"providerId": "p-shared", "model": "mock-novel-v1"},
                        )
                    ).status_code == 200

                    proj = await ca.post(
                        "/api/v1/projects",
                        headers=ha,
                        json={"name": "Shared Dir Proj", "baseUrl": "https://fixture.example.test", "initialSpec": valid_spec},
                    )
                    pid = proj.json()["project"]["projectId"]
                    wid = proj.json()["project"]["websiteId"]
                    rev = proj.json()["project"]["revision"]
                    for st_name, page_url, html in _load_novel_samples():
                        cap = await ca.post(
                            f"/api/v1/websites/{wid}/capture",
                            headers=ha,
                            json={"stage": st_name, "mode": "manual", "pageUrl": page_url, "html": html, "expectedRevision": rev},
                        )
                        rev = cap.json()["projectRevision"]

                    # Warm up & validate ALREADY-RUNNING Instance B and mint a preview token before crash
                    assert (await cb.post("/api/v1/ai/providers/p-shared/validate", headers=hb)).json()["ok"] is True
                    prev_before = (
                        await cb.post("/api/v1/rules/generate/preview-payload", headers=hb, json={"projectId": pid, "stage": "search"})
                    ).json()
                    assert prev_before["configured"] is True

                    # Instance A crashes AFTER writing key_new into shared OS Vault and BEFORE SQLite commit!
                    wb_a = app_a.state.workbench_service
                    base_sf_a = wb_a._session_factory

                    def _crash_sf_a() -> Any:
                        sess = base_sf_a()
                        def _boom() -> None:
                            raise _SimulatedCrash("Crash after OS put_secret before SQLite commit")
                        sess.commit = _boom
                        return sess

                    wb_a._session_factory = _crash_sf_a
                    from local_engine.schemas import UpsertProviderRequest

                    with pytest.raises(_SimulatedCrash):
                        wb_a.upsert_provider(
                            UpsertProviderRequest(
                                providerId="p-shared",
                                name="Crashed Update",
                                endpoint=new_url,
                                defaultModel="mock-novel-v1",
                                apiKey=key_new,
                            )
                        )
                    wb_a._session_factory = base_sf_a

                    # Already-running Instance B MUST immediately observe quarantine & refuse dispatching key_new -> old_url!
                    old_calls_before = mock_old.total_requests
                    listed_b = {p["providerId"]: p for p in (await cb.get("/api/v1/ai/providers", headers=hb)).json()}
                    assert listed_b["p-shared"]["endpoint"] == old_url
                    assert listed_b["p-shared"]["hasCredential"] is False

                    val_b = await cb.post("/api/v1/ai/providers/p-shared/validate", headers=hb)
                    assert val_b.status_code == 200 and val_b.json()["ok"] is False
                    assert val_b.json()["errorCode"] == "AI_CREDENTIAL_INCONSISTENT"

                    prev_b = await cb.post("/api/v1/rules/generate/preview-payload", headers=hb, json={"projectId": pid, "stage": "search"})
                    assert prev_b.json()["configured"] is False
                    assert prev_b.json()["configIssueCode"] == "AI_CREDENTIAL_INCONSISTENT"

                    gen_b = await cb.post(
                        "/api/v1/rules/generate",
                        headers=hb,
                        json={
                            "projectId": pid,
                            "stage": "search",
                            "userConfirmedSend": True,
                            "previewToken": prev_before["previewToken"],
                        },
                    )
                    assert gen_b.status_code == 422
                    assert gen_b.json()["error"]["code"] == "AI_CREDENTIAL_INCONSISTENT"
                    assert mock_old.total_requests == old_calls_before
                    assert f"Bearer {key_new}" not in mock_old.received_auth_headers

                    # Restart Instance C on the SAME data_dir -> still blocked, then safe retry succeeds
                    port_c = find_free_port()
                    proc_c = _spawn_local_engine_subprocess(port=port_c, data_dir=data_dir, credential_namespace=ns)
                    base_c = f"http://127.0.0.1:{port_c}"
                    async with httpx.AsyncClient(base_url=base_c, timeout=20.0) as cc:
                        sc = await cc.post("/api/v1/system/local-session", headers={"Origin": base_c})
                        hc = {"Origin": base_c, "Authorization": f"Bearer {sc.json()['token']}"}

                        val_c = await cc.post("/api/v1/ai/providers/p-shared/validate", headers=hc)
                        assert val_c.json()["ok"] is False and val_c.json()["errorCode"] == "AI_CREDENTIAL_INCONSISTENT"
                        assert f"Bearer {key_new}" not in mock_old.received_auth_headers

                        retry_c = await cc.post(
                            "/api/v1/ai/providers",
                            headers=hc,
                            json={
                                "providerId": "p-shared",
                                "name": "Recovered Shared",
                                "endpoint": new_url,
                                "defaultModel": "mock-novel-v1",
                                "apiKey": key_new,
                            },
                        )
                        assert retry_c.status_code == 200 and retry_c.json()["hasCredential"] is True
                        assert (await cc.post("/api/v1/ai/providers/p-shared/validate", headers=hc)).json()["ok"] is True

                    # Even live Instance B now sees recovered binding cleanly!
                    assert (await cb.post("/api/v1/ai/providers/p-shared/validate", headers=hb)).json()["ok"] is True
                    assert f"Bearer {key_new}" not in mock_old.received_auth_headers
    finally:
        if proc_c is not None:
            _stop_subprocess(proc_c)
        WindowsCredentialManagerStore.delete_namespace(ns)


@pytest.mark.asyncio
async def test_r4_b3_16_delete_quarantine_survives_os_delete_and_state_write_failure_across_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert sys.platform == "win32"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    ns = f"BookSourceStudioTest:{uuid.uuid4().hex[:12]}"
    data_dir = tmp_path / "durable-delete-state-fail-engine"

    key_old = f"sk-delfail-old-{uuid.uuid4().hex[:8]}"
    key_new = f"sk-delfail-new-{uuid.uuid4().hex[:8]}"
    mock_old = MockProviderState(expected_api_key=key_old, valid_spec_payload=valid_spec)
    mock_new = MockProviderState(expected_api_key=key_new, valid_spec_payload=valid_spec)
    old_port, new_port = find_free_port(), find_free_port()
    old_url = f"http://127.0.0.1:{old_port}"
    new_url = f"http://127.0.0.1:{new_port}"

    proc2 = proc3 = None
    try:
        with (
            run_uvicorn_server(create_mock_provider_app(mock_old), host="127.0.0.1", port=old_port),
            run_uvicorn_server(create_mock_provider_app(mock_new), host="127.0.0.1", port=new_port),
        ):
            app1_port = find_free_port()
            app1 = create_app(
                EngineConfig(
                    host="127.0.0.1",
                    port=app1_port,
                    data_dir=data_dir,
                    credential_backend="windows_credential_manager",
                    credential_namespace=ns,
                )
            )
            faulty_os = _FaultyOsStoreWrapper(WindowsCredentialManagerStore(namespace=ns))
            state_kwargs = (
                {"state_path": data_dir / "db" / "credential_state.json"}
                if "state_path" in inspect.signature(ManagedCredentialStore).parameters
                else {}
            )
            store1 = ManagedCredentialStore(
                backend_preference="windows_credential_manager",
                namespace=ns,
                os_store=faulty_os,
                **state_kwargs,
            )
            router1 = ProviderRouter(store1)
            app1.state.credential_store = store1
            app1.state.ai_provider = router1
            app1.state.workbench_service._credential_store = store1
            app1.state.workbench_service._ai_provider = router1

            with run_uvicorn_server(app1, host="127.0.0.1", port=app1_port):
                base1 = f"http://127.0.0.1:{app1_port}"
                async with httpx.AsyncClient(base_url=base1, timeout=20.0) as c1:
                    s1 = await c1.post("/api/v1/system/local-session", headers={"Origin": base1})
                    h1 = {"Origin": base1, "Authorization": f"Bearer {s1.json()['token']}"}

                    for pid_name in ("p-del-c", "p-del-p", "p-state-only", "p-total-fail"):
                        assert (
                            await c1.post(
                                "/api/v1/ai/providers",
                                headers=h1,
                                json={
                                    "providerId": pid_name,
                                    "name": pid_name,
                                    "endpoint": old_url,
                                    "defaultModel": "mock-novel-v1",
                                    "apiKey": key_old,
                                },
                            )
                        ).status_code == 200
                        assert (await c1.post(f"/api/v1/ai/providers/{pid_name}/validate", headers=h1)).json()["ok"] is True

                    assert (
                        await c1.put(
                            "/api/v1/ai/bindings/rule_candidate",
                            headers=h1,
                            json={"providerId": "p-del-c", "model": "mock-novel-v1"},
                        )
                    ).status_code == 200

                    proj = await c1.post(
                        "/api/v1/projects",
                        headers=h1,
                        json={"name": "Delete Quarantine Proj", "baseUrl": "https://fixture.example.test"},
                    )
                    pid = proj.json()["project"]["projectId"]
                    wid = proj.json()["project"]["websiteId"]
                    rev = proj.json()["project"]["revision"]
                    for st_name, page_url, html in _load_novel_samples():
                        cap = await c1.post(
                            f"/api/v1/websites/{wid}/capture",
                            headers=h1,
                            json={"stage": st_name, "mode": "manual", "pageUrl": page_url, "html": html, "expectedRevision": rev},
                        )
                        rev = cap.json()["projectRevision"]

                    def _fail_state_save() -> None:
                        raise CredentialStoreError("CREDENTIAL_STATE_PERSISTENCE_FAILED", "Simulated state file write failure")

                    # Subcase A: BOTH OS delete fails AND JSON state file save fails -> durable backup quarantine survives!
                    with monkeypatch.context() as mp:
                        faulty_os.fail_delete = True
                        mp.setattr(store1, "_save_quarantine_state_locked", _fail_state_save)

                        r_dc = await c1.delete("/api/v1/ai/providers/p-del-c/credential", headers=h1)
                        assert r_dc.status_code == 503
                        assert "状态文件" in json.dumps(r_dc.json(), ensure_ascii=False)
                        assert "备份日志" in json.dumps(r_dc.json(), ensure_ascii=False)

                        r_dp = await c1.delete("/api/v1/ai/providers/p-del-p", headers=h1)
                        assert r_dp.status_code == 503
                        assert "状态文件" in json.dumps(r_dp.json(), ensure_ascii=False)
                        assert "备份日志" in json.dumps(r_dp.json(), ensure_ascii=False)
                    faulty_os.fail_delete = False

                    # Subcase B: OS delete succeeds, ONLY state file write fails -> honest message, durable quarantine!
                    with monkeypatch.context() as mp:
                        mp.setattr(store1, "_save_quarantine_state_locked", _fail_state_save)
                        r_so = await c1.delete("/api/v1/ai/providers/p-state-only/credential", headers=h1)
                        assert r_so.status_code == 503
                        assert r_so.json()["error"]["code"] == "CREDENTIAL_STATE_PERSISTENCE_FAILED"
                        so_text = json.dumps(r_so.json(), ensure_ascii=False)
                        assert "状态文件持久化失败" in so_text
                        assert "系统凭据删除失败" not in so_text

                    # Subcase C: BOTH journal and state file writes fail BEFORE OS delete -> abort honestly, Vault untouched!
                    def _fail_journal(*_a: Any, **_kw: Any) -> None:
                        raise CredentialStoreError("CREDENTIAL_STATE_PERSISTENCE_FAILED", "Simulated journal failure")

                    with monkeypatch.context() as mp:
                        if hasattr(store1, "_journal_upsert_locked"):
                            mp.setattr(store1, "_journal_upsert_locked", _fail_journal)
                        mp.setattr(store1, "_save_quarantine_state_locked", _fail_state_save)
                        r_tf = await c1.delete("/api/v1/ai/providers/p-total-fail/credential", headers=h1)
                        assert r_tf.status_code == 503
                        assert r_tf.json()["error"]["code"] == "CREDENTIAL_STATE_PERSISTENCE_FAILED"
                        tf_text = json.dumps(r_tf.json(), ensure_ascii=False)
                        assert "未修改系统凭据" in tf_text
                        assert "已持久化隔离" not in tf_text
                        assert "系统凭据清理失败" not in tf_text
                        assert f"{ns}:cred:p-total-fail" in WindowsCredentialManagerStore.list_targets(ns)

            old_calls_before = mock_old.total_requests
            new_calls_before = mock_new.total_requests

            # Restart #1: healthy OS Vault still holds key_old for p-del-c and p-del-p -> MUST remain AI_CREDENTIAL_PENDING_CLEANUP!
            p2_port = find_free_port()
            proc2 = _spawn_local_engine_subprocess(port=p2_port, data_dir=data_dir, credential_namespace=ns)
            base2 = f"http://127.0.0.1:{p2_port}"
            async with httpx.AsyncClient(base_url=base2, timeout=20.0) as c2:
                s2 = await c2.post("/api/v1/system/local-session", headers={"Origin": base2})
                h2 = {"Origin": base2, "Authorization": f"Bearer {s2.json()['token']}"}

                listed2 = {p["providerId"]: p for p in (await c2.get("/api/v1/ai/providers", headers=h2)).json()}
                for pid_name in ("p-del-c", "p-del-p", "p-state-only"):
                    assert listed2[pid_name]["hasCredential"] is False

                assert (await c2.put("/api/v1/ai/credential-store/mode", headers=h2, json={"mode": "session_memory"})).status_code == 200
                assert (
                    await c2.put("/api/v1/ai/credential-store/mode", headers=h2, json={"mode": "windows_credential_manager"})
                ).status_code == 200

                for pid_name in ("p-del-c", "p-del-p", "p-state-only"):
                    upd = await c2.post(
                        "/api/v1/ai/providers",
                        headers=h2,
                        json={
                            "providerId": pid_name,
                            "name": f"{pid_name} edited",
                            "kind": "openai_compatible",
                            "endpoint": new_url,
                            "defaultModel": "mock-novel-v1",
                            "enabled": True,
                        },
                    )
                    assert upd.status_code == 200 and upd.json()["hasCredential"] is False
                    val = await c2.post(f"/api/v1/ai/providers/{pid_name}/validate", headers=h2)
                    assert val.json()["ok"] is False and val.json()["errorCode"] == "AI_CREDENTIAL_PENDING_CLEANUP"

                prev2 = await c2.post("/api/v1/rules/generate/preview-payload", headers=h2, json={"projectId": pid, "stage": "search"})
                assert prev2.json()["configured"] is False and prev2.json()["configIssueCode"] == "AI_CREDENTIAL_PENDING_CLEANUP"

                gen2 = await c2.post(
                    "/api/v1/rules/generate",
                    headers=h2,
                    json={"projectId": pid, "stage": "search", "userConfirmedSend": True, "previewToken": "bogus"},
                )
                assert gen2.status_code == 422 and gen2.json()["error"]["code"] == "AI_CREDENTIAL_PENDING_CLEANUP"
                assert mock_old.total_requests == old_calls_before
                assert mock_new.total_requests == new_calls_before
            _stop_subprocess(proc2)
            proc2 = None

            # Restart #2: still quarantined -> retry deletes cleanly -> re-entering key_new works against mock_new!
            p3_port = find_free_port()
            proc3 = _spawn_local_engine_subprocess(port=p3_port, data_dir=data_dir, credential_namespace=ns)
            base3 = f"http://127.0.0.1:{p3_port}"
            async with httpx.AsyncClient(base_url=base3, timeout=20.0) as c3:
                s3 = await c3.post("/api/v1/system/local-session", headers={"Origin": base3})
                h3 = {"Origin": base3, "Authorization": f"Bearer {s3.json()['token']}"}

                assert (await c3.post("/api/v1/ai/providers/p-del-c/validate", headers=h3)).json()["errorCode"] == "AI_CREDENTIAL_PENDING_CLEANUP"
                assert (await c3.delete("/api/v1/ai/providers/p-del-c/credential", headers=h3)).status_code == 200
                assert (await c3.delete("/api/v1/ai/providers/p-del-p", headers=h3)).status_code == 204
                assert (await c3.delete("/api/v1/ai/providers/p-state-only/credential", headers=h3)).status_code == 200
                for pid_name in ("p-del-c", "p-del-p", "p-state-only"):
                    assert f"{ns}:cred:{pid_name}" not in WindowsCredentialManagerStore.list_targets(ns)

                assert (
                    await c3.put("/api/v1/ai/providers/p-del-c/credential", headers=h3, json={"apiKey": key_new})
                ).status_code == 200
                val_recovered = await c3.post("/api/v1/ai/providers/p-del-c/validate", headers=h3)
                assert val_recovered.status_code == 200 and val_recovered.json()["ok"] is True
                assert mock_old.total_requests == old_calls_before
    finally:
        if proc2 is not None:
            _stop_subprocess(proc2)
        if proc3 is not None:
            _stop_subprocess(proc3)
        WindowsCredentialManagerStore.delete_namespace(ns)


@pytest.fixture
def shared_credential_engines(tmp_path: Path):
    vault = _FaultyOsStoreWrapper(InMemoryCredentialStore())
    requests: list[tuple[str, str | None]] = []
    engines = []
    data_dir = tmp_path / "shared-credential-engines"

    def mock_models(request: httpx.Request) -> httpx.Response:
        requests.append((str(request.url), request.headers.get("Authorization")))
        return httpx.Response(200, json={"data": [{"id": "mock-novel-v1"}]})

    def start() -> WorkbenchService:
        app = create_app(EngineConfig(data_dir=data_dir))
        engines.append(app.state.db_engine)
        workbench = app.state.workbench_service
        store = ManagedCredentialStore(
            backend_preference="windows_credential_manager",
            os_store=vault,
            state_path=data_dir / "db" / "credential_state.json",
        )
        workbench._credential_store = store
        workbench._ai_provider = ProviderRouter(store, transport=httpx.MockTransport(mock_models))
        return workbench

    yield start, vault, requests
    for engine in engines:
        engine.dispose()


@pytest.mark.asyncio
async def test_r4_b3_17_overlapping_updates_preserve_interrupted_instance_intent(
    shared_credential_engines, monkeypatch: pytest.MonkeyPatch,
) -> None:
    start, vault, requests = shared_credential_engines
    first_endpoint = "https://first.example.test"
    second_endpoint = "https://second.example.test"
    first_key = "sk-fixture-first-committed"
    second_key = "sk-fixture-second-uncommitted"
    a = start()
    b = start()

    def provider(endpoint: str, key: str) -> UpsertProviderRequest:
        return UpsertProviderRequest(
            providerId="shared", name="Shared", endpoint=endpoint, defaultModel="mock-novel-v1", apiKey=key,
        )

    a.upsert_provider(provider(first_endpoint, "sk-fixture-original"))
    first_committed = threading.Event()
    second_started = threading.Event()
    second_written = threading.Event()
    finalize_first = a._commit_credential_binding
    write_second = b._put_credential_uncommitted

    def pause_first_after_sqlite_commit(*args, **kwargs):
        first_committed.set()
        assert second_started.wait(5)
        # Before the fix B can write in this window. With serialized updates it waits for A.
        second_written.wait(1)
        return finalize_first(*args, **kwargs)

    def interrupt_second_after_vault_write(ref: str, secret: str) -> None:
        write_second(ref, secret)
        second_written.set()
        raise _SimulatedCrash()

    def update_second() -> None:
        assert first_committed.wait(5)
        second_started.set()
        with pytest.raises(_SimulatedCrash):
            b.upsert_provider(provider(second_endpoint, second_key))

    with monkeypatch.context() as scope:
        scope.setattr(a, "_commit_credential_binding", pause_first_after_sqlite_commit)
        scope.setattr(b, "_put_credential_uncommitted", interrupt_second_after_vault_write)
        await asyncio.gather(
            asyncio.to_thread(a.upsert_provider, provider(first_endpoint, first_key)),
            asyncio.to_thread(update_second),
        )

    assert second_written.is_set()
    assert vault.get_secret("cred:shared") == second_key
    restarted = start()
    blocked = await restarted.validate_provider("shared")
    assert requests == []
    assert blocked.errorCode == "AI_CREDENTIAL_INCONSISTENT"
    restarted.upsert_provider(provider(second_endpoint, second_key))
    assert (await restarted.validate_provider("shared")).ok
    assert requests == [(f"{second_endpoint}/v1/models", f"Bearer {second_key}")]


@pytest.mark.asyncio
async def test_r4_b3_18_live_instance_observes_other_instance_credential_recovery(
    shared_credential_engines, monkeypatch: pytest.MonkeyPatch,
) -> None:
    start, vault, requests = shared_credential_engines
    endpoint = "https://recovery.example.test"
    new_key = "sk-fixture-recovered"
    a = start()
    b = start()
    a.upsert_provider(UpsertProviderRequest(
        providerId="shared", name="Shared", endpoint=endpoint, defaultModel="mock-novel-v1",
        apiKey="sk-fixture-pending-deletion",
    ))

    vault.fail_delete = True
    with pytest.raises(EngineAppError, match="Simulated Win32 delete failure") as failure:
        a.delete_provider_credential("shared")
    assert failure.value.code == "CREDENTIAL_STORE_DELETE_FAILED"
    assert (await a.validate_provider("shared")).errorCode == "AI_CREDENTIAL_PENDING_CLEANUP"
    assert (await b.validate_provider("shared")).errorCode == "AI_CREDENTIAL_PENDING_CLEANUP"
    assert requests == []

    vault.fail_delete = False
    b.rotate_provider_credential("shared", RotateCredentialRequest(apiKey=new_key))
    assert (await b.validate_provider("shared")).ok
    assert (await a.validate_provider("shared")).ok
    assert requests == [(f"{endpoint}/v1/models", f"Bearer {new_key}")] * 2

    def fail_state_write(*args) -> None:
        raise CredentialStoreError("CREDENTIAL_STATE_PERSISTENCE_FAILED", "Simulated state write failure")

    store_a = a._credential_store
    assert isinstance(store_a, ManagedCredentialStore)
    with monkeypatch.context() as scope:
        scope.setattr(store_a, "_save_quarantine_state_locked", fail_state_write)
        scope.setattr(store_a, "_journal_upsert_locked", fail_state_write)
        with pytest.raises(CredentialStoreError):
            store_a.mark_quarantined("cred:shared", "inconsistent")

    requests.clear()
    # Reading the old, unmodified durable state cannot lift the local block.
    assert (await a.validate_provider("shared")).errorCode == "AI_CREDENTIAL_INCONSISTENT"
    assert requests == []
    replacement = "sk-fixture-recovered-after-write-failure"
    b.rotate_provider_credential("shared", RotateCredentialRequest(apiKey=replacement))
    assert (await a.validate_provider("shared")).ok
    assert requests == [(f"{endpoint}/v1/models", f"Bearer {replacement}")]
