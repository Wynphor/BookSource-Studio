"""P0-06: Legado 3 deterministic export, golden snapshot, and second format mapping research."""

from __future__ import annotations

import json
from urllib.parse import quote

import pytest

from adapters.legado3 import LEGADO_UPSTREAM_REF, AdapterExportError, Legado3Adapter
from core.source_spec import validate_source
from tests.helpers import FIXTURES_DIR, REPO_ROOT


def test_p0_06_legado_export_matches_golden_and_semantics() -> None:
    raw_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    spec = validate_source(raw_spec).spec
    assert spec is not None

    adapter = Legado3Adapter()
    caps = adapter.capabilities()
    assert caps.id == "legado-3"
    assert caps.targetVersions == ["3.26101819"]
    assert LEGADO_UPSTREAM_REF == caps.upstreamRef

    artifact_a = adapter.export(spec, "3.26101819")
    artifact_b = adapter.export(spec, "3.26101819")
    assert artifact_a.sha256 == artifact_b.sha256
    assert artifact_a.content == artifact_b.content

    golden_text = (FIXTURES_DIR / "golden" / "legado-3-sample.json").read_text(encoding="utf-8")
    assert artifact_a.content == golden_text

    parsed = json.loads(artifact_a.content)
    assert isinstance(parsed, list) and len(parsed) == 1
    book_source = parsed[0]
    assert book_source["bookSourceType"] == 0
    assert book_source["bookSourceUrl"] == "https://fixture.example.test"
    assert book_source["searchUrl"] == "https://fixture.example.test/search?q={{key}}"

    # Search keyword UTF-8 simulation check (Legado AnalyzeUrl.kt encodes {{key}} once with UTF-8)
    legado_rendered = book_source["searchUrl"].replace("{{key}}", quote("星海", encoding="utf-8", safe=""))
    assert legado_rendered == "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7"

    # scope == 'self' rules must map to Mode.Default ('text', 'href'), never '@css:@text'
    assert book_source["ruleToc"]["chapterList"] == "@css:#chapter-list > li > a"
    assert book_source["ruleToc"]["chapterName"] == "text"
    assert book_source["ruleToc"]["chapterUrl"] == "href"

    # Optional field omission warning vs blocking error on unverified/unsupported target versions
    for unsupported in ("3.x", "2.0"):
        with pytest.raises(AdapterExportError) as exc_ver:
            adapter.export(spec, unsupported)
        assert exc_ver.value.check_result.diagnostics[0].code == "UNSUPPORTED_TARGET_VERSION"


def test_p0_06_second_format_research_exists() -> None:
    research_doc = REPO_ROOT / "adapters" / "second_format_research.md"
    assert research_doc.is_file()
    text = research_doc.read_text(encoding="utf-8")
    assert "code-novel-reader" in text
    assert "7d8215c7fdc539a0939420eff8dabf6aca9769b5" in text
    assert "detail.tocUrl" in text
    assert "chapter.titleSelector" in text
