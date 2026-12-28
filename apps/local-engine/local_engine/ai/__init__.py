"""Manual AI Provider contracts, OS credential boundary, and multi-protocol adapters."""

from .anthropic_provider import AnthropicMessagesProvider
from .common import install_secret_redaction_filter
from .contracts import (
    AiTaskType,
    ConnectionValidationResult,
    CredentialStore,
    GenerateRequest,
    GenerateResponse,
    InMemoryCredentialStore,
    ProviderAdapter,
    ProviderConfig,
    ProviderKind,
    ProviderKindInfo,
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
from .credentials import (
    CredentialBackendPreference,
    CredentialStoreError,
    CredentialStoreMode,
    CredentialStoreStatus,
    ManagedCredentialStore,
    WindowsCredentialManagerStore,
)
from .gemini_provider import GeminiGenerateContentProvider
from .mock_provider import (
    MockProviderState,
    OpenAICompatibleMockAdapter,
    create_mock_anthropic_app,
    create_mock_gemini_app,
    create_mock_provider_app,
)
from .openai_provider import OpenAICompatibleProvider
from .router import ProviderRouter, describe_provider_kinds, provider_supports_list_models

__all__ = [
    "AiTaskType",
    "AnthropicMessagesProvider",
    "ConnectionValidationResult",
    "CredentialBackendPreference",
    "CredentialStore",
    "CredentialStoreError",
    "CredentialStoreMode",
    "CredentialStoreStatus",
    "GeminiGenerateContentProvider",
    "GenerateRequest",
    "GenerateResponse",
    "InMemoryCredentialStore",
    "ManagedCredentialStore",
    "MockProviderState",
    "OpenAICompatibleMockAdapter",
    "OpenAICompatibleProvider",
    "ProviderAdapter",
    "ProviderConfig",
    "ProviderKind",
    "ProviderKindInfo",
    "ProviderPublicSummary",
    "ProviderRouter",
    "RepairModelRequest",
    "RepairModelResponse",
    "ReviewModelRequest",
    "ReviewModelResponse",
    "SecretRedactingFilter",
    "TaskBinding",
    "TaskBindingRegistry",
    "UsageMetrics",
    "WindowsCredentialManagerStore",
    "create_mock_anthropic_app",
    "create_mock_gemini_app",
    "create_mock_provider_app",
    "describe_provider_kinds",
    "install_secret_redaction_filter",
    "provider_supports_list_models",
]
