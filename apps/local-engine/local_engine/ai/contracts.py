"""Manual AI provider contracts, credential boundary, and log redaction."""

from __future__ import annotations

import logging
import re
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from core.repair import RepairPatchOp, ReviewFinding
from core.runner import StageName

AiTaskType = Literal["rule_candidate", "rule_review", "rule_repair"]
ProviderKind = Literal["openai_compatible", "anthropic", "gemini"]


class CredentialStore(Protocol):
    """Port for storing provider secrets outside SQLite and API responses."""

    def put_secret(self, credential_ref: str, secret: str) -> None: ...

    def get_secret(self, credential_ref: str) -> str | None: ...

    def delete_secret(self, credential_ref: str) -> None: ...


class InMemoryCredentialStore:
    """Session-scoped in-memory credential store (P0 / fallback when OS keyring is unused)."""

    def __init__(self) -> None:
        self._secrets: dict[str, str] = {}
        self._seen_secrets: set[str] = set()

    def put_secret(self, credential_ref: str, secret: str) -> None:
        self._secrets[credential_ref] = secret
        if secret:
            self._seen_secrets.add(secret)

    def get_secret(self, credential_ref: str) -> str | None:
        return self._secrets.get(credential_ref)

    def delete_secret(self, credential_ref: str) -> None:
        existing = self._secrets.pop(credential_ref, None)
        if existing:
            self._seen_secrets.add(existing)

    def registered_secrets(self) -> list[str]:
        return [s for s in (set(self._secrets.values()) | self._seen_secrets) if s]


class SecretRedactingFilter(logging.Filter):
    """Logging filter that scrubs registered secrets and bearer/api-key patterns."""

    _PATTERN = re.compile(
        r"(Bearer\s+)[A-Za-z0-9._\-]+"
        r"|((?:x-api-key|x-goog-api-key)\s*[:=]\s*)[A-Za-z0-9._\-]+"
        r"|\bsk-ant-[A-Za-z0-9_\-]{6,}"
        r"|\bsk-[A-Za-z0-9_\-]{6,}"
        r"|\bAIza[A-Za-z0-9_\-]{12,}",
        re.IGNORECASE,
    )

    def __init__(self, credential_store: CredentialStore | InMemoryCredentialStore | None = None) -> None:
        super().__init__()
        self._credential_store = credential_store

    def _mask_match(self, m: re.Match[str]) -> str:
        prefix = m.group(1) or m.group(2) or ""
        return f"{prefix}***REDACTED***"

    def redact(self, text: str) -> str:
        masked = self._PATTERN.sub(self._mask_match, text)
        if self._credential_store is not None:
            reg_fn = getattr(self._credential_store, "registered_secrets", None)
            if callable(reg_fn):
                for secret in sorted(reg_fn(), key=len, reverse=True):
                    if secret and secret in masked:
                        masked = masked.replace(secret, "***REDACTED***")
        return masked

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self.redact(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    self.redact(a) if isinstance(a, str) else a for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: (self.redact(v) if isinstance(v, str) else v)
                    for k, v in record.args.items()
                }
        return True


class ProviderConfig(BaseModel):
    """User-configured manual AI provider metadata (never embeds raw API key)."""

    model_config = ConfigDict(extra="forbid")

    providerId: str
    kind: ProviderKind = "openai_compatible"
    endpoint: str
    defaultModel: str
    credentialRef: str
    timeoutSeconds: float = 10.0


class ProviderKindInfo(BaseModel):
    """Protocol metadata for manually configurable AI providers."""

    model_config = ConfigDict(extra="forbid")

    kind: ProviderKind
    displayName: str
    protocol: str
    authHeader: str
    supportsListModels: bool
    allowManualModel: bool = True
    defaultEndpointHint: str
    notes: str


class ProviderPublicSummary(BaseModel):
    """Safe provider summary returned to API clients without secrets."""

    model_config = ConfigDict(extra="forbid")

    providerId: str
    kind: str
    endpoint: str
    defaultModel: str
    credentialRef: str
    hasCredential: bool


class TaskBinding(BaseModel):
    """Explicit user mapping from an AI task type to a provider and model."""

    model_config = ConfigDict(extra="forbid")

    task: AiTaskType
    providerId: str
    model: str


class TaskBindingRegistry:
    """In-memory unique task -> provider/model binding table."""

    def __init__(self) -> None:
        self._bindings: dict[str, TaskBinding] = {}

    def bind(self, binding: TaskBinding) -> TaskBinding:
        self._bindings[binding.task] = binding
        return binding

    def get(self, task: str) -> TaskBinding | None:
        return self._bindings.get(task)


class UsageMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid")

    promptTokens: int = 0
    completionTokens: int = 0
    totalTokens: int = 0
    latencyMs: int = 0


class ConnectionValidationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    providerId: str
    providerKind: ProviderKind | None = None
    availableModels: list[str] = Field(default_factory=list)
    listModelsSupported: bool = True
    errorCode: str | None = None
    message: str


class GenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task: AiTaskType
    stage: Literal["search", "detail", "toc", "content"]
    pageUrl: str
    htmlSnippet: str
    currentSpec: dict[str, Any] | None = None
    failureContext: str | None = None


class GenerateResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    providerId: str
    model: str
    candidateSpec: dict[str, Any] | None = None
    rationale: str = ""
    uncertainties: list[str] = Field(default_factory=list)
    usage: UsageMetrics = Field(default_factory=UsageMetrics)
    errorCode: str | None = None
    errorMessage: str | None = None
    schemaValid: bool = False


class ReviewModelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task: Literal["rule_review"] = "rule_review"
    affectedStages: list[StageName]
    ruleFields: dict[str, Any]
    failureDiagnostics: list[dict[str, Any]] = Field(default_factory=list)
    sampleSnippets: list[dict[str, Any]] = Field(default_factory=list)
    userNote: str | None = None


class ReviewModelResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    providerId: str
    model: str
    summary: str = ""
    findings: list[ReviewFinding] = Field(default_factory=list)
    suspectedFields: list[str] = Field(default_factory=list)
    rationale: str = ""
    uncertainties: list[str] = Field(default_factory=list)
    usage: UsageMetrics = Field(default_factory=UsageMetrics)
    errorCode: str | None = None
    errorMessage: str | None = None


class RepairModelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task: Literal["rule_repair"] = "rule_repair"
    affectedStages: list[StageName]
    ruleFields: dict[str, Any]
    failureDiagnostics: list[dict[str, Any]] = Field(default_factory=list)
    sampleSnippets: list[dict[str, Any]] = Field(default_factory=list)
    allowedPatchPaths: list[str] = Field(default_factory=list)
    targetAdapters: list[dict[str, Any]] = Field(default_factory=list)
    reviewSummary: str = ""
    reviewFindings: list[dict[str, Any]] = Field(default_factory=list)
    userNote: str | None = None


class RepairModelResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    providerId: str
    model: str
    patches: list[RepairPatchOp] = Field(default_factory=list)
    rationale: str = ""
    uncertainties: list[str] = Field(default_factory=list)
    usage: UsageMetrics = Field(default_factory=UsageMetrics)
    errorCode: str | None = None
    errorMessage: str | None = None


class ProviderAdapter(Protocol):
    async def validate_connection(self, config: ProviderConfig) -> ConnectionValidationResult: ...

    async def list_models(self, config: ProviderConfig) -> list[str]: ...

    async def estimate_usage(self, request: GenerateRequest) -> UsageMetrics: ...

    async def generate(
        self,
        config: ProviderConfig,
        model: str,
        request: GenerateRequest,
    ) -> GenerateResponse: ...
