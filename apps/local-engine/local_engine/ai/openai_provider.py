"""Real OpenAI-compatible HTTP provider adapter for manual AI tasks."""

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


def _normalize_openai_base(endpoint: str) -> str:
    base = validate_ai_provider_endpoint(endpoint)
    return base[:-3] if base.endswith("/v1") else base


class OpenAICompatibleProvider:
    """Manual OpenAI-compatible provider using CredentialStore secrets outside SQLite."""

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
                f"Credential '{config.credentialRef}' is missing; enter or rotate an API key before calling provider.",
                field_path="apiKey",
            )
        return secret

    def _headers(self, secret: str) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {secret}",
        }

    def _client(self, timeout_seconds: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            transport=self._transport,
            trust_env=False,
        )

    async def list_models(self, config: ProviderConfig) -> list[str]:
        base = _normalize_openai_base(config.endpoint)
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
                providerKind="openai_compatible",
                availableModels=models,
                listModelsSupported=True,
                message="Provider connection verified.",
            )
        except EngineAppError as exc:
            return ConnectionValidationResult(
                ok=False,
                providerId=config.providerId,
                providerKind="openai_compatible",
                listModelsSupported=True,
                errorCode=exc.code,
                message=self.redact(exc.message),
            )
        except httpx.HTTPStatusError as exc:
            code, msg = classify_validation_http_status(exc.response)
            logger.warning(
                "Provider connection rejected status=%s provider=%s kind=openai_compatible code=%s",
                exc.response.status_code,
                config.providerId,
                code,
            )
            return ConnectionValidationResult(
                ok=False,
                providerId=config.providerId,
                providerKind="openai_compatible",
                listModelsSupported=(code != "PROVIDER_LIST_MODELS_UNSUPPORTED"),
                errorCode=code,
                message=self.redact(msg),
            )
        except httpx.TimeoutException:
            return ConnectionValidationResult(
                ok=False,
                providerId=config.providerId,
                providerKind="openai_compatible",
                listModelsSupported=True,
                errorCode="PROVIDER_TIMEOUT",
                message=f"Provider connection timed out after {config.timeoutSeconds}s.",
            )
        except Exception as exc:
            return ConnectionValidationResult(
                ok=False,
                providerId=config.providerId,
                providerKind="openai_compatible",
                listModelsSupported=True,
                errorCode="PROVIDER_UNREACHABLE",
                message=self.redact(f"Provider connection failed: {type(exc).__name__}"),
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

    async def _post_chat_raw(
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
            base = _normalize_openai_base(config.endpoint)
            secret = self._require_secret(config)
        except EngineAppError as exc:
            return None, UsageMetrics(), exc.code, self.redact(exc.message)

        headers = self._headers(secret)
        if extra_headers:
            headers.update(extra_headers)
        body: dict[str, Any] = {
            "model": model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
            ],
        }
        try:
            async with self._client(config.timeoutSeconds) as client:
                resp = await client.post(f"{base}/v1/chat/completions", headers=headers, json=body)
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
            logger.warning("AI call timeout provider=%s model=%s", config.providerId, model)
            return (
                None,
                UsageMetrics(latencyMs=elapsed_ms),
                "AI_TIMEOUT",
                f"Provider request exceeded timeout {config.timeoutSeconds}s.",
            )
        except httpx.HTTPStatusError as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            code, msg = classify_ai_http_status(exc.response)
            logger.warning("AI call HTTP error status=%s code=%s provider=%s", exc.response.status_code, code, config.providerId)
            return None, UsageMetrics(latencyMs=elapsed_ms), code, self.redact(msg)
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            logger.warning("AI call transport error provider=%s err=%s", config.providerId, type(exc).__name__)
            return (
                None,
                UsageMetrics(latencyMs=elapsed_ms),
                "AI_UNREACHABLE",
                self.redact(f"Provider request failed: {type(exc).__name__}"),
            )

        elapsed_ms = int((time.monotonic() - started) * 1000)
        usage_raw = data.get("usage") or {}
        usage = UsageMetrics(
            promptTokens=int(usage_raw.get("prompt_tokens", 0)),
            completionTokens=int(usage_raw.get("completion_tokens", 0)),
            totalTokens=int(usage_raw.get("total_tokens", 0)),
            latencyMs=elapsed_ms,
        )
        choices = data.get("choices") or []
        raw_text = ""
        if isinstance(choices, list) and choices:
            msg = choices[0].get("message") if isinstance(choices[0], dict) else {}
            if isinstance(msg, dict):
                raw_text = str(msg.get("content", ""))
        return raw_text, usage, None, None

    async def review_rules(
        self,
        config: ProviderConfig,
        model: str,
        request: ReviewModelRequest,
    ) -> ReviewModelResponse:
        raw_text, usage, err_code, err_msg = await self._post_chat_raw(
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
        raw_text, usage, err_code, err_msg = await self._post_chat_raw(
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
        raw_text, usage, err_code, err_msg = await self._post_chat_raw(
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
