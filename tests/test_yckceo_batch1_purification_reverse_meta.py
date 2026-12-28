"""Tests for yckceo optimization Batch 1: regex purification, TOC reverse, metadata, cover CDN allowlist."""

from __future__ import annotations

import copy
import json
from typing import Any

from adapters.code_novel_reader import CodeNovelReaderAdapter
from adapters.legado3 import Legado3Adapter
from core import runner
from core.runner import PageSample
from core.source_spec import validate_source
from tests.helpers import FIXTURES_DIR


def _load_valid_spec() -> dict[str, Any]:
    return json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))


def _load_same_page_spec() -> dict[str, Any]:
    return json.loads((FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json").read_text(encoding="utf-8"))


def test_golden_fixtures_unchanged_without_optional_fields() -> None:
    legado = Legado3Adapter()
    cnr = CodeNovelReaderAdapter()
    v1 = validate_source(_load_valid_spec()).spec
    sp = validate_source(_load_same_page_spec()).spec
    assert v1 is not None and sp is not None
    assert legado.export(v1, "3.26101819").content == (
        FIXTURES_DIR / "golden" / "legado-3-sample.json"
    ).read_text(encoding="utf-8")
    assert cnr.export(sp, "0.7.4").content == (
        FIXTURES_DIR / "golden" / "code-novel-reader-sample.json"
    ).read_text(encoding="utf-8")


def test_field_replace_rules_single_and_multi_step_plus_security() -> None:
    raw = _load_valid_spec()
    # Single rule -> native Legado ##pat##repl
    raw["detail"]["author"]["replaceRules"] = [
        {"pattern": "^作者[:：]\\s*", "replacement": ""}
    ]
    # Multi rule -> deterministic chained JS replace in Legado
    raw["detail"]["description"]["replaceRules"] = [
        {"pattern": "广告", "replacement": ""},
        {"pattern": "\\s+", "replacement": " "},
    ]
    # Backreference support
    raw["search"]["title"]["replaceRules"] = [
        {"pattern": "《(.+?)》", "replacement": "$1"}
    ]
    val = validate_source(raw)
    assert val.valid and val.spec is not None
    spec = val.spec

    detail_html = (
        "<html><body><div id='book-detail'>"
        "<h1 class='detail-title'>剑来</h1>"
        "<div class='detail-author'><span>作者：烽火戏诸侯</span></div>"
        "<div class='detail-intro'>第一句广告   第二句</div>"
        "</div></body></html>"
    )
    res = runner.test_stage(
        spec,
        "detail",
        PageSample(pageUrl="https://fixture.example.test/book/1", stage="detail", html=detail_html),
    )
    assert res.ok
    assert res.extracted["author"] == "烽火戏诸侯"
    assert res.extracted["description"] == "第一句 第二句"

    search_html = (
        "<html><body><div id='search-results'><div class='book-card'>"
        "<h2 class='book-title'><a href='/book/1'>《剑来》</a></h2>"
        "<a class='book-link' href='/book/1'>详情</a>"
        "</div></div></body></html>"
    )
    sres = runner.test_stage(
        spec,
        "search",
        PageSample(pageUrl="https://fixture.example.test/search?q=剑来", stage="search", html=search_html),
    )
    assert sres.ok
    assert sres.extracted[0]["title"] == "剑来"

    leg_json = json.loads(Legado3Adapter().export(spec, "3.26101819").content)[0]
    assert leg_json["ruleBookInfo"]["author"].endswith("##^作者[:：]\\s*##")
    assert leg_json["ruleBookInfo"]["intro"].startswith("@js:")

    # Code Novel Reader rejects replaceRules explicitly
    cnr_chk = CodeNovelReaderAdapter().check(spec, "0.7.4")
    assert not cnr_chk.ok
    assert any(d.fieldPath == "detail.author.replaceRules" for d in cnr_chk.diagnostics)

    # ReDoS pattern rejected
    bad = copy.deepcopy(_load_valid_spec())
    bad["detail"]["author"]["replaceRules"] = [{"pattern": "(a+)+$", "replacement": ""}]
    assert not validate_source(bad).valid

    # replaceRules forbidden on toc.nextPageUrl
    bad_toc = copy.deepcopy(_load_valid_spec())
    bad_toc["toc"]["nextPageUrl"] = {
        "selector": "a.next",
        "extract": "attr",
        "attr": "href",
        "scope": "document",
        "replaceRules": [{"pattern": "foo", "replacement": "bar"}],
    }
    assert not validate_source(bad_toc).valid


def test_content_replace_regex_post_merge_and_adapters() -> None:
    raw = _load_valid_spec()
    raw["content"]["pagination"] = {
        "nextPageUrl": {"selector": "a.next", "extract": "attr", "attr": "href", "scope": "document"},
        "maxPages": 5,
    }
    raw["content"]["replaceRegex"] = [
        {"pattern": "请记住本站域名.*$", "replacement": "", "flags": "m"},
        {"pattern": "\\[AD\\]", "replacement": ""},
    ]
    val = validate_source(raw)
    assert val.valid and val.spec is not None
    spec = val.spec

    p1 = PageSample(
        pageUrl="https://fixture.example.test/book/1/ch1.html",
        stage="content",
        html=(
            "<html><body><article id='chapter'><h1 class='chapter-heading'>第一章</h1>"
            "<div id='chapter-content'><p>正文第一段[AD]</p><p>请记住本站域名 example.test</p></div>"
            "<a class='next' href='/book/1/ch1_2.html'>下一页</a></article></body></html>"
        ),
    )
    p2 = PageSample(
        pageUrl="https://fixture.example.test/book/1/ch1_2.html",
        stage="content",
        html=(
            "<html><body><article id='chapter'><h1 class='chapter-heading'>第一章</h1>"
            "<div id='chapter-content'><p>正文第二段[AD]</p></div></article></body></html>"
        ),
    )
    res = runner.test_stage(spec, "content", p1, continuation_samples=[p2])
    assert res.ok
    assert "正文第一段" in res.extracted["body"]
    assert "正文第二段" in res.extracted["body"]
    assert "[AD]" not in res.extracted["body"]
    assert "请记住本站域名" not in res.extracted["body"]

    leg_json = json.loads(Legado3Adapter().export(spec, "3.26101819").content)[0]
    assert "replaceRegex" in leg_json["ruleContent"]
    assert "\n" in leg_json["ruleContent"]["replaceRegex"]

    cnr_chk = CodeNovelReaderAdapter().check(spec, "0.7.4")
    assert not cnr_chk.ok
    assert any(d.fieldPath == "content.replaceRegex" for d in cnr_chk.diagnostics)


def test_toc_reverse_runner_chain_and_adapters() -> None:
    raw = _load_valid_spec()
    raw["toc"]["reverse"] = True
    val = validate_source(raw)
    assert val.valid and val.spec is not None
    spec = val.spec

    toc_html = (
        "<html><body><ul id='chapter-list'>"
        "<li><a href='/book/1/ch3.html'>第3章 终章</a></li>"
        "<li><a href='/book/1/ch2.html'>第2章 转折</a></li>"
        "<li><a href='/book/1/ch1.html'>第1章 开篇</a></li>"
        "</ul></body></html>"
    )
    toc_res = runner.test_stage(
        spec,
        "toc",
        PageSample(pageUrl="https://fixture.example.test/book/1/toc", stage="toc", html=toc_html),
    )
    assert toc_res.ok
    assert [c["title"] for c in toc_res.extracted] == ["第1章 开篇", "第2章 转折", "第3章 终章"]

    # Chain test matches first chapter AFTER reversal (ch1.html)
    chain = runner.test_chain_by_stage(
        spec,
        samples_by_stage={
            "search": PageSample(
                pageUrl="https://fixture.example.test/search?q=%E5%89%91",
                stage="search",
                html=(
                    "<div id='search-results'><div class='book-card'>"
                    "<h2 class='book-title'><a href='/book/1'>剑</a></h2>"
                    "<a class='book-link' href='/book/1'>剑</a>"
                    "</div></div>"
                ),
            ),
            "detail": PageSample(
                pageUrl="https://fixture.example.test/book/1",
                stage="detail",
                html="<div id='book-detail'><h1 class='detail-title'>剑</h1><a class='toc-entry' href='/book/1/toc'>目录</a></div>",
            ),
            "toc": PageSample(pageUrl="https://fixture.example.test/book/1/toc", stage="toc", html=toc_html),
            "content": PageSample(
                pageUrl="https://fixture.example.test/book/1/ch1.html",
                stage="content",
                html="<div id='chapter'><h1 class='chapter-heading'>第1章 开篇</h1><div id='chapter-content'>足够长的第一章正文内容用于链式校验。</div></div>",
            ),
        },
        keyword="剑",
    )
    assert chain.ok

    leg_json = json.loads(Legado3Adapter().export(spec, "3.26101819").content)[0]
    assert leg_json["ruleToc"]["chapterList"].startswith("-")

    # Binary GBK mode uses Java Collections.reverse
    raw_gbk = copy.deepcopy(raw)
    raw_gbk["responseCharset"] = "gbk"
    spec_gbk = validate_source(raw_gbk).spec
    assert spec_gbk is not None
    leg_gbk = json.loads(Legado3Adapter().export(spec_gbk, "3.26101819").content)[0]
    assert "Collections.reverse" in leg_gbk["ruleToc"]["chapterList"]

    # CNR rejects toc.reverse
    cnr_chk = CodeNovelReaderAdapter().check(spec, "0.7.4")
    assert not cnr_chk.ok
    assert any(d.fieldPath == "toc.reverse" for d in cnr_chk.diagnostics)


def test_metadata_group_book_url_pattern_and_check_keyword_fallback() -> None:
    raw = _load_valid_spec()
    raw["group"] = "精选, 爽文"
    raw["bookUrlPattern"] = r"https://fixture\.example\.test/book/\d+"
    val = validate_source(raw)
    assert val.valid and val.spec is not None
    spec = val.spec

    # Fallback check_keyword when spec.search.checkKeyword is None
    leg_fb = json.loads(
        Legado3Adapter().export(spec, "3.26101819", check_keyword="凡人").content
    )[0]
    assert leg_fb["bookSourceGroup"] == "精选, 爽文"
    assert leg_fb["bookUrlPattern"] == r"https://fixture\.example\.test/book/\d+"
    assert leg_fb["ruleSearch"]["checkKeyWord"] == "凡人"

    # Explicit spec.search.checkKeyword wins over fallback
    raw["search"]["checkKeyword"] = "遮天"
    spec2 = validate_source(raw).spec
    assert spec2 is not None
    leg_explicit = json.loads(
        Legado3Adapter().export(spec2, "3.26101819", check_keyword="凡人").content
    )[0]
    assert leg_explicit["ruleSearch"]["checkKeyWord"] == "遮天"


def test_allowed_cover_origins_scoped_strictly_to_cover_url() -> None:
    raw = _load_valid_spec()
    raw["allowedCoverOrigins"] = ["https://img.cdn.example.test"]
    raw["explore"] = {
        "categories": [{"title": "玄幻", "url": "https://fixture.example.test/list/1"}],
        "listSelector": ".item",
        "title": {"selector": "a.t", "extract": "text", "scope": "item"},
        "bookUrl": {"selector": "a.t", "extract": "attr", "attr": "href", "scope": "item"},
        "coverUrl": {"selector": "img", "extract": "attr", "attr": "src", "scope": "item"},
    }
    val = validate_source(raw)
    assert val.valid and val.spec is not None
    spec = val.spec

    # External CDN allowed on detail.coverUrl
    detail_ok = runner.test_stage(
        spec,
        "detail",
        PageSample(
            pageUrl="https://fixture.example.test/book/1",
            stage="detail",
            html=(
                "<div id='book-detail'><h1 class='detail-title'>剑来</h1>"
                "<img class='detail-cover' src='https://img.cdn.example.test/c/1.jpg' />"
                "<a class='toc-entry' href='https://fixture.example.test/book/1/toc'>目录</a></div>"
            ),
        ),
    )
    assert detail_ok.ok
    assert detail_ok.extracted["coverUrl"] == "https://img.cdn.example.test/c/1.jpg"

    # External CDN MUST still be blocked on detail.tocUrl (navigation URL)
    detail_bad_toc = runner.test_stage(
        spec,
        "detail",
        PageSample(
            pageUrl="https://fixture.example.test/book/1",
            stage="detail",
            html=(
                "<div id='book-detail'><h1 class='detail-title'>剑来</h1>"
                "<img class='detail-cover' src='https://img.cdn.example.test/c/1.jpg' />"
                "<a class='toc-entry' href='https://img.cdn.example.test/evil-toc'>目录</a></div>"
            ),
        ),
    )
    assert not detail_bad_toc.ok
    assert any(d.fieldPath == "detail.tocUrl" and d.code == "CROSS_ORIGIN_URL" for d in detail_bad_toc.diagnostics)

    # External CDN allowed on explore.coverUrl, still blocked on explore.bookUrl
    exp_ok = runner.test_explore_list(
        spec,
        PageSample(
            pageUrl="https://fixture.example.test/list/1",
            stage="explore",
            html="<div class='item'><a class='t' href='/book/1'>书1</a><img src='https://img.cdn.example.test/e/1.jpg' /></div>",
        ),
    )
    assert exp_ok.ok
    assert exp_ok.extracted[0]["coverUrl"] == "https://img.cdn.example.test/e/1.jpg"

    exp_bad = runner.test_explore_list(
        spec,
        PageSample(
            pageUrl="https://fixture.example.test/list/1",
            stage="explore",
            html="<div class='item'><a class='t' href='https://img.cdn.example.test/book/1'>书1</a><img src='https://img.cdn.example.test/e/1.jpg' /></div>",
        ),
    )
    assert not exp_bad.ok
    assert any(d.fieldPath == "explore.bookUrl" and d.code == "CROSS_ORIGIN_URL" for d in exp_bad.diagnostics)

    # Non-listed CDN blocked even for coverUrl
    detail_unlisted = runner.test_stage(
        spec,
        "detail",
        PageSample(
            pageUrl="https://fixture.example.test/book/1",
            stage="detail",
            html=(
                "<div id='book-detail'><h1 class='detail-title'>剑来</h1>"
                "<img class='detail-cover' src='https://other-evil.example.test/c/1.jpg' />"
                "<a class='toc-entry' href='/book/1/toc'>目录</a></div>"
            ),
        ),
    )
    assert not detail_unlisted.ok
    assert any(d.fieldPath == "detail.coverUrl" and d.code == "CROSS_ORIGIN_URL" for d in detail_unlisted.diagnostics)
