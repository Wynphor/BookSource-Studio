"""Native Google Gemini REST v1beta provider adapter (`x-goog-api-key` header, no key in URL query)."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from urllib.parse import quote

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

_GEMINI_VALIDATION_ERROR_MAP: dict[str, str] = {
    "UNAUTHENTICATED": "PROVIDER_AUTH_ERROR",
    "PERMISSION_DENIED": "PROVIDER_AUTH_ERROR",
    "RESOURCE_EXHAUSTED": "PROVIDER_RATE_LIMITED",
    "UNAVAILABLE": "PROVIDER_OVERLOADED",
    "UNIMPLEMENTED": "PROVIDER_LIST_MODELS_UNSUPPORTED",
    "NOT_FOUND": "PROVIDER_LIST_MODELS_UNSUPPORTED",
}

_GEMINI_CALL_ERROR_MAP: dict[str, str] = {
    "UNAUTHENTICATED": "AI_AUTH_ERROR",
    "PERMISSION_DENIED": "AI_AUTH_ERROR",
    "RESOURCE_EXHAUSTED": "AI_RATE_LIMITED",
    "UNAVAILABLE": "AI_PROVIDER_OVERLOADED",
    "INVALID_ARGUMENT": "AI_INVALID_REQUEST",
    "NOT_FOUND": "AI_INVALID_REQUEST",
}


def _normalize_gemini_base(endpoint: str) -> str:
    base = validate_ai_provider_endpoint(endpoint)
    for suffix in ("/v1beta", "/v1"):
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


def _strip_model_prefix(model: str) -> str:
    return model[7:] if model.startswith("models/") else model


def _extract_gemini_text(data: dict[str, Any]) -> str:
    candidates = data.get("candidates") or []
    if not isinstance(candidates, list) or not candidates:
        return ""
    first = candidates[0] if isinstance(candidates[0], dict) else {}
    content = first.get("content") if isinstance(first.get("content"), dict) else {}
    parts = content.get("parts") or []
    texts: list[str] = []
    if isinstance(parts, list):
        for p in parts:
            if isinstance(p, dict) and isinstance(p.get("text"), str):
                texts.append(p["text"])
    return "".join(texts)


class GeminiGenerateContentProvider:
    """Manual Google Gemini REST API provider (`x-goog-api-key`, `v1beta/models/{model}:generateContent`)."""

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
                f"Credential '{config.credentialRef}' is missing; enter or rotate an API key before calling Gemini.",
                field_path="apiKey",
            )
        return secret

    def _headers(self, secret: str) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "x-goog-api-key": secret,
        }

    def _client(self, timeout_seconds: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            transport=self._transport,
            trust_env=False,
        )

    async def list_models(self, config: ProviderConfig) -> list[str]:
        base = _normalize_gemini_base(config.endpoint)
        secret = self._require_secret(config)
        async with self._client(config.timeoutSeconds) as client:
            resp = await client.get(f"{base}/v1beta/models", headers=self._headers(secret))
            resp.raise_for_status()
            if len(resp.content) > MAX_AI_RESPONSE_BYTES:
                raise EngineAppError(
                    502,
                    "AI_RESPONSE_TOO_LARGE",
                    f"Provider model list exceeds maximum allowed {MAX_AI_RESPONSE_BYTES} bytes.",
                )
            payload = resp.json()
            out: list[str] = []
            for item in payload.get("models", []):
                if not isinstance(item, dict) or "name" not in item:
                    continue
                methods = item.get("supportedGenerationMethods")
                if isinstance(methods, list) and "generateContent" not in methods:
                    continue
                out.append(_strip_model_prefix(str(item["name"])))
            return out

    async def validate_connection(self, config: ProviderConfig) -> ConnectionValidationResult:
        try:
            models = await self.list_models(config)
            return ConnectionValidationResult(
                ok=True,
                providerId=config.providerId,
                providerKind="gemini",
                availableModels=models,
                listModelsSupported=True,
                message="Gemini connection verified.",
            )
        except EngineAppError as exc:
            return ConnectionValidationResult(
                ok=False,
                providerId=config.providerId,
                providerKind="gemini",
                listModelsSupported=True,
                errorCode=exc.code,
                message=self.redact(exc.message),
            )
        except httpx.HTTPStatusError as exc:
            code, msg = classify_validation_http_status(
                exc.response, upstream_code_map=_GEMINI_VALIDATION_ERROR_MAP
            )
            logger.warning(
                "Gemini connection rejected status=%s provider=%s code=%s",
                exc.response.status_code,
                config.providerId,
                code,
            )
            return ConnectionValidationResult(
                ok=False,
                providerId=config.providerId,
                providerKind="gemini",
                listModelsSupported=(code != "PROVIDER_LIST_MODELS_UNSUPPORTED"),
                errorCode=code,
                message=self.redact(msg),
            )
        except httpx.TimeoutException:
            return ConnectionValidationResult(
                ok=False,
                providerId=config.providerId,
                providerKind="gemini",
                listModelsSupported=True,
                errorCode="PROVIDER_TIMEOUT",
                message=f"Gemini connection timed out after {config.timeoutSeconds}s.",
            )
        except Exception as exc:
            return ConnectionValidationResult(
                ok=False,
                providerId=config.providerId,
                providerKind="gemini",
                listModelsSupported=True,
                errorCode="PROVIDER_UNREACHABLE",
                message=self.redact(f"Gemini connection failed: {type(exc).__name__}"),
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

    async def _post_generate_content_raw(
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
            base = _normalize_gemini_base(config.endpoint)
            secret = self._require_secret(config)
        except EngineAppError as exc:
            return None, UsageMetrics(), exc.code, self.redact(exc.message)

        clean_model = _strip_model_prefix(model.strip())
        headers = self._headers(secret)
        if extra_headers:
            headers.update(extra_headers)
        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": json.dumps(user_payload, ensure_ascii=False)}],
                }
            ],
            "generationConfig": {
                "temperature": 0,
                "responseMimeType": "application/json",
            },
        }
        url = f"{base}/v1beta/models/{quote(clean_model, safe='')}:generateContent"
        try:
            async with self._client(config.timeoutSeconds) as client:
                resp = await client.post(url, headers=headers, json=body)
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
            logger.warning("Gemini timeout provider=%s model=%s", config.providerId, clean_model)
            return (
                None,
                UsageMetrics(latencyMs=elapsed_ms),
                "AI_TIMEOUT",
                f"Provider request exceeded timeout {config.timeoutSeconds}s.",
            )
        except httpx.HTTPStatusError as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            code, msg = classify_ai_http_status(exc.response, upstream_code_map=_GEMINI_CALL_ERROR_MAP)
            logger.warning("Gemini HTTP error status=%s code=%s provider=%s", exc.response.status_code, code, config.providerId)
            return None, UsageMetrics(latencyMs=elapsed_ms), code, self.redact(msg)
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            logger.warning("Gemini transport error provider=%s err=%s", config.providerId, type(exc).__name__)
            return (
                None,
                UsageMetrics(latencyMs=elapsed_ms),
                "AI_UNREACHABLE",
                self.redact(f"Provider request failed: {type(exc).__name__}"),
            )

        elapsed_ms = int((time.monotonic() - started) * 1000)
        usage_raw = data.get("usageMetadata") or {}
        prompt_tok = int(usage_raw.get("promptTokenCount", 0))
        comp_tok = int(usage_raw.get("candidatesTokenCount", 0))
        total_tok = int(usage_raw.get("totalTokenCount", prompt_tok + comp_tok))
        usage = UsageMetrics(
            promptTokens=prompt_tok,
            completionTokens=comp_tok,
            totalTokens=total_tok,
            latencyMs=elapsed_ms,
        )
        raw_text = _extract_gemini_text(data)
        return raw_text, usage, None, None

    async def review_rules(
        self,
        config: ProviderConfig,
        model: str,
        request: ReviewModelRequest,
    ) -> ReviewModelResponse:
        raw_text, usage, err_code, err_msg = await self._post_generate_content_raw(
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
        raw_text, usage, err_code, err_msg = await self._post_generate_content_raw(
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
        raw_text, usage, err_code, err_msg = await self._post_generate_content_raw(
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
