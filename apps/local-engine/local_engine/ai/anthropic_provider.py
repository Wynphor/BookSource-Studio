"""Native Anthropic Messages API provider adapter (`x-api-key`, `anthropic-version`, `/v1/messages`)."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx

from ..security import EngineAppError, validate_ai_provider_endpoint
from .common import (
    MAX_AI_RESPONSE_BYTES,
    SYSTEM_PROMPT_GENERATE,
    SYSTEM_PROMPT_REPAIR,
    SYSTEM_PROMPT_REVIEW,
    build_generate_response,
    build_repair_response,
    build_review_response,
    classify_ai_http_status,
    classify_validation_http_status,
    estimate_generate_usage,
    estimate_repair_usage,
    install_secret_redaction_filter,
    logger,
    parse_json_object,
)
from .contracts import (
    ConnectionValidationResult,
    CredentialStore,
    GenerateRequest,
    GenerateResponse,
    ProviderConfig,
    RepairModelRequest,
    RepairModelResponse,
    ReviewModelRequest,
    ReviewModelResponse,
    UsageMetrics,
)

ANTHROPIC_API_VERSION = "2023-06-01"
ANTHROPIC_MAX_TOKENS = 4096

_ANTHROPIC_VALIDATION_ERROR_MAP: dict[str, str] = {
    "authentication_error": "PROVIDER_AUTH_ERROR",
    "permission_error": "PROVIDER_AUTH_ERROR",
    "rate_limit_error": "PROVIDER_RATE_LIMITED",
    "overloaded_error": "PROVIDER_OVERLOADED",
    "not_found_error": "PROVIDER_LIST_MODELS_UNSUPPORTED",
}

_ANTHROPIC_CALL_ERROR_MAP: dict[str, str] = {
    "authentication_error": "AI_AUTH_ERROR",
    "permission_error": "AI_AUTH_ERROR",
    "rate_limit_error": "AI_RATE_LIMITED",
    "overloaded_error": "AI_PROVIDER_OVERLOADED",
    "invalid_request_error": "AI_INVALID_REQUEST",
    "not_found_error": "AI_INVALID_REQUEST",
    "request_too_large": "AI_INVALID_REQUEST",
}


def _normalize_anthropic_base(endpoint: str) -> str:
    base = validate_ai_provider_endpoint(endpoint)
    return base[:-3] if base.endswith("/v1") else base


def _extract_anthropic_text(data: dict[str, Any]) -> str:
    blocks = data.get("content") or []
    parts: list[str] = []
    if isinstance(blocks, list):
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
    return "".join(parts)


class AnthropicMessagesProvider:
    """Manual native Anthropic Messages API provider (`x-api-key` + `anthropic-version: 2023-06-01`)."""

    def __init__(
        self,
        credential_store: CredentialStore,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._credential_store = credential_store
        self._transport = transport
        self._redactor = install_secret_redaction_filter(credential_store)

    def redact(self, text: str) -> str:
        return self._redactor.redact(text)

    def _require_secret(self, config: ProviderConfig) -> str:
        secret = self._credential_store.get_secret(config.credentialRef)
        if not secret:
            raise EngineAppError(
                422,
                "AI_CREDENTIAL_MISSING",
                f"Credential '{config.credentialRef}' is missing; enter or rotate an API key before calling Anthropic.",
                field_path="apiKey",
            )
        return secret

    def _headers(self, secret: str) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "x-api-key": secret,
            "anthropic-version": ANTHROPIC_API_VERSION,
        }

    def _client(self, timeout_seconds: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            transport=self._transport,
            trust_env=False,
        )

    async def list_models(self, config: ProviderConfig) -> list[str]:
        base = _normalize_anthropic_base(config.endpoint)
        secret = self._require_secret(config)
        async with self._client(config.timeoutSeconds) as client:
            resp = await client.get(f"{base}/v1/models", headers=self._headers(secret))
            resp.raise_for_status()
            if len(resp.content) > MAX_AI_RESPONSE_BYTES:
                raise EngineAppError(
                    502,
                    "AI_RESPONSE_TOO_LARGE",
                    f"Provider model list exceeds maximum allowed {MAX_AI_RESPONSE_BYTES} bytes.",
                )
            payload = resp.json()
            return [str(item["id"]) for item in payload.get("data", []) if isinstance(item, dict) and "id" in item]

    async def validate_connection(self, config: ProviderConfig) -> ConnectionValidationResult:
        try:
            models = await self.list_models(config)
            return ConnectionValidationResult(
                ok=True,
                providerId=config.providerId,
                providerKind="anthropic",
                availableModels=models,
                listModelsSupported=True,
                message="Anthropic connection verified.",
            )
        except EngineAppError as exc:
            return ConnectionValidationResult(
                ok=False,
                providerId=config.providerId,
                providerKind="anthropic",
                listModelsSupported=True,
                errorCode=exc.code,
                message=self.redact(exc.message),
            )
        except httpx.HTTPStatusError as exc:
            code, msg = classify_validation_http_status(
                exc.response, upstream_code_map=_ANTHROPIC_VALIDATION_ERROR_MAP
            )
            logger.warning(
                "Anthropic connection rejected status=%s provider=%s code=%s",
                exc.response.status_code,
                config.providerId,
                code,
            )
            return ConnectionValidationResult(
                ok=False,
                providerId=config.providerId,
                providerKind="anthropic",
                listModelsSupported=(code != "PROVIDER_LIST_MODELS_UNSUPPORTED"),
                errorCode=code,
                message=self.redact(msg),
            )
        except httpx.TimeoutException:
            return ConnectionValidationResult(
                ok=False,
                providerId=config.providerId,
                providerKind="anthropic",
                listModelsSupported=True,
                errorCode="PROVIDER_TIMEOUT",
                message=f"Anthropic connection timed out after {config.timeoutSeconds}s.",
            )
        except Exception as exc:
            return ConnectionValidationResult(
                ok=False,
                providerId=config.providerId,
                providerKind="anthropic",
                listModelsSupported=True,
                errorCode="PROVIDER_UNREACHABLE",
                message=self.redact(f"Anthropic connection failed: {type(exc).__name__}"),
            )

    async def estimate_usage(self, request: GenerateRequest) -> UsageMetrics:
        return estimate_generate_usage(request)

    async def estimate_repair_usage(
        self,
        *,
        rule_fields: dict[str, Any],
        failure_diagnostics: list[Any],
        sample_snippets: list[Any],
        extra_text: str | None = None,
    ) -> UsageMetrics:
        return estimate_repair_usage(
            rule_fields=rule_fields,
            failure_diagnostics=failure_diagnostics,
            sample_snippets=sample_snippets,
            extra_text=extra_text,
        )

    async def _post_messages_raw(
        self,
        config: ProviderConfig,
        model: str,
        *,
        system_prompt: str,
        user_payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[str | None, UsageMetrics, str | None, str | None]:
        started = time.monotonic()
        try:
            base = _normalize_anthropic_base(config.endpoint)
            secret = self._require_secret(config)
        except EngineAppError as exc:
            return None, UsageMetrics(), exc.code, self.redact(exc.message)

        headers = self._headers(secret)
        if extra_headers:
            headers.update(extra_headers)
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": ANTHROPIC_MAX_TOKENS,
            "temperature": 0,
            "system": system_prompt,
            "messages": [
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
            ],
        }
        try:
            async with self._client(config.timeoutSeconds) as client:
                resp = await client.post(f"{base}/v1/messages", headers=headers, json=body)
                resp.raise_for_status()
                if len(resp.content) > MAX_AI_RESPONSE_BYTES:
                    elapsed_ms = int((time.monotonic() - started) * 1000)
                    return (
                        None,
                        UsageMetrics(latencyMs=elapsed_ms),
                        "AI_RESPONSE_TOO_LARGE",
                        f"Provider response exceeds maximum allowed {MAX_AI_RESPONSE_BYTES} bytes.",
                    )
                data = resp.json()
        except asyncio.CancelledError:
            raise
        except httpx.TimeoutException:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            logger.warning("Anthropic timeout provider=%s model=%s", config.providerId, model)
            return (
                None,
                UsageMetrics(latencyMs=elapsed_ms),
                "AI_TIMEOUT",
                f"Provider request exceeded timeout {config.timeoutSeconds}s.",
            )
        except httpx.HTTPStatusError as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            code, msg = classify_ai_http_status(exc.response, upstream_code_map=_ANTHROPIC_CALL_ERROR_MAP)
            logger.warning("Anthropic HTTP error status=%s code=%s provider=%s", exc.response.status_code, code, config.providerId)
            return None, UsageMetrics(latencyMs=elapsed_ms), code, self.redact(msg)
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            logger.warning("Anthropic transport error provider=%s err=%s", config.providerId, type(exc).__name__)
            return (
                None,
                UsageMetrics(latencyMs=elapsed_ms),
                "AI_UNREACHABLE",
                self.redact(f"Provider request failed: {type(exc).__name__}"),
            )

        elapsed_ms = int((time.monotonic() - started) * 1000)
        usage_raw = data.get("usage") or {}
        in_tok = int(usage_raw.get("input_tokens", 0))
        out_tok = int(usage_raw.get("output_tokens", 0))
        usage = UsageMetrics(
            promptTokens=in_tok,
            completionTokens=out_tok,
            totalTokens=in_tok + out_tok,
            latencyMs=elapsed_ms,
        )
        raw_text = _extract_anthropic_text(data)
        return raw_text, usage, None, None

    async def review_rules(
        self,
        config: ProviderConfig,
        model: str,
        request: ReviewModelRequest,
    ) -> ReviewModelResponse:
        raw_text, usage, err_code, err_msg = await self._post_messages_raw(
            config,
            model,
            system_prompt=SYSTEM_PROMPT_REVIEW,
            user_payload=request.model_dump(mode="json"),
        )
        if err_code is not None or raw_text is None:
            return ReviewModelResponse(
                ok=False,
                providerId=config.providerId,
                model=model,
                usage=usage,
                errorCode=err_code,
                errorMessage=err_msg,
            )
        parsed, j_code, j_msg = parse_json_object(raw_text)
        if j_code is not None or parsed is None:
            return ReviewModelResponse(
                ok=False,
                providerId=config.providerId,
                model=model,
                usage=usage,
                errorCode=j_code,
                errorMessage=j_msg,
            )
        return build_review_response(config, model, parsed, usage)

    async def repair_rules(
        self,
        config: ProviderConfig,
        model: str,
        request: RepairModelRequest,
    ) -> RepairModelResponse:
        raw_text, usage, err_code, err_msg = await self._post_messages_raw(
            config,
            model,
            system_prompt=SYSTEM_PROMPT_REPAIR,
            user_payload=request.model_dump(mode="json"),
        )
        if err_code is not None or raw_text is None:
            return RepairModelResponse(
                ok=False,
                providerId=config.providerId,
                model=model,
                usage=usage,
                errorCode=err_code,
                errorMessage=err_msg,
            )
        parsed, j_code, j_msg = parse_json_object(raw_text)
        if j_code is not None or parsed is None:
            return RepairModelResponse(
                ok=False,
                providerId=config.providerId,
                model=model,
                usage=usage,
                errorCode=j_code,
                errorMessage=j_msg,
            )
        return build_repair_response(config, model, parsed, usage)

    async def generate(
        self,
        config: ProviderConfig,
        model: str,
        request: GenerateRequest,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> GenerateResponse:
        raw_text, usage, err_code, err_msg = await self._post_messages_raw(
            config,
            model,
            system_prompt=SYSTEM_PROMPT_GENERATE,
            user_payload=request.model_dump(mode="json"),
            extra_headers=extra_headers,
        )
        if err_code is not None or raw_text is None:
            return GenerateResponse(
                ok=False,
                providerId=config.providerId,
                model=model,
                usage=usage,
                errorCode=err_code,
                errorMessage=err_msg,
            )
        return build_generate_response(config, model, raw_text, usage)
