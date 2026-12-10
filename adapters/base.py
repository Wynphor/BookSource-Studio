"""Adapter capability declarations, diagnostics, and registry."""

from __future__ import annotations

from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from core.source_spec import Diagnostic, SourceSpec


class AdapterCapabilities(BaseModel):
    """Supported capabilities declared by a reader adapter."""

    model_config = ConfigDict(extra="forbid")

    id: str
    displayName: str
    adapterVersion: str
    targetVersions: list[str]
    upstreamRef: str
    contentKinds: list[str]
    selectors: list[str]
    httpMethods: list[str]
    charsets: list[str]
    stages: list[str]
    contentPagination: bool = False
    explore: bool = False
    xpath: bool = False
    jsonpath: bool = False
    regexPostProcess: bool = False
    crossOriginSearch: bool = False
    postFormSearch: bool = False
    gbkGetRequestEncoding: bool = False
    gbkPostRequestEncoding: bool = False
    responseCharsetOverride: bool = False


class AdapterCheckResult(BaseModel):
    """Compatibility check result for a SourceSpec against a target version."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    adapterId: str
    targetVersion: str
    diagnostics: list[Diagnostic] = Field(default_factory=list)
    verificationScope: str | None = None


class ExportArtifact(BaseModel):
    """Deterministic exported reader payload."""

    model_config = ConfigDict(extra="forbid")

    adapterId: str
    adapterVersion: str
    targetVersion: str
    filename: str
    mimeType: str
    content: str
    sha256: str
    warnings: list[Diagnostic] = Field(default_factory=list)


class AdapterExportError(ValueError):
    """Raised when a SourceSpec fails adapter compatibility checks."""

    def __init__(self, check_result: AdapterCheckResult) -> None:
        self.check_result = check_result
        super().__init__(
            f"Adapter '{check_result.adapterId}' rejected SourceSpec for target '{check_result.targetVersion}'."
        )


class ReaderAdapter(Protocol):
    """Contract implemented by each target reader adapter."""

    def capabilities(self) -> AdapterCapabilities: ...

    def check(self, spec: SourceSpec, target_version: str) -> AdapterCheckResult: ...

    def export(self, spec: SourceSpec, target_version: str) -> ExportArtifact: ...


class AdapterRegistry:
    """In-memory registry of independent reader adapters."""

    def __init__(self) -> None:
        self._adapters: dict[str, ReaderAdapter] = {}

    def register(self, adapter: ReaderAdapter) -> None:
        caps = adapter.capabilities()
        self._adapters[caps.id] = adapter

    def get(self, adapter_id: str) -> ReaderAdapter | None:
        return self._adapters.get(adapter_id)

    def list_capabilities(self) -> list[AdapterCapabilities]:
        return [adapter.capabilities() for adapter in self._adapters.values()]


def build_default_registry() -> AdapterRegistry:
    from .code_novel_reader import CodeNovelReaderAdapter
    from .legado3 import Legado3Adapter

    registry = AdapterRegistry()
    registry.register(Legado3Adapter())
    registry.register(CodeNovelReaderAdapter())
    return registry
