"""Protocol-dispatching router across supported manual AI provider adapters."""

from __future__ import annotations

from typing import Any

import httpx

from .anthropic_provider import AnthropicMessagesProvider
from .common import estimate_generate_usage, estimate_repair_usage, install_secret_redaction_filter
from .contracts import (
    ConnectionValidationResult,
    CredentialStore,
    GenerateRequest,
    GenerateResponse,
    ProviderConfig,
    ProviderKind,
    ProviderKindInfo,
    RepairModelRequest,
    RepairModelResponse,
    ReviewModelRequest,
    ReviewModelResponse,
    UsageMetrics,
)
from .gemini_provider import GeminiGenerateContentProvider
from .openai_provider import OpenAICompatibleProvider

PROVIDER_KIND_CATALOG: tuple[ProviderKindInfo, ...] = (
    ProviderKindInfo(
        kind="openai_compatible",
        displayName="OpenAI Compatible",
        protocol="OpenAI Chat Completions (/v1/models, /v1/chat/completions)",
        authHeader="Authorization: Bearer <apiKey>",
        supportsListModels=True,
        allowManualModel=True,
        defaultEndpointHint="https://api.openai.com",
        notes="支持 GET /v1/models 列举模型；部分第三方兼容网关若未实现 /v1/models 将提示并允许直接手填模型名。",
    ),
    ProviderKindInfo(
        kind="anthropic",
        displayName="Anthropic (Messages API)",
        protocol="Anthropic Messages (/v1/models, /v1/messages)",
        authHeader="x-api-key + anthropic-version: 2023-06-01",
        supportsListModels=True,
        allowManualModel=True,
        defaultEndpointHint="https://api.anthropic.com",
        notes="原生 Claude 协议；支持 GET /v1/models 列举模型，兼容代理未开放模型列表时保留手填模型名。",
    ),
    ProviderKindInfo(
        kind="gemini",
        displayName="Google Gemini (v1beta)",
        protocol="Gemini REST (/v1beta/models, :generateContent)",
        authHeader="x-goog-api-key header (never query param)",
        supportsListModels=True,
        allowManualModel=True,
        defaultEndpointHint="https://generativelanguage.googleapis.com",
        notes="原生 Gemini REST 协议；自动过滤支持 generateContent 的模型并剥离 'models/' 前缀，同时支持手填模型名。",
    ),
)

_PROVIDER_INFO_BY_KIND: dict[ProviderKind, ProviderKindInfo] = {info.kind: info for info in PROVIDER_KIND_CATALOG}


def describe_provider_kinds() -> list[ProviderKindInfo]:
    return [info.model_copy() for info in PROVIDER_KIND_CATALOG]


def provider_supports_list_models(kind: ProviderKind | str) -> bool:
    info = _PROVIDER_INFO_BY_KIND.get(kind)  # type: ignore[arg-type]
    return bool(info.supportsListModels) if info is not None else False


class ProviderRouter:
    """Dispatches AI calls to native protocol adapters based on ProviderConfig.kind."""

    def __init__(
        self,
        credential_store: CredentialStore,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._credential_store = credential_store
        self._redactor = install_secret_redaction_filter(credential_store)
        self._adapters: dict[ProviderKind, Any] = {
            "openai_compatible": OpenAICompatibleProvider(credential_store, transport=transport),
            "anthropic": AnthropicMessagesProvider(credential_store, transport=transport),
            "gemini": GeminiGenerateContentProvider(credential_store, transport=transport),
        }

    def redact(self, text: str) -> str:
        return self._redactor.redact(text)

    def _adapter_for(self, kind: ProviderKind | str) -> Any:
        adapter = self._adapters.get(kind)  # type: ignore[arg-type]
        if adapter is None:
            raise ValueError(f"Unsupported AI provider kind '{kind}'.")
        return adapter

    async def list_models(self, config: ProviderConfig) -> list[str]:
        return await self._adapter_for(config.kind).list_models(config)

    async def validate_connection(self, config: ProviderConfig) -> ConnectionValidationResult:
        return await self._adapter_for(config.kind).validate_connection(config)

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

    async def generate(
        self,
        config: ProviderConfig,
        model: str,
        request: GenerateRequest,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> GenerateResponse:
        return await self._adapter_for(config.kind).generate(
            config, model, request, extra_headers=extra_headers
        )

    async def review_rules(
        self,
        config: ProviderConfig,
        model: str,
        request: ReviewModelRequest,
    ) -> ReviewModelResponse:
        return await self._adapter_for(config.kind).review_rules(config, model, request)

    async def repair_rules(
        self,
        config: ProviderConfig,
        model: str,
        request: RepairModelRequest,
    ) -> RepairModelResponse:
        return await self._adapter_for(config.kind).repair_rules(config, model, request)
