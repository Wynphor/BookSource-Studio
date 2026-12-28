"""Tests for yckceo optimization Batch 3: JSONPath heuristics, HTML heuristics, read-only Legado importer & API."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from core import runner
from core.heuristics import suggest_full_spec
from core.legado_import import import_legado_book_source
from core.runner import PageSample
from core.source_spec import validate_source
from local_engine.config import EngineConfig
from local_engine.main import create_app


def test_jsonpath_heuristics_infer_full_valid_spec() -> None:
    search_json = json.dumps(
        {
            "data": {
                "books": [
                    {
                        "title": "凡人修仙传",
                        "bookUrl": "https://api.example.test/book/1",
                        "author": "忘语",
                    },
                    {
                        "title": "遮天",
                        "bookUrl": "https://api.example.test/book/2",
                        "author": "辰东",
                    },
                ]
            }
        },
        ensure_ascii=False,
    )
    detail_json = json.dumps(
        {
            "data": {
                "title": "凡人修仙传",
                "author": "忘语",
                "intro": "一个普通山村穷小子，偶然之下，跨入到一个江湖小门派。",
                "coverUrl": "https://api.example.test/cover/1.jpg",
                "tocUrl": "https://api.example.test/book/1/chapters",
            }
        },
        ensure_ascii=False,
    )
    toc_json = json.dumps(
        {
            "data": {
                "chapters": [
                    {"title": "第1章 山边小村", "url": "https://api.example.test/chapter/1"},
                    {"title": "第2章 青牛镇", "url": "https://api.example.test/chapter/2"},
                ]
            }
        },
        ensure_ascii=False,
    )
    content_json = json.dumps(
        {
            "data": {
                "title": "第1章 山边小村",
                "content": "二愣子睁大着双眼，直直望着茅草和烂泥糊成的黑屋顶，身上盖着的旧棉被早已发黑发硬。",
                "nextPageUrl": "https://api.example.test/chapter/1?p=2",
            }
        },
        ensure_ascii=False,
    )

    out = suggest_full_spec(
        {
            "search": PageSample(pageUrl="https://api.example.test/search?q=凡人", stage="search", html=search_json, sampleFormat="json"),
            "detail": PageSample(pageUrl="https://api.example.test/book/1", stage="detail", html=detail_json, sampleFormat="json"),
            "toc": PageSample(pageUrl="https://api.example.test/book/1/chapters", stage="toc", html=toc_json, sampleFormat="json"),
            "content": PageSample(pageUrl="https://api.example.test/chapter/1", stage="content", html=content_json, sampleFormat="json"),
        },
        base_url="https://api.example.test",
        name="JSON API 测试源",
        spec_id="11111111-2222-4333-8444-555555555555",
    )
    assert out["schemaValid"] is True
    cand = out["candidateSpec"]
    assert cand["search"]["listRuleType"] == "jsonpath"
    assert cand["toc"]["listRuleType"] == "jsonpath"
    assert cand["content"]["body"]["ruleType"] == "jsonpath"

    spec = validate_source(cand).spec
    assert spec is not None
    s_res = runner.test_stage(spec, "search", PageSample(pageUrl="https://api.example.test/search?q=凡人", stage="search", html=search_json, sampleFormat="json"))
    assert s_res.ok and s_res.matchCount == 2
    assert s_res.extracted[0]["title"] == "凡人修仙传"


def test_html_heuristics_header_row_toc_reverse_and_content_pagination() -> None:
    search_html = (
        "<html><body><table class='grid'>"
        "<tr><th>书名</th><th>作者</th></tr>"
        "<tr><td><a href='/book/10'>剑来</a></td><td>烽火</td></tr>"
        "<tr><td><a href='/book/11'>雪中悍刀行</a></td><td>烽火</td></tr>"
        "</table></body></html>"
    )
    detail_html = (
        "<html><body><div id='info'><h1>剑来</h1><p>作者：烽火</p>"
        "<div id='intro'>大千世界，无奇不有。</div>"
        "<a href='/book/10/toc'>完整目录</a></div></body></html>"
    )
    # 6 descending chapters should trigger automatic reverse=True
    toc_html = (
        "<html><body>"
        "<ul id='chapter-list'>"
        + "".join(f"<li><a href='/book/10/{i}'>第{i}章 章节{i}</a></li>" for i in range(6, 0, -1))
        + "</ul></body></html>"
    )
    c_p1 = (
        "<html><body><div id='chapter'><h1>第1章</h1>"
        "<div id='content'><p>" + "这是一段足够长的正文内容用于测试。" * 6 + "</p></div>"
        "<a class='next-page' href='/book/10/1_2.html'>下一页</a></div></body></html>"
    )
    c_p2 = (
        "<html><body><div id='chapter'><h1>第1章</h1>"
        "<div id='content'><p>" + "第二页续写正文内容同样足够长。" * 6 + "</p></div>"
        "</div></body></html>"
    )

    out = suggest_full_spec(
        {
            "search": PageSample(pageUrl="https://novel.example.test/search?q=剑", stage="search", html=search_html),
            "detail": PageSample(pageUrl="https://novel.example.test/book/10", stage="detail", html=detail_html),
            "toc": PageSample(pageUrl="https://novel.example.test/book/10/toc", stage="toc", html=toc_html),
            "content": PageSample(pageUrl="https://novel.example.test/book/10/1.html", stage="content", html=c_p1),
        },
        base_url="https://novel.example.test",
        name="HTML启发测试",
        spec_id="22222222-2222-4333-8444-555555555555",
        content_continuation_samples=[
            PageSample(pageUrl="https://novel.example.test/book/10/1_2.html", stage="content", html=c_p2)
        ],
    )
    assert out["schemaValid"] is True
    cand = out["candidateSpec"]
    assert ":nth-child(n+2)" in cand["search"]["listSelector"]
    assert cand["toc"]["listSelector"].startswith("#chapter-list") or "chapter-list" in cand["toc"]["listSelector"]
    assert cand["toc"].get("reverse") is True
    assert cand["content"]["pagination"]["nextPageUrl"]["selector"]


def test_legado_import_declarative_and_diagnostics_zero_js() -> None:
    # 1. Clean declarative Legado source (array input, POST+GBK, headers, replaceRegex, reverse TOC)
    clean_legado = [
        {
            "bookSourceName": "示例声明式书源",
            "bookSourceUrl": "https://clean.example.test",
            "bookSourceGroup": "精选",
            "bookUrlPattern": r"https://clean\.example\.test/book/\d+",
            "header": json.dumps(
                {
                    "User-Agent": "Mozilla/5.0 Test",
                    "Cookie": "secret=should_drop",
                }
            ),
            "searchUrl": 'https://clean.example.test/modules/article/search.php,{"method":"POST","body":"searchkey={{key}}","charset":"gbk"}',
            "ruleSearch": {
                "bookList": "@css:table.grid tr:nth-child(n+2)",
                "name": "@css:td:first-child a@text",
                "bookUrl": "@css:td:first-child a@href",
                "author": "@css:td:nth-of-type(2)@text",
                "checkKeyWord": "凡人",
            },
            "ruleBookInfo": {
                "name": "@css:#info h1@text",
                "author": "@css:#info p.author@text##^作者：",
                "intro": "@css:#intro@text",
                "coverUrl": "@css:#fmimg img@src",
            },
            "ruleToc": {
                "chapterList": "-@css:#list dd a",
                "chapterName": "text",
                "chapterUrl": "href",
            },
            "ruleContent": {
                "content": "@css:#content@text",
                "replaceRegex": "##广告##\n##水印##",
            },
        }
    ]
    res = import_legado_book_source(clean_legado)
    assert res.ok is True
    assert res.sourceName == "示例声明式书源"
    assert res.baseUrl == "https://clean.example.test"
    assert res.candidateSpec is not None
    assert res.candidateSpec["group"] == "精选"
    assert res.candidateSpec["search"]["method"] == "POST"
    assert res.candidateSpec["search"]["charset"] == "gbk"
    assert res.candidateSpec["search"]["checkKeyword"] == "凡人"
    assert res.candidateSpec["headers"]["userAgent"] == "Mozilla/5.0 Test"
    assert "cookie" not in res.candidateSpec["headers"]
    assert res.candidateSpec["toc"]["reverse"] is True
    assert len(res.candidateSpec["content"]["replaceRegex"]) == 2
    assert any(d.code == "DROPPED_UNSAFE_HEADER" for d in res.diagnostics)
    assert validate_source(res.candidateSpec).valid is True

    # 2. Script-heavy / @webjs source produces structured diagnostics without executing JS
    scripted = {
        "bookSourceName": "动态WebJS书源",
        "bookSourceUrl": "https://dyn.example.test",
        "jsLib": "function evil() { throw new Error('must never run'); }",
        "searchUrl": "https://dyn.example.test/s?q={{key}}",
        "ruleSearch": {
            "bookList": ".list && .alt",
            "name": "class.title.0@text",
            "bookUrl": "@js:java.ajax('https://evil.example.test')",
        },
        "ruleContent": {
            "content": "@webjs:document.querySelector('#body').innerText",
        },
    }
    res2 = import_legado_book_source(scripted)
    codes = {d.code for d in res2.diagnostics}
    assert "UNSUPPORTED_WEBJS_RULE" in codes
    assert "UNSUPPORTED_JS_RULE" in codes
    assert "UNSUPPORTED_CONNECTOR_OPERATOR" in codes
    assert "UNSUPPORTED_JSOUP_DEFAULT_SYNTAX" in codes


@pytest.mark.asyncio
async def test_legado_import_api_preview_and_create(tmp_path: Path) -> None:
    app = create_app(EngineConfig(host="127.0.0.1", port=18765, data_dir=tmp_path / "imp-data"))
    transport = httpx.ASGITransport(app=app)
    raw_json = json.dumps(
        [
            {
                "bookSourceName": "API导入测试源",
                "bookSourceUrl": "https://api-imp.example.test",
                "searchUrl": "https://api-imp.example.test/search?q={{key}}",
                "ruleSearch": {
                    "bookList": "@css:.book",
                    "name": "@css:.name@text",
                    "bookUrl": "@css:a@href",
                },
                "ruleBookInfo": {"name": "@css:h1@text"},
                "ruleToc": {"chapterList": "@css:#toc a", "chapterName": "text", "chapterUrl": "href"},
                "ruleContent": {"content": "@css:#content@text"},
            }
        ],
        ensure_ascii=False,
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18765") as client:
        tok_resp = await client.post(
            "/api/v1/system/local-session",
            headers={"Origin": "http://127.0.0.1:18765"},
        )
        assert tok_resp.status_code == 200, tok_resp.text
        headers = {
            "Authorization": f"Bearer {tok_resp.json()['token']}",
            "Origin": "http://127.0.0.1:18765",
        }

        prev = await client.post(
            "/api/v1/legado/import/preview",
            headers=headers,
            json={"rawJson": raw_json, "index": 0},
        )
        assert prev.status_code == 200
        pdata = prev.json()
        assert pdata["ok"] is True
        assert pdata["schemaValid"] is True
        assert pdata["sourceName"] == "API导入测试源"

        created = await client.post(
            "/api/v1/legado/import",
            headers=headers,
            json={"rawJson": raw_json, "index": 0, "projectName": "导入项目一"},
        )
        assert created.status_code == 201
        cdata = created.json()
        assert cdata["schemaValid"] is True
        assert cdata["project"]["project"]["name"] == "导入项目一"
        assert cdata["project"]["draftSpec"]["baseUrl"] == "https://api-imp.example.test"

        bad = await client.post(
            "/api/v1/legado/import/preview",
            headers=headers,
            json={"rawJson": "{bad json", "index": 0},
        )
        assert bad.status_code == 422
        assert bad.json()["error"]["code"] == "INVALID_LEGADO_JSON"
