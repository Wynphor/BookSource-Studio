"""End-to-end tests for BookSource Studio V2 slim local engine."""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest

from core import runner as core_runner
from core.heuristics import suggest_full_spec
from core.runner import PageSample
from core.source_spec import validate_source
from local_engine.ai_engine import OpenAICompatibleClient, detect_content_obfuscation, evaluate_spec, run_auto_generate_loop
from local_engine.config import EngineConfig
from local_engine.dom_distiller import distill_html_for_ai
from local_engine.fetcher import (
    _infer_js_search_endpoint,
    decode_response_bytes,
    detect_spa_redirect_shell,
    extract_explore_nav_links,
    fetch_page,
    fetch_with_http,
    is_anti_bot_challenge,
)
from local_engine.legado_phone import filter_and_sort_lan_ips
from local_engine.main import create_app
from local_engine.reader_verifier import check_reader_health, verify_legado_source
from tests.helpers import WEB_DIST_DIR, find_free_port, run_controlled_novel_site, wait_for_port


@contextmanager
def _run_mock_openai(replies: list[dict[str, Any]]) -> Iterator[tuple[str, list[dict[str, Any]]]]:
    port = find_free_port()
    received: list[dict[str, Any]] = []
    idx_box = [0]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path.endswith("/models"):
                body = json.dumps({"data": [{"id": "mock-gpt"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            if self.path.endswith("/chat/completions"):
                length = int(self.headers.get("Content-Length") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append(payload)
                reply_obj = replies[min(idx_box[0], len(replies) - 1)]
                idx_box[0] += 1
                resp_body = json.dumps(
                    {"choices": [{"message": {"content": json.dumps(reply_obj, ensure_ascii=False)}}]},
                    ensure_ascii=False,
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp_body)))
                self.end_headers()
                self.wfile.write(resp_body)
                return
            self.send_response(404)
            self.end_headers()

    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        wait_for_port("127.0.0.1", port)
        yield f"http://127.0.0.1:{port}/v1", received
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5.0)


@contextmanager
def _run_mock_reader() -> Iterator[tuple[str, list[str]]]:
    port = find_free_port()
    calls: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send(self, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            calls.append(f"GET {self.path}")
            if self.path == "/reader3/getBookSources":
                self._send({"isSuccess": True, "data": [{"bookSourceName": "Demo"}]})
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            calls.append(f"POST {self.path}")
            length = int(self.headers.get("Content-Length") or "0")
            if length:
                self.rfile.read(length)
            if self.path == "/reader3/saveBookSources":
                self._send({"isSuccess": True, "data": True})
            elif self.path == "/reader3/searchBook":
                self._send(
                    {
                        "isSuccess": True,
                        "data": [{"name": "星海漫游", "author": "测试作者", "bookUrl": "https://ex.test/b/1", "origin": "https://ex.test"}],
                    }
                )
            elif self.path == "/reader3/getBookInfo":
                self._send(
                    {
                        "isSuccess": True,
                        "data": {"name": "星海漫游", "author": "测试作者", "bookUrl": "https://ex.test/b/1", "tocUrl": "https://ex.test/b/1/toc"},
                    }
                )
            elif self.path == "/reader3/getChapterList":
                self._send(
                    {
                        "isSuccess": True,
                        "data": [
                            {"title": "第一章 起航", "url": "https://ex.test/b/1/c1"},
                            {"title": "第二章 远行", "url": "https://ex.test/b/1/c2"},
                        ],
                    }
                )
            elif self.path == "/reader3/getBookContent":
                self._send({"isSuccess": True, "data": "这是 Docker Reader 实测返回的正文内容。"})
            elif self.path == "/reader3/deleteBookSources":
                self._send({"isSuccess": True, "data": True})
            else:
                self.send_response(404)
                self.end_headers()

    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        wait_for_port("127.0.0.1", port)
        yield f"http://127.0.0.1:{port}", calls
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5.0)


def test_dom_distiller_compresses_and_preserves_head_tail_and_pagination() -> None:
    chapters = "".join(f'<li data-track="x{i}" onclick="go({i})"><a href="/ch/{i}.html">第{i}章 章节{i}</a></li>' for i in range(1, 501))
    noisy_html = (
        "<!doctype html><html><head><title>测试小说目录</title>"
        "<script>" + ("var ad=1;" * 1000) + "</script>"
        "<style>" + (".x{color:red;}" * 1000) + "</style></head>"
        f'<body><ul id="chapter-list">{chapters}</ul><a class="next-page" href="/toc?p=2">下一页</a></body></html>'
    )
    assert len(noisy_html) > 50_000
    distilled = distill_html_for_ai(noisy_html, "toc", max_chars=8000)
    assert len(distilled) < 3000
    assert "<script" not in distilled
    assert "<style" not in distilled
    assert "onclick=" not in distilled
    assert "第1章" in distilled
    assert "第500章" in distilled
    assert "omitted" in distilled
    assert 'class="next-page"' in distilled

    # JSON truncation
    big_json = json.dumps({"items": [{"title": f"书{i}", "url": f"/{i}"} for i in range(100)]}, ensure_ascii=False)
    dj = distill_html_for_ai(big_json, "search", sample_format="json", max_chars=4000)
    assert "书0" in dj and "书99" in dj and "omitted" in dj


def test_decode_response_bytes_gbk_utf8_and_json() -> None:
    gbk_bytes = '<html><head><meta charset="gbk"></head><body><h1>凡人修仙传</h1></body></html>'.encode("gbk")
    txt, charset, fmt = decode_response_bytes(gbk_bytes, requested_charset="auto")
    assert charset == "gbk" and fmt == "html" and "凡人修仙传" in txt

    utf8_bytes = json.dumps({"ok": True, "title": "星海"}, ensure_ascii=False).encode("utf-8")
    txt2, charset2, fmt2 = decode_response_bytes(utf8_bytes, requested_charset="auto", content_type="application/json")
    assert charset2 == "utf-8" and fmt2 == "json" and "星海" in txt2


@pytest.mark.asyncio
async def test_ai_multi_round_self_repair_loop() -> None:
    base = "https://fixture.example.test"
    samples = {
        "search": [PageSample(stage="search", pageUrl=f"{base}/search?q=%E6%98%9F%E6%B5%B7", html='<div class="card"><a class="t" href="/book/1">星海</a></div>')],
        "detail": [PageSample(stage="detail", pageUrl=f"{base}/book/1", html='<h1 class="title">星海</h1><a class="toc" href="/book/1/toc">目录</a>')],
        "toc": [PageSample(stage="toc", pageUrl=f"{base}/book/1/toc", html='<ul id="real-toc"><li><a href="/book/1/c1">第一章</a></li></ul>')],
        "content": [PageSample(stage="content", pageUrl=f"{base}/book/1/c1", html='<h1 class="ch">第一章</h1><div id="body">足够长的第一章正文内容用于测试闭环。</div>')],
    }

    def _spec(toc_sel: str) -> dict[str, Any]:
        return {
            "schemaVersion": 1,
            "id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
            "kind": "novel",
            "name": "自修测试源",
            "baseUrl": base,
            "search": {
                "method": "GET",
                "charset": "utf-8",
                "urlTemplate": f"{base}/search?q={{keyword}}",
                "listSelector": ".card",
                "title": {"selector": "a.t", "extract": "text", "scope": "item"},
                "bookUrl": {"selector": "a.t", "extract": "attr", "attr": "href", "scope": "item"},
            },
            "detail": {
                "title": {"selector": "h1.title", "extract": "text", "scope": "document"},
                "tocUrl": {"selector": "a.toc", "extract": "attr", "attr": "href", "scope": "document"},
            },
            "toc": {
                "listSelector": toc_sel,
                "title": {"extract": "text", "scope": "self"},
                "chapterUrl": {"extract": "attr", "attr": "href", "scope": "self"},
            },
            "content": {
                "title": {"selector": "h1.ch", "extract": "text", "scope": "document"},
                "body": {"selector": "#body", "extract": "text", "scope": "document"},
            },
        }

    replies = [
        {"spec": _spec("#wrong-toc > li > a"), "summary": "初稿写错了目录选择器"},
        {"spec": _spec("#real-toc > li > a"), "summary": "根据 EMPTY_LIST_MATCH 诊断修正为 #real-toc"},
    ]
    with _run_mock_openai(replies) as (ai_url, received):
        client = OpenAICompatibleClient(base_url=ai_url, api_key="sk-test", model="mock-gpt")
        out = await run_auto_generate_loop(
            ai_client=client,
            stage_samples=samples,
            base_url=base,
            name="自修测试源",
            keyword="星海",
            use_ai=True,
            max_rounds=3,
        )
        assert out["usedAi"] is True
        assert out["eval"]["ok"] is True
        assert out["spec"]["toc"]["listSelector"] == "#real-toc > li > a"
        assert len(received) == 2
        # Verify Round 2 prompt actually carried the exact diagnostic feedback!
        assert "EMPTY_LIST_MATCH" in json.dumps(received[1]["messages"], ensure_ascii=False)


@pytest.mark.asyncio
async def test_reader_verifier_five_step_flow() -> None:
    with _run_mock_reader() as (reader_url, calls):
        health = await check_reader_health(reader_url)
        assert health["ok"] is True
        sample_legado = json.dumps([{"bookSourceName": "演示源", "bookSourceUrl": "https://ex.test"}])
        res = await verify_legado_source(reader_url, sample_legado, "星海")
        assert res["ok"] is True
        assert [s["step"] for s in res["steps"]] == ["save", "search", "detail", "toc", "content"]
        assert "POST /reader3/deleteBookSources" in calls


@pytest.mark.asyncio
async def test_slim_api_end_to_end_and_spa(tmp_path: Path) -> None:
    with run_controlled_novel_site() as (site_url, _site_port):
        app = create_app(
            EngineConfig(
                host="127.0.0.1",
                port=18888,
                data_dir=tmp_path / "v2-data",
                web_dist_dir=WEB_DIST_DIR if WEB_DIST_DIR.is_dir() else None,
            )
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18888") as client:
            h = await client.get("/api/health")
            assert h.status_code == 200 and h.json()["ok"] is True

            # Create project
            created = await client.post("/api/projects", json={"name": "本地站测试", "baseUrl": site_url, "lastKeyword": "星海"})
            assert created.status_code == 201
            pid = created.json()["id"]

            # Live HTTP fetch for all 4 stages (no Fake-IP / loopback blocking!)
            for st, path in (
                ("search", "/search"),
                ("detail", "/book/1001.html"),
                ("toc", "/book/1001/toc.html"),
                ("content", "/book/1001/ch-1.html"),
            ):
                fr = await client.post(
                    f"/api/projects/{pid}/fetch",
                    json={"stage": st, "pageUrl": f"{site_url}{path}", "mode": "http"},
                )
                assert fr.status_code == 200, fr.text

            # Heuristic generate on live-fetched loopback pages
            gen = await client.post(f"/api/projects/{pid}/generate", json={"keyword": "星海", "useAi": False})
            assert gen.status_code == 200, gen.text
            gen_spec = gen.json()["spec"]
            assert gen_spec is not None

            # Export Legado JSON directly from http:// loopback project (no https:// promotion needed)
            exp = await client.get(f"/api/projects/{pid}/export/legado")
            assert exp.status_code == 200, exp.text
            legado_json = exp.json()["content"]

            # Reverse import Legado JSON into a new project
            imp = await client.post(
                "/api/projects/import-legado",
                json={"rawJson": legado_json, "projectName": "回导项目", "createProject": True},
            )
            assert imp.status_code == 200, imp.text
            assert imp.json()["project"]["name"] == "回导项目"
            assert imp.json()["importResult"]["ok"] is True

            # Direct fetch_with_http works cleanly on loopback too
            fp = await fetch_with_http(f"{site_url}/book/1001.html")
            assert fp.status_code == 200 and fp.sample_format == "html"


def test_redirect_requested_url_continuity_and_template_inference() -> None:
    base = "https://redir.example.test"
    search_s = PageSample(
        stage="search",
        requestedUrl=f"{base}/search?key=%E7%88%B1",
        pageUrl=f"{base}/search/%E7%88%B1.html",
        html='<div class="book-card"><a class="title" href="/book/1/slug-a">爱</a></div>',
    )
    detail_s = PageSample(
        stage="detail",
        requestedUrl=f"{base}/book/1/slug-a",
        pageUrl=f"{base}/book/1/slug-b",
        html='<h1 class="title">爱</h1><a class="toc" href="/book/1/toc">目录</a>',
    )
    toc_s = PageSample(
        stage="toc",
        pageUrl=f"{base}/book/1/toc",
        html='<ul id="toc"><li><a href="/book/1/c1">第一章</a></li></ul>',
    )
    content_s = PageSample(
        stage="content",
        pageUrl=f"{base}/book/1/c1",
        html='<h1 class="ch">第一章</h1><div id="content"><p>足够长的测试正文内容。</p></div>',
    )
    out = suggest_full_spec(
        {"search": search_s, "detail": detail_s, "toc": toc_s, "content": content_s},
        base_url=base,
        name="跳转测试",
        spec_id="12345678-1234-4321-8234-1234567890ab",
    )
    cand = out["candidateSpec"]
    assert cand["search"]["urlTemplate"] == f"{base}/search?key={{keyword}}"
    cand["search"]["listSelector"] = ".book-card"
    cand["search"]["title"] = {"selector": "a.title", "extract": "text", "scope": "item"}
    cand["search"]["bookUrl"] = {"selector": "a.title", "extract": "attr", "attr": "href", "scope": "item"}
    spec = validate_source(cand).spec
    assert spec is not None
    chain = core_runner.test_chain_by_stage(
        spec,
        {"search": search_s, "detail": detail_s, "toc": toc_s, "content": content_s},
        "爱",
    )
    assert chain.ok is True, chain.diagnostics


@pytest.mark.asyncio
async def test_anti_bot_challenge_raises_without_playwright(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cf_html = "<!doctype html><html><head><title>Just a moment...</title></head><body>__cf_chl_opt</body></html>"
    assert is_anti_bot_challenge(403, cf_html) is True

    port = find_free_port()

    class CfHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            body = cf_html.encode("utf-8")
            self.send_response(403)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    async def _fail_if_called(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Playwright must not be launched on anti-bot challenge!")

    monkeypatch.setattr("local_engine.fetcher.fetch_with_browser", _fail_if_called)

    httpd = ThreadingHTTPServer(("127.0.0.1", port), CfHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        wait_for_port("127.0.0.1", port)
        with pytest.raises(RuntimeError, match="Cloudflare/CAPTCHA"):
            await fetch_page(f"http://127.0.0.1:{port}/", mode="auto", profiles_root=tmp_path / "profiles")
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5.0)


def test_lan_ip_detection_filters_fake_ip() -> None:
    ips = ["127.0.0.1", "169.254.1.1", "198.18.0.1", "198.19.255.10", "172.20.0.1", "192.168.1.50", "192.168.1.50"]
    assert filter_and_sort_lan_ips(ips) == ["192.168.1.50", "172.20.0.1"]


@pytest.mark.asyncio
async def test_legado_share_qr_and_phone_push_end_to_end(tmp_path: Path) -> None:
    received: list[tuple[str, str | None, Any]] = []
    phone_port = find_free_port()

    class MockLegadoHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send(self, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            received.append(("GET " + self.path, self.headers.get("X-Legado-Token"), None))
            if self.path == "/getBookSources":
                self._send({"isSuccess": True, "data": []})
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else None
            received.append(("POST " + self.path, self.headers.get("X-Legado-Token"), body))
            if self.path == "/saveBookSources":
                self._send({"isSuccess": True, "data": ""})
                return
            self.send_response(404)
            self.end_headers()

    spec = {
        "schemaVersion": 1,
        "id": "aaaaaaaa-bbbb-4ccc-8ddd-111111111111",
        "kind": "novel",
        "name": "手机直推测试源",
        "baseUrl": "https://phone.example.test",
        "search": {
            "method": "GET",
            "charset": "utf-8",
            "urlTemplate": "https://phone.example.test/search?q={keyword}",
            "listSelector": ".book",
            "title": {"selector": "a", "extract": "text", "scope": "item"},
            "bookUrl": {"selector": "a", "extract": "attr", "attr": "href", "scope": "item"},
        },
        "detail": {"title": {"selector": "h1", "extract": "text", "scope": "document"}},
        "toc": {
            "listSelector": "#toc a",
            "title": {"extract": "text", "scope": "self"},
            "chapterUrl": {"extract": "attr", "attr": "href", "scope": "self"},
        },
        "content": {"body": {"selector": "#content", "extract": "text", "scope": "document"}},
    }

    httpd = ThreadingHTTPServer(("127.0.0.1", phone_port), MockLegadoHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        wait_for_port("127.0.0.1", phone_port)
        app = create_app(EngineConfig(host="127.0.0.1", port=18420, data_dir=tmp_path / "phone-data"))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18420") as client:
            created = await client.post(
                "/api/projects",
                json={"name": "手机直推测试源", "baseUrl": "https://phone.example.test", "spec": spec},
            )
            assert created.status_code == 201
            pid = created.json()["id"]

            # 1. Raw legado.json endpoint
            raw_resp = await client.get(f"/api/projects/{pid}/legado.json")
            assert raw_resp.status_code == 200
            parsed = raw_resp.json()
            assert isinstance(parsed, list) and parsed[0]["bookSourceName"] == "手机直推测试源"

            # 2. Share payload (offline QR + LAN link + legado:// deep-link)
            share_resp = await client.get(f"/api/projects/{pid}/share/legado?lanIp=192.168.1.88")
            assert share_resp.status_code == 200
            share = share_resp.json()
            assert share["offlineQrReady"] is True
            assert share["offlineQrSvg"].startswith("data:image/svg+xml;base64,")
            assert share["lanUrlQrSvg"].startswith("data:image/svg+xml;base64,")
            assert share["legadoImportQrSvg"].startswith("data:image/svg+xml;base64,")
            assert share["lanJsonUrl"] == f"http://192.168.1.88:18420/api/projects/{pid}/legado.json"
            assert share["legadoImportUrl"].startswith("legado://import/bookSource?src=")

            # 3. Settings save & test-legado + push-legado with token
            save_s = await client.put(
                "/api/settings",
                json={"legado": {"webUrl": f"http://127.0.0.1:{phone_port}", "token": "demo-tok-123"}},
            )
            assert save_s.status_code == 200
            assert save_s.json()["legado"]["hasToken"] is True
            assert "token" not in save_s.json()["legado"]

            ping = await client.post("/api/settings/test-legado", json={})
            assert ping.status_code == 200 and ping.json()["ok"] is True

            push = await client.post(f"/api/projects/{pid}/push-legado", json={})
            assert push.status_code == 200 and push.json()["ok"] is True
            assert push.json()["sourceName"] == "手机直推测试源"

            post_calls = [c for c in received if c[0] == "POST /saveBookSources"]
            assert len(post_calls) == 1
            assert post_calls[0][1] == "demo-tok-123"
            assert post_calls[0][2][0]["bookSourceUrl"] == "https://phone.example.test"
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5.0)


@pytest.mark.asyncio
async def test_explore_discovery_eval_and_legado_export(tmp_path: Path) -> None:
    base = "https://exp.example.test"
    home_html = (
        '<html><body><nav>'
        '<a href="/rank/hot">热门排行</a>'
        '<a href="/sort/1.html">玄幻分类</a>'
        '<a href="/search?key=x">搜索</a>'
        '<a href="/info/99.html">某书详情</a>'
        '<a href="https://other.test/rank">外站</a>'
        '</nav></body></html>'
    )
    nav = extract_explore_nav_links(base, home_html)
    urls = [n["url"] for n in nav]
    assert f"{base}/rank/hot" in urls
    assert f"{base}/sort/1.html" in urls
    assert not any("/search" in u or "/info/" in u or "other.test" in u for u in urls)

    spec = {
        "schemaVersion": 1,
        "id": "bbbbbbbb-cccc-4ddd-8eee-222222222222",
        "kind": "novel",
        "name": "发现测试源",
        "baseUrl": base,
        "search": {
            "method": "GET",
            "charset": "utf-8",
            "urlTemplate": f"{base}/search?q={{keyword}}",
            "listSelector": ".book-card",
            "title": {"selector": "a", "extract": "text", "scope": "item"},
            "bookUrl": {"selector": "a", "extract": "attr", "attr": "href", "scope": "item"},
        },
        "detail": {
            "title": {"selector": "h1", "extract": "text", "scope": "document"},
            "tocUrl": {"selector": "a.toc", "extract": "attr", "attr": "href", "scope": "document"},
        },
        "toc": {
            "listSelector": "#toc a",
            "title": {"extract": "text", "scope": "self"},
            "chapterUrl": {"extract": "attr", "attr": "href", "scope": "self"},
        },
        "content": {"body": {"selector": "#content", "extract": "text", "scope": "document"}},
        "explore": {
            "method": "GET",
            "charset": "utf-8",
            "categories": [
                {"title": "热门排行", "url": f"{base}/rank/hot/{{page}}.html"},
                {"title": "玄幻分类", "url": f"{base}/sort/1.html"},
            ],
            "listSelector": "article.book-card",
            "title": {"selector": "h2 a", "extract": "text", "scope": "item"},
            "bookUrl": {"selector": "h2 a", "extract": "attr", "attr": "href", "scope": "item"},
            "author": {"selector": ".author", "extract": "text", "scope": "item"},
        },
    }
    samples = {
        "search": [PageSample(stage="search", pageUrl=f"{base}/search?q=%E7%88%B1", html='<div class="book-card"><a href="/info/1">爱</a></div>')],
        "detail": [PageSample(stage="detail", pageUrl=f"{base}/info/1", html='<h1>爱</h1><a class="toc" href="/toc/1">目录</a>')],
        "toc": [PageSample(stage="toc", pageUrl=f"{base}/toc/1", html='<ul id="toc"><li><a href="/ch/1">第一章</a></li></ul>')],
        "content": [PageSample(stage="content", pageUrl=f"{base}/ch/1", html='<div id="content">测试正文足够长的一段内容。</div>')],
        "explore": [
            PageSample(
                stage="explore",
                pageUrl=f"{base}/rank/hot/1.html",
                html='<article class="book-card"><h2><a href="/info/2">发现好书</a></h2><span class="author">作者A</span></article>',
            )
        ],
    }
    ev = evaluate_spec(spec, samples, "爱")
    assert ev["ok"] is True
    assert ev["exploreResult"]["ok"] is True
    assert ev["exploreResult"]["matchCount"] == 1
    assert ev["stageSummaries"]["explore"]["preview"]["sample"][0]["title"] == "发现好书"

    app = create_app(EngineConfig(host="127.0.0.1", port=18420, data_dir=tmp_path / "exp-data"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18420") as client:
        created = await client.post("/api/projects", json={"name": "发现测试源", "baseUrl": base, "spec": spec})
        assert created.status_code == 201
        pid = created.json()["id"]
        exp = await client.get(f"/api/projects/{pid}/export/legado")
        assert exp.status_code == 200
        leg_obj = json.loads(exp.json()["content"])[0]
        assert leg_obj["enabledExplore"] is True
        assert "{{page}}" in leg_obj["exploreUrl"]
        assert "热门排行::" in leg_obj["exploreUrl"]
        assert leg_obj["ruleExplore"]["bookList"] == "@css:article.book-card"


def test_infer_js_search_endpoint_detects_non_form_search() -> None:
    html = (
        '<div class="secarch">'
        '<div class="wrap_input">'
        '<input class="input" maxlength="70" name="searchkey" placeholder="书名/作者" type="text" value=""/>'
        '</div>'
        '<input class="button sbutton" onclick="searchdo()" type="submit" value="搜索"/>'
        '</div>'
    )
    js = (
        "function searchdo(){\n"
        "  var keyword = $('.wrap_input .input').val();\n"
        "  if(keyword == '') { return false; }\n"
        "  location.href='search.php?searchkey='+keyword\n"
        "}"
    )
    res = _infer_js_search_endpoint("https://m.example.test/", html, [js])
    assert res == ("GET", "https://m.example.test/search.php", "searchkey", [])


def test_evaluate_spec_anti_false_green_obfuscation_and_missing_entry() -> None:
    base = "https://qual.example.test"
    spec = {
        "schemaVersion": 1,
        "id": "cccccccc-dddd-4eee-8fff-333333333333",
        "kind": "novel",
        "name": "质量检测源",
        "baseUrl": base,
        "search": {
            "method": "GET",
            "charset": "utf-8",
            "urlTemplate": f"{base}/search?q={{keyword}}",
            "listSelector": ".book-card",
            "title": {"selector": "a", "extract": "text", "scope": "item"},
            "bookUrl": {"selector": "a", "extract": "attr", "attr": "href", "scope": "item"},
        },
        "detail": {
            "title": {"selector": "h1", "extract": "text", "scope": "document"},
            "tocUrl": {"selector": "a.toc", "extract": "attr", "attr": "href", "scope": "document"},
        },
        "toc": {
            "listSelector": "#toc a",
            "title": {"extract": "text", "scope": "self"},
            "chapterUrl": {"extract": "attr", "attr": "href", "scope": "self"},
        },
        "content": {"body": {"selector": "#content", "extract": "text", "scope": "document"}},
    }
    garbled = "𥤴𡷕𪖞𥇡𥇡𦐿𥧖𦧱𨅕𠾰" * 6
    assert detect_content_obfuscation(garbled) is not None
    assert detect_content_obfuscation("这是一段完全正常可读的中文小说正文内容，不包含任何生僻混淆字符。" * 3) is None

    # Test A: obfuscated body fails evaluation despite valid selectors
    samples_obf = {
        "search": [PageSample(stage="search", pageUrl=f"{base}/search?q=%E7%88%B1", html='<div class="book-card"><a href="/book/1">爱</a></div>')],
        "detail": [PageSample(stage="detail", pageUrl=f"{base}/book/1", html='<h1>爱</h1><a class="toc" href="/toc/1">目录</a>')],
        "toc": [PageSample(stage="toc", pageUrl=f"{base}/toc/1", html='<ul id="toc"><li><a href="/ch/1">第一章</a></li></ul>')],
        "content": [PageSample(stage="content", pageUrl=f"{base}/ch/1", html=f'<div id="content">{garbled}</div>')],
    }
    ev_obf = evaluate_spec(spec, samples_obf, "爱")
    assert ev_obf["ok"] is False
    assert "CONTENT_FONT_OBFUSCATION_SUSPECTED" in [w["code"] for w in ev_obf["qualityWarnings"]]

    # Test B: 3-stage book_url mode without real search sample or explore triggers warning
    samples_3stage = {
        "detail": [PageSample(stage="detail", pageUrl=f"{base}/book/1", html='<h1>爱</h1><a class="toc" href="/toc/1">目录</a>')],
        "toc": [PageSample(stage="toc", pageUrl=f"{base}/toc/1", html='<ul id="toc"><li><a href="/ch/1">第一章</a></li></ul>')],
        "content": [PageSample(stage="content", pageUrl=f"{base}/ch/1", html='<div id="content">这是一段完全正常可读的中文小说正文内容，不包含任何生僻混淆字符。</div>')],
    }
    ev_3s = evaluate_spec(spec, samples_3stage, "")
    assert "UNVERIFIED_SEARCH_NO_EXPLORE" in [w["code"] for w in ev_3s["qualityWarnings"]]
    assert "CONTENT_FONT_OBFUSCATION_SUSPECTED" not in [w["code"] for w in ev_3s["qualityWarnings"]]


def test_db_load_stage_samples_preserves_crlf_digest(tmp_path: Path) -> None:
    from local_engine.db import StudioDB

    db = StudioDB(tmp_path / "db" / "studio.db", tmp_path / "snapshots")
    proj = db.create_project(name="CRLF测试", base_url="https://crlf.example.test")
    raw_html = "<!doctype html>\r\n<html><body>\r\n<div id=\"content\">第一行\r\n第二行</div>\r\n</body></html>\r\n"
    saved = db.save_snapshot(
        proj["id"],
        stage="content",
        page_url="https://crlf.example.test/ch/1.html",
        html=raw_html,
    )
    loaded = db.load_stage_samples(proj["id"])
    assert "content" in loaded and len(loaded["content"]) == 1
    samp = loaded["content"][0]
    assert samp.sha256 == saved["sha256"]
    assert "\r\n" in samp.html


def test_anti_bot_challenge_detects_waf_202_probe_and_explore_skips_read_mybook() -> None:
    waf_202 = '<!DOCTYPE html><html>\n<head><script>var buid="fff"</script><script src="/C2WF946J0/probe.js?v=1"></script></head>\n<body></body>\n</html>'
    assert is_anti_bot_challenge(202, waf_202) is True
    assert is_anti_bot_challenge(200, "<html><body><p>Normal page</p></body></html>") is False

    base = "https://nav.example.test"
    home_html = (
        '<nav>'
        '<a href="/list/1/1.html">玄幻修真</a>'
        '<a href="/read/258/258225/0.html">最新章节</a>'
        '<a href="/mybook.html">会员书架</a>'
        '</nav>'
    )
    nav = extract_explore_nav_links(base, home_html)
    urls = [n["url"] for n in nav]
    assert f"{base}/list/1/1.html" in urls
    assert not any("/read/" in u or "/mybook" in u for u in urls)


def test_detect_spa_redirect_shell_catches_cross_origin_hash_and_crypto_obfuscation() -> None:
    # 1. Cross-origin redirect to Hash SPA
    res1 = detect_spa_redirect_shell(
        "https://www.bqgicq.cc/s?q=test",
        "https://www.bqg825.cc/#/search?q=test",
        "<html><body><div id='app'></div></body></html>",
    )
    assert res1 is not None and res1["code"] == "CROSS_ORIGIN_HASH_SPA"

    # 2. Same-origin empty Hash SPA shell
    res2 = detect_spa_redirect_shell(
        "https://spa.example.test/#/book/1",
        "https://spa.example.test/#/book/1",
        "<html><head><script src='/js/read.js'></script></head><body><div id='app'></div></body></html>",
    )
    assert res2 is not None and res2["code"] == "HASH_SPA_SHELL"

    # 3. Rotating mirror redirect JS
    mirror_js = 'setCookie("getsite", u, 900); location.href = "https://www." + getCookie("getsite") + "/#/search/?q=" + q;'
    res3 = detect_spa_redirect_shell(
        "https://www.bqgicq.cc/",
        "https://www.bqgicq.cc/",
        "<html><body>" + ("<p>导航</p>" * 40) + "</body></html>",
        [mirror_js],
    )
    assert res3 is not None and res3["code"] == "SPA_REDIRECT_SHELL"

    # 4. Obfuscated CryptoJS AES/MD5
    crypto_js = "var _0x1111=1,_0x2222=2,_0x3333=3,_0x4444=4,_0x5555=5,_0x6666=6; CryptoJS.MD5(x); CryptoJS.AES.decrypt(y,k);"
    res4 = detect_spa_redirect_shell(
        "https://enc.example.test/",
        "https://enc.example.test/",
        "<html><body>" + ("<p>壳</p>" * 120) + "</body></html>",
        [crypto_js],
    )
    assert res4 is not None and res4["code"] == "OBFUSCATED_JS_CRYPTO_SHELL"

    # 5. Clean static SSR site returns None
    assert (
        detect_spa_redirect_shell(
            "https://clean.example.test/",
            "https://clean.example.test/",
            "<html><body><h1>小说网</h1>" + ("<p>正经内容段落。</p>" * 30) + "</body></html>",
        )
        is None
    )


@pytest.mark.asyncio
async def test_preflight_api_batch_classifies_sites(tmp_path: Path) -> None:
    port = find_free_port()
    garbled = "𥤴𡷕𪖞𥇡𥇡𦐿𥧖𦧱𨅕𠾰" * 8
    clean_prose = "这是一段完全正常可读的中文小说正文内容，适合手机端 Legado 直接阅读。" * 4

    class MockSitesHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_html(self, status: int, body: str) -> None:
            raw = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/good/":
                self._send_html(
                    200,
                    "<html><head><title>好书网</title></head><body>"
                    '<form action="/good/search"><input name="q" placeholder="搜索书名"></form>'
                    '<nav><a href="/good/list/1">玄幻分类</a><a href="/good/rank">热门排行</a></nav>'
                    '<a href="/good/book/1">测试小说</a></body></html>',
                )
            elif self.path == "/good/book/1":
                self._send_html(200, '<html><body><ul class="list"><li><a href="/good/chapter/1">第一章</a></li></ul></body></html>')
            elif self.path == "/good/chapter/1":
                self._send_html(200, f'<html><body><div id="content">{clean_prose}</div></body></html>')
            elif self.path == "/cf/":
                self._send_html(403, "<html><head><title>Just a moment...</title></head><body>__cf_chl</body></html>")
            elif self.path == "/waf202/":
                self._send_html(202, '<!DOCTYPE html><html><head><script src="/C2/probe.js"></script></head><body></body></html>')
            elif self.path == "/obf/":
                self._send_html(
                    200,
                    "<html><head><title>混淆站</title></head><body>"
                    '<form action="/obf/search"><input name="q" placeholder="搜索"></form>'
                    '<a href="/obf/book/1">混淆书</a></body></html>',
                )
            elif self.path == "/obf/book/1":
                self._send_html(200, '<html><body><ul class="list"><li><a href="/obf/chapter/1">第一章</a></li></ul></body></html>')
            elif self.path == "/obf/chapter/1":
                self._send_html(200, f'<html><body><div id="reader-content">{garbled}</div></body></html>')
            elif self.path == "/spa/":
                self._send_html(
                    200,
                    "<html><head><title>SPA壳</title><script src='/js/read.js'></script></head><body><div id='app'></div></body></html>",
                )
            else:
                self._send_html(404, "not found")

    httpd = ThreadingHTTPServer(("127.0.0.1", port), MockSitesHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        wait_for_port("127.0.0.1", port)
        app = create_app(EngineConfig(host="127.0.0.1", port=18889, data_dir=tmp_path / "pf-data"))
        base = f"http://127.0.0.1:{port}"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18889") as client:
            resp = await client.post(
                "/api/preflight",
                json={
                    "urls": [f"{base}/good/", f"{base}/cf/", f"{base}/waf202/", f"{base}/obf/", f"{base}/spa/"],
                    "deepSample": True,
                },
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["total"] == 5
            assert data["recommended"] == 1
            assert data["reject"] == 4
            by_url = {r["url"]: r for r in data["results"]}
            assert by_url[f"{base}/good/"]["verdict"] == "recommended"
            assert by_url[f"{base}/good/"]["searchMode"] == "form"
            assert by_url[f"{base}/good/"]["exploreCount"] == 2
            assert by_url[f"{base}/cf/"]["issues"][0]["code"] == "ANTI_BOT_CHALLENGE"
            assert by_url[f"{base}/waf202/"]["issues"][0]["code"] == "ANTI_BOT_CHALLENGE"
            assert by_url[f"{base}/obf/"]["issues"][0]["code"] == "CONTENT_FONT_OBFUSCATION_SUSPECTED"
            assert by_url[f"{base}/spa/"]["issues"][0]["code"] == "HASH_SPA_SHELL"
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5.0)




