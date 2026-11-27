"""Reader adapter contracts and registry."""

from .base import (
    AdapterCapabilities,
    AdapterCheckResult,
    AdapterExportError,
    AdapterRegistry,
    ExportArtifact,
    ReaderAdapter,
    build_default_registry,
)
from .code_novel_reader import CODE_NOVEL_UPSTREAM_REF, CodeNovelReaderAdapter
from .legado3 import LEGADO_UPSTREAM_REF, Legado3Adapter

__all__ = [
    "AdapterCapabilities",
    "AdapterCheckResult",
    "AdapterExportError",
    "AdapterRegistry",
    "CODE_NOVEL_UPSTREAM_REF",
    "CodeNovelReaderAdapter",
    "ExportArtifact",
    "LEGADO_UPSTREAM_REF",
    "Legado3Adapter",
    "ReaderAdapter",
    "build_default_registry",
]
