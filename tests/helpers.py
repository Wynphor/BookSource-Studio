"""Minimal shared test helpers and local fixture servers."""

from __future__ import annotations

import socket
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator
from urllib.parse import urlparse

import uvicorn

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures"
WEB_DIST_DIR = REPO_ROOT / "apps" / "web" / "dist"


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


@contextmanager
def run_uvicorn_server(app, *, host: str = "127.0.0.1", port: int | None = None) -> Iterator[int]:
    bound_port = port or find_free_port()
    config = uvicorn.Config(app, host=host, port=bound_port, log_level="warning")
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
def run_controlled_novel_site() -> Iterator[tuple[str, int]]:
    bound_port = find_free_port()
    novel_dir = FIXTURES_DIR / "novel_site"
    file_map = {
        "/": "search.html",
        "/search": "search.html",
        "/book/1001.html": "detail.html",
        "/book/1001/toc.html": "toc.html",
        "/book/1001/ch-1.html": "chapter1.html",
        "/dynamic.html": "dynamic.html",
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
