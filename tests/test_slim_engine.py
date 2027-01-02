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


def test_numeric_biquge_book_links_and_empty_timeout_error_formatting() -> None:
    from local_engine.fetcher import _pick_book_link_from_homepage
    from local_engine.preflight import _format_exc, _pick_toc_or_chapter_links

    assert (
        _pick_book_link_from_homepage(
            "https://www.xbiquge.info/",
            '<a href="/list1/">玄幻</a><a href="/55/55775/">测试书</a>',
        )
        == "https://www.xbiquge.info/55/55775/"
    )
    assert (
        _pick_book_link_from_homepage(
            "https://www.biqu.example/",
            '<a href="/12_12345/">数字书</a>',
        )
        == "https://www.biqu.example/12_12345/"
    )
    assert _pick_toc_or_chapter_links(
        "https://www.xbiquge.info/55/55775/",
        '<a href="/55/55775/123456.html">第一章</a>',
    )[0] == "https://www.xbiquge.info/55/55775/123456.html"
    assert _pick_toc_or_chapter_links(
        "https://www.biqu.example/12_12345/",
        '<a href="/12_12345/999.html">第一章</a>',
    )[0] == "https://www.biqu.example/12_12345/999.html"
    assert _format_exc(httpx.ReadTimeout("")) == "ReadTimeout"
    assert _format_exc(RuntimeError("boom")) == "RuntimeError: boom"


def test_infer_search_form_includes_select_default_option() -> None:
    from local_engine.fetcher import _infer_search_form

    html = (
        '<form action="/s.php" method="post">'
        '<select name="type">'
        '<option value="author">作者</option>'
        '<option selected value="articlename">书名</option>'
        '</select>'
        '<input type="hidden" name="page" value="1">'
        '<input type="text" name="s" placeholder="请输入书名">'
        '<button type="submit">搜索</button>'
        '</form>'
    )
    info = _infer_search_form("https://www.biqu.example/", html)
    assert info is not None
    method, action, kw_param, static_fields = info
    assert method == "POST"
    assert action == "https://www.biqu.example/s.php"
    assert kw_param == "s"
    assert {"name": "page", "value": "1"} in static_fields
    assert {"name": "type", "value": "articlename"} in static_fields


def test_heuristic_explore_cover_origins_and_watermarks_zero_ai() -> None:
    from core.heuristics import auto_detect_content_replace_regex, suggest_full_spec

    base = "https://novel.example.test"
    prose = "这是一段足够长的正常中文小说正文内容，用于验证自动水印清理后仍保留完整章节文本。" * 4
    body_with_wm = f"天才一秒记住本站地址，最快更新无广告！\n{prose}\n(本章完)"
    wm_rules = auto_detect_content_replace_regex(body_with_wm)
    assert len(wm_rules) >= 2

    samples = {
        "search": PageSample(
            stage="search",
            pageUrl=f"{base}/search?s=%E6%B5%8B%E8%AF%95",
            html=(
                '<ul class="search">'
                '<li class="fen"><span>书名</span><span>作者</span></li>'
                '<li><span class="name"><a href="/book/1/">测试之书</a></span><span class="zuo"><a href="/author/a">甲</a></span></li>'
                '</ul>'
            ),
        ),
        "detail": PageSample(
            stage="detail",
            pageUrl=f"{base}/book/1/",
            html=(
                '<h1 class="book-title">测试之书</h1>'
                '<div id="intro">一本好书简介。</div>'
                '<div id="fmimg"><img src="/static/loading.gif" data-original="https://img.cdn.test/1.jpg"></div>'
                '<meta property="og:image" content="https://novel.example.testhttps://img.cdn.test/bad.jpg">'
            ),
        ),
        "toc": PageSample(
            stage="toc",
            pageUrl=f"{base}/book/1/",
            html=(
                '<dl class="chapter-list"><dt>最新章节</dt><dd><a href="/book/1/9.html">第9章</a></dd></dl>'
                '<dl class="chapter-list"><dt>正文</dt>'
                '<dd><a href="/book/1/1.html">第1章</a></dd>'
                '<dd><a href="/book/1/2.html">第2章</a></dd>'
                '<dd><a href="/book/1/3.html">第3章</a></dd>'
                '</dl>'
            ),
        ),
        "content": PageSample(
            stage="content",
            pageUrl=f"{base}/book/1/1.html",
            html=f'<h1>第1章</h1><div id="booktxt">{body_with_wm}</div>',
        ),
    }
    explore_sample = PageSample(
        stage="explore",
        pageUrl=f"{base}/c/1?page=1",
        html=(
            '<div class="item"><h3><a href="/book/1/">测试之书</a></h3><img data-original="https://img.cdn.test/1.jpg" src="/loading.gif"></div>'
            '<div class="item"><h3><a href="/book/2/">另一本书</a></h3><img data-original="https://img.cdn.test/2.jpg" src="/loading.gif"></div>'
            '<a href="/c/1?page=2">下一页</a>'
        ),
    )
    nav_links = [
        {"title": "玄幻", "url": f"{base}/c/1?page=1"},
        {"title": "都市", "url": f"{base}/c/2?page=1"},
    ]
    out = suggest_full_spec(
        samples,
        base_url=base,
        name="综合启发式测试",
        spec_id="aaaaaaaa-bbbb-4ccc-8ddd-111111111111",
        explore_sample=explore_sample,
        explore_nav_links=nav_links,
    )
    assert out["schemaValid"] is True
    spec = out["candidateSpec"]
    assert "https://img.cdn.test" in (spec.get("allowedCoverOrigins") or [])
    assert spec["detail"]["coverUrl"]["attr"] == "data-original"
    assert spec.get("content", {}).get("replaceRegex")
    assert spec.get("explore") is not None
    assert len(spec["explore"]["categories"]) == 2
    assert "{page}" in spec["explore"]["categories"][0]["url"]


def test_sanitize_ai_spec_candidate_fixes_weak_llm_mistakes() -> None:
    from local_engine.ai_engine import sanitize_ai_spec_candidate

    dirty = {
        "schemaVersion": 1,
        "id": "aaaaaaaa-bbbb-4ccc-8ddd-222222222222",
        "kind": "novel",
        "name": "弱模型修正",
        "baseUrl": "https://weak.example.test",
        "extraTopKey": "drop_me",
        "search": {
            "method": "GET",
            "charset": "utf-8",
            "urlTemplate": "https://weak.example.test/search?q={keyword}",
            "listSelector": ".card",
            "title": {"selector": "a", "extract": "html", "attr": "title", "scope": "item", "unknownKey": 123},
            "bookUrl": {"selector": "a", "extract": "attr", "attr": "href", "scope": "item"},
            "coverUrl": {"selector": "img", "extract": "attr", "attr": "src", "scope": "item"},
            "latestChapter": {"selector": ".latest", "extract": "text", "scope": "item"},
            "description": {"selector": ".desc", "extract": "text", "scope": "item"},
        },
        "detail": {
            "title": {
                "selector": "h1",
                "extract": "text",
                "scope": "document",
                "regex": {"pattern": "《|》", "replacement": ""},
            }
        },
        "toc": {
            "listSelector": "#toc a",
            "title": {"selector": "a", "extract": "text", "scope": "self", "regex": "第.+章"},
            "chapterUrl": {"selector": "a", "extract": "attr", "attr": "href", "scope": "self"},
        },
        "content": {
            "body": {"selector": "#content", "extract": "text", "scope": "document"},
        },
    }
    clean = sanitize_ai_spec_candidate(dirty)
    assert "extraTopKey" not in clean
    assert "coverUrl" not in clean["search"]
    assert "latestChapter" not in clean["search"]
    assert "description" not in clean["search"]
    assert clean["search"]["title"]["extract"] == "text"
    assert "attr" not in clean["search"]["title"]
    assert "unknownKey" not in clean["search"]["title"]
    assert "regex" not in clean["detail"]["title"]
    assert clean["detail"]["title"]["replaceRules"] == [{"pattern": "《|》", "replacement": ""}]
    assert "selector" not in clean["toc"]["title"]
    assert clean["toc"]["title"]["regex"] == {"pattern": "第.+章", "group": 0}
    assert "selector" not in clean["toc"]["chapterUrl"]


@pytest.mark.asyncio
async def test_auto_generate_skips_ai_when_heuristic_passes_and_supports_patch_repair() -> None:
    from local_engine.ai_engine import OpenAICompatibleClient, run_auto_generate_loop

    base = "https://patch.example.test"
    prose = "这是一段足够长的正常中文小说正文内容，适合手机端 Legado 直接阅读测试。" * 4
    good_samples = {
        "search": [
            PageSample(
                stage="search",
                pageUrl=f"{base}/search?q=%E7%88%B1",
                html='<div class="book-card"><a class="book-link" href="/book/1">爱之歌</a></div>',
            )
        ],
        "detail": [PageSample(stage="detail", pageUrl=f"{base}/book/1", html='<h1>爱之歌</h1><a class="toc-entry" href="/toc/1">目录</a>')],
        "toc": [PageSample(stage="toc", pageUrl=f"{base}/toc/1", html='<ul id="chapter-list"><li><a href="/ch/1">第一章</a></li></ul>')],
        "content": [PageSample(stage="content", pageUrl=f"{base}/ch/1", html=f'<div id="chapter-content">{prose}</div>')],
    }

    class BoomAI(OpenAICompatibleClient):
        async def chat_json(self, messages: list[dict[str, str]], *, temperature: float = 0.1) -> dict[str, Any]:
            raise AssertionError("AI should have been skipped when heuristics passed cleanly!")

    skipped = await run_auto_generate_loop(
        ai_client=BoomAI(base_url="http://127.0.0.1:9999/v1", api_key="k", model="m"),
        stage_samples=good_samples,
        base_url=base,
        name="跳过AI测试",
        keyword="爱",
        use_ai=True,
        skip_ai_if_heuristic_ok=True,
    )
    assert skipped["usedAi"] is False
    assert skipped["skippedAiReason"] == "heuristic_ok"
    assert skipped["eval"]["ok"] is True

    # Now test patch-mode repair when content container has a custom selector heuristics miss
    custom_samples = dict(good_samples)
    custom_samples["content"] = [
        PageSample(
            stage="content",
            pageUrl=f"{base}/ch/1",
            html=f'<div id="weird-novel-box-99">{prose}</div>',
        )
    ]
    calls: list[list[dict[str, str]]] = []

    class PatchAI(OpenAICompatibleClient):
        async def chat_json(self, messages: list[dict[str, str]], *, temperature: float = 0.1) -> dict[str, Any]:
            calls.append(messages)
            return {
                "patch": {
                    "content": {
                        "body": {"selector": "#weird-novel-box-99", "extract": "text", "scope": "document"}
                    }
                },
                "summary": "仅修复 content.body",
            }

    repaired = await run_auto_generate_loop(
        ai_client=PatchAI(base_url="http://127.0.0.1:9999/v1", api_key="k", model="m"),
        stage_samples=custom_samples,
        base_url=base,
        name="补丁修复测试",
        keyword="爱",
        use_ai=True,
        skip_ai_if_heuristic_ok=True,
    )
    assert repaired["usedAi"] is True
    assert repaired["eval"]["ok"] is True
    assert repaired["spec"]["content"]["body"]["selector"] == "#weird-novel-box-99"
    assert repaired["spec"]["search"]["listSelector"] == ".book-card"
    assert len(calls) == 1


def test_detail_toc_url_never_hardcodes_book_specific_href_and_eval_flags_it() -> None:
    from core.heuristics import suggest_full_spec

    base = "https://tocclean.example.test"
    # Case A: book-specific href with Chinese text "打开目录" -> must use reusable CSS or XPath, NOT a[href='/newbook/244552/']
    samples = {
        "detail": PageSample(
            stage="detail",
            pageUrl=f"{base}/book/244552/",
            html=(
                '<h1>测试小说</h1>'
                '<div class="btns"><a href="/newbook/244552/">打开目录</a></div>'
            ),
        ),
    }
    out = suggest_full_spec(
        samples,
        base_url=base,
        name="通用目录链接测试",
        spec_id="bbbbbbbb-cccc-4ddd-8eee-111111111111",
    )
    assert out["schemaValid"] is True
    toc_rule = out["candidateSpec"]["detail"]["tocUrl"]
    assert "244552" not in (toc_rule.get("selector") or "")

    # Case B: XPath text fallback when URL has no standard suffix
    samples_xp = {
        "detail": PageSample(
            stage="detail",
            pageUrl=f"{base}/item/98765/",
            html='<h1>另一本书</h1><div><a href="/view/98765/mulu">全部章节目录</a></div>',
        ),
    }
    out_xp = suggest_full_spec(
        samples_xp,
        base_url=base,
        name="XPath目录回退测试",
        spec_id="bbbbbbbb-cccc-4ddd-8eee-222222222222",
    )
    assert out_xp["schemaValid"] is True
    xp_toc = out_xp["candidateSpec"]["detail"]["tocUrl"]
    assert xp_toc["ruleType"] == "xpath"
    assert "98765" not in xp_toc["selector"]
    assert "全部章节目录" in xp_toc["selector"]

    # Case C: evaluate_spec rejects hardcoded exact-href detail.tocUrl as anti-false-green error
    bad_spec = {
        "schemaVersion": 1,
        "id": "bbbbbbbb-cccc-4ddd-8eee-333333333333",
        "kind": "novel",
        "name": "硬编码目录测试",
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
            "tocUrl": {"selector": "a[href='/newbook/244552/']", "extract": "attr", "attr": "href", "scope": "document"},
        },
        "toc": {
            "listSelector": "#toc a",
            "title": {"extract": "text", "scope": "self"},
            "chapterUrl": {"extract": "attr", "attr": "href", "scope": "self"},
        },
        "content": {"body": {"selector": "#content", "extract": "text", "scope": "document"}},
    }
    prose = "这是一段足够长的正常中文小说正文内容，适合手机端 Legado 直接阅读测试。" * 4
    ev = evaluate_spec(
        bad_spec,
        {
            "search": [PageSample(stage="search", pageUrl=f"{base}/search?q=%E7%88%B1", html='<div class="book-card"><a href="/book/244552/">爱</a></div>')],
            "detail": [PageSample(stage="detail", pageUrl=f"{base}/book/244552/", html='<h1>爱</h1><a href="/newbook/244552/">打开目录</a>')],
            "toc": [PageSample(stage="toc", pageUrl=f"{base}/newbook/244552/", html='<ul id="toc"><li><a href="/ch/1">第一章</a></li></ul>')],
            "content": [PageSample(stage="content", pageUrl=f"{base}/ch/1", html=f'<div id="content">{prose}</div>')],
        },
        "爱",
    )
    assert ev["ok"] is False
    assert "HARDCODED_BOOK_SPECIFIC_SELECTOR" in [w["code"] for w in ev["qualityWarnings"]]


@pytest.mark.asyncio
async def test_post_search_metadata_persisted_and_reused_zero_ai(tmp_path: Path) -> None:
    import hashlib
    from urllib.parse import urlencode

    from local_engine.ai_engine import run_auto_generate_loop
    from local_engine.db import StudioDB

    db = StudioDB(tmp_path / "db" / "studio.db", tmp_path / "snapshots")
    base = "https://post.example.test"
    proj = db.create_project(name="POST测试", base_url=base, last_keyword="神帝")
    meta = {
        "method": "POST",
        "urlTemplate": f"{base}/s.php",
        "charset": "utf-8",
        "formFields": [
            {"name": "type", "value": "articlename"},
            {"name": "s", "value": "{keyword}"},
        ],
    }
    body_bytes = urlencode([("type", "articlename"), ("s", "神帝")]).encode("ascii")
    body_sha = hashlib.sha256(body_bytes).hexdigest()
    prose = "这是一段足够长的正常中文小说正文内容，适合手机端 Legado 直接阅读测试。" * 4
    db.save_snapshot(
        proj["id"],
        stage="search",
        page_url=f"{base}/s.php",
        html=(
            '<ul class="search">'
            '<li class="fen"><span>书名</span><span>作者</span></li>'
            '<li><span class="name"><a href="/book/10/">神帝归来</a></span><span class="zuo"><a href="/a/1">作者</a></span></li>'
            '</ul>'
        ),
        request_method="POST",
        request_body_sha256=body_sha,
        request_meta=meta,
    )
    db.save_snapshot(proj["id"], stage="detail", page_url=f"{base}/book/10/", html='<h1>神帝归来</h1><div id="intro">简介</div>')
    db.save_snapshot(proj["id"], stage="toc", page_url=f"{base}/book/10/", html='<ul class="info"><li><a href="/ch/1">第1章</a></li></ul>')
    db.save_snapshot(proj["id"], stage="content", page_url=f"{base}/ch/1", html=f'<div id="txt">{prose}</div>')

    loaded_meta = db.load_search_request_meta(proj["id"])
    assert loaded_meta == meta
    samples = db.load_stage_samples(proj["id"])
    out = await run_auto_generate_loop(
        ai_client=None,
        stage_samples=samples,
        base_url=base,
        name="POST测试",
        keyword="神帝",
        use_ai=False,
        search_request_meta=loaded_meta,
    )
    assert out["eval"]["ok"] is True
    assert out["spec"]["search"]["method"] == "POST"
    assert out["spec"]["search"]["urlTemplate"] == f"{base}/s.php"
    assert out["spec"]["search"]["formFields"] == meta["formFields"]


def test_explore_discovers_sibling_categories_and_avoids_card_link_title_blob() -> None:
    from core.heuristics import suggest_explore_stage

    base = "https://exp.example.test"
    html = (
        '<nav>'
        '<a href="/c/1?page=1">玄幻</a>'
        '<a href="/c/2?page=1">都市</a>'
        '<a href="/c/3?page=1">仙侠</a>'
        '<a href="/c/1?page=2">下一页</a>'
        '<a href="/b/100">某书详情</a>'
        '</nav>'
        '<section class="card">'
        '<a href="/b/100"><h3>大爱仙尊</h3><p>这是一段很长很长很长很长很长很长很长很长很长很长的小说简介文本，不应该并入书名里。</p><img src="/static/nocover.jpg"></a>'
        '</section>'
        '<section class="card">'
        '<a href="/b/101"><h3>苟在武道世界成圣</h3><p>另一段非常非常长的小说简介内容，绝对不能混入标题提取结果。</p><img src="/static/nocover.jpg"></a>'
        '</section>'
    )
    exp_sample = PageSample(stage="explore", pageUrl=f"{base}/c/1?page=1", html=html)
    exp_rule, _origins = suggest_explore_stage(exp_sample, base_url=base, nav_links=None)
    assert exp_rule is not None
    assert len(exp_rule["categories"]) == 3
    assert all("{page}" in c["url"] for c in exp_rule["categories"])
    assert exp_rule["title"]["selector"] in ("a h3", "h3")


def test_zero_based_chapter_pagination_and_extra_watermarks() -> None:
    from core.heuristics import auto_detect_content_replace_regex
    from local_engine.fetcher import _find_next_page_link, _find_same_chapter_next_url

    p0_html = '<a href="/read/26/26188/6237607_1.html" id="link-next" rel="next">下一章</a>'
    p1_html = '<a href="/read/26/26188/6237607_2.html" id="link-next">下一章</a>'
    assert (
        _find_same_chapter_next_url(p0_html, "https://www.baishuwu.org/read/26/26188/6237607.html", page_index=1)
        == "https://www.baishuwu.org/read/26/26188/6237607_1.html"
    )
    assert (
        _find_same_chapter_next_url(p1_html, "https://www.baishuwu.org/read/26/26188/6237607_1.html", page_index=2)
        == "https://www.baishuwu.org/read/26/26188/6237607_2.html"
    )
    assert (
        _find_next_page_link(p1_html, "https://www.baishuwu.org/read/26/26188/6237607_1.html", keywords=("下一页", "下一章"))
        == "https://www.baishuwu.org/read/26/26188/6237607_2.html"
    )
    # Plain chapter-2 link labeled 下一章 (without suffix or rel="next") must NOT be followed as continuation.
    ch2_html = '<a href="/read/26/26188/6237608.html">下一章</a>'
    assert (
        _find_next_page_link(ch2_html, "https://www.baishuwu.org/read/26/26188/6237607.html", keywords=("下一页", "下一章"))
        is None
    )

    prose = "这是一段足够长的正常中文小说正文内容，用于验证新增水印正则不会误删正文段落。" * 4
    wm_body = (
        "百书屋，最快更新 春日樱桃 最新章节！\n"
        "[笔趣阁信息]:bqg.info 超级好记！\n"
        f"第(1/3)页\n{prose}\n"
    )
    wm_rules = auto_detect_content_replace_regex(wm_body)
    assert len(wm_rules) == 3


def test_evaluate_spec_blocks_explore_nav_pollution_and_exposes_gates_checklist() -> None:
    from core.heuristics import book_url_skeleton, suggest_explore_stage

    assert book_url_skeleton("https://xszj.org/b/367547") == "/b/<num>"
    assert book_url_skeleton("https://xszj.org/c/2") == "/c/<num>"
    assert book_url_skeleton("https://quanben5.com/n/jiudingji/") == "/n/<slug>"
    assert book_url_skeleton("https://quanben5.com/n/yishixiejun/") == "/n/<slug>"
    assert book_url_skeleton("https://www.fsshu.com/biquge/0_142/") == "/biquge/<num>_<num>"

    base = "https://xszj.example.test"
    prose = "这是一段足够长的正常中文小说正文内容，适合手机端 Legado 直接阅读测试。" * 4
    polluted_spec = {
        "schemaVersion": 1,
        "id": "dddddddd-eeee-4fff-8aaa-111111111111",
        "kind": "novel",
        "name": "导航污染测试",
        "baseUrl": base,
        "search": {
            "method": "GET",
            "charset": "utf-8",
            "urlTemplate": f"{base}/search?q={{keyword}}",
            "listSelector": ".book-card",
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
        "explore": {
            "method": "GET",
            "charset": "utf-8",
            "categories": [
                {"title": "玄幻", "url": f"{base}/c/1?page={{page}}"},
                {"title": "都市", "url": f"{base}/c/2?page={{page}}"},
                {"title": "仙侠", "url": f"{base}/c/3?page={{page}}"},
            ],
            "listSelector": "ul.nav > li",
            "title": {"selector": "a", "extract": "text", "scope": "item"},
            "bookUrl": {"selector": "a", "extract": "attr", "attr": "href", "scope": "item"},
        },
    }
    explore_html = (
        '<ul class="nav">'
        '<li><a href="/">首页</a></li>'
        '<li><a href="/c/2">社会</a></li>'
        '<li><a href="/c/3">豪门</a></li>'
        '</ul>'
        '<section class="card"><h2>热门推荐</h2><ul class="grid">'
        '<li><a href="/b/100"><h3>大爱仙尊</h3><p>超长简介文本' + ("很长" * 60) + '</p></a></li>'
        '<li><a href="/b/101"><h3>苟在武道世界成圣</h3><p>超长简介文本' + ("很长" * 60) + '</p></a></li>'
        '</ul></section>'
    )
    samples = {
        "detail": [PageSample(stage="detail", pageUrl=f"{base}/b/367547", html='<h1>测试书</h1>')],
        "toc": [PageSample(stage="toc", pageUrl=f"{base}/b/367547", html='<ul id="toc"><li><a href="/b/367547/c/1">第一章</a></li></ul>')],
        "content": [PageSample(stage="content", pageUrl=f"{base}/b/367547/c/1", html=f'<div id="content">{prose}</div>')],
        "explore": [PageSample(stage="explore", pageUrl=f"{base}/c/1?page=1", html=explore_html)],
    }
    ev = evaluate_spec(polluted_spec, samples, "")
    assert ev["ok"] is False
    assert "BOOK_URL_SEMANTIC_MISMATCH" in [w["code"] for w in ev["qualityWarnings"]]
    gate_map = {g["id"]: g["ok"] for g in ev["gates"]}
    assert gate_map["url_consistency"] is False
    assert len(ev["checklist"]) == 6
    assert any(c["id"] == "toc_depth" and c["status"] == "warn" for c in ev["checklist"])

    # Now verify suggest_explore_stage rejects the nav bar and picks ul.grid > li with clean h3 title!
    exp_rule, _ = suggest_explore_stage(
        samples["explore"][0],
        base_url=base,
        detail_page_url=f"{base}/b/367547",
    )
    assert exp_rule is not None
    assert exp_rule["listSelector"] == "ul.grid > li"
    assert exp_rule["title"]["selector"] in ("a h3", "h3")


@pytest.mark.asyncio
async def test_live_cross_check_api_verifies_second_book_second_category_and_page2(tmp_path: Path) -> None:
    port = find_free_port()
    clean_prose = "这是一段完全正常可读的中文小说正文内容，适合手机端 Legado 直接阅读测试。" * 4
    state = {"dup_p2": False, "break_b2": False}

    class CrossCheckHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send(self, code: int, body: str) -> None:
            raw = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/book/2":
                if state["break_b2"]:
                    self._send(500, "boom")
                else:
                    self._send(200, '<html><body><h1>第二本书</h1><ul id="toc"><li><a href="/ch/201">第1章</a></li></ul></body></html>')
            elif self.path == "/ch/201":
                self._send(200, f'<html><body><div id="content">{clean_prose}</div></body></html>')
            elif self.path == "/cat/2?page=1":
                self._send(
                    200,
                    '<html><body>'
                    '<div class="item"><a href="/book/21">分类二书A</a></div>'
                    '<div class="item"><a href="/book/22">分类二书B</a></div>'
                    '</body></html>',
                )
            elif self.path == "/cat/1?page=2":
                if state["dup_p2"]:
                    self._send(
                        200,
                        '<html><body>'
                        '<div class="item"><a href="/book/1">书一</a></div>'
                        '<div class="item"><a href="/book/2">第二本书</a></div>'
                        '</body></html>',
                    )
                else:
                    self._send(
                        200,
                        '<html><body>'
                        '<div class="item"><a href="/book/3">翻页新书A</a></div>'
                        '<div class="item"><a href="/book/4">翻页新书B</a></div>'
                        '</body></html>',
                    )
            else:
                self._send(404, "not found")

    httpd = ThreadingHTTPServer(("127.0.0.1", port), CrossCheckHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        wait_for_port("127.0.0.1", port)
        base = f"http://127.0.0.1:{port}"
        spec = {
            "schemaVersion": 1,
            "id": "eeeeeeee-ffff-4aaa-8bbb-111111111111",
            "kind": "novel",
            "name": "在线抽检测试源",
            "baseUrl": base,
            "search": {
                "method": "GET",
                "charset": "utf-8",
                "urlTemplate": f"{base}/search?q={{keyword}}",
                "listSelector": ".item",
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
            "explore": {
                "method": "GET",
                "charset": "utf-8",
                "categories": [
                    {"title": "分类一", "url": f"{base}/cat/1?page={{page}}"},
                    {"title": "分类二", "url": f"{base}/cat/2?page={{page}}"},
                ],
                "listSelector": ".item",
                "title": {"selector": "a", "extract": "text", "scope": "item"},
                "bookUrl": {"selector": "a", "extract": "attr", "attr": "href", "scope": "item"},
            },
        }
        app = create_app(EngineConfig(host="127.0.0.1", port=18891, data_dir=tmp_path / "cc-data"))
        db = app.state.db
        proj = db.create_project(name="在线抽检测试源", base_url=base, spec=spec, last_keyword="书")
        db.save_snapshot(proj["id"], stage="detail", page_url=f"{base}/book/1", html='<h1>书一</h1><ul id="toc"><li><a href="/ch/101">第1章</a></li></ul>')
        db.save_snapshot(proj["id"], stage="toc", page_url=f"{base}/book/1", html='<ul id="toc"><li><a href="/ch/101">第1章</a></li></ul>')
        db.save_snapshot(proj["id"], stage="content", page_url=f"{base}/ch/101", html=f'<div id="content">{clean_prose}</div>')
        db.save_snapshot(
            proj["id"],
            stage="explore",
            page_url=f"{base}/cat/1?page=1",
            html='<div class="item"><a href="/book/1">书一</a></div><div class="item"><a href="/book/2">第二本书</a></div>',
        )

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18891") as client:
            # Happy path
            r_ok = await client.post(f"/api/projects/{proj['id']}/cross-check", json={})
            assert r_ok.status_code == 200, r_ok.text
            d_ok = r_ok.json()
            assert d_ok["ok"] is True
            assert d_ok["passedCount"] == 3
            assert d_ok["failedCount"] == 0
            step_map = {s["id"]: s for s in d_ok["steps"]}
            assert step_map["second_book"]["bookTitle"] == "第二本书"
            assert step_map["second_category"]["matchCount"] == 2
            assert step_map["explore_page2"]["newBookCount"] == 2

            # Failure detection: duplicate page 2 + broken book #2
            state["dup_p2"] = True
            state["break_b2"] = True
            r_fail = await client.post(f"/api/projects/{proj['id']}/cross-check", json={})
            assert r_fail.status_code == 200
            d_fail = r_fail.json()
            assert d_fail["ok"] is False
            assert d_fail["failedCount"] == 2
            fail_map = {s["id"]: s for s in d_fail["steps"]}
            assert fail_map["second_book"]["status"] == "fail"
            assert fail_map["explore_page2"]["status"] == "fail"
            assert fail_map["second_category"]["status"] == "pass"
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5.0)


def test_infer_explore_page_template_supports_slash_and_html_patterns() -> None:
    from bs4 import BeautifulSoup
    from core.heuristics import _apply_explore_page_template, _infer_explore_page_template

    # 1. /sort/1_1/ -> /sort/1_{page}/ (biquge365 style)
    s1 = BeautifulSoup('<a href="/sort/1_2/">下页</a>', "lxml")
    m1 = _infer_explore_page_template("https://www.biquge365.net/sort/1_1/", s1)
    assert m1 == "replace:_1/"
    assert _apply_explore_page_template("https://www.biquge365.net/sort/2_1/", m1) == "https://www.biquge365.net/sort/2_{page}/"

    # 2. /list/1/1.html -> /list/1/{page}.html (baishuwu style)
    s2 = BeautifulSoup('<a href="/list/1/2.html">下一页</a>', "lxml")
    m2 = _infer_explore_page_template("https://www.baishuwu.org/list/1/1.html", s2)
    assert m2 == "replace:/1.html"
    assert _apply_explore_page_template("https://www.baishuwu.org/list/3/1.html", m2) == "https://www.baishuwu.org/list/3/{page}.html"

    # 3. /xuanhuan/ + /xuanhuan/2.html -> /xuanhuan/{page}.html (suduguu style)
    s3 = BeautifulSoup('<a href="/xuanhuan/2.html">下一页</a>', "lxml")
    m3 = _infer_explore_page_template("https://www.suduguu.com/xuanhuan/", s3)
    assert m3 == "append:page.html"
    assert _apply_explore_page_template("https://www.suduguu.com/xianxia/", m3) == "https://www.suduguu.com/xianxia/{page}.html"


def test_self_wrapping_anchor_card_and_bold_title_extraction() -> None:
    from core.heuristics import suggest_explore_stage

    base = "https://card.example.test"
    # Case A: <a class="book-card" href="/book/1"> wrapping .book-title, .book-author, and long desc
    html_a = (
        '<a class="book-card" href="/book/1">'
        '<div class="book-title">诸天领主</div>'
        '<div class="book-author">作者甲</div>'
        '<p class="desc">' + ("这是一段很长很长的简介文字不应该被当成书名。" * 5) + '</p>'
        '</a>'
        '<a class="book-card" href="/book/2">'
        '<div class="book-title">都市神医</div>'
        '<div class="book-author">作者乙</div>'
        '<p class="desc">' + ("另一段很长很长的简介文字不应该被当成书名。" * 5) + '</p>'
        '</a>'
    )
    exp_a, _ = suggest_explore_stage(
        PageSample(stage="explore", pageUrl=f"{base}/rank/1", html=html_a),
        base_url=base,
        detail_page_url=f"{base}/book/99",
    )
    assert exp_a is not None
    assert exp_a["title"]["selector"] == ".book-title"
    assert exp_a["title"]["scope"] == "item"
    assert exp_a["bookUrl"]["scope"] == "self"
    assert exp_a["author"]["selector"] == ".book-author"

    # Case B: legacy <b> title inside <li><a href="..."><b>书名</b>...</a></li>
    html_b = (
        '<ul class="list">'
        '<li><a href="/book/10"><b>傲世丹神</b><span>' + ("简介文本" * 20) + '</span></a></li>'
        '<li><a href="/book/11"><b>凡人修仙传</b><span>' + ("简介文本" * 20) + '</span></a></li>'
        '</ul>'
    )
    exp_b, _ = suggest_explore_stage(
        PageSample(stage="explore", pageUrl=f"{base}/list/1", html=html_b),
        base_url=base,
        detail_page_url=f"{base}/book/99",
    )
    assert exp_b is not None
    assert exp_b["title"]["selector"] == "b"


@pytest.mark.asyncio
async def test_preflight_requires_search_or_prose_for_recommended_and_skips_bookclass_vip(tmp_path: Path) -> None:
    from local_engine.fetcher import _pick_book_link_from_homepage
    from local_engine.preflight import preflight_site

    assert (
        _pick_book_link_from_homepage(
            "https://washai.example/",
            '<a href="/book/bookclass.html">分类</a><a href="/vip">VIP</a><a href="/book/12345.html">真书</a>',
        )
        == "https://washai.example/book/12345.html"
    )

    port = find_free_port()

    class ApiOnlyHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            body = (
                "<html><head><title>纯API站</title></head><body><nav>"
                '<a href="/rank/1">排行榜</a><a href="/sort/1">玄幻</a><a href="/sort/2">都市</a>'
                "</nav><div>前端动态渲染空壳</div></body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", port), ApiOnlyHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        wait_for_port("127.0.0.1", port)
        pf = await preflight_site(f"http://127.0.0.1:{port}/", deep_sample=True, profiles_root=tmp_path)
        assert pf["searchMode"] == "none"
        assert pf["exploreCount"] >= 2
        assert pf["proseChars"] is None
        assert pf["verdict"] == "caution"
        assert "NO_STATIC_PROSE_AND_NO_SEARCH" in [i["code"] for i in pf["issues"]]
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5.0)


def test_legado_import_screens_crypto_comic_login_and_aggregator_sources() -> None:
    from core.legado_import import import_legado_book_source, screen_legado_source

    # 1. Comic source -> discourage
    v, adv = screen_legado_source({"bookSourceName": "漫画", "bookSourceUrl": "https://comic.test", "bookSourceType": 2})
    assert v == "discourage" and "NON_NOVEL_SOURCE_TYPE" in [a["code"] for a in adv]

    # 2. Paid aggregator invalid URL -> discourage
    v, adv = screen_legado_source({"bookSourceName": "大灰狼聚合", "bookSourceUrl": "大灰狼融合VIP5.0"})
    assert v == "discourage" and "AGGREGATOR_OR_INVALID_URL" in [a["code"] for a in adv]

    # 3. Login/VIP -> discourage
    v, adv = screen_legado_source({"bookSourceName": "VIP站", "bookSourceUrl": "https://vip.test", "loginUrl": "https://vip.test/login"})
    assert v == "discourage" and "LOGIN_OR_VIP_REQUIRED" in [a["code"] for a in adv]

    # 4. PKCS8 crypto JS -> discourage (via full import_legado_book_source)
    res_crypto = import_legado_book_source({
        "bookSourceName": "书海阁",
        "bookSourceUrl": "https://book.washai.net",
        "ruleContent": {"content": "<js>var K={'privPkcs8':'MIGH...'};</js>"},
    })
    assert res_crypto.screenVerdict == "discourage"
    assert "CRYPTO_JS_REQUIRED" in [a["code"] for a in res_crypto.advisories]

    # 5. Private API + JS -> discourage
    v, adv = screen_legado_source({
        "bookSourceName": "七猫",
        "bookSourceUrl": "https://www.qimao.com",
        "searchUrl": "https://api-www.qimao.com/api/search/result?keyword={{key}}",
        "ruleContent": {"content": "@js:JSON.parse(result)"},
    })
    assert v == "discourage" and "PRIVATE_API_JS_SOURCE" in [a["code"] for a in adv]

    # 6. Plain JS (no crypto/API/login) -> caution
    v, adv = screen_legado_source({
        "bookSourceName": "普通JS源",
        "bookSourceUrl": "https://plain.test",
        "ruleContent": {"content": "@js:result"},
    })
    assert v == "caution" and "CONTAINS_JS_SCRIPTS" in [a["code"] for a in adv]

    # 7. Clean static HTML source -> ok
    v, adv = screen_legado_source({
        "bookSourceName": "干净静态源",
        "bookSourceUrl": "https://clean.test",
        "ruleContent": {"content": "#content@text"},
    })
    assert v == "ok" and adv == []


def test_toc_heuristics_infers_path_based_next_page_url() -> None:
    from core.heuristics import suggest_rules

    # 1. /264/264420/ -> /264/264420_2/ (琦书屋 style)
    html1 = (
        '<ul class="chapters">'
        '<li><a href="/264/264420/1.html">第1章</a></li>'
        '<li><a href="/264/264420/2.html">第2章</a></li>'
        '<li><a href="/264/264420/3.html">第3章</a></li>'
        '</ul>'
        '<div class="page"><a href="/264/264420_2/">下一页</a></div>'
    )
    sug1 = suggest_rules("toc", PageSample(stage="toc", pageUrl="https://www.7shuwu.org/264/264420/", html=html1), base_url="https://www.7shuwu.org")
    assert "nextPageUrl" in sug1.stage_rule

    # 2. /index/235/ -> /index/235/2/ (迷弟小说 style)
    html2 = (
        '<ol class="BCsectionTwo-top">'
        '<li><a href="/book/235/1.html">第1章</a></li>'
        '<li><a href="/book/235/2.html">第2章</a></li>'
        '<li><a href="/book/235/3.html">第3章</a></li>'
        '</ol>'
        '<div class="CGsectionTwo-right-bottom-btn"><a class="index-container-btn" href="/index/235/2/">下一页</a></div>'
    )
    sug2 = suggest_rules("toc", PageSample(stage="toc", pageUrl="https://67md.com/index/235/", html=html2), base_url="https://67md.com")
    assert "nextPageUrl" in sug2.stage_rule


def test_search_heuristics_rejects_giant_wrapper_and_search_self_loop_and_body_fallback_gate() -> None:
    from core.heuristics import suggest_rules

    base = "https://anti.example.test"
    # 1. table.grid with <th> header + repeating <td> rows must beat single giant #navList wrapper
    search_html = (
        '<div id="navList">'
        '<a href="/sort/1">玄幻</a><a href="/sort/2">都市</a><a href="/sort/3">仙侠</a>'
        '<a href="/sort/4">历史</a><a href="/sort/5">科幻</a><a href="/sort/6">武侠</a>'
        '<a href="/sort/7">言情</a>'
        '</div>'
        '<table class="grid">'
        '<tr><th><a href="/sort/all">分类</a></th><th>书名</th><th>作者</th></tr>'
        '<tr><td>玄幻</td><td><a href="/book/101/">神级系统</a></td><td>甲</td></tr>'
        '<tr><td>都市</td><td><a href="/book/102/">都市战神</a></td><td>乙</td></tr>'
        '<tr><td>仙侠</td><td><a href="/book/103/">大道朝天</a></td><td>丙</td></tr>'
        '</table>'
    )
    sug = suggest_rules(
        "search",
        PageSample(stage="search", pageUrl=f"{base}/search?q=%E7%A5%9E", html=search_html),
        base_url=base,
    )
    assert sug.stage_rule["listSelector"] == "table.grid tr:nth-child(n+2)"

    # 2. Search self-loop (/search/?searchkey=...) must fail url_consistency hard gate
    prose = "这是一段足够长的正常中文小说正文内容，适合手机端 Legado 直接阅读测试。" * 4
    self_loop_spec = {
        "schemaVersion": 1,
        "id": "ffffffff-1111-4222-8333-444444444444",
        "kind": "novel",
        "name": "自循环搜索测试",
        "baseUrl": base,
        "search": {
            "method": "GET",
            "charset": "utf-8",
            "urlTemplate": f"{base}/search/?searchkey={{keyword}}",
            "listSelector": "div.searchhot a",
            "title": {"extract": "text", "scope": "self"},
            "bookUrl": {"extract": "attr", "attr": "href", "scope": "self"},
        },
        "detail": {"title": {"selector": "h1", "extract": "text", "scope": "document"}},
        "toc": {
            "listSelector": "#toc a",
            "title": {"extract": "text", "scope": "self"},
            "chapterUrl": {"extract": "attr", "attr": "href", "scope": "self"},
        },
        "content": {"body": {"selector": "body", "extract": "text", "scope": "document"}},
    }
    ev = evaluate_spec(
        self_loop_spec,
        {
            "search": [
                PageSample(
                    stage="search",
                    pageUrl=f"{base}/search/?searchkey=%E9%83%BD%E5%B8%82",
                    html='<div class="searchhot"><a href="/search/?searchkey=重生">重生</a><a href="/search/?searchkey=系统">系统</a></div>',
                )
            ],
            "content": [
                PageSample(
                    stage="content",
                    pageUrl=f"{base}/ch/1",
                    html=f"<html><body>{prose}</body></html>",
                )
            ],
        },
        "都市",
    )
    assert ev["ok"] is False
    qw_codes = [w["code"] for w in ev["qualityWarnings"]]
    assert "BOOK_URL_SEMANTIC_MISMATCH" in qw_codes
    assert "CONTENT_BODY_FALLBACK_UNSAFE" in qw_codes
    gate_map = {g["id"]: g["ok"] for g in ev["gates"]}
    assert gate_map["url_consistency"] is False
    assert gate_map["content_container"] is False


def test_legado_screen_catches_minipapi_and_mislabeled_comic_name() -> None:
    from core.legado_import import screen_legado_source

    v1, adv1 = screen_legado_source({
        "bookSourceName": "SF轻小说迷你API",
        "bookSourceUrl": "https://minipapi.sfacg.com",
        "ruleContent": {"content": "@js:JSON.parse(result)"},
    })
    assert v1 == "discourage"
    assert "PRIVATE_API_JS_SOURCE" in [a["code"] for a in adv1]

    v2, adv2 = screen_legado_source({
        "bookSourceName": "紳士漫畫",
        "bookSourceUrl": "https://wnacg.example.test",
        "bookSourceType": 0,
        "ruleContent": {"content": "#content@text"},
    })
    assert v2 == "caution"
    assert "SUSPECTED_COMIC_BY_NAME" in [a["code"] for a in adv2]


def test_continuation_skips_curr_alias_and_infers_sibling_xpath() -> None:
    from core.heuristics import suggest_full_spec
    from core.runner import test_book_chain_by_stage
    from core.source_spec import validate_source
    from local_engine.fetcher import _content_body_fingerprint, _find_same_chapter_next_url

    base = "https://www.7shuwu.org"
    book_url = f"{base}/book/264420/"
    p0_url = f"{base}/264/264420/23553863.html"
    p2_url = f"{base}/264/264420/23553863_2.html"
    p3_url = f"{base}/264/264420/23553863_3.html"
    body1 = "第一页正文内容非常丰富，用于验证章节分页别名去重以及兄弟节点 XPath 推导。" * 5
    body2 = "第二页正文内容继续展开情节，完全不同于第一页内容以便合并检测通过。" * 5
    body3 = "第三页正文内容顺利收尾，尾页之后不应再继续抓取目录或下一章。" * 5

    detail_html = "<h1>测试书</h1>"
    toc_html = f'<ul class="chapters"><li><a href="{p0_url}">第一章</a></li></ul>'
    p0_html = (
        f'<h1>第一章</h1><div id="content">{body1}</div>'
        '<div class="page">'
        '<a class="curr" href="23553863_1.html">【1】</a>'
        '<a href="23553863_2.html">【2】</a>'
        '<a href="23553863_3.html">【3】</a>'
        '<a href="/264/264420/23553864.html">下一章</a>'
        '</div>'
    )
    p2_html = (
        f'<h1>第一章</h1><div id="content">{body2}</div>'
        '<div class="page">'
        '<a href="23553863_1.html">【1】</a>'
        '<a class="curr" href="23553863_2.html">【2】</a>'
        '<a href="23553863_3.html">【3】</a>'
        '<a href="/264/264420/23553864.html">下一章</a>'
        '</div>'
    )
    p3_html = (
        f'<h1>第一章</h1><div id="content">{body3}</div>'
        '<div class="page">'
        '<a href="23553863_1.html">【1】</a>'
        '<a href="23553863_2.html">【2】</a>'
        '<a class="curr" href="23553863_3.html">【3】</a>'
        '<a href="/264/264420/23553864.html">下一章</a>'
        '</div>'
    )
    assert _find_same_chapter_next_url(p0_html, p0_url, page_index=1) == p2_url
    assert _find_same_chapter_next_url(p2_html, p2_url, page_index=2, visited_urls={p0_url}) == p3_url
    assert _content_body_fingerprint(p0_html) == _content_body_fingerprint(p0_html.replace("<h1>第一章</h1>", ""))

    stage_samples = {
        "detail": PageSample(stage="detail", pageUrl=book_url, html=detail_html),
        "toc": PageSample(stage="toc", pageUrl=book_url, html=toc_html),
        "content": PageSample(stage="content", pageUrl=p0_url, html=p0_html),
    }
    cont = [
        PageSample(stage="content", pageUrl=p2_url, html=p2_html),
        PageSample(stage="content", pageUrl=p3_url, html=p3_html),
    ]
    out = suggest_full_spec(
        stage_samples,
        base_url=base,
        name="琦书屋测试",
        spec_id="11111111-2222-4333-8444-555555555555",
        content_continuation_samples=cont,
    )
    assert out["schemaValid"] is True
    next_rule = out["candidateSpec"]["content"]["pagination"]["nextPageUrl"]
    assert next_rule["ruleType"] == "xpath"
    assert "curr" in next_rule["selector"]

    val = validate_source(out["candidateSpec"])
    assert val.valid and val.spec is not None
    chain = test_book_chain_by_stage(val.spec, stage_samples, book_url, content_continuation_samples=cont)
    assert not [d for d in chain.diagnostics if d.severity == "error"]
    merged = chain.stages["content"].extracted["body"]
    assert "第一页" in merged and "第二页" in merged and "第三页" in merged


def test_content_pagination_rejects_bleeding_next1_and_narrows_with_href_underscore() -> None:
    from core.heuristics import suggest_full_spec
    from core.runner import test_book_chain_by_stage
    from core.source_spec import validate_source

    base = "https://www.aishuw.com"
    book_url = f"{base}/96/96007/"
    p0_url = f"{base}/96/96007/2956.html"
    p2_url = f"{base}/96/96007/2956_2.html"
    p3_url = f"{base}/96/96007/2956_3.html"
    body1 = "爱书网第一章第一页正文内容，足够长以通过启发式检测和防重复验证。" * 5
    body2 = "爱书网第一章第二页正文内容，与第一页完全不同以便确认翻页正常。" * 5
    body3 = "爱书网第一章第三页尾页正文内容，此处 next1 会错误指向目录页。" * 5

    detail_html = "<h1>爱书网测试书</h1>"
    toc_html = f'<div class="book_list"><a href="{p0_url}">第一章</a></div>'
    p0_html = f'<article>{body1}</article><a id="next1" href="/96/96007/2956_2.html">下一章</a>'
    p2_html = f'<article>{body2}</article><a id="next1" href="/96/96007/2956_3.html">下一章</a>'
    p3_html = f'<article>{body3}</article><a id="next1" href="/96/96007/">下一章</a>'

    stage_samples = {
        "detail": PageSample(stage="detail", pageUrl=book_url, html=detail_html),
        "toc": PageSample(stage="toc", pageUrl=book_url, html=toc_html),
        "content": PageSample(stage="content", pageUrl=p0_url, html=p0_html),
    }
    cont = [
        PageSample(stage="content", pageUrl=p2_url, html=p2_html),
        PageSample(stage="content", pageUrl=p3_url, html=p3_html),
    ]
    out = suggest_full_spec(
        stage_samples,
        base_url=base,
        name="爱书网测试",
        spec_id="11111111-2222-4333-8444-666666666666",
        content_continuation_samples=cont,
    )
    assert out["schemaValid"] is True
    next_rule = out["candidateSpec"]["content"]["pagination"]["nextPageUrl"]
    assert next_rule["selector"] == "a#next1[href*='_']"

    val = validate_source(out["candidateSpec"])
    assert val.valid and val.spec is not None
    chain = test_book_chain_by_stage(val.spec, stage_samples, book_url, content_continuation_samples=cont)
    assert not [d for d in chain.diagnostics if d.severity == "error"]
    merged = chain.stages["content"].extracted["body"]
    assert "第一页" in merged and "第二页" in merged and "第三页" in merged


def test_table_grid_col1_search_classless_ul_toc_and_author_link_filter() -> None:
    from core.heuristics import _is_site_nav_or_social_link, suggest_rules
    from local_engine.fetcher import _filter_toc_chapter_urls

    base = "https://www.kxdu.net"
    assert _is_site_nav_or_social_link("作者名", f"{base}/author/abc.html", f"{base}/book/163/", base) is True
    assert _filter_toc_chapter_urls([f"{base}/author/abc.html", f"{base}/reader/163/1.html"]) == [f"{base}/reader/163/1.html"]

    search_html = (
        '<div id="navList">'
        '<a href="/list/1.html">玄幻</a><a href="/list/2.html">都市</a><a href="/list/3.html">仙侠</a>'
        '<a href="/list/4.html">历史</a><a href="/list/5.html">科幻</a><a href="/list/6.html">武侠</a>'
        '<a href="/list/7.html">言情</a>'
        '</div>'
        '<table class="grid">'
        '<tr><th>文章名称</th><th>最新章节</th><th>作者</th><th>字数</th></tr>'
        '<tr><td><a href="/book/163/">都市灵异事件辑</a></td><td><a href="/reader/163/9.html">第9章</a></td><td><a href="/author/a.html">情无恋</a></td><td>10万</td></tr>'
        '<tr><td><a href="/book/164/">都市战神归来</a></td><td><a href="/reader/164/8.html">第8章</a></td><td><a href="/author/b.html">张三</a></td><td>20万</td></tr>'
        '<tr><td><a href="/book/165/">都市医仙</a></td><td><a href="/reader/165/7.html">第7章</a></td><td><a href="/author/c.html">李四</a></td><td>30万</td></tr>'
        '</table>'
    )
    sug_s = suggest_rules(
        "search",
        PageSample(stage="search", pageUrl=f"{base}/search/?key=%E9%83%BD%E5%B8%82", html=search_html),
        base_url=base,
    )
    assert sug_s.stage_rule["listSelector"] == "table.grid tr:nth-child(n+2)"
    assert sug_s.stage_rule["title"]["selector"] == "td:nth-child(1) a"
    assert sug_s.stage_rule["bookUrl"]["selector"] == "td:nth-child(1) a"
    assert sug_s.stage_rule["author"]["selector"] in ("td:nth-child(3) a", "td:nth-child(3)")

    toc_html = (
        '<dl class="bookso"><dd><a href="/author/a.html">情无恋</a></dd></dl>'
        '<div class="chapterNum">'
        '<ul>'
        '<li><a href="/reader/163/1.html">第1章 初遇</a></li>'
        '<li><a href="/reader/163/2.html">第2章 觉醒</a></li>'
        '<li><a href="/reader/163/3.html">第3章 试炼</a></li>'
        '<li><a href="/reader/163/4.html">第4章 突破</a></li>'
        '</ul>'
        '</div>'
    )
    sug_t = suggest_rules(
        "toc",
        PageSample(stage="toc", pageUrl=f"{base}/book/163/", html=toc_html),
        base_url=base,
    )
    assert sug_t.stage_rule["listSelector"] == "div.chapterNum > ul > li > a"


def test_table_grid_with_caption_uses_nth_of_type_and_blocks_giant_wrapper_false_green() -> None:
    from core.heuristics import suggest_rules

    base = "https://www.kxdu.net"
    rows_html = "".join(
        f'<tr><td><a href="/book/{160 + i}/">都市小说{i}</a></td>'
        f'<td><a href="/reader/{160 + i}/1.html">第1章</a></td>'
        f'<td><a href="/author/a{i}.html">作者{i}</a></td><td>10万</td></tr>'
        for i in range(6)
    )
    search_html = (
        '<div id="navList">'
        '<strong>1</strong>'
        '<table class="grid">'
        '<caption>搜索结果</caption>'
        '<tr><th>文章名称</th><th>最新章节</th><th>作者</th><th>字数</th></tr>'
        f'{rows_html}'
        '</table>'
        '</div>'
    )
    sample = PageSample(stage="search", pageUrl=f"{base}/search/?key=%E9%83%BD%E5%B8%82", html=search_html)
    sug = suggest_rules("search", sample, base_url=base)
    assert sug.stage_rule["listSelector"] == "table.grid tr:nth-of-type(n+2)"
    assert sug.stage_rule["title"]["selector"] == "td:nth-child(1) a"
    assert sug.stage_rule["bookUrl"]["selector"] == "td:nth-child(1) a"
    assert sug.stage_rule["author"]["selector"] == "td:nth-child(3) a"

    # evaluate_spec must reject a single outer #navList wrapper matching 6 inner book rows
    giant_spec = {
        "schemaVersion": 1,
        "id": "aaaaaaaa-1111-4222-8333-999999999999",
        "kind": "novel",
        "name": "外层大容器拦截测试",
        "baseUrl": base,
        "search": {
            "method": "GET",
            "charset": "utf-8",
            "urlTemplate": f"{base}/search/?key={{keyword}}",
            "listSelector": "#navList",
            "title": {"selector": "strong", "extract": "text", "scope": "item"},
            "bookUrl": {"selector": "td:nth-child(1) a", "extract": "attr", "attr": "href", "scope": "item"},
        },
        "detail": {"title": {"selector": "h1", "extract": "text", "scope": "document"}},
        "toc": {
            "listSelector": "#toc a",
            "title": {"extract": "text", "scope": "self"},
            "chapterUrl": {"extract": "attr", "attr": "href", "scope": "self"},
        },
        "content": {"body": {"selector": "#content", "extract": "text", "scope": "document"}},
    }
    ev = evaluate_spec(giant_spec, {"search": [sample]}, "都市")
    assert ev["ok"] is False
    qw_codes = [w["code"] for w in ev["qualityWarnings"]]
    assert "SEARCH_GIANT_WRAPPER_UNSAFE" in qw_codes
    gate_map = {g["id"]: g["ok"] for g in ev["gates"]}
    assert gate_map["url_consistency"] is False







