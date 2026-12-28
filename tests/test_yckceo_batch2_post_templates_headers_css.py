"""Tests for yckceo optimization Batch 2: CSS3 structural pseudo-classes, path/{page} templates, Legado POST, headers."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from adapters.code_novel_reader import CodeNovelReaderAdapter
from adapters.legado3 import Legado3Adapter
from core.css_subset import SelectorValidationError, validate_css_selector
from core import runner
from core.runner import PageSample, render_search_request, render_search_url
from core.source_spec import validate_source
from tests.helpers import FIXTURES_DIR


def _load_valid_spec() -> dict[str, Any]:
    return json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))


def test_css_structural_pseudos_allowed_and_unsafe_rejected() -> None:
    for ok_sel in (
        "ul.list > li:first-child > a",
        "ul.list > li:last-child > a",
        "div.box > p:first-of-type",
        "div.box > p:last-of-type",
        "table.grid tr:nth-child(n+2)",
        "ul.items li:nth-child(2n+1)",
        "ul.items li:nth-child(odd)",
        "ul.items li:nth-child(even)",
        "div.panel > span:nth-of-type(2)",
        'a[href="https://example.test/a:b"]',
        "p:not(.author) > a",
    ):
        assert validate_css_selector(ok_sel) == [ok_sel]

    for bad_sel in (
        "div:has(a)",
        "div:not(.a, .b)",
        "div:not(:not(.a))",
        "a:contains(next)",
        "p::before",
        "div:is(a, b)",
        "div:where(a)",
        "h1 + p",
        "h1 ~ p",
        "li:nth-child(invalid)",
        "li:nth-child(1;color:red)",
    ):
        with pytest.raises(SelectorValidationError):
            validate_css_selector(bad_sel)

    # End-to-end table header-row skip via :nth-child(n+2)
    raw = _load_valid_spec()
    raw["search"]["listSelector"] = "table.grid tr:nth-child(n+2)"
    raw["search"]["title"] = {"selector": "td:first-child a", "extract": "text", "scope": "item"}
    raw["search"]["bookUrl"] = {"selector": "td:first-child a", "extract": "attr", "attr": "href", "scope": "item"}
    raw["search"]["author"] = {"selector": "td:nth-of-type(2)", "extract": "text", "scope": "item"}
    spec = validate_source(raw).spec
    assert spec is not None
    html = (
        "<table class='grid'>"
        "<tr><th>书名</th><th>作者</th></tr>"
        "<tr><td><a href='/book/1'>凡人修仙传</a></td><td>忘语</td></tr>"
        "<tr><td><a href='/book/2'>遮天</a></td><td>辰东</td></tr>"
        "</table>"
    )
    res = runner.test_stage(
        spec,
        "search",
        PageSample(pageUrl="https://fixture.example.test/search?q=a", stage="search", html=html),
    )
    assert res.ok
    assert res.matchCount == 2
    assert res.extracted[0]["title"] == "凡人修仙传"
    assert res.extracted[0]["author"] == "忘语"


def test_path_keyword_and_page_templates() -> None:
    raw = _load_valid_spec()
    raw["search"]["urlTemplate"] = "https://fixture.example.test/search/{keyword}/{page}.html"
    raw["explore"] = {
        "categories": [{"title": "玄幻", "url": "https://fixture.example.test/sort/1_{page}.html"}],
        "listSelector": ".item",
        "title": {"selector": "a", "extract": "text", "scope": "item"},
        "bookUrl": {"selector": "a", "extract": "attr", "attr": "href", "scope": "item"},
    }
    val = validate_source(raw)
    assert val.valid and val.spec is not None
    spec = val.spec

    assert spec.search_keyword_target() == {"location": "path", "paramName": ""}
    rendered = render_search_request(spec, "星海", page=2)
    assert rendered.method == "GET"
    assert rendered.url == "https://fixture.example.test/search/%E6%98%9F%E6%B5%B7/2.html"
    assert render_search_url(raw["search"]["urlTemplate"], "星海", charset="utf-8", page=3) == (
        "https://fixture.example.test/search/%E6%98%9F%E6%B5%B7/3.html"
    )

    leg_json = json.loads(Legado3Adapter().export(spec, "3.26101819").content)[0]
    assert "{{key}}" in leg_json["searchUrl"]
    assert "{{page}}" in leg_json["searchUrl"]
    assert "{{page}}" in leg_json["exploreUrl"]

    # Code Novel Reader rejects {page} search template explicitly
    cnr_chk = CodeNovelReaderAdapter().check(spec, "0.7.4")
    assert not cnr_chk.ok
    assert any(d.fieldPath == "search.urlTemplate" for d in cnr_chk.diagnostics)


def test_legado_post_search_utf8_and_gbk_with_warning() -> None:
    for charset in ("utf-8", "gbk"):
        raw = _load_valid_spec()
        raw["search"]["method"] = "POST"
        raw["search"]["charset"] = charset
        raw["search"]["urlTemplate"] = "https://fixture.example.test/modules/article/search.php"
        raw["search"]["formFields"] = [
            {"name": "searchkey", "value": "{keyword}"},
            {"name": "action", "value": "login"},
        ]
        spec = validate_source(raw).spec
        assert spec is not None

        chk = Legado3Adapter().check(spec, "3.26101819")
        assert chk.ok
        assert any(
            d.code == "ADAPTER_LEGADO_POST_KEYWORD_SPLICE_WARNING"
            and d.severity == "warning"
            and d.fieldPath == "search.method"
            for d in chk.diagnostics
        )
        art = Legado3Adapter().export(spec, "3.26101819")
        obj = json.loads(art.content)[0]
        assert '"method":"POST"' in obj["searchUrl"]
        assert '"body":"searchkey={{key}}&action=login"' in obj["searchUrl"]
        if charset == "gbk":
            assert '"charset":"gbk"' in obj["searchUrl"]
        else:
            assert '"charset":"gbk"' not in obj["searchUrl"]


def test_request_headers_allowlist_export_and_rejection() -> None:
    raw = _load_valid_spec()
    raw["headers"] = {
        "userAgent": "Mozilla/5.0 BookSourceStudio/1.0",
        "referer": "https://fixture.example.test/",
        "acceptLanguage": "zh-CN,zh;q=0.9",
    }
    val = validate_source(raw)
    assert val.valid and val.spec is not None
    spec = val.spec

    req = render_search_request(spec, "剑")
    assert req.headers["User-Agent"] == "Mozilla/5.0 BookSourceStudio/1.0"
    assert req.headers["Referer"] == "https://fixture.example.test/"
    assert req.headers["Accept-Language"] == "zh-CN,zh;q=0.9"

    leg_json = json.loads(Legado3Adapter().export(spec, "3.26101819").content)[0]
    exported_headers = json.loads(leg_json["header"])
    assert exported_headers["User-Agent"] == "Mozilla/5.0 BookSourceStudio/1.0"
    assert exported_headers["Referer"] == "https://fixture.example.test/"
    assert exported_headers["Accept-Language"] == "zh-CN,zh;q=0.9"

    # Code Novel Reader rejects headers explicitly
    cnr_chk = CodeNovelReaderAdapter().check(spec, "0.7.4")
    assert not cnr_chk.ok
    assert any(d.fieldPath == "headers" for d in cnr_chk.diagnostics)

    # Disallowed header key rejected by schema (extra="forbid")
    for bad_key, bad_val in (("cookie", "sid=123"), ("authorization", "Bearer secret")):
        bad = copy.deepcopy(_load_valid_spec())
        bad["headers"] = {bad_key: bad_val}
        assert not validate_source(bad).valid

    # CRLF injection rejected
    bad_crlf = copy.deepcopy(_load_valid_spec())
    bad_crlf["headers"] = {"userAgent": "ok\r\nX-Injected: 1"}
    assert not validate_source(bad_crlf).valid

    # Non-HTTPS referer rejected
    bad_ref = copy.deepcopy(_load_valid_spec())
    bad_ref["headers"] = {"referer": "http://fixture.example.test/"}
    assert not validate_source(bad_ref).valid
