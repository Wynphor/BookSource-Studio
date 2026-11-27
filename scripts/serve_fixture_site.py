"""Serve the controlled 4-stage novel fixture site for manual or Legado 3 verification."""

from __future__ import annotations

import argparse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "novel_site"
SAME_PAGE_FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "novel_site_same_page"

ROUTES: dict[str, Path] = {
    "/search": FIXTURES / "search.html",
    "/book/1001.html": FIXTURES / "detail.html",
    "/book/1001/toc.html": FIXTURES / "toc.html",
    "/book/1001/ch-1.html": FIXTURES / "chapter1.html",
    "/book/1001/ch-2.html": FIXTURES / "chapter2.html",
    "/dynamic.html": FIXTURES / "dynamic.html",
    "/xss.html": FIXTURES / "xss_payload.html",
    "/same-page/search": SAME_PAGE_FIXTURES / "search.html",
    "/book/2001.html": SAME_PAGE_FIXTURES / "book_and_toc.html",
    "/book/2001/ch-1.html": SAME_PAGE_FIXTURES / "chapter1.html",
    "/book/2001/ch-2.html": SAME_PAGE_FIXTURES / "chapter2.html",
}


class FixtureHandler(SimpleHTTPRequestHandler):
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        target = ROUTES.get(parsed.path)
        if target is None:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"Not Found")
            return
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve P0 controlled novel fixture site.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18421)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), FixtureHandler)
    print(f"Serving controlled novel fixture site at http://{args.host}:{args.port} (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
