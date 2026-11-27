"""Manual AI Provider contracts, credential boundary, and controlled mock service."""

from .contracts import (
    AiTaskType,
    ConnectionValidationResult,
    CredentialStore,
    GenerateRequest,
    GenerateResponse,
    InMemoryCredentialStore,
    ProviderAdapter,
    ProviderConfig,
    ProviderPublicSummary,
    RepairModelRequest,
    RepairModelResponse,
    ReviewModelRequest,
    ReviewModelResponse,
    SecretRedactingFilter,
    TaskBinding,
    TaskBindingRegistry,
    UsageMetrics,
)
from .mock_provider import (
    MockProviderState,
    OpenAICompatibleMockAdapter,
    create_mock_provider_app,
)
from .openai_provider import OpenAICompatibleProvider, install_secret_redaction_filter

__all__ = [
    "AiTaskType",
    "ConnectionValidationResult",
    "CredentialStore",
    "GenerateRequest",
    "GenerateResponse",
    "InMemoryCredentialStore",
    "MockProviderState",
    "OpenAICompatibleMockAdapter",
    "OpenAICompatibleProvider",
    "ProviderAdapter",
    "ProviderConfig",
    "ProviderPublicSummary",
    "RepairModelRequest",
    "RepairModelResponse",
    "ReviewModelRequest",
    "ReviewModelResponse",
    "SecretRedactingFilter",
    "TaskBinding",
    "TaskBindingRegistry",
    "UsageMetrics",
    "create_mock_provider_app",
    "install_secret_redaction_filter",
]
