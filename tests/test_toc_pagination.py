"""Automated regression suite for multi-page TOC merge, dedup, page-2 chain verification, persistence, retention, and workbench UI."""

from __future__ import annotations

import json
import shutil
import sqlite3
import ssl
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from playwright.async_api import async_playwright
from sqlalchemy import select, update

from adapters.legado3 import Legado3Adapter
from core import inspector as core_inspector
from core import runner as core_runner
from core.runner import ChainAssertions, PageSample
from core.source_spec import validate_source
from helpers import (
    FIXTURES_DIR,
    WEB_DIST_DIR,
    create_self_signed_cert,
    find_free_port,
    run_uvicorn_server,
    wait_for_port,
)
from local_engine.config import EngineConfig
from local_engine.db.models import PageSnapshot
from local_engine.main import create_app


def _sample(stage: str, page_url: str, html: str) -> PageSample:
    return PageSample(
        stage=stage,
        pageUrl=page_url,
        html=html,
        inputKind="fixture",
    )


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
            "nextPageUrl": {
                "selector": "a.toc-next",
                "extract": "attr",
                "attr": "href",
                "scope": "document",
            },
        },
        "content": {
            "title": {"selector": "h1.ch-title", "extract": "text", "scope": "document"},
            "body": {"selector": "article.ch-body", "extract": "text", "scope": "document"},
        },
    }


def _fixture_pages() -> dict[str, str]:
    search_html = """<!doctype html><html><body>
      <div class="search-item">
        <a class="title" href="/novel/jzy/">鲛珠引</a>
        <span class="author">沧海客</span>
      </div>
    </body></html>"""

    detail_html = """<!doctype html><html><body>
      <h1 class="book-title">鲛珠引</h1>
      <p class="book-author">沧海客</p>
      <a class="go-toc" href="/novel/jzy/chapters">查看完整目录</a>
    </body></html>"""

    toc_p1_html = """<!doctype html><html><body>
      <ul class="chapters">
        <li><a href="/novel/jzy/chapter/1">第一章 初遇</a></li>
        <li><a href="/novel/jzy/chapter/2">第二章 潮生</a></li>
      </ul>
      <div class="pager"><a class="toc-next" href="/novel/jzy/chapters?page=2#chapter-list">下一页</a></div>
    </body></html>"""

    # Note: chapter/2 intentionally overlaps page 1 to verify deduplication & first-seen order!
    toc_p2_html = """<!doctype html><html><body>
      <ul class="chapters">
        <li><a href="/novel/jzy/chapter/2">第二章 潮生（重复）</a></li>
        <li><a href="/novel/jzy/chapter/3">第三章 鲛珠现</a></li>
        <li><a href="/novel/jzy/chapter/4">第四章 归途</a></li>
      </ul>
    </body></html>"""

    ch1_html = """<!doctype html><html><body>
      <h1 class="ch-title">第一章 初遇</h1>
      <article class="ch-body"><p>这是第一章正文内容。</p></article>
    </body></html>"""

    ch3_html = """<!doctype html><html><body>
      <h1 class="ch-title">第三章 鲛珠现</h1>
      <article class="ch-body"><p>第二页章节正文：PAGE2-MARKER-XYZ，海水映出微光。</p></article>
    </body></html>"""

    return {
        "search": search_html,
        "detail": detail_html,
        "toc_p1": toc_p1_html,
        "toc_p2": toc_p2_html,
        "ch1": ch1_html,
        "ch3": ch3_html,
    }


@contextmanager
def _run_controlled_multipage_toc_https_site(cert_dir: Path) -> Iterator[tuple[str, int, Path]]:
    pages = _fixture_pages()
    bound_port = find_free_port()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A003
            return

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if parsed.path == "/search":
                body = pages["search"]
            elif parsed.path == "/novel/jzy/":
                body = pages["detail"]
            elif parsed.path == "/novel/jzy/chapters":
                body = pages["toc_p2"] if qs.get("page") == ["2"] else pages["toc_p1"]
            elif parsed.path == "/novel/jzy/chapter/1":
                body = pages["ch1"]
            elif parsed.path == "/novel/jzy/chapter/3":
                body = pages["ch3"]
            else:
                self.send_response(404)
                self.end_headers()
                return
            payload = body.encode("utf-8")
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


def test_toc_pagination_core_merge_dedup_and_page2_chain() -> None:
    base_url = "https://fixture.example.test"
    val = validate_source(_toc_spec_dict(base_url))
    assert val.valid and val.spec is not None
    spec = val.spec
    pages = _fixture_pages()

    search_sample = _sample("search", f"{base_url}/search?q=%E9%B2%9B%E7%8F%A0%E5%BC%95", pages["search"])
    detail_sample = _sample("detail", f"{base_url}/novel/jzy/", pages["detail"])
    toc_p1 = _sample("toc", f"{base_url}/novel/jzy/chapters", pages["toc_p1"])
    toc_p2 = _sample("toc", f"{base_url}/novel/jzy/chapters?page=2#chapter-list", pages["toc_p2"])
    ch1 = _sample("content", f"{base_url}/novel/jzy/chapter/1", pages["ch1"])
    ch3 = _sample("content", f"{base_url}/novel/jzy/chapter/3", pages["ch3"])

    # 1. Stage-level merge + fragment normalization + chapter URL dedup (2 + 3 = 5 raw, 1 dup removed, 4 unique)
    stage_res = core_runner.test_stage(spec, "toc", toc_p1, continuation_samples=[toc_p2])
    assert stage_res.ok is True
    assert stage_res.tocPagination is not None
    tp = stage_res.tocPagination
    assert tp.configured is True
    assert tp.pagesMerged == 2
    assert tp.totalRawChapters == 5
    assert tp.totalUniqueChapters == 4
    assert tp.duplicateChaptersRemoved == 1
    assert tp.fullTocVerified is True
    assert tp.verificationScope == "MULTI_PAGE_VERIFIED"
    assert tp.stopReason == "NO_NEXT_LINK"
    assert [item["title"] for item in stage_res.extracted] == [
        "第一章 初遇",
        "第二章 潮生",
        "第三章 鲛珠现",
        "第四章 归途",
    ]

    # 2. Inspector preview exposes tocPagination
    preview = core_inspector.preview_stage_with_hits(spec, "toc", toc_p1, continuation_samples=[toc_p2])
    assert preview.tocPagination is not None
    assert preview.tocPagination.pagesMerged == 2
    assert preview.tocPagination.duplicateChaptersRemoved == 1

    # 3. Chain tests (by_stage, book_chain_by_stage, test_chain) open page-2 chapter/3 cleanly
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
    chain_tp = res_stage.stages["toc"].tocPagination
    assert chain_tp is not None
    assert chain_tp.verifiedChapterUrl == f"{base_url}/novel/jzy/chapter/3"
    assert chain_tp.verifiedChapterPageIndex == 2
    assert chain_tp.verifiedChapterIndex == 2
    assert "TOC_NEXT_PAGE_NOT_REPLAYED" not in [d.code for d in res_stage.diagnostics]

    res_book = core_runner.test_book_chain_by_stage(
        spec,
        {"detail": detail_sample, "toc": toc_p1, "content": ch3},
        f"{base_url}/novel/jzy/",
        toc_continuation_samples=[toc_p2],
        assertions=assertions,
    )
    assert res_book.ok is True
    assert res_book.tocVerificationScope == "MULTI_PAGE_VERIFIED"

    res_url = core_runner.test_chain(
        spec,
        {
            search_sample.pageUrl: search_sample,
            detail_sample.pageUrl: detail_sample,
            toc_p1.pageUrl: toc_p1,
            toc_p2.pageUrl: toc_p2,
            ch3.pageUrl: ch3,
        },
        "鲛珠引",
        assertions=assertions,
    )
    assert res_url.ok is True
    assert res_url.tocVerificationScope == "MULTI_PAGE_VERIFIED"

    # 4. Stop URLs include chapters from merged page 2 (so ch3 stops at ch4)
    stop_urls = core_runner.extract_toc_stop_urls(
        spec,
        toc_p1,
        current_content_url=ch3.pageUrl,
        toc_continuation_samples=[toc_p2],
    )
    assert f"{base_url}/novel/jzy/chapter/4" in stop_urls

    # 5. Single-page TOC strictly requires chapter 1 (ch3 rejected against 1-page TOC)
    single_raw = _toc_spec_dict(base_url)
    del single_raw["toc"]["nextPageUrl"]
    single_spec = validate_source(single_raw).spec
    assert single_spec is not None
    single_p1_only = _sample(
        "toc",
        f"{base_url}/novel/jzy/chapters",
        pages["toc_p1"].replace('<div class="pager"><a class="toc-next" href="/novel/jzy/chapters?page=2#chapter-list">下一页</a></div>', ""),
    )
    single_ok = core_runner.test_chain_by_stage(
        single_spec,
        {"search": search_sample, "detail": detail_sample, "toc": single_p1_only, "content": ch1},
        "鲛珠引",
    )
    assert single_ok.ok is True
    assert single_ok.tocVerificationScope is None

    single_bad = core_runner.test_chain_by_stage(
        single_spec,
        {"search": search_sample, "detail": detail_sample, "toc": single_p1_only, "content": ch3},
        "鲛珠引",
    )
    assert single_bad.ok is False
    assert any(d.code == "BROKEN_CHAIN_LINK" for d in single_bad.diagnostics)

    # 6. Legado3Adapter check & export succeed with bound TOC pages
    adapter = Legado3Adapter()
    chk = adapter.check(spec, toc_sample=toc_p1, toc_continuation_samples=[toc_p2])
    assert chk.ok is True
    assert "TOC_NEXT_PAGE_NOT_REPLAYED" not in [d.code for d in chk.diagnostics]
    exp = adapter.export(spec, toc_sample=toc_p1, toc_continuation_samples=[toc_p2])
    exported = json.loads(exp.content)
    assert isinstance(exported, list) and "a.toc-next" in exported[0]["ruleToc"]["nextTocUrl"]


def test_toc_pagination_negative_controls() -> None:
    base_url = "https://fixture.example.test"
    spec = validate_source(_toc_spec_dict(base_url)).spec
    assert spec is not None
    pages = _fixture_pages()

    search_sample = _sample("search", f"{base_url}/search?q=%E9%B2%9B%E7%8F%A0%E5%BC%95", pages["search"])
    detail_sample = _sample("detail", f"{base_url}/novel/jzy/", pages["detail"])
    toc_p1 = _sample("toc", f"{base_url}/novel/jzy/chapters", pages["toc_p1"])
    ch3 = _sample("content", f"{base_url}/novel/jzy/chapter/3", pages["ch3"])

    # 1. Missing continuation page when opening page-2 chapter -> BROKEN_CHAIN_LINK + MULTI_PAGE_PENDING
    missing_cont = core_runner.test_chain_by_stage(
        spec,
        {"search": search_sample, "detail": detail_sample, "toc": toc_p1, "content": ch3},
        "鲛珠引",
        assertions=ChainAssertions(expectedMinTocPages=2),
    )
    assert missing_cont.ok is False
    assert missing_cont.tocVerificationScope == "MULTI_PAGE_PENDING"
    assert any(d.code == "BROKEN_CHAIN_LINK" for d in missing_cont.diagnostics)

    # 2. Cycle detected (page 2 points back to page 1)
    toc_p2_cycle = _sample(
        "toc",
        f"{base_url}/novel/jzy/chapters?page=2",
        pages["toc_p2"].replace("</ul>", '</ul><a class="toc-next" href="/novel/jzy/chapters">回第一页</a>'),
    )
    cycle_res = core_runner.test_stage(spec, "toc", toc_p1, continuation_samples=[toc_p2_cycle])
    assert cycle_res.ok is False
    assert cycle_res.tocPagination is not None
    assert cycle_res.tocPagination.stopReason == "CYCLE_DETECTED"
    assert any(d.code == "TOC_PAGINATION_CYCLE_DETECTED" for d in cycle_res.diagnostics)

    # 3. Duplicate page (page 2 contains identical chapters and zero new links)
    toc_p2_dup = _sample(
        "toc",
        f"{base_url}/novel/jzy/chapters?page=2",
        """<!doctype html><html><body><ul class="chapters">
          <li><a href="/novel/jzy/chapter/1">第一章 初遇</a></li>
          <li><a href="/novel/jzy/chapter/2">第二章 潮生</a></li>
        </ul></body></html>""",
    )
    dup_res = core_runner.test_stage(spec, "toc", toc_p1, continuation_samples=[toc_p2_dup])
    assert dup_res.ok is False
    assert dup_res.tocPagination is not None
    assert dup_res.tocPagination.stopReason == "DUPLICATE_PAGE"
    assert any(d.code == "TOC_PAGINATION_DUPLICATE_PAGE" for d in dup_res.diagnostics)

    # 4. Invalid next-page link pointing to a chapter URL
    toc_p1_bad_next = _sample(
        "toc",
        f"{base_url}/novel/jzy/chapters",
        pages["toc_p1"].replace("/novel/jzy/chapters?page=2#chapter-list", "/novel/jzy/chapter/1"),
    )
    bad_next_res = core_runner.test_stage(spec, "toc", toc_p1_bad_next)
    assert bad_next_res.ok is False
    assert bad_next_res.tocPagination is not None
    assert bad_next_res.tocPagination.stopReason == "INVALID_NEXT_URL"
    assert any(d.code == "INVALID_TOC_NEXT_PAGE_LINK" for d in bad_next_res.diagnostics)


@pytest.mark.asyncio
async def test_toc_pagination_engine_auto_capture_versions_retention_and_migration(tmp_path: Path) -> None:
    pages = _fixture_pages()
    cert_dir = tmp_path / "certs"
    with _run_controlled_multipage_toc_https_site(cert_dir) as (site_url, site_port, cert_path):
        live_spec = _toc_spec_dict(site_url)
        data_dir = tmp_path / "engine-data"
        port = find_free_port()
        cfg = EngineConfig(
            host="127.0.0.1",
            port=port,
            data_dir=data_dir,
            runtime_mode="controlled_test",
            allowed_fetch_hosts=[f"127.0.0.1:{site_port}"],
            controlled_test_ca_file=cert_path,
            max_fetch_bytes=128 * 1024,
            default_fetch_timeout_seconds=1.0,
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
                    json={"name": "多页目录自动采集项目", "baseUrl": site_url, "initialSpec": live_spec},
                )
                assert created.status_code == 201, created.text
                detail = created.json()
                proj_id = detail["project"]["projectId"]
                web_id = detail["project"]["websiteId"]
                src_id = detail["project"]["sourceId"]
                rev = detail["project"]["revision"]

                # Bind search, detail, toc (page 1), content (page-2 chapter/3)
                for st, url, key in (
                    ("search", f"{site_url}/search?q=%E9%B2%9B%E7%8F%A0%E5%BC%95", "search"),
                    ("detail", f"{site_url}/novel/jzy/", "detail"),
                    ("toc", f"{site_url}/novel/jzy/chapters", "toc_p1"),
                    ("content", f"{site_url}/novel/jzy/chapter/3", "ch3"),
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

                # Auto-capture TOC continuation page (?page=2#chapter-list)
                auto_toc = await client.post(
                    f"/api/v1/websites/{web_id}/capture/toc-pages",
                    headers=headers,
                    json={"mode": "http", "expectedRevision": rev, "maxPages": 10},
                )
                assert auto_toc.status_code == 200, auto_toc.text
                auto_body = auto_toc.json()
                rev = auto_body["projectRevision"]
                assert len(auto_body["capturedSnapshots"]) == 1
                toc_p2_snapshot_id = auto_body["capturedSnapshots"][0]["snapshotId"]
                assert auto_body["tocPagination"]["pagesMerged"] == 2
                assert auto_body["tocPagination"]["totalUniqueChapters"] == 4
                assert auto_body["tocPagination"]["duplicateChaptersRemoved"] == 1
                assert auto_body["tocPagination"]["verificationScope"] == "MULTI_PAGE_VERIFIED"

                # 4-stage chain test verifies chapter/3 on page 2
                run_draft = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={
                        "projectId": proj_id,
                        "keyword": "鲛珠引",
                        "assertions": {
                            "expectedBookTitle": "鲛珠引",
                            "expectedFirstChapterTitle": "第一章 初遇",
                            "expectedContentSnippet": "PAGE2-MARKER-XYZ",
                            "expectedMinTocPages": 2,
                        },
                    },
                )
                assert run_draft.status_code == 200, run_draft.text
                run_body = run_draft.json()
                assert run_body["ok"] is True
                assert run_body["tocVerificationScope"] == "MULTI_PAGE_VERIFIED"
                assert [item["snapshotId"] for item in run_body["tocPageRefs"]] == [toc_p2_snapshot_id]
                assert run_body["stages"]["toc"]["tocPagination"]["verifiedChapterPageIndex"] == 2
                assert run_body["stages"]["toc"]["tocPagination"]["verifiedChapterUrl"] == f"{site_url}/novel/jzy/chapter/3"

                # TestRunTocPagination persisted in SQLite
                from local_engine.db.models import TestRunTocPagination as _TestRunTocPagination

                with app.state.session_factory() as db:
                    rows = db.scalars(
                        select(_TestRunTocPagination).where(_TestRunTocPagination.test_run_id == run_body["runId"])
                    ).all()
                    assert len(rows) == 1
                    assert rows[0].toc_verification_scope == "MULTI_PAGE_VERIFIED"
                    assert [item["snapshotId"] for item in json.loads(rows[0].toc_page_refs_json)] == [toc_p2_snapshot_id]

                # Save formal version v1 -> stores immutable tocPageRefs
                save_v1 = await client.post(
                    f"/api/v1/sources/{src_id}/versions",
                    headers=headers,
                    json={"expectedRevision": rev, "origin": "manual", "changeSummary": "绑定目录续页"},
                )
                assert save_v1.status_code == 201, save_v1.text
                v1_id = save_v1.json()["versionId"]
                assert [item["snapshotId"] for item in save_v1.json()["tocPageRefs"]] == [toc_p2_snapshot_id]
                rev = (await client.get(f"/api/v1/projects/{proj_id}", headers=headers)).json()["project"]["revision"]

                # Snapshot retention protects old TOC continuation snapshot referenced by version/run
                with app.state.session_factory() as db:
                    db.execute(
                        update(PageSnapshot)
                        .where(PageSnapshot.id == toc_p2_snapshot_id)
                        .values(captured_at=datetime.now(timezone.utc) - timedelta(days=90))
                    )
                    db.commit()
                ret_set = await client.put(
                    f"/api/v1/projects/{proj_id}/snapshot-retention",
                    headers=headers,
                    json={"retentionDays": 7},
                )
                assert ret_set.status_code == 200
                cleanup_preview = await client.post(f"/api/v1/projects/{proj_id}/snapshot-cleanup/preview", headers=headers)
                assert cleanup_preview.status_code == 200
                candidate_ids = [item["snapshotId"] for item in cleanup_preview.json().get("candidates", [])]
                assert toc_p2_snapshot_id not in candidate_ids

                # Clear draft TOC continuation pages -> draft fails, v1 replay still passes
                cleared = await client.request(
                    "DELETE",
                    f"/api/v1/projects/{proj_id}/toc-pages",
                    headers=headers,
                    json={"expectedRevision": rev},
                )
                assert cleared.status_code == 200
                rev = cleared.json()["project"]["revision"]
                assert cleared.json()["tocContinuationSnapshots"] == []

                draft_after_clear = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": proj_id, "keyword": "鲛珠引"},
                )
                assert draft_after_clear.status_code == 200
                assert draft_after_clear.json()["ok"] is False
                assert draft_after_clear.json()["tocVerificationScope"] == "MULTI_PAGE_PENDING"

                replay_v1 = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": proj_id, "ruleSetId": v1_id, "keyword": "鲛珠引"},
                )
                assert replay_v1.status_code == 200
                assert replay_v1.json()["ok"] is True
                assert replay_v1.json()["tocVerificationScope"] == "MULTI_PAGE_VERIFIED"

                # Rollback restores draft tocContinuationSnapshots
                rb = await client.post(
                    f"/api/v1/sources/{src_id}/versions/{v1_id}/rollback",
                    headers=headers,
                    json={"expectedRevision": rev, "expectedCurrentVersionId": v1_id, "reason": "恢复目录续页"},
                )
                assert rb.status_code == 200, rb.text
                assert len(rb.json()["project"]["tocContinuationSnapshots"]) == 1

                # Immutability trigger rejects UPDATE on rule_set_toc_pages
                with sqlite3.connect(data_dir / "db" / "studio.db") as conn:
                    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
                        conn.execute(
                            "UPDATE rule_set_toc_pages SET page_index = 9 WHERE rule_set_id = ?",
                            (v1_id,),
                        )

    # Verify legacy_v0001_sample.db auto-upgrades cleanly through 0015_toc_pagination
    legacy_dir = tmp_path / "legacy-v0001-to-0015"
    (legacy_dir / "db").mkdir(parents=True, exist_ok=True)
    shutil.copy2(FIXTURES_DIR / "db" / "legacy_v0001_sample.db", legacy_dir / "db" / "studio.db")
    port_leg = find_free_port()
    app_leg = create_app(EngineConfig(host="127.0.0.1", port=port_leg, data_dir=legacy_dir))
    with run_uvicorn_server(app_leg, host="127.0.0.1", port=port_leg):
        with sqlite3.connect(legacy_dir / "db" / "studio.db") as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            assert {"source_draft_toc_pages", "rule_set_toc_pages", "test_run_toc_pagination"}.issubset(tables)
            triggers = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()}
            assert "trg_rule_set_toc_pages_immutable" in triggers


@pytest.mark.asyncio
async def test_toc_pagination_workbench_e2e_browser(tmp_path: Path) -> None:
    assert (WEB_DIST_DIR / "index.html").is_file(), "Run Vue build before TOC pagination Playwright E2E."
    pages = _fixture_pages()
    cert_dir = tmp_path / "certs"
    with _run_controlled_multipage_toc_https_site(cert_dir) as (site_url, site_port, cert_path):
        live_spec = _toc_spec_dict(site_url)
        data_dir = tmp_path / "e2e-toc-data"
        port = find_free_port()
        app = create_app(
            EngineConfig(
                host="127.0.0.1",
                port=port,
                data_dir=data_dir,
                web_dist_dir=WEB_DIST_DIR,
                runtime_mode="controlled_test",
                allowed_fetch_hosts=[f"127.0.0.1:{site_port}"],
                controlled_test_ca_file=cert_path,
            )
        )
        base_url = f"http://127.0.0.1:{port}"

        with run_uvicorn_server(app, host="127.0.0.1", port=port):
            async with httpx.AsyncClient(base_url=base_url) as client:
                sess = await client.post("/api/v1/system/local-session", headers={"Origin": base_url})
                headers = {"Origin": base_url, "Authorization": f"Bearer {sess.json()['token']}"}
                proj_res = await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "多页目录E2E项目", "baseUrl": site_url, "initialSpec": live_spec},
                )
                assert proj_res.status_code == 201
                detail = proj_res.json()
                web_id = detail["project"]["websiteId"]
                rev = detail["project"]["revision"]

                for st, url, key in (
                    ("search", f"{site_url}/search?q=%E9%B2%9B%E7%8F%A0%E5%BC%95", "search"),
                    ("detail", f"{site_url}/novel/jzy/", "detail"),
                    ("toc", f"{site_url}/novel/jzy/chapters", "toc_p1"),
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

                    # 1. Auto-capture TOC continuation page via workbench button
                    await page.click('[data-testid="sample-tab-toc"]')
                    await page.click('[data-testid="auto-capture-toc-pages-btn"]')
                    await page.wait_for_selector('[data-testid="toc-continuation-list"]')
                    toc_cont_txt = await page.text_content('[data-testid="toc-continuation-list"]')
                    assert toc_cont_txt is not None and "第 2 页" in toc_cont_txt

                    # 2. Capture page-2 chapter (chapter/3) as content sample
                    await page.click('[data-testid="sample-tab-content"]')
                    await page.fill('[data-testid="sample-url-input-content"]', f"{site_url}/novel/jzy/chapter/3")
                    await page.fill('[data-testid="sample-html-textarea"]', pages["ch3"])
                    await page.click('[data-testid="capture-sample-btn"]')
                    await page.wait_for_function(
                        "() => (document.querySelector('[data-testid=\"bound-snapshot-card-content\"]')?.textContent || '').includes('/chapter/3')"
                    )

                    # 3. Run 4-stage chain test requiring at least 2 TOC pages
                    await page.get_by_test_id("chain-keyword-input").fill("鲛珠引")
                    await page.click('details summary:has-text("更多联测断言")')
                    await page.wait_for_selector('[data-testid="chain-min-toc-pages-input"]', state="visible")
                    await page.fill('[data-testid="chain-min-toc-pages-input"]', "2")
                    await page.click('[data-testid="run-chain-test-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"latest-test-run-ok\"]')?.textContent?.trim() === '四段通过'"
                    )

                    toc_scope = await page.text_content('[data-testid="latest-test-run-toc-scope"]')
                    assert toc_scope is not None and "多页目录已合并验证（共 2 页" in toc_scope and "已验证第 2 页章节" in toc_scope

                    details_open = await page.get_attribute('[data-testid="chain-report-details"]', "open")
                    if details_open is None:
                        await page.click('[data-testid="chain-report-details"] summary')
                    await page.wait_for_selector('[data-testid="toc-pagination-summary"]', state="visible")

                    toc_summary = await page.text_content('[data-testid="toc-pagination-summary"]')
                    assert toc_summary is not None and "已合并 2 页" in toc_summary and "去重 1" in toc_summary
                    toc_verified_ch = await page.text_content('[data-testid="toc-verified-chapter"]')
                    assert toc_verified_ch is not None and "第 2 页" in toc_verified_ch

                    # 4. Save formal version v1 -> shows TOC continuation count
                    await page.click('[data-testid="save-version-btn"]')
                    await page.wait_for_selector('[data-testid="version-item-v1"]')
                finally:
                    await browser.close()
