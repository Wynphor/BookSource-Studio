"""Comprehensive verification suite for intra-chapter novel content pagination."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import ssl
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator
from urllib.parse import urlparse

import httpx
import pytest
from playwright.async_api import async_playwright

from adapters.base import AdapterExportError, build_default_registry
from adapters.code_novel_reader import CodeNovelReaderAdapter
from adapters.legado3 import Legado3Adapter
from core import runner as core_runner
from core.community import canonical_spec_sha256, validate_submission_pair
from core.runner import ChainAssertions, PageSample
from core.source_spec import validate_source
from local_engine.config import EngineConfig
from local_engine.main import create_app
from tests.helpers import (
    FIXTURES_DIR,
    WEB_DIST_DIR,
    create_self_signed_cert,
    find_free_port,
    run_uvicorn_server,
    wait_for_port,
)


def _sample(stage: str, url: str, html: str) -> PageSample:
    raw = html.encode("utf-8")
    return PageSample(
        pageUrl=url,
        stage=stage,  # type: ignore[arg-type]
        html=html,
        sha256=hashlib.sha256(raw).hexdigest(),
        byteSize=len(raw),
    )


def _load_paginated_fixtures() -> tuple[dict, dict[str, str]]:
    spec_raw = json.loads((FIXTURES_DIR / "specs" / "valid_novel_paginated_v1.json").read_text(encoding="utf-8"))
    base = FIXTURES_DIR / "novel_site_paginated"
    pages = {
        "search": (base / "search.html").read_text(encoding="utf-8"),
        "detail": (base / "detail.html").read_text(encoding="utf-8"),
        "toc": (base / "toc.html").read_text(encoding="utf-8"),
        "ch1_p1": (base / "book" / "1001" / "ch-1-p1.html").read_text(encoding="utf-8"),
        "ch1_p2": (base / "book" / "1001" / "sub" / "ch-1-p2.html").read_text(encoding="utf-8"),
        "ch2_p1": (base / "book" / "1001" / "ch-2-p1.html").read_text(encoding="utf-8"),
        "ch_cycle_p2": (base / "book" / "1001" / "sub" / "ch-cycle-p2.html").read_text(encoding="utf-8"),
        "ch_dup_p2": (base / "book" / "1001" / "sub" / "ch-dup-p2.html").read_text(encoding="utf-8"),
    }
    return spec_raw, pages


@contextmanager
def _run_controlled_paginated_https_site(cert_dir: Path) -> Iterator[tuple[str, int, Path]]:
    bound_port = find_free_port()
    _spec, pages = _load_paginated_fixtures()
    route_map = {
        "/search": pages["search"],
        "/book/1001.html": pages["detail"],
        "/book/1001/toc.html": pages["toc"],
        "/book/1001/ch-1-p1.html": pages["ch1_p1"],
        "/book/1001/sub/ch-1-p2.html": pages["ch1_p2"],
        "/book/1001/ch-2-p1.html": pages["ch2_p1"],
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/book/1001/error-500.html":
                payload = b"internal error"
                self.send_response(500)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if path == "/book/1001/oversize.html":
                payload = ("<html><body><div id='chapter-content'>" + ("X" * (128 * 1024)) + "</div></body></html>").encode(
                    "utf-8"
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if path == "/book/1001/slow.html":
                time.sleep(1.2)
                payload = b"<html><body><div id='chapter-content'>too late</div></body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            body_text = route_map.get(path)
            if body_text is None:
                self.send_response(404)
                self.end_headers()
                return
            payload = body_text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    httpd = ThreadingHTTPServer(("127.0.0.1", bound_port), Handler)
    cert_path, key_path = create_self_signed_cert(cert_dir)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        wait_for_port("127.0.0.1", bound_port)
        yield f"https://127.0.0.1:{bound_port}", bound_port, cert_path
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5.0)


def test_content_pagination_core_happy_path_and_edge_cases() -> None:
    spec_raw, pages = _load_paginated_fixtures()
    val = validate_source(spec_raw)
    assert val.valid and val.spec is not None
    spec = val.spec

    base_url = "https://fixture.example.test"
    search_sample = _sample("search", f"{base_url}/search?q=%E6%98%9F%E6%B5%B7", pages["search"])
    detail_sample = _sample("detail", f"{base_url}/book/1001.html", pages["detail"])
    toc_sample = _sample("toc", f"{base_url}/book/1001/toc.html", pages["toc"])
    ch1_p1 = _sample("content", f"{base_url}/book/1001/ch-1-p1.html", pages["ch1_p1"])
    ch1_p2 = _sample("content", f"{base_url}/book/1001/sub/ch-1-p2.html", pages["ch1_p2"])
    ch2_p1 = _sample("content", f"{base_url}/book/1001/ch-2-p1.html", pages["ch2_p1"])

    # 1. Happy path: p1 -> sub/ch-1-p2.html -> stops at ../ch-2-p1.html (Chapter 2 TOC boundary)
    res_ok = core_runner.test_chain_by_stage(
        spec,
        {
            "search": search_sample,
            "detail": detail_sample,
            "toc": toc_sample,
            "content": ch1_p1,
        },
        "星海",
        content_continuation_samples=[ch1_p2],
        assertions=ChainAssertions(
            expectedBookTitle="星海远航",
            expectedContentSnippet="第一页第一段：星舰在晨雾中缓缓离开泊位。",
            expectedContinuationSnippet="ALPHA-CONTINUE-99",
            forbiddenNextChapterSnippet="BETA-CHAPTER2-FORBIDDEN",
            expectedMinContentPages=2,
        ),
    )
    assert res_ok.ok is True
    assert res_ok.contentVerificationScope == "FULL_CHAPTER_VERIFIED"
    pag = res_ok.stages["content"].pagination
    assert pag is not None
    assert pag.configured is True
    assert pag.pagesMerged == 2
    assert pag.firstPagePassed is True
    assert pag.fullChapterVerified is True
    assert pag.stopReason == "NEXT_CHAPTER_BOUNDARY"
    assert pag.stoppedAtUrl == f"{base_url}/book/1001/ch-2-p1.html"
    merged_body = res_ok.stages["content"].extracted["body"]
    assert "第一页第一段" in merged_body
    assert "第一页第二段" in merged_body
    assert "ALPHA-CONTINUE-99" in merged_body
    assert "BETA-CHAPTER2-FORBIDDEN" not in merged_body
    assert "\n\n" in merged_body

    # 2. Pagination assertions catch missing continuation snippet, leaked next chapter, or too few pages
    res_bad_assert = core_runner.test_chain_by_stage(
        spec,
        {
            "search": search_sample,
            "detail": detail_sample,
            "toc": toc_sample,
            "content": ch1_p1,
        },
        "星海",
        content_continuation_samples=[ch1_p2],
        assertions=ChainAssertions(
            expectedContinuationSnippet="NON_EXISTENT_CONTINUATION",
            expectedMinContentPages=3,
        ),
    )
    assert res_bad_assert.ok is False
    assert any(d.code == "ASSERTION_FAILED" for d in res_bad_assert.diagnostics)

    # Leak guard: if page 2 were accidentally Chapter 2 content without stopping
    leaked_p2 = _sample("content", f"{base_url}/book/1001/sub/ch-leaked-p2.html", pages["ch2_p1"])
    leaked_p1 = _sample(
        "content",
        f"{base_url}/book/1001/ch-1-p1.html",
        pages["ch1_p1"].replace("sub/ch-1-p2.html", "sub/ch-leaked-p2.html"),
    )
    res_leak = core_runner.test_chain_by_stage(
        spec,
        {
            "search": search_sample,
            "detail": detail_sample,
            "toc": toc_sample,
            "content": leaked_p1,
        },
        "星海",
        content_continuation_samples=[leaked_p2],
        assertions=ChainAssertions(forbiddenNextChapterSnippet="BETA-CHAPTER2-FORBIDDEN"),
    )
    assert res_leak.ok is False
    assert any("BETA-CHAPTER2-FORBIDDEN" in d.message for d in res_leak.diagnostics)

    # 3. Pagination rule configured, only page 1 provided -> FULL_CHAPTER_PENDING / FIRST_PAGE_ONLY
    res_p1_only = core_runner.test_chain_by_stage(
        spec,
        {
            "search": search_sample,
            "detail": detail_sample,
            "toc": toc_sample,
            "content": ch1_p1,
        },
        "星海",
        content_continuation_samples=[],
    )
    assert res_p1_only.ok is False
    assert res_p1_only.contentVerificationScope == "FULL_CHAPTER_PENDING"
    assert res_p1_only.stages["content"].pagination is not None
    assert res_p1_only.stages["content"].pagination.stopReason == "FIRST_PAGE_ONLY"
    assert res_p1_only.stages["content"].pagination.firstPagePassed is True
    assert any(d.code == "PAGINATION_CONTINUATION_UNVERIFIED" and "整章待验证" in d.message for d in res_p1_only.diagnostics)

    # 4. Missing page 3 after supplying page 2 -> MISSING_NEXT_PAGE
    p2_need_p3 = _sample(
        "content",
        f"{base_url}/book/1001/sub/ch-1-p2.html",
        pages["ch1_p2"].replace("../ch-2-p1.html", "ch-1-p3.html"),
    )
    res_missing_p3 = core_runner.test_chain_by_stage(
        spec,
        {
            "search": search_sample,
            "detail": detail_sample,
            "toc": toc_sample,
            "content": ch1_p1,
        },
        "星海",
        content_continuation_samples=[p2_need_p3],
    )
    assert res_missing_p3.ok is False
    assert res_missing_p3.contentVerificationScope == "FAILED"
    assert res_missing_p3.stages["content"].pagination is not None
    assert res_missing_p3.stages["content"].pagination.stopReason == "MISSING_NEXT_PAGE"
    assert res_missing_p3.stages["content"].pagination.missingNextUrl == f"{base_url}/book/1001/sub/ch-1-p3.html"

    # 5. Cycle detection -> CYCLE_DETECTED
    p1_to_cycle = _sample(
        "content",
        f"{base_url}/book/1001/ch-1-p1.html",
        pages["ch1_p1"].replace("sub/ch-1-p2.html", "sub/ch-cycle-p2.html"),
    )
    ch_cycle_p2 = _sample("content", f"{base_url}/book/1001/sub/ch-cycle-p2.html", pages["ch_cycle_p2"])
    res_cycle = core_runner.test_chain_by_stage(
        spec,
        {
            "search": search_sample,
            "detail": detail_sample,
            "toc": toc_sample,
            "content": p1_to_cycle,
        },
        "星海",
        content_continuation_samples=[ch_cycle_p2],
    )
    assert res_cycle.ok is False
    assert res_cycle.stages["content"].pagination.stopReason == "CYCLE_DETECTED"
    assert any(d.code == "PAGINATION_CYCLE_DETECTED" for d in res_cycle.diagnostics)

    # 6. Duplicate content detection -> DUPLICATE_CONTENT
    p1_to_dup = _sample(
        "content",
        f"{base_url}/book/1001/ch-1-p1.html",
        pages["ch1_p1"].replace("sub/ch-1-p2.html", "sub/ch-dup-p2.html"),
    )
    ch_dup_p2 = _sample("content", f"{base_url}/book/1001/sub/ch-dup-p2.html", pages["ch_dup_p2"])
    res_dup = core_runner.test_chain_by_stage(
        spec,
        {
            "search": search_sample,
            "detail": detail_sample,
            "toc": toc_sample,
            "content": p1_to_dup,
        },
        "星海",
        content_continuation_samples=[ch_dup_p2],
    )
    assert res_dup.ok is False
    assert res_dup.stages["content"].pagination.stopReason == "DUPLICATE_CONTENT"
    assert any(d.code == "PAGINATION_DUPLICATE_CONTENT" for d in res_dup.diagnostics)

    # 7. Max pages exceeded -> MAX_PAGES_EXCEEDED (maxPages=2 on 3-page chain)
    max2_raw = json.loads(json.dumps(spec_raw))
    max2_raw["content"]["pagination"]["maxPages"] = 2
    max2_spec = validate_source(max2_raw).spec
    assert max2_spec is not None
    p3_extra = _sample(
        "content",
        f"{base_url}/book/1001/sub/ch-1-p3.html",
        pages["ch1_p2"].replace("ALPHA-CONTINUE-99", "ALPHA-CONTINUE-P3").replace("../ch-2-p1.html", "../ch-2-p1.html"),
    )
    res_max = core_runner.test_chain_by_stage(
        max2_spec,
        {
            "search": search_sample,
            "detail": detail_sample,
            "toc": toc_sample,
            "content": ch1_p1,
        },
        "星海",
        content_continuation_samples=[p2_need_p3, p3_extra],
    )
    assert res_max.ok is False
    assert res_max.stages["content"].pagination.stopReason == "MAX_PAGES_EXCEEDED"
    assert any(d.code == "PAGINATION_MAX_PAGES_EXCEEDED" for d in res_max.diagnostics)

    # 8. Invalid next URL -> INVALID_NEXT_URL
    bad_next_p1 = _sample(
        "content",
        f"{base_url}/book/1001/ch-1-p1.html",
        pages["ch1_p1"].replace('href="sub/ch-1-p2.html"', 'href="https://evil.example.org/other.html"'),
    )
    res_bad_url = core_runner.test_chain_by_stage(
        spec,
        {
            "search": search_sample,
            "detail": detail_sample,
            "toc": toc_sample,
            "content": bad_next_p1,
        },
        "星海",
    )
    assert res_bad_url.ok is False
    assert res_bad_url.stages["content"].pagination.stopReason == "INVALID_NEXT_URL"

    # 9. Empty continuation body -> EMPTY_CONTINUATION_BODY
    empty_p2 = _sample(
        "content",
        f"{base_url}/book/1001/sub/ch-1-p2.html",
        "<html><body><div id='chapter-content'>   </div></body></html>",
    )
    res_empty_p2 = core_runner.test_chain_by_stage(
        spec,
        {
            "search": search_sample,
            "detail": detail_sample,
            "toc": toc_sample,
            "content": ch1_p1,
        },
        "星海",
        content_continuation_samples=[empty_p2],
    )
    assert res_empty_p2.ok is False
    assert res_empty_p2.stages["content"].pagination.stopReason == "EMPTY_CONTINUATION_BODY"

    # 10. Single-page backward compatibility (test_chain & no pagination rule)
    single_spec = validate_source(json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))).spec
    assert single_spec is not None
    novel_dir = FIXTURES_DIR / "novel_site"
    single_samples = [
        _sample("search", f"{base_url}/search?q=%E6%98%9F%E6%B5%B7", (novel_dir / "search.html").read_text(encoding="utf-8")),
        _sample("detail", f"{base_url}/book/1001.html", (novel_dir / "detail.html").read_text(encoding="utf-8")),
        _sample("toc", f"{base_url}/book/1001/toc.html", (novel_dir / "toc.html").read_text(encoding="utf-8")),
        _sample("content", f"{base_url}/book/1001/ch-1.html", (novel_dir / "chapter1.html").read_text(encoding="utf-8")),
    ]
    res_single = core_runner.test_chain(
        single_spec,
        {s.pageUrl: s for s in single_samples},
        "星海",
    )
    assert res_single.ok is True
    assert res_single.contentVerificationScope == "FIRST_PAGE_SAMPLE"
    assert res_single.stages["content"].pagination is not None
    assert res_single.stages["content"].pagination.configured is False
    assert res_single.stages["content"].pagination.stopReason == "SINGLE_PAGE"
    assert set(res_single.stages["content"].extracted.keys()) == {"body", "title"}

    # Stop at Chapter 2 also triggers properly if ch1_p2 wasn't needed (p1 points to no next link -> NO_NEXT_LINK)
    assert ch2_p1.pageUrl.endswith("ch-2-p1.html")


def test_content_pagination_adapters_and_community_guard() -> None:
    spec_raw, _pages = _load_paginated_fixtures()
    pag_spec = validate_source(spec_raw).spec
    assert pag_spec is not None

    registry = build_default_registry()
    legado = registry.get("legado-3")
    cnr = registry.get("code-novel-reader")
    assert isinstance(legado, Legado3Adapter)
    assert isinstance(cnr, CodeNovelReaderAdapter)

    assert legado.capabilities().contentPagination is True
    assert cnr.capabilities().contentPagination is False

    # Legado exports ruleContent.nextContentUrl with ADAPTER_MAX_PAGES_NOT_ENFORCED warning
    leg_chk = legado.check(pag_spec, "3.26101819")
    assert leg_chk.ok is True
    assert any(
        d.severity == "warning" and d.code == "ADAPTER_MAX_PAGES_NOT_ENFORCED" and d.fieldPath == "content.pagination.maxPages"
        for d in leg_chk.diagnostics
    )
    leg_export = legado.export(pag_spec, "3.26101819")
    leg_obj = json.loads(leg_export.content)
    assert leg_obj[0]["ruleContent"]["nextContentUrl"] == "@css:a.next-page@href"

    # Single-page regression: Legado output omits nextContentUrl when content.pagination is absent
    single_spec = validate_source(json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))).spec
    assert single_spec is not None
    single_leg_obj = json.loads(legado.export(single_spec, "3.26101819").content)
    assert "nextContentUrl" not in single_leg_obj[0]["ruleContent"]

    # Code Novel Reader blocks content.pagination explicitly
    cnr_chk = cnr.check(pag_spec, "0.7.4")
    assert cnr_chk.ok is False
    assert any(
        d.severity == "error"
        and d.code == "ADAPTER_CONTENT_PAGINATION_UNSUPPORTED"
        and d.fieldPath == "content.pagination"
        for d in cnr_chk.diagnostics
    )
    with pytest.raises(AdapterExportError):
        cnr.export(pag_spec, "0.7.4")

    # Community validation rejects paginated spec declaring code-novel-reader as a verified target
    same_page_pag = json.loads((FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json").read_text(encoding="utf-8"))
    same_page_pag["content"]["pagination"] = spec_raw["content"]["pagination"]
    manifest_raw = json.loads(
        (FIXTURES_DIR.parent.parent / "community" / "submissions" / "fixture-novel-same-page" / "r1" / "manifest.json").read_text(
            encoding="utf-8"
        )
    )
    manifest_raw["specSha256"] = canonical_spec_sha256(same_page_pag)
    manifest_raw["testEvidence"]["specSha256"] = manifest_raw["specSha256"]
    manifest_raw["source"]["sourceSpecId"] = same_page_pag["id"]
    _man, _sp, comm_diags = validate_submission_pair(
        manifest_raw,
        same_page_pag,
        manifest_path="submissions/test/r1/manifest.json",
        source_path="submissions/test/r1/source.json",
    )
    assert any(
        d.code == "ADAPTER_CONTENT_PAGINATION_UNSUPPORTED" and d.fieldPath == "content.pagination"
        for d in comm_diags
    )


@pytest.mark.asyncio
async def test_content_pagination_engine_auto_capture_versions_and_errors(tmp_path: Path) -> None:
    spec_raw, pages = _load_paginated_fixtures()
    cert_dir = tmp_path / "certs"
    with _run_controlled_paginated_https_site(cert_dir) as (site_url, site_port, cert_path):
        live_spec = json.loads(json.dumps(spec_raw))
        live_spec["baseUrl"] = site_url
        live_spec["search"]["urlTemplate"] = f"{site_url}/search?q={{keyword}}"

        data_dir = tmp_path / "engine-data"
        port = find_free_port()
        cfg = EngineConfig(
            host="127.0.0.1",
            port=port,
            data_dir=data_dir,
            runtime_mode="controlled_test",
            allowed_fetch_hosts=[f"127.0.0.1:{site_port}"],
            controlled_test_ca_file=cert_path,
            max_fetch_bytes=64 * 1024,
            default_fetch_timeout_seconds=0.5,
        )
        app = create_app(cfg)
        base_url = f"http://127.0.0.1:{port}"

        with run_uvicorn_server(app, host="127.0.0.1", port=port):
            async with httpx.AsyncClient(base_url=base_url) as client:
                sess = await client.post("/api/v1/system/local-session", headers={"Origin": base_url})
                headers = {"Origin": base_url, "Authorization": f"Bearer {sess.json()['token']}"}

                created = await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "分页自动采集项目", "baseUrl": site_url},
                )
                assert created.status_code == 201
                detail = created.json()
                proj_id = detail["project"]["projectId"]
                web_id = detail["project"]["websiteId"]
                src_id = detail["project"]["sourceId"]
                rev = detail["project"]["revision"]

                upd = await client.patch(
                    f"/api/v1/projects/{proj_id}",
                    headers=headers,
                    json={"expectedRevision": rev, "draftSpec": live_spec},
                )
                assert upd.status_code == 200
                rev = upd.json()["project"]["revision"]

                # Bind primary 4 stages
                for st, url, key in (
                    ("search", f"{site_url}/search?q=%E6%98%9F%E6%B5%B7", "search"),
                    ("detail", f"{site_url}/book/1001.html", "detail"),
                    ("toc", f"{site_url}/book/1001/toc.html", "toc"),
                    ("content", f"{site_url}/book/1001/ch-1-p1.html", "ch1_p1"),
                ):
                    cap = await client.post(
                        f"/api/v1/websites/{web_id}/capture",
                        headers=headers,
                        json={
                            "stage": st,
                            "mode": "manual",
                            "pageUrl": url,
                            "html": pages[key],
                            "expectedRevision": rev,
                        },
                    )
                    assert cap.status_code == 200, cap.text
                    rev = cap.json()["projectRevision"]

                # Auto-capture continuation pages via HTTP fetcher (p2 fetched, stops at ch-2-p1.html)
                auto_cap = await client.post(
                    f"/api/v1/websites/{web_id}/capture/content-pages",
                    headers=headers,
                    json={"mode": "http", "expectedRevision": rev},
                )
                assert auto_cap.status_code == 200, auto_cap.text
                auto_body = auto_cap.json()
                rev = auto_body["projectRevision"]
                assert len(auto_body["capturedSnapshots"]) == 1
                assert auto_body["capturedSnapshots"][0]["pageUrl"] == f"{site_url}/book/1001/sub/ch-1-p2.html"
                assert auto_body["pagination"]["stopReason"] == "NEXT_CHAPTER_BOUNDARY"
                assert auto_body["pagination"]["verificationScope"] == "FULL_CHAPTER_VERIFIED"

                # Chain test on draft -> FULL_CHAPTER_VERIFIED -> save v1
                run_draft = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={
                        "projectId": proj_id,
                        "keyword": "星海",
                        "assertions": {
                            "expectedBookTitle": "星海远航",
                            "expectedContinuationSnippet": "ALPHA-CONTINUE-99",
                            "forbiddenNextChapterSnippet": "BETA-CHAPTER2-FORBIDDEN",
                            "expectedMinContentPages": 2,
                        },
                    },
                )
                assert run_draft.status_code == 200
                assert run_draft.json()["ok"] is True
                assert run_draft.json()["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
                assert run_draft.json()["stages"]["content"]["pagination"]["pagesMerged"] == 2

                # Preview rule endpoint accepts continuationSamples & returns pagination trace
                prev_res = await client.post(
                    "/api/v1/rules/preview",
                    headers=headers,
                    json={
                        "spec": live_spec,
                        "stage": "content",
                        "pageUrl": f"{site_url}/book/1001/ch-1-p1.html",
                        "html": pages["ch1_p1"],
                        "continuationSamples": [
                            {"pageUrl": f"{site_url}/book/1001/sub/ch-1-p2.html", "html": pages["ch1_p2"]}
                        ],
                        "stopUrls": [f"{site_url}/book/1001/ch-2-p1.html"],
                    },
                )
                assert prev_res.status_code == 200
                assert prev_res.json()["pagination"]["stopReason"] == "NEXT_CHAPTER_BOUNDARY"

                save_v1 = await client.post(
                    f"/api/v1/sources/{src_id}/versions",
                    headers=headers,
                    json={"expectedRevision": rev, "origin": "manual", "changeSummary": "绑定第1-2页分页样本"},
                )
                assert save_v1.status_code == 201, save_v1.text
                v1_id = save_v1.json()["versionId"]
                assert len(save_v1.json()["contentPageRefs"]) == 1
                rev = (await client.get(f"/api/v1/projects/{proj_id}", headers=headers)).json()["project"]["revision"]

                # Clear draft continuation pages -> draft becomes FULL_CHAPTER_PENDING, v1 replay STILL passes!
                cleared = await client.request(
                    "DELETE",
                    f"/api/v1/projects/{proj_id}/content-pages",
                    headers=headers,
                    json={"expectedRevision": rev},
                )
                assert cleared.status_code == 200
                rev = cleared.json()["project"]["revision"]
                assert cleared.json()["contentContinuationSnapshots"] == []

                draft_after_clear = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": proj_id, "keyword": "星海"},
                )
                assert draft_after_clear.status_code == 200
                assert draft_after_clear.json()["ok"] is False
                assert draft_after_clear.json()["contentVerificationScope"] == "FULL_CHAPTER_PENDING"

                replay_v1 = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": proj_id, "ruleSetId": v1_id, "keyword": "星海"},
                )
                assert replay_v1.status_code == 200
                assert replay_v1.json()["ok"] is True
                assert replay_v1.json()["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
                assert replay_v1.json()["stages"]["content"]["pagination"]["pagesMerged"] == 2

                # Rollback to v1 restores continuation snapshots into draft
                rb = await client.post(
                    f"/api/v1/sources/{src_id}/versions/{v1_id}/rollback",
                    headers=headers,
                    json={"expectedRevision": rev, "expectedCurrentVersionId": v1_id, "reason": "恢复续页绑定"},
                )
                assert rb.status_code == 200, rb.text
                rev = rb.json()["project"]["project"]["revision"]
                assert len(rb.json()["project"]["contentContinuationSnapshots"]) == 1

                # Error handling: 500, oversize, timeout -> FETCH_FAILED in auto-capture
                for err_target in ("error-500.html", "oversize.html", "slow.html"):
                    bad_p1 = pages["ch1_p1"].replace("sub/ch-1-p2.html", err_target)
                    cap_err = await client.post(
                        f"/api/v1/websites/{web_id}/capture",
                        headers=headers,
                        json={
                            "stage": "content",
                            "mode": "manual",
                            "pageUrl": f"{site_url}/book/1001/ch-1-p1.html",
                            "html": bad_p1,
                            "expectedRevision": rev,
                        },
                    )
                    assert cap_err.status_code == 200
                    rev = cap_err.json()["projectRevision"]

                    fail_auto = await client.post(
                        f"/api/v1/websites/{web_id}/capture/content-pages",
                        headers=headers,
                        json={"mode": "http", "expectedRevision": rev},
                    )
                    assert fail_auto.status_code == 200
                    rev = fail_auto.json()["projectRevision"]
                    assert fail_auto.json()["pagination"]["stopReason"] == "FETCH_FAILED"
                    assert fail_auto.json()["pagination"]["verificationScope"] == "FAILED"

                # Verify SQLite immutability trigger on rule_set_content_pages
                with sqlite3.connect(data_dir / "db" / "studio.db") as conn:
                    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
                        conn.execute(
                            "UPDATE rule_set_content_pages SET page_index = 9 WHERE rule_set_id = ?",
                            (v1_id,),
                        )

    # Also test legacy_v0001_sample.db auto-upgrade to 0007_content_pagination
    legacy_dir = tmp_path / "legacy-v0001-to-0007"
    (legacy_dir / "db").mkdir(parents=True, exist_ok=True)
    shutil.copy2(FIXTURES_DIR / "db" / "legacy_v0001_sample.db", legacy_dir / "db" / "studio.db")
    port_leg = find_free_port()
    app_leg = create_app(EngineConfig(host="127.0.0.1", port=port_leg, data_dir=legacy_dir))
    with run_uvicorn_server(app_leg, host="127.0.0.1", port=port_leg):
        with sqlite3.connect(legacy_dir / "db" / "studio.db") as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            assert {"source_draft_content_pages", "rule_set_content_pages", "test_run_pagination"}.issubset(tables)
            triggers = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()}
            assert "trg_rule_set_content_pages_immutable" in triggers


@pytest.mark.asyncio
async def test_content_pagination_workbench_e2e_browser(tmp_path: Path) -> None:
    assert (WEB_DIST_DIR / "index.html").is_file(), "Run Vue build before pagination Playwright E2E."
    spec_raw, pages = _load_paginated_fixtures()
    spec_without_pag = json.loads(json.dumps(spec_raw))
    del spec_without_pag["content"]["pagination"]

    data_dir = tmp_path / "e2e-pag-data"
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=data_dir, web_dist_dir=WEB_DIST_DIR))
    base_url = f"http://127.0.0.1:{port}"
    site_base = "https://fixture.example.test"

    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=base_url) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base_url})
            headers = {"Origin": base_url, "Authorization": f"Bearer {sess.json()['token']}"}
            proj_res = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "分页E2E工作台项目", "baseUrl": site_base},
            )
            assert proj_res.status_code == 201
            detail = proj_res.json()
            proj_id = detail["project"]["projectId"]
            web_id = detail["project"]["websiteId"]
            rev = detail["project"]["revision"]
            upd = await client.patch(
                f"/api/v1/projects/{proj_id}",
                headers=headers,
                json={"expectedRevision": rev, "draftSpec": spec_without_pag},
            )
            rev = upd.json()["project"]["revision"]

            for st, url, key in (
                ("search", f"{site_base}/search?q=%E6%98%9F%E6%B5%B7", "search"),
                ("detail", f"{site_base}/book/1001.html", "detail"),
                ("toc", f"{site_base}/book/1001/toc.html", "toc"),
                ("content", f"{site_base}/book/1001/ch-1-p1.html", "ch1_p1"),
            ):
                cap = await client.post(
                    f"/api/v1/websites/{web_id}/capture",
                    headers=headers,
                    json={"stage": st, "mode": "manual", "pageUrl": url, "html": pages[key], "expectedRevision": rev},
                )
                assert cap.status_code == 200
                rev = cap.json()["projectRevision"]

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = await browser.new_page()
                await page.goto(f"{base_url}/#/workbench?view=all", wait_until="networkidle")
                await page.wait_for_selector('[data-testid="active-project-workspace"]')

                # 1. Configure content.pagination in RuleEditorPanel and save draft
                await page.fill('[data-testid="spec-content-next-page-selector"]', "a.next-page")
                await page.fill('[data-testid="spec-content-max-pages"]', "10")
                await page.click('[data-testid="save-draft-btn"]')
                await page.wait_for_selector('[data-testid="draft-save-notice"]')

                # 2. Run chain test with only page 1 -> shows 整章待验证
                await page.get_by_test_id("chain-keyword-input").fill("星海")
                await page.click('[data-testid="run-chain-test-btn"]')
                await page.wait_for_selector('[data-testid="latest-test-run-ok"]')
                assert (await page.text_content('[data-testid="latest-test-run-ok"]')).strip() == "失败"
                scope_txt = await page.text_content('[data-testid="latest-test-run-content-scope"]')
                assert scope_txt is not None and "整章待验证" in scope_txt

                # 3. Add page 2 as continuation sample in StageSamplesPanel
                await page.click('[data-testid="sample-tab-content"]')
                await page.fill('[data-testid="sample-url-input-content"]', f"{site_base}/book/1001/sub/ch-1-p2.html")
                await page.fill('[data-testid="sample-html-textarea"]', pages["ch1_p2"])
                await page.click('[data-testid="capture-content-continuation-btn"]')
                await page.wait_for_selector('[data-testid="content-continuation-list"]')
                cont_list_text = await page.text_content('[data-testid="content-continuation-list"]')
                assert cont_list_text is not None and "第 2 页" in cont_list_text

                # 4. Run stage preview for content (merges page 1 + page 2) AND DebugInspector (verifies TOC boundary)
                await page.select_option('[data-testid="preview-stage-select"]', "content")
                await page.click('[data-testid="run-stage-preview-btn"]')
                await page.wait_for_selector('[data-testid="stage-preview-pagination"]')
                preview_pag_text = await page.text_content('[data-testid="stage-preview-pagination"]')
                assert preview_pag_text is not None and "已合并 2 页" in preview_pag_text
                preview_body_text = await page.text_content('[data-testid="stage-preview-extracted"]')
                assert preview_body_text is not None and "ALPHA-CONTINUE-99" in preview_body_text

                await page.select_option('[data-testid="debug-stage-select"]', "content")
                await page.click('[data-testid="run-stage-debug-btn"]')
                await page.wait_for_selector('[data-testid="stage-debug-pagination"]')
                debug_pag_text = await page.text_content('[data-testid="stage-debug-pagination"]')
                assert debug_pag_text is not None and "FULL_CHAPTER_VERIFIED" in debug_pag_text
                assert "NEXT_CHAPTER_BOUNDARY" in debug_pag_text

                # 5. Re-run chain test with continuation & next-chapter exclusion assertions
                await page.fill('[data-testid="chain-expected-continuation-snippet-input"]', "ALPHA-CONTINUE-99")
                await page.fill('[data-testid="chain-forbidden-next-chapter-snippet-input"]', "BETA-CHAPTER2-FORBIDDEN")
                await page.click('[data-testid="run-chain-test-btn"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"latest-test-run-ok\"]')?.textContent?.trim() === '四段通过'"
                )
                ok_scope = await page.text_content('[data-testid="latest-test-run-content-scope"]')
                assert ok_scope is not None and "已验证整章通过（共 2 页）" in ok_scope
                trace_items = await page.locator('[data-testid="content-pagination-trace-list"] li').count()
                assert trace_items == 3

                # 6. Save formal version v1 -> check Legado 3 succeeds and Code Novel Reader blocks
                await page.click('[data-testid="save-version-btn"]')
                await page.wait_for_selector('[data-testid="version-item-v1"]')
                v1_text = await page.text_content('[data-testid="version-item-v1"]')
                assert v1_text is not None and "续页：1 页" in v1_text

                await page.select_option('[data-testid="export-adapter-select"]', "legado-3::3.26101819")
                await page.click('[data-testid="export-legado-btn"]')
                await page.wait_for_selector('[data-testid="export-json-preview"]')
                export_json_text = await page.text_content('[data-testid="export-json-preview"]')
                assert export_json_text is not None and "nextContentUrl" in export_json_text

                await page.select_option('[data-testid="export-adapter-select"]', "code-novel-reader::0.7.4")
                await page.click('[data-testid="check-adapter-btn"]')
                await page.wait_for_selector('[data-testid="adapter-check-diagnostics"]')
                chk_diag = await page.text_content('[data-testid="adapter-check-diagnostics"]')
                assert chk_diag is not None and "ADAPTER_CONTENT_PAGINATION_UNSUPPORTED" in chk_diag
            finally:
                await browser.close()


def test_content_pagination_item1_full_chapter_determination() -> None:
    spec_raw, pages = _load_paginated_fixtures()
    spec = validate_source(spec_raw).spec
    assert spec is not None
    base_url = "https://fixture.example.test"

    search_s = _sample("search", f"{base_url}/search?q=%E6%98%9F%E6%B5%B7", pages["search"])
    detail_s = _sample("detail", f"{base_url}/book/1001.html", pages["detail"])
    toc_s = _sample("toc", f"{base_url}/book/1001/toc.html", pages["toc"])

    # 1. Page 1 zero-hit with NO bound continuations -> FIRST_PAGE_NO_NEXT_LINK (FULL_CHAPTER_PENDING, not ok)
    p1_no_next = _sample(
        "content",
        f"{base_url}/book/1001/ch-1-p1.html",
        pages["ch1_p1"].replace('<a class="next-page" href="sub/ch-1-p2.html">下一页（章内续页）</a>', ""),
    )
    res_p1_zero = core_runner.test_chain_by_stage(
        spec,
        {"search": search_s, "detail": detail_s, "toc": toc_s, "content": p1_no_next},
        "星海",
        content_continuation_samples=[],
    )
    assert res_p1_zero.ok is False
    assert res_p1_zero.contentVerificationScope == "FULL_CHAPTER_PENDING"
    pg0 = res_p1_zero.stages["content"].pagination
    assert pg0 is not None
    assert pg0.fullChapterVerified is False
    assert pg0.stopReason == "FIRST_PAGE_NO_NEXT_LINK"
    assert any(d.code == "PAGINATION_NEXT_LINK_NOT_FOUND" for d in res_p1_zero.diagnostics)

    # 2. Page 1 zero-hit WITH bound continuation snapshots -> UNCONSUMED_CONTINUATIONS (FAILED)
    p2_final = _sample(
        "content",
        f"{base_url}/book/1001/sub/ch-1-p2.html",
        pages["ch1_p2"].replace('<a class="next-page" href="../ch-2-p1.html">下一章：第二章 归途</a>', ""),
    )
    res_p1_zero_with_bound = core_runner.test_chain_by_stage(
        spec,
        {"search": search_s, "detail": detail_s, "toc": toc_s, "content": p1_no_next},
        "星海",
        content_continuation_samples=[p2_final],
    )
    assert res_p1_zero_with_bound.ok is False
    assert res_p1_zero_with_bound.contentVerificationScope == "FAILED"
    pg_zero_bound = res_p1_zero_with_bound.stages["content"].pagination
    assert pg_zero_bound is not None
    assert pg_zero_bound.fullChapterVerified is False
    assert pg_zero_bound.stopReason == "UNCONSUMED_CONTINUATIONS"
    assert pg_zero_bound.unconsumedUrls == [p2_final.pageUrl]
    assert any(d.code == "PAGINATION_UNCONSUMED_CONTINUATIONS" for d in res_p1_zero_with_bound.diagnostics)

    # 3. Mid-chain early stop leaving page 3 bound unconsumed -> UNCONSUMED_CONTINUATIONS (FAILED)
    p1_to_p2 = _sample("content", f"{base_url}/book/1001/ch-1-p1.html", pages["ch1_p1"])
    p3_extra = _sample(
        "content",
        f"{base_url}/book/1001/sub/ch-1-p3.html",
        pages["ch1_p2"].replace("ALPHA-CONTINUE-99", "ALPHA-P3-UNCONSUMED"),
    )
    res_mid_unconsumed = core_runner.test_chain_by_stage(
        spec,
        {"search": search_s, "detail": detail_s, "toc": toc_s, "content": p1_to_p2},
        "星海",
        content_continuation_samples=[p2_final, p3_extra],
    )
    assert res_mid_unconsumed.ok is False
    assert res_mid_unconsumed.contentVerificationScope == "FAILED"
    pg_mid = res_mid_unconsumed.stages["content"].pagination
    assert pg_mid is not None
    assert pg_mid.fullChapterVerified is False
    assert pg_mid.stopReason == "UNCONSUMED_CONTINUATIONS"
    assert pg_mid.unconsumedUrls == [p3_extra.pageUrl]
    assert any(d.code == "PAGINATION_UNCONSUMED_CONTINUATIONS" for d in res_mid_unconsumed.diagnostics)

    # 4. True multi-page final page (p1 -> p2 with NO next link, all bound continuations consumed) -> FULL_CHAPTER_VERIFIED
    res_true_end = core_runner.test_chain_by_stage(
        spec,
        {"search": search_s, "detail": detail_s, "toc": toc_s, "content": p1_to_p2},
        "星海",
        content_continuation_samples=[p2_final],
    )
    assert res_true_end.ok is True
    assert res_true_end.contentVerificationScope == "FULL_CHAPTER_VERIFIED"
    pg_end = res_true_end.stages["content"].pagination
    assert pg_end is not None
    assert pg_end.fullChapterVerified is True
    assert pg_end.stopReason == "NO_NEXT_LINK"
    assert pg_end.pagesMerged == 2
    assert pg_end.unconsumedUrls == []

    # 5. Legacy single-page spec without pagination stays unaffected
    single_raw = json.loads(json.dumps(spec_raw))
    del single_raw["content"]["pagination"]
    single_spec = validate_source(single_raw).spec
    assert single_spec is not None
    res_single = core_runner.test_chain_by_stage(
        single_spec,
        {"search": search_s, "detail": detail_s, "toc": toc_s, "content": p1_no_next},
        "星海",
    )
    assert res_single.ok is True
    assert res_single.contentVerificationScope == "FIRST_PAGE_SAMPLE"
    assert res_single.stages["content"].pagination is not None
    assert res_single.stages["content"].pagination.stopReason == "SINGLE_PAGE"


@contextmanager
def _run_redirect_https_site(cert_dir: Path) -> Iterator[tuple[str, int, Path, dict[str, int]]]:
    bound_port = find_free_port()
    _spec, pages = _load_paginated_fixtures()
    request_counts: dict[str, int] = {}
    redirects = {
        "/book/1001/p2-alias.html": "/book/1001/sub/canonical-p2.html",
        "/book/1001/next-alias.html": "/book/1001/ch-2-p1.html",
        "/book/1001/cycle-alias.html": "/book/1001/ch-1-p1.html",
        "/book/1001/dup-alias.html": "/book/1001/dup-target.html",
    }
    html_routes = {
        "/search": pages["search"],
        "/book/1001.html": pages["detail"],
        "/book/1001/toc.html": pages["toc"],
        "/book/1001/ch-1-p1.html": pages["ch1_p1"].replace("sub/ch-1-p2.html", "p2-alias.html"),
        "/book/1001/sub/canonical-p2.html": (
            pages["ch1_p2"]
            .replace("ALPHA-CONTINUE-99", "REDIRECT-P2-ALPHA")
            .replace("../ch-2-p1.html", "p3.html")
        ),
        "/book/1001/sub/p3.html": pages["ch1_p2"].replace("ALPHA-CONTINUE-99", "REDIRECT-P3-OMEGA"),
        "/book/1001/ch-2-p1.html": pages["ch2_p1"],
        "/book/1001/dup-target.html": pages["ch1_p1"].replace("p2-alias.html", "nowhere.html"),
    }

    class RedirectHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            request_counts[path] = request_counts.get(path, 0) + 1
            if path in redirects:
                self.send_response(302)
                self.send_header("Location", redirects[path])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path == "/book/1001/err-500.html":
                body = b"upstream 500"
                self.send_response(500)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            html_str = html_routes.get(path)
            if html_str is None:
                self.send_response(404)
                self.end_headers()
                return
            raw = html_str.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", bound_port), RedirectHandler)
    cert_path, key_path = create_self_signed_cert(cert_dir)
    ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ssl_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    server.socket = ssl_ctx.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    wait_for_port("127.0.0.1", bound_port)
    try:
        yield f"https://127.0.0.1:{bound_port}", bound_port, cert_path, request_counts
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


@pytest.mark.asyncio
async def test_content_pagination_item2_redirects_and_offline_replay(tmp_path: Path) -> None:
    spec_raw, pages = _load_paginated_fixtures()
    cert_dir = tmp_path / "redirect-certs"
    port = find_free_port()
    data_dir = tmp_path / "redirect-engine-data"

    with _run_redirect_https_site(cert_dir) as (site_url, site_port, cert_path, req_counts):
        live_spec = json.loads(json.dumps(spec_raw))
        live_spec["baseUrl"] = site_url
        live_spec["search"]["urlTemplate"] = f"{site_url}/search?q={{keyword}}"
        cfg = EngineConfig(
            host="127.0.0.1",
            port=port,
            data_dir=data_dir,
            runtime_mode="controlled_test",
            allowed_fetch_hosts=[f"127.0.0.1:{site_port}"],
            controlled_test_ca_file=cert_path,
            max_fetch_bytes=64 * 1024,
            default_fetch_timeout_seconds=1.0,
        )
        app = create_app(cfg)
        base_url = f"http://127.0.0.1:{port}"

        with run_uvicorn_server(app, host="127.0.0.1", port=port):
            async with httpx.AsyncClient(base_url=base_url, timeout=15.0) as client:
                sess = await client.post("/api/v1/system/local-session", headers={"Origin": base_url})
                headers = {"Origin": base_url, "Authorization": f"Bearer {sess.json()['token']}"}

                created = await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "重定向分页项目", "baseUrl": site_url},
                )
                proj_id = created.json()["project"]["projectId"]
                web_id = created.json()["project"]["websiteId"]
                src_id = created.json()["project"]["sourceId"]
                rev = created.json()["project"]["revision"]

                rev = (
                    await client.patch(
                        f"/api/v1/projects/{proj_id}",
                        headers=headers,
                        json={"expectedRevision": rev, "draftSpec": live_spec},
                    )
                ).json()["project"]["revision"]

                p1_redirect_html = pages["ch1_p1"].replace("sub/ch-1-p2.html", "p2-alias.html")
                for st, url, html_txt in (
                    ("search", f"{site_url}/search?q=%E6%98%9F%E6%B5%B7", pages["search"]),
                    ("detail", f"{site_url}/book/1001.html", pages["detail"]),
                    ("toc", f"{site_url}/book/1001/toc.html", pages["toc"]),
                    ("content", f"{site_url}/book/1001/ch-1-p1.html", p1_redirect_html),
                ):
                    cap = await client.post(
                        f"/api/v1/websites/{web_id}/capture",
                        headers=headers,
                        json={"stage": st, "mode": "manual", "pageUrl": url, "html": html_txt, "expectedRevision": rev},
                    )
                    assert cap.status_code == 200, cap.text
                    rev = cap.json()["projectRevision"]

                # Auto-capture follows 302 p2-alias -> sub/canonical-p2 -> relative sub/p3 -> stops at ch-2-p1
                auto_cap = await client.post(
                    f"/api/v1/websites/{web_id}/capture/content-pages",
                    headers=headers,
                    json={"mode": "http", "expectedRevision": rev},
                )
                assert auto_cap.status_code == 200, auto_cap.text
                auto_body = auto_cap.json()
                rev = auto_body["projectRevision"]
                assert len(auto_body["capturedSnapshots"]) == 2
                assert auto_body["capturedSnapshots"][0]["pageUrl"] == f"{site_url}/book/1001/sub/canonical-p2.html"
                assert auto_body["capturedSnapshots"][0]["requestedUrl"] == f"{site_url}/book/1001/p2-alias.html"
                assert auto_body["capturedSnapshots"][1]["pageUrl"] == f"{site_url}/book/1001/sub/p3.html"
                assert auto_body["pagination"]["stopReason"] == "NEXT_CHAPTER_BOUNDARY"
                assert auto_body["pagination"]["verificationScope"] == "FULL_CHAPTER_VERIFIED"

                # Verify each redirected hop fetched at most once during capture
                assert req_counts.get("/book/1001/p2-alias.html") == 1
                assert req_counts.get("/book/1001/sub/canonical-p2.html") == 1
                assert req_counts.get("/book/1001/sub/p3.html") == 1

                # Verify ContentPageAlias persisted in SQLite
                with sqlite3.connect(str(data_dir / "db" / "studio.db")) as conn:
                    alias_rows = conn.execute("SELECT snapshot_id, requested_url FROM content_page_aliases").fetchall()
                    assert len(alias_rows) == 1
                    assert alias_rows[0] == (
                        auto_body["capturedSnapshots"][0]["snapshotId"],
                        f"{site_url}/book/1001/p2-alias.html",
                    )

                # Run offline test inside same engine while checking request counts do NOT increment, save v1
                before_offline = dict(req_counts)
                chain_live_offline = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={
                        "projectId": proj_id,
                        "keyword": "星海",
                        "assertions": {
                            "expectedContinuationSnippet": "REDIRECT-P3-OMEGA",
                            "forbiddenNextChapterSnippet": "BETA-CHAPTER2-FORBIDDEN",
                        },
                    },
                )
                assert chain_live_offline.status_code == 200, chain_live_offline.text
                r_body = chain_live_offline.json()
                assert r_body["ok"] is True
                assert r_body["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
                assert r_body["stages"]["content"]["pagination"]["pagesMerged"] == 3
                assert r_body["stages"]["content"]["pagination"]["stopReason"] == "NEXT_CHAPTER_BOUNDARY"
                assert "REDIRECT-P2-ALPHA" in r_body["stages"]["content"]["extracted"]["body"]
                assert "REDIRECT-P3-OMEGA" in r_body["stages"]["content"]["extracted"]["body"]
                assert req_counts == before_offline

                v1 = await client.post(
                    f"/api/v1/sources/{src_id}/versions",
                    headers=headers,
                    json={"changeSummary": "Redirect v1"},
                )
                assert v1.status_code == 201, v1.text
                v1_id = v1.json()["versionId"]
                assert len(v1.json()["contentPageRefs"]) == 2
                assert v1.json()["contentPageRefs"][0]["requestedUrl"] == f"{site_url}/book/1001/p2-alias.html"
                rev = (await client.get(f"/api/v1/projects/{proj_id}", headers=headers)).json()["project"]["revision"]

                # Test failed auto-captures leave draft continuations and formal v1 untouched
                for bad_href, expected_stop in (
                    ("cycle-alias.html", "CYCLE_DETECTED"),
                    ("dup-alias.html", "DUPLICATE_CONTENT"),
                    ("err-500.html", "FETCH_FAILED"),
                ):
                    bad_p1 = pages["ch1_p1"].replace("sub/ch-1-p2.html", bad_href)
                    cap_bad = await client.post(
                        f"/api/v1/websites/{web_id}/capture",
                        headers=headers,
                        json={
                            "stage": "content",
                            "mode": "manual",
                            "pageUrl": f"{site_url}/book/1001/ch-1-p1.html",
                            "html": bad_p1,
                            "expectedRevision": rev,
                        },
                    )
                    assert cap_bad.status_code == 200
                    rev = cap_bad.json()["projectRevision"]

                    fail_cap = await client.post(
                        f"/api/v1/websites/{web_id}/capture/content-pages",
                        headers=headers,
                        json={"mode": "http", "expectedRevision": rev},
                    )
                    assert fail_cap.status_code == 200
                    fb = fail_cap.json()
                    assert fb["capturedSnapshots"] == []
                    assert fb["projectRevision"] == rev
                    assert fb["pagination"]["stopReason"] == expected_stop

                    # Existing draft continuations and formal v1 remain untouched
                    detail_after = (await client.get(f"/api/v1/projects/{proj_id}", headers=headers)).json()
                    assert len(detail_after["contentContinuationSnapshots"]) == 2
                    assert len(detail_after["versions"][0]["contentPageRefs"]) == 2

                # Redirect directly onto TOC Chapter 2 boundary -> stops cleanly & replays offline
                boundary_p1 = pages["ch1_p1"].replace("sub/ch-1-p2.html", "next-alias.html")
                cap_b = await client.post(
                    f"/api/v1/websites/{web_id}/capture",
                    headers=headers,
                    json={
                        "stage": "content",
                        "mode": "manual",
                        "pageUrl": f"{site_url}/book/1001/ch-1-p1.html",
                        "html": boundary_p1,
                        "expectedRevision": rev,
                    },
                )
                assert cap_b.status_code == 200
                rev = cap_b.json()["projectRevision"]
                cap_b_auto = await client.post(
                    f"/api/v1/websites/{web_id}/capture/content-pages",
                    headers=headers,
                    json={"mode": "http", "expectedRevision": rev},
                )
                assert cap_b_auto.status_code == 200
                b_json = cap_b_auto.json()
                assert b_json["pagination"]["stopReason"] == "NEXT_CHAPTER_BOUNDARY"
                assert b_json["pagination"]["stoppedAtUrl"] == f"{site_url}/book/1001/ch-2-p1.html"
                assert len(b_json["capturedSnapshots"]) == 1
                assert b_json["capturedSnapshots"][0]["pageUrl"] == f"{site_url}/book/1001/ch-2-p1.html"
                assert b_json["capturedSnapshots"][0]["requestedUrl"] == f"{site_url}/book/1001/next-alias.html"

                before_b_off = dict(req_counts)
                replay_b = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": proj_id, "keyword": "星海"},
                )
                assert replay_b.status_code == 200, replay_b.text
                rb_json = replay_b.json()
                assert rb_json["ok"] is True
                assert rb_json["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
                assert rb_json["stages"]["content"]["pagination"]["stopReason"] == "NEXT_CHAPTER_BOUNDARY"
                assert rb_json["stages"]["content"]["pagination"]["pagesMerged"] == 1
                assert "BETA-CHAPTER2-FORBIDDEN" not in rb_json["stages"]["content"]["extracted"]["body"]
                assert req_counts == before_b_off

    # HTTPS server is now CLOSED: restart Local Engine from same data_dir and replay formal v1 offline!
    offline_port = find_free_port()
    offline_app = create_app(
        EngineConfig(
            host="127.0.0.1",
            port=offline_port,
            data_dir=data_dir,
            runtime_mode="controlled_test",
        )
    )
    offline_base = f"http://127.0.0.1:{offline_port}"
    with run_uvicorn_server(offline_app, host="127.0.0.1", port=offline_port):
        async with httpx.AsyncClient(base_url=offline_base, timeout=15.0) as off_client:
            sess = await off_client.post("/api/v1/system/local-session", headers={"Origin": offline_base})
            headers = {"Origin": offline_base, "Authorization": f"Bearer {sess.json()['token']}"}
            replay = await off_client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": proj_id, "ruleSetId": v1_id, "keyword": "星海"},
            )
            assert replay.status_code == 200, replay.text
            rep_body = replay.json()
            assert rep_body["ok"] is True
            assert rep_body["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
            assert rep_body["stages"]["content"]["pagination"]["pagesMerged"] == 3
            assert "REDIRECT-P2-ALPHA" in rep_body["stages"]["content"]["extracted"]["body"]
            assert "REDIRECT-P3-OMEGA" in rep_body["stages"]["content"]["extracted"]["body"]


@pytest.mark.asyncio
async def test_content_pagination_item3_legado_multi_match_guard(tmp_path: Path) -> None:
    spec_raw, pages = _load_paginated_fixtures()
    spec = validate_source(spec_raw).spec
    assert spec is not None
    base_url = "https://fixture.example.test"

    search_s = _sample("search", f"{base_url}/search?q=%E6%98%9F%E6%B5%B7", pages["search"])
    detail_s = _sample("detail", f"{base_url}/book/1001.html", pages["detail"])
    toc_s = _sample("toc", f"{base_url}/book/1001/toc.html", pages["toc"])
    p2_s = _sample("content", f"{base_url}/book/1001/sub/ch-1-p2.html", pages["ch1_p2"])

    # Simultaneous match of Next Page + Next Chapter under a.next-page
    ambig_html = pages["ch1_p1"].replace(
        '<a class="next-page" href="sub/ch-1-p2.html">下一页（章内续页）</a>',
        '<a class="next-page" href="sub/ch-1-p2.html">下一页</a><a class="next-page" href="ch-2-p1.html">下一章</a>',
    )
    ambig_s = _sample("content", f"{base_url}/book/1001/ch-1-p1.html", ambig_html)

    chain_ambig = core_runner.test_chain_by_stage(
        spec,
        {"search": search_s, "detail": detail_s, "toc": toc_s, "content": ambig_s},
        "星海",
        content_continuation_samples=[p2_s],
    )
    assert chain_ambig.ok is False
    assert chain_ambig.stages["content"].pagination is not None
    assert chain_ambig.stages["content"].pagination.stopReason == "AMBIGUOUS_NEXT_URL"
    assert any(d.code == "PAGINATION_AMBIGUOUS_NEXT_URL" for d in chain_ambig.diagnostics)

    legado = Legado3Adapter()
    chk_ambig = legado.check(spec, "3.26101819", content_samples=[ambig_s, p2_s])
    assert chk_ambig.ok is False
    assert any(
        d.code == "ADAPTER_LEGADO_NEXT_CONTENT_MULTI_MATCH" and d.fieldPath == "content.pagination.nextPageUrl"
        for d in chk_ambig.diagnostics
    )

    # Comma multi-selector is statically blocked on Legado check & export
    comma_raw = json.loads(json.dumps(spec_raw))
    comma_raw["content"]["pagination"]["nextPageUrl"]["selector"] = "a.next-page, a.next-chap"
    comma_spec = validate_source(comma_raw).spec
    assert comma_spec is not None
    chk_comma = legado.check(comma_spec, "3.26101819")
    assert chk_comma.ok is False
    assert any(
        d.code == "ADAPTER_LEGADO_NEXT_CONTENT_MULTI_SELECTOR"
        and d.fieldPath == "content.pagination.nextPageUrl.selector"
        for d in chk_comma.diagnostics
    )
    with pytest.raises(AdapterExportError):
        legado.export(comma_spec, "3.26101819")

    # Duplicate identical href on two matching buttons stays allowed (Legado getStringList deduplicates identical URLs)
    dup_btn_html = pages["ch1_p1"].replace(
        '<a class="next-page" href="sub/ch-1-p2.html">下一页（章内续页）</a>',
        '<a class="next-page" href="sub/ch-1-p2.html">顶部下一页</a><a class="next-page" href="sub/ch-1-p2.html">底部下一页</a>',
    )
    dup_btn_s = _sample("content", f"{base_url}/book/1001/ch-1-p1.html", dup_btn_html)
    chain_dup_btn = core_runner.test_chain_by_stage(
        spec,
        {"search": search_s, "detail": detail_s, "toc": toc_s, "content": dup_btn_s},
        "星海",
        content_continuation_samples=[p2_s],
    )
    assert chain_dup_btn.ok is True
    assert chain_dup_btn.contentVerificationScope == "FULL_CHAPTER_VERIFIED"
    assert legado.check(spec, "3.26101819", content_samples=[dup_btn_s, p2_s]).ok is True

    # End-to-end HTTP check/export & community submission blocking
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "item3-data"))
    ep = f"http://127.0.0.1:{port}"
    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=ep, timeout=15.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": ep})
            headers = {"Origin": ep, "Authorization": f"Bearer {sess.json()['token']}"}

            proj = await client.post("/api/v1/projects", headers=headers, json={"name": "Legado语义校验", "baseUrl": base_url})
            pid = proj.json()["project"]["projectId"]
            wid = proj.json()["project"]["websiteId"]
            sid = proj.json()["project"]["sourceId"]
            rev = proj.json()["project"]["revision"]
            rev = (
                await client.patch(
                    f"/api/v1/projects/{pid}",
                    headers=headers,
                    json={"expectedRevision": rev, "draftSpec": spec_raw},
                )
            ).json()["project"]["revision"]

            for st, url, html_txt in (
                ("search", f"{base_url}/search?q=%E6%98%9F%E6%B5%B7", pages["search"]),
                ("detail", f"{base_url}/book/1001.html", pages["detail"]),
                ("toc", f"{base_url}/book/1001/toc.html", pages["toc"]),
                ("content", f"{base_url}/book/1001/ch-1-p1.html", ambig_html),
            ):
                cap = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={"stage": st, "mode": "manual", "pageUrl": url, "html": html_txt, "expectedRevision": rev},
                )
                rev = cap.json()["projectRevision"]

            cont_cap = await client.post(
                f"/api/v1/websites/{wid}/capture",
                headers=headers,
                json={
                    "stage": "content",
                    "mode": "manual",
                    "pageUrl": p2_s.pageUrl,
                    "html": pages["ch1_p2"],
                    "contentPageRole": "continuation",
                    "expectedRevision": rev,
                },
            )
            assert cont_cap.status_code == 200

            chain_fail = await client.post("/api/v1/tests/runs", headers=headers, json={"projectId": pid, "keyword": "星海"})
            assert chain_fail.status_code == 200 and chain_fail.json()["ok"] is False

            v1 = await client.post(
                f"/api/v1/sources/{sid}/versions",
                headers=headers,
                json={"changeSummary": "ambiguous v1"},
            )
            assert v1.status_code == 201
            v1_id = v1.json()["versionId"]
            v1_run = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": pid, "ruleSetId": v1_id, "keyword": "星海"},
            )
            assert v1_run.status_code == 200 and v1_run.json()["ok"] is False

            chk_http = await client.post(
                "/api/v1/adapters/legado-3/check",
                headers=headers,
                json={"sourceId": sid, "versionId": v1_id, "targetVersion": "3.26101819"},
            )
            assert chk_http.status_code == 200
            assert chk_http.json()["ok"] is False
            assert any(d["code"] == "ADAPTER_LEGADO_NEXT_CONTENT_MULTI_MATCH" for d in chk_http.json()["diagnostics"])

            exp_http = await client.post(
                f"/api/v1/sources/{sid}/export",
                headers=headers,
                json={"versionId": v1_id, "adapterId": "legado-3", "targetVersion": "3.26101819"},
            )
            assert exp_http.status_code == 422
            assert exp_http.json()["error"]["code"] == "ADAPTER_LEGADO_NEXT_CONTENT_MULTI_MATCH"
            assert exp_http.json()["error"]["fieldPath"] == "content.pagination.nextPageUrl"

            sub_prev = await client.post(
                f"/api/v1/sources/{sid}/submission-package/preview",
                headers=headers,
                json={
                    "versionId": v1_id,
                    "entryId": "ambiguous-next-page-test",
                    "revision": 1,
                    "contributor": "tester",
                    "license": "MIT",
                    "changeSummary": "Attempt submission with ambiguous nextPageUrl",
                    "originType": "controlled-fixture",
                    "targets": [{"adapterId": "legado-3", "targetVersion": "3.26101819", "evidenceType": "controlled-fixture"}],
                },
            )
            assert sub_prev.status_code == 200
            sub_body = sub_prev.json()
            assert sub_body["eligible"] is False
            codes = {d["code"] for d in sub_body["diagnostics"]}
            assert "ADAPTER_LEGADO_NEXT_CONTENT_MULTI_MATCH" in codes
            assert "SUBMISSION_PAGINATION_UNVERIFIED" in codes

            # Direct validate_submission_pair block check
            single_manifest = {
                "manifestVersion": 1,
                "id": "ambiguous-pair-check",
                "revision": 1,
                "kind": "novel",
                "name": spec.name,
                "contributor": "tester",
                "source": {"siteName": "Fixture", "baseUrl": base_url, "originType": "controlled-fixture", "sourceSpecId": str(spec.id)},
                "license": "MIT",
                "changeSummary": "Check",
                "specSha256": canonical_spec_sha256(spec.model_dump(mode="json")),
                "targets": [{"adapterId": "legado-3", "targetVersion": "3.26101819", "compatibilityStatus": "fixture-verified", "evidenceType": "controlled-fixture"}],
                "testEvidence": {
                    "evidenceType": "controlled-fixture",
                    "verifiedAt": "2026-01-01T00:00:00Z",
                    "sourceVersionNumber": 1,
                    "allStagesPassed": True,
                    "stages": {
                        st: {"ok": True, "matchCount": 1, "sampleSha256": "a" * 64, "sampleByteSize": 100, "inputKind": "controlled-fixture"}
                        for st in ("search", "detail", "toc", "content")
                    },
                    "assertionTypes": [],
                    "samplesFingerprint": "b" * 64,
                    "specSha256": canonical_spec_sha256(spec.model_dump(mode="json")),
                },
            }
            _m, _s, pair_diags = validate_submission_pair(
                single_manifest,
                spec.model_dump(mode="json"),
                manifest_path="manifest.json",
                source_path="source.json",
                content_samples=[ambig_s, p2_s],
            )
            assert any(d.code == "ADAPTER_LEGADO_NEXT_CONTENT_MULTI_MATCH" for d in pair_diags)


@pytest.mark.asyncio
async def test_content_pagination_item4_unified_context_and_repair(tmp_path: Path) -> None:
    from local_engine.ai import MockProviderState, create_mock_provider_app

    spec_raw, pages = _load_paginated_fixtures()
    base_url = "https://fixture.example.test"
    rep_state = MockProviderState(
        expected_api_key="sk-pag-repair",
        models=["mock-repair-v1"],
        repair_payload={
            "patches": [
                {"op": "replace", "fieldPath": "content.pagination.nextPageUrl.selector", "value": "a.next-page"}
            ],
            "rationale": "Restore selector a.next-page for continuation pagination.",
            "uncertainties": [],
        },
    )
    rep_port = find_free_port()
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "item4-data"))
    ep = f"http://127.0.0.1:{port}"

    with (
        run_uvicorn_server(create_mock_provider_app(rep_state), host="127.0.0.1", port=rep_port),
        run_uvicorn_server(app, host="127.0.0.1", port=port),
    ):
        async with httpx.AsyncClient(base_url=ep, timeout=20.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": ep})
            headers = {"Origin": ep, "Authorization": f"Bearer {sess.json()['token']}"}

            await client.post(
                "/api/v1/ai/providers",
                headers=headers,
                json={
                    "providerId": "prov-pag-rep",
                    "name": "Pag Repair Mock",
                    "endpoint": f"http://127.0.0.1:{rep_port}",
                    "defaultModel": "mock-repair-v1",
                    "apiKey": "sk-pag-repair",
                    "timeoutSeconds": 3.0,
                },
            )
            await client.put(
                "/api/v1/ai/bindings/rule_repair",
                headers=headers,
                json={"providerId": "prov-pag-rep", "model": "mock-repair-v1"},
            )

            proj = await client.post("/api/v1/projects", headers=headers, json={"name": "统一上下文测试", "baseUrl": base_url})
            pid = proj.json()["project"]["projectId"]
            wid = proj.json()["project"]["websiteId"]
            sid = proj.json()["project"]["sourceId"]
            rev = proj.json()["project"]["revision"]

            rev = (
                await client.patch(
                    f"/api/v1/projects/{pid}",
                    headers=headers,
                    json={"expectedRevision": rev, "draftSpec": spec_raw},
                )
            ).json()["project"]["revision"]

            for st, url, html_txt in (
                ("search", f"{base_url}/search?q=%E6%98%9F%E6%B5%B7", pages["search"]),
                ("detail", f"{base_url}/book/1001.html", pages["detail"]),
                ("toc", f"{base_url}/book/1001/toc.html", pages["toc"]),
                ("content", f"{base_url}/book/1001/ch-1-p1.html", pages["ch1_p1"]),
            ):
                rev = (
                    await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={"stage": st, "mode": "manual", "pageUrl": url, "html": html_txt, "expectedRevision": rev},
                    )
                ).json()["projectRevision"]

            rev = (
                await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={
                        "stage": "content",
                        "mode": "manual",
                        "pageUrl": f"{base_url}/book/1001/sub/ch-1-p2.html",
                        "html": pages["ch1_p2"],
                        "contentPageRole": "continuation",
                        "expectedRevision": rev,
                    },
                )
            ).json()["projectRevision"]

            chain_ok = await client.post("/api/v1/tests/runs", headers=headers, json={"projectId": pid, "keyword": "星海"})
            assert chain_ok.status_code == 200 and chain_ok.json()["ok"] is True
            assert chain_ok.json()["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"

            v1 = await client.post(
                f"/api/v1/sources/{sid}/versions",
                headers=headers,
                json={"changeSummary": "Unified v1"},
            )
            assert v1.status_code == 201
            v1_id = v1.json()["versionId"]
            v1_run = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": pid, "ruleSetId": v1_id, "keyword": "星海"},
            )
            assert v1_run.status_code == 200 and v1_run.json()["ok"] is True
            rev = (await client.get(f"/api/v1/projects/{pid}", headers=headers)).json()["project"]["revision"]

            # 1. All 4 entrypoints agree on FULL_CHAPTER_VERIFIED & NEXT_CHAPTER_BOUNDARY, and passing sample is NOT eligible for repair
            prev_draft = await client.post(
                "/api/v1/rules/preview",
                headers=headers,
                json={
                    "projectId": pid,
                    "spec": spec_raw,
                    "stage": "content",
                    "pageUrl": f"{base_url}/book/1001/ch-1-p1.html",
                    "html": pages["ch1_p1"],
                },
            )
            assert prev_draft.status_code == 200
            assert prev_draft.json()["ok"] is True
            assert prev_draft.json()["pagination"]["verificationScope"] == "FULL_CHAPTER_VERIFIED"
            assert prev_draft.json()["pagination"]["stopReason"] == "NEXT_CHAPTER_BOUNDARY"

            dbg_draft = await client.post(
                f"/api/v1/projects/{pid}/debug/stage",
                headers=headers,
                json={"stage": "content"},
            )
            assert dbg_draft.status_code == 200 and dbg_draft.json()["ok"] is True
            assert dbg_draft.json()["pagination"]["stopReason"] == "NEXT_CHAPTER_BOUNDARY"

            rep_not_failed = await client.post(
                "/api/v1/repairs/preview-payload",
                headers=headers,
                json={"projectId": pid, "task": "rule_repair", "triggerKind": "stage_debug", "stage": "content"},
            )
            assert rep_not_failed.status_code == 422
            assert rep_not_failed.json()["error"]["code"] == "SOURCE_TEST_NOT_FAILED"

            # 2. Mutate draft TOC (remove ch-2 boundary) & clear draft continuations -> formal v1 stays strictly isolated!
            unrelated_toc = "<html><body><ul class='chapters'><li><a href='/book/1001/ch-1-p1.html'>第一章</a></li></ul></body></html>"
            rev = (
                await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={
                        "stage": "toc",
                        "mode": "manual",
                        "pageUrl": f"{base_url}/book/1001/toc.html",
                        "html": unrelated_toc,
                        "expectedRevision": rev,
                    },
                )
            ).json()["projectRevision"]
            del_cont = await client.request(
                "DELETE",
                f"/api/v1/projects/{pid}/content-pages",
                headers=headers,
                json={"expectedRevision": rev},
            )
            assert del_cont.status_code == 200
            rev = del_cont.json()["project"]["revision"]

            prev_v1 = await client.post(
                "/api/v1/rules/preview",
                headers=headers,
                json={
                    "projectId": pid,
                    "ruleSetId": v1_id,
                    "spec": spec_raw,
                    "stage": "content",
                    "pageUrl": f"{base_url}/book/1001/ch-1-p1.html",
                    "html": pages["ch1_p1"],
                },
            )
            assert prev_v1.status_code == 200 and prev_v1.json()["ok"] is True
            assert prev_v1.json()["pagination"]["verificationScope"] == "FULL_CHAPTER_VERIFIED"
            assert prev_v1.json()["pagination"]["stopReason"] == "NEXT_CHAPTER_BOUNDARY"

            dbg_v1 = await client.post(
                f"/api/v1/projects/{pid}/debug/stage",
                headers=headers,
                json={"stage": "content", "ruleSetId": v1_id},
            )
            assert dbg_v1.status_code == 200 and dbg_v1.json()["ok"] is True
            assert dbg_v1.json()["pagination"]["stopReason"] == "NEXT_CHAPTER_BOUNDARY"

            rep_v1_not_failed = await client.post(
                "/api/v1/repairs/preview-payload",
                headers=headers,
                json={
                    "projectId": pid,
                    "task": "rule_repair",
                    "triggerKind": "stage_debug",
                    "stage": "content",
                    "baseVersionId": v1_id,
                },
            )
            assert rep_v1_not_failed.status_code == 422
            assert rep_v1_not_failed.json()["error"]["code"] == "SOURCE_TEST_NOT_FAILED"

            # 3. Restore draft TOC + continuations, break nextPageUrl selector, and run AI repair -> retest passes using bound TOC!
            rev = (
                await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={
                        "stage": "toc",
                        "mode": "manual",
                        "pageUrl": f"{base_url}/book/1001/toc.html",
                        "html": pages["toc"],
                        "expectedRevision": rev,
                    },
                )
            ).json()["projectRevision"]
            rev = (
                await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={
                        "stage": "content",
                        "mode": "manual",
                        "pageUrl": f"{base_url}/book/1001/sub/ch-1-p2.html",
                        "html": pages["ch1_p2"],
                        "contentPageRole": "continuation",
                        "expectedRevision": rev,
                    },
                )
            ).json()["projectRevision"]
            broken_spec = json.loads(json.dumps(spec_raw))
            broken_spec["content"]["pagination"]["nextPageUrl"]["selector"] = "a.broken-next"
            rev = (
                await client.patch(
                    f"/api/v1/projects/{pid}",
                    headers=headers,
                    json={"expectedRevision": rev, "draftSpec": broken_spec},
                )
            ).json()["project"]["revision"]

            rep_prev = await client.post(
                "/api/v1/repairs/preview-payload",
                headers=headers,
                json={
                    "projectId": pid,
                    "task": "rule_repair",
                    "triggerKind": "stage_debug",
                    "stage": "content",
                    "targetAdapters": [{"adapterId": "legado-3", "targetVersion": "3.26101819"}],
                },
            )
            assert rep_prev.status_code == 200, rep_prev.text
            rep_tok = rep_prev.json()["previewToken"]

            rep_job = await client.post(
                "/api/v1/repairs/jobs",
                headers=headers,
                json={
                    "projectId": pid,
                    "task": "rule_repair",
                    "triggerKind": "stage_debug",
                    "stage": "content",
                    "targetAdapters": [{"adapterId": "legado-3", "targetVersion": "3.26101819"}],
                    "userConfirmedSend": True,
                    "previewToken": rep_tok,
                    "idempotencyKey": "pag-repair-job-1",
                },
            )
            assert rep_job.status_code == 202, rep_job.text
            rj_id = rep_job.json()["jobId"]
            async with client.stream("GET", f"/api/v1/jobs/{rj_id}/events", headers=headers) as stream:
                async for _ in stream.aiter_text():
                    pass
            rj_done = (await client.get(f"/api/v1/jobs/{rj_id}", headers=headers)).json()
            assert rj_done["status"] == "SUCCEEDED", rj_done
            repair_detail = (await client.get(f"/api/v1/repairs/{rj_done['result']['repairId']}", headers=headers)).json()
            assert repair_detail["status"] == "REVIEW_REQUIRED"
            assert repair_detail["retestOk"] is True
            assert repair_detail["retestReport"]["affectedStages"][0]["ok"] is True
            assert repair_detail["retestReport"]["chainRegression"]["ok"] is True
            assert (
                repair_detail["retestReport"]["chainRegression"]["stages"]["content"]["pagination"]["stopReason"]
                == "NEXT_CHAPTER_BOUNDARY"
            )


@pytest.mark.asyncio
async def test_content_pagination_legado_redirect_boundary_check_and_positive_controls(tmp_path: Path) -> None:
    spec_raw, pages = _load_paginated_fixtures()
    val = validate_source(spec_raw)
    assert val.valid and val.spec is not None
    spec = val.spec

    base_url = "https://fixture.example.test"
    toc_sample = _sample("toc", f"{base_url}/book/1001/toc.html", pages["toc"])
    p1_redirect_html = pages["ch1_p1"].replace("sub/ch-1-p2.html", "/book/1001/next-alias.html")
    p1_redirect_sample = _sample("content", f"{base_url}/book/1001/ch-1-p1.html", p1_redirect_html)
    ch2_redirect_sample = PageSample(
        pageUrl=f"{base_url}/book/1001/ch-2-p1.html",
        requestedUrl=f"{base_url}/book/1001/next-alias.html",
        stage="content",
        html=pages["ch2_p1"],
        sha256=hashlib.sha256(pages["ch2_p1"].encode("utf-8")).hexdigest(),
        byteSize=len(pages["ch2_p1"].encode("utf-8")),
    )

    legado = Legado3Adapter()
    bad_chk = legado.check(
        spec,
        "3.26101819",
        content_samples=[p1_redirect_sample, ch2_redirect_sample],
        toc_sample=toc_sample,
    )
    assert bad_chk.ok is False
    assert any(
        d.severity == "error"
        and d.code == "ADAPTER_LEGADO_REDIRECT_BOUNDARY_UNSUPPORTED"
        and d.fieldPath == "content.pagination.nextPageUrl"
        for d in bad_chk.diagnostics
    )
    with pytest.raises(AdapterExportError):
        legado.export(
            spec,
            "3.26101819",
            content_samples=[p1_redirect_sample, ch2_redirect_sample],
            toc_sample=toc_sample,
        )

    # Positive control A: ordinary intra-chapter redirect (p2-alias -> sub/ch-1-p2.html) + direct ch-2-p1.html stop
    p1_intra_html = pages["ch1_p1"].replace("sub/ch-1-p2.html", "/book/1001/p2-alias.html")
    p1_intra = _sample("content", f"{base_url}/book/1001/ch-1-p1.html", p1_intra_html)
    p2_intra = PageSample(
        pageUrl=f"{base_url}/book/1001/sub/ch-1-p2.html",
        requestedUrl=f"{base_url}/book/1001/p2-alias.html",
        stage="content",
        html=pages["ch1_p2"],
        sha256=hashlib.sha256(pages["ch1_p2"].encode("utf-8")).hexdigest(),
        byteSize=len(pages["ch1_p2"].encode("utf-8")),
    )
    ok_intra = legado.check(spec, "3.26101819", content_samples=[p1_intra, p2_intra], toc_sample=toc_sample)
    assert ok_intra.ok is True
    assert json.loads(legado.export(spec, "3.26101819", content_samples=[p1_intra, p2_intra], toc_sample=toc_sample).content)[0]["ruleContent"]["nextContentUrl"] == "@css:a.next-page@href"

    # Positive control B: direct next-chapter link without redirect
    ok_direct = legado.check(
        spec,
        "3.26101819",
        content_samples=[
            _sample("content", f"{base_url}/book/1001/ch-1-p1.html", pages["ch1_p1"]),
            _sample("content", f"{base_url}/book/1001/sub/ch-1-p2.html", pages["ch1_p2"]),
        ],
        toc_sample=toc_sample,
    )
    assert ok_direct.ok is True

    # End-to-end local engine checks, exports, and submission package preview
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "engine-redirect-data"))
    app_url = f"http://127.0.0.1:{port}"
    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=app_url) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": app_url})
            headers = {"Origin": app_url, "Authorization": f"Bearer {sess.json()['token']}"}

            # 1) Redirect-onto-boundary project -> blocked across adapter check, export, and submission preview
            bad_proj = (
                await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "Legado重定向边界项目", "baseUrl": base_url},
                )
            ).json()["project"]
            pid, wid, sid, rev = bad_proj["projectId"], bad_proj["websiteId"], bad_proj["sourceId"], bad_proj["revision"]
            rev = (
                await client.patch(
                    f"/api/v1/projects/{pid}",
                    headers=headers,
                    json={"expectedRevision": rev, "draftSpec": spec_raw},
                )
            ).json()["project"]["revision"]
            for st, u, h in (
                ("search", f"{base_url}/search?q=%E6%98%9F%E6%B5%B7", pages["search"]),
                ("detail", f"{base_url}/book/1001.html", pages["detail"]),
                ("toc", f"{base_url}/book/1001/toc.html", pages["toc"]),
                ("content", f"{base_url}/book/1001/ch-1-p1.html", p1_redirect_html),
            ):
                rev = (
                    await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={"stage": st, "mode": "manual", "pageUrl": u, "html": h, "expectedRevision": rev},
                    )
                ).json()["projectRevision"]
            rev = (
                await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={
                        "stage": "content",
                        "mode": "manual",
                        "pageUrl": f"{base_url}/book/1001/ch-2-p1.html",
                        "requestedUrl": f"{base_url}/book/1001/next-alias.html",
                        "html": pages["ch2_p1"],
                        "contentPageRole": "continuation",
                        "expectedRevision": rev,
                    },
                )
            ).json()["projectRevision"]

            bad_v1 = (
                await client.post(
                    f"/api/v1/sources/{sid}/versions",
                    headers=headers,
                    json={"expectedRevision": rev, "origin": "manual", "changeSummary": "redirect boundary"},
                )
            ).json()["versionId"]
            bad_run = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": pid, "ruleSetId": bad_v1, "keyword": "星海"},
            )
            assert bad_run.status_code == 200 and bad_run.json()["ok"] is True
            assert bad_run.json()["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
            assert bad_run.json()["stages"]["content"]["pagination"]["stopReason"] == "NEXT_CHAPTER_BOUNDARY"

            chk_resp = await client.post(
                "/api/v1/adapters/legado-3/check",
                headers=headers,
                json={"sourceId": sid, "versionId": bad_v1, "targetVersion": "3.26101819"},
            )
            assert chk_resp.status_code == 200
            assert chk_resp.json()["ok"] is False
            assert any(
                d["code"] == "ADAPTER_LEGADO_REDIRECT_BOUNDARY_UNSUPPORTED"
                and d["fieldPath"] == "content.pagination.nextPageUrl"
                for d in chk_resp.json()["diagnostics"]
            )

            exp_resp = await client.post(
                f"/api/v1/sources/{sid}/export",
                headers=headers,
                json={"versionId": bad_v1, "adapterId": "legado-3", "targetVersion": "3.26101819"},
            )
            assert exp_resp.status_code == 422
            assert exp_resp.json()["error"]["code"] == "ADAPTER_LEGADO_REDIRECT_BOUNDARY_UNSUPPORTED"
            assert exp_resp.json()["error"]["fieldPath"] == "content.pagination.nextPageUrl"

            sub_prev = await client.post(
                f"/api/v1/sources/{sid}/submission-package/preview",
                headers=headers,
                json={
                    "versionId": bad_v1,
                    "entryId": "redirect-boundary-entry",
                    "revision": 1,
                    "contributor": "tester",
                    "license": "MIT",
                    "changeSummary": "redirect boundary check",
                    "originType": "controlled-fixture",
                    "targets": [
                        {
                            "adapterId": "legado-3",
                            "targetVersion": "3.26101819",
                            "evidenceType": "controlled-fixture",
                        }
                    ],
                },
            )
            assert sub_prev.status_code == 200
            assert sub_prev.json()["eligible"] is False
            assert any(
                d["code"] == "ADAPTER_LEGADO_REDIRECT_BOUNDARY_UNSUPPORTED"
                and d["fieldPath"] == "content.pagination.nextPageUrl"
                for d in sub_prev.json()["diagnostics"]
            )

            # 2) Positive intra-chapter redirect + direct TOC boundary stop passes check, export, and submission
            ok_proj = (
                await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "Legado章内普通重定向正例", "baseUrl": base_url},
                )
            ).json()["project"]
            opid, owid, osid, orev = (
                ok_proj["projectId"],
                ok_proj["websiteId"],
                ok_proj["sourceId"],
                ok_proj["revision"],
            )
            orev = (
                await client.patch(
                    f"/api/v1/projects/{opid}",
                    headers=headers,
                    json={"expectedRevision": orev, "draftSpec": spec_raw},
                )
            ).json()["project"]["revision"]
            for st, u, h in (
                ("search", f"{base_url}/search?q=%E6%98%9F%E6%B5%B7", pages["search"]),
                ("detail", f"{base_url}/book/1001.html", pages["detail"]),
                ("toc", f"{base_url}/book/1001/toc.html", pages["toc"]),
                ("content", f"{base_url}/book/1001/ch-1-p1.html", p1_intra_html),
            ):
                orev = (
                    await client.post(
                        f"/api/v1/websites/{owid}/capture",
                        headers=headers,
                        json={"stage": st, "mode": "manual", "pageUrl": u, "html": h, "expectedRevision": orev},
                    )
                ).json()["projectRevision"]
            orev = (
                await client.post(
                    f"/api/v1/websites/{owid}/capture",
                    headers=headers,
                    json={
                        "stage": "content",
                        "mode": "manual",
                        "pageUrl": f"{base_url}/book/1001/sub/ch-1-p2.html",
                        "requestedUrl": f"{base_url}/book/1001/p2-alias.html",
                        "html": pages["ch1_p2"],
                        "contentPageRole": "continuation",
                        "expectedRevision": orev,
                    },
                )
            ).json()["projectRevision"]
            ok_v1 = (
                await client.post(
                    f"/api/v1/sources/{osid}/versions",
                    headers=headers,
                    json={"expectedRevision": orev, "origin": "manual", "changeSummary": "intra redirect ok"},
                )
            ).json()["versionId"]
            ok_run = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": opid, "ruleSetId": ok_v1, "keyword": "星海"},
            )
            assert ok_run.status_code == 200 and ok_run.json()["ok"] is True

            ok_chk = await client.post(
                "/api/v1/adapters/legado-3/check",
                headers=headers,
                json={"sourceId": osid, "versionId": ok_v1, "targetVersion": "3.26101819"},
            )
            assert ok_chk.status_code == 200 and ok_chk.json()["ok"] is True
            ok_exp = await client.post(
                f"/api/v1/sources/{osid}/export",
                headers=headers,
                json={"versionId": ok_v1, "adapterId": "legado-3", "targetVersion": "3.26101819"},
            )
            assert ok_exp.status_code == 200
            ok_sub = await client.post(
                f"/api/v1/sources/{osid}/submission-package/preview",
                headers=headers,
                json={
                    "versionId": ok_v1,
                    "entryId": "intra-redirect-ok",
                    "revision": 1,
                    "contributor": "tester",
                    "license": "MIT",
                    "changeSummary": "valid intra-chapter redirect",
                    "originType": "controlled-fixture",
                    "targets": [
                        {
                            "adapterId": "legado-3",
                            "targetVersion": "3.26101819",
                            "evidenceType": "controlled-fixture",
                        }
                    ],
                },
            )
            assert ok_sub.status_code == 200, ok_sub.text
            assert ok_sub.json()["eligible"] is True
            assert ok_sub.json()["onlinePublishSupport"] == "LOCAL_VERIFICATION_ONLY"
            assert "可本地验证，暂不支持线上发布" in (ok_sub.json()["onlinePublishNote"] or "")
            pg_ev = ok_sub.json()["manifest"]["testEvidence"]["paginationEvidence"]
            assert pg_ev["verificationScope"] == "FULL_CHAPTER_VERIFIED"
            assert pg_ev["stopReason"] == "NEXT_CHAPTER_BOUNDARY"
            assert pg_ev["pageCount"] == 2
            assert pg_ev["pages"][1]["redirected"] is True
            assert "pageUrl" not in pg_ev["pages"][0]
            assert "requestedUrl" not in pg_ev["pages"][1]


@pytest.mark.asyncio
async def test_content_pagination_formal_preview_pins_all_inputs(tmp_path: Path) -> None:
    spec_raw, pages = _load_paginated_fixtures()
    base_url = "https://fixture.example.test"
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "engine-preview-pin"))
    app_url = f"http://127.0.0.1:{port}"
    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=app_url) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": app_url})
            headers = {"Origin": app_url, "Authorization": f"Bearer {sess.json()['token']}"}

            proj = (
                await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "正式版预览固定输入", "baseUrl": base_url},
                )
            ).json()["project"]
            pid, wid, sid, rev = proj["projectId"], proj["websiteId"], proj["sourceId"], proj["revision"]
            rev = (
                await client.patch(
                    f"/api/v1/projects/{pid}",
                    headers=headers,
                    json={"expectedRevision": rev, "draftSpec": spec_raw},
                )
            ).json()["project"]["revision"]
            for st, u, h in (
                ("search", f"{base_url}/search?q=%E6%98%9F%E6%B5%B7", pages["search"]),
                ("detail", f"{base_url}/book/1001.html", pages["detail"]),
                ("toc", f"{base_url}/book/1001/toc.html", pages["toc"]),
                ("content", f"{base_url}/book/1001/ch-1-p1.html", pages["ch1_p1"]),
            ):
                rev = (
                    await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={"stage": st, "mode": "manual", "pageUrl": u, "html": h, "expectedRevision": rev},
                    )
                ).json()["projectRevision"]
            rev = (
                await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={
                        "stage": "content",
                        "mode": "manual",
                        "pageUrl": f"{base_url}/book/1001/sub/ch-1-p2.html",
                        "html": pages["ch1_p2"],
                        "contentPageRole": "continuation",
                        "expectedRevision": rev,
                    },
                )
            ).json()["projectRevision"]

            v1_id = (
                await client.post(
                    f"/api/v1/sources/{sid}/versions",
                    headers=headers,
                    json={"expectedRevision": rev, "origin": "manual", "changeSummary": "formal pin"},
                )
            ).json()["versionId"]
            v1_run = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": pid, "ruleSetId": v1_id, "keyword": "星海"},
            )
            assert v1_run.status_code == 200 and v1_run.json()["ok"] is True
            expected_body = v1_run.json()["stages"]["content"]["extracted"]["body"]

            # 1) Minimal payload with ruleSetId (omits spec, pageUrl, html) matches formal version test
            min_prev = await client.post(
                "/api/v1/rules/preview",
                headers=headers,
                json={"projectId": pid, "ruleSetId": v1_id, "stage": "content"},
            )
            assert min_prev.status_code == 200, min_prev.text
            assert min_prev.json()["ok"] is True
            assert min_prev.json()["extracted"]["body"] == expected_body
            assert min_prev.json()["pagination"]["verificationScope"] == "FULL_CHAPTER_VERIFIED"
            assert min_prev.json()["pagination"]["stopReason"] == "NEXT_CHAPTER_BOUNDARY"
            assert min_prev.json()["pagination"]["pagesMerged"] == 2

            # 2) Legacy callers with replaced spec, primary HTML, stopUrls, and continuationSamples still pin to v1!
            tampered_spec = json.loads(json.dumps(spec_raw))
            tampered_spec["content"]["body"]["selector"] = "div.wrong-body"
            tampered_spec["content"]["pagination"]["nextPageUrl"]["selector"] = "a.wrong-next"
            tampered_html = "<html><body><h1>WRONG</h1><div id='chapter-content'>TAMPERED</div></body></html>"
            tampered_cont = "<html><body><div id='chapter-content'>FAKE-CONT</div></body></html>"

            tampered_prev = await client.post(
                "/api/v1/rules/preview",
                headers=headers,
                json={
                    "projectId": pid,
                    "ruleSetId": v1_id,
                    "spec": tampered_spec,
                    "stage": "content",
                    "pageUrl": f"{base_url}/book/9999/wrong.html",
                    "html": tampered_html,
                    "stopUrls": [f"{base_url}/book/9999/never.html"],
                    "continuationSamples": [
                        {"pageUrl": f"{base_url}/book/1001/sub/ch-1-p2.html", "html": tampered_cont}
                    ],
                },
            )
            assert tampered_prev.status_code == 200, tampered_prev.text
            assert tampered_prev.json()["ok"] is True
            assert tampered_prev.json()["extracted"]["body"] == expected_body
            assert tampered_prev.json()["pagination"]["verificationScope"] == "FULL_CHAPTER_VERIFIED"
            assert tampered_prev.json()["pagination"]["stopReason"] == "NEXT_CHAPTER_BOUNDARY"
            assert tampered_prev.json()["pagination"]["pagesMerged"] == 2

            # 3) Non-content stage preview (toc) with ruleSetId also pins spec and primary TOC sample
            tampered_toc_spec = json.loads(json.dumps(spec_raw))
            tampered_toc_spec["toc"]["listSelector"] = "ul.nonexistent > li"
            toc_prev = await client.post(
                "/api/v1/rules/preview",
                headers=headers,
                json={
                    "projectId": pid,
                    "ruleSetId": v1_id,
                    "spec": tampered_toc_spec,
                    "stage": "toc",
                    "pageUrl": f"{base_url}/book/9999/wrong-toc.html",
                    "html": "<html><body><ul></ul></body></html>",
                },
            )
            assert toc_prev.status_code == 200, toc_prev.text
            assert toc_prev.json()["ok"] is True
            assert toc_prev.json()["matchCount"] == 2
            assert toc_prev.json()["extracted"][1]["chapterUrl"] == f"{base_url}/book/1001/ch-2-p1.html"


def test_content_pagination_offline_community_cli_gates(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    repo_root = FIXTURES_DIR.parent.parent
    spec_raw, pages = _load_paginated_fixtures()
    base_url = "https://fixture.example.test"

    def _make_manifest(
        *,
        entry_id: str,
        spec_obj: dict,
        toc_html: str,
        c1_html: str,
        pages_ev: list[dict],
        cont_refs: list[dict],
        stop_reason: str = "NEXT_CHAPTER_BOUNDARY",
        page_count: int = 2,
        include_pag_ev: bool = True,
    ) -> dict:
        spec_sha = canonical_spec_sha256(spec_obj)
        s_sha = hashlib.sha256(pages["search"].encode("utf-8")).hexdigest()
        d_sha = hashlib.sha256(pages["detail"].encode("utf-8")).hexdigest()
        t_sha = hashlib.sha256(toc_html.encode("utf-8")).hexdigest()
        c_sha = hashlib.sha256(c1_html.encode("utf-8")).hexdigest()
        fp = hashlib.sha256(f"{s_sha}:{d_sha}:{t_sha}:{c_sha}".encode("utf-8")).hexdigest()
        te: dict = {
            "evidenceType": "controlled-fixture",
            "verifiedAt": "2026-11-27T12:00:00Z",
            "sourceVersionNumber": 1,
            "allStagesPassed": True,
            "stages": {
                "search": {"ok": True, "matchCount": 1, "sampleSha256": s_sha, "sampleByteSize": len(pages["search"].encode("utf-8")), "inputKind": "controlled-fixture"},
                "detail": {"ok": True, "matchCount": 1, "sampleSha256": d_sha, "sampleByteSize": len(pages["detail"].encode("utf-8")), "inputKind": "controlled-fixture"},
                "toc": {"ok": True, "matchCount": 2, "sampleSha256": t_sha, "sampleByteSize": len(toc_html.encode("utf-8")), "inputKind": "controlled-fixture"},
                "content": {"ok": True, "matchCount": 1, "sampleSha256": c_sha, "sampleByteSize": len(c1_html.encode("utf-8")), "inputKind": "controlled-fixture"},
            },
            "assertionTypes": ["expectedBookTitle"],
            "samplesFingerprint": fp,
            "specSha256": spec_sha,
        }
        if include_pag_ev:
            te["paginationEvidence"] = {
                "verificationScope": "FULL_CHAPTER_VERIFIED",
                "stopReason": stop_reason,
                "pageCount": page_count,
                "contentSampleSha256": c_sha,
                "continuationPageRefs": cont_refs,
                "pages": pages_ev,
            }
        return {
            "manifestVersion": 1,
            "id": entry_id,
            "revision": 1,
            "kind": "novel",
            "name": spec_obj["name"],
            "contributor": "offline-gate-tester",
            "source": {
                "siteName": "Fixture Site",
                "baseUrl": base_url,
                "originType": "controlled-fixture",
                "sourceSpecId": spec_obj["id"],
            },
            "license": "MIT",
            "changeSummary": "Pagination community gate test",
            "specSha256": spec_sha,
            "targets": [
                {
                    "adapterId": "legado-3",
                    "targetVersion": "3.26101819",
                    "compatibilityStatus": "fixture-verified",
                    "evidenceType": "controlled-fixture",
                }
            ],
            "testEvidence": te,
        }

    def _run_cli(script_name: str, extra_args: list[str]) -> tuple[subprocess.CompletedProcess[str], dict]:
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.run(
            [sys.executable, str(repo_root / "scripts" / script_name), *extra_args],
            cwd=str(repo_root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        parsed = json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else {}
        return proc, parsed

    # Common hashes for standard p1/p2 (public paginationEvidence excludes sampled pageUrl/requestedUrl)
    c1_bytes = pages["ch1_p1"].encode("utf-8")
    c2_bytes = pages["ch1_p2"].encode("utf-8")
    c1_ev = {
        "pageIndex": 1,
        "sha256": hashlib.sha256(c1_bytes).hexdigest(),
        "byteSize": len(c1_bytes),
        "status": "merged",
        "redirected": False,
    }
    c2_ev = {
        "pageIndex": 2,
        "sha256": hashlib.sha256(c2_bytes).hexdigest(),
        "byteSize": len(c2_bytes),
        "status": "merged",
        "redirected": False,
    }
    c3_stop_ev = {
        "pageIndex": 3,
        "status": "stopped",
        "stopReason": "NEXT_CHAPTER_BOUNDARY",
        "redirected": False,
    }

    # (a) Valid paginated submission passes BOTH validate_community.py & build_community.py when given --verification-samples
    valid_dir = tmp_path / "comm-valid"
    sub_dir = valid_dir / "submissions" / "fixture-paginated-ok" / "r1"
    sub_dir.mkdir(parents=True)
    ok_spec = json.loads(json.dumps(spec_raw))
    ok_manifest = _make_manifest(
        entry_id="fixture-paginated-ok",
        spec_obj=ok_spec,
        toc_html=pages["toc"],
        c1_html=pages["ch1_p1"],
        cont_refs=[c2_ev],
        pages_ev=[c1_ev, c2_ev, c3_stop_ev],
    )
    (sub_dir / "source.json").write_text(json.dumps(ok_spec, ensure_ascii=False, indent=2), encoding="utf-8")
    (sub_dir / "manifest.json").write_text(json.dumps(ok_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    assert {p.name for p in sub_dir.iterdir()} == {"manifest.json", "source.json"}

    samples_ok_path = tmp_path / "verification-ok.json"
    samples_ok_path.write_text(
        json.dumps(
            {
                "fixture-paginated-ok/r1": {
                    "toc": {"pageUrl": f"{base_url}/book/1001/toc.html", "html": pages["toc"]},
                    "content": {"pageUrl": f"{base_url}/book/1001/ch-1-p1.html", "html": pages["ch1_p1"]},
                    "continuations": [{"pageUrl": f"{base_url}/book/1001/sub/ch-1-p2.html", "html": pages["ch1_p2"]}],
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Without --verification-samples -> rejected explicitly with PAGINATION_REPLAY_EVIDENCE_REQUIRED
    p_no_samples, d_no_samples = _run_cli(
        "validate_community.py",
        ["--community-dir", str(valid_dir), "--allow-empty-baseline", "--json"],
    )
    assert p_no_samples.returncode != 0
    assert any(d["code"] == "PAGINATION_REPLAY_EVIDENCE_REQUIRED" for d in d_no_samples["diagnostics"])

    # With --verification-samples -> validate & build --verify-determinism pass!
    p_val_ok, d_val_ok = _run_cli(
        "validate_community.py",
        [
            "--community-dir",
            str(valid_dir),
            "--allow-empty-baseline",
            "--verification-samples",
            str(samples_ok_path),
            "--json",
        ],
    )
    assert p_val_ok.returncode == 0, d_val_ok
    assert d_val_ok["ok"] is True

    out_built = tmp_path / "comm-built"
    p_bld_ok, d_bld_ok = _run_cli(
        "build_community.py",
        [
            "--community-dir",
            str(valid_dir),
            "--output-dir",
            str(out_built),
            "--allow-empty-baseline",
            "--verification-samples",
            str(samples_ok_path),
            "--verify-determinism",
            "--json",
        ],
    )
    assert p_bld_ok.returncode == 0, d_bld_ok
    assert d_bld_ok["ok"] is True
    exported_dl = json.loads(
        (out_built / "downloads" / "fixture-paginated-ok" / "r1" / "legado-3-3.26101819.json").read_text(encoding="utf-8")
    )
    assert exported_dl[0]["ruleContent"]["nextContentUrl"] == "@css:a.next-page@href"

    # (b) Missing paginationEvidence -> rejected with MISSING_PAGINATION_EVIDENCE
    miss_dir = tmp_path / "comm-missing-ev"
    miss_sub = miss_dir / "submissions" / "fixture-paginated-ok" / "r1"
    miss_sub.mkdir(parents=True)
    miss_manifest = _make_manifest(
        entry_id="fixture-paginated-ok",
        spec_obj=ok_spec,
        toc_html=pages["toc"],
        c1_html=pages["ch1_p1"],
        cont_refs=[],
        pages_ev=[c1_ev],
        include_pag_ev=False,
    )
    (miss_sub / "source.json").write_text(json.dumps(ok_spec, ensure_ascii=False, indent=2), encoding="utf-8")
    (miss_sub / "manifest.json").write_text(json.dumps(miss_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    p_miss, d_miss = _run_cli("validate_community.py", ["--community-dir", str(miss_dir), "--allow-empty-baseline", "--json"])
    assert p_miss.returncode != 0
    assert any(d["code"] == "MISSING_PAGINATION_EVIDENCE" for d in d_miss["diagnostics"])

    # (c) Single-branch selector matching 2 distinct URLs on the same page -> blocked by BOTH validate_community.py and build_community.py
    multi_dir = tmp_path / "comm-multi-match"
    multi_sub = multi_dir / "submissions" / "fixture-multi-match" / "r1"
    multi_sub.mkdir(parents=True)
    multi_spec = json.loads(json.dumps(spec_raw))
    multi_spec["id"] = "22222222-2222-4222-8222-222222222222"
    multi_spec["content"]["pagination"]["nextPageUrl"]["selector"] = "a.next-link"
    multi_p1_html = pages["ch1_p1"].replace(
        '<a class="next-page" href="sub/ch-1-p2.html">下一页（章内续页）</a>',
        '<a class="next-link" href="sub/ch-1-p2.html">下一页</a><a class="next-link" href="ch-2-p1.html">下一章</a>',
    )
    assert 'class="next-link"' in multi_p1_html
    multi_c1_bytes = multi_p1_html.encode("utf-8")
    multi_c1_ev = {
        "pageIndex": 1,
        "sha256": hashlib.sha256(multi_c1_bytes).hexdigest(),
        "byteSize": len(multi_c1_bytes),
        "status": "merged",
        "redirected": False,
    }
    multi_manifest = _make_manifest(
        entry_id="fixture-multi-match",
        spec_obj=multi_spec,
        toc_html=pages["toc"],
        c1_html=multi_p1_html,
        cont_refs=[c2_ev],
        pages_ev=[multi_c1_ev, c2_ev, c3_stop_ev],
    )
    (multi_sub / "source.json").write_text(json.dumps(multi_spec, ensure_ascii=False, indent=2), encoding="utf-8")
    (multi_sub / "manifest.json").write_text(json.dumps(multi_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    multi_samples_path = tmp_path / "verification-multi.json"
    multi_samples_path.write_text(
        json.dumps(
            {
                "fixture-multi-match/r1": {
                    "toc": {"pageUrl": f"{base_url}/book/1001/toc.html", "html": pages["toc"]},
                    "content": {"pageUrl": f"{base_url}/book/1001/ch-1-p1.html", "html": multi_p1_html},
                    "continuations": [{"pageUrl": f"{base_url}/book/1001/sub/ch-1-p2.html", "html": pages["ch1_p2"]}],
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    for cli_name in ("validate_community.py", "build_community.py"):
        args = [
            "--community-dir",
            str(multi_dir),
            "--allow-empty-baseline",
            "--verification-samples",
            str(multi_samples_path),
            "--json",
        ]
        if cli_name == "build_community.py":
            args.extend(["--output-dir", str(tmp_path / "comm-multi-built")])
        proc, rep = _run_cli(cli_name, args)
        assert proc.returncode != 0
        assert any(
            d["code"] == "ADAPTER_LEGADO_NEXT_CONTENT_MULTI_MATCH"
            and d["fieldPath"] == "content.pagination.nextPageUrl"
            for d in rep["diagnostics"]
        )

    # (d) Redirect-onto-boundary submission rejected by offline gate both with --verification-samples and from paginationEvidence
    redir_dir = tmp_path / "comm-redir-boundary"
    redir_sub = redir_dir / "submissions" / "fixture-redir-boundary" / "r1"
    redir_sub.mkdir(parents=True)
    redir_spec = json.loads(json.dumps(spec_raw))
    redir_spec["id"] = "33333333-3333-4333-8333-333333333333"
    redir_p1_html = pages["ch1_p1"].replace("sub/ch-1-p2.html", "/book/1001/next-alias.html")
    redir_c1_bytes = redir_p1_html.encode("utf-8")
    redir_ch2_bytes = pages["ch2_p1"].encode("utf-8")
    redir_manifest = _make_manifest(
        entry_id="fixture-redir-boundary",
        spec_obj=redir_spec,
        toc_html=pages["toc"],
        c1_html=redir_p1_html,
        cont_refs=[],
        page_count=1,
        pages_ev=[
            {
                "pageIndex": 1,
                "sha256": hashlib.sha256(redir_c1_bytes).hexdigest(),
                "byteSize": len(redir_c1_bytes),
                "status": "merged",
                "redirected": False,
            },
            {
                "pageIndex": 2,
                "sha256": hashlib.sha256(redir_ch2_bytes).hexdigest(),
                "byteSize": len(redir_ch2_bytes),
                "status": "stopped",
                "stopReason": "NEXT_CHAPTER_BOUNDARY",
                "redirected": True,
            },
        ],
    )
    (redir_sub / "source.json").write_text(json.dumps(redir_spec, ensure_ascii=False, indent=2), encoding="utf-8")
    (redir_sub / "manifest.json").write_text(json.dumps(redir_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    redir_samples_path = tmp_path / "verification-redir.json"
    redir_samples_path.write_text(
        json.dumps(
            {
                "fixture-redir-boundary/r1": {
                    "toc": {"pageUrl": f"{base_url}/book/1001/toc.html", "html": pages["toc"]},
                    "content": {"pageUrl": f"{base_url}/book/1001/ch-1-p1.html", "html": redir_p1_html},
                    "continuations": [
                        {
                            "pageUrl": f"{base_url}/book/1001/ch-2-p1.html",
                            "requestedUrl": f"{base_url}/book/1001/next-alias.html",
                            "html": pages["ch2_p1"],
                        }
                    ],
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    p_red_ev, d_red_ev = _run_cli(
        "validate_community.py",
        ["--community-dir", str(redir_dir), "--allow-empty-baseline", "--json"],
    )
    assert p_red_ev.returncode != 0
    assert any(d["code"] == "ADAPTER_LEGADO_REDIRECT_BOUNDARY_UNSUPPORTED" for d in d_red_ev["diagnostics"])

    p_red_sm, d_red_sm = _run_cli(
        "validate_community.py",
        [
            "--community-dir",
            str(redir_dir),
            "--allow-empty-baseline",
            "--verification-samples",
            str(redir_samples_path),
            "--json",
        ],
    )
    assert p_red_sm.returncode != 0
    assert any(
        d["code"] == "ADAPTER_LEGADO_REDIRECT_BOUNDARY_UNSUPPORTED"
        and d["fieldPath"] == "content.pagination.nextPageUrl"
        for d in d_red_sm["diagnostics"]
    )


@pytest.mark.asyncio
async def test_content_pagination_public_evidence_strips_query_urls(tmp_path: Path) -> None:
    import base64
    import io
    import os
    import subprocess
    import sys
    import zipfile

    spec_raw, pages = _load_paginated_fixtures()
    base_url = "https://fixture.example.test"
    req_query_alias = f"{base_url}/book/1001/p2-alias.html?redir_token=leak_token_888"
    final_query_p2 = f"{base_url}/book/1001/sub/ch-1-p2.html?session_probe=secret_leak_999"
    p1_query_html = pages["ch1_p1"].replace("sub/ch-1-p2.html", "/book/1001/p2-alias.html?redir_token=leak_token_888")

    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "engine-strip-url"))
    app_url = f"http://127.0.0.1:{port}"
    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=app_url) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": app_url})
            headers = {"Origin": app_url, "Authorization": f"Bearer {sess.json()['token']}"}

            proj = (
                await client.post("/api/v1/projects", headers=headers, json={"name": "去URL脱敏测试", "baseUrl": base_url})
            ).json()["project"]
            pid, wid, sid, rev = proj["projectId"], proj["websiteId"], proj["sourceId"], proj["revision"]
            rev = (
                await client.patch(
                    f"/api/v1/projects/{pid}",
                    headers=headers,
                    json={"expectedRevision": rev, "draftSpec": spec_raw},
                )
            ).json()["project"]["revision"]

            for st, u, h in (
                ("search", f"{base_url}/search?q=%E6%98%9F%E6%B5%B7", pages["search"]),
                ("detail", f"{base_url}/book/1001.html", pages["detail"]),
                ("toc", f"{base_url}/book/1001/toc.html", pages["toc"]),
                ("content", f"{base_url}/book/1001/ch-1-p1.html", p1_query_html),
            ):
                rev = (
                    await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={"stage": st, "mode": "manual", "pageUrl": u, "html": h, "expectedRevision": rev},
                    )
                ).json()["projectRevision"]

            rev = (
                await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={
                        "stage": "content",
                        "mode": "manual",
                        "pageUrl": final_query_p2,
                        "requestedUrl": req_query_alias,
                        "html": pages["ch1_p2"],
                        "contentPageRole": "continuation",
                        "expectedRevision": rev,
                    },
                )
            ).json()["projectRevision"]

            v1_id = (
                await client.post(
                    f"/api/v1/sources/{sid}/versions",
                    headers=headers,
                    json={"expectedRevision": rev, "origin": "manual", "changeSummary": "query strip"},
                )
            ).json()["versionId"]
            run_v1 = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": pid, "ruleSetId": v1_id, "keyword": "星海"},
            )
            assert run_v1.status_code == 200 and run_v1.json()["ok"] is True

            req_payload = {
                "versionId": v1_id,
                "entryId": "query-strip-entry",
                "revision": 1,
                "contributor": "tester",
                "license": "MIT",
                "changeSummary": "strip sampled urls from public paginationEvidence",
                "originType": "controlled-fixture",
                "targets": [
                    {
                        "adapterId": "legado-3",
                        "targetVersion": "3.26101819",
                        "evidenceType": "controlled-fixture",
                    }
                ],
            }
            prev = await client.post(
                f"/api/v1/sources/{sid}/submission-package/preview",
                headers=headers,
                json=req_payload,
            )
            assert prev.status_code == 200, prev.text
            prev_body = prev.json()
            assert prev_body["eligible"] is True
            assert prev_body["onlinePublishSupport"] == "LOCAL_VERIFICATION_ONLY"

            pg_ev = prev_body["manifest"]["testEvidence"]["paginationEvidence"]
            assert [p["pageIndex"] for p in pg_ev["pages"]] == [1, 2, 3]
            assert pg_ev["pages"][1]["redirected"] is True
            for p_entry in pg_ev["pages"]:
                assert "pageUrl" not in p_entry
                assert "requestedUrl" not in p_entry
            for forbidden in ("session_probe", "secret_leak_999", "redir_token", "leak_token_888"):
                assert forbidden not in json.dumps(prev_body, ensure_ascii=False)

            gen = await client.post(
                f"/api/v1/sources/{sid}/submission-package",
                headers=headers,
                json={
                    **req_payload,
                    "userConfirmedPublicFields": True,
                    "previewToken": prev_body["previewToken"],
                    "expectedPreviewDigest": prev_body["previewDigest"],
                },
            )
            assert gen.status_code == 200, gen.text
            gen_body = gen.json()
            assert gen_body["onlinePublishSupport"] == "LOCAL_VERIFICATION_ONLY"

            zip_bytes = base64.b64decode(gen_body["archiveBase64"])
            comm_dir = tmp_path / "comm-strip-build"
            with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
                for member in zf.namelist():
                    raw_text = zf.read(member).decode("utf-8")
                    for forbidden in ("session_probe", "secret_leak_999", "redir_token", "leak_token_888"):
                        assert forbidden not in raw_text, f"{forbidden} leaked in {member}"
                zf.extractall(comm_dir.parent)

            # Move extracted community/submissions -> comm_dir/submissions if zip prefixed with community/
            extracted_sub = comm_dir.parent / "community"
            ver_samples_path = tmp_path / "strip-verification.json"
            ver_samples_path.write_text(
                json.dumps(
                    {
                        "query-strip-entry/r1": {
                            "toc": {"pageUrl": f"{base_url}/book/1001/toc.html", "html": pages["toc"]},
                            "content": {"pageUrl": f"{base_url}/book/1001/ch-1-p1.html", "html": p1_query_html},
                            "continuations": [
                                {
                                    "pageUrl": final_query_p2,
                                    "requestedUrl": req_query_alias,
                                    "html": pages["ch1_p2"],
                                }
                            ],
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            repo_root = FIXTURES_DIR.parent.parent
            env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
            out_dir = tmp_path / "built-strip-catalog"
            val_proc = subprocess.run(
                [
                    sys.executable,
                    str(repo_root / "scripts" / "validate_community.py"),
                    "--community-dir",
                    str(extracted_sub),
                    "--allow-empty-baseline",
                    "--verification-samples",
                    str(ver_samples_path),
                    "--json",
                ],
                cwd=str(repo_root),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            assert val_proc.returncode == 0, val_proc.stdout + val_proc.stderr
            bld_proc = subprocess.run(
                [
                    sys.executable,
                    str(repo_root / "scripts" / "build_community.py"),
                    "--community-dir",
                    str(extracted_sub),
                    "--output-dir",
                    str(out_dir),
                    "--allow-empty-baseline",
                    "--verification-samples",
                    str(ver_samples_path),
                    "--verify-determinism",
                    "--json",
                ],
                cwd=str(repo_root),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            assert bld_proc.returncode == 0, bld_proc.stdout + bld_proc.stderr
            for artifact_file in sorted(out_dir.rglob("*")):
                if artifact_file.is_file():
                    content_txt = artifact_file.read_text(encoding="utf-8")
                    for forbidden in ("session_probe", "secret_leak_999", "redir_token", "leak_token_888"):
                        assert forbidden not in content_txt, f"{forbidden} leaked in {artifact_file}"
            idx_obj = json.loads((out_dir / "index.json").read_text(encoding="utf-8"))
            idx_pages = idx_obj["entries"][0]["testEvidence"]["paginationEvidence"]["pages"]
            assert all("pageUrl" not in p and "requestedUrl" not in p for p in idx_pages)

            # Injecting sampled pageUrl manually into manifest paginationEvidence must be rejected cleanly
            bad_man = json.loads(gen_body["manifestJson"])
            bad_src = json.loads(gen_body["sourceJson"])
            bad_man["testEvidence"]["paginationEvidence"]["pages"][0]["pageUrl"] = final_query_p2
            _m, _s, bad_diags = validate_submission_pair(
                bad_man,
                bad_src,
                manifest_path="submissions/query-strip-entry/r1/manifest.json",
                source_path="submissions/query-strip-entry/r1/source.json",
            )
            assert any(d.code == "NON_PUBLIC_FIELD_FORBIDDEN" for d in bad_diags)


@pytest.mark.asyncio
async def test_content_pagination_legado_three_chapter_stop_semantics(tmp_path: Path) -> None:
    spec_raw, pages = _load_paginated_fixtures()
    spec = validate_source(spec_raw).spec
    assert spec is not None

    base_url = "https://fixture.example.test"
    toc_3ch_html = (
        "<html><body><ul id='chapter-list'>"
        "<li><a href='/book/1001/ch-1-p1.html'>第一章</a></li>"
        "<li><a href='/book/1001/ch-2-p1.html'>第二章</a></li>"
        "<li><a href='/book/1001/ch-3-p1.html'>第三章</a></li>"
        "</ul></body></html>"
    )
    toc_3ch = _sample("toc", f"{base_url}/book/1001/toc.html", toc_3ch_html)

    p1_jump_ch3_html = pages["ch1_p1"].replace("sub/ch-1-p2.html", "/book/1001/ch-3-p1.html")
    p1_jump_ch3 = _sample("content", f"{base_url}/book/1001/ch-1-p1.html", p1_jump_ch3_html)

    # 1) Studio itself stops cleanly at Chapter 3 (preventing cross-chapter bleed)
    studio_stops = core_runner.extract_toc_stop_urls(spec, toc_3ch, current_content_url=p1_jump_ch3.pageUrl)
    studio_res = core_runner.test_stage(spec, "content", p1_jump_ch3, continuation_samples=[], stop_urls=studio_stops)
    assert studio_res.ok is True
    assert studio_res.pagination is not None
    assert studio_res.pagination.verificationScope == "FULL_CHAPTER_VERIFIED"
    assert studio_res.pagination.stopReason == "NEXT_CHAPTER_BOUNDARY"
    assert studio_res.pagination.stoppedAtUrl == f"{base_url}/book/1001/ch-3-p1.html"

    # 2) Adapter matrix on 3-chapter TOC:
    legado = Legado3Adapter()
    # (a) Direct hit on immediate Chapter 2 -> PASS
    ok_direct_ch2 = legado.check(
        spec,
        "3.26101819",
        content_samples=[
            _sample("content", f"{base_url}/book/1001/ch-1-p1.html", pages["ch1_p1"]),
            _sample("content", f"{base_url}/book/1001/sub/ch-1-p2.html", pages["ch1_p2"]),
        ],
        toc_sample=toc_3ch,
    )
    assert ok_direct_ch2.ok is True

    # (b) Ordinary intra-chapter redirect -> direct Chapter 2 -> PASS
    p1_intra = _sample("content", f"{base_url}/book/1001/ch-1-p1.html", pages["ch1_p1"].replace("sub/ch-1-p2.html", "/book/1001/p2-alias.html"))
    p2_intra = PageSample(
        pageUrl=f"{base_url}/book/1001/sub/ch-1-p2.html",
        requestedUrl=f"{base_url}/book/1001/p2-alias.html",
        stage="content",
        html=pages["ch1_p2"],
        sha256=hashlib.sha256(pages["ch1_p2"].encode("utf-8")).hexdigest(),
        byteSize=len(pages["ch1_p2"].encode("utf-8")),
    )
    assert legado.check(spec, "3.26101819", content_samples=[p1_intra, p2_intra], toc_sample=toc_3ch).ok is True

    # (c) Redirect onto Chapter 2 -> BLOCK ADAPTER_LEGADO_REDIRECT_BOUNDARY_UNSUPPORTED
    p1_redir = _sample("content", f"{base_url}/book/1001/ch-1-p1.html", pages["ch1_p1"].replace("sub/ch-1-p2.html", "/book/1001/next-alias.html"))
    ch2_redir = PageSample(
        pageUrl=f"{base_url}/book/1001/ch-2-p1.html",
        requestedUrl=f"{base_url}/book/1001/next-alias.html",
        stage="content",
        html=pages["ch2_p1"],
        sha256=hashlib.sha256(pages["ch2_p1"].encode("utf-8")).hexdigest(),
        byteSize=len(pages["ch2_p1"].encode("utf-8")),
    )
    bad_redir_chk = legado.check(spec, "3.26101819", content_samples=[p1_redir, ch2_redir], toc_sample=toc_3ch)
    assert bad_redir_chk.ok is False
    assert any(
        d.code == "ADAPTER_LEGADO_REDIRECT_BOUNDARY_UNSUPPORTED" and d.fieldPath == "content.pagination.nextPageUrl"
        for d in bad_redir_chk.diagnostics
    )

    # (d) Direct jump to Chapter 3 -> BLOCK ADAPTER_LEGADO_NON_ADJACENT_CHAPTER_BOUNDARY_UNSUPPORTED
    bad_jump_chk = legado.check(spec, "3.26101819", content_samples=[p1_jump_ch3], toc_sample=toc_3ch)
    assert bad_jump_chk.ok is False
    assert any(
        d.code == "ADAPTER_LEGADO_NON_ADJACENT_CHAPTER_BOUNDARY_UNSUPPORTED"
        and d.fieldPath == "content.pagination.nextPageUrl"
        for d in bad_jump_chk.diagnostics
    )
    with pytest.raises(AdapterExportError):
        legado.export(spec, "3.26101819", content_samples=[p1_jump_ch3], toc_sample=toc_3ch)

    # 3) Local Engine HTTP check, export, and submission preview all block Ch1 -> Ch3 jump cleanly
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "engine-3ch"))
    app_url = f"http://127.0.0.1:{port}"
    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=app_url) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": app_url})
            headers = {"Origin": app_url, "Authorization": f"Bearer {sess.json()['token']}"}
            proj = (await client.post("/api/v1/projects", headers=headers, json={"name": "三章跳章测试", "baseUrl": base_url})).json()["project"]
            pid, wid, sid, rev = proj["projectId"], proj["websiteId"], proj["sourceId"], proj["revision"]
            rev = (
                await client.patch(f"/api/v1/projects/{pid}", headers=headers, json={"expectedRevision": rev, "draftSpec": spec_raw})
            ).json()["project"]["revision"]
            for st, u, h in (
                ("search", f"{base_url}/search?q=%E6%98%9F%E6%B5%B7", pages["search"]),
                ("detail", f"{base_url}/book/1001.html", pages["detail"]),
                ("toc", f"{base_url}/book/1001/toc.html", toc_3ch_html),
                ("content", f"{base_url}/book/1001/ch-1-p1.html", p1_jump_ch3_html),
            ):
                rev = (
                    await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={"stage": st, "mode": "manual", "pageUrl": u, "html": h, "expectedRevision": rev},
                    )
                ).json()["projectRevision"]
            v1_id = (
                await client.post(
                    f"/api/v1/sources/{sid}/versions",
                    headers=headers,
                    json={"expectedRevision": rev, "origin": "manual", "changeSummary": "ch1 jumps to ch3"},
                )
            ).json()["versionId"]
            run_v1 = await client.post("/api/v1/tests/runs", headers=headers, json={"projectId": pid, "ruleSetId": v1_id, "keyword": "星海"})
            assert run_v1.status_code == 200 and run_v1.json()["ok"] is True

            chk_res = await client.post(
                "/api/v1/adapters/legado-3/check",
                headers=headers,
                json={"sourceId": sid, "versionId": v1_id, "targetVersion": "3.26101819"},
            )
            assert chk_res.status_code == 200 and chk_res.json()["ok"] is False
            assert any(
                d["code"] == "ADAPTER_LEGADO_NON_ADJACENT_CHAPTER_BOUNDARY_UNSUPPORTED"
                and d["fieldPath"] == "content.pagination.nextPageUrl"
                for d in chk_res.json()["diagnostics"]
            )
            exp_res = await client.post(
                f"/api/v1/sources/{sid}/export",
                headers=headers,
                json={"versionId": v1_id, "adapterId": "legado-3", "targetVersion": "3.26101819"},
            )
            assert exp_res.status_code == 422
            assert exp_res.json()["error"]["code"] == "ADAPTER_LEGADO_NON_ADJACENT_CHAPTER_BOUNDARY_UNSUPPORTED"
            assert exp_res.json()["error"]["fieldPath"] == "content.pagination.nextPageUrl"
            sub_res = await client.post(
                f"/api/v1/sources/{sid}/submission-package/preview",
                headers=headers,
                json={
                    "versionId": v1_id,
                    "entryId": "non-adjacent-jump",
                    "revision": 1,
                    "contributor": "tester",
                    "license": "MIT",
                    "changeSummary": "ch1 jumps ch3",
                    "originType": "controlled-fixture",
                    "targets": [{"adapterId": "legado-3", "targetVersion": "3.26101819", "evidenceType": "controlled-fixture"}],
                },
            )
            assert sub_res.status_code == 200 and sub_res.json()["eligible"] is False
            assert any(
                d["code"] == "ADAPTER_LEGADO_NON_ADJACENT_CHAPTER_BOUNDARY_UNSUPPORTED"
                and d["fieldPath"] == "content.pagination.nextPageUrl"
                for d in sub_res.json()["diagnostics"]
            )


def test_content_pagination_pr_gate_and_pages_publish_scope(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    repo_root = FIXTURES_DIR.parent.parent
    spec_raw, pages = _load_paginated_fixtures()
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}

    def _git(cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stdout}\n{proc.stderr}"
        return proc.stdout.strip()

    # Create isolated base repo with current scripts/core/adapters/community
    base_repo = tmp_path / "base-repo"
    base_repo.mkdir()
    for folder in ("core", "adapters", "scripts", "community"):
        shutil.copytree(repo_root / folder, base_repo / folder)
    _git(base_repo, "init", "-b", "main")
    _git(base_repo, "config", "user.name", "CI Gate")
    _git(base_repo, "config", "user.email", "ci-gate@example.test")
    _git(base_repo, "add", ".")
    _git(base_repo, "commit", "-m", "base")
    base_sha = _git(base_repo, "rev-parse", "HEAD")

    # 1) PR adding paginated submission WITHOUT external replay samples -> default PR gate & Pages commands REJECT!
    pr_pag = tmp_path / "pr-paginated"
    shutil.copytree(base_repo, pr_pag)
    pag_sub = pr_pag / "community" / "submissions" / "fixture-paginated-pr" / "r1"
    pag_sub.mkdir(parents=True)
    pag_spec = json.loads(json.dumps(spec_raw))
    pag_spec["id"] = "77777777-7777-4777-8777-777777777777"
    pag_sha = canonical_spec_sha256(pag_spec)
    c1_b = pages["ch1_p1"].encode("utf-8")
    c2_b = pages["ch1_p2"].encode("utf-8")
    pag_man = {
        "manifestVersion": 1,
        "id": "fixture-paginated-pr",
        "revision": 1,
        "kind": "novel",
        "name": pag_spec["name"],
        "contributor": "pr-tester",
        "source": {
            "siteName": "Fixture",
            "baseUrl": "https://fixture.example.test",
            "originType": "controlled-fixture",
            "sourceSpecId": pag_spec["id"],
        },
        "license": "MIT",
        "changeSummary": "Paginated PR test",
        "specSha256": pag_sha,
        "targets": [{"adapterId": "legado-3", "targetVersion": "3.26101819", "compatibilityStatus": "fixture-verified", "evidenceType": "controlled-fixture"}],
        "testEvidence": {
            "evidenceType": "controlled-fixture",
            "verifiedAt": "2026-11-28T00:00:00Z",
            "sourceVersionNumber": 1,
            "allStagesPassed": True,
            "stages": {
                st: {"ok": True, "matchCount": 1, "sampleSha256": hashlib.sha256(pages[k].encode("utf-8")).hexdigest(), "sampleByteSize": len(pages[k].encode("utf-8")), "inputKind": "controlled-fixture"}
                for st, k in (("search", "search"), ("detail", "detail"), ("toc", "toc"), ("content", "ch1_p1"))
            },
            "assertionTypes": ["expectedBookTitle"],
            "samplesFingerprint": hashlib.sha256(b"fp").hexdigest(),
            "specSha256": pag_sha,
            "paginationEvidence": {
                "verificationScope": "FULL_CHAPTER_VERIFIED",
                "stopReason": "NEXT_CHAPTER_BOUNDARY",
                "pageCount": 2,
                "contentSampleSha256": hashlib.sha256(c1_b).hexdigest(),
                "continuationPageRefs": [{"pageIndex": 2, "sha256": hashlib.sha256(c2_b).hexdigest(), "byteSize": len(c2_b), "status": "merged", "redirected": False}],
                "pages": [
                    {"pageIndex": 1, "sha256": hashlib.sha256(c1_b).hexdigest(), "byteSize": len(c1_b), "status": "merged", "redirected": False},
                    {"pageIndex": 2, "sha256": hashlib.sha256(c2_b).hexdigest(), "byteSize": len(c2_b), "status": "merged", "redirected": False},
                    {"pageIndex": 3, "status": "stopped", "stopReason": "NEXT_CHAPTER_BOUNDARY", "redirected": False},
                ],
            },
        },
    }
    (pag_sub / "source.json").write_text(json.dumps(pag_spec, ensure_ascii=False, indent=2), encoding="utf-8")
    (pag_sub / "manifest.json").write_text(json.dumps(pag_man, ensure_ascii=False, indent=2), encoding="utf-8")
    _git(pr_pag, "add", "community")
    _git(pr_pag, "commit", "-m", "pr: add paginated submission")
    pr_pag_sha = _git(pr_pag, "rev-parse", "HEAD")

    pag_gate = subprocess.run(
        [
            sys.executable,
            str(base_repo / "scripts" / "pr_validate_gate.py"),
            "--base-repo",
            str(base_repo),
            "--base-sha",
            base_sha,
            "--pr-repo",
            str(pr_pag),
            "--head-sha",
            pr_pag_sha,
            "--work-dir",
            str(tmp_path / "gate-pag-work"),
            "--json",
        ],
        cwd=str(base_repo),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert pag_gate.returncode != 0
    pag_gate_json = json.loads(pag_gate.stdout)
    assert pag_gate_json["ok"] is False
    assert any(d["code"] == "PAGINATION_REPLAY_EVIDENCE_REQUIRED" for d in pag_gate_json["diagnostics"])

    # 2) Single-page submission PR passes BOTH exact PR gate AND exact Pages build commands!
    pr_single = tmp_path / "pr-single"
    shutil.copytree(base_repo, pr_single)
    sp_src = json.loads((repo_root / "community" / "submissions" / "fixture-novel-same-page" / "r1" / "source.json").read_text(encoding="utf-8"))
    sp_man = json.loads((repo_root / "community" / "submissions" / "fixture-novel-same-page" / "r1" / "manifest.json").read_text(encoding="utf-8"))
    new_sp_dir = pr_single / "community" / "submissions" / "fixture-single-pr-pass" / "r1"
    new_sp_dir.mkdir(parents=True)
    sp_src["id"] = "88888888-8888-4888-8888-888888888888"
    sp_sha = canonical_spec_sha256(sp_src)
    sp_man["id"] = "fixture-single-pr-pass"
    sp_man["specSha256"] = sp_sha
    sp_man["testEvidence"]["specSha256"] = sp_sha
    sp_man["source"]["sourceSpecId"] = sp_src["id"]
    (new_sp_dir / "source.json").write_text(json.dumps(sp_src, ensure_ascii=False, indent=2), encoding="utf-8")
    (new_sp_dir / "manifest.json").write_text(json.dumps(sp_man, ensure_ascii=False, indent=2), encoding="utf-8")

    # Update candidate state using validate_community.py --write-state (standard maintainer workflow)
    val_update = subprocess.run(
        [
            sys.executable,
            str(base_repo / "scripts" / "validate_community.py"),
            "--community-dir",
            str(pr_single / "community"),
            "--baseline-state",
            str(base_repo / "community" / "state.json"),
            "--write-state",
            str(pr_single / "community" / "state.json"),
        ],
        cwd=str(base_repo),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert val_update.returncode == 0, val_update.stderr
    _git(pr_single, "add", "community")
    _git(pr_single, "commit", "-m", "pr: add single-page submission")
    pr_single_sha = _git(pr_single, "rev-parse", "HEAD")

    single_gate = subprocess.run(
        [
            sys.executable,
            str(base_repo / "scripts" / "pr_validate_gate.py"),
            "--base-repo",
            str(base_repo),
            "--base-sha",
            base_sha,
            "--pr-repo",
            str(pr_single),
            "--head-sha",
            pr_single_sha,
            "--work-dir",
            str(tmp_path / "gate-single-work"),
            "--json",
        ],
        cwd=str(base_repo),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert single_gate.returncode == 0, single_gate.stdout + single_gate.stderr
    assert json.loads(single_gate.stdout)["ok"] is True

    # Run exact pages-deploy.yml commands against accepted single-page tree
    pages_val = subprocess.run(
        [
            sys.executable,
            str(base_repo / "scripts" / "validate_community.py"),
            "--community-dir",
            str(pr_single / "community"),
            "--baseline-state",
            str(pr_single / "community" / "state.json"),
            "--candidate-state",
            str(pr_single / "community" / "state.json"),
        ],
        cwd=str(base_repo),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert pages_val.returncode == 0, pages_val.stderr
    pages_bld = subprocess.run(
        [
            sys.executable,
            str(base_repo / "scripts" / "build_community.py"),
            "--community-dir",
            str(pr_single / "community"),
            "--baseline-state",
            str(pr_single / "community" / "state.json"),
            "--candidate-state",
            str(pr_single / "community" / "state.json"),
            "--output-dir",
            str(tmp_path / "pages-built-out"),
            "--verify-determinism",
        ],
        cwd=str(base_repo),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert pages_bld.returncode == 0, pages_bld.stderr

    # 3) Check UI component explicitly exposes local-only online scope badge for paginated submissions
    vue_src = (repo_root / "apps" / "web" / "src" / "components" / "workbench" / "CommunitySubmissionPanel.vue").read_text(encoding="utf-8")
    assert "submission-online-scope-notice" in vue_src
    assert "可本地验证，暂不支持线上发布" in vue_src
