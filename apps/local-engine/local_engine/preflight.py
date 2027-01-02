"""Fast read-only batch site preflight screening (never launches Playwright or bypasses anti-bot gates)."""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from .ai_engine import detect_content_obfuscation
from .fetcher import (
    _extract_candidate_script_urls,
    _infer_js_search_endpoint,
    _infer_search_form,
    _pick_book_link_from_homepage,
    detect_spa_redirect_shell,
    extract_explore_nav_links,
    fetch_with_http,
    is_anti_bot_challenge,
)

Verdict = Literal["recommended", "caution", "reject"]

_TOC_ITEM_SELECTORS = (
    "#catalog-content a",
    "dl.chapter-list:last-of-type dd a",
    ".chapter-grid a",
    ".listmain dd a",
    "ul.list li a",
    "#list dd a",
    ".chapter-list a",
)
_CHAPTER_PATH_RE = re.compile(
    r"/(?:read|reader|chapter)/\S+|/book/\d+/\d+\.html|/\d{1,4}_\d{1,8}/\d+\.html|/\d{1,4}/\d{2,8}/\d+\.html",
    re.IGNORECASE,
)
_CONTENT_SELECTORS = (
    "#reader-content",
    "#content",
    ".chapter-content",
    "article.reader-body",
    ".content",
    "#booktxt",
    "#chaptercontent",
    ".novelbody",
)
_TOC_BUTTON_SELECTORS = ("a.btn-list", "a.load_more")
_TOC_BUTTON_TEXT_HINTS = ("全部章节", "章节目录", "打开目录", "查看目录")
_MAX_DETAIL_BYTES = 2 * 1024 * 1024


def _normalize_url(raw: str) -> str:
    s = raw.strip()
    if not s:
        return ""
    if not re.match(r"^https?://", s, re.IGNORECASE):
        s = "https://" + s
    return s


def _same_origin(base_url: str, target_url: str) -> bool:
    bp = urlparse(base_url)
    tp = urlparse(target_url)
    return (
        tp.scheme.lower() in ("http", "https")
        and bool(tp.hostname)
        and bp.scheme.lower() == tp.scheme.lower()
        and bp.netloc.lower() == tp.netloc.lower()
    )


def _pick_toc_or_chapter_links(base_url: str, detail_html: str) -> tuple[str | None, str | None]:
    """Return (chapter_url, toc_url) from a book detail or TOC page."""
    soup = BeautifulSoup(detail_html, "lxml")

    def _clean_href(el: Any) -> str | None:
        raw = str(el.get("href") or "").strip()
        if not raw or raw.startswith(("javascript:", "#", "mailto:", "tel:")):
            return None
        full = urljoin(base_url, raw).split("#")[0]
        return full if _same_origin(base_url, full) else None

    toc_url: str | None = None
    for sel in _TOC_BUTTON_SELECTORS:
        el = soup.select_one(sel)
        if el is not None:
            cand = _clean_href(el)
            if cand and cand.rstrip("/") != base_url.rstrip("/"):
                toc_url = cand
                break
    if toc_url is None:
        for a in soup.find_all("a", href=True):
            txt = a.get_text(" ", strip=True)
            if txt and len(txt) <= 12 and any(h in txt for h in _TOC_BUTTON_TEXT_HINTS):
                cand = _clean_href(a)
                if cand and cand.rstrip("/") != base_url.rstrip("/"):
                    toc_url = cand
                    break

    chapter_url: str | None = None
    for sel in _TOC_ITEM_SELECTORS:
        for a in soup.select(sel):
            cand = _clean_href(a)
            if cand:
                chapter_url = cand
                break
        if chapter_url:
            break

    if chapter_url is None:
        for a in soup.find_all("a", href=True):
            cand = _clean_href(a)
            if cand and _CHAPTER_PATH_RE.search(urlparse(cand).path):
                chapter_url = cand
                break

    return chapter_url, toc_url


def _extract_main_prose(html: str) -> str:
    """Extract likely chapter body text for font-obfuscation & emptiness checks."""
    soup = BeautifulSoup(html, "lxml")
    for sel in _CONTENT_SELECTORS:
        el = soup.select_one(sel)
        if el is not None:
            txt = el.get_text("\n", strip=True)
            if len(txt) >= 80:
                return txt

    best = ""
    for tag in soup.find_all(["div", "article"]):
        if len(tag.find_all("div")) > 4:
            continue
        txt = tag.get_text("\n", strip=True)
        if len(txt) > len(best):
            best = txt
    return best


def _format_exc(exc: Exception) -> str:
    msg = str(exc).strip()
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


def _build_issue(code: str, severity: Literal["error", "warning"], message: str) -> dict[str, str]:
    return {"code": code, "severity": severity, "message": message}


async def preflight_site(
    url: str,
    *,
    timeout: float = 10.0,
    deep_sample: bool = True,
    verify_ssl: bool = True,
    profiles_root: Path | None = None,
) -> dict[str, Any]:
    """Run a fast HTTP-only health & pitfall check on a single novel website URL."""
    t0 = time.monotonic()
    norm_url = _normalize_url(url)
    issues: list[dict[str, str]] = []
    res: dict[str, Any] = {
        "url": url,
        "normalizedUrl": norm_url,
        "finalUrl": norm_url,
        "title": "",
        "statusCode": None,
        "charset": None,
        "latencyMs": 0,
        "searchMode": "none",
        "searchEndpoint": None,
        "exploreCount": 0,
        "sampleBookUrl": None,
        "sampleChapterUrl": None,
        "proseChars": None,
        "obfuscationRatio": None,
        "issues": issues,
        "verdict": "reject",
        "verdictLabel": "建议放弃",
        "reason": "",
    }

    def _finish() -> dict[str, Any]:
        res["latencyMs"] = int((time.monotonic() - t0) * 1000)
        has_err = any(i["severity"] == "error" for i in issues)
        if has_err:
            res["verdict"] = "reject"
            res["verdictLabel"] = "建议放弃"
            first_err = next(i for i in issues if i["severity"] == "error")
            res["reason"] = first_err["message"]
        elif res["searchMode"] != "none" or (
            res["exploreCount"] >= 2 and res["proseChars"] is not None and res["proseChars"] >= 60
        ):
            res["verdict"] = "recommended"
            res["verdictLabel"] = "推荐生成"
            parts: list[str] = []
            if res["searchMode"] != "none":
                parts.append("可识别搜索入口")
            if res["exploreCount"] > 0:
                parts.append(f"含 {res['exploreCount']} 个发现分类")
            if res["proseChars"] is not None:
                parts.append(f"正文抽检正常 ({res['proseChars']} 字)")
            res["reason"] = "、".join(parts) if parts else "页面为干净静态 HTML，适合生成声明式书源。"
        elif res["searchMode"] == "none" and res["exploreCount"] >= 2 and res["proseChars"] is None:
            res["verdict"] = "caution"
            res["verdictLabel"] = "谨慎尝试"
            if not any(i["code"] == "NO_STATIC_PROSE_AND_NO_SEARCH" for i in issues):
                issues.append(
                    _build_issue(
                        "NO_STATIC_PROSE_AND_NO_SEARCH",
                        "warning",
                        "首页无自动搜索表单且未抽检到静态正文，可能是纯 API/前端渲染大站，建议人工确认。",
                    )
                )
            res["reason"] = "首页无自动搜索表单且未抽检到静态正文，可能是纯 API/前端渲染大站，建议人工确认。"
        else:
            res["verdict"] = "caution"
            res["verdictLabel"] = "谨慎尝试"
            if not any(i["code"] == "NO_DISCOVERY_ENTRY" for i in issues):
                issues.append(
                    _build_issue(
                        "NO_DISCOVERY_ENTRY",
                        "warning",
                        "首页未自动探测到搜索框或足够的分类发现链接，可能需要手动填写详情/搜索地址。",
                    )
                )
            res["reason"] = "未发现明显反爬，但缺少自动探测到的找书入口，建议手动核查后再生成。"
        return res

    if not norm_url:
        issues.append(_build_issue("INVALID_URL", "error", "网址为空或格式无效。"))
        return _finish()

    try:
        home = await fetch_with_http(
            norm_url,
            timeout=timeout,
            verify_ssl=verify_ssl,
            profiles_root=profiles_root,
        )
    except Exception as exc:
        issues.append(_build_issue("FETCH_ERROR", "error", f"请求首页失败：{_format_exc(exc)}"))
        return _finish()

    res["finalUrl"] = home.final_url
    res["statusCode"] = home.status_code
    res["charset"] = home.charset

    if is_anti_bot_challenge(home.status_code, home.text):
        issues.append(
            _build_issue(
                "ANTI_BOT_CHALLENGE",
                "error",
                f"命中 Cloudflare/WAF/验证码人机拦截（HTTP {home.status_code}），不适合免登录声明式书源。",
            )
        )
        return _finish()

    if home.status_code >= 400:
        issues.append(_build_issue("HTTP_ERROR", "error", f"首页返回异常状态码 HTTP {home.status_code}。"))
        return _finish()

    soup = BeautifulSoup(home.text, "lxml")
    if soup.title and soup.title.string:
        res["title"] = soup.title.string.strip()[:80]

    home_spa = detect_spa_redirect_shell(norm_url, home.final_url, home.text)
    if home_spa is not None:
        issues.append(_build_issue(home_spa["code"], "error", home_spa["message"]))
        return _finish()

    # Search detection: form -> inline JS -> up to 2 external scripts
    form_info = _infer_search_form(home.final_url, home.text)
    if form_info is not None:
        res["searchMode"] = "form"
        res["searchEndpoint"] = f"{form_info[1]}?{form_info[2]}="
    else:
        js_inline = _infer_js_search_endpoint(home.final_url, home.text, [])
        if js_inline is not None:
            res["searchMode"] = "js_inline"
            res["searchEndpoint"] = f"{js_inline[1]}?{js_inline[2]}="
        else:
            js_texts: list[str] = []
            for s_url in _extract_candidate_script_urls(home.final_url, home.text, max_scripts=2):
                try:
                    sfp = await fetch_with_http(
                        s_url,
                        timeout=min(timeout, 6.0),
                        verify_ssl=verify_ssl,
                        referer=home.final_url,
                        profiles_root=profiles_root,
                    )
                    if 200 <= sfp.status_code < 400 and sfp.text:
                        js_texts.append(sfp.text)
                except Exception:
                    continue
            if js_texts:
                js_spa = detect_spa_redirect_shell(norm_url, home.final_url, home.text, js_texts)
                if js_spa is not None:
                    issues.append(_build_issue(js_spa["code"], "error", js_spa["message"]))
                js_ext = _infer_js_search_endpoint(home.final_url, home.text, js_texts)
                if js_ext is not None:
                    res["searchMode"] = "js_external"
                    res["searchEndpoint"] = f"{js_ext[1]}?{js_ext[2]}="

    nav_links = extract_explore_nav_links(home.final_url, home.text, max_links=20)
    res["exploreCount"] = len(nav_links)

    sample_book_url = _pick_book_link_from_homepage(home.final_url, home.text)
    res["sampleBookUrl"] = sample_book_url

    has_err_already = any(i["severity"] == "error" for i in issues)
    if deep_sample and sample_book_url and not has_err_already:
        try:
            detail_fp = await fetch_with_http(
                sample_book_url,
                timeout=min(timeout, 8.0),
                verify_ssl=verify_ssl,
                referer=home.final_url,
                profiles_root=profiles_root,
            )
            if detail_fp.byte_size > _MAX_DETAIL_BYTES:
                issues.append(
                    _build_issue(
                        "OVERSIZED_PAGE",
                        "warning",
                        f"详情页体积达 {detail_fp.byte_size // 1024} KB（超过 2 MB 快照上限）。",
                    )
                )
            if is_anti_bot_challenge(detail_fp.status_code, detail_fp.text):
                issues.append(
                    _build_issue(
                        "ANTI_BOT_CHALLENGE",
                        "error",
                        f"详情页命中反爬拦截（HTTP {detail_fp.status_code}）。",
                    )
                )
                return _finish()
            d_spa = detect_spa_redirect_shell(sample_book_url, detail_fp.final_url, detail_fp.text)
            if d_spa is not None:
                issues.append(_build_issue(d_spa["code"], "error", d_spa["message"]))
                return _finish()

            ch_url, toc_url = _pick_toc_or_chapter_links(detail_fp.final_url, detail_fp.text)
            if not ch_url and toc_url:
                try:
                    toc_fp = await fetch_with_http(
                        toc_url,
                        timeout=min(timeout, 8.0),
                        verify_ssl=verify_ssl,
                        referer=detail_fp.final_url,
                        profiles_root=profiles_root,
                    )
                    if not is_anti_bot_challenge(toc_fp.status_code, toc_fp.text):
                        ch_url, _ = _pick_toc_or_chapter_links(toc_fp.final_url, toc_fp.text)
                except Exception:
                    pass

            if ch_url:
                res["sampleChapterUrl"] = ch_url
                ch_fp = await fetch_with_http(
                    ch_url,
                    timeout=min(timeout, 8.0),
                    verify_ssl=verify_ssl,
                    referer=detail_fp.final_url,
                    profiles_root=profiles_root,
                )
                if is_anti_bot_challenge(ch_fp.status_code, ch_fp.text):
                    issues.append(
                        _build_issue(
                            "ANTI_BOT_CHALLENGE",
                            "error",
                            f"正文页命中反爬拦截（HTTP {ch_fp.status_code}）。",
                        )
                    )
                    return _finish()
                c_spa = detect_spa_redirect_shell(ch_url, ch_fp.final_url, ch_fp.text)
                if c_spa is not None:
                    issues.append(_build_issue(c_spa["code"], "error", c_spa["message"]))
                    return _finish()
                prose = _extract_main_prose(ch_fp.text)
                res["proseChars"] = len(prose)
                obf = detect_content_obfuscation(prose)
                if obf is not None:
                    res["obfuscationRatio"] = obf["ratio"]
                    issues.append(
                        _build_issue(
                            "CONTENT_FONT_OBFUSCATION_SUSPECTED",
                            "error",
                            (
                                f"正文抽检发现 {obf['count']}/{obf['total']} ({obf['ratio']*100:.1f}%) 个"
                                "生僻/私用区字符，疑似字体混淆反爬；Legado 手机端会显示乱码。"
                            ),
                        )
                    )
        except Exception as exc:
            issues.append(_build_issue("SAMPLE_FETCH_WARNING", "warning", f"抽检详情/正文失败：{_format_exc(exc)}"))

    return _finish()


async def preflight_sites_batch(
    urls: list[str],
    *,
    concurrency: int = 5,
    timeout: float = 10.0,
    deep_sample: bool = True,
    verify_ssl: bool = True,
    profiles_root: Path | None = None,
) -> dict[str, Any]:
    """Screen up to 20 site URLs concurrently and summarize verdicts."""
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in urls:
        u = raw.strip()
        if not u:
            continue
        norm = _normalize_url(u)
        key = norm.rstrip("/").lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(u)
        if len(cleaned) >= 20:
            break

    sem = asyncio.Semaphore(max(1, min(concurrency, 8)))

    async def _run_one(target: str) -> dict[str, Any]:
        async with sem:
            return await preflight_site(
                target,
                timeout=timeout,
                deep_sample=deep_sample,
                verify_ssl=verify_ssl,
                profiles_root=profiles_root,
            )

    results = await asyncio.gather(*(_run_one(u) for u in cleaned))
    rec_count = sum(1 for r in results if r["verdict"] == "recommended")
    caution_count = sum(1 for r in results if r["verdict"] == "caution")
    reject_count = sum(1 for r in results if r["verdict"] == "reject")
    return {
        "total": len(results),
        "recommended": rec_count,
        "caution": caution_count,
        "reject": reject_count,
        "results": list(results),
    }
