"""P0-05: SourceSpec v1 JSON Schema vs Pydantic parity, 4-stage chain execution, and diagnostics."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import httpx
import pytest

import core.runner as runner
from core.runner import ChainAssertions, PageSample
from core.source_spec import export_json_schema, validate_source, validate_with_json_schema
from local_engine.config import EngineConfig
from local_engine.main import create_app
from tests.helpers import FIXTURES_DIR, find_free_port, run_uvicorn_server


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_p0_05_schema_parity_and_validation_examples() -> None:
    exported_schema = (
        FIXTURES_DIR.parent.parent / "core" / "schema" / "source_spec.v1.schema.json"
    )
    assert exported_schema.is_file()
    assert json.loads(exported_schema.read_text(encoding="utf-8")) == export_json_schema()

    valid_raw = _load_json(FIXTURES_DIR / "specs" / "valid_novel_v1.json")
    assert validate_with_json_schema(valid_raw) == []
    valid_res = validate_source(valid_raw)
    assert valid_res.valid and valid_res.spec is not None

    bad_schema = _load_json(FIXTURES_DIR / "specs" / "invalid_schema.json")
    schema_diags = validate_with_json_schema(bad_schema)
    pyd_bad_schema = validate_source(bad_schema)
    assert schema_diags, "JSON Schema must reject invalid_schema.json"
    assert not pyd_bad_schema.valid
    assert any(d.category == "schema" for d in pyd_bad_schema.diagnostics)

    bad_semantic = _load_json(FIXTURES_DIR / "specs" / "invalid_semantic.json")
    pyd_bad_sem = validate_source(bad_semantic)
    assert not pyd_bad_sem.valid
    assert any(d.category == "semantic" for d in pyd_bad_sem.diagnostics)

    bad_selector = _load_json(FIXTURES_DIR / "specs" / "invalid_selector.json")
    pyd_bad_sel = validate_source(bad_selector)
    assert not pyd_bad_sel.valid
    assert any(d.category == "selector" and d.fieldPath == "search.listSelector" for d in pyd_bad_sel.diagnostics)


def test_p0_05_four_stage_chain_and_error_diagnostics() -> None:
    spec = validate_source(_load_json(FIXTURES_DIR / "specs" / "valid_novel_v1.json")).spec
    assert spec is not None

    novel_dir = FIXTURES_DIR / "novel_site"
    samples = {
        "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7": PageSample(
            pageUrl="https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7",
            stage="search",
            html=(novel_dir / "search.html").read_text(encoding="utf-8"),
        ),
        "https://fixture.example.test/book/1001.html": PageSample(
            pageUrl="https://fixture.example.test/book/1001.html",
            stage="detail",
            html=(novel_dir / "detail.html").read_text(encoding="utf-8"),
        ),
        "https://fixture.example.test/book/1001/toc.html": PageSample(
            pageUrl="https://fixture.example.test/book/1001/toc.html",
            stage="toc",
            html=(novel_dir / "toc.html").read_text(encoding="utf-8"),
        ),
        "https://fixture.example.test/book/1001/ch-1.html": PageSample(
            pageUrl="https://fixture.example.test/book/1001/ch-1.html",
            stage="content",
            html=(novel_dir / "chapter1.html").read_text(encoding="utf-8"),
        ),
    }

    chain_res = runner.test_chain(
        spec,
        samples,
        keyword="星海",
        assertions=ChainAssertions(
            expectedBookTitle="星海漫游指南",
            expectedDetailUrl="https://fixture.example.test/book/1001.html",
            expectedTocUrl="https://fixture.example.test/book/1001/toc.html",
            expectedFirstChapterTitle="第一章 启航信号",
            expectedFirstChapterUrl="https://fixture.example.test/book/1001/ch-1.html",
            expectedContentSnippet="木卫二监听站",
        ),
    )
    assert chain_res.ok, chain_res.diagnostics
    assert chain_res.renderedSearchUrl == "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7"
    assert len(chain_res.stages["toc"].extracted) == 2

    # Broken TOC link / cross-origin chapter URL diagnostic
    broken_samples = dict(samples)
    broken_samples["https://fixture.example.test/book/1001/toc.html"] = PageSample(
        pageUrl="https://fixture.example.test/book/1001/toc.html",
        stage="toc",
        html=(novel_dir / "broken_toc.html").read_text(encoding="utf-8"),
    )
    broken_res = runner.test_chain(spec, broken_samples, keyword="星海")
    assert not broken_res.ok
    assert any(d.code == "CROSS_ORIGIN_URL" and d.fieldPath == "toc.chapterUrl" for d in broken_res.diagnostics)

    # Missing required field diagnostic
    empty_detail = PageSample(
        pageUrl="https://fixture.example.test/book/1001.html",
        stage="detail",
        html="<html><body><p>no title here</p></body></html>",
    )
    missing_res = runner.test_stage(spec, "detail", empty_detail)
    assert not missing_res.ok
    assert "detail.title" in missing_res.missingFields
    assert any(d.code == "MISSING_REQUIRED_FIELD" and d.fieldPath == "detail.title" for d in missing_res.diagnostics)


@pytest.mark.asyncio
async def test_p0_05_malformed_urls_and_sample_digest_consistency(tmp_path: Path) -> None:
    raw_spec = _load_json(FIXTURES_DIR / "specs" / "valid_novel_v1.json")
    spec = validate_source(raw_spec).spec
    assert spec is not None

    # 1. Spec validation catches malformed port with accurate fieldPath
    bad_port_spec = json.loads(json.dumps(raw_spec))
    bad_port_spec["baseUrl"] = "https://fixture.example.test:99999"
    res_bad_base = validate_source(bad_port_spec)
    assert not res_bad_base.valid
    assert any(d.code == "INVALID_URL_PORT" and d.fieldPath == "baseUrl" for d in res_bad_base.diagnostics)

    # 2. Malformed sample pageUrl ports return structured diagnostics instead of crashing
    for bad_url in (
        "https://fixture.example.test:99999/book/1001.html",
        "https://fixture.example.test:abc/book/1001.html",
        "javascript:alert(1)",
    ):
        sample = PageSample(pageUrl=bad_url, stage="detail", html="<html><body><h1>ok</h1></body></html>")
        stage_res = runner.test_stage(spec, "detail", sample)
        assert not stage_res.ok
        assert any(d.fieldPath == "detail.pageUrl" and d.code in ("INVALID_URL_PORT", "INVALID_URL_SCHEME") for d in stage_res.diagnostics)

    # 3. Malformed extracted links in TOC return fieldPath="toc.chapterUrl" diagnostics
    bad_links_toc = PageSample(
        pageUrl="https://fixture.example.test/book/1001/toc.html",
        stage="toc",
        html=(
            "<html><body><ul id='chapter-list'>"
            "<li><a href='javascript:alert(1)'>Bad JS Link</a></li>"
            "<li><a href='https://fixture.example.test:99999/ch1.html'>Bad Port</a></li>"
            "<li><a href='http://[bad/1'>Bad IPv6</a></li>"
            "</ul></body></html>"
        ),
    )
    toc_res = runner.test_stage(spec, "toc", bad_links_toc)
    assert not toc_res.ok
    codes = {d.code for d in toc_res.diagnostics if d.fieldPath == "toc.chapterUrl"}
    assert "INVALID_URL_SCHEME" in codes
    assert "INVALID_URL_PORT" in codes
    assert "INVALID_URL" in codes

    # 4. PageSample digest & byteSize consistency validation (model & HTTP API)
    html_text = "<article id='chapter'><h1 class='chapter-heading'>一</h1><div id='chapter-content'>正文</div></article>"
    encoded = html_text.encode("utf-8")
    good_hash = hashlib.sha256(encoded).hexdigest()
    good_size = len(encoded)

    consistent = PageSample(
        pageUrl="https://fixture.example.test/book/1001/ch-1.html",
        stage="content",
        html=html_text,
        sha256=good_hash.upper(),
        byteSize=good_size,
    )
    assert consistent.sha256 == good_hash
    assert consistent.byteSize == good_size

    with pytest.raises(ValueError, match="SAMPLE_DIGEST_MISMATCH"):
        PageSample(
            pageUrl="https://fixture.example.test/book/1001/ch-1.html",
            stage="content",
            html=html_text,
            sha256="0" * 64,
        )

    for wrong_size in (0, good_size + 1):
        with pytest.raises(ValueError, match="SAMPLE_SIZE_MISMATCH"):
            PageSample(
                pageUrl="https://fixture.example.test/book/1001/ch-1.html",
                stage="content",
                html=html_text,
                byteSize=wrong_size,
            )

    port = find_free_port()
    cfg = EngineConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "sample-api-data")
    app = create_app(cfg)
    same_origin = f"http://127.0.0.1:{port}"
    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=same_origin) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": same_origin})
            token = sess.json()["token"]
            headers = {"Origin": same_origin, "Authorization": f"Bearer {token}"}

            bad_digest_resp = await client.post(
                "/api/v1/rules/preview",
                headers=headers,
                json={
                    "spec": raw_spec,
                    "stage": "content",
                    "pageUrl": "https://fixture.example.test/book/1001/ch-1.html",
                    "html": html_text,
                    "sha256": "deadbeef" * 8,
                },
            )
            assert bad_digest_resp.status_code == 422
            assert bad_digest_resp.json()["error"]["code"] == "SAMPLE_DIGEST_MISMATCH"
            assert bad_digest_resp.json()["error"]["fieldPath"] == "sha256"

            bad_size_resp = await client.post(
                "/api/v1/rules/preview",
                headers=headers,
                json={
                    "spec": raw_spec,
                    "stage": "content",
                    "pageUrl": "https://fixture.example.test/book/1001/ch-1.html",
                    "html": html_text,
                    "byteSize": 999,
                },
            )
            assert bad_size_resp.status_code == 422
            assert bad_size_resp.json()["error"]["code"] == "SAMPLE_SIZE_MISMATCH"
            assert bad_size_resp.json()["error"]["fieldPath"] == "byteSize"
