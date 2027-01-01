"""Core verification suite for multi-page TOC merge, dedup, page-2 chain verification, and Legado 3 export."""

from __future__ import annotations

import json

from adapters.legado3 import Legado3Adapter
from core import inspector as core_inspector
from core import runner as core_runner
from core.runner import ChainAssertions, PageSample
from core.source_spec import validate_source


def _sample(stage: str, page_url: str, html: str) -> PageSample:
    return PageSample(stage=stage, pageUrl=page_url, html=html, inputKind="fixture")


def _toc_spec_dict(base_url: str) -> dict:
    return {
        "schemaVersion": 1,
        "id": "33333333-4444-4444-8555-777777777777",
        "kind": "novel",
        "name": "多页目录夹具书源",
        "baseUrl": base_url,
        "search": {
            "method": "GET",
            "charset": "utf-8",
            "urlTemplate": f"{base_url}/search?q={{keyword}}",
            "listSelector": "div.search-item",
            "title": {"selector": "a.title", "extract": "text", "scope": "item"},
            "bookUrl": {"selector": "a.title", "extract": "attr", "attr": "href", "scope": "item"},
            "author": {"selector": "span.author", "extract": "text", "scope": "item"},
        },
        "detail": {
            "title": {"selector": "h1.book-title", "extract": "text", "scope": "document"},
            "author": {"selector": "p.book-author", "extract": "text", "scope": "document"},
            "tocUrl": {"selector": "a.go-toc", "extract": "attr", "attr": "href", "scope": "document"},
        },
        "toc": {
            "listSelector": "ul.chapters > li > a",
            "title": {"extract": "text", "scope": "self"},
            "chapterUrl": {"extract": "attr", "attr": "href", "scope": "self"},
            "nextPageUrl": {"selector": "a.toc-next", "extract": "attr", "attr": "href", "scope": "document"},
        },
        "content": {
            "title": {"selector": "h1.ch-title", "extract": "text", "scope": "document"},
            "body": {"selector": "article.ch-body", "extract": "text", "scope": "document"},
        },
    }


def _fixture_pages() -> dict[str, str]:
    return {
        "search": '<!doctype html><html><body><div class="search-item"><a class="title" href="/novel/jzy/">鲛珠引</a><span class="author">沧海客</span></div></body></html>',
        "detail": '<!doctype html><html><body><h1 class="book-title">鲛珠引</h1><p class="book-author">沧海客</p><a class="go-toc" href="/novel/jzy/chapters">查看完整目录</a></body></html>',
        "toc_p1": '<!doctype html><html><body><ul class="chapters"><li><a href="/novel/jzy/chapter/1">第一章 初遇</a></li><li><a href="/novel/jzy/chapter/2">第二章 潮生</a></li></ul><div class="pager"><a class="toc-next" href="/novel/jzy/chapters?page=2#chapter-list">下一页</a></div></body></html>',
        "toc_p2": '<!doctype html><html><body><ul class="chapters"><li><a href="/novel/jzy/chapter/2">第二章 潮生（重复）</a></li><li><a href="/novel/jzy/chapter/3">第三章 鲛珠现</a></li><li><a href="/novel/jzy/chapter/4">第四章 归途</a></li></ul></body></html>',
        "ch1": '<!doctype html><html><body><h1 class="ch-title">第一章 初遇</h1><article class="ch-body"><p>这是第一章正文内容。</p></article></body></html>',
        "ch3": '<!doctype html><html><body><h1 class="ch-title">第三章 鲛珠现</h1><article class="ch-body"><p>第二页章节正文：PAGE2-MARKER-XYZ，海水映出微光。</p></article></body></html>',
    }


def test_toc_pagination_core_merge_dedup_and_page2_chain() -> None:
    base_url = "https://fixture.example.test"
    spec = validate_source(_toc_spec_dict(base_url)).spec
    assert spec is not None
    pages = _fixture_pages()

    search_sample = _sample("search", f"{base_url}/search?q=%E9%B2%9B%E7%8F%A0%E5%BC%95", pages["search"])
    detail_sample = _sample("detail", f"{base_url}/novel/jzy/", pages["detail"])
    toc_p1 = _sample("toc", f"{base_url}/novel/jzy/chapters", pages["toc_p1"])
    toc_p2 = _sample("toc", f"{base_url}/novel/jzy/chapters?page=2#chapter-list", pages["toc_p2"])
    ch1 = _sample("content", f"{base_url}/novel/jzy/chapter/1", pages["ch1"])
    ch3 = _sample("content", f"{base_url}/novel/jzy/chapter/3", pages["ch3"])

    stage_res = core_runner.test_stage(spec, "toc", toc_p1, continuation_samples=[toc_p2])
    assert stage_res.ok is True
    tp = stage_res.tocPagination
    assert tp is not None and tp.pagesMerged == 2 and tp.duplicateChaptersRemoved == 1
    assert [item["title"] for item in stage_res.extracted] == ["第一章 初遇", "第二章 潮生", "第三章 鲛珠现", "第四章 归途"]

    preview = core_inspector.preview_stage_with_hits(spec, "toc", toc_p1, continuation_samples=[toc_p2])
    assert preview.tocPagination is not None and preview.tocPagination.pagesMerged == 2

    assertions = ChainAssertions(
        expectedBookTitle="鲛珠引",
        expectedFirstChapterTitle="第一章 初遇",
        expectedContentSnippet="PAGE2-MARKER-XYZ",
        expectedMinTocPages=2,
    )
    res_stage = core_runner.test_chain_by_stage(
        spec,
        {"search": search_sample, "detail": detail_sample, "toc": toc_p1, "content": ch3},
        "鲛珠引",
        toc_continuation_samples=[toc_p2],
        assertions=assertions,
    )
    assert res_stage.ok is True
    assert res_stage.tocVerificationScope == "MULTI_PAGE_VERIFIED"

    res_book = core_runner.test_book_chain_by_stage(
        spec,
        {"detail": detail_sample, "toc": toc_p1, "content": ch3},
        f"{base_url}/novel/jzy/",
        toc_continuation_samples=[toc_p2],
        assertions=assertions,
    )
    assert res_book.ok is True

    stop_urls = core_runner.extract_toc_stop_urls(spec, toc_p1, current_content_url=ch3.pageUrl, toc_continuation_samples=[toc_p2])
    assert f"{base_url}/novel/jzy/chapter/4" in stop_urls

    adapter = Legado3Adapter()
    chk = adapter.check(spec, toc_sample=toc_p1, toc_continuation_samples=[toc_p2])
    assert chk.ok is True
    exported = json.loads(adapter.export(spec, toc_sample=toc_p1, toc_continuation_samples=[toc_p2]).content)
    assert "a.toc-next" in exported[0]["ruleToc"]["nextTocUrl"]
    assert ch1.pageUrl.endswith("/chapter/1")


def test_toc_pagination_negative_controls() -> None:
    base_url = "https://fixture.example.test"
    spec = validate_source(_toc_spec_dict(base_url)).spec
    assert spec is not None
    pages = _fixture_pages()

    search_sample = _sample("search", f"{base_url}/search?q=%E9%B2%9B%E7%8F%A0%E5%BC%95", pages["search"])
    detail_sample = _sample("detail", f"{base_url}/novel/jzy/", pages["detail"])
    toc_p1 = _sample("toc", f"{base_url}/novel/jzy/chapters", pages["toc_p1"])
    ch3 = _sample("content", f"{base_url}/novel/jzy/chapter/3", pages["ch3"])

    missing_cont = core_runner.test_chain_by_stage(
        spec,
        {"search": search_sample, "detail": detail_sample, "toc": toc_p1, "content": ch3},
        "鲛珠引",
        assertions=ChainAssertions(expectedMinTocPages=2),
    )
    assert missing_cont.ok is False and missing_cont.tocVerificationScope == "MULTI_PAGE_PENDING"

    toc_p2_cycle = _sample(
        "toc",
        f"{base_url}/novel/jzy/chapters?page=2",
        pages["toc_p2"].replace("</ul>", '</ul><a class="toc-next" href="/novel/jzy/chapters">回第一页</a>'),
    )
    assert core_runner.test_stage(spec, "toc", toc_p1, continuation_samples=[toc_p2_cycle]).tocPagination.stopReason == "CYCLE_DETECTED"

    toc_p2_dup = _sample(
        "toc",
        f"{base_url}/novel/jzy/chapters?page=2",
        '<!doctype html><html><body><ul class="chapters"><li><a href="/novel/jzy/chapter/1">第一章 初遇</a></li><li><a href="/novel/jzy/chapter/2">第二章 潮生</a></li></ul></body></html>',
    )
    assert core_runner.test_stage(spec, "toc", toc_p1, continuation_samples=[toc_p2_dup]).tocPagination.stopReason == "DUPLICATE_PAGE"

    toc_p1_bad_next = _sample(
        "toc",
        f"{base_url}/novel/jzy/chapters",
        pages["toc_p1"].replace("/novel/jzy/chapters?page=2#chapter-list", "/novel/jzy/chapter/1"),
    )
    assert core_runner.test_stage(spec, "toc", toc_p1_bad_next).tocPagination.stopReason == "INVALID_NEXT_URL"
