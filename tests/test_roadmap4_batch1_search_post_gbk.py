"""Roadmap Item 4 Batch 1: Cross-origin search, POST form search, and GBK encoding verification suite."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import shutil
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote, quote_plus, urlparse

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from sqlalchemy import func, select

import core.runner as runner
from adapters.base import AdapterExportError, build_default_registry
from adapters.code_novel_reader import CodeNovelReaderAdapter
from adapters.legado3 import Legado3Adapter
from core.community import is_credential_form_field_name, scan_credential_form_fields
from core.heuristics import suggest_full_spec
from core.runner import (
    PageSample,
    SearchRequestRenderError,
    render_search_request,
    render_search_url,
)
from core.source_spec import SourceSpec, validate_source
from local_engine.browser_profile import DedicatedProfileManager
from local_engine.config import EngineConfig
from local_engine.db.models import PageSnapshot
from local_engine.db.session import run_migrations as run_sqlite_migrations
from local_engine.fetcher import DynamicBrowserFetcher, HttpFetcher
from local_engine.main import create_app
from local_engine.security import EngineAppError, TargetUrlPolicy
from tests.helpers import FIXTURES_DIR, REPO_ROOT, find_free_port, run_uvicorn_server, wait_for_port

EXPECTED_VALID_NOVEL_V1_SHA256 = "f34df1a7bea94713afd6d3fea9157ea5f949d9ec364b46cbae27ad23e454ea90"


def _canonical_spec_sha256(spec: SourceSpec) -> str:
    payload = spec.model_dump(mode="json", exclude_none=True)
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _load_fixture_spec(filename: str) -> dict[str, Any]:
    return json.loads((FIXTURES_DIR / "specs" / filename).read_text(encoding="utf-8"))


def _create_multi_san_cert(cert_dir: Path, dns_names: list[str]) -> tuple[Path, Path]:
    cert_dir.mkdir(parents=True, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, dns_names[0])])
    now = datetime.now(timezone.utc)
    sans: list[x509.GeneralName] = [x509.DNSName(name) for name in dns_names]
    sans.append(x509.IPAddress(ipaddress.ip_address("127.0.0.1")))
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=7))
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path = cert_dir / "multi-san-cert.pem"
    key_path = cert_dir / "multi-san-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


def _make_gbk_detail_and_toc_html() -> str:
    return (
        "<!doctype html><html><head><meta charset='gbk'><title>星海漫游指南</title></head><body>"
        "<section id='book-detail'>"
        "<h1 class='detail-title'>星海漫游指南</h1>"
        "<div class='detail-author'>作者：<span>林远帆</span></div>"
        "<div class='detail-intro'>跨越深空与旧帝国星图的远征纪实。</div>"
        "</section>"
        "<ul id='chapter-list'>"
        "<li><a href='/book/1001/ch-1.html'>第一章 启航信号</a></li>"
        "<li><a href='/book/1001/ch-2.html'>第二章 静默航道</a></li>"
        "</ul>"
        "</body></html>"
    )


def _make_gbk_chapter_html() -> str:
    return (
        "<!doctype html><html><head><meta charset='gbk'><title>第一章 启航信号</title></head><body>"
        "<article id='chapter'>"
        "<h1 class='chapter-heading'>第一章 启航信号</h1>"
        "<div id='chapter-content'>"
        "<p>深空监听站截获了一段来自旧轨道灯塔的加密广播，每一帧脉冲都指向尚未标注在星图上的暗域航道。</p>"
        "<p>船长林远帆核对了星海纪元的航行日志，确认这段编码只有在穿过引力透镜区之后才会显现完整坐标。</p>"
        "</div>"
        "</article>"
        "</body></html>"
    )


def _make_search_html(book_href: str, title: str = "星海漫游指南", author: str = "林远帆") -> str:
    return (
        "<!doctype html><html><head><meta charset='gbk'><title>搜索结果</title></head><body>"
        "<div id='search-results'>"
        "<div class='book-card'>"
        f"<h2 class='book-title'><a class='book-link' href='{book_href}'>{title}</a></h2>"
        f"<span class='book-author'>{author}</span>"
        "</div>"
        "</div>"
        "</body></html>"
    )


@contextmanager
def run_controlled_batch1_https_servers(tmp_path: Path) -> Iterator[dict[str, Any]]:
    """Run three controlled HTTPS servers (base, declared search, undeclared 3rd-party) with wire recording."""
    cert_path, key_path = _create_multi_san_cert(
        tmp_path / "tls-batch1",
        ["book.example.test", "search.example.test", "evil.example.test", "localhost"],
    )
    base_port = find_free_port()
    search_port = find_free_port()
    evil_port = find_free_port()

    base_origin = f"https://book.example.test:{base_port}"
    search_origin = f"https://search.example.test:{search_port}"
    evil_origin = f"https://evil.example.test:{evil_port}"

    lock = threading.Lock()
    logs: dict[str, list[dict[str, Any]]] = {"base": [], "search": [], "evil": []}

    def _record(bucket: str, handler: BaseHTTPRequestHandler, raw_body: bytes) -> None:
        headers_lower = {k.lower(): v for k, v in handler.headers.items()}
        with lock:
            logs[bucket].append(
                {
                    "method": handler.command,
                    "path": handler.path,
                    "host": handler.headers.get("Host"),
                    "headers": headers_lower,
                    "body": raw_body,
                }
            )

    def _read_body(handler: BaseHTTPRequestHandler) -> bytes:
        cl = int(handler.headers.get("Content-Length") or "0")
        return handler.rfile.read(cl) if cl > 0 else b""

    def _send_gbk_html(handler: BaseHTTPRequestHandler, html: str, status: int = 200) -> None:
        raw = html.encode("gb18030")
        handler.send_response(status)
        handler.send_header("Content-Type", "text/html; charset=gbk")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)

    def _send_redirect(handler: BaseHTTPRequestHandler, status: int, location: str) -> None:
        handler.send_response(status)
        handler.send_header("Location", location)
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    class BaseSiteHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            _record("base", self, b"")
            p = urlparse(self.path).path
            if p == "/search-landed":
                # Relative link on base_origin resolves cleanly against base_origin
                _send_gbk_html(self, _make_search_html("/book/1001.html"))
                return
            if p == "/book/1001.html":
                _send_gbk_html(self, _make_gbk_detail_and_toc_html())
                return
            if p == "/book/1001/ch-1.html":
                _send_gbk_html(self, _make_gbk_chapter_html())
                return
            if p == "/search-base-get":
                _send_gbk_html(self, _make_search_html("/book/1001.html"))
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            body = _read_body(self)
            _record("base", self, body)
            p = urlparse(self.path).path
            if p == "/search-landed":
                _send_gbk_html(self, _make_search_html("/book/1001.html"))
                return
            self.send_response(404)
            self.end_headers()

    class SearchSiteHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            _record("search", self, b"")
            p = urlparse(self.path).path
            if p == "/s.php":
                # Absolute base_origin link from search_origin
                _send_gbk_html(self, _make_search_html(f"{base_origin}/book/1001.html"))
                return
            if p == "/rel_only.php":
                # Relative link on search_origin -> must resolve to search_origin and fail CROSS_ORIGIN_URL
                _send_gbk_html(self, _make_search_html("/book/1001.html"))
                return
            if p == "/book/1001.html":
                # Same-path page hosted on search_origin (must be blocked for detail/toc/content!)
                _send_gbk_html(self, _make_gbk_detail_and_toc_html())
                return
            if p == "/redir-evil":
                _send_redirect(self, 302, f"{evil_origin}/steal")
                return
            if p == "/redir-private":
                _send_redirect(self, 302, "http://169.254.169.254/latest/meta-data")
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            body = _read_body(self)
            _record("search", self, body)
            p = urlparse(self.path).path
            if p == "/post_search.php":
                _send_gbk_html(self, _make_search_html(f"{base_origin}/book/1001.html"))
                return
            if p == "/post_rel_only.php":
                _send_gbk_html(self, _make_search_html("/book/1001.html"))
                return
            if p == "/post_301":
                _send_redirect(self, 301, f"{base_origin}/search-landed")
                return
            if p == "/post_302":
                _send_redirect(self, 302, f"{base_origin}/search-landed")
                return
            if p == "/post_303":
                _send_redirect(self, 303, f"{base_origin}/search-landed")
                return
            if p == "/post_307":
                _send_redirect(self, 307, f"{search_origin}/post_target.php")
                return
            if p == "/post_308":
                _send_redirect(self, 308, f"{search_origin}/post_target.php")
                return
            if p == "/post_307_cross":
                _send_redirect(self, 307, f"{base_origin}/search-landed")
                return
            if p == "/post_308_cross":
                _send_redirect(self, 308, f"{base_origin}/search-landed")
                return
            if p == "/post_target.php":
                _send_gbk_html(self, _make_search_html(f"{base_origin}/book/1001.html"))
                return
            if p == "/post_redir_evil":
                _send_redirect(self, 302, f"{evil_origin}/steal")
                return
            if p == "/post_redir_private":
                _send_redirect(self, 302, "http://169.254.169.254/latest/meta-data")
                return
            self.send_response(404)
            self.end_headers()

    class EvilSiteHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            _record("evil", self, b"")
            _send_gbk_html(self, "<html><body>should never be reached</body></html>")

        def do_POST(self) -> None:
            body = _read_body(self)
            _record("evil", self, body)
            _send_gbk_html(self, "<html><body>should never be reached</body></html>")

    def _start_https(port: int, handler_cls: type[BaseHTTPRequestHandler]) -> tuple[ThreadingHTTPServer, threading.Thread]:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), handler_cls)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        wait_for_port("127.0.0.1", port)
        return httpd, thread

    servers = [
        _start_https(base_port, BaseSiteHandler),
        _start_https(search_port, SearchSiteHandler),
        _start_https(evil_port, EvilSiteHandler),
    ]
    ca_ctx = ssl.create_default_context(cafile=str(cert_path))

    def _dns_resolver(host: str, _port: int) -> list[str]:
        if host.lower() in ("book.example.test", "search.example.test", "evil.example.test", "localhost"):
            return ["127.0.0.1"]
        return []

    policy = TargetUrlPolicy(
        allowed_fetch_hosts=[
            f"book.example.test:{base_port}",
            f"search.example.test:{search_port}",
            f"evil.example.test:{evil_port}",
        ],
        dns_resolver=_dns_resolver,
    )

    try:
        yield {
            "base_origin": base_origin,
            "search_origin": search_origin,
            "evil_origin": evil_origin,
            "base_port": base_port,
            "search_port": search_port,
            "evil_port": evil_port,
            "logs": logs,
            "lock": lock,
            "ca_ctx": ca_ctx,
            "policy": policy,
            "cert_path": cert_path,
        }
    finally:
        for httpd, thread in servers:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5.0)


def _build_batch1_same_page_spec(
    *,
    base_origin: str,
    search_origin: str | None = None,
    method: str = "POST",
    charset: str = "gbk",
    response_charset: str | None = "gbk",
    search_response_charset: str | None = "gbk",
    url_template: str | None = None,
    form_fields: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    spec = _load_fixture_spec("valid_novel_same_page_v1.json")
    spec["name"] = "跨站GBK测试书源"
    spec["baseUrl"] = base_origin
    if response_charset is not None:
        spec["responseCharset"] = response_charset
    else:
        spec.pop("responseCharset", None)

    search = spec["search"]
    search["method"] = method
    search["charset"] = charset
    if search_response_charset is not None:
        search["responseCharset"] = search_response_charset
    else:
        search.pop("responseCharset", None)

    if search_origin is not None:
        search["allowedOrigin"] = search_origin
    else:
        search.pop("allowedOrigin", None)

    target_origin = search_origin or base_origin
    if method == "POST":
        search["urlTemplate"] = url_template or f"{target_origin}/post_search.php"
        search["formFields"] = (
            form_fields
            if form_fields is not None
            else [
                {"name": "searchkey", "value": "{keyword}"},
                {"name": "type", "value": "articlename"},
            ]
        )
    else:
        search["urlTemplate"] = url_template or f"{target_origin}/s.php?q={{keyword}}"
        search.pop("formFields", None)

    return spec


def _count_snapshot_files(data_dir: Path) -> int:
    snaps = data_dir / "snapshots"
    if not snaps.exists():
        return 0
    return sum(1 for p in snaps.rglob("*") if p.is_file())


# ---------------------------------------------------------------------------
# 1. Declarative search requests, backward compatibility & pinpoint validation
# ---------------------------------------------------------------------------


def test_r4_b1_01_sourcespec_declarative_validation_and_backward_compat() -> None:
    # 1a. Existing v1 spec parity & unchanged canonical SHA-256
    valid_raw = _load_fixture_spec("valid_novel_v1.json")
    val = validate_source(valid_raw)
    assert val.valid and val.spec is not None
    spec = val.spec

    assert spec.search.method == "GET"
    assert spec.search.charset == "utf-8"
    assert spec.search.responseCharset is None
    assert spec.search.allowedOrigin is None
    assert spec.search.formFields is None
    assert spec.responseCharset is None
    assert spec.effective_search_origin() == "https://fixture.example.test"
    assert spec.search_allowed_origins() == ("https://fixture.example.test",)
    assert spec.stage_allowed_origins("search") == ("https://fixture.example.test",)
    assert spec.stage_allowed_origins("detail") == ("https://fixture.example.test",)
    assert spec.effective_search_request_charset() == "utf-8"
    assert spec.effective_response_charset("search") == "utf-8"
    assert spec.effective_response_charset("detail") == "utf-8"
    assert spec.search_keyword_target() == {"location": "query", "paramName": "q"}
    assert _canonical_spec_sha256(spec) == EXPECTED_VALID_NOVEL_V1_SHA256

    # 1b. Cross-origin POST+GBK request rendering & explicit search_keyword_target()
    post_gbk_raw = _build_batch1_same_page_spec(
        base_origin="https://book.example.test",
        search_origin="https://SEARCH.Example.Test:443",  # tests lowercase & default :443 normalization
        method="POST",
        charset="gbk",
        response_charset="gbk",
        search_response_charset="gbk",
        url_template="https://search.example.test/modules/article/search.php",
    )
    post_val = validate_source(post_gbk_raw)
    assert post_val.valid and post_val.spec is not None
    post_spec = post_val.spec
    assert post_spec.search.allowedOrigin == "https://search.example.test"
    assert post_spec.effective_search_origin() == "https://search.example.test"
    assert post_spec.search_allowed_origins() == ("https://search.example.test", "https://book.example.test")
    assert post_spec.stage_allowed_origins("search") == ("https://search.example.test", "https://book.example.test")
    for st in ("detail", "toc", "content", "explore"):
        assert post_spec.stage_allowed_origins(st) == ("https://book.example.test",)
    assert post_spec.search_keyword_target() == {"location": "form", "fieldName": "searchkey"}

    rendered = render_search_request(post_spec, "星海")
    assert rendered.method == "POST"
    assert rendered.url == "https://search.example.test/modules/article/search.php"
    assert rendered.headers == {"Content-Type": "application/x-www-form-urlencoded"}
    assert rendered.body_bytes == b"searchkey=%D0%C7%BA%A3&type=articlename"
    assert rendered.body_text == "searchkey=%D0%C7%BA%A3&type=articlename"
    assert rendered.body_sha256 == hashlib.sha256(rendered.body_bytes).hexdigest()
    assert rendered.request_charset == "gbk"
    assert rendered.response_charset == "gbk"
    assert rendered.keyword_target == {"location": "form", "fieldName": "searchkey"}
    summary_dict = rendered.to_summary_dict()
    assert summary_dict["method"] == "POST"
    assert summary_dict["bodyText"] == "searchkey=%D0%C7%BA%A3&type=articlename"
    assert summary_dict["keywordTarget"] == {"location": "form", "fieldName": "searchkey"}

    # 1c. GET+GBK rendering
    assert render_search_url("https://search.example.test/s?q={keyword}", "星海", charset="gbk") == (
        "https://search.example.test/s?q=%D0%C7%BA%A3"
    )

    # 1d. Pinpoint fieldPath negative validations
    # (i) GET with formFields
    c_get_form = json.loads(json.dumps(valid_raw))
    c_get_form["search"]["formFields"] = [{"name": "q", "value": "{keyword}"}]
    r = validate_source(c_get_form)
    assert not r.valid
    assert any(d.code == "FORM_FIELDS_FORBIDDEN_FOR_GET" and d.fieldPath == "search.formFields" for d in r.diagnostics)

    # (ii) POST with {keyword} in urlTemplate
    c_post_kw_url = json.loads(json.dumps(post_gbk_raw))
    c_post_kw_url["search"]["urlTemplate"] = "https://search.example.test/search.php?q={keyword}"
    r = validate_source(c_post_kw_url)
    assert not r.valid
    assert any(d.code == "KEYWORD_IN_POST_URL_FORBIDDEN" and d.fieldPath == "search.urlTemplate" for d in r.diagnostics)

    # (iii) POST missing formFields
    c_post_no_form = json.loads(json.dumps(post_gbk_raw))
    del c_post_no_form["search"]["formFields"]
    r = validate_source(c_post_no_form)
    assert not r.valid
    assert any(d.code == "MISSING_POST_FORM_FIELDS" and d.fieldPath == "search.formFields" for d in r.diagnostics)

    # (iv) POST {keyword} in form field name
    c_post_kw_name = json.loads(json.dumps(post_gbk_raw))
    c_post_kw_name["search"]["formFields"] = [{"name": "k_{keyword}", "value": "x"}]
    r = validate_source(c_post_kw_name)
    assert not r.valid
    assert any(
        d.code == "KEYWORD_IN_FORM_FIELD_NAME_FORBIDDEN" and d.fieldPath == "search.formFields[0].name"
        for d in r.diagnostics
    )

    # (v) POST 0 occurrences of {keyword}
    c_post_zero = json.loads(json.dumps(post_gbk_raw))
    c_post_zero["search"]["formFields"] = [{"name": "searchkey", "value": "fixed"}]
    r = validate_source(c_post_zero)
    assert not r.valid
    assert any(d.code == "INVALID_POST_KEYWORD_TEMPLATE" and d.fieldPath == "search.formFields" for d in r.diagnostics)

    # (vi) POST 2 occurrences of {keyword}
    c_post_two = json.loads(json.dumps(post_gbk_raw))
    c_post_two["search"]["formFields"] = [
        {"name": "k1", "value": "{keyword}"},
        {"name": "k2", "value": "{keyword}"},
    ]
    r = validate_source(c_post_two)
    assert not r.valid
    assert any(d.code == "INVALID_POST_KEYWORD_TEMPLATE" and d.fieldPath == "search.formFields" for d in r.diagnostics)

    # (vii) Invalid allowedOrigin (http://, path, query, userinfo)
    for bad_origin, expected_code in (
        ("http://search.example.test", "INVALID_ALLOWED_ORIGIN"),
        ("https://search.example.test/path", "INVALID_ALLOWED_ORIGIN"),
        ("https://search.example.test?a=1", "INVALID_ALLOWED_ORIGIN"),
        ("https://user:pass@search.example.test", "URL_USERINFO_FORBIDDEN"),
        ("not-a-url", "INVALID_ALLOWED_ORIGIN"),
    ):
        c_bad_orig = json.loads(json.dumps(post_gbk_raw))
        c_bad_orig["search"]["allowedOrigin"] = bad_origin
        r = validate_source(c_bad_orig)
        assert not r.valid, f"Expected invalid allowedOrigin for {bad_origin}"
        assert any(
            d.code == expected_code and d.fieldPath == "search.allowedOrigin" for d in r.diagnostics
        ), f"Unexpected diagnostics for {bad_origin}: {r.diagnostics}"

    # (viii) Undeclared cross-origin urlTemplate
    c_undeclared = json.loads(json.dumps(valid_raw))
    c_undeclared["search"]["urlTemplate"] = "https://other.example.test/search?q={keyword}"
    r = validate_source(c_undeclared)
    assert not r.valid
    assert any(d.code == "CROSS_ORIGIN_SEARCH_URL" and d.fieldPath == "search.urlTemplate" for d in r.diagnostics)

    # (ix) Unencodable static GBK formField value
    c_bad_static_gbk = json.loads(json.dumps(post_gbk_raw))
    c_bad_static_gbk["search"]["formFields"] = [
        {"name": "searchkey", "value": "{keyword}"},
        {"name": "tag", "value": "🚀"},
    ]
    r = validate_source(c_bad_static_gbk)
    assert not r.valid
    assert any(
        d.code == "FORM_FIELD_CHARSET_UNENCODABLE" and d.fieldPath == "search.formFields[1].value"
        for d in r.diagnostics
    )

    # (x) Unencodable GBK keyword at render & chain execution time
    with pytest.raises(SearchRequestRenderError) as exc_kw:
        render_search_request(post_spec, "星海🚀")
    assert exc_kw.value.code == "SEARCH_KEYWORD_ENCODING_FAILED"
    assert exc_kw.value.field_path == "search.charset"

    with pytest.raises(SearchRequestRenderError) as exc_url_kw:
        render_search_url("https://search.example.test/s?q={keyword}", "星海🚀", charset="gbk")
    assert exc_url_kw.value.code == "SEARCH_KEYWORD_ENCODING_FAILED"

    chain_bad_kw = runner.test_chain_by_stage(
        post_spec,
        samples_by_stage={
            "search": PageSample(
                pageUrl="https://search.example.test/modules/article/search.php",
                stage="search",
                html=_make_search_html("https://book.example.test/book/1001.html"),
            ),
        },
        keyword="星海🚀",
    )
    assert not chain_bad_kw.ok
    assert any(
        d.code == "SEARCH_KEYWORD_ENCODING_FAILED" and d.fieldPath == "search.charset"
        for d in chain_bad_kw.diagnostics
    )

    # 1e. Heuristics preserves cross-origin POST+GBK & responseCharset without breaking search urlTemplate
    heur_out = suggest_full_spec(
        {
            "search": PageSample(
                pageUrl="https://search.example.test/modules/article/search.php",
                stage="search",
                html=_make_search_html("https://book.example.test/book/1001.html"),
            ),
            "detail": PageSample(
                pageUrl="https://book.example.test/book/1001.html",
                stage="detail",
                html=_make_gbk_detail_and_toc_html(),
            ),
            "toc": PageSample(
                pageUrl="https://book.example.test/book/1001.html",
                stage="toc",
                html=_make_gbk_detail_and_toc_html(),
            ),
            "content": PageSample(
                pageUrl="https://book.example.test/book/1001/ch-1.html",
                stage="content",
                html=_make_gbk_chapter_html(),
            ),
        },
        base_url="https://book.example.test",
        name="跨站GBK启发测试",
        spec_id=post_gbk_raw["id"],
        base_spec=post_gbk_raw,
    )
    heur_spec = heur_out["candidateSpec"]
    assert heur_out["schemaValid"] is True
    assert heur_spec["responseCharset"] == "gbk"
    assert heur_spec["search"]["method"] == "POST"
    assert heur_spec["search"]["charset"] == "gbk"
    assert heur_spec["search"]["responseCharset"] == "gbk"
    assert heur_spec["search"]["allowedOrigin"] == "https://search.example.test"
    assert heur_spec["search"]["urlTemplate"] == "https://search.example.test/modules/article/search.php"
    assert heur_spec["search"]["formFields"] == [
        {"name": "searchkey", "value": "{keyword}"},
        {"name": "type", "value": "articlename"},
    ]


# ---------------------------------------------------------------------------
# 2. Controlled HTTPS wire-level GET+GBK, POST+GBK, redirects & link resolution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r4_b1_02_wire_level_cross_origin_get_post_gbk_and_redirects(tmp_path: Path) -> None:
    with run_controlled_batch1_https_servers(tmp_path) as env:
        base_origin = env["base_origin"]
        search_origin = env["search_origin"]
        logs = env["logs"]
        fetcher = HttpFetcher(
            env["policy"],
            max_bytes=512 * 1024,
            timeout_seconds=5.0,
            tls_verify=env["ca_ctx"],
        )

        # 2a. Cross-origin GET+GBK wire check + GBK decoding (0 mojibake)
        get_spec = validate_source(
            _build_batch1_same_page_spec(
                base_origin=base_origin,
                search_origin=search_origin,
                method="GET",
                charset="gbk",
                response_charset="gbk",
                search_response_charset="gbk",
                url_template=f"{search_origin}/s.php?q={{keyword}}",
            )
        ).spec
        assert get_spec is not None
        get_req = render_search_request(get_spec, "星海")
        logs["search"].clear()
        get_res = await fetcher.fetch(
            get_req.url,
            method=get_req.method,
            headers=get_req.headers,
            response_encoding=get_req.response_charset,
            allowed_origins=get_req.allowed_origins,
        )
        assert get_res.status_code == 200
        assert get_res.decoded_charset == "gbk"
        assert get_res.replacement_count == 0
        assert "\ufffd" not in get_res.html
        assert "星海漫游指南" in get_res.html and "林远帆" in get_res.html

        assert len(logs["search"]) == 1
        wire_get = logs["search"][0]
        assert wire_get["method"] == "GET"
        assert wire_get["host"] == f"search.example.test:{env['search_port']}"
        assert wire_get["path"] == "/s.php?q=%D0%C7%BA%A3"

        # Verify stage extraction on decoded GET+GBK search HTML
        get_stage = runner.test_stage(
            get_spec,
            "search",
            PageSample(pageUrl=get_res.final_url, stage="search", html=get_res.html, encoding="gbk"),
        )
        assert get_stage.ok
        assert get_stage.extracted[0]["title"] == "星海漫游指南"
        assert get_stage.extracted[0]["bookUrl"] == f"{base_origin}/book/1001.html"

        # 2b. Cross-origin POST+GBK wire check + GBK decoding (0 mojibake)
        post_spec = validate_source(
            _build_batch1_same_page_spec(
                base_origin=base_origin,
                search_origin=search_origin,
                method="POST",
                charset="gbk",
                response_charset="gbk",
                search_response_charset="gbk",
                url_template=f"{search_origin}/post_search.php",
            )
        ).spec
        assert post_spec is not None
        post_req = render_search_request(post_spec, "星海")
        logs["search"].clear()
        post_res = await fetcher.fetch(
            post_req.url,
            method=post_req.method,
            body=post_req.body_bytes,
            headers=post_req.headers,
            response_encoding=post_req.response_charset,
            allowed_origins=post_req.allowed_origins,
        )
        assert post_res.status_code == 200
        assert post_res.decoded_charset == "gbk"
        assert post_res.replacement_count == 0
        assert "\ufffd" not in post_res.html
        assert "星海漫游指南" in post_res.html

        assert len(logs["search"]) == 1
        wire_post = logs["search"][0]
        assert wire_post["method"] == "POST"
        assert wire_post["host"] == f"search.example.test:{env['search_port']}"
        assert wire_post["headers"].get("content-type") == "application/x-www-form-urlencoded"
        assert wire_post["body"] == b"searchkey=%D0%C7%BA%A3&type=articlename"

        # 2c. POST redirect semantics on wire: 301/302/303 -> GET + drop body & Content-Type/Content-Length
        for code in (301, 302, 303):
            logs["search"].clear()
            logs["base"].clear()
            r_res = await fetcher.fetch(
                f"{search_origin}/post_{code}",
                method="POST",
                body=post_req.body_bytes,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                response_encoding="gbk",
                allowed_origins=post_spec.search_allowed_origins(),
            )
            assert r_res.status_code == 200
            assert r_res.final_url == f"{base_origin}/search-landed"
            assert len(logs["search"]) == 1 and logs["search"][0]["method"] == "POST"
            assert logs["search"][0]["body"] == b"searchkey=%D0%C7%BA%A3&type=articlename"
            assert len(logs["base"]) == 1
            hop2 = logs["base"][0]
            assert hop2["method"] == "GET", f"HTTP {code} must switch POST -> GET"
            assert hop2["body"] == b""
            assert "content-type" not in hop2["headers"]
            assert "content-length" not in hop2["headers"]
            assert len(r_res.observed_redirects) == 1
            assert r_res.observed_redirects[0]["status"] == code
            assert r_res.observed_redirects[0]["fromMethod"] == "POST"
            assert r_res.observed_redirects[0]["toMethod"] == "GET"
            assert r_res.observed_redirects[0]["bodyPreserved"] is False

        # 2d. POST redirect semantics on wire: 307/308 -> preserve POST + raw GBK body + Content-Type
        for code in (307, 308):
            logs["search"].clear()
            r_res = await fetcher.fetch(
                f"{search_origin}/post_{code}",
                method="POST",
                body=post_req.body_bytes,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                response_encoding="gbk",
                allowed_origins=post_spec.search_allowed_origins(),
            )
            assert r_res.status_code == 200
            assert r_res.final_url == f"{search_origin}/post_target.php"
            assert len(logs["search"]) == 2
            hop1, hop2 = logs["search"][0], logs["search"][1]
            assert hop1["method"] == "POST"
            assert hop2["method"] == "POST", f"HTTP {code} must preserve POST"
            assert hop2["body"] == b"searchkey=%D0%C7%BA%A3&type=articlename"
            assert hop2["headers"].get("content-type") == "application/x-www-form-urlencoded"
            assert len(r_res.observed_redirects) == 1
            assert r_res.observed_redirects[0]["status"] == code
            assert r_res.observed_redirects[0]["fromMethod"] == "POST"
            assert r_res.observed_redirects[0]["toMethod"] == "POST"
            assert r_res.observed_redirects[0]["bodyPreserved"] is True

        # 2e. Cross-origin relative link resolution rules:
        # (a) Relative /book/1001.html on search.allowedOrigin -> resolves to search.allowedOrigin -> FAILS CROSS_ORIGIN_URL
        rel_res = await fetcher.fetch(
            f"{search_origin}/post_rel_only.php",
            method="POST",
            body=post_req.body_bytes,
            headers=post_req.headers,
            response_encoding="gbk",
            allowed_origins=post_spec.search_allowed_origins(),
        )
        rel_stage = runner.test_stage(
            post_spec,
            "search",
            PageSample(pageUrl=rel_res.final_url, stage="search", html=rel_res.html),
        )
        assert not rel_stage.ok
        assert any(
            d.code == "CROSS_ORIGIN_URL" and d.fieldPath == "search.bookUrl" for d in rel_stage.diagnostics
        )

        # (b) 303 redirect from search.allowedOrigin -> baseUrl/search-landed with relative /book/1001.html
        #     resolves against actual final baseUrl response URL and PASSES 4-stage chain!
        redir_spec = validate_source(
            _build_batch1_same_page_spec(
                base_origin=base_origin,
                search_origin=search_origin,
                method="POST",
                charset="gbk",
                response_charset="gbk",
                search_response_charset="gbk",
                url_template=f"{search_origin}/post_303",
            )
        ).spec
        assert redir_spec is not None
        redir_req = render_search_request(redir_spec, "星海")
        redir_search = await fetcher.fetch(
            redir_req.url,
            method="POST",
            body=redir_req.body_bytes,
            headers=redir_req.headers,
            response_encoding="gbk",
            allowed_origins=redir_req.allowed_origins,
        )
        detail_res = await fetcher.fetch(
            f"{base_origin}/book/1001.html",
            response_encoding="gbk",
            allowed_origins=redir_spec.stage_allowed_origins("detail"),
        )
        content_res = await fetcher.fetch(
            f"{base_origin}/book/1001/ch-1.html",
            response_encoding="gbk",
            allowed_origins=redir_spec.stage_allowed_origins("content"),
        )
        chain_redir = runner.test_chain_by_stage(
            redir_spec,
            samples_by_stage={
                "search": PageSample(
                    pageUrl=redir_search.final_url,
                    requestedUrl=redir_req.url,
                    stage="search",
                    html=redir_search.html,
                    encoding="gbk",
                    requestMethod="POST",
                    requestBodySha256=redir_req.body_sha256,
                ),
                "detail": PageSample(pageUrl=detail_res.final_url, stage="detail", html=detail_res.html, encoding="gbk"),
                "toc": PageSample(pageUrl=detail_res.final_url, stage="toc", html=detail_res.html, encoding="gbk"),
                "content": PageSample(pageUrl=content_res.final_url, stage="content", html=content_res.html, encoding="gbk"),
            },
            keyword="星海",
        )
        assert chain_redir.ok, f"Redirected search chain failed: {chain_redir.diagnostics}"
        assert chain_redir.stages["search"].extracted[0]["bookUrl"] == f"{base_origin}/book/1001.html"
        assert chain_redir.stages["detail"].extracted["title"] == "星海漫游指南"
        assert chain_redir.stages["toc"].extracted[0]["title"] == "第一章 启航信号"
        assert "旧轨道灯塔" in chain_redir.stages["content"].extracted["body"]

        # Also test_chain() lookup via requestedUrl fallback
        chain_by_url = runner.test_chain(
            redir_spec,
            keyword="星海",
            samples_by_url={
                redir_search.final_url: PageSample(
                    pageUrl=redir_search.final_url,
                    requestedUrl=redir_req.url,
                    stage="search",
                    html=redir_search.html,
                    encoding="gbk",
                    requestMethod="POST",
                    requestBodySha256=redir_req.body_sha256,
                ),
                detail_res.final_url: PageSample(pageUrl=detail_res.final_url, stage="detail", html=detail_res.html, encoding="gbk"),
                content_res.final_url: PageSample(pageUrl=content_res.final_url, stage="content", html=content_res.html, encoding="gbk"),
            },
        )
        assert chain_by_url.ok

        # (c) Absolute baseUrl link on search.allowedOrigin passes search, while detail/toc/content strictly reject search.allowedOrigin
        abs_search_stage = runner.test_stage(
            post_spec,
            "search",
            PageSample(pageUrl=post_res.final_url, stage="search", html=post_res.html, encoding="gbk"),
        )
        assert abs_search_stage.ok
        for non_search_stage in ("detail", "toc", "content"):
            rej = runner.test_stage(
                post_spec,
                non_search_stage,
                PageSample(
                    pageUrl=f"{search_origin}/book/1001.html",
                    stage=non_search_stage,
                    html=_make_gbk_detail_and_toc_html(),
                ),
            )
            assert not rej.ok
            assert any(d.code == "CROSS_ORIGIN_SAMPLE" for d in rej.diagnostics)

        # 2f. Playwright fetcher rejects POST explicitly (422 PLAYWRIGHT_POST_UNSUPPORTED)
        profile_mgr = DedicatedProfileManager(tmp_path / "pw-post-check", browser_channel="chrome")
        dyn_fetcher = DynamicBrowserFetcher(env["policy"], profile_mgr, max_bytes=64 * 1024, timeout_seconds=3.0)
        with pytest.raises(EngineAppError) as exc_pw_post:
            await dyn_fetcher.fetch(
                f"{search_origin}/post_search.php",
                profile_id="pw-post-profile",
                method="POST",
            )
        assert exc_pw_post.value.status_code == 422
        assert exc_pw_post.value.code == "PLAYWRIGHT_POST_UNSUPPORTED"


# ---------------------------------------------------------------------------
# 3. Acquisition security boundaries & zero snapshots written on failure
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r4_b1_03_acquisition_security_boundaries_zero_snapshots_on_failure(tmp_path: Path) -> None:
    with run_controlled_batch1_https_servers(tmp_path) as env:
        base_origin = env["base_origin"]
        search_origin = env["search_origin"]
        evil_origin = env["evil_origin"]
        logs = env["logs"]

        data_dir = tmp_path / "sec-engine-data"
        port = find_free_port()
        app = create_app(
            EngineConfig(
                host="127.0.0.1",
                port=port,
                data_dir=data_dir,
                runtime_mode="controlled_test",
            )
        )
        app.state.workbench_service._http_fetcher.policy = env["policy"]
        app.state.workbench_service._http_fetcher._cached_ssl_context = env["ca_ctx"]
        same_origin = f"http://127.0.0.1:{port}"

        initial_spec = _build_batch1_same_page_spec(
            base_origin=base_origin,
            search_origin=search_origin,
            method="POST",
            charset="gbk",
            response_charset="gbk",
            search_response_charset="gbk",
            url_template=f"{search_origin}/post_search.php",
        )

        with run_uvicorn_server(app, host="127.0.0.1", port=port):
            async with httpx.AsyncClient(base_url=same_origin) as client:
                sess = await client.post("/api/v1/system/local-session", headers={"Origin": same_origin})
                headers = {"Origin": same_origin, "Authorization": f"Bearer {sess.json()['token']}"}

                proj = (
                    await client.post(
                        "/api/v1/projects",
                        headers=headers,
                        json={"name": "安全边界验证站", "baseUrl": base_origin, "initialSpec": initial_spec},
                    )
                ).json()
                pid = proj["project"]["projectId"]
                wid = proj["project"]["websiteId"]

                def _db_state() -> tuple[int, int]:
                    with app.state.session_factory() as s:
                        snap_cnt = int(s.scalar(select(func.count()).select_from(PageSnapshot)) or 0)
                    return snap_cnt, _count_snapshot_files(data_dir)

                async def _assert_no_side_effects(expected_rev: int, expected_bindings: dict[str, Any]) -> None:
                    snap_cnt, file_cnt = _db_state()
                    assert snap_cnt == 0, f"Expected 0 PageSnapshot rows, got {snap_cnt}"
                    assert file_cnt == 0, f"Expected 0 snapshot files on disk, got {file_cnt}"
                    assert len(logs["evil"]) == 0, f"Blocked evil server must receive 0 requests, got {logs['evil']}"
                    detail = (await client.get(f"/api/v1/projects/{pid}", headers=headers)).json()
                    assert detail["project"]["revision"] == expected_rev
                    assert detail["stageSnapshots"] == expected_bindings

                rev0 = proj["project"]["revision"]
                await _assert_no_side_effects(rev0, {})

                # Boundary 1: Undeclared cross-origin target on search stage -> 403 DISALLOWED_TARGET_ORIGIN
                r1 = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={"stage": "search", "mode": "http", "pageUrl": f"{evil_origin}/s"},
                )
                assert r1.status_code == 403
                assert r1.json()["error"]["code"] == "DISALLOWED_TARGET_ORIGIN"
                await _assert_no_side_effects(rev0, {})

                # Boundary 2: Redirect from declared search origin to undeclared 3rd origin -> 403 DISALLOWED_REDIRECT_ORIGIN
                redir_evil_spec = json.loads(json.dumps(initial_spec))
                redir_evil_spec["search"]["urlTemplate"] = f"{search_origin}/post_redir_evil"
                r2 = await client.post(
                    f"/api/v1/websites/{wid}/capture/search",
                    headers=headers,
                    json={"keyword": "星海", "mode": "http", "spec": redir_evil_spec},
                )
                assert r2.status_code == 403
                assert r2.json()["error"]["code"] == "DISALLOWED_REDIRECT_ORIGIN"
                await _assert_no_side_effects(rev0, {})

                # Boundary 3: Redirect from declared search origin to private IP -> 403 DISALLOWED_TARGET_ADDRESS
                # Note: TargetUrlPolicy rejects literal 169.254.169.254 (non-public address) or redirect origin
                redir_priv_spec = json.loads(json.dumps(initial_spec))
                redir_priv_spec["search"]["urlTemplate"] = f"{search_origin}/post_redir_private"
                r3 = await client.post(
                    f"/api/v1/websites/{wid}/capture/search",
                    headers=headers,
                    json={"keyword": "星海", "mode": "http", "spec": redir_priv_spec},
                )
                assert r3.status_code == 403
                assert r3.json()["error"]["code"] in ("DISALLOWED_TARGET_ADDRESS", "DISALLOWED_REDIRECT_ORIGIN")
                # Also verify direct HttpFetcher redirect to private IP when origin check passes -> DISALLOWED_TARGET_ADDRESS
                with pytest.raises(EngineAppError) as exc_priv:
                    await app.state.workbench_service._http_fetcher.fetch(
                        f"{search_origin}/redir-private",
                        allowed_origins={search_origin, "http://169.254.169.254"},
                    )
                assert exc_priv.value.status_code == 403
                assert exc_priv.value.code == "DISALLOWED_TARGET_ADDRESS"
                await _assert_no_side_effects(rev0, {})

                # Boundary 4: detail / toc / content fetching declared search.allowedOrigin -> 403 DISALLOWED_TARGET_ORIGIN
                logs["search"].clear()
                for st in ("detail", "toc", "content"):
                    r4 = await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={"stage": st, "mode": "http", "pageUrl": f"{search_origin}/book/1001.html"},
                    )
                    assert r4.status_code == 403, f"Expected 403 for {st} fetching search.allowedOrigin, got {r4.status_code}"
                    assert r4.json()["error"]["code"] == "DISALLOWED_TARGET_ORIGIN"
                    await _assert_no_side_effects(rev0, {})
                assert len(logs["search"]) == 0, "search_origin must receive 0 requests when blocked for detail/toc/content"


# ---------------------------------------------------------------------------
# 4. Full API loop, immutable history replay & community submission gates
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r4_b1_04_full_api_loop_immutable_replay_and_submission_gates(tmp_path: Path) -> None:
    with run_controlled_batch1_https_servers(tmp_path) as env:
        base_origin = env["base_origin"]
        search_origin = env["search_origin"]

        data_dir = tmp_path / "full-loop-data"
        port = find_free_port()
        app = create_app(
            EngineConfig(
                host="127.0.0.1",
                port=port,
                data_dir=data_dir,
                runtime_mode="controlled_test",
            )
        )
        app.state.workbench_service._http_fetcher.policy = env["policy"]
        app.state.workbench_service._http_fetcher._cached_ssl_context = env["ca_ctx"]
        same_origin = f"http://127.0.0.1:{port}"

        post_redir_spec = _build_batch1_same_page_spec(
            base_origin=base_origin,
            search_origin=search_origin,
            method="POST",
            charset="gbk",
            response_charset="gbk",
            search_response_charset="gbk",
            url_template=f"{search_origin}/post_303",
        )

        with run_uvicorn_server(app, host="127.0.0.1", port=port):
            async with httpx.AsyncClient(base_url=same_origin) as client:
                sess = await client.post("/api/v1/system/local-session", headers={"Origin": same_origin})
                headers = {"Origin": same_origin, "Authorization": f"Bearer {sess.json()['token']}"}

                # 1. Create project with cross-origin POST+GBK spec
                proj = (
                    await client.post(
                        "/api/v1/projects",
                        headers=headers,
                        json={"name": "跨站POST-GBK闭环站", "baseUrl": base_origin, "initialSpec": post_redir_spec},
                    )
                ).json()
                pid = proj["project"]["projectId"]
                wid = proj["project"]["websiteId"]
                sid = proj["project"]["sourceId"]
                rev = proj["project"]["revision"]

                # 2. Capture search via /capture/search (POST+GBK with 303 redirect to base_origin)
                expected_body_sha = hashlib.sha256(b"searchkey=%D0%C7%BA%A3&type=articlename").hexdigest()
                cap_s = await client.post(
                    f"/api/v1/websites/{wid}/capture/search",
                    headers=headers,
                    json={"keyword": "星海", "mode": "http", "expectedRevision": rev},
                )
                assert cap_s.status_code == 200, cap_s.text
                cap_s_data = cap_s.json()
                assert cap_s_data["decodedCharset"] == "gbk"
                assert cap_s_data["searchRequest"]["method"] == "POST"
                assert cap_s_data["searchRequest"]["bodyText"] == "searchkey=%D0%C7%BA%A3&type=articlename"
                assert cap_s_data["snapshot"]["pageUrl"] == f"{base_origin}/search-landed"
                assert cap_s_data["snapshot"]["requestedUrl"] == f"{search_origin}/post_303"
                assert cap_s_data["snapshot"]["encoding"] == "utf-8"  # Canonical UTF-8 storage
                assert cap_s_data["snapshot"]["requestMethod"] == "POST"
                assert cap_s_data["snapshot"]["requestBodySha256"] == expected_body_sha
                obs_redirs = cap_s_data["snapshot"]["observedRedirects"]
                assert isinstance(obs_redirs, list) and len(obs_redirs) == 1
                assert obs_redirs[0]["fromOrigin"] == search_origin
                assert obs_redirs[0]["toOrigin"] == base_origin
                assert obs_redirs[0]["status"] == 303
                assert obs_redirs[0]["fromMethod"] == "POST"
                assert obs_redirs[0]["toMethod"] == "GET"
                assert obs_redirs[0]["bodyPreserved"] is False
                # Origin-only sanitization: zero path/query leaked
                assert "/post_303" not in json.dumps(obs_redirs)
                assert "/search-landed" not in json.dumps(obs_redirs)
                rev = cap_s_data["projectRevision"]

                # 3. Capture GBK detail, toc, and content (inheriting site responseCharset='gbk')
                for st, url in (
                    ("detail", f"{base_origin}/book/1001.html"),
                    ("toc", f"{base_origin}/book/1001.html"),
                    ("content", f"{base_origin}/book/1001/ch-1.html"),
                ):
                    cap = await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={"stage": st, "mode": "http", "pageUrl": url, "expectedRevision": rev},
                    )
                    assert cap.status_code == 200, cap.text
                    assert cap.json()["decodedCharset"] == "gbk"
                    rev = cap.json()["projectRevision"]

                # 4. Draft 4-stage chain test: captured "星海" passes, mismatched "灯塔" fails SEARCH_REQUEST_BODY_MISMATCH
                draft_mismatch = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid, "keyword": "灯塔"},
                )
                assert draft_mismatch.status_code == 200, draft_mismatch.text
                dm_data = draft_mismatch.json()
                assert dm_data["ok"] is False
                assert dm_data["stageStatuses"]["search"] == "FAILED"
                assert "search" not in dm_data["verifiedStages"]
                assert any(
                    d["code"] == "SEARCH_REQUEST_BODY_MISMATCH" and d["fieldPath"] == "search.formFields"
                    for d in dm_data["diagnostics"]
                )

                draft_run = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={
                        "projectId": pid,
                        "keyword": "星海",
                        "assertions": {
                            "expectedBookTitle": "星海漫游指南",
                            "expectedFirstChapterTitle": "第一章 启航信号",
                            "expectedContentSnippet": "旧轨道灯塔",
                        },
                    },
                )
                assert draft_run.status_code == 200, draft_run.text
                draft_run_data = draft_run.json()
                assert draft_run_data["ok"] is True
                assert draft_run_data["renderedSearchRequest"]["method"] == "POST"
                assert draft_run_data["renderedSearchRequest"]["requestCharset"] == "gbk"
                assert draft_run_data["renderedSearchRequest"]["bodyText"] == "searchkey=%D0%C7%BA%A3&type=articlename"
                assert draft_run_data["stages"]["search"]["sampleSummary"]["pageUrl"] == f"{base_origin}/search-landed"
                assert draft_run_data["sampleRefs"]["search"]["requestedUrl"] == f"{search_origin}/post_303"
                assert draft_run_data["sampleRefs"]["search"]["requestMethod"] == "POST"
                assert draft_run_data["sampleRefs"]["search"]["requestBodySha256"] == expected_body_sha
                assert draft_run_data["sampleRefs"]["search"]["observedRedirects"] == obs_redirs

                # 5. Save formal v1 and run formal v1 chain test
                v1_resp = await client.post(
                    f"/api/v1/sources/{sid}/versions",
                    headers=headers,
                    json={"expectedRevision": rev, "origin": "manual", "changeSummary": "跨站 POST+GBK 正式版 v1"},
                )
                assert v1_resp.status_code == 201, v1_resp.text
                v1_id = v1_resp.json()["versionId"]
                assert v1_resp.json()["sampleRefs"]["search"]["requestMethod"] == "POST"
                assert v1_resp.json()["sampleRefs"]["search"]["requestBodySha256"] == expected_body_sha
                assert v1_resp.json()["sampleRefs"]["search"]["observedRedirects"] == obs_redirs
                rev = (await client.get(f"/api/v1/projects/{pid}", headers=headers)).json()["project"]["revision"]

                # Unverified formal v1 (not yet tested with ruleSetId=v1_id) must be blocked for community submission
                sub_base_req = {
                    "versionId": v1_id,
                    "entryId": "r4-b1-post-gbk-novel",
                    "revision": 1,
                    "displayName": "跨站POST-GBK示例源",
                    "contributor": "qa-verifier",
                    "license": "MIT",
                    "changeSummary": "验证跨站 POST+GBK 发布资格",
                    "originType": "controlled-fixture",
                    "targets": [
                        {"adapterId": "code-novel-reader", "targetVersion": "0.7.4", "evidenceType": "controlled-fixture"},
                    ],
                }
                prev_untested = await client.post(
                    f"/api/v1/sources/{sid}/submission-package/preview",
                    headers=headers,
                    json=sub_base_req,
                )
                assert prev_untested.status_code == 200
                assert prev_untested.json()["eligible"] is False
                gen_untested = await client.post(
                    f"/api/v1/sources/{sid}/submission-package",
                    headers=headers,
                    json={**sub_base_req, "userConfirmedPublicFields": True},
                )
                assert gen_untested.status_code == 422

                # Run formal v1 chain test -> PASS for "星海", FAIL for "灯塔"
                v1_mismatch = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid, "ruleSetId": v1_id, "keyword": "灯塔"},
                )
                assert v1_mismatch.status_code == 200 and v1_mismatch.json()["ok"] is False
                assert any(
                    d["code"] == "SEARCH_REQUEST_BODY_MISMATCH" and d["fieldPath"] == "search.formFields"
                    for d in v1_mismatch.json()["diagnostics"]
                )

                v1_run = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid, "ruleSetId": v1_id, "keyword": "星海"},
                )
                assert v1_run.status_code == 200 and v1_run.json()["ok"] is True

                # 6. Mutate draftSpec (switch to GET+UTF-8+same-origin + broken selector) AND overwrite draft snapshots
                broken_draft = _build_batch1_same_page_spec(
                    base_origin=base_origin,
                    search_origin=None,
                    method="GET",
                    charset="utf-8",
                    response_charset=None,
                    search_response_charset=None,
                    url_template=f"{base_origin}/search-base-get?q={{keyword}}",
                )
                broken_draft["detail"]["title"]["selector"] = ".nonexistent-broken-title"
                upd = await client.patch(
                    f"/api/v1/projects/{pid}",
                    headers=headers,
                    json={"draftSpec": broken_draft, "expectedRevision": rev},
                )
                assert upd.status_code == 200, upd.text
                rev = upd.json()["project"]["revision"]

                # Overwrite draft search snapshot with broken HTML
                cap_broken = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={
                        "stage": "search",
                        "mode": "manual",
                        "pageUrl": f"{base_origin}/search-base-get?q=%E6%98%9F%E6%B5%B7",
                        "html": "<html><body><div>broken draft html</div></body></html>",
                        "expectedRevision": rev,
                    },
                )
                assert cap_broken.status_code == 200
                rev = cap_broken.json()["projectRevision"]

                # Confirm draft now fails
                draft_fail = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid, "keyword": "星海"},
                )
                assert draft_fail.status_code == 200 and draft_fail.json()["ok"] is False

                # 7. Replay immutable formal v1 -> MUST read v1 POST+GBK request rules & v1 bound evidence and PASS for "星海", FAIL for "灯塔"!
                replay_v1_mismatch = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid, "ruleSetId": v1_id, "keyword": "灯塔"},
                )
                assert replay_v1_mismatch.status_code == 200 and replay_v1_mismatch.json()["ok"] is False
                assert any(
                    d["code"] == "SEARCH_REQUEST_BODY_MISMATCH" and d["fieldPath"] == "search.formFields"
                    for d in replay_v1_mismatch.json()["diagnostics"]
                )

                replay_v1 = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid, "ruleSetId": v1_id, "keyword": "星海"},
                )
                assert replay_v1.status_code == 200, replay_v1.text
                replay_data = replay_v1.json()
                assert replay_data["ok"] is True
                assert replay_data["targetKind"] == "version"
                assert replay_data["renderedSearchRequest"]["method"] == "POST"
                assert replay_data["renderedSearchRequest"]["requestCharset"] == "gbk"
                assert replay_data["renderedSearchRequest"]["url"] == f"{search_origin}/post_303"
                assert replay_data["renderedSearchRequest"]["bodyText"] == "searchkey=%D0%C7%BA%A3&type=articlename"
                assert replay_data["sampleRefs"]["search"]["requestedUrl"] == f"{search_origin}/post_303"
                assert replay_data["sampleRefs"]["search"]["pageUrl"] == f"{base_origin}/search-landed"
                assert replay_data["sampleRefs"]["search"]["requestMethod"] == "POST"
                assert replay_data["sampleRefs"]["search"]["requestBodySha256"] == expected_body_sha
                assert replay_data["sampleRefs"]["search"]["observedRedirects"] == obs_redirs

                # 8. Community submission preview for verified v1 (POST+GBK): eligible for code-novel-reader, REJECTED for legado-3!
                prev_v1 = await client.post(
                    f"/api/v1/sources/{sid}/submission-package/preview",
                    headers=headers,
                    json=sub_base_req,
                )
                assert prev_v1.status_code == 200, prev_v1.text
                prev_v1_data = prev_v1.json()
                assert prev_v1_data["eligible"] is True, prev_v1_data["diagnostics"]
                pub_fields = {item["fieldPath"]: item["valueSummary"] for item in prev_v1_data["publicFields"]}
                assert pub_fields.get("source.search.method") == "POST"
                assert pub_fields.get("source.search.charset") == "gbk"
                assert pub_fields.get("source.search.allowedOrigin") == search_origin
                assert pub_fields.get("source.search.responseCharset") == "gbk"
                assert pub_fields.get("source.responseCharset") == "gbk"
                manifest_te = prev_v1_data["manifest"]["testEvidence"]
                assert manifest_te["searchRequestMethod"] == "POST"
                assert manifest_te["searchRequestBodySha256"] == expected_body_sha
                assert manifest_te["searchObservedRedirects"] == obs_redirs

                # Legado-3 target on POST+GBK v1 -> now eligible (submission preview only surfaces blocking errors)
                prev_v1_leg = await client.post(
                    f"/api/v1/sources/{sid}/submission-package/preview",
                    headers=headers,
                    json={
                        **sub_base_req,
                        "targets": [
                            {"adapterId": "legado-3", "targetVersion": "3.26101819", "evidenceType": "controlled-fixture"}
                        ],
                    },
                )
                assert prev_v1_leg.status_code == 200
                assert prev_v1_leg.json()["eligible"] is True
                assert not any(
                    d["code"] == "ADAPTER_LEGADO_POST_FORM_UNSUPPORTED"
                    for d in prev_v1_leg.json()["diagnostics"]
                )

                # Verify sqlite_exporter exports requestMethod, requestBodySha256 & observedRedirects in ProjectPackageV1
                cloud_api_root = str(REPO_ROOT / "apps" / "cloud-api")
                if cloud_api_root not in sys.path:
                    sys.path.insert(0, cloud_api_root)
                from cloud_api.sqlite_exporter import export_sqlite_to_package

                pkg_obj, exp_meta = export_sqlite_to_package(
                    sqlite_path=data_dir / "db" / "studio.db",
                    snapshots_dir=data_dir / "snapshots",
                    include_samples=True,
                )
                assert exp_meta["sourceSchemaRevision"] == "0015_toc_pagination"
                pkg_dict = pkg_obj.model_dump(mode="json")
                v1_search_pkg_sample = next(
                    s for s in pkg_dict["samples"] if s["stage"] == "search" and s.get("requestMethod") == "POST"
                )
                assert v1_search_pkg_sample["requestBodySha256"] == expected_body_sha
                assert v1_search_pkg_sample["observedRedirects"] == obs_redirs

                # 9. Formal v2 with cross-origin GET+GBK: eligible for legado-3, REJECTED for code-novel-reader!
                get_gbk_spec = _build_batch1_same_page_spec(
                    base_origin=base_origin,
                    search_origin=search_origin,
                    method="GET",
                    charset="gbk",
                    response_charset="gbk",
                    search_response_charset="gbk",
                    url_template=f"{search_origin}/s.php?q={{keyword}}",
                )
                upd2 = await client.patch(
                    f"/api/v1/projects/{pid}",
                    headers=headers,
                    json={"draftSpec": get_gbk_spec, "expectedRevision": rev},
                )
                assert upd2.status_code == 200, upd2.text
                rev = upd2.json()["project"]["revision"]

                cap_s2 = await client.post(
                    f"/api/v1/websites/{wid}/capture/search",
                    headers=headers,
                    json={"keyword": "星海", "mode": "http", "expectedRevision": rev},
                )
                assert cap_s2.status_code == 200, cap_s2.text
                rev = cap_s2.json()["projectRevision"]

                v2_resp = await client.post(
                    f"/api/v1/sources/{sid}/versions",
                    headers=headers,
                    json={"expectedRevision": rev, "origin": "manual", "changeSummary": "跨站 GET+GBK 正式版 v2"},
                )
                assert v2_resp.status_code == 201, v2_resp.text
                v2_id = v2_resp.json()["versionId"]

                v2_run = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid, "ruleSetId": v2_id, "keyword": "星海"},
                )
                assert v2_run.status_code == 200 and v2_run.json()["ok"] is True

                # Legado-3 only -> eligible=True
                prev_v2_leg = await client.post(
                    f"/api/v1/sources/{sid}/submission-package/preview",
                    headers=headers,
                    json={
                        **sub_base_req,
                        "versionId": v2_id,
                        "targets": [
                            {"adapterId": "legado-3", "targetVersion": "3.26101819", "evidenceType": "controlled-fixture"}
                        ],
                    },
                )
                assert prev_v2_leg.status_code == 200
                assert prev_v2_leg.json()["eligible"] is True, prev_v2_leg.json()["diagnostics"]

                # Code Novel Reader target on GET+GBK -> eligible=False & generate 422
                cnr_v2_payload = {
                    **sub_base_req,
                    "versionId": v2_id,
                    "targets": [
                        {"adapterId": "code-novel-reader", "targetVersion": "0.7.4", "evidenceType": "controlled-fixture"}
                    ],
                }
                prev_v2_cnr = await client.post(
                    f"/api/v1/sources/{sid}/submission-package/preview",
                    headers=headers,
                    json=cnr_v2_payload,
                )
                assert prev_v2_cnr.status_code == 200
                assert prev_v2_cnr.json()["eligible"] is False
                assert any(
                    d["code"] in ("ADAPTER_CNR_GET_CHARSET_UNSUPPORTED", "SUBMISSION_ADAPTER_INCOMPATIBLE")
                    for d in prev_v2_cnr.json()["diagnostics"]
                )
                gen_v2_cnr = await client.post(
                    f"/api/v1/sources/{sid}/submission-package",
                    headers=headers,
                    json={**cnr_v2_payload, "userConfirmedPublicFields": True},
                )
                assert gen_v2_cnr.status_code == 422


# ---------------------------------------------------------------------------
# 5. Adapter compatibility matrices & deterministic exports
# ---------------------------------------------------------------------------


def test_r4_b1_05_adapters_compatibility_and_deterministic_exports() -> None:
    registry = build_default_registry()
    legado = registry.get("legado-3")
    cnr = registry.get("code-novel-reader")
    assert isinstance(legado, Legado3Adapter)
    assert isinstance(cnr, CodeNovelReaderAdapter)

    # Capabilities matrix (Legado 3 now supports declarative GET and POST search with splice warning)
    leg_caps = legado.capabilities()
    assert leg_caps.httpMethods == ["GET", "POST"]
    assert leg_caps.charsets == ["utf-8", "gbk"]
    assert leg_caps.crossOriginSearch is True
    assert leg_caps.postFormSearch is True
    assert leg_caps.gbkGetRequestEncoding is True
    assert leg_caps.gbkPostRequestEncoding is True
    assert leg_caps.responseCharsetOverride is False

    cnr_caps = cnr.capabilities()
    assert cnr_caps.httpMethods == ["GET", "POST"]
    assert cnr_caps.charsets == ["utf-8", "gbk"]
    assert cnr_caps.crossOriginSearch is True
    assert cnr_caps.postFormSearch is True
    assert cnr_caps.gbkGetRequestEncoding is False
    assert cnr_caps.gbkPostRequestEncoding is True
    assert cnr_caps.responseCharsetOverride is False

    # Golden GET+UTF-8 byte-for-byte unchanged
    valid_v1_spec = validate_source(_load_fixture_spec("valid_novel_v1.json")).spec
    same_page_spec = validate_source(_load_fixture_spec("valid_novel_same_page_v1.json")).spec
    assert valid_v1_spec is not None and same_page_spec is not None

    golden_leg = (FIXTURES_DIR / "golden" / "legado-3-sample.json").read_text(encoding="utf-8")
    golden_cnr = (FIXTURES_DIR / "golden" / "code-novel-reader-sample.json").read_text(encoding="utf-8")
    assert legado.export(valid_v1_spec, "3.26101819").content == golden_leg
    assert cnr.export(same_page_spec, "0.7.4").content == golden_cnr
    assert cnr.check(same_page_spec, "0.7.4").verificationScope is None

    # --- Legado 3.26101819 GET+GBK positive export & POST blocking ---
    spec_get_gbk = validate_source(
        _build_batch1_same_page_spec(
            base_origin="https://book.example.test",
            search_origin="https://search.example.test",
            method="GET",
            charset="gbk",
            response_charset="gbk",
            search_response_charset="gbk",
            url_template="https://search.example.test/s.php?q={keyword}",
        )
    ).spec
    assert spec_get_gbk is not None
    leg_get_gbk_a = legado.export(spec_get_gbk, "3.26101819")
    leg_get_gbk_b = legado.export(spec_get_gbk, "3.26101819")
    assert leg_get_gbk_a.content == leg_get_gbk_b.content and leg_get_gbk_a.sha256 == leg_get_gbk_b.sha256
    leg_get_gbk_json = json.loads(leg_get_gbk_a.content)[0]
    assert leg_get_gbk_json["bookSourceUrl"] == "https://book.example.test"
    assert leg_get_gbk_json["searchUrl"] == 'https://search.example.test/s.php?q={{key}},{"charset":"gbk","type":"bin"}'
    assert {w.fieldPath for w in leg_get_gbk_a.warnings if w.code == "ADAPTER_LEGADO_RESPONSE_CHARSET_FALLBACK"} == {
        "search.responseCharset", "responseCharset",
    }

    # POST+UTF-8 and POST+GBK specs
    spec_post_utf8 = validate_source(
        _build_batch1_same_page_spec(
            base_origin="https://book.example.test",
            search_origin="https://search.example.test",
            method="POST",
            charset="utf-8",
            response_charset=None,
            search_response_charset=None,
            url_template="https://search.example.test/search.php",
        )
    ).spec
    spec_post_gbk = validate_source(
        _build_batch1_same_page_spec(
            base_origin="https://book.example.test",
            search_origin="https://search.example.test",
            method="POST",
            charset="gbk",
            response_charset="gbk",
            search_response_charset="gbk",
            url_template="https://search.example.test/modules/article/search.php",
        )
    ).spec
    assert spec_post_utf8 is not None and spec_post_gbk is not None

    # Legado 3.26101819 exports BOTH POST+UTF-8 and POST+GBK with ADAPTER_LEGADO_POST_KEYWORD_SPLICE_WARNING
    for post_sp, expect_gbk in ((spec_post_utf8, False), (spec_post_gbk, True)):
        chk_leg_post = legado.check(post_sp, "3.26101819")
        assert chk_leg_post.ok is True
        assert any(
            d.code == "ADAPTER_LEGADO_POST_KEYWORD_SPLICE_WARNING"
            and d.severity == "warning"
            and d.fieldPath == "search.method"
            for d in chk_leg_post.diagnostics
        )
        exported_post = legado.export(post_sp, "3.26101819")
        post_json = json.loads(exported_post.content)[0]
        assert '"method":"POST"' in post_json["searchUrl"]
        assert '"body":"searchkey={{key}}&type=articlename"' in post_json["searchUrl"]
        if expect_gbk:
            assert '"charset":"gbk"' in post_json["searchUrl"]
        else:
            assert '"charset":"gbk"' not in post_json["searchUrl"]
        assert any(
            w.code == "ADAPTER_LEGADO_POST_KEYWORD_SPLICE_WARNING"
            and w.fieldPath == "search.method"
            for w in exported_post.warnings
        )

    # Legado GET URL syntax conflict (,{ or {{ in search.urlTemplate) remains blocked
    url_syn_spec = validate_source(
        _build_batch1_same_page_spec(
            base_origin="https://book.example.test",
            search_origin="https://search.example.test",
            method="GET",
            charset="gbk",
            url_template="https://search.example.test/s,{opt}?q={keyword}",
        )
    ).spec
    assert url_syn_spec is not None
    chk_url_syn = legado.check(url_syn_spec, "3.26101819")
    assert not chk_url_syn.ok
    assert any(
        d.code == "ADAPTER_LEGADO_URL_SYNTAX_CONFLICT" and d.fieldPath == "search.urlTemplate"
        for d in chk_url_syn.diagnostics
    )

    # --- Code Novel Reader 0.7.4 positive exports & redirect evidence verificationScope (Issue #3) ---
    # 1. Missing redirect evidence (observedRedirects=None) -> passes static rule check with STATIC_RULE_ONLY_REDIRECT_UNVERIFIED + warning
    chk_cnr_unverified = cnr.check(spec_post_gbk, "0.7.4")
    assert chk_cnr_unverified.ok
    assert chk_cnr_unverified.verificationScope == "STATIC_RULE_ONLY_REDIRECT_UNVERIFIED"
    assert any(
        d.severity == "warning"
        and d.code == "ADAPTER_CNR_POST_REDIRECT_UNVERIFIED"
        and d.fieldPath == "search.urlTemplate"
        for d in chk_cnr_unverified.diagnostics
    )

    # 2. Direct 200 ([]), cross-origin 303 POST->GET, and same-origin 307/308 POST->POST -> OBSERVED_REDIRECTS_VERIFIED & ok=True
    for allowed_hops in (
        [],
        [
            {
                "fromOrigin": "https://search.example.test",
                "toOrigin": "https://book.example.test",
                "status": 303,
                "fromMethod": "POST",
                "toMethod": "GET",
                "bodyPreserved": False,
            }
        ],
        [
            {
                "fromOrigin": "https://search.example.test",
                "toOrigin": "https://search.example.test",
                "status": 307,
                "fromMethod": "POST",
                "toMethod": "POST",
                "bodyPreserved": True,
            }
        ],
        [
            {
                "fromOrigin": "https://search.example.test",
                "toOrigin": "https://search.example.test",
                "status": 308,
                "fromMethod": "POST",
                "toMethod": "POST",
                "bodyPreserved": True,
            }
        ],
    ):
        chk_ok = cnr.check(spec_post_gbk, "0.7.4", search_observed_redirects=allowed_hops)
        assert chk_ok.ok, chk_ok.diagnostics
        assert chk_ok.verificationScope == "OBSERVED_REDIRECTS_VERIFIED"
        assert not any(d.code == "ADAPTER_CNR_POST_REDIRECT_UNVERIFIED" for d in chk_ok.diagnostics)

    # 3. Cross-origin 307 and 308 preserving POST -> BLOCKED with ADAPTER_CNR_CROSS_ORIGIN_POST_REDIRECT_UNSUPPORTED at search.urlTemplate
    for blocked_status in (307, 308):
        bad_hops = [
            {
                "fromOrigin": "https://search.example.test",
                "toOrigin": "https://book.example.test",
                "status": blocked_status,
                "fromMethod": "POST",
                "toMethod": "POST",
                "bodyPreserved": True,
            }
        ]
        chk_bad = cnr.check(spec_post_gbk, "0.7.4", search_observed_redirects=bad_hops)
        assert not chk_bad.ok
        assert chk_bad.verificationScope == "OBSERVED_REDIRECTS_VERIFIED"
        assert any(
            d.code == "ADAPTER_CNR_CROSS_ORIGIN_POST_REDIRECT_UNSUPPORTED" and d.fieldPath == "search.urlTemplate"
            for d in chk_bad.diagnostics
        )
        with pytest.raises(AdapterExportError) as exc_cnr_redir:
            cnr.export(spec_post_gbk, "0.7.4", search_observed_redirects=bad_hops)
        assert any(
            d.code == "ADAPTER_CNR_CROSS_ORIGIN_POST_REDIRECT_UNSUPPORTED" and d.fieldPath == "search.urlTemplate"
            for d in exc_cnr_redir.value.check_result.diagnostics
        )

    # 4. Cross-origin POST+UTF-8 & POST+GBK deterministic exports
    cnr_post_utf8 = cnr.export(spec_post_utf8, "0.7.4", search_observed_redirects=[])
    cnr_utf8_obj = json.loads(cnr_post_utf8.content)
    assert cnr_utf8_obj["domains"] == ["book.example.test", "search.example.test"]
    expected_utf8_id = (
        f"custom-{hashlib.sha1(f'{cnr_utf8_obj['name']}:book.example.test,search.example.test'.encode('utf-8')).hexdigest()[:16]}"
    )
    assert cnr_utf8_obj["id"] == expected_utf8_id
    assert cnr_utf8_obj["search"]["method"] == "POST"
    assert cnr_utf8_obj["search"]["charset"] == "utf-8"
    assert cnr_utf8_obj["search"]["form"] == {"searchkey": "{keyword}", "type": "articlename"}
    assert any(
        w.code == "ADAPTER_CNR_DOMAIN_SCOPE_WIDENED" and w.fieldPath == "search.allowedOrigin"
        for w in cnr_post_utf8.warnings
    )

    cnr_post_gbk_a = cnr.export(spec_post_gbk, "0.7.4", search_observed_redirects=[])
    cnr_post_gbk_b = cnr.export(spec_post_gbk, "0.7.4", search_observed_redirects=[])
    assert cnr_post_gbk_a.content == cnr_post_gbk_b.content and cnr_post_gbk_a.sha256 == cnr_post_gbk_b.sha256
    cnr_gbk_obj = json.loads(cnr_post_gbk_a.content)
    assert cnr_gbk_obj["domains"] == ["book.example.test", "search.example.test"]
    assert cnr_gbk_obj["search"]["method"] == "POST"
    assert cnr_gbk_obj["search"]["charset"] == "gbk"
    assert cnr_gbk_obj["search"]["form"] == {"searchkey": "{keyword}", "type": "articlename"}
    cnr_warn_codes = {w.code for w in cnr_post_gbk_a.warnings}
    assert "ADAPTER_CNR_DOMAIN_SCOPE_WIDENED" in cnr_warn_codes
    assert "ADAPTER_RESPONSE_CHARSET_AUTO_DETECTED" in cnr_warn_codes

    # --- Code Novel Reader 0.7.4 blocking diagnostics ---
    # (i) GET+GBK -> ADAPTER_CNR_GET_CHARSET_UNSUPPORTED at search.charset
    chk_cnr_get_gbk = cnr.check(spec_get_gbk, "0.7.4")
    assert not chk_cnr_get_gbk.ok
    assert any(
        d.code == "ADAPTER_CNR_GET_CHARSET_UNSUPPORTED" and d.fieldPath == "search.charset"
        for d in chk_cnr_get_gbk.diagnostics
    )
    with pytest.raises(AdapterExportError):
        cnr.export(spec_get_gbk, "0.7.4")

    # (ii) Duplicate form field -> ADAPTER_CNR_DUPLICATE_FORM_FIELD at search.formFields[1].name
    dup_spec = validate_source(
        _build_batch1_same_page_spec(
            base_origin="https://book.example.test",
            search_origin="https://search.example.test",
            method="POST",
            charset="gbk",
            form_fields=[
                {"name": "searchkey", "value": "{keyword}"},
                {"name": "searchkey", "value": "dup"},
            ],
        )
    ).spec
    assert dup_spec is not None
    chk_dup = cnr.check(dup_spec, "0.7.4")
    assert not chk_dup.ok
    assert any(
        d.code == "ADAPTER_CNR_DUPLICATE_FORM_FIELD" and d.fieldPath == "search.formFields[1].name"
        for d in chk_dup.diagnostics
    )

    # (iii) Form limit exceeded (>20 fields, key > 100 chars, value > 500 chars)
    too_many_fields = [{"name": "k0", "value": "{keyword}"}] + [
        {"name": f"f{i}", "value": "v"} for i in range(1, 21)
    ]
    lim_count_spec = validate_source(
        _build_batch1_same_page_spec(
            base_origin="https://book.example.test",
            search_origin="https://search.example.test",
            method="POST",
            charset="utf-8",
            form_fields=too_many_fields,
        )
    ).spec
    assert lim_count_spec is not None
    chk_lim_cnt = cnr.check(lim_count_spec, "0.7.4")
    assert not chk_lim_cnt.ok
    assert any(
        d.code == "ADAPTER_CNR_FORM_LIMIT_EXCEEDED" and d.fieldPath == "search.formFields"
        for d in chk_lim_cnt.diagnostics
    )

    lim_len_spec = validate_source(
        _build_batch1_same_page_spec(
            base_origin="https://book.example.test",
            search_origin="https://search.example.test",
            method="POST",
            charset="utf-8",
            form_fields=[
                {"name": "a" * 101, "value": "{keyword}"},
                {"name": "longval", "value": "b" * 501},
            ],
        )
    ).spec
    assert lim_len_spec is not None
    chk_lim_len = cnr.check(lim_len_spec, "0.7.4")
    assert not chk_lim_len.ok
    assert any(
        d.code == "ADAPTER_CNR_FORM_LIMIT_EXCEEDED" and d.fieldPath == "search.formFields[0].name"
        for d in chk_lim_len.diagnostics
    )
    assert any(
        d.code == "ADAPTER_CNR_FORM_LIMIT_EXCEEDED" and d.fieldPath == "search.formFields[1].value"
        for d in chk_lim_len.diagnostics
    )

    # (iv) Forbidden form field name (e.g. token / headers / cookie)
    forbid_spec = validate_source(
        _build_batch1_same_page_spec(
            base_origin="https://book.example.test",
            search_origin="https://search.example.test",
            method="POST",
            charset="gbk",
            form_fields=[
                {"name": "searchkey", "value": "{keyword}"},
                {"name": "token", "value": "abc"},
            ],
        )
    ).spec
    assert forbid_spec is not None
    chk_forbid = cnr.check(forbid_spec, "0.7.4")
    assert not chk_forbid.ok
    assert any(
        d.code == "ADAPTER_CNR_FORBIDDEN_FORM_FIELD" and d.fieldPath == "search.formFields[1].name"
        for d in chk_forbid.diagnostics
    )

    # (v) Unsupported domain in search.allowedOrigin (IP address)
    ip_search_spec = validate_source(
        _build_batch1_same_page_spec(
            base_origin="https://book.example.test",
            search_origin="https://127.0.0.1:8443",
            method="POST",
            charset="gbk",
            url_template="https://127.0.0.1:8443/search.php",
        )
    ).spec
    assert ip_search_spec is not None
    chk_ip_search = cnr.check(ip_search_spec, "0.7.4")
    assert not chk_ip_search.ok
    assert any(
        d.code == "ADAPTER_UNSUPPORTED_DOMAIN" and d.fieldPath == "search.allowedOrigin"
        for d in chk_ip_search.diagnostics
    )


# ---------------------------------------------------------------------------
# 6. Issue #1: Bound POST request evidence (manual preview-ok vs chain/submission fail) & legacy DB migration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r4_b1_06_post_request_evidence_manual_vs_live_and_legacy_migration(tmp_path: Path) -> None:
    # 6a. Legacy v0001 DB migrates cleanly to head 0015_toc_pagination
    legacy_copy = tmp_path / "legacy_upgrade" / "studio.db"
    legacy_copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(FIXTURES_DIR / "db" / "legacy_v0001_sample.db", legacy_copy)
    run_sqlite_migrations(legacy_copy)
    with sqlite3.connect(str(legacy_copy)) as conn:
        rev_row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
        assert rev_row is not None and rev_row[0] == "0015_toc_pagination"
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "snapshot_request_evidence" in tables

    # 6b. Manual POST search sample: preview / test_stage('search') returns ok=True with warning,
    #     while 4-stage run_chain_test & community submission FAIL with SEARCH_REQUEST_EVIDENCE_REQUIRED!
    base_origin = "https://book.example.test"
    search_origin = "https://search.example.test"
    post_spec_dict = _build_batch1_same_page_spec(
        base_origin=base_origin,
        search_origin=search_origin,
        method="POST",
        charset="gbk",
        response_charset="gbk",
        search_response_charset="gbk",
        url_template=f"{search_origin}/post_search.php",
    )
    post_spec = validate_source(post_spec_dict).spec
    assert post_spec is not None

    # Core runner stage check vs chain check
    manual_search_sample = PageSample(
        pageUrl=f"{search_origin}/post_search.php",
        stage="search",
        inputKind="memory",
        html=_make_search_html(f"{base_origin}/book/1001.html"),
    )
    st_res = runner.test_stage(post_spec, "search", manual_search_sample)
    assert st_res.ok is True
    assert any(
        d.severity == "warning"
        and d.code == "POST_SEARCH_REQUEST_EVIDENCE_MISSING"
        and d.fieldPath == "search.formFields"
        for d in st_res.diagnostics
    )

    data_dir = tmp_path / "manual-post-evidence"
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=data_dir, runtime_mode="controlled_test"))
    same_origin = f"http://127.0.0.1:{port}"

    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=same_origin) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": same_origin})
            headers = {"Origin": same_origin, "Authorization": f"Bearer {sess.json()['token']}"}

            proj = (
                await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "人工POST证据约束测试站", "baseUrl": base_origin, "initialSpec": post_spec_dict},
                )
            ).json()
            pid = proj["project"]["projectId"]
            wid = proj["project"]["websiteId"]
            sid = proj["project"]["sourceId"]
            rev = proj["project"]["revision"]

            # Capture all 4 stages via manual paste (must store requestMethod=None, requestBodySha256=None, observedRedirects=None)
            for st, url, html_txt in (
                ("search", f"{search_origin}/post_search.php", _make_search_html(f"{base_origin}/book/1001.html")),
                ("detail", f"{base_origin}/book/1001.html", _make_gbk_detail_and_toc_html()),
                ("toc", f"{base_origin}/book/1001.html", _make_gbk_detail_and_toc_html()),
                ("content", f"{base_origin}/book/1001/ch-1.html", _make_gbk_chapter_html()),
            ):
                cap = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={"stage": st, "mode": "manual", "pageUrl": url, "html": html_txt, "expectedRevision": rev},
                )
                assert cap.status_code == 200, cap.text
                if st == "search":
                    assert cap.json()["snapshot"].get("requestMethod") is None
                    assert cap.json()["snapshot"].get("requestBodySha256") is None
                    assert cap.json()["snapshot"].get("observedRedirects") is None
                rev = cap.json()["projectRevision"]

            # Preview rule on search stage STILL returns ok=True with non-blocking POST_SEARCH_REQUEST_EVIDENCE_MISSING warning
            prev_rule = await client.post(
                "/api/v1/rules/preview",
                headers=headers,
                json={
                    "spec": post_spec_dict,
                    "stage": "search",
                    "pageUrl": f"{search_origin}/post_search.php",
                    "html": _make_search_html(f"{base_origin}/book/1001.html"),
                },
            )
            assert prev_rule.status_code == 200, prev_rule.text
            pr_data = prev_rule.json()
            assert pr_data["ok"] is True
            assert any(
                d["severity"] == "warning"
                and d["code"] == "POST_SEARCH_REQUEST_EVIDENCE_MISSING"
                and d["fieldPath"] == "search.formFields"
                for d in pr_data["diagnostics"]
            )

            # 4-stage chain test on manual POST sample FAILS with SEARCH_REQUEST_EVIDENCE_REQUIRED
            chain_fail = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": pid, "keyword": "星海"},
            )
            assert chain_fail.status_code == 200, chain_fail.text
            cf_data = chain_fail.json()
            assert cf_data["ok"] is False
            assert cf_data["stageStatuses"]["search"] == "FAILED"
            assert "search" not in cf_data["verifiedStages"]
            assert any(
                d["code"] == "SEARCH_REQUEST_EVIDENCE_REQUIRED"
                and d["fieldPath"] in ("search.method", "search.formFields")
                for d in cf_data["diagnostics"]
            )

            # Formal version saved from manual POST samples cannot pass submission gate
            v1_resp = await client.post(
                f"/api/v1/sources/{sid}/versions",
                headers=headers,
                json={"expectedRevision": rev, "origin": "manual", "changeSummary": "人工POST样本版本"},
            )
            assert v1_resp.status_code == 201
            v1_id = v1_resp.json()["versionId"]
            sub_req = {
                "versionId": v1_id,
                "entryId": "r4-b1-manual-post-blocked",
                "revision": 1,
                "displayName": "人工POST测试源",
                "contributor": "qa-verifier",
                "license": "MIT",
                "changeSummary": "人工POST样本不应通过发布门控",
                "originType": "controlled-fixture",
                "targets": [
                    {"adapterId": "code-novel-reader", "targetVersion": "0.7.4", "evidenceType": "controlled-fixture"}
                ],
            }
            sub_prev = await client.post(
                f"/api/v1/sources/{sid}/submission-package/preview",
                headers=headers,
                json=sub_req,
            )
            assert sub_prev.status_code == 200 and sub_prev.json()["eligible"] is False
            sub_gen = await client.post(
                f"/api/v1/sources/{sid}/submission-package",
                headers=headers,
                json={**sub_req, "userConfirmedPublicFields": True},
            )
            assert sub_gen.status_code == 422

    # 6c. Legacy GET sample (no requestMethod/requestBodySha256) remains 100% compatible
    get_spec = validate_source(_load_fixture_spec("valid_novel_same_page_v1.json")).spec
    assert get_spec is not None
    sp_dir = FIXTURES_DIR / "novel_site_same_page"
    legacy_get_chain = runner.test_chain_by_stage(
        get_spec,
        samples_by_stage={
            "search": PageSample(
                pageUrl="https://fixture.example.test/search?q=%E8%BD%A8%E9%81%93",
                stage="search",
                html=(sp_dir / "search.html").read_text(encoding="utf-8"),
            ),
            "detail": PageSample(
                pageUrl="https://fixture.example.test/book/2001.html",
                stage="detail",
                html=(sp_dir / "book_and_toc.html").read_text(encoding="utf-8"),
            ),
            "toc": PageSample(
                pageUrl="https://fixture.example.test/book/2001.html",
                stage="toc",
                html=(sp_dir / "book_and_toc.html").read_text(encoding="utf-8"),
            ),
            "content": PageSample(
                pageUrl="https://fixture.example.test/book/2001/ch-1.html",
                stage="content",
                html=(sp_dir / "chapter1.html").read_text(encoding="utf-8"),
            ),
        },
        keyword="轨道",
    )
    assert legacy_get_chain.ok is True


# ---------------------------------------------------------------------------
# 7. Issue #2: Credential form fields blocked in public submissions (zero value echo), local private usage preserved
# ---------------------------------------------------------------------------


def _build_temp_community_dir(
    root: Path,
    *,
    entry_id: str,
    spec_dict: dict[str, Any],
    targets: list[dict[str, Any]],
    search_request_method: str | None = None,
    search_request_body_sha256: str | None = None,
    search_observed_redirects: list[dict[str, Any]] | None = None,
) -> Path:
    sub_dir = root / "submissions" / entry_id / "r1"
    sub_dir.mkdir(parents=True, exist_ok=True)
    base_manifest = json.loads(
        (REPO_ROOT / "community" / "submissions" / "fixture-novel-same-page" / "r1" / "manifest.json").read_text(
            encoding="utf-8"
        )
    )
    val_spec = validate_source(spec_dict).spec
    assert val_spec is not None
    spec_sha = _canonical_spec_sha256(val_spec)
    base_manifest["id"] = entry_id
    base_manifest["name"] = spec_dict["name"]
    base_manifest["specSha256"] = spec_sha
    base_manifest["source"]["baseUrl"] = spec_dict["baseUrl"]
    base_manifest["source"]["sourceSpecId"] = spec_dict["id"]
    base_manifest["targets"] = targets
    base_manifest["testEvidence"]["specSha256"] = spec_sha
    if search_request_method is not None:
        base_manifest["testEvidence"]["searchRequestMethod"] = search_request_method
    if search_request_body_sha256 is not None:
        base_manifest["testEvidence"]["searchRequestBodySha256"] = search_request_body_sha256
    if search_observed_redirects is not None:
        base_manifest["testEvidence"]["searchObservedRedirects"] = search_observed_redirects

    (sub_dir / "manifest.json").write_text(json.dumps(base_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (sub_dir / "source.json").write_text(json.dumps(spec_dict, ensure_ascii=False, indent=2), encoding="utf-8")
    (root / "takedowns.json").write_text("[]\n", encoding="utf-8")
    (root / "state.json").write_text(
        json.dumps({"stateVersion": 1, "entries": {}}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return root


@pytest.mark.asyncio
async def test_r4_b1_07_credential_form_fields_blocked_in_public_submissions_zero_echo(tmp_path: Path) -> None:
    secret_val = "SYNTH_CRED_SECRET_998123"

    # 7a. Unit checks: credential names flagged, normal search fields pass cleanly, ZERO secret value echo
    for cred_name in ("password", "token", "api_key", "apiKey", "cookie", "authorization", "session_id", "secret"):
        assert is_credential_form_field_name(cred_name) is True, f"Expected {cred_name} flagged"
    for normal_name in ("searchkey", "type", "keyword", "page", "articlename", "q", "searchtype", "author", "bookname"):
        assert is_credential_form_field_name(normal_name) is False, f"Expected {normal_name} allowed"

    normal_spec = _build_batch1_same_page_spec(
        base_origin="https://book.example.test",
        search_origin="https://search.example.test",
        method="POST",
        charset="gbk",
        form_fields=[
            {"name": "searchkey", "value": "{keyword}"},
            {"name": "type", "value": "articlename"},
            {"name": "page", "value": "1"},
        ],
    )
    assert scan_credential_form_fields(normal_spec) == []

    for bad_name in ("password", "token", "api_key"):
        cand = _build_batch1_same_page_spec(
            base_origin="https://book.example.test",
            search_origin="https://search.example.test",
            method="POST",
            charset="gbk",
            form_fields=[
                {"name": bad_name, "value": secret_val},
                {"name": "searchkey", "value": "{keyword}"},
            ],
        )
        diags = scan_credential_form_fields(cand)
        assert any(
            d.code == "COMMUNITY_CREDENTIAL_FORM_FIELD_FORBIDDEN" and d.fieldPath == "search.formFields[0].name"
            for d in diags
        )
        assert secret_val not in json.dumps([d.model_dump() for d in diags], ensure_ascii=False)

    # 7b. End-to-end: local private workflow works, ALL public submission targets & offline CLIs block with zero secret echo
    with run_controlled_batch1_https_servers(tmp_path) as env:
        base_origin = env["base_origin"]
        search_origin = env["search_origin"]

        cred_spec_dict = _build_batch1_same_page_spec(
            base_origin=base_origin,
            search_origin=search_origin,
            method="POST",
            charset="gbk",
            response_charset="gbk",
            search_response_charset="gbk",
            url_template=f"{search_origin}/post_search.php",
            form_fields=[
                {"name": "password", "value": secret_val},
                {"name": "searchkey", "value": "{keyword}"},
            ],
        )
        # Local validate_source MUST still accept personal credentialed POST spec
        val_local = validate_source(cred_spec_dict)
        assert val_local.valid and val_local.spec is not None

        data_dir = tmp_path / "cred-local-engine"
        port = find_free_port()
        app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=data_dir, runtime_mode="controlled_test"))
        app.state.workbench_service._http_fetcher.policy = env["policy"]
        app.state.workbench_service._http_fetcher._cached_ssl_context = env["ca_ctx"]
        same_origin = f"http://127.0.0.1:{port}"

        with run_uvicorn_server(app, host="127.0.0.1", port=port):
            async with httpx.AsyncClient(base_url=same_origin) as client:
                sess = await client.post("/api/v1/system/local-session", headers={"Origin": same_origin})
                headers = {"Origin": same_origin, "Authorization": f"Bearer {sess.json()['token']}"}

                proj = (
                    await client.post(
                        "/api/v1/projects",
                        headers=headers,
                        json={"name": "本地私有凭据POST源", "baseUrl": base_origin, "initialSpec": cred_spec_dict},
                    )
                ).json()
                pid = proj["project"]["projectId"]
                wid = proj["project"]["websiteId"]
                sid = proj["project"]["sourceId"]
                rev = proj["project"]["revision"]

                # Local capture/search, detail/toc/content, 4-stage chain, formal v1 save, and immutable v1 replay ALL PASS!
                cap_s = await client.post(
                    f"/api/v1/websites/{wid}/capture/search",
                    headers=headers,
                    json={"keyword": "星海", "mode": "http", "expectedRevision": rev},
                )
                assert cap_s.status_code == 200, cap_s.text
                body_sha = cap_s.json()["snapshot"]["requestBodySha256"]
                rev = cap_s.json()["projectRevision"]

                for st, url in (
                    ("detail", f"{base_origin}/book/1001.html"),
                    ("toc", f"{base_origin}/book/1001.html"),
                    ("content", f"{base_origin}/book/1001/ch-1.html"),
                ):
                    cap = await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={"stage": st, "mode": "http", "pageUrl": url, "expectedRevision": rev},
                    )
                    assert cap.status_code == 200, cap.text
                    rev = cap.json()["projectRevision"]

                chain_draft = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid, "keyword": "星海"},
                )
                assert chain_draft.status_code == 200 and chain_draft.json()["ok"] is True

                v1_resp = await client.post(
                    f"/api/v1/sources/{sid}/versions",
                    headers=headers,
                    json={"expectedRevision": rev, "origin": "manual", "changeSummary": "本地私有凭据正式版"},
                )
                assert v1_resp.status_code == 201
                v1_id = v1_resp.json()["versionId"]

                replay_v1 = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid, "ruleSetId": v1_id, "keyword": "星海"},
                )
                assert replay_v1.status_code == 200 and replay_v1.json()["ok"] is True

                # Public submission preview & confirm/generate MUST block with COMMUNITY_CREDENTIAL_FORM_FIELD_FORBIDDEN
                # across (a) Legado single-target, (b) dual-target, and (c) CNR single-target — with ZERO secret value echo!
                target_combos = (
                    [{"adapterId": "legado-3", "targetVersion": "3.26101819", "evidenceType": "controlled-fixture"}],
                    [
                        {"adapterId": "legado-3", "targetVersion": "3.26101819", "evidenceType": "controlled-fixture"},
                        {"adapterId": "code-novel-reader", "targetVersion": "0.7.4", "evidenceType": "controlled-fixture"},
                    ],
                    [{"adapterId": "code-novel-reader", "targetVersion": "0.7.4", "evidenceType": "controlled-fixture"}],
                )
                for targets in target_combos:
                    payload = {
                        "versionId": v1_id,
                        "entryId": "r4-b1-cred-blocked",
                        "revision": 1,
                        "displayName": "凭据拦截测试源",
                        "contributor": "qa-verifier",
                        "license": "MIT",
                        "changeSummary": "验证凭据字段不得公开提交",
                        "originType": "controlled-fixture",
                        "targets": targets,
                    }
                    prev = await client.post(
                        f"/api/v1/sources/{sid}/submission-package/preview",
                        headers=headers,
                        json=payload,
                    )
                    assert prev.status_code == 200, prev.text
                    assert secret_val not in prev.text, "Secret value leaked in submission preview response!"
                    prev_json = prev.json()
                    assert prev_json["eligible"] is False
                    assert any(
                        d["code"] == "COMMUNITY_CREDENTIAL_FORM_FIELD_FORBIDDEN"
                        and d["fieldPath"] == "search.formFields[0].name"
                        for d in prev_json["diagnostics"]
                    ), prev_json["diagnostics"]

                    gen = await client.post(
                        f"/api/v1/sources/{sid}/submission-package",
                        headers=headers,
                        json={**payload, "userConfirmedPublicFields": True},
                    )
                    assert gen.status_code == 422, gen.text
                    assert secret_val not in gen.text, "Secret value leaked in submission generate response!"

        # (f) & (g) Offline scripts/validate_community.py and scripts/build_community.py MUST block with ZERO secret echo!
        comm_dir = _build_temp_community_dir(
            tmp_path / "offline-cred-comm",
            entry_id="r4-b1-cred-blocked",
            spec_dict=cred_spec_dict,
            targets=[
                {
                    "adapterId": "code-novel-reader",
                    "compatibilityStatus": "fixture-verified",
                    "evidenceType": "controlled-fixture",
                    "targetVersion": "0.7.4",
                }
            ],
            search_request_method="POST",
            search_request_body_sha256=body_sha,
            search_observed_redirects=[],
        )
        val_cli = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "validate_community.py"),
                "--community-dir",
                str(comm_dir),
                "--allow-empty-baseline",
                "--json",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert val_cli.returncode != 0
        assert secret_val not in val_cli.stdout and secret_val not in val_cli.stderr
        val_out = json.loads(val_cli.stdout)
        assert any(
            d["code"] == "COMMUNITY_CREDENTIAL_FORM_FIELD_FORBIDDEN"
            and d["fieldPath"] == "search.formFields[0].name"
            for d in val_out["diagnostics"]
        ), val_out["diagnostics"]

        build_cli = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "build_community.py"),
                "--community-dir",
                str(comm_dir),
                "--output-dir",
                str(tmp_path / "offline-cred-out"),
                "--allow-empty-baseline",
                "--json",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert build_cli.returncode != 0
        assert secret_val not in build_cli.stdout and secret_val not in build_cli.stderr


@pytest.mark.asyncio
async def test_r4_b1_07b_bracket_credential_fields_cnr_and_normal_search_fields(tmp_path: Path) -> None:
    secret_val = "SYNTH_BRACKET_CRED_SECRET_441209"

    # 1. Unit checks: bracket credential field forms blocked, normal bracket/flat search fields allowed
    bracket_cred_names = (
        "user[password]",
        "password[]",
        "auth[token]",
        "user[0][password]",
        "user[apiKey]",
        "auth[api_key]",
        "auth[session_id]",
        "user[pass]",
        "login[pass]",
        "auth[]",
        "pass[0]",
        "form[csrfToken]",
        "user['password']",
    )
    for cred_name in bracket_cred_names:
        assert is_credential_form_field_name(cred_name) is True, f"Expected {cred_name} flagged"

    normal_field_names = (
        "search[query]",
        "search[keyword]",
        "search[author]",
        "filter[type][]",
        "search[key]",
        "searchkey",
        "searchkey[]",
        "keyword",
        "type",
        "page",
        "articlename",
        "q[0]",
    )
    for normal_name in normal_field_names:
        assert is_credential_form_field_name(normal_name) is False, f"Expected {normal_name} allowed"

    for bad_name in ("user[password]", "password[]", "auth[token]"):
        cand = _build_batch1_same_page_spec(
            base_origin="https://book.example.test",
            search_origin="https://search.example.test",
            method="POST",
            charset="gbk",
            form_fields=[
                {"name": "search[query]", "value": "{keyword}"},
                {"name": bad_name, "value": secret_val},
            ],
        )
        diags = scan_credential_form_fields(cand)
        assert any(
            d.code == "COMMUNITY_CREDENTIAL_FORM_FIELD_FORBIDDEN" and d.fieldPath == "search.formFields[1].name"
            for d in diags
        ), diags
        assert secret_val not in json.dumps([d.model_dump() for d in diags], ensure_ascii=False)

    normal_spec = _build_batch1_same_page_spec(
        base_origin="https://book.example.test",
        search_origin="https://search.example.test",
        method="POST",
        charset="gbk",
        form_fields=[
            {"name": "search[query]", "value": "{keyword}"},
            {"name": "searchkey", "value": "extra"},
            {"name": "type", "value": "articlename"},
        ],
    )
    assert scan_credential_form_fields(normal_spec) == []

    # 2. End-to-end Code Novel Reader single-target blocking + local private flow + normal search[query]/searchkey pass
    with run_controlled_batch1_https_servers(tmp_path) as env:
        base_origin = env["base_origin"]
        search_origin = env["search_origin"]

        data_dir = tmp_path / "bracket-cred-local-engine"
        port = find_free_port()
        app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=data_dir, runtime_mode="controlled_test"))
        app.state.workbench_service._http_fetcher.policy = env["policy"]
        app.state.workbench_service._http_fetcher._cached_ssl_context = env["ca_ctx"]
        same_origin = f"http://127.0.0.1:{port}"

        cnr_targets = [{"adapterId": "code-novel-reader", "targetVersion": "0.7.4", "evidenceType": "controlled-fixture"}]

        with run_uvicorn_server(app, host="127.0.0.1", port=port):
            async with httpx.AsyncClient(base_url=same_origin) as client:
                sess = await client.post("/api/v1/system/local-session", headers={"Origin": same_origin})
                headers = {"Origin": same_origin, "Authorization": f"Bearer {sess.json()['token']}"}

                bracket_cases = (
                    (
                        "user-bracket-password",
                        1,
                        [
                            {"name": "search[query]", "value": "{keyword}"},
                            {"name": "user[password]", "value": secret_val},
                        ],
                    ),
                    (
                        "password-empty-array",
                        0,
                        [
                            {"name": "password[]", "value": secret_val},
                            {"name": "searchkey", "value": "{keyword}"},
                        ],
                    ),
                    (
                        "auth-bracket-token",
                        1,
                        [
                            {"name": "searchkey", "value": "{keyword}"},
                            {"name": "auth[token]", "value": secret_val},
                        ],
                    ),
                )

                for case_slug, expected_idx, form_fields in bracket_cases:
                    expected_field_path = f"search.formFields[{expected_idx}].name"
                    cred_spec_dict = _build_batch1_same_page_spec(
                        base_origin=base_origin,
                        search_origin=search_origin,
                        method="POST",
                        charset="gbk",
                        response_charset="gbk",
                        search_response_charset="gbk",
                        url_template=f"{search_origin}/post_search.php",
                        form_fields=form_fields,
                    )
                    val_local = validate_source(cred_spec_dict)
                    assert val_local.valid and val_local.spec is not None

                    proj = (
                        await client.post(
                            "/api/v1/projects",
                            headers=headers,
                            json={"name": f"私有方括号凭据-{case_slug}", "baseUrl": base_origin, "initialSpec": cred_spec_dict},
                        )
                    ).json()
                    pid = proj["project"]["projectId"]
                    wid = proj["project"]["websiteId"]
                    sid = proj["project"]["sourceId"]
                    rev = proj["project"]["revision"]

                    cap_s = await client.post(
                        f"/api/v1/websites/{wid}/capture/search",
                        headers=headers,
                        json={"keyword": "星海", "mode": "http", "expectedRevision": rev},
                    )
                    assert cap_s.status_code == 200, cap_s.text
                    body_sha = cap_s.json()["snapshot"]["requestBodySha256"]
                    rev = cap_s.json()["projectRevision"]

                    for st, url in (
                        ("detail", f"{base_origin}/book/1001.html"),
                        ("toc", f"{base_origin}/book/1001.html"),
                        ("content", f"{base_origin}/book/1001/ch-1.html"),
                    ):
                        cap = await client.post(
                            f"/api/v1/websites/{wid}/capture",
                            headers=headers,
                            json={"stage": st, "mode": "http", "pageUrl": url, "expectedRevision": rev},
                        )
                        assert cap.status_code == 200, cap.text
                        rev = cap.json()["projectRevision"]

                    chain_draft = await client.post(
                        "/api/v1/tests/runs",
                        headers=headers,
                        json={"projectId": pid, "keyword": "星海"},
                    )
                    assert chain_draft.status_code == 200 and chain_draft.json()["ok"] is True

                    v1_resp = await client.post(
                        f"/api/v1/sources/{sid}/versions",
                        headers=headers,
                        json={"expectedRevision": rev, "origin": "manual", "changeSummary": f"本地私有方括号凭据-{case_slug}"},
                    )
                    assert v1_resp.status_code == 201
                    v1_id = v1_resp.json()["versionId"]

                    replay_v1 = await client.post(
                        "/api/v1/tests/runs",
                        headers=headers,
                        json={"projectId": pid, "ruleSetId": v1_id, "keyword": "星海"},
                    )
                    assert replay_v1.status_code == 200 and replay_v1.json()["ok"] is True

                    entry_id = f"r4-b1-{case_slug}"
                    sub_payload = {
                        "versionId": v1_id,
                        "entryId": entry_id,
                        "revision": 1,
                        "displayName": f"方括号凭据拦截-{case_slug}",
                        "contributor": "qa-verifier",
                        "license": "MIT",
                        "changeSummary": "验证方括号凭据字段不得公开提交",
                        "originType": "controlled-fixture",
                        "targets": cnr_targets,
                    }
                    prev = await client.post(
                        f"/api/v1/sources/{sid}/submission-package/preview",
                        headers=headers,
                        json=sub_payload,
                    )
                    assert prev.status_code == 200, prev.text
                    assert secret_val not in prev.text, "Secret value leaked in submission preview response!"
                    prev_json = prev.json()
                    assert prev_json["eligible"] is False
                    assert prev_json.get("previewToken") is None
                    assert prev_json.get("sourceJson") is None
                    assert any(
                        d["code"] == "COMMUNITY_CREDENTIAL_FORM_FIELD_FORBIDDEN"
                        and d["fieldPath"] == expected_field_path
                        for d in prev_json["diagnostics"]
                    ), prev_json["diagnostics"]

                    gen_no_tok = await client.post(
                        f"/api/v1/sources/{sid}/submission-package",
                        headers=headers,
                        json={**sub_payload, "userConfirmedPublicFields": True},
                    )
                    assert gen_no_tok.status_code == 422, gen_no_tok.text
                    assert secret_val not in gen_no_tok.text

                    synthetic_token = f"subprev_test_{case_slug}"
                    app.state.workbench_service._submission_previews[synthetic_token] = {
                        "sourceId": sid,
                        "versionId": v1_id,
                        "previewDigest": "0" * 64,
                        "manifestJson": "{}",
                        "sourceJson": "{}",
                        "expiresAt": time.monotonic() + 60.0,
                    }
                    try:
                        gen_with_tok = await client.post(
                            f"/api/v1/sources/{sid}/submission-package",
                            headers=headers,
                            json={
                                **sub_payload,
                                "previewToken": synthetic_token,
                                "userConfirmedPublicFields": True,
                            },
                        )
                    finally:
                        app.state.workbench_service._submission_previews.pop(synthetic_token, None)
                    assert gen_with_tok.status_code == 422, gen_with_tok.text
                    assert secret_val not in gen_with_tok.text
                    gen_err = gen_with_tok.json()["error"]
                    assert gen_err["code"] == "COMMUNITY_CREDENTIAL_FORM_FIELD_FORBIDDEN"
                    assert gen_err["fieldPath"] == expected_field_path

                    comm_dir = _build_temp_community_dir(
                        tmp_path / f"offline-bracket-{case_slug}",
                        entry_id=entry_id,
                        spec_dict=cred_spec_dict,
                        targets=[
                            {
                                "adapterId": "code-novel-reader",
                                "compatibilityStatus": "fixture-verified",
                                "evidenceType": "controlled-fixture",
                                "targetVersion": "0.7.4",
                            }
                        ],
                        search_request_method="POST",
                        search_request_body_sha256=body_sha,
                        search_observed_redirects=[],
                    )
                    val_cli = subprocess.run(
                        [
                            sys.executable,
                            str(REPO_ROOT / "scripts" / "validate_community.py"),
                            "--community-dir",
                            str(comm_dir),
                            "--allow-empty-baseline",
                            "--json",
                        ],
                        cwd=str(REPO_ROOT),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    assert val_cli.returncode != 0
                    assert secret_val not in val_cli.stdout and secret_val not in val_cli.stderr
                    val_out = json.loads(val_cli.stdout)
                    assert any(
                        d["code"] == "COMMUNITY_CREDENTIAL_FORM_FIELD_FORBIDDEN"
                        and d["fieldPath"] == expected_field_path
                        for d in val_out["diagnostics"]
                    ), val_out["diagnostics"]

                    build_cli = subprocess.run(
                        [
                            sys.executable,
                            str(REPO_ROOT / "scripts" / "build_community.py"),
                            "--community-dir",
                            str(comm_dir),
                            "--output-dir",
                            str(tmp_path / f"offline-bracket-out-{case_slug}"),
                            "--allow-empty-baseline",
                            "--json",
                        ],
                        cwd=str(REPO_ROOT),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    assert build_cli.returncode != 0
                    assert secret_val not in build_cli.stdout and secret_val not in build_cli.stderr

                # 3. Positive control: normal search[query] + searchkey passes local flow, CNR submission, & offline gates
                ok_spec_dict = _build_batch1_same_page_spec(
                    base_origin=base_origin,
                    search_origin=search_origin,
                    method="POST",
                    charset="gbk",
                    response_charset="gbk",
                    search_response_charset="gbk",
                    url_template=f"{search_origin}/post_search.php",
                    form_fields=[
                        {"name": "search[query]", "value": "{keyword}"},
                        {"name": "searchkey", "value": "articlename"},
                    ],
                )
                ok_proj = (
                    await client.post(
                        "/api/v1/projects",
                        headers=headers,
                        json={"name": "常规方括号搜索源", "baseUrl": base_origin, "initialSpec": ok_spec_dict},
                    )
                ).json()
                ok_pid = ok_proj["project"]["projectId"]
                ok_wid = ok_proj["project"]["websiteId"]
                ok_sid = ok_proj["project"]["sourceId"]
                ok_rev = ok_proj["project"]["revision"]

                ok_cap_s = await client.post(
                    f"/api/v1/websites/{ok_wid}/capture/search",
                    headers=headers,
                    json={"keyword": "星海", "mode": "http", "expectedRevision": ok_rev},
                )
                assert ok_cap_s.status_code == 200, ok_cap_s.text
                ok_rev = ok_cap_s.json()["projectRevision"]

                for st, url in (
                    ("detail", f"{base_origin}/book/1001.html"),
                    ("toc", f"{base_origin}/book/1001.html"),
                    ("content", f"{base_origin}/book/1001/ch-1.html"),
                ):
                    cap = await client.post(
                        f"/api/v1/websites/{ok_wid}/capture",
                        headers=headers,
                        json={"stage": st, "mode": "http", "pageUrl": url, "expectedRevision": ok_rev},
                    )
                    assert cap.status_code == 200, cap.text
                    ok_rev = cap.json()["projectRevision"]

                ok_chain = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": ok_pid, "keyword": "星海"},
                )
                assert ok_chain.status_code == 200 and ok_chain.json()["ok"] is True

                ok_v1_resp = await client.post(
                    f"/api/v1/sources/{ok_sid}/versions",
                    headers=headers,
                    json={"expectedRevision": ok_rev, "origin": "manual", "changeSummary": "常规搜索字段正式版"},
                )
                assert ok_v1_resp.status_code == 201
                ok_v1_id = ok_v1_resp.json()["versionId"]

                ok_replay = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": ok_pid, "ruleSetId": ok_v1_id, "keyword": "星海"},
                )
                assert ok_replay.status_code == 200 and ok_replay.json()["ok"] is True

                ok_entry_id = "r4-b1-normal-search-bracket"
                ok_sub_payload = {
                    "versionId": ok_v1_id,
                    "entryId": ok_entry_id,
                    "revision": 1,
                    "displayName": "常规方括号搜索测试源",
                    "contributor": "qa-verifier",
                    "license": "MIT",
                    "changeSummary": "验证 search[query] 与 searchkey 可正常投稿",
                    "originType": "controlled-fixture",
                    "targets": cnr_targets,
                }
                ok_prev = await client.post(
                    f"/api/v1/sources/{ok_sid}/submission-package/preview",
                    headers=headers,
                    json=ok_sub_payload,
                )
                assert ok_prev.status_code == 200, ok_prev.text
                ok_prev_json = ok_prev.json()
                assert ok_prev_json["eligible"] is True, ok_prev_json["diagnostics"]
                assert ok_prev_json["diagnostics"] == []
                assert ok_prev_json["previewToken"]

                ok_gen = await client.post(
                    f"/api/v1/sources/{ok_sid}/submission-package",
                    headers=headers,
                    json={
                        **ok_sub_payload,
                        "previewToken": ok_prev_json["previewToken"],
                        "expectedPreviewDigest": ok_prev_json["previewDigest"],
                        "userConfirmedPublicFields": True,
                    },
                )
                assert ok_gen.status_code == 200, ok_gen.text
                ok_gen_json = ok_gen.json()
                assert ok_gen_json["manifestJson"] and ok_gen_json["sourceJson"] and ok_gen_json["archiveBase64"]

                ok_comm_dir = tmp_path / "offline-normal-search-bracket"
                ok_sub_dir = ok_comm_dir / "submissions" / ok_entry_id / "r1"
                ok_sub_dir.mkdir(parents=True, exist_ok=True)
                (ok_sub_dir / "manifest.json").write_text(ok_gen_json["manifestJson"], encoding="utf-8")
                (ok_sub_dir / "source.json").write_text(ok_gen_json["sourceJson"], encoding="utf-8")
                (ok_comm_dir / "takedowns.json").write_text("[]\n", encoding="utf-8")
                (ok_comm_dir / "state.json").write_text(
                    json.dumps({"stateVersion": 1, "entries": {}}, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

                val_ok_cli = subprocess.run(
                    [
                        sys.executable,
                        str(REPO_ROOT / "scripts" / "validate_community.py"),
                        "--community-dir",
                        str(ok_comm_dir),
                        "--allow-empty-baseline",
                        "--json",
                    ],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert val_ok_cli.returncode == 0, val_ok_cli.stdout + val_ok_cli.stderr
                build_ok_cli = subprocess.run(
                    [
                        sys.executable,
                        str(REPO_ROOT / "scripts" / "build_community.py"),
                        "--community-dir",
                        str(ok_comm_dir),
                        "--output-dir",
                        str(tmp_path / "offline-normal-search-bracket-out"),
                        "--allow-empty-baseline",
                        "--json",
                    ],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert build_ok_cli.returncode == 0, build_ok_cli.stdout + build_ok_cli.stderr


# ---------------------------------------------------------------------------
# 8. Issue #3: Observed redirect evidence across check, export, local submission & offline community CLIs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r4_b1_08_cnr_observed_redirect_evidence_end_to_end_and_offline_cli(tmp_path: Path) -> None:
    with run_controlled_batch1_https_servers(tmp_path) as env:
        base_origin = env["base_origin"]
        search_origin = env["search_origin"]

        data_dir = tmp_path / "cnr-redir-engine"
        port = find_free_port()
        app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=data_dir, runtime_mode="controlled_test"))
        app.state.workbench_service._http_fetcher.policy = env["policy"]
        app.state.workbench_service._http_fetcher._cached_ssl_context = env["ca_ctx"]
        same_origin = f"http://127.0.0.1:{port}"

        with run_uvicorn_server(app, host="127.0.0.1", port=port):
            async with httpx.AsyncClient(base_url=same_origin) as client:
                sess = await client.post("/api/v1/system/local-session", headers={"Origin": same_origin})
                headers = {"Origin": same_origin, "Authorization": f"Bearer {sess.json()['token']}"}

                # 8a. Test BOTH cross-origin 307 and cross-origin 308 preserving POST
                for status_code, endpoint in ((307, "/post_307_cross"), (308, "/post_308_cross")):
                    spec_dict = _build_batch1_same_page_spec(
                        base_origin=base_origin,
                        search_origin=search_origin,
                        method="POST",
                        charset="gbk",
                        response_charset="gbk",
                        search_response_charset="gbk",
                        url_template=f"{search_origin}{endpoint}",
                    )
                    proj = (
                        await client.post(
                            "/api/v1/projects",
                            headers=headers,
                            json={"name": f"跨站POST-{status_code}重定向源", "baseUrl": base_origin, "initialSpec": spec_dict},
                        )
                    ).json()
                    pid = proj["project"]["projectId"]
                    wid = proj["project"]["websiteId"]
                    sid = proj["project"]["sourceId"]
                    rev = proj["project"]["revision"]

                    cap_s = await client.post(
                        f"/api/v1/websites/{wid}/capture/search",
                        headers=headers,
                        json={"keyword": "星海", "mode": "http", "expectedRevision": rev},
                    )
                    assert cap_s.status_code == 200, cap_s.text
                    snap_s = cap_s.json()["snapshot"]
                    obs = snap_s["observedRedirects"]
                    assert len(obs) == 1
                    assert obs[0] == {
                        "fromOrigin": search_origin,
                        "toOrigin": base_origin,
                        "status": status_code,
                        "fromMethod": "POST",
                        "toMethod": "POST",
                        "bodyPreserved": True,
                    }
                    body_sha = snap_s["requestBodySha256"]
                    rev = cap_s.json()["projectRevision"]

                    for st, url in (
                        ("detail", f"{base_origin}/book/1001.html"),
                        ("toc", f"{base_origin}/book/1001.html"),
                        ("content", f"{base_origin}/book/1001/ch-1.html"),
                    ):
                        cap = await client.post(
                            f"/api/v1/websites/{wid}/capture",
                            headers=headers,
                            json={"stage": st, "mode": "http", "pageUrl": url, "expectedRevision": rev},
                        )
                        assert cap.status_code == 200, cap.text
                        rev = cap.json()["projectRevision"]

                    v1_resp = await client.post(
                        f"/api/v1/sources/{sid}/versions",
                        headers=headers,
                        json={"expectedRevision": rev, "origin": "manual", "changeSummary": f"cross {status_code}"},
                    )
                    assert v1_resp.status_code == 201
                    v1_id = v1_resp.json()["versionId"]
                    run_v1 = await client.post(
                        "/api/v1/tests/runs",
                        headers=headers,
                        json={"projectId": pid, "ruleSetId": v1_id, "keyword": "星海"},
                    )
                    assert run_v1.status_code == 200 and run_v1.json()["ok"] is True

                    # (a) Adapter check blocks with ADAPTER_CNR_CROSS_ORIGIN_POST_REDIRECT_UNSUPPORTED at search.urlTemplate
                    chk = await client.post(
                        "/api/v1/adapters/code-novel-reader/check",
                        headers=headers,
                        json={"sourceId": sid, "versionId": v1_id, "targetVersion": "0.7.4"},
                    )
                    assert chk.status_code == 200, chk.text
                    chk_data = chk.json()
                    assert chk_data["ok"] is False
                    assert chk_data["verificationScope"] == "OBSERVED_REDIRECTS_VERIFIED"
                    assert any(
                        d["code"] == "ADAPTER_CNR_CROSS_ORIGIN_POST_REDIRECT_UNSUPPORTED"
                        and d["fieldPath"] == "search.urlTemplate"
                        for d in chk_data["diagnostics"]
                    )

                    # (b) Export blocks with exact same field-level error
                    exp = await client.post(
                        f"/api/v1/sources/{sid}/export",
                        headers=headers,
                        json={"versionId": v1_id, "adapterId": "code-novel-reader", "targetVersion": "0.7.4"},
                    )
                    assert exp.status_code == 422
                    assert exp.json()["error"]["code"] == "ADAPTER_CNR_CROSS_ORIGIN_POST_REDIRECT_UNSUPPORTED"
                    assert exp.json()["error"]["fieldPath"] == "search.urlTemplate"

                    # (c) Local submission preview & confirm/generate block with same error
                    sub_payload = {
                        "versionId": v1_id,
                        "entryId": f"r4-b1-cross-{status_code}",
                        "revision": 1,
                        "displayName": f"跨站POST-{status_code}源",
                        "contributor": "qa-verifier",
                        "license": "MIT",
                        "changeSummary": "验证跨站307/308阻断",
                        "originType": "controlled-fixture",
                        "targets": [
                            {"adapterId": "code-novel-reader", "targetVersion": "0.7.4", "evidenceType": "controlled-fixture"}
                        ],
                    }
                    sub_prev = await client.post(
                        f"/api/v1/sources/{sid}/submission-package/preview",
                        headers=headers,
                        json=sub_payload,
                    )
                    assert sub_prev.status_code == 200
                    assert sub_prev.json()["eligible"] is False
                    assert any(
                        d["code"] == "ADAPTER_CNR_CROSS_ORIGIN_POST_REDIRECT_UNSUPPORTED"
                        and d["fieldPath"] == "search.urlTemplate"
                        for d in sub_prev.json()["diagnostics"]
                    )
                    sub_gen = await client.post(
                        f"/api/v1/sources/{sid}/submission-package",
                        headers=headers,
                        json={**sub_payload, "userConfirmedPublicFields": True},
                    )
                    assert sub_gen.status_code == 422

                    # (d) Offline validate_community.py & build_community.py block with exact same error & fieldPath
                    comm_dir = _build_temp_community_dir(
                        tmp_path / f"offline-redir-{status_code}",
                        entry_id=f"r4-b1-cross-{status_code}",
                        spec_dict=spec_dict,
                        targets=[
                            {
                                "adapterId": "code-novel-reader",
                                "compatibilityStatus": "fixture-verified",
                                "evidenceType": "controlled-fixture",
                                "targetVersion": "0.7.4",
                            }
                        ],
                        search_request_method="POST",
                        search_request_body_sha256=body_sha,
                        search_observed_redirects=obs,
                    )
                    val_cli = subprocess.run(
                        [
                            sys.executable,
                            str(REPO_ROOT / "scripts" / "validate_community.py"),
                            "--community-dir",
                            str(comm_dir),
                            "--allow-empty-baseline",
                            "--json",
                        ],
                        cwd=str(REPO_ROOT),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    assert val_cli.returncode != 0
                    val_out = json.loads(val_cli.stdout)
                    assert any(
                        d["code"] == "ADAPTER_CNR_CROSS_ORIGIN_POST_REDIRECT_UNSUPPORTED"
                        and d["fieldPath"] == "search.urlTemplate"
                        for d in val_out["diagnostics"]
                    ), val_out["diagnostics"]

                    build_cli = subprocess.run(
                        [
                            sys.executable,
                            str(REPO_ROOT / "scripts" / "build_community.py"),
                            "--community-dir",
                            str(comm_dir),
                            "--output-dir",
                            str(tmp_path / f"offline-redir-out-{status_code}"),
                            "--allow-empty-baseline",
                            "--json",
                        ],
                        cwd=str(REPO_ROOT),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    assert build_cli.returncode != 0

                # 8b. Live same-origin 307 preserving POST -> ALLOWED across check, export, submission & offline CLIs!
                same_307_spec = _build_batch1_same_page_spec(
                    base_origin=base_origin,
                    search_origin=search_origin,
                    method="POST",
                    charset="gbk",
                    response_charset="gbk",
                    search_response_charset="gbk",
                    url_template=f"{search_origin}/post_307",
                )
                proj_ok = (
                    await client.post(
                        "/api/v1/projects",
                        headers=headers,
                        json={"name": "同源POST-307允许源", "baseUrl": base_origin, "initialSpec": same_307_spec},
                    )
                ).json()
                pid_ok = proj_ok["project"]["projectId"]
                wid_ok = proj_ok["project"]["websiteId"]
                sid_ok = proj_ok["project"]["sourceId"]
                rev_ok = proj_ok["project"]["revision"]

                cap_s_ok = await client.post(
                    f"/api/v1/websites/{wid_ok}/capture/search",
                    headers=headers,
                    json={"keyword": "星海", "mode": "http", "expectedRevision": rev_ok},
                )
                assert cap_s_ok.status_code == 200
                obs_same_307 = cap_s_ok.json()["snapshot"]["observedRedirects"]
                assert len(obs_same_307) == 1
                assert obs_same_307[0]["fromOrigin"] == search_origin
                assert obs_same_307[0]["toOrigin"] == search_origin
                assert obs_same_307[0]["status"] == 307
                body_sha_ok = cap_s_ok.json()["snapshot"]["requestBodySha256"]
                rev_ok = cap_s_ok.json()["projectRevision"]

                for st, url in (
                    ("detail", f"{base_origin}/book/1001.html"),
                    ("toc", f"{base_origin}/book/1001.html"),
                    ("content", f"{base_origin}/book/1001/ch-1.html"),
                ):
                    cap = await client.post(
                        f"/api/v1/websites/{wid_ok}/capture",
                        headers=headers,
                        json={"stage": st, "mode": "http", "pageUrl": url, "expectedRevision": rev_ok},
                    )
                    assert cap.status_code == 200
                    rev_ok = cap.json()["projectRevision"]

                v1_ok = (
                    await client.post(
                        f"/api/v1/sources/{sid_ok}/versions",
                        headers=headers,
                        json={"expectedRevision": rev_ok, "origin": "manual", "changeSummary": "same-origin 307"},
                    )
                ).json()["versionId"]
                run_ok = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid_ok, "ruleSetId": v1_ok, "keyword": "星海"},
                )
                assert run_ok.status_code == 200 and run_ok.json()["ok"] is True

                chk_same = await client.post(
                    "/api/v1/adapters/code-novel-reader/check",
                    headers=headers,
                    json={"sourceId": sid_ok, "versionId": v1_ok, "targetVersion": "0.7.4"},
                )
                assert chk_same.status_code == 200
                assert chk_same.json()["ok"] is True
                assert chk_same.json()["verificationScope"] == "OBSERVED_REDIRECTS_VERIFIED"

                comm_ok_dir = _build_temp_community_dir(
                    tmp_path / "offline-same-307",
                    entry_id="r4-b1-same-307",
                    spec_dict=same_307_spec,
                    targets=[
                        {
                            "adapterId": "code-novel-reader",
                            "compatibilityStatus": "fixture-verified",
                            "evidenceType": "controlled-fixture",
                            "targetVersion": "0.7.4",
                        }
                    ],
                    search_request_method="POST",
                    search_request_body_sha256=body_sha_ok,
                    search_observed_redirects=obs_same_307,
                )
                val_ok_cli = subprocess.run(
                    [
                        sys.executable,
                        str(REPO_ROOT / "scripts" / "validate_community.py"),
                        "--community-dir",
                        str(comm_ok_dir),
                        "--allow-empty-baseline",
                        "--json",
                    ],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert val_ok_cli.returncode == 0, val_ok_cli.stdout + val_ok_cli.stderr
                build_ok_cli = subprocess.run(
                    [
                        sys.executable,
                        str(REPO_ROOT / "scripts" / "build_community.py"),
                        "--community-dir",
                        str(comm_ok_dir),
                        "--output-dir",
                        str(tmp_path / "offline-same-307-out"),
                        "--allow-empty-baseline",
                        "--json",
                    ],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert build_ok_cli.returncode == 0, build_ok_cli.stdout + build_ok_cli.stderr


# ---------------------------------------------------------------------------
# 9. Issue #4: Pinned Legado 3.26101819 AnalyzeUrl.kt wire-byte comparison fixture
# ---------------------------------------------------------------------------

_LEGADO_PARAM_PATTERN = re.compile(r"\s*,\s*(?=\{)")
# Mirrors AnalyzeUrl.kt:819-820 queryEncoder = RFC3986.UNRESERVED + "!$%&()*+,/:;=?@[\\]^`{|}"
_LEGADO_QUERY_SAFE = "-._~!$&()*+,/:;=?@[\\]^`{|}%"


def _simulate_pinned_legado_analyze_url(rule_url: str, key: str) -> dict[str, Any]:
    """Faithful simulator of pinned LegadoTeam/legado@330e606c AnalyzeUrl.kt:175-389."""
    # Step 1: replaceKeyPageJs() splices raw unescaped key BEFORE paramPattern / JSON parse / split
    substituted = rule_url.replace("{{key}}", key)

    # Step 2: analyzeUrl() splits on first paramPattern (AnalyzeUrl.kt:250-265)
    m = _LEGADO_PARAM_PATTERN.search(substituted)
    if m is not None:
        base_part = substituted[: m.start()]
        option_str = substituted[m.end() :]
        try:
            url_option = json.loads(option_str)
            if not isinstance(url_option, dict):
                url_option = None
        except json.JSONDecodeError:
            # AnalyzeUrl.kt:259-265: GSONStrict & GSON both fail -> urlOption = null -> silent GET!
            url_option = None
    else:
        base_part = substituted
        url_option = None

    method = "GET"
    charset = "utf-8"
    body_raw: str | None = None
    if url_option is not None:
        if str(url_option.get("method", "")).upper() == "POST":
            method = "POST"
        if url_option.get("charset"):
            charset = str(url_option["charset"]).lower()
        if url_option.get("body") is not None:
            body_raw = str(url_option["body"])

    if method == "POST" and body_raw is not None:
        # AnalyzeUrl.kt:346-389 analyzeFields(): splits body sequentially on '&' then first '='
        encoded_pairs: list[str] = []
        for seg in body_raw.split("&"):
            if "=" in seg:
                k_part, v_part = seg.split("=", 1)
                encoded_pairs.append(
                    f"{quote_plus(k_part, encoding=charset)}={quote_plus(v_part, encoding=charset)}"
                )
            elif seg:
                encoded_pairs.append(quote_plus(seg, encoding=charset))
        body_wire = "&".join(encoded_pairs)
        return {
            "method": "POST",
            "url": base_part,
            "query": "",
            "body": body_wire,
            "urlOptionParsed": True,
        }

    # GET branch: AnalyzeUrl.kt:329-345 analyzeQuery()
    if "?" in base_part:
        path_part, query_part = base_part.split("?", 1)
        encoded_query = quote(query_part, encoding=charset, safe=_LEGADO_QUERY_SAFE)
        return {
            "method": "GET",
            "url": f"{path_part}?{encoded_query}",
            "query": encoded_query,
            "body": None,
            "urlOptionParsed": url_option is not None,
        }
    return {
        "method": "GET",
        "url": base_part,
        "query": "",
        "body": None,
        "urlOptionParsed": url_option is not None,
    }


def test_r4_b1_09_legado_runtime_keyword_wire_comparison_fixture() -> None:
    """Reproducible wire-byte comparison: Studio render_search_request vs pinned Legado 3.26101819 AnalyzeUrl.kt."""
    test_keywords = {
        "chinese": "星海",
        "space": "星海 远征",
        "ampersand": "a&type=evil",
        "equals": "a=b",
        "single_quote": "a'b",
        "double_quote": 'a"b',
        "backslash": "a\\",
    }

    # --- 1. POST+UTF-8 & POST+GBK: demonstrates why Legado3Adapter emits ADAPTER_LEGADO_POST_KEYWORD_SPLICE_WARNING ---
    legado = Legado3Adapter()
    for charset in ("utf-8", "gbk"):
        post_spec = validate_source(
            _build_batch1_same_page_spec(
                base_origin="https://book.example.test",
                search_origin="https://search.example.test",
                method="POST",
                charset=charset,
                url_template="https://search.example.test/s",
                form_fields=[
                    {"name": "searchkey", "value": "{keyword}"},
                    {"name": "type", "value": "articlename"},
                ],
            )
        ).spec
        assert post_spec is not None
        chk_post = legado.check(post_spec, "3.26101819")
        assert chk_post.ok is True
        assert any(
            d.code == "ADAPTER_LEGADO_POST_KEYWORD_SPLICE_WARNING"
            and d.severity == "warning"
            and d.fieldPath == "search.method"
            for d in chk_post.diagnostics
        )
        opt_obj = {"body": "searchkey={{key}}&type=articlename", "method": "POST"}
        if charset == "gbk":
            opt_obj["charset"] = "gbk"
        hypothetical_legado_post_url = (
            f"https://search.example.test/s,{json.dumps(opt_obj, separators=(',', ':'), sort_keys=True)}"
        )

        # (a) Double quote (a"b) and trailing backslash (a\) break UrlOption JSON -> silent empty GET!
        for breaking_label in ("double_quote", "backslash"):
            kw = test_keywords[breaking_label]
            studio_req = render_search_request(post_spec, kw)
            leg_sim = _simulate_pinned_legado_analyze_url(hypothetical_legado_post_url, kw)
            assert studio_req.method == "POST" and studio_req.body_text is not None
            assert leg_sim["urlOptionParsed"] is False
            assert leg_sim["method"] == "GET" and leg_sim["body"] is None

        # (b) Ampersand (a&type=evil) splits form fields and injects type=evil in Legado POST!
        studio_amp = render_search_request(post_spec, test_keywords["ampersand"])
        leg_amp = _simulate_pinned_legado_analyze_url(hypothetical_legado_post_url, test_keywords["ampersand"])
        assert studio_amp.body_text == "searchkey=a%26type%3Devil&type=articlename"
        assert leg_amp["body"] == "searchkey=a&type=evil&type=articlename"
        assert studio_amp.body_text != leg_amp["body"]

    # --- 2. GET+UTF-8 & GET+GBK: matches Studio byte-for-byte on Chinese, Space (%20), ' and " ---
    legado = Legado3Adapter()
    for charset in ("utf-8", "gbk"):
        get_spec = validate_source(
            _build_batch1_same_page_spec(
                base_origin="https://book.example.test",
                search_origin="https://search.example.test",
                method="GET",
                charset=charset,
                url_template="https://search.example.test/s?q={keyword}&type=1",
            )
        ).spec
        assert get_spec is not None
        exported_search_url = json.loads(legado.export(get_spec, "3.26101819").content)[0]["searchUrl"]

        for match_label in ("chinese", "space", "single_quote", "double_quote"):
            kw = test_keywords[match_label]
            studio_req = render_search_request(get_spec, kw)
            leg_sim = _simulate_pinned_legado_analyze_url(exported_search_url, kw)
            assert leg_sim["method"] == "GET"
            assert leg_sim["url"] == studio_req.url, (
                f"GET+{charset} mismatch on {match_label}: Studio={studio_req.url} vs Legado={leg_sim['url']}"
            )
            if charset == "gbk":
                assert leg_sim["urlOptionParsed"] is True

        # Documented GET query divergence on & and = (queryEncoder leaves & and = unencoded in both GET+UTF-8 and GET+GBK)
        studio_get_amp = render_search_request(get_spec, test_keywords["ampersand"])
        leg_get_amp = _simulate_pinned_legado_analyze_url(exported_search_url, test_keywords["ampersand"])
        assert "q=a%26type%3Devil&type=1" in studio_get_amp.url
        assert "q=a&type=evil&type=1" in leg_get_amp["url"]

        studio_get_eq = render_search_request(get_spec, test_keywords["equals"])
        leg_get_eq = _simulate_pinned_legado_analyze_url(exported_search_url, test_keywords["equals"])
        assert "q=a%3Db&type=1" in studio_get_eq.url
        assert "q=a=b&type=1" in leg_get_eq["url"]
