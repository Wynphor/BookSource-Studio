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
from .legado3 import LEGADO_UPSTREAM_REF, Legado3Adapter

__all__ = [
    "AdapterCapabilities",
    "AdapterCheckResult",
    "AdapterExportError",
    "AdapterRegistry",
    "ExportArtifact",
    "LEGADO_UPSTREAM_REF",
    "Legado3Adapter",
    "ReaderAdapter",
    "build_default_registry",
]
