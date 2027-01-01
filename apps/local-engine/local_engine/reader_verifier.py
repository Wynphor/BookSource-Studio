"""Live verification of exported Legado 3 JSON against a running Docker Reader (reader3) server."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx


def _reader_ok_payload(resp: httpx.Response) -> tuple[bool, Any, str | None]:
    try:
        payload = resp.json()
    except Exception:
        return False, None, f"HTTP {resp.status_code}: non-JSON response ({resp.text[:200]})"
    if resp.status_code >= 400:
        err = payload.get("errorMsg") if isinstance(payload, dict) else str(payload)
        return False, payload, f"HTTP {resp.status_code}: {err}"
    if isinstance(payload, dict) and payload.get("isSuccess") is False:
        return False, payload, str(payload.get("errorMsg") or "Reader returned isSuccess=false")
    data = payload.get("data") if isinstance(payload, dict) and "data" in payload else payload
    return True, data, None


async def check_reader_health(reader_url: str, *, timeout: float = 8.0) -> dict[str, Any]:
    base = reader_url.strip().rstrip("/")
    if not base:
        return {"ok": False, "error": "Reader URL is empty"}
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            resp = await client.get(f"{base}/reader3/getBookSources")
            ok, data, err = _reader_ok_payload(resp)
            latency_ms = int((time.monotonic() - t0) * 1000)
            if ok:
                count = len(data) if isinstance(data, list) else None
                return {"ok": True, "latencyMs": latency_ms, "sourceCount": count}
            return {"ok": False, "latencyMs": latency_ms, "error": err}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


async def verify_legado_source(
    reader_url: str,
    legado_json_str: str,
    keyword: str,
    *,
    timeout: float = 20.0,
    keep_in_reader: bool = False,
    chapter_index: int = 0,
) -> dict[str, Any]:
    """Execute save -> search -> info -> toc -> content end-to-end against Docker Reader."""
    base = reader_url.strip().rstrip("/")
    steps: list[dict[str, Any]] = []
    try:
        parsed = json.loads(legado_json_str)
    except json.JSONDecodeError as exc:
        return {"ok": False, "error": f"Invalid Legado JSON: {exc}", "steps": steps}
    sources = parsed if isinstance(parsed, list) else [parsed]
    if not sources or not isinstance(sources[0], dict):
        return {"ok": False, "error": "Legado JSON must contain a book source object", "steps": steps}
    source = sources[0]
    source_url = str(source.get("bookSourceUrl") or "")
    kw = (keyword or "").strip() or str((source.get("ruleSearch") or {}).get("checkKeyWord") or "星")

    def _rec(name: str, ok: bool, t0: float, *, preview: Any = None, error: str | None = None) -> None:
        steps.append(
            {
                "step": name,
                "ok": ok,
                "latencyMs": int((time.monotonic() - t0) * 1000),
                "preview": preview,
                "error": error,
            }
        )

    async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
        # 1. saveBookSources
        t0 = time.monotonic()
        try:
            r = await client.post(f"{base}/reader3/saveBookSources", json=[source])
            ok, _data, err = _reader_ok_payload(r)
            _rec("save", ok, t0, preview=source.get("bookSourceName"), error=err)
            if not ok:
                return {"ok": False, "sourceUrl": source_url, "keyword": kw, "steps": steps}
        except Exception as exc:
            _rec("save", False, t0, error=str(exc))
            return {"ok": False, "sourceUrl": source_url, "keyword": kw, "steps": steps}

        try:
            # 2. searchBook
            t0 = time.monotonic()
            r = await client.post(
                f"{base}/reader3/searchBook",
                json={"key": kw, "bookSourceUrl": source_url, "page": 1},
            )
            ok, data, err = _reader_ok_payload(r)
            books = data if isinstance(data, list) else []
            if not ok or not books:
                _rec("search", False, t0, preview={"count": len(books)}, error=err or "搜索结果为空")
                return {"ok": False, "sourceUrl": source_url, "keyword": kw, "steps": steps}
            first_book = books[0]
            _rec(
                "search",
                True,
                t0,
                preview={
                    "count": len(books),
                    "firstTitle": first_book.get("name"),
                    "firstAuthor": first_book.get("author"),
                    "bookUrl": first_book.get("bookUrl"),
                },
            )

            # 3. getBookInfo
            t0 = time.monotonic()
            book_url = str(first_book.get("bookUrl") or "")
            r = await client.post(
                f"{base}/reader3/getBookInfo",
                json={"url": book_url, "bookSourceUrl": source_url},
            )
            ok, info_data, err = _reader_ok_payload(r)
            book_obj = info_data if isinstance(info_data, dict) else first_book
            book_obj.setdefault("bookUrl", book_url)
            book_obj.setdefault("origin", first_book.get("origin") or source_url)
            _rec(
                "detail",
                ok,
                t0,
                preview={
                    "name": book_obj.get("name"),
                    "author": book_obj.get("author"),
                    "tocUrl": book_obj.get("tocUrl"),
                    "intro": str(book_obj.get("intro") or "")[:120],
                },
                error=err,
            )
            if not ok:
                return {"ok": False, "sourceUrl": source_url, "keyword": kw, "steps": steps}

            # 4. getChapterList
            t0 = time.monotonic()
            toc_url = str(book_obj.get("tocUrl") or book_url)
            r = await client.post(
                f"{base}/reader3/getChapterList",
                json={"url": toc_url, "bookSourceUrl": source_url},
            )
            ok, chap_data, err = _reader_ok_payload(r)
            chapters = chap_data if isinstance(chap_data, list) else []
            if not ok or not chapters:
                _rec("toc", False, t0, preview={"count": len(chapters)}, error=err or "目录为空")
                return {"ok": False, "sourceUrl": source_url, "keyword": kw, "steps": steps}
            target_idx = min(max(0, chapter_index), len(chapters) - 1)
            target_chap = chapters[target_idx]
            _rec(
                "toc",
                True,
                t0,
                preview={
                    "count": len(chapters),
                    "firstChapter": chapters[0].get("title"),
                    "lastChapter": chapters[-1].get("title"),
                    "testedIndex": target_idx,
                    "testedChapter": target_chap.get("title"),
                },
            )

            # 5. getBookContent
            t0 = time.monotonic()
            r = await client.post(
                f"{base}/reader3/getBookContent",
                json={
                    "url": toc_url,
                    "index": target_idx,
                    "bookSourceUrl": source_url,
                },
            )
            ok, content_data, err = _reader_ok_payload(r)
            body = content_data if isinstance(content_data, str) else (
                str(content_data.get("content") or "") if isinstance(content_data, dict) else ""
            )
            body_clean = body.strip()
            has_body = ok and len(body_clean) > 0
            _rec(
                "content",
                has_body,
                t0,
                preview={
                    "length": len(body_clean),
                    "snippet": body_clean[:240],
                },
                error=err or (None if has_body else "正文为空"),
            )
            return {
                "ok": has_body,
                "sourceUrl": source_url,
                "keyword": kw,
                "steps": steps,
            }
        except Exception as exc:
            steps.append({"step": "exception", "ok": False, "latencyMs": 0, "preview": None, "error": str(exc)})
            return {"ok": False, "sourceUrl": source_url, "keyword": kw, "steps": steps}
        finally:
            if not keep_in_reader and source_url:
                try:
                    await client.post(f"{base}/reader3/deleteBookSources", json=[source])
                except Exception:
                    pass
