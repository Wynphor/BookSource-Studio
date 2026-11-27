"""Shared test server, TLS certificate, and fixture helpers for P0 verification."""

from __future__ import annotations

import ipaddress
import mimetypes
import socket
import ssl
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator
from urllib.parse import urlparse

import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures"
WEB_DIST_DIR = REPO_ROOT / "apps" / "web" / "dist"
WEB_SUBPATH_DIST_DIR = REPO_ROOT / "apps" / "web" / "dist-subpath"


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for_port(host: str, port: int, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.25):
                return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f"Server at {host}:{port} did not become ready within {timeout}s.")


def create_self_signed_cert(cert_dir: Path) -> tuple[Path, Path]:
    cert_dir.mkdir(parents=True, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=7))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = cert_dir / "cert.pem"
    key_path = cert_dir / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


@contextmanager
def run_uvicorn_server(
    app,
    *,
    host: str = "127.0.0.1",
    port: int | None = None,
    ssl_cert: Path | None = None,
    ssl_key: Path | None = None,
) -> Iterator[int]:
    bound_port = port or find_free_port()
    config = uvicorn.Config(
        app,
        host=host,
        port=bound_port,
        log_level="warning",
        ssl_certfile=str(ssl_cert) if ssl_cert else None,
        ssl_keyfile=str(ssl_key) if ssl_key else None,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        wait_for_port(host, bound_port, timeout=10.0)
        yield bound_port
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


@contextmanager
def run_static_server(
    dist_dir: Path,
    *,
    mount_prefix: str = "",
    host: str = "127.0.0.1",
    port: int | None = None,
    tls_cert_dir: Path | None = None,
) -> Iterator[str]:
    bound_port = port or find_free_port()
    prefix = mount_prefix.rstrip("/")
    resolved_root = dist_dir.resolve()

    class StaticHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            path_only = urlparse(self.path).path
            if prefix:
                if path_only == prefix:
                    rel = "index.html"
                elif path_only.startswith(prefix + "/"):
                    rel = path_only[len(prefix) + 1 :] or "index.html"
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
            else:
                rel = path_only.lstrip("/") or "index.html"

            target = (resolved_root / rel).resolve()
            if target != resolved_root and resolved_root not in target.parents:
                self.send_response(403)
                self.end_headers()
                return
            if target.is_dir():
                target = target / "index.html"
            if not target.is_file():
                self.send_response(404)
                self.end_headers()
                return

            data = target.read_bytes()
            mime, _ = mimetypes.guess_type(str(target))
            self.send_response(200)
            self.send_header("Content-Type", mime or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    httpd = ThreadingHTTPServer((host, bound_port), StaticHandler)
    scheme = "http"
    if tls_cert_dir is not None:
        cert_path, key_path = create_self_signed_cert(tls_cert_dir)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        scheme = "https"

    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        wait_for_port("127.0.0.1", bound_port)
        yield f"{scheme}://{host}:{bound_port}{prefix}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5.0)


@contextmanager
def run_controlled_novel_site(*, blocked_redirect_target: str = "http://169.254.169.254/latest/meta-data") -> Iterator[tuple[str, int]]:
    bound_port = find_free_port()
    novel_dir = FIXTURES_DIR / "novel_site"
    file_map = {
        "/search": "search.html",
        "/book/1001.html": "detail.html",
        "/book/1001/toc.html": "toc.html",
        "/book/1001/ch-1.html": "chapter1.html",
        "/dynamic.html": "dynamic.html",
        "/xss.html": "xss_payload.html",
    }

    class SiteHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            path_only = urlparse(self.path).path
            if path_only in file_map:
                data = (novel_dir / file_map[path_only]).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path_only == "/slow":
                time.sleep(2.5)
                body = b"<html><body>too slow</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass
                return

            if path_only == "/oversized":
                body = ("<html><body><p>" + ("A" * 150_000) + "</p></body></html>").encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass
                return

            if path_only == "/redirect-blocked":
                self.send_response(302)
                self.send_header("Location", blocked_redirect_target)
                self.end_headers()
                return

            if path_only == "/dynamic-blocked-subresource.html":
                body = (
                    "<!doctype html><html><body>"
                    "<div id='ready-flag'>ok</div>"
                    "<img src='http://169.254.169.254/metadata-leak.png' />"
                    "</body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            self.send_response(404)
            self.end_headers()

    httpd = ThreadingHTTPServer(("127.0.0.1", bound_port), SiteHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        wait_for_port("127.0.0.1", bound_port)
        yield f"http://127.0.0.1:{bound_port}", bound_port
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5.0)
