"""Roadmap Item 4 Batch 2: XPath, JSONPath, Regex engines, budgets, 4-stage hybrid replay, adapter & community parity."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from adapters import AdapterExportError, CodeNovelReaderAdapter, Legado3Adapter
from core.rule_engines import (
    MAX_DOM_NODES,
    MAX_JSON_DEPTH,
    MAX_JSON_NODES,
    MAX_JSON_STEPS_VISITED,
    MAX_JSONPATH_LENGTH,
    MAX_JSONPATH_SEGMENTS,
    MAX_JSONPATH_WILDCARDS,
    MAX_REGEX_AST_NODES,
    MAX_REGEX_INPUT_CHARS,
    MAX_REGEX_PATTERN_LENGTH,
    MAX_REGEX_REPEAT_BOUND,
    MAX_RULE_MATCHES,
    MAX_XPATH_LENGTH,
    MAX_XPATH_PREDICATE_DEPTH,
    MAX_XPATH_PREDICATES,
    MAX_XPATH_STEPS,
    MAX_XPATH_UNIONS,
    evaluate_jsonpath,
    extract_rule_field,
    parse_html_lxml,
    parse_json_document,
    select_list_items,
    select_xpath_nodes,
    validate_jsonpath_expression,
    validate_regex_rule,
    validate_xpath_expression,
)
from core.runner import PageSample, test_chain_by_stage as run_chain_test_by_stage, test_stage as run_stage_test
from core.source_spec import FieldRule, validate_source
from local_engine.config import EngineConfig
from local_engine.db.session import run_migrations as run_sqlite_migrations
from local_engine.main import create_app
from tests.helpers import FIXTURES_DIR, find_free_port, run_uvicorn_server


def _build_hybrid_batch2_spec(base_origin: str = "https://fixture.example.test") -> dict:
    """Build a valid 4-stage novel SourceSpec mixing JSONPath, XPath, Regex, and CSS."""
    return {
        "schemaVersion": 1,
        "id": "33333333-4444-4555-8666-777777777777",
        "kind": "novel",
        "name": "Batch2 混合规则示例站 (JSONPath + XPath + Regex + CSS)",
        "baseUrl": base_origin,
        "search": {
            "method": "GET",
            "charset": "utf-8",
            "urlTemplate": f"{base_origin}/api/search?q={{keyword}}",
            "listRuleType": "jsonpath",
            "listSelector": "$.data.books[*]",
            "title": {
                "ruleType": "jsonpath",
                "selector": "$.name",
                "extract": "text",
                "scope": "item",
                "regex": {"pattern": "^《(.+)》$", "group": 1, "flags": ""},
            },
            "bookUrl": {
                "ruleType": "jsonpath",
                "selector": "$.url",
                "extract": "text",
                "scope": "item",
            },
            "author": {
                "ruleType": "jsonpath",
                "selector": "$.author",
                "extract": "text",
                "scope": "item",
                "regex": {"pattern": "^作者：(.+)$", "group": 1, "flags": ""},
            },
        },
        "detail": {
            "title": {
                "ruleType": "xpath",
                "selector": "//div[@id='book-detail']/h1[@class='detail-title']",
                "extract": "text",
                "scope": "document",
                "regex": {"pattern": "^书名：(.+)$", "group": 1, "flags": ""},
            },
            "author": {
                "ruleType": "xpath",
                "selector": "//div[@id='book-detail']//div[@class='detail-author']/span",
                "extract": "text",
                "scope": "document",
            },
        },
        "toc": {
            "listSelector": "#chapter-list > li > a",
            "title": {
                "extract": "text",
                "scope": "self",
            },
            "chapterUrl": {
                "extract": "attr",
                "attr": "href",
                "scope": "self",
            },
        },
        "content": {
            "body": {
                "ruleType": "xpath",
                "selector": "//div[@id='chapter-content']",
                "extract": "text",
                "scope": "document",
                "regex": {"pattern": "^([\\s\\S]+?)\\n\\[广告\\]", "group": 1, "flags": ""},
            },
            "title": {
                "ruleType": "xpath",
                "selector": "//div[@id='chapter']/h2[@class='chapter-heading']",
                "extract": "text",
                "scope": "document",
                "regex": {"pattern": "^正文\\s+(.+)$", "group": 1, "flags": ""},
            },
        },
    }


def _hybrid_stage_samples(base_origin: str = "https://fixture.example.test") -> dict[str, PageSample]:
    search_json = json.dumps(
        {
            "code": 200,
            "data": {
                "books": [
                    {
                        "name": "《星海归途》",
                        "author": "作者：陆行舟",
                        "url": f"{base_origin}/book/2001.html",
                    },
                    {
                        "name": "《深空彼岸》",
                        "author": "作者：沈墨",
                        "url": f"{base_origin}/book/2002.html",
                    },
                ]
            },
        },
        ensure_ascii=False,
    )
    book_and_toc_html = (
        "<!doctype html><html><body>"
        "<div id='book-detail'>"
        "<h1 class='detail-title'>书名：星海归途</h1>"
        "<div class='detail-author'>作者：<span>陆行舟</span></div>"
        "</div>"
        "<ul id='chapter-list'>"
        "<li><a href='/book/2001/ch-1.html'>第1章 启航</a></li>"
        "<li><a href='/book/2001/ch-2.html'>第2章 星门</a></li>"
        "</ul>"
        "</body></html>"
    )
    chapter_html = (
        "<!doctype html><html><body>"
        "<div id='chapter'>"
        "<h2 class='chapter-heading'>正文 第1章 启航</h2>"
        "<div id='chapter-content'><p>飞船穿过星门。</p><p>遥远星系静静旋转。</p><p>[广告] 欢迎访问</p></div>"
        "</div>"
        "</body></html>"
    )
    return {
        "search": PageSample(
            pageUrl=f"{base_origin}/api/search?q=%E6%98%9F%E6%B5%B7",
            stage="search",
            inputKind="fixture",
            sampleFormat="json",
            html=search_json,
        ),
        "detail": PageSample(
            pageUrl=f"{base_origin}/book/2001.html",
            stage="detail",
            inputKind="fixture",
            sampleFormat="html",
            html=book_and_toc_html,
        ),
        "toc": PageSample(
            pageUrl=f"{base_origin}/book/2001.html",
            stage="toc",
            inputKind="fixture",
            sampleFormat="html",
            html=book_and_toc_html,
        ),
        "content": PageSample(
            pageUrl=f"{base_origin}/book/2001/ch-1.html",
            stage="content",
            inputKind="fixture",
            sampleFormat="html",
            html=chapter_html,
        ),
    }


def test_r4_b2_01_xpath_semantics_item_scope_errors_and_budgets() -> None:
    html = (
        "<html><body>"
        "<div class='cards'>"
        "<div class='item'><a href='/b/1'>第一本</a><span class='tag'>科幻</span><span class='tag'>完本</span></div>"
        "<div class='item'><a href='/b/2'>第二本</a></div>"
        "</div>"
        "</body></html>"
    )
    tree = parse_html_lxml(html)
    # List item relative scope `.//a`
    items, _, err_code, _ = select_list_items(tree, list_rule_type="xpath", list_selector="//div[@class='item']")
    assert err_code is None and len(items) == 2

    # Item-relative text & attr & self scope
    t1 = extract_rule_field(
        items[0],
        rule_type="xpath",
        selector=".//a",
        extract="text",
        attr=None,
        scope="item",
        base_page_url="https://fixture.example.test/s",
        allowed_origin="https://fixture.example.test",
    )
    assert t1.value == "第一本" and t1.error_code is None

    u1 = extract_rule_field(
        items[0],
        rule_type="xpath",
        selector="./a",
        extract="attr",
        attr="href",
        scope="item",
        base_page_url="https://fixture.example.test/s",
        allowed_origin="https://fixture.example.test",
        is_url=True,
    )
    assert u1.value == "https://fixture.example.test/b/1"

    # Multi-result in scalar field: uses first match with AMBIGUOUS_MATCH warning
    tags = extract_rule_field(
        items[0],
        rule_type="xpath",
        selector=".//span[@class='tag']",
        extract="text",
        attr=None,
        scope="item",
        base_page_url="https://fixture.example.test/s",
        allowed_origin="https://fixture.example.test",
    )
    assert tags.value == "科幻" and tags.match_count == 2 and tags.warning_code == "AMBIGUOUS_MATCH"

    # Missing match -> match_count=0, value=None (runner emits MISSING_REQUIRED_FIELD/EMPTY_MATCH with fieldPath)
    empty_ext = extract_rule_field(
        items[1],
        rule_type="xpath",
        selector=".//span[@class='missing']",
        extract="text",
        attr=None,
        scope="item",
        base_page_url="https://fixture.example.test/s",
        allowed_origin="https://fixture.example.test",
        required=True,
    )
    assert empty_ext.value is None and empty_ext.match_count == 0

    # Item-relative validator blocks leading `//` and `parent::` escaping item
    from core.css_subset import SelectorValidationError

    with pytest.raises(SelectorValidationError) as exc_esc:
        validate_xpath_expression("//a", scope="item")
    assert exc_esc.value.code == "XPATH_ITEM_SCOPE_MUST_BE_RELATIVE"

    with pytest.raises(SelectorValidationError) as exc_parent:
        validate_xpath_expression("parent::div", scope="item")
    assert exc_parent.value.code == "XPATH_ITEM_SCOPE_MUST_BE_RELATIVE"

    # Forbidden axes / functions
    for forbidden in ("ancestor::div", "document('x')", "preceding::div", "following::p"):
        with pytest.raises(SelectorValidationError) as exc_f:
            validate_xpath_expression(f".//{forbidden}", scope="item")
        assert exc_f.value.code == "XPATH_FORBIDDEN_AXIS_OR_FUNCTION"

    # Invalid syntax
    with pytest.raises(SelectorValidationError) as exc_syn:
        validate_xpath_expression("//div[", scope="document")
    assert exc_syn.value.code == "XPATH_INVALID_SYNTAX"

    # Budgets: length, steps, predicates, unions, DOM nodes, match count
    with pytest.raises(SelectorValidationError) as exc_len:
        validate_xpath_expression("//" + "a" * MAX_XPATH_LENGTH)
    assert exc_len.value.code == "XPATH_TOO_LONG"

    with pytest.raises(SelectorValidationError) as exc_steps:
        validate_xpath_expression("/" + "/".join(["div"] * (MAX_XPATH_STEPS + 1)))
    assert exc_steps.value.code == "XPATH_TOO_COMPLEX"

    with pytest.raises(SelectorValidationError) as exc_preds:
        validate_xpath_expression("//div" + "[@id]" * (MAX_XPATH_PREDICATES + 1))
    assert exc_preds.value.code == "XPATH_TOO_COMPLEX"

    with pytest.raises(SelectorValidationError) as exc_unions:
        validate_xpath_expression(" | ".join(["//div"] * (MAX_XPATH_UNIONS + 1)))
    assert exc_unions.value.code == "XPATH_TOO_MANY_BRANCHES"

    big_html = "<div>" + ("<span>x</span>" * (MAX_DOM_NODES + 5)) + "</div>"
    with pytest.raises(ValueError, match="exceeds budget"):
        parse_html_lxml(big_html, max_nodes=MAX_DOM_NODES)

    too_many_spans = parse_html_lxml("<div>" + ("<span>x</span>" * (MAX_RULE_MATCHES + 5)) + "</div>")
    _, _, budget_code, _ = select_list_items(too_many_spans, list_rule_type="xpath", list_selector="//span")
    assert budget_code == "RULE_RESULT_BUDGET_EXCEEDED"


def test_r4_b2_02_jsonpath_semantics_item_scope_budgets_and_mismatches() -> None:
    from core.css_subset import SelectorValidationError

    doc = parse_json_document(
        json.dumps(
            {
                "books": [
                    {"title": "书1", "tags": ["玄幻", "热销"], "url": "/b/1"},
                    {"title": "书2", "tags": ["历史"], "url": "/b/2"},
                ]
            }
        )
    )
    items, _, err_code, _ = select_list_items(doc, list_rule_type="jsonpath", list_selector="$.books[*]")
    assert err_code is None and len(items) == 2

    # `$.title` item-relative & bracket syntax `$['title']`
    t1 = extract_rule_field(
        items[0],
        rule_type="jsonpath",
        selector="$.title",
        extract="text",
        attr=None,
        scope="item",
        base_page_url="https://fixture.example.test/api",
        allowed_origin="https://fixture.example.test",
    )
    assert t1.value == "书1"

    # Array wildcard result on scalar field takes first scalar with AMBIGUOUS_MATCH warning
    tags = extract_rule_field(
        items[0],
        rule_type="jsonpath",
        selector="$.tags[*]",
        extract="text",
        attr=None,
        scope="item",
        base_page_url="https://fixture.example.test/api",
        allowed_origin="https://fixture.example.test",
    )
    assert tags.value == "玄幻" and tags.match_count == 2 and tags.warning_code == "AMBIGUOUS_MATCH"

    # Invalid / unsupported syntax
    for bad in ("books[*]", "$.books[?(@.id==1)]", "$.books[0].title()", "$.."):
        with pytest.raises(SelectorValidationError):
            validate_jsonpath_expression(bad)

    # JSONPath budgets
    with pytest.raises(SelectorValidationError) as exc_jlen:
        validate_jsonpath_expression("$." + "a" * MAX_JSONPATH_LENGTH)
    assert exc_jlen.value.code == "JSONPATH_TOO_LONG"

    with pytest.raises(SelectorValidationError) as exc_jseg:
        validate_jsonpath_expression("$" + ".a" * (MAX_JSONPATH_SEGMENTS + 1))
    assert exc_jseg.value.code == "JSONPATH_TOO_COMPLEX"

    with pytest.raises(SelectorValidationError) as exc_jwild:
        validate_jsonpath_expression("$" + "[*]" * (MAX_JSONPATH_WILDCARDS + 1))
    assert exc_jwild.value.code == "JSONPATH_TOO_COMPLEX"

    # Depth budget
    nested: dict = {}
    cur = nested
    for _ in range(MAX_JSON_DEPTH + 2):
        cur["c"] = {}
        cur = cur["c"]
    with pytest.raises(ValueError, match="JSON_DEPTH_EXCEEDED"):
        parse_json_document(json.dumps(nested), max_depth=MAX_JSON_DEPTH)

    # Node budget
    huge_list = json.dumps(list(range(MAX_JSON_NODES + 10)))
    with pytest.raises(ValueError, match="JSON_BUDGET_EXCEEDED"):
        parse_json_document(huge_list, max_nodes=MAX_JSON_NODES)

    # Visited step budget during recursive descent
    broad = {"a": [{"x": i} for i in range(400)]}
    parsed_desc = validate_jsonpath_expression("$..x")
    _, j_err_code, _ = evaluate_jsonpath(broad, parsed_desc, max_steps=50)
    assert j_err_code == "RULE_BUDGET_EXCEEDED"

    # Spec-level fieldPath validation: extract='attr' on jsonpath, mixed html/json in same stage
    bad_spec = _build_hybrid_batch2_spec()
    bad_spec["search"]["bookUrl"]["extract"] = "attr"
    bad_spec["search"]["bookUrl"]["attr"] = "href"
    v_attr = validate_source(bad_spec)
    assert not v_attr.valid
    assert any(
        d.fieldPath == "search.bookUrl.extract" and d.code == "JSONPATH_ATTR_UNSUPPORTED"
        for d in v_attr.diagnostics
    )

    mixed_spec = _build_hybrid_batch2_spec()
    mixed_spec["detail"]["author"]["ruleType"] = "jsonpath"
    mixed_spec["detail"]["author"]["selector"] = "$.author"
    v_mix = validate_source(mixed_spec)
    assert not v_mix.valid
    assert any(d.fieldPath == "detail.author.ruleType" and d.code == "MIXED_STAGE_SAMPLE_FORMAT" for d in v_mix.diagnostics)

    # Sample-type mismatch in test_stage: JSONPath on HTML sample & XPath on JSON sample with fieldPath
    valid_spec = validate_source(_build_hybrid_batch2_spec()).spec
    assert valid_spec is not None
    html_for_search = PageSample(
        pageUrl="https://fixture.example.test/search",
        stage="search",
        inputKind="fixture",
        sampleFormat="html",
        html="<html><body><div>not json</div></body></html>",
    )
    res_json_on_html = run_stage_test(valid_spec, "search", html_for_search)
    assert not res_json_on_html.ok
    assert any(d.code == "SAMPLE_TYPE_MISMATCH" and d.fieldPath == "search" for d in res_json_on_html.diagnostics)

    json_for_detail = PageSample(
        pageUrl="https://fixture.example.test/book/1.json",
        stage="detail",
        inputKind="fixture",
        sampleFormat="json",
        html='{"title": "星海"}',
    )
    res_xpath_on_json = run_stage_test(valid_spec, "detail", json_for_detail)
    assert not res_xpath_on_json.ok
    assert any(d.code == "SAMPLE_TYPE_MISMATCH" and d.fieldPath == "detail" for d in res_xpath_on_json.diagnostics)

    bad_json_sample = PageSample(
        pageUrl="https://fixture.example.test/api/search",
        stage="search",
        inputKind="fixture",
        sampleFormat="json",
        html="{invalid json",
    )
    res_bad_json = run_stage_test(valid_spec, "search", bad_json_sample)
    assert not res_bad_json.ok
    assert any(d.code == "INVALID_JSON_SAMPLE" and d.fieldPath == "search" for d in res_bad_json.diagnostics)


def test_r4_b2_03_regex_groups_flags_missing_groups_and_anti_redos_budgets() -> None:
    from core.css_subset import SelectorValidationError

    tree = parse_html_lxml("<div id='t'>章节：<span>第12章 黎明(可选)</span></div>")
    # Flags i/m/s + group extraction
    ok_ext = extract_rule_field(
        tree,
        rule_type="xpath",
        selector="//span",
        extract="text",
        attr=None,
        scope="document",
        regex_pattern="^(第\\d+章)\\s+(?:([a-z]+)|(\\S+))",
        regex_group=1,
        regex_flags="is",
        base_page_url="https://fixture.example.test/b",
        allowed_origin="https://fixture.example.test",
    )
    assert ok_ext.value == "第12章"

    # Unmatched optional group (group 2 did not participate while group 3 did) -> explicit REGEX_GROUP_UNMATCHED
    unmatched = extract_rule_field(
        tree,
        rule_type="xpath",
        selector="//span",
        extract="text",
        attr=None,
        scope="document",
        regex_pattern="(missing)?(第\\d+章)",
        regex_group=1,
        regex_flags="",
        base_page_url="https://fixture.example.test/b",
        allowed_origin="https://fixture.example.test",
        required=True,
    )
    assert unmatched.error_code == "REGEX_GROUP_UNMATCHED"
    assert unmatched.error_field_subpath == "regex.group"

    # Missing match -> REGEX_NO_MATCH
    no_match = extract_rule_field(
        tree,
        rule_type="xpath",
        selector="//span",
        extract="text",
        attr=None,
        scope="document",
        regex_pattern="^绝对不可能匹配(.+)$",
        regex_group=1,
        base_page_url="https://fixture.example.test/b",
        allowed_origin="https://fixture.example.test",
        required=True,
    )
    assert no_match.error_code == "REGEX_NO_MATCH"
    assert no_match.error_field_subpath == "regex"

    # Validation checks: out-of-range group, anti-ReDoS nested quantifier, length, AST nodes, repeat bound, input size
    with pytest.raises(SelectorValidationError) as exc_grp:
        validate_regex_rule("^abc$", group=1)
    assert exc_grp.value.code == "REGEX_GROUP_OUT_OF_RANGE"

    for redos_pat in ("(a+)+", "([a-z]+)*", "(?:a|aa)+"):
        with pytest.raises(SelectorValidationError) as exc_redos:
            validate_regex_rule(redos_pat, group=0)
        assert exc_redos.value.code == "REGEX_UNSAFE_QUANTIFIER"

    with pytest.raises(SelectorValidationError) as exc_rlen:
        validate_regex_rule("a" * (MAX_REGEX_PATTERN_LENGTH + 1), group=0)
    assert exc_rlen.value.code == "REGEX_TOO_LONG"

    with pytest.raises(SelectorValidationError) as exc_rast:
        validate_regex_rule("a*" * 65, group=0)
    assert exc_rast.value.code == "REGEX_TOO_COMPLEX"

    with pytest.raises(SelectorValidationError) as exc_rrep:
        validate_regex_rule(f"a{{{MAX_REGEX_REPEAT_BOUND + 5}}}", group=0)
    assert exc_rrep.value.code == "REGEX_REPEAT_TOO_LARGE"

    huge_tree = parse_html_lxml("<div id='big'>" + ("a" * (MAX_REGEX_INPUT_CHARS + 50)) + "</div>")
    huge_ext = extract_rule_field(
        huge_tree,
        rule_type="xpath",
        selector="//div[@id='big']",
        extract="text",
        attr=None,
        scope="document",
        regex_pattern="^(a+)$",
        regex_group=1,
        base_page_url="https://fixture.example.test/b",
        allowed_origin="https://fixture.example.test",
    )
    assert huge_ext.error_code == "REGEX_INPUT_TOO_LARGE"


def test_r4_b2_04_adapter_and_community_offline_parity_and_golden_compat(tmp_path: Path) -> None:
    # 1. Golden fixtures & canonical spec SHA-256 unchanged
    valid_v1_raw = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    val_v1 = validate_source(valid_v1_raw)
    assert val_v1.valid and val_v1.spec is not None
    assert "ruleType" not in val_v1.spec.model_dump(mode="json", exclude_none=True)["detail"]["title"]

    leg_golden = Legado3Adapter().export(val_v1.spec, "3.26101819")
    assert leg_golden.sha256[:12] == "f6f7aa314b96"
    same_raw = json.loads((FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json").read_text(encoding="utf-8"))
    cnr_golden = CodeNovelReaderAdapter().export(validate_source(same_raw).spec, "0.7.4")  # type: ignore[arg-type]
    assert cnr_golden.sha256[:12] == "51e44954b307"

    # 2. Hybrid spec exports on Legado 3.26101819 and blocks cleanly on Code Novel Reader 0.7.4
    hybrid_raw = _build_hybrid_batch2_spec()
    hybrid_spec = validate_source(hybrid_raw).spec
    assert hybrid_spec is not None
    samples = _hybrid_stage_samples()

    chain_res = run_chain_test_by_stage(hybrid_spec, samples, keyword="星海")
    assert chain_res.ok, chain_res.diagnostics

    leg_adapter = Legado3Adapter()
    leg_chk = leg_adapter.check(
        hybrid_spec,
        "3.26101819",
        content_samples=[samples["content"]],
        toc_sample=samples["toc"],
    )
    assert leg_chk.ok, leg_chk.diagnostics
    leg_art = leg_adapter.export(
        hybrid_spec,
        "3.26101819",
        content_samples=[samples["content"]],
        toc_sample=samples["toc"],
    )
    leg_payload = json.loads(leg_art.content)[0]
    assert leg_payload["ruleSearch"]["bookList"] == "@Json:$.data.books[*]"
    assert leg_payload["ruleSearch"]["name"] == "@Json:$.name##^《(.+)》$##$1###"
    assert leg_payload["ruleBookInfo"]["name"].startswith("@XPath:")
    assert "##^书名：(.+)$##$1###" in leg_payload["ruleBookInfo"]["name"]
    assert leg_payload["ruleToc"]["chapterList"] == "@css:#chapter-list > li > a"
    assert leg_payload["ruleContent"]["content"].startswith("@XPath:")

    # Legado unsupported edge cases:
    # 2a. Indefinite JSONPath on scalar field -> ADAPTER_LEGADO_JSONPATH_SCALAR_LIST_UNSUPPORTED
    bad_leg_json = _build_hybrid_batch2_spec()
    bad_leg_json["search"]["title"]["selector"] = "$.titles[*]"
    chk_leg_json = leg_adapter.check(validate_source(bad_leg_json).spec, "3.26101819")  # type: ignore[arg-type]
    assert not chk_leg_json.ok
    assert any(
        d.code == "ADAPTER_LEGADO_JSONPATH_SCALAR_LIST_UNSUPPORTED" and d.fieldPath == "search.title.selector"
        for d in chk_leg_json.diagnostics
    )

    # 2b. Lookaround / word boundary in regex -> ADAPTER_LEGADO_REGEX_CONTEXT_ASSERTION_UNSUPPORTED
    bad_leg_regex = _build_hybrid_batch2_spec()
    bad_leg_regex["detail"]["title"]["regex"] = {"pattern": r"(?<=书名：)\S+", "group": 0, "flags": ""}
    chk_leg_re = leg_adapter.check(validate_source(bad_leg_regex).spec, "3.26101819")  # type: ignore[arg-type]
    assert not chk_leg_re.ok
    assert any(
        d.code == "ADAPTER_LEGADO_REGEX_CONTEXT_ASSERTION_UNSUPPORTED"
        and d.fieldPath == "detail.title.regex.pattern"
        for d in chk_leg_re.diagnostics
    )

    # 2c. JsoupXpath unsupported function -> ADAPTER_LEGADO_XPATH_UNSUPPORTED
    bad_leg_xp = _build_hybrid_batch2_spec()
    bad_leg_xp["detail"]["author"]["selector"] = "substring-after(//div[@class='detail-author'], '：')"
    chk_leg_xp = leg_adapter.check(validate_source(bad_leg_xp).spec, "3.26101819")  # type: ignore[arg-type]
    assert not chk_leg_xp.ok
    assert any(
        d.code == "ADAPTER_LEGADO_XPATH_UNSUPPORTED" and d.fieldPath == "detail.author.selector"
        for d in chk_leg_xp.diagnostics
    )

    # 3. Code Novel Reader 0.7.4 blocks XPath, JSONPath, and Regex with field-level diagnostics
    cnr_adapter = CodeNovelReaderAdapter()
    cnr_chk = cnr_adapter.check(hybrid_spec, "0.7.4")
    assert not cnr_chk.ok
    cnr_codes = {(d.code, d.fieldPath) for d in cnr_chk.diagnostics}
    assert ("ADAPTER_CNR_JSONPATH_UNSUPPORTED", "search.listRuleType") in cnr_codes
    assert ("ADAPTER_CNR_JSONPATH_UNSUPPORTED", "search.title.ruleType") in cnr_codes
    assert ("ADAPTER_CNR_REGEX_UNSUPPORTED", "search.title.regex") in cnr_codes
    assert ("ADAPTER_CNR_XPATH_UNSUPPORTED", "detail.title.ruleType") in cnr_codes
    assert ("ADAPTER_CNR_REGEX_UNSUPPORTED", "detail.title.regex") in cnr_codes
    assert ("ADAPTER_CNR_XPATH_UNSUPPORTED", "content.body.ruleType") in cnr_codes
    assert ("ADAPTER_CNR_REGEX_UNSUPPORTED", "content.body.regex") in cnr_codes

    with pytest.raises(AdapterExportError) as exc_cnr:
        cnr_adapter.export(hybrid_spec, "0.7.4")
    assert any(d.code == "ADAPTER_CNR_JSONPATH_UNSUPPORTED" for d in exc_cnr.value.check_result.diagnostics)


@pytest.mark.asyncio
async def test_r4_b2_05_local_api_hybrid_loop_historical_replay_and_legacy_migration(tmp_path: Path) -> None:
    # 1. Verify legacy_v0001_sample.db upgrades cleanly to 0014_snapshot_retention
    legacy_db = tmp_path / "legacy-b2" / "studio.db"
    legacy_db.parent.mkdir(parents=True, exist_ok=True)
    import shutil

    shutil.copy2(FIXTURES_DIR / "db" / "legacy_v0001_sample.db", legacy_db)
    run_sqlite_migrations(legacy_db)
    with sqlite3.connect(str(legacy_db)) as conn:
        rev_row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
        assert rev_row is not None and rev_row[0] == "0014_snapshot_retention"
        cols = {r[1] for r in conn.execute("PRAGMA table_info(page_snapshots)").fetchall()}
        assert "sample_format" in cols

    # 2. Full Local Engine HTTP API loop: preview (fail+pass), debug JSON vs HTML, chain test, immutable v1,
    #    mutate draft, replay v1 (must pass!), Legado pass vs CNR block.
    data_dir = tmp_path / "local-b2-data"
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=data_dir))
    base_url = f"http://127.0.0.1:{port}"
    hybrid_spec = _build_hybrid_batch2_spec()
    samples = _hybrid_stage_samples()

    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=base_url) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base_url})
            headers = {"Origin": base_url, "Authorization": f"Bearer {sess.json()['token']}"}

            # Capabilities check
            caps_resp = await client.get("/api/v1/system/capabilities", headers=headers)
            assert caps_resp.status_code == 200
            caps_map = {c["id"]: c for c in caps_resp.json()["adapters"]}
            assert caps_map["legado-3"]["xpath"] is True
            assert caps_map["legado-3"]["jsonpath"] is True
            assert caps_map["legado-3"]["regexPostProcess"] is True
            assert caps_map["code-novel-reader"]["xpath"] is False
            assert caps_map["code-novel-reader"]["jsonpath"] is False
            assert caps_map["code-novel-reader"]["regexPostProcess"] is False

            create = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "Batch2 API Mixed", "baseUrl": "https://fixture.example.test", "initialSpec": hybrid_spec},
            )
            assert create.status_code == 201, create.text
            proj = create.json()
            pid = proj["project"]["projectId"]
            wid = proj["project"]["websiteId"]
            sid = proj["project"]["sourceId"]
            rev = proj["project"]["revision"]

            # Capture JSON search + HTML detail/toc/content
            for st in ("search", "detail", "toc", "content"):
                ps = samples[st]
                cap = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={
                        "stage": st,
                        "mode": "manual",
                        "pageUrl": ps.pageUrl,
                        "html": ps.html,
                        "sampleFormat": ps.sampleFormat,
                        "expectedRevision": rev,
                    },
                )
                assert cap.status_code == 200, cap.text
                assert cap.json()["snapshot"]["sampleFormat"] == ps.sampleFormat
                rev = cap.json()["projectRevision"]

            # Preview error with fieldPath (e.g., unmatched regex on detail.title)
            broken_preview_spec = json.loads(json.dumps(hybrid_spec))
            broken_preview_spec["detail"]["title"]["regex"]["pattern"] = "^不存在：(.+)$"
            prev_bad = await client.post(
                "/api/v1/rules/preview",
                headers=headers,
                json={
                    "projectId": pid,
                    "spec": broken_preview_spec,
                    "stage": "detail",
                    "pageUrl": samples["detail"].pageUrl,
                    "html": samples["detail"].html,
                    "sampleFormat": "html",
                },
            )
            assert prev_bad.status_code == 200
            assert prev_bad.json()["ok"] is False
            assert any(
                d["fieldPath"].startswith("detail.title") and d["code"] == "REGEX_NO_MATCH"
                for d in prev_bad.json()["diagnostics"]
            )

            # Passing preview on JSON search
            prev_search = await client.post(
                "/api/v1/rules/preview",
                headers=headers,
                json={
                    "projectId": pid,
                    "spec": hybrid_spec,
                    "stage": "search",
                    "pageUrl": samples["search"].pageUrl,
                    "html": samples["search"].html,
                    "sampleFormat": "json",
                },
            )
            assert prev_search.status_code == 200 and prev_search.json()["ok"] is True
            assert prev_search.json()["extracted"][0]["title"] == "星海归途"

            # Stage debug on JSON search -> domTree.root is None and fieldHits include ruleType & regex
            dbg_search = await client.post(
                f"/api/v1/projects/{pid}/debug/stage",
                headers=headers,
                json={"stage": "search"},
            )
            assert dbg_search.status_code == 200, dbg_search.text
            dbg_json = dbg_search.json()
            assert dbg_json["snapshot"]["sampleFormat"] == "json"
            dom_resp = await client.get(
                f"/api/v1/snapshots/{dbg_json['snapshot']['snapshotId']}/dom-tree",
                headers=headers,
            )
            assert dom_resp.status_code == 200 and dom_resp.json()["root"] is None
            assert dom_resp.json()["totalElements"] == 0
            title_hit = next(h for h in dbg_json["fieldHits"] if h["fieldPath"] == "search.title")
            assert title_hit["ruleType"] == "jsonpath"
            assert title_hit["regex"]["pattern"] == "^《(.+)》$"

            # Run 4-stage chain test -> Save formal v1
            run1 = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": pid, "keyword": "星海"},
            )
            assert run1.status_code == 200 and run1.json()["ok"] is True, run1.text

            ver1 = await client.post(
                f"/api/v1/sources/{sid}/versions",
                headers=headers,
                json={"expectedRevision": rev, "origin": "manual", "changeSummary": "混合规则正式版 v1"},
            )
            assert ver1.status_code == 201, ver1.text
            v1_id = ver1.json()["versionId"]

            detail_after_v1 = await client.get(f"/api/v1/projects/{pid}", headers=headers)
            rev = detail_after_v1.json()["project"]["revision"]

            # Mutate draft to broken XPath & different sample, verify historical v1 STILL replays cleanly!
            broken_draft = json.loads(json.dumps(hybrid_spec))
            broken_draft["detail"]["title"]["selector"] = "//div[@id='nonexistent']"
            upd = await client.patch(
                f"/api/v1/projects/{pid}",
                headers=headers,
                json={"expectedRevision": rev, "draftSpec": broken_draft},
            )
            assert upd.status_code == 200, upd.text

            run_draft_broken = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": pid, "keyword": "星海"},
            )
            assert run_draft_broken.status_code == 200 and run_draft_broken.json()["ok"] is False

            replay_v1 = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": pid, "ruleSetId": v1_id, "keyword": "星海"},
            )
            assert replay_v1.status_code == 200 and replay_v1.json()["ok"] is True, replay_v1.text
            assert replay_v1.json()["sampleRefs"]["search"]["sampleFormat"] == "json"

            # Export v1 to Legado vs Code Novel Reader
            leg_exp = await client.post(
                f"/api/v1/sources/{sid}/export",
                headers=headers,
                json={"versionId": v1_id, "adapterId": "legado-3", "targetVersion": "3.26101819"},
            )
            assert leg_exp.status_code == 200, leg_exp.text
            cnr_exp = await client.post(
                f"/api/v1/sources/{sid}/export",
                headers=headers,
                json={"versionId": v1_id, "adapterId": "code-novel-reader", "targetVersion": "0.7.4"},
            )
            assert cnr_exp.status_code == 422
            assert cnr_exp.json()["error"]["code"] == "ADAPTER_CNR_JSONPATH_UNSUPPORTED"

            # Community submission preview/generate + offline validate_community.py & build_community.py parity
            sub_leg_payload = {
                "versionId": v1_id,
                "entryId": "hybrid-batch2-source",
                "revision": 1,
                "displayName": "Batch2 混合规则示例",
                "contributor": "test-user",
                "license": "MIT",
                "changeSummary": "混合 JSONPath + XPath + 正则 + CSS",
                "originType": "controlled-fixture",
                "targets": [
                    {"adapterId": "legado-3", "targetVersion": "3.26101819", "evidenceType": "controlled-fixture"}
                ],
            }
            sub_prev = await client.post(
                f"/api/v1/sources/{sid}/submission-package/preview",
                headers=headers,
                json=sub_leg_payload,
            )
            assert sub_prev.status_code == 200, sub_prev.text
            sub_prev_json = sub_prev.json()
            assert sub_prev_json["eligible"] is True, sub_prev_json["diagnostics"]

            sub_gen = await client.post(
                f"/api/v1/sources/{sid}/submission-package",
                headers=headers,
                json={
                    **sub_leg_payload,
                    "previewToken": sub_prev_json["previewToken"],
                    "expectedPreviewDigest": sub_prev_json["previewDigest"],
                    "userConfirmedPublicFields": True,
                },
            )
            assert sub_gen.status_code == 200, sub_gen.text
            gen_json = sub_gen.json()

            comm_dir = tmp_path / "community-b2"
            sub_dir = comm_dir / "submissions" / "hybrid-batch2-source" / "r1"
            sub_dir.mkdir(parents=True, exist_ok=True)
            (sub_dir / "manifest.json").write_text(gen_json["manifestJson"], encoding="utf-8")
            (sub_dir / "source.json").write_text(gen_json["sourceJson"], encoding="utf-8")

            val_proc = subprocess.run(
                [sys.executable, "scripts/validate_community.py", "--community-dir", str(comm_dir), "--allow-empty-baseline"],
                capture_output=True,
                text=True,
                check=False,
            )
            assert val_proc.returncode == 0, val_proc.stdout + val_proc.stderr

            out_dir = tmp_path / "community-b2-built"
            build_proc = subprocess.run(
                [
                    sys.executable,
                    "scripts/build_community.py",
                    "--community-dir",
                    str(comm_dir),
                    "--output-dir",
                    str(out_dir),
                    "--allow-empty-baseline",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            assert build_proc.returncode == 0, build_proc.stdout + build_proc.stderr
            built_legado = list((out_dir / "downloads").rglob("*legado-3*.json"))
            assert len(built_legado) == 1
            built_text = built_legado[0].read_text(encoding="utf-8")
            assert "@Json:$.data.books[*]" in built_text and "@XPath:" in built_text

            # Code Novel Reader target rejected on submission preview, generate (422), and offline gate
            sub_cnr_payload = {
                **sub_leg_payload,
                "targets": [
                    {"adapterId": "code-novel-reader", "targetVersion": "0.7.4", "evidenceType": "controlled-fixture"}
                ],
            }
            cnr_prev = await client.post(
                f"/api/v1/sources/{sid}/submission-package/preview",
                headers=headers,
                json=sub_cnr_payload,
            )
            assert cnr_prev.status_code == 200 and cnr_prev.json()["eligible"] is False
            assert any(
                d["code"] in ("ADAPTER_CNR_JSONPATH_UNSUPPORTED", "SUBMISSION_ADAPTER_INCOMPATIBLE")
                for d in cnr_prev.json()["diagnostics"]
            )
            cnr_gen = await client.post(
                f"/api/v1/sources/{sid}/submission-package",
                headers=headers,
                json={**sub_cnr_payload, "userConfirmedPublicFields": True},
            )
            assert cnr_gen.status_code == 422

            man_tamper = json.loads((sub_dir / "manifest.json").read_text(encoding="utf-8"))
            man_tamper["targets"].append(
                {
                    "adapterId": "code-novel-reader",
                    "targetVersion": "0.7.4",
                    "compatibilityStatus": "fixture-verified",
                    "evidenceType": "controlled-fixture",
                }
            )
            (sub_dir / "manifest.json").write_text(json.dumps(man_tamper, ensure_ascii=False, indent=2), encoding="utf-8")
            tamper_proc = subprocess.run(
                [sys.executable, "scripts/validate_community.py", "--community-dir", str(comm_dir), "--allow-empty-baseline"],
                capture_output=True,
                text=True,
                check=False,
            )
            assert tamper_proc.returncode != 0
            assert "ADAPTER_CNR_" in tamper_proc.stdout or "ADAPTER_CNR_" in tamper_proc.stderr


@pytest.mark.asyncio
async def test_r4_b2_06_interruptible_regex_budget_recovery_and_xpath_budget_distinction(tmp_path: Path) -> None:
    # 1. Regex that passes static syntax/anti-ReDoS validation & input length budget (400 chars << 200,000)
    #    but takes extreme backtracking time at runtime MUST be killed by the interruptible worker within ~0.5s.
    slow_pattern = "a*a*a*a*a*b"
    slow_input = "a" * 400
    assert len(slow_input) < MAX_REGEX_INPUT_CHARS
    validate_regex_rule(slow_pattern, group=0)

    slow_spec_dict = _build_hybrid_batch2_spec()
    slow_spec_dict["detail"]["title"]["regex"] = {"pattern": slow_pattern, "group": 0, "flags": ""}
    slow_spec = validate_source(slow_spec_dict).spec
    assert slow_spec is not None

    slow_sample = PageSample(
        pageUrl="https://fixture.example.test/book/2001.html",
        stage="detail",
        inputKind="fixture",
        sampleFormat="html",
        html=(
            "<!doctype html><html><body><div id='book-detail'>"
            f"<h1 class='detail-title'>{slow_input}</h1>"
            "<div class='detail-author'>作者：<span>陆行舟</span></div>"
            "</div></body></html>"
        ),
    )

    # Independent watchdog ensures unit execution aborts quickly instead of hanging
    t0 = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(run_stage_test, slow_spec, "detail", slow_sample)
        timeout_res = fut.result(timeout=4.0)
    elapsed_unit = time.monotonic() - t0
    assert elapsed_unit < 3.0
    assert timeout_res.ok is False
    assert any(
        d.code == "RULE_BUDGET_EXCEEDED" and d.fieldPath == "detail.title.regex"
        for d in timeout_res.diagnostics
    ), timeout_res.diagnostics

    # Subsequent healthy regex request immediately recovers cleanly (fresh worker spawned transparently)
    ok_spec_dict = _build_hybrid_batch2_spec()
    ok_spec = validate_source(ok_spec_dict).spec
    assert ok_spec is not None
    ok_sample = _hybrid_stage_samples()["detail"]
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        ok_res = pool.submit(run_stage_test, ok_spec, "detail", ok_sample).result(timeout=4.0)
    assert ok_res.ok is True and ok_res.extracted["title"] == "星海归途" and ok_res.extracted["author"] == "陆行舟"

    # Verify same interruptible budget + clean recovery over HTTP Preview API
    data_dir = tmp_path / "b2-budget-http"
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=data_dir))
    base_url = f"http://127.0.0.1:{port}"
    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base_url})
            headers = {"Origin": base_url, "Authorization": f"Bearer {sess.json()['token']}"}
            proj = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "Regex Budget HTTP", "baseUrl": "https://fixture.example.test", "initialSpec": slow_spec_dict},
            )
            pid = proj.json()["project"]["projectId"]

            prev_timeout = await client.post(
                "/api/v1/rules/preview",
                headers=headers,
                json={
                    "projectId": pid,
                    "spec": slow_spec_dict,
                    "stage": "detail",
                    "pageUrl": slow_sample.pageUrl,
                    "html": slow_sample.html,
                    "sampleFormat": "html",
                },
            )
            assert prev_timeout.status_code == 200
            prev_json = prev_timeout.json()
            assert prev_json["ok"] is False
            assert any(
                d["code"] == "RULE_BUDGET_EXCEEDED" and d["fieldPath"] == "detail.title.regex"
                for d in prev_json["diagnostics"]
            ), prev_json["diagnostics"]

            prev_recover = await client.post(
                "/api/v1/rules/preview",
                headers=headers,
                json={
                    "projectId": pid,
                    "spec": ok_spec_dict,
                    "stage": "detail",
                    "pageUrl": ok_sample.pageUrl,
                    "html": ok_sample.html,
                    "sampleFormat": "html",
                },
            )
            assert prev_recover.status_code == 200
            assert prev_recover.json()["ok"] is True
            assert prev_recover.json()["extracted"]["title"] == "星海归途"

    # 2. XPath pre-execution depth cap vs post-execution elapsed check
    from core.css_subset import SelectorValidationError

    deep_xpath = "//div[@id='a'][.//span[.//em[@class='x']]]"
    assert MAX_XPATH_PREDICATE_DEPTH == 2
    with pytest.raises(SelectorValidationError) as exc_depth:
        validate_xpath_expression(deep_xpath, scope="document")
    assert exc_depth.value.code == "XPATH_TOO_COMPLEX"

    tree = parse_html_lxml(ok_sample.html)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        xp_res, xp_code, _ = pool.submit(
            lambda: select_xpath_nodes(tree, "//div[@id='book-detail']/h1", scope="document", max_execution_ms=0.0)
        ).result(timeout=4.0)
    assert xp_res == [] and xp_code == "RULE_BUDGET_EXCEEDED"


@pytest.mark.asyncio
async def test_r4_b2_07_xpath_item_isolation_two_rows_and_eval_error_diagnostics(tmp_path: Path) -> None:
    # 1. Lexical rejection of absolute paths / escaping axes even inside groups, predicates, or calls on scope='item'
    for escaping_expr in (
        "(//a)",
        "(/html/body//a)",
        ".//a[//h1]",
        ".//a[@href = //a/@href]",
        "string(//h1)",
        "concat(.//a, //b)",
        "(.//a | //b)",
        ".//a[parent::div]",
        "following-sibling::div//a",
        "preceding-sibling::div//a",
    ):
        bad = _build_hybrid_batch2_spec()
        bad["toc"]["listRuleType"] = "xpath"
        bad["toc"]["listSelector"] = "//ul[@id='chapter-list']/li"
        bad["toc"]["title"] = {
            "ruleType": "xpath",
            "selector": escaping_expr,
            "extract": "text",
            "scope": "item",
        }
        val = validate_source(bad)
        assert not val.valid, f"Expected rejection for {escaping_expr}"
        assert any(
            d.code == "XPATH_ITEM_SCOPE_MUST_BE_RELATIVE" and d.fieldPath == "toc.title.selector"
            for d in val.diagnostics
        ), (escaping_expr, val.diagnostics)

    # Valid relative union + predicate + operator 'div' on HTML tag name MUST still pass
    good = _build_hybrid_batch2_spec()
    good["toc"]["listRuleType"] = "xpath"
    good["toc"]["listSelector"] = "//ul[@id='chapter-list']/li"
    good["toc"]["title"] = {
        "ruleType": "xpath",
        "selector": "(.//div/a[@class='c'] | .//span[position()=1])",
        "extract": "text",
        "scope": "item",
    }
    good["toc"]["chapterUrl"] = {
        "ruleType": "xpath",
        "selector": ".//a",
        "extract": "attr",
        "attr": "href",
        "scope": "item",
    }
    assert validate_source(good).valid

    # 2. Two-row HTML isolation in search & toc XPath stages (no cross-row or outer-heading leakage)
    base_origin = "https://fixture.example.test"
    search_html_2rows = (
        "<!doctype html><html><body>"
        "<h1>外层干扰标题</h1>"
        "<div id='search-results'>"
        "<div class='row'><a class='title' href='/book/101.html'>星海一号</a><span class='author'>作者甲</span></div>"
        "<div class='row'><a class='title' href='/book/102.html'>星海二号</a><span class='author'>作者乙</span></div>"
        "</div>"
        "</body></html>"
    )
    toc_html_2rows = (
        "<!doctype html><html><body>"
        "<h1>外层书籍标题</h1>"
        "<ul id='chapter-list'>"
        "<li><a href='/book/101/ch-1.html'>第一章 启航</a></li>"
        "<li><a href='/book/101/ch-2.html'>第二章 星门</a></li>"
        "</ul>"
        "</body></html>"
    )
    detail_html = (
        "<!doctype html><html><body>"
        "<div id='book-detail'><h1 class='detail-title'>书名：星海一号</h1></div>"
        "</body></html>"
    )
    content_html = (
        "<!doctype html><html><body>"
        "<div id='chapter-content'><p>飞船穿过第一星门。</p></div>"
        "</body></html>"
    )

    iso_spec_dict = {
        "schemaVersion": 1,
        "id": "44444444-5555-4666-8777-888888888888",
        "kind": "novel",
        "name": "XPath 两行隔离示例",
        "baseUrl": base_origin,
        "search": {
            "method": "GET",
            "charset": "utf-8",
            "urlTemplate": f"{base_origin}/search?q={{keyword}}",
            "listRuleType": "xpath",
            "listSelector": "//div[@id='search-results']/div[@class='row']",
            "title": {"ruleType": "xpath", "selector": ".//a[@class='title']", "extract": "text", "scope": "item"},
            "bookUrl": {"ruleType": "xpath", "selector": ".//a[@class='title']", "extract": "attr", "attr": "href", "scope": "item"},
            "author": {"ruleType": "xpath", "selector": ".//span[@class='author']", "extract": "text", "scope": "item"},
        },
        "detail": {
            "title": {"ruleType": "xpath", "selector": "//div[@id='book-detail']/h1", "extract": "text", "scope": "document"},
        },
        "toc": {
            "listRuleType": "xpath",
            "listSelector": "//ul[@id='chapter-list']/li",
            "title": {"ruleType": "xpath", "selector": ".//a", "extract": "text", "scope": "item"},
            "chapterUrl": {"ruleType": "xpath", "selector": ".//a", "extract": "attr", "attr": "href", "scope": "item"},
        },
        "content": {
            "body": {"ruleType": "xpath", "selector": "//div[@id='chapter-content']", "extract": "text", "scope": "document"},
        },
    }
    iso_spec = validate_source(iso_spec_dict).spec
    assert iso_spec is not None

    samples = {
        "search": PageSample(pageUrl=f"{base_origin}/search?q=%E6%98%9F%E6%B5%B7", stage="search", inputKind="fixture", sampleFormat="html", html=search_html_2rows),
        "detail": PageSample(pageUrl=f"{base_origin}/book/101.html", stage="detail", inputKind="fixture", sampleFormat="html", html=detail_html),
        "toc": PageSample(pageUrl=f"{base_origin}/book/101.html", stage="toc", inputKind="fixture", sampleFormat="html", html=toc_html_2rows),
        "content": PageSample(pageUrl=f"{base_origin}/book/101/ch-1.html", stage="content", inputKind="fixture", sampleFormat="html", html=content_html),
    }

    s_res = run_stage_test(iso_spec, "search", samples["search"])
    assert s_res.ok is True
    assert s_res.extracted == [
        {"title": "星海一号", "bookUrl": f"{base_origin}/book/101.html", "author": "作者甲"},
        {"title": "星海二号", "bookUrl": f"{base_origin}/book/102.html", "author": "作者乙"},
    ]

    t_res = run_stage_test(iso_spec, "toc", samples["toc"])
    assert t_res.ok is True
    assert t_res.extracted == [
        {"title": "第一章 启航", "chapterUrl": f"{base_origin}/book/101/ch-1.html"},
        {"title": "第二章 星门", "chapterUrl": f"{base_origin}/book/101/ch-2.html"},
    ]

    # Direct subtree isolation proof: even calling etree.XPath on detached deepcopy vs select_xpath_nodes
    search_tree = parse_html_lxml(search_html_2rows)
    row0, row1 = search_tree.xpath("//div[@class='row']")
    assert row0.xpath(".//a/text()") == ["星海一号"]
    assert row1.xpath(".//a/text()") == ["星海二号"]
    import copy as _copy
    assert _copy.deepcopy(row0).xpath("//h1") == []

    # 3. Runtime XPath evaluation errors (compile succeeds, evaluation raises XPathEvalError) -> structured fieldPath diagnostics (no 500)
    data_dir = tmp_path / "b2-xpath-eval-err"
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=data_dir))
    base_url = f"http://127.0.0.1:{port}"
    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=base_url) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base_url})
            headers = {"Origin": base_url, "Authorization": f"Bearer {sess.json()['token']}"}

            proj = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "XPath Eval Err", "baseUrl": base_origin, "initialSpec": iso_spec_dict},
            )
            pid = proj.json()["project"]["projectId"]
            wid = proj.json()["project"]["websiteId"]
            rev = proj.json()["project"]["revision"]

            for st in ("search", "detail", "toc", "content"):
                cap = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={
                        "stage": st,
                        "mode": "manual",
                        "pageUrl": samples[st].pageUrl,
                        "html": samples[st].html,
                        "sampleFormat": "html",
                        "expectedRevision": rev,
                    },
                )
                assert cap.status_code == 200
                rev = cap.json()["projectRevision"]

            # 3a. Failing listSelector: //div[unknown_fn()]
            bad_list_spec = json.loads(json.dumps(iso_spec_dict))
            bad_list_spec["search"]["listSelector"] = "//div[unknown_fn()]"
            assert validate_source(bad_list_spec).valid
            prev_list = await client.post(
                "/api/v1/rules/preview",
                headers=headers,
                json={
                    "projectId": pid,
                    "spec": bad_list_spec,
                    "stage": "search",
                    "pageUrl": samples["search"].pageUrl,
                    "html": samples["search"].html,
                    "sampleFormat": "html",
                },
            )
            assert prev_list.status_code == 200
            pl_json = prev_list.json()
            assert pl_json["ok"] is False
            assert any(
                d["code"] == "XPATH_EVAL_ERROR" and d["fieldPath"] == "search.listSelector"
                for d in pl_json["diagnostics"]
            ), pl_json["diagnostics"]

            # 3b. Failing item field selector: .//a[unknown_fn()] in preview + 4-stage chain
            bad_sfield_spec = json.loads(json.dumps(iso_spec_dict))
            bad_sfield_spec["search"]["title"]["selector"] = ".//a[unknown_fn()]"
            prev_sf = await client.post(
                "/api/v1/rules/preview",
                headers=headers,
                json={
                    "projectId": pid,
                    "spec": bad_sfield_spec,
                    "stage": "search",
                    "pageUrl": samples["search"].pageUrl,
                    "html": samples["search"].html,
                    "sampleFormat": "html",
                },
            )
            assert prev_sf.status_code == 200
            psf_json = prev_sf.json()
            assert psf_json["ok"] is False
            assert any(
                d["code"] == "XPATH_EVAL_ERROR" and d["fieldPath"] == "search.title.selector"
                for d in psf_json["diagnostics"]
            ), psf_json["diagnostics"]

            upd1 = await client.patch(
                f"/api/v1/projects/{pid}",
                headers=headers,
                json={"expectedRevision": rev, "draftSpec": bad_sfield_spec},
            )
            assert upd1.status_code == 200
            rev = upd1.json()["project"]["revision"]
            chain1 = await client.post("/api/v1/tests/runs", headers=headers, json={"projectId": pid, "keyword": "星海"})
            assert chain1.status_code == 200 and chain1.json()["ok"] is False
            assert any(
                d["code"] == "XPATH_EVAL_ERROR" and d["fieldPath"] == "search.title.selector"
                for d in chain1.json()["diagnostics"]
            ), chain1.json()["diagnostics"]

            # 3c. Failing document field selector: detail.title = substring('abc') in preview + 4-stage chain
            bad_dfield_spec = json.loads(json.dumps(iso_spec_dict))
            bad_dfield_spec["detail"]["title"]["selector"] = "substring('abc')"
            prev_df = await client.post(
                "/api/v1/rules/preview",
                headers=headers,
                json={
                    "projectId": pid,
                    "spec": bad_dfield_spec,
                    "stage": "detail",
                    "pageUrl": samples["detail"].pageUrl,
                    "html": samples["detail"].html,
                    "sampleFormat": "html",
                },
            )
            assert prev_df.status_code == 200
            pdf_json = prev_df.json()
            assert pdf_json["ok"] is False
            assert any(
                d["code"] == "XPATH_EVAL_ERROR" and d["fieldPath"] == "detail.title.selector"
                for d in pdf_json["diagnostics"]
            ), pdf_json["diagnostics"]

            upd2 = await client.patch(
                f"/api/v1/projects/{pid}",
                headers=headers,
                json={"expectedRevision": rev, "draftSpec": bad_dfield_spec},
            )
            assert upd2.status_code == 200
            chain2 = await client.post("/api/v1/tests/runs", headers=headers, json={"projectId": pid, "keyword": "星海"})
            assert chain2.status_code == 200 and chain2.json()["ok"] is False
            assert any(
                d["code"] == "XPATH_EVAL_ERROR" and d["fieldPath"] == "detail.title.selector"
                for d in chain2.json()["diagnostics"]
            ), chain2.json()["diagnostics"]


@pytest.mark.asyncio
async def test_r4_b2_08_legado_scoped_python_regex_flags_and_portable_parity(tmp_path: Path) -> None:
    legado = Legado3Adapter()
    samples = _hybrid_stage_samples()

    from adapters.legado3 import _has_legado_python_only_regex_syntax

    assert _has_legado_python_only_regex_syntax("(?iL:abc)") is True
    assert _has_legado_python_only_regex_syntax(r"\(?a:abc\)") is False
    assert _has_legado_python_only_regex_syntax("[(?a:abc)]") is False

    # 1. All Python-only global & scoped inline modifiers valid in Python str regex MUST be rejected consistently
    blocked_patterns = (
        "(?a:书名：(.+))",
        "(?ai:书名：(.+))",
        "(?a-i:书名：(.+))",
        "(?u:书名：(.+))",
        "(?a)书名：(.+)",
        "(?P<t>书名：(.+))",
        "(?#note)书名：(.+)",
    )
    for bad_pat in blocked_patterns:
        sp_raw = _build_hybrid_batch2_spec()
        sp_raw["detail"]["title"]["regex"] = {"pattern": bad_pat, "group": 1, "flags": ""}
        sp = validate_source(sp_raw).spec
        assert sp is not None
        chk = legado.check(sp, "3.26101819", content_samples=[samples["content"]], toc_sample=samples["toc"])
        assert not chk.ok, f"Expected block for {bad_pat}"
        assert any(
            d.code == "ADAPTER_LEGADO_REGEX_UNSUPPORTED_SYNTAX" and d.fieldPath == "detail.title.regex.pattern"
            for d in chk.diagnostics
        ), (bad_pat, chk.diagnostics)
        with pytest.raises(AdapterExportError) as exc_exp:
            legado.export(sp, "3.26101819", content_samples=[samples["content"]], toc_sample=samples["toc"])
        assert any(
            d.code == "ADAPTER_LEGADO_REGEX_UNSUPPORTED_SYNTAX" and d.fieldPath == "detail.title.regex.pattern"
            for d in exc_exp.value.check_result.diagnostics
        )

    # 2. Verify workbench check, export, submission preview/generate, and offline community validate_community agree
    #    on BOTH blocked (?a:...) and portable (?i:书名)：(.+)
    bad_pat_spec = _build_hybrid_batch2_spec()
    bad_pat_spec["detail"]["title"]["regex"] = {"pattern": "(?a:书名)：(.+)", "group": 1, "flags": ""}
    portable_spec = _build_hybrid_batch2_spec()
    portable_spec["detail"]["title"]["regex"] = {"pattern": "(?i:书名)：(.+)", "group": 1, "flags": ""}

    # Portable inline-flag (?i:...), (?s), (?m), (?i-m:...) MUST pass Studio extraction + Legado export + Java Pattern check
    port_parsed = validate_source(portable_spec).spec
    assert port_parsed is not None
    chain_port = run_chain_test_by_stage(port_parsed, samples, keyword="星海")
    assert chain_port.ok, chain_port.diagnostics
    port_chk = legado.check(port_parsed, "3.26101819", content_samples=[samples["content"]], toc_sample=samples["toc"])
    assert port_chk.ok, port_chk.diagnostics
    port_exp = legado.export(port_parsed, "3.26101819", content_samples=[samples["content"]], toc_sample=samples["toc"])
    assert "##(?i:书名)：(.+)##$1###" in json.loads(port_exp.content)[0]["ruleBookInfo"]["name"]

    # Java host parity cross-check (if javac/java installed)
    java_exe = shutil.which("java")
    if java_exe:
        java_probe = tmp_path / "LegadoRegexCheck.java"
        java_probe.write_text(
            """
import java.util.regex.*;
public class LegadoRegexCheck {
    public static void main(String[] args) {
        String[] bad = {"(?a:abc)", "(?ai:abc)", "(?iL:abc)", "(?a)abc", "(?P<t>abc)", "(?#note)abc"};
        for (String b : bad) {
            try { Pattern.compile(b); System.out.println("UNEXPECTED_OK:" + b); System.exit(2); }
            catch (PatternSyntaxException ok) {}
        }
        String[][] good = {
            {"(?i:book):\\\\s*(.+)", "BOOK: Nebula", "$1"},
            {"(?i)^title:\\\\s*(.+)$", "Title: Star", "$1"},
            {"(?s)^(.+?)\\\\n\\\\[AD\\\\]", "L1\\nL2\\n[AD]", "$1"},
            {"(?i-m:abc)", "ABC", "$0"}
        };
        for (String[] g : good) {
            Pattern p = Pattern.compile(g[0]);
            Matcher m = p.matcher(g[1]);
            if (!m.find()) System.exit(3);
            System.out.println(m.group(0).replaceFirst(g[0], g[2]).replace("\\n", "|"));
        }
    }
}
""".strip(),
            encoding="utf-8",
        )
        jr = subprocess.run([java_exe, str(java_probe)], capture_output=True, text=True, check=False)
        assert jr.returncode == 0, jr.stdout + jr.stderr
        assert jr.stdout.strip().splitlines() == ["Nebula", "Star", "L1|L2", "ABC"]

    data_dir = tmp_path / "b2-legado-regex-http"
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=data_dir))
    base_url = f"http://127.0.0.1:{port}"
    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=base_url) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base_url})
            headers = {"Origin": base_url, "Authorization": f"Bearer {sess.json()['token']}"}

            proj = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "Legado Regex Gate", "baseUrl": "https://fixture.example.test", "initialSpec": bad_pat_spec},
            )
            pid = proj.json()["project"]["projectId"]
            wid = proj.json()["project"]["websiteId"]
            sid = proj.json()["project"]["sourceId"]
            rev = proj.json()["project"]["revision"]

            for st in ("search", "detail", "toc", "content"):
                ps = samples[st]
                cap = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={"stage": st, "mode": "manual", "pageUrl": ps.pageUrl, "html": ps.html, "sampleFormat": ps.sampleFormat, "expectedRevision": rev},
                )
                assert cap.status_code == 200
                rev = cap.json()["projectRevision"]

            # Save v1 with blocked (?a:...) regex (valid in Studio local runner, blocked ONLY by Legado adapter!)
            run_bad = await client.post("/api/v1/tests/runs", headers=headers, json={"projectId": pid, "keyword": "星海"})
            assert run_bad.status_code == 200 and run_bad.json()["ok"] is True
            v1_bad = await client.post(
                f"/api/v1/sources/{sid}/versions",
                headers=headers,
                json={"expectedRevision": rev, "origin": "manual", "changeSummary": "含(?a:...)的本地有效版"},
            )
            assert v1_bad.status_code == 201
            v1_bad_id = v1_bad.json()["versionId"]
            rev = (await client.get(f"/api/v1/projects/{pid}", headers=headers)).json()["project"]["revision"]
            run_bad_v1 = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": pid, "ruleSetId": v1_bad_id, "keyword": "星海"},
            )
            assert run_bad_v1.status_code == 200 and run_bad_v1.json()["ok"] is True

            # Workbench check, export, and submission preview/generate all reject (?a:...) identically
            chk_http_bad = await client.post(
                "/api/v1/adapters/legado-3/check",
                headers=headers,
                json={"sourceId": sid, "versionId": v1_bad_id, "targetVersion": "3.26101819"},
            )
            assert chk_http_bad.status_code == 200 and chk_http_bad.json()["ok"] is False
            assert any(
                d["code"] == "ADAPTER_LEGADO_REGEX_UNSUPPORTED_SYNTAX" and d["fieldPath"] == "detail.title.regex.pattern"
                for d in chk_http_bad.json()["diagnostics"]
            )
            exp_http_bad = await client.post(
                f"/api/v1/sources/{sid}/export",
                headers=headers,
                json={"versionId": v1_bad_id, "adapterId": "legado-3", "targetVersion": "3.26101819"},
            )
            assert exp_http_bad.status_code == 422
            assert exp_http_bad.json()["error"]["code"] == "ADAPTER_LEGADO_REGEX_UNSUPPORTED_SYNTAX"

            sub_bad_payload = {
                "versionId": v1_bad_id,
                "entryId": "legado-bad-scoped-flag",
                "revision": 1,
                "displayName": "Bad Flag Source",
                "contributor": "qa",
                "license": "MIT",
                "changeSummary": "Test (?a:...) block",
                "originType": "controlled-fixture",
                "targets": [{"adapterId": "legado-3", "targetVersion": "3.26101819", "evidenceType": "controlled-fixture"}],
            }
            sub_prev_bad = await client.post(
                f"/api/v1/sources/{sid}/submission-package/preview", headers=headers, json=sub_bad_payload
            )
            assert sub_prev_bad.status_code == 200 and sub_prev_bad.json()["eligible"] is False
            assert any(
                d["code"] == "ADAPTER_LEGADO_REGEX_UNSUPPORTED_SYNTAX" and d["fieldPath"] == "detail.title.regex.pattern"
                for d in sub_prev_bad.json()["diagnostics"]
            )

            # Now update draft to portable (?i:书名)：(.+), save v2 -> passes check, export, submission, and offline validate_community & build_community!
            upd_ok = await client.patch(
                f"/api/v1/projects/{pid}",
                headers=headers,
                json={"expectedRevision": rev, "draftSpec": portable_spec},
            )
            assert upd_ok.status_code == 200
            rev = upd_ok.json()["project"]["revision"]
            assert (await client.post("/api/v1/tests/runs", headers=headers, json={"projectId": pid, "keyword": "星海"})).json()["ok"] is True
            v2_ok = await client.post(
                f"/api/v1/sources/{sid}/versions",
                headers=headers,
                json={"expectedRevision": rev, "origin": "manual", "changeSummary": "可移植(?i:...)正式版"},
            )
            assert v2_ok.status_code == 201
            v2_id = v2_ok.json()["versionId"]
            run_ok_v2 = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": pid, "ruleSetId": v2_id, "keyword": "星海"},
            )
            assert run_ok_v2.status_code == 200 and run_ok_v2.json()["ok"] is True

            sub_ok_payload = {**sub_bad_payload, "versionId": v2_id, "entryId": "legado-portable-flag", "displayName": "Portable Flag Source"}
            sub_prev_ok = await client.post(
                f"/api/v1/sources/{sid}/submission-package/preview", headers=headers, json=sub_ok_payload
            )
            assert sub_prev_ok.status_code == 200 and sub_prev_ok.json()["eligible"] is True, sub_prev_ok.json().get("diagnostics")
            sub_gen_ok = await client.post(
                f"/api/v1/sources/{sid}/submission-package",
                headers=headers,
                json={
                    **sub_ok_payload,
                    "previewToken": sub_prev_ok.json()["previewToken"],
                    "expectedPreviewDigest": sub_prev_ok.json()["previewDigest"],
                    "userConfirmedPublicFields": True,
                },
            )
            assert sub_gen_ok.status_code == 200
            gen_data = sub_gen_ok.json()

            comm_dir = tmp_path / "comm-regex-flag-parity"
            sub_dir = comm_dir / "submissions" / "legado-portable-flag" / "r1"
            sub_dir.mkdir(parents=True, exist_ok=True)
            (sub_dir / "manifest.json").write_text(gen_data["manifestJson"], encoding="utf-8")
            (sub_dir / "source.json").write_text(gen_data["sourceJson"], encoding="utf-8")

            ok_val = subprocess.run(
                [sys.executable, "scripts/validate_community.py", "--community-dir", str(comm_dir), "--allow-empty-baseline"],
                capture_output=True,
                text=True,
                check=False,
            )
            assert ok_val.returncode == 0, ok_val.stdout + ok_val.stderr
            ok_build = subprocess.run(
                [sys.executable, "scripts/build_community.py", "--community-dir", str(comm_dir), "--output-dir", str(tmp_path / "comm-out"), "--allow-empty-baseline"],
                capture_output=True,
                text=True,
                check=False,
            )
            assert ok_build.returncode == 0, ok_build.stdout + ok_build.stderr

            # Tamper source.json to inject (?a:...) -> offline validate_community MUST reject with ADAPTER_LEGADO_REGEX_UNSUPPORTED_SYNTAX!
            tampered_source = json.loads((sub_dir / "source.json").read_text(encoding="utf-8"))
            tampered_source["detail"]["title"]["regex"]["pattern"] = "(?a:书名)：(.+)"
            tampered_src_text = json.dumps(tampered_source, ensure_ascii=False, indent=2) + "\n"
            (sub_dir / "source.json").write_text(tampered_src_text, encoding="utf-8")
            from core.source_spec import canonical_spec_sha256

            tampered_spec = validate_source(tampered_source).spec
            assert tampered_spec is not None
            tampered_spec_sha = canonical_spec_sha256(tampered_spec.model_dump(mode="json", exclude_none=True))
            tampered_man = json.loads((sub_dir / "manifest.json").read_text(encoding="utf-8"))
            tampered_man["specSha256"] = tampered_spec_sha
            tampered_man["testEvidence"]["specSha256"] = tampered_spec_sha
            (sub_dir / "manifest.json").write_text(json.dumps(tampered_man, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            bad_val = subprocess.run(
                [sys.executable, "scripts/validate_community.py", "--community-dir", str(comm_dir), "--allow-empty-baseline"],
                capture_output=True,
                text=True,
                check=False,
            )
            assert bad_val.returncode != 0
            assert "ADAPTER_LEGADO_REGEX_UNSUPPORTED_SYNTAX" in (bad_val.stdout + bad_val.stderr)
