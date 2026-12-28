"""P0-06: Legado 3 deterministic export, golden snapshot, and second format mapping research."""

from __future__ import annotations

import json
from urllib.parse import quote

import pytest

from adapters.legado3 import LEGADO_UPSTREAM_REF, AdapterExportError, Legado3Adapter
from adapters.code_novel_reader import CodeNovelReaderAdapter
from core.heuristics import suggest_full_spec
from core.runner import PageSample, test_stage as run_stage
from core.source_spec import validate_source
from tests.helpers import FIXTURES_DIR, REPO_ROOT


def test_reader_toc_and_login_export_with_sample_only_verification() -> None:
    raw = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    base = raw["baseUrl"]
    raw["loginUrl"] = base + "/login"
    toc_url = base + "/book/1001/toc"
    chapters = '<ul id="chapter-list"><li><a href="/chapter/1">第一章</a></li></ul>'
    first = PageSample(
        pageUrl=toc_url,
        stage="toc",
        html=chapters + '<a href="?page=2#catalog">下一页</a>',
    )
    suggested = suggest_full_spec(
        {"toc": first}, base_url=base, name=raw["name"], spec_id=raw["id"], base_spec=raw,
    )
    spec = validate_source(suggested["candidateSpec"]).spec
    assert spec is not None and spec.loginUrl == raw["loginUrl"]
    assert spec.toc.nextPageUrl is not None
    assert spec.toc.nextPageUrl.effective_rule_type() == "xpath"
    first_run = run_stage(spec, "toc", first)
    assert first_run.ok and any(d.code == "TOC_NEXT_PAGE_NOT_REPLAYED" for d in first_run.diagnostics)
    last = PageSample(pageUrl=toc_url + "?page=2", stage="toc",
                      html=chapters + '<a href="?page=1">上一页</a>')
    last_run = run_stage(spec, "toc", last)
    assert last_run.ok and not any(d.fieldPath == "toc.nextPageUrl" for d in last_run.diagnostics)

    adapter = Legado3Adapter()
    exported = json.loads(adapter.export(spec, toc_sample=first).content)[0]
    next_toc = exported["ruleToc"]["nextTocUrl"]
    encoded_rule = next_toc.split("java.getString(", 1)[1].split(");", 1)[0]
    assert json.loads(encoded_rule).startswith("@XPath:")
    assert "String(baseUrl).split(/[?#]/)[0] + link" in next_toc
    assert exported["enabledCookieJar"] is True and exported["loginUrl"] == base + "/login"
    extension_check = CodeNovelReaderAdapter().check(spec)
    assert not extension_check.ok
    assert {"ADAPTER_TOC_PAGINATION_UNSUPPORTED", "ADAPTER_READER_LOGIN_UNSUPPORTED"} <= {
        diagnostic.code for diagnostic in extension_check.diagnostics
    }

    for href in ("?page=2", base + "/chapter/1", "https://other.example.test/toc"):
        unsafe = PageSample(pageUrl=last.pageUrl, stage="toc", html=chapters + f'<a href="{href}">下一页</a>')
        assert not run_stage(spec, "toc", unsafe).ok
        assert not adapter.check(spec, toc_sample=unsafe).ok
    duplicate = PageSample(pageUrl=toc_url, stage="toc",
                           html=chapters + '<a href="?page=2">下一页</a><a href="?page=3">下一页</a>')
    assert not adapter.check(spec, toc_sample=duplicate).ok
    for url in ("https://other.example.test/login", base + "/login?token=example"):
        assert not validate_source({**raw, "loginUrl": url}).valid

    content = PageSample(
        pageUrl=base + "/chapter/1",
        stage="content",
        inputKind="playwright",
        html=(FIXTURES_DIR / "novel_site" / "chapter1.html").read_text(encoding="utf-8"),
    )
    replay = run_stage(spec, "content", content)
    assert replay.ok
    assert {"DYNAMIC_SAMPLE_REPLAY_ONLY", "READER_LOGIN_REPLAY_ONLY"} <= {d.code for d in replay.diagnostics}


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


@pytest.mark.parametrize("site_charset, search_charset", [(None, "gbk"), ("gbk", "utf-8"), ("gbk", None)])
def test_legado_binary_response_decoding_covers_only_configured_stages(site_charset, search_charset) -> None:
    spec_data = json.loads((FIXTURES_DIR / "specs" / "valid_novel_paginated_v1.json").read_text(encoding="utf-8"))
    spec_data["responseCharset"] = site_charset
    spec_data["search"]["responseCharset"] = search_charset
    spec_data["content"]["body"]["regex"] = {"pattern": "(.+)", "group": 1}
    spec_data["explore"] = {
        "method": "GET", "categories": [{"title": "小说", "url": "https://fixture.example.test/books"}],
        "listSelector": spec_data["search"]["listSelector"],
        "title": spec_data["search"]["title"], "bookUrl": spec_data["search"]["bookUrl"],
    }
    spec = validate_source(spec_data).spec
    assert spec is not None
    book, = json.loads(Legado3Adapter().export(spec).content)
    search_binary = (search_charset or site_charset) == "gbk"
    site_binary = site_charset == "gbk"
    assert book["searchUrl"] == "https://fixture.example.test/search?q={{key}}" + (',{"type":"bin"}' if search_binary else "")
    assert book["ruleSearch"]["bookList"].startswith("@js:") is search_binary
    assert book["ruleSearch"]["bookUrl"].startswith("@js:") is site_binary
    assert ("init" in book["ruleBookInfo"]) is site_binary
    assert book["ruleBookInfo"]["tocUrl"].startswith("@js:") is site_binary
    assert book["ruleToc"]["chapterList"].startswith("@js:") is site_binary
    assert book["ruleToc"]["chapterUrl"].startswith("@js:") is site_binary
    assert book["ruleContent"]["nextContentUrl"].startswith("@js:") is site_binary
    assert book["ruleExplore"]["bookList"].startswith("@js:") is site_binary
    assert book["ruleExplore"]["bookUrl"].startswith("@js:") is site_binary
    assert book["exploreUrl"].endswith(',{"type":"bin"}') is site_binary
    if site_binary:
        content_rule = book["ruleContent"]["content"]
        assert "decodeURIComponent" in content_rule and "GB18030" in content_rule
        assert "##" not in content_rule and r"\u0024" in content_rule
        assert "getStringList" in book["ruleContent"]["nextContentUrl"]


def test_p0_06_second_format_research_exists() -> None:
    research_doc = REPO_ROOT / "adapters" / "second_format_research.md"
    assert research_doc.is_file()
    text = research_doc.read_text(encoding="utf-8")
    assert "code-novel-reader" in text
    assert "7d8215c7fdc539a0939420eff8dabf6aca9769b5" in text
    assert "detail.tocUrl" in text
    assert "chapter.titleSelector" in text
