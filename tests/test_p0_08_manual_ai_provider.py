"""P0-08: Manual AI provider contract, controlled mock server, credential boundary, and OpenAPI/TS sync."""

from __future__ import annotations

import json
import logging
from io import StringIO
from pathlib import Path

import pytest

from local_engine.ai import (
    GenerateRequest,
    InMemoryCredentialStore,
    MockProviderState,
    OpenAICompatibleMockAdapter,
    ProviderConfig,
    ProviderPublicSummary,
    SecretRedactingFilter,
    TaskBinding,
    TaskBindingRegistry,
    create_mock_provider_app,
)
from local_engine.config import EngineConfig
from local_engine.main import create_app
from tests.helpers import FIXTURES_DIR, REPO_ROOT, find_free_port, run_uvicorn_server


@pytest.mark.asyncio
async def test_p0_08_manual_provider_contract_and_boundaries(tmp_path: Path) -> None:
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    secret_key = "sk-p0-super-secret-mock-key-12345"

    state = MockProviderState(
        expected_api_key=secret_key,
        scenario="valid",
        timeout_delay_seconds=1.2,
        valid_spec_payload=valid_spec,
    )
    mock_app = create_mock_provider_app(state)

    cred_store = InMemoryCredentialStore()
    cred_store.put_secret("cred-mock-1", secret_key)

    # Verify logging filter scrubs secrets
    log_stream = StringIO()
    handler = logging.StreamHandler(log_stream)
    handler.addFilter(SecretRedactingFilter(cred_store))
    ai_logger = logging.getLogger("local_engine.ai.test_redact")
    ai_logger.setLevel(logging.INFO)
    ai_logger.addHandler(handler)
    ai_logger.info("Connecting with header Authorization: Bearer %s and raw %s", secret_key, secret_key)
    logged_output = log_stream.getvalue()
    assert secret_key not in logged_output
    assert "***REDACTED***" in logged_output

    port = find_free_port()
    with run_uvicorn_server(mock_app, host="127.0.0.1", port=port):
        cfg = ProviderConfig(
            providerId="mock-openai",
            endpoint=f"http://127.0.0.1:{port}",
            defaultModel="mock-novel-v1",
            credentialRef="cred-mock-1",
            timeoutSeconds=0.5,
        )
        public_summary = ProviderPublicSummary(
            providerId=cfg.providerId,
            kind=cfg.kind,
            endpoint=cfg.endpoint,
            defaultModel=cfg.defaultModel,
            credentialRef=cfg.credentialRef,
            hasCredential=cred_store.get_secret(cfg.credentialRef) is not None,
        )
        assert secret_key not in public_summary.model_dump_json()

        bindings = TaskBindingRegistry()
        binding = bindings.bind(
            TaskBinding(task="rule_candidate", providerId=cfg.providerId, model="mock-novel-v1")
        )
        assert bindings.get("rule_candidate") == binding

        adapter = OpenAICompatibleMockAdapter(cred_store)

        # 1. Connection check & list models
        conn = await adapter.validate_connection(cfg)
        assert conn.ok is True
        assert "mock-novel-v1" in conn.availableModels

        req = GenerateRequest(
            task=binding.task,
            stage="search",
            pageUrl="https://fixture.example.test/search?q=test",
            htmlSnippet=(FIXTURES_DIR / "novel_site" / "search.html").read_text(encoding="utf-8")[:500],
        )
        est = await adapter.estimate_usage(req)
        assert est.promptTokens > 0

        # 2. Valid structured JSON response
        ok_resp = await adapter.generate(cfg, binding.model, req)
        assert ok_resp.ok is True
        assert ok_resp.schemaValid is True
        assert ok_resp.candidateSpec is not None
        assert ok_resp.usage.totalTokens == 205

        # 3. Invalid JSON response
        bad_json_resp = await adapter.generate(
            cfg, binding.model, req, extra_headers={"x-mock-scenario": "invalid_json"}
        )
        assert bad_json_resp.ok is False
        assert bad_json_resp.errorCode == "AI_INVALID_JSON"

        # 4. Invalid schema response
        bad_schema_resp = await adapter.generate(
            cfg, binding.model, req, extra_headers={"x-mock-scenario": "invalid_schema"}
        )
        assert bad_schema_resp.ok is False
        assert bad_schema_resp.errorCode == "AI_INVALID_SCHEMA"
        assert bad_schema_resp.schemaValid is False

        # 5. Timeout handling
        timeout_resp = await adapter.generate(
            cfg, binding.model, req, extra_headers={"x-mock-scenario": "timeout"}
        )
        assert timeout_resp.ok is False
        assert timeout_resp.errorCode == "AI_TIMEOUT"


def test_p0_08_openapi_and_generated_ts_contracts_in_sync(tmp_path: Path) -> None:
    app = create_app(EngineConfig(data_dir=tmp_path / "openapi-check"))
    openapi_path = REPO_ROOT / "packages" / "api-contracts" / "openapi.json"
    dts_path = REPO_ROOT / "packages" / "api-contracts" / "src" / "generated" / "openapi.d.ts"

    assert openapi_path.is_file()
    assert dts_path.is_file()
    assert json.loads(openapi_path.read_text(encoding="utf-8")) == app.openapi()

    dts_text = dts_path.read_text(encoding="utf-8")
    for schema_name in ("HealthResponse", "SessionTokenResponse", "CapabilitiesResponse", "PreviewRuleRequest", "ApiErrorEnvelope"):
        assert schema_name in dts_text
