"""Proxy- & real-site-friendly HTTP + Playwright fetcher and 4-stage auto-crawler."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

from core import runner
from core.heuristics import suggest_full_spec
from core.runner import PageSample
from core.source_spec import SourceSpec, validate_source

FetchMode = Literal["auto", "http", "browser"]

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_META_CHARSET_RE = re.compile(rb'<meta[^>]+charset=["\']?\s*([A-Za-z0-9._-]+)', re.IGNORECASE)
_META_CT_RE = re.compile(
    rb'<meta[^>]+http-equiv=["\']?content-type["\']?[^>]+content=["\'][^"\']*charset=([A-Za-z0-9._-]+)',
    re.IGNORECASE,
)
_JS_CHALLENGE_MARKERS = (
    "just a moment",
    "cf-browser-verification",
    "__cf_chl",
    "challenge-platform",
    "enable javascript",
    "checking your browser",
    "window.location.href",
    "window.location.replace",
)
_SEARCH_INPUT_NAMES = ("q", "kw", "key", "keyword", "searchkey", "searchword", "word", "wd", "s", "title", "name")


class AntiBotChallengeError(RuntimeError):
    """Raised when an HTTP response is clearly gated by Cloudflare/CAPTCHA (never auto-bypassed)."""


@dataclass
class FetchedPage:
    url: str
    final_url: str
    status_code: int
    text: str
    byte_size: int
    sha256: str
    charset: str
    sample_format: Literal["html", "json"]
    fetch_mode: Literal["http", "browser"]
    request_method: str = "GET"
    request_body_sha256: str | None = None
    request_meta: dict[str, Any] | None = None
    notes: list[str] = field(default_factory=list)


def safe_profile_dir(profiles_root: Path, url: str) -> Path:
    host = (urlparse(url).hostname or "default").lower()
    safe = re.sub(r"[^a-z0-9._-]+", "_", host).strip("_") or "default"
    path = profiles_root / safe
    path.mkdir(parents=True, exist_ok=True)
    return path


def _normalize_charset_name(raw: str | None) -> str | None:
    if not raw:
        return None
    low = raw.strip().lower().strip("\"'")
    if low in ("utf-8", "utf8"):
        return "utf-8"
    if low in ("gbk", "gb2312", "gb18030", "cp936"):
        return "gbk"
    return None


def decode_response_bytes(
    raw: bytes,
    *,
    requested_charset: str = "auto",
    content_type: str | None = None,
) -> tuple[str, str, Literal["html", "json"]]:
    """Decode bytes cleanly with explicit charset, header/meta sniffing, and JSON detection."""
    ct_low = (content_type or "").lower()
    req_norm = _normalize_charset_name(requested_charset)

    chosen: str | None = req_norm
    if chosen is None and content_type:
        m = re.search(r"charset=([A-Za-z0-9._-]+)", ct_low)
        if m:
            chosen = _normalize_charset_name(m.group(1))
    if chosen is None:
        head = raw[:4096]
        m = _META_CHARSET_RE.search(head) or _META_CT_RE.search(head)
        if m:
            chosen = _normalize_charset_name(m.group(1).decode("ascii", errors="ignore"))

    if chosen == "gbk":
        text = raw.decode("gb18030", errors="replace")
        final_charset = "gbk"
    elif chosen == "utf-8":
        text = raw.decode("utf-8", errors="replace")
        final_charset = "utf-8"
    else:
        try:
            text = raw.decode("utf-8", errors="strict")
            final_charset = "utf-8"
        except UnicodeDecodeError:
            text = raw.decode("gb18030", errors="replace")
            final_charset = "gbk"

    stripped = text.lstrip()
    is_json = "application/json" in ct_low or ct_low.endswith("+json")
    if not is_json and stripped.startswith(("{", "[")):
        try:
            json.loads(stripped)
            is_json = True
        except json.JSONDecodeError:
            is_json = False

    return text, final_charset, ("json" if is_json else "html")


_ANTI_BOT_CHALLENGE_MARKERS = (
    "just a moment",
    "cf-browser-verification",
    "__cf_chl",
    "challenge-platform",
    "turnstile",
    "verify you are human",
    "checking your browser",
)
_BOOK_LINK_PATH_RE = re.compile(
    r"/(?:book|info|novel|b|read|ebooks|biquge|xiaoshuo)/[^/?#]{1,80}|(?<!/sort)(?<!/list)(?<!/class)(?<!/rank)(?<!/top)/\d{1,4}_\d{1,8}/?$|(?<!/sort)(?<!/list)(?<!/class)(?<!/rank)(?<!/top)/\d{1,4}/\d{2,8}/?$",
    re.IGNORECASE,
)


def is_anti_bot_challenge(status_code: int, text: str) -> bool:
    """Return True when the HTTP response is clearly a Cloudflare/CAPTCHA anti-bot challenge."""
    head = (text or "")[:6000].lower()
    if any(m in head for m in _ANTI_BOT_CHALLENGE_MARKERS):
        return True
    if status_code in (403, 503) and ("cloudflare" in head or "captcha" in head):
        return True
    if status_code == 202 and len(head.strip()) < 1500 and (
        "probe.js" in head or ("<script" in head and "<body></body>" in re.sub(r"\s+", "", head))
    ):
        return True
    return False


_EXPLORE_SKIP_PATHS = (
    "/info/",
    "/book/",
    "/reader/",
    "/read/",
    "/chapter/",
    "/search",
    "/login",
    "/register",
    "/user",
    "/account",
    "/history",
    "/bookshelf",
    "/mybook",
    "/shelf",
    "/about",
    "/privacy",
    "/terms",
    "/dmca",
    "/contact",
    "/help",
)
_EXPLORE_GOOD_PATH_HINTS = (
    "category",
    "cat",
    "sort",
    "class",
    "rank",
    "top",
    "list",
    "finish",
    "complete",
    "type",
    "tag",
    "quanben",
    "wanjie",
    "fenlei",
    "paihang",
    "shuku",
    "library",
    "catalog",
    "all",
    "hot",
    "new",
)
_EXPLORE_GOOD_TITLE_HINTS = (
    "排行",
    "榜单",
    "完结",
    "完本",
    "分类",
    "书库",
    "全部",
    "最新",
    "热门",
    "精选",
    "推荐",
    "玄幻",
    "都市",
    "言情",
    "仙侠",
    "科幻",
    "悬疑",
    "同人",
    "短篇",
    "长篇",
    "轻小说",
)


def extract_explore_nav_links(base_url: str, home_html: str, *, max_links: int = 30) -> list[dict[str, str]]:
    """Extract likely same-origin category/ranking/list navigation links from homepage HTML."""
    soup = BeautifulSoup(home_html, "lxml")
    base_parsed = urlparse(base_url)
    base_origin = f"{base_parsed.scheme.lower()}://{base_parsed.netloc.lower()}"
    base_clean = base_url.split("#")[0].rstrip("/")

    scored: dict[str, tuple[int, str]] = {}
    for a in soup.find_all("a", href=True):
        raw_href = str(a["href"]).strip()
        if not raw_href or raw_href.startswith(("javascript:", "#", "mailto:", "tel:")):
            continue
        title = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
        if not title or len(title) > 16:
            continue
        if any(tok in title for tok in ("::", "&&", "\r", "\n")):
            continue
        full = urljoin(base_url, raw_href).split("#")[0]
        parsed = urlparse(full)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            continue
        origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
        if origin != base_origin:
            continue
        if full.rstrip("/") == base_clean:
            continue
        path_low = (parsed.path or "/").lower()
        if any(skip in path_low for skip in _EXPLORE_SKIP_PATHS):
            continue
        if path_low.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".css", ".js", ".ico")):
            continue

        score = 0
        if any(h in path_low for h in _EXPLORE_GOOD_PATH_HINTS):
            score += 4
        if any(h in title for h in _EXPLORE_GOOD_TITLE_HINTS):
            score += 3
        if a.find_parent(("nav", "header")) is not None:
            score += 2
        if parsed.query:
            score -= 1
        if score <= 0:
            continue
        prev = scored.get(full)
        if prev is None or score > prev[0]:
            scored[full] = (score, title)

    ordered = sorted(scored.items(), key=lambda kv: (-kv[1][0], kv[0]))
    return [{"title": title, "url": url} for url, (_score, title) in ordered[:max_links]]


def detect_spa_redirect_shell(
    requested_url: str,
    final_url: str,
    html: str,
    js_texts: list[str] | None = None,
) -> dict[str, str] | None:
    """Detect Hash SPA empty shells, cross-origin rotating mirror redirects, and obfuscated JS crypto shells."""
    req_host = (urlparse(requested_url).hostname or "").lower().removeprefix("www.")
    fin_host = (urlparse(final_url).hostname or "").lower().removeprefix("www.")
    stripped_html = (html or "").strip()
    html_low = stripped_html.lower()

    # 1. Cross-origin redirect into a Hash SPA or tiny shell page
    if req_host and fin_host and req_host != fin_host and ("#/" in final_url or len(stripped_html) < 3000):
        return {
            "code": "CROSS_ORIGIN_HASH_SPA",
            "message": f"页面跨域跳转到 {final_url}（疑似轮换镜像/SPA 壳站），声明式书源无法稳定直连。",
        }

    # 2. Empty Hash SPA shell on same origin
    soup = BeautifulSoup(stripped_html, "lxml") if stripped_html else None
    inline_scripts: list[str] = []
    vis_len = 0
    if soup is not None:
        for sc in soup.find_all("script"):
            if not sc.get("src") and sc.string:
                inline_scripts.append(sc.string)
        body_clone = BeautifulSoup(stripped_html, "lxml")
        for tag in body_clone.find_all(["script", "style", "noscript"]):
            tag.decompose()
        vis_len = len(body_clone.get_text(" ", strip=True))

    if "#/" in final_url and vis_len < 300:
        return {
            "code": "HASH_SPA_SHELL",
            "message": "页面为纯前端 Hash SPA（#/...），服务端未返回正文或列表 HTML。",
        }

    if (
        len(stripped_html) < 3000
        and vis_len < 150
        and "<script" in html_low
        and any(m in html_low for m in ('id="app"', "id='app'", 'id="root"', "id='root'", 'href="/#/', "read.js"))
    ):
        return {
            "code": "HASH_SPA_SHELL",
            "message": "页面仅返回极简前端空壳 HTML，真实内容依赖 JS 动态渲染。",
        }

    # 3. Inspect inline + fetched JS for mirror-rotating SPA search or obfuscated CryptoJS
    combined = "\n".join(inline_scripts + [t for t in (js_texts or []) if t])
    if combined:
        comb_low = combined.lower()
        if ("getsite" in comb_low and "#/search" in comb_low) or re.search(
            r"location\.href\s*=\s*['\"]https?://[^'\"]+/#/search",
            combined,
            re.IGNORECASE,
        ):
            return {
                "code": "SPA_REDIRECT_SHELL",
                "message": "站点脚本将搜索/阅读跳转至外部轮换镜像的 Hash SPA 壳站（如 bqg 镜像群），不适合做声明式书源。",
            }
        if (
            "cryptojs" in comb_low
            and ("aes" in comb_low or "md5" in comb_low)
            and len(re.findall(r"_0x[0-9a-f]{4,}", combined, re.IGNORECASE)) >= 5
        ):
            return {
                "code": "OBFUSCATED_JS_CRYPTO_SHELL",
                "message": "站点脚本包含混淆加密逻辑（CryptoJS AES/MD5 + JS Obfuscator），无法用声明式规则解析。",
            }

    return None


_NON_BOOK_PATH_SEG_RE = re.compile(
    r"(?:^|/|_)(?:bookclass|category|cat|sort|list|rank|ranking|top|vip|all|index|tag|search|login|register|user|shelf|mybook|history|author)(?:[./_-]|$)",
    re.IGNORECASE,
)


def _pick_book_link_from_homepage(base_url: str, home_html: str) -> str | None:
    """Fallback when homepage has no search <form>: find the first likely same-origin book detail link."""
    soup = BeautifulSoup(home_html, "lxml")
    base_host = (urlparse(base_url).hostname or "").lower()
    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        if not href or href.startswith(("javascript:", "#", "mailto:")):
            continue
        target = urljoin(base_url, href).split("#")[0]
        parsed = urlparse(target)
        if parsed.scheme.lower() not in ("http", "https"):
            continue
        if (parsed.hostname or "").lower() != base_host:
            continue
        if _NON_BOOK_PATH_SEG_RE.search(parsed.path):
            continue
        if _BOOK_LINK_PATH_RE.search(parsed.path):
            return target
    return None


def _pick_homepage_book_title(base_url: str, home_html: str) -> str | None:
    """Extract a clean 2-4 char book-title keyword from the first same-origin book link on homepage."""
    soup = BeautifulSoup(home_html, "lxml")
    base_host = (urlparse(base_url).hostname or "").lower()
    fallback: str | None = None
    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        if not href or href.startswith(("javascript:", "#", "mailto:")):
            continue
        target = urljoin(base_url, href).split("#")[0]
        parsed = urlparse(target)
        if parsed.scheme.lower() not in ("http", "https"):
            continue
        if (parsed.hostname or "").lower() != base_host:
            continue
        if _NON_BOOK_PATH_SEG_RE.search(parsed.path):
            continue
        if not _BOOK_LINK_PATH_RE.search(parsed.path):
            continue
        raw_txt = re.sub(r"[《》【】「」『』\[\]()（）\s]+", "", a.get_text(" ", strip=True))
        if len(raw_txt) < 2:
            continue
        if any(skip in raw_txt for skip in ("点击", "阅读", "目录", "开始", "更多", "全部", "排行", "完本", "书架")):
            continue
        if 2 <= len(raw_txt) <= 4:
            return raw_txt
        if fallback is None:
            fallback = raw_txt[:4]
    return fallback


def _needs_browser_fallback(status_code: int, text: str, sample_format: str) -> str | None:
    if sample_format == "json" and 200 <= status_code < 300:
        return None
    if status_code in (403, 429, 503, 520, 521, 522):
        return f"HTTP {status_code}"
    stripped = text.strip()
    if len(stripped) < 400:
        low = stripped.lower()
        if any(m in low for m in _JS_CHALLENGE_MARKERS):
            return "JS challenge / redirect detected"
        if not stripped or ("<html" not in low and "<body" not in low and "<div" not in low):
            return f"Tiny/empty response ({len(stripped)} chars)"
    low_head = stripped[:4000].lower()
    if "just a moment" in low_head or "cf-browser-verification" in low_head or "__cf_chl" in low_head:
        return "Cloudflare/anti-bot challenge page"
    return None


def _build_request_headers(extra_headers: dict[str, str] | None = None, referer: str | None = None) -> dict[str, str]:
    headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if referer:
        headers["Referer"] = referer
    if extra_headers:
        for k, v in extra_headers.items():
            if k and v:
                headers[str(k)] = str(v)
    return headers


def _load_profile_cookies_sync(profiles_root: Path, url: str) -> dict[str, str]:
    """Read optional exported cookie cache saved after interactive browser login."""
    pdir = safe_profile_dir(profiles_root, url)
    cookie_file = pdir / "cookies.json"
    if not cookie_file.is_file():
        return {}
    try:
        items = json.loads(cookie_file.read_text(encoding="utf-8"))
    except Exception:
        return {}
    host = (urlparse(url).hostname or "").lower()
    jar: dict[str, str] = {}
    if isinstance(items, list):
        for c in items:
            if not isinstance(c, dict):
                continue
            domain = str(c.get("domain") or "").lstrip(".").lower()
            if not domain or host == domain or host.endswith("." + domain):
                name = c.get("name")
                val = c.get("value")
                if name and val is not None:
                    jar[str(name)] = str(val)
    return jar


async def fetch_with_http(
    url: str,
    *,
    method: str = "GET",
    form_data: dict[str, str] | None = None,
    charset: str = "auto",
    timeout: float = 15.0,
    verify_ssl: bool = True,
    headers: dict[str, str] | None = None,
    referer: str | None = None,
    profiles_root: Path | None = None,
) -> FetchedPage:
    """Fetch page via httpx honoring system proxy / VPN Fake-IP (trust_env=True)."""
    req_method = method.upper()
    req_headers = _build_request_headers(headers, referer=referer)
    cookies = _load_profile_cookies_sync(profiles_root, url) if profiles_root else {}
    body_bytes: bytes | None = None
    body_sha: str | None = None
    if req_method == "POST" and form_data is not None:
        from urllib.parse import urlencode

        enc = "gb18030" if _normalize_charset_name(charset) == "gbk" else "utf-8"
        encoded_pairs = [(k, v.encode(enc, errors="replace")) for k, v in form_data.items()]
        body_bytes = urlencode(encoded_pairs).encode("ascii")
        body_sha = hashlib.sha256(body_bytes).hexdigest()
        req_headers.setdefault("Content-Type", f"application/x-www-form-urlencoded; charset={'gbk' if enc == 'gb18030' else 'utf-8'}")

    async with httpx.AsyncClient(
        follow_redirects=True,
        trust_env=True,
        verify=verify_ssl,
        timeout=httpx.Timeout(timeout),
        cookies=cookies or None,
    ) as client:
        resp = await client.request(req_method, url, headers=req_headers, content=body_bytes)
        raw = resp.content
        text, final_charset, sample_format = decode_response_bytes(
            raw,
            requested_charset=charset,
            content_type=resp.headers.get("content-type"),
        )
        utf8_raw = text.encode("utf-8")
        return FetchedPage(
            url=url,
            final_url=str(resp.url),
            status_code=resp.status_code,
            text=text,
            byte_size=len(utf8_raw),
            sha256=hashlib.sha256(utf8_raw).hexdigest(),
            charset=final_charset,
            sample_format=sample_format,
            fetch_mode="http",
            request_method=req_method,
            request_body_sha256=body_sha,
        )


async def fetch_with_browser(
    url: str,
    *,
    profiles_root: Path,
    timeout: float = 25.0,
    wait_ms: int = 1200,
    browser_channel: str | None = None,
) -> FetchedPage:
    """Fetch page with persistent Playwright Chromium profile (headless)."""
    profile_dir = safe_profile_dir(profiles_root, url)
    launch_kwargs: dict[str, Any] = {
        "user_data_dir": str(profile_dir),
        "headless": True,
        "viewport": {"width": 1280, "height": 800},
        "user_agent": DEFAULT_UA,
    }
    if browser_channel:
        launch_kwargs["channel"] = browser_channel

    async with async_playwright() as pw:
        try:
            ctx = await pw.chromium.launch_persistent_context(**launch_kwargs)
        except Exception as exc:
            if browser_channel is None and "Executable doesn't exist" in str(exc):
                launch_kwargs["channel"] = "chrome"
                ctx = await pw.chromium.launch_persistent_context(**launch_kwargs)
            else:
                raise
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=int(timeout * 1000))
            if wait_ms > 0:
                await page.wait_for_timeout(wait_ms)
            html = await page.content()
            final_url = page.url
            status = resp.status if resp is not None else 200
            # Persist cookies snapshot for httpx reuse
            try:
                cookies = await ctx.cookies()
                (profile_dir / "cookies.json").write_text(
                    json.dumps(cookies, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except Exception:
                pass
        finally:
            await ctx.close()

    utf8_raw = html.encode("utf-8")
    return FetchedPage(
        url=url,
        final_url=final_url,
        status_code=status,
        text=html,
        byte_size=len(utf8_raw),
        sha256=hashlib.sha256(utf8_raw).hexdigest(),
        charset="utf-8",
        sample_format="html",
        fetch_mode="browser",
        request_method="GET",
    )


async def fetch_page(
    url: str,
    *,
    mode: FetchMode = "auto",
    method: str = "GET",
    form_data: dict[str, str] | None = None,
    charset: str = "auto",
    timeout: float = 15.0,
    verify_ssl: bool = True,
    headers: dict[str, str] | None = None,
    referer: str | None = None,
    profiles_root: Path,
    browser_channel: str | None = None,
) -> FetchedPage:
    """Smart fetcher: HTTP first, auto-falling back to Playwright when blocked or JS-gated."""
    if mode == "browser":
        return await fetch_with_browser(
            url,
            profiles_root=profiles_root,
            timeout=max(timeout, 25.0),
            browser_channel=browser_channel,
        )

    http_err: str | None = None
    try:
        res = await fetch_with_http(
            url,
            method=method,
            form_data=form_data,
            charset=charset,
            timeout=timeout,
            verify_ssl=verify_ssl,
            headers=headers,
            referer=referer,
            profiles_root=profiles_root,
        )
        if mode == "http" or method.upper() == "POST":
            return res
        if is_anti_bot_challenge(res.status_code, res.text):
            raise AntiBotChallengeError(
                f"Blocked by Cloudflare/CAPTCHA/WAF anti-bot challenge (HTTP {res.status_code}); "
                "open manually in browser or paste HTML."
            )
        reason = _needs_browser_fallback(res.status_code, res.text, res.sample_format)
        if reason is None:
            return res
        http_err = reason
    except AntiBotChallengeError:
        raise
    except Exception as exc:
        if mode == "http" or method.upper() == "POST":
            raise
        http_err = f"HTTP error: {exc}"

    # Fallback to headless Playwright browser
    try:
        b_res = await fetch_with_browser(
            url,
            profiles_root=profiles_root,
            timeout=max(timeout, 25.0),
            browser_channel=browser_channel,
        )
        b_res.notes.append(f"Auto fallback to browser ({http_err})")
        return b_res
    except Exception as browser_exc:
        raise RuntimeError(f"HTTP failed ({http_err}) and browser fallback failed ({browser_exc})") from browser_exc


async def open_interactive_browser(
    url: str,
    *,
    profiles_root: Path,
    browser_channel: str | None = None,
) -> dict[str, Any]:
    """Open a visible persistent Chromium window for user login / captcha; save cookies on close."""
    profile_dir = safe_profile_dir(profiles_root, url)
    launch_kwargs: dict[str, Any] = {
        "user_data_dir": str(profile_dir),
        "headless": False,
        "viewport": {"width": 1280, "height": 840},
    }
    if browser_channel:
        launch_kwargs["channel"] = browser_channel

    async with async_playwright() as pw:
        try:
            ctx = await pw.chromium.launch_persistent_context(**launch_kwargs)
        except Exception as exc:
            if browser_channel is None and "Executable doesn't exist" in str(exc):
                launch_kwargs["channel"] = "chrome"
                ctx = await pw.chromium.launch_persistent_context(**launch_kwargs)
            else:
                raise
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            # Wait until user closes the browser window/page (max 5 minutes)
            closed_future = ctx.wait_for_event("close", timeout=300_000)
            await closed_future
        except Exception:
            pass
        finally:
            try:
                cookies = await ctx.cookies()
                (profile_dir / "cookies.json").write_text(
                    json.dumps(cookies, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except Exception:
                pass
            try:
                await ctx.close()
            except Exception:
                pass
    cookie_path = profile_dir / "cookies.json"
    count = 0
    if cookie_path.is_file():
        try:
            count = len(json.loads(cookie_path.read_text(encoding="utf-8")))
        except Exception:
            pass
    return {"ok": True, "profileDir": str(profile_dir), "savedCookies": count}


# ── Auto-crawl 4 stages ──────────────────────────────────────────────────────


def _extract_candidate_script_urls(base_url: str, home_html: str, *, max_scripts: int = 4) -> list[str]:
    """Return likely same-origin site JS URLs (skipping vendor/analytics bundles) for search endpoint sniffing."""
    soup = BeautifulSoup(home_html, "lxml")
    base_parsed = urlparse(base_url)
    base_origin = f"{base_parsed.scheme.lower()}://{base_parsed.netloc.lower()}"
    skip_hints = ("jquery", "lazyload", "bootstrap", "swiper", "analytics", "gtag", "baidu", "cnzz", "min.js")
    good_hints = ("common", "wap", "main", "site", "app", "search", "index")

    scored: dict[str, int] = {}
    for script in soup.find_all("script", src=True):
        raw_src = str(script["src"]).strip()
        if not raw_src or raw_src.startswith(("javascript:", "data:")):
            continue
        full = urljoin(base_url, raw_src).split("#")[0]
        parsed = urlparse(full)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            continue
        origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
        if origin != base_origin:
            continue
        path_low = (parsed.path or "").lower()
        if any(h in path_low for h in skip_hints):
            continue
        score = sum(2 for h in good_hints if h in path_low)
        prev = scored.get(full)
        if prev is None or score > prev:
            scored[full] = score

    ordered = sorted(scored.items(), key=lambda kv: (-kv[1], kv[0]))
    return [url for url, _score in ordered[:max_scripts]]


_JS_REDIRECT_RE = re.compile(
    r"(?:window\.)?location(?:\.href)?\s*=\s*['\"]([^'\"]+\?[^'\"]*?[A-Za-z0-9_.-]+=)['\"]"
    r"|location\.replace\(\s*['\"]([^'\"]+\?[^'\"]*?[A-Za-z0-9_.-]+=)['\"]",
    re.IGNORECASE,
)


def _infer_js_search_endpoint(
    base_url: str,
    home_html: str,
    js_texts: list[str] | None = None,
) -> tuple[str, str, str, list[dict[str, str]]] | None:
    """Infer GET search endpoint from non-<form> JS-triggered search inputs (e.g. onclick='searchdo()')."""
    soup = BeautifulSoup(home_html, "lxml")
    base_parsed = urlparse(base_url)
    base_origin = f"{base_parsed.scheme.lower()}://{base_parsed.netloc.lower()}"

    best_score = -1
    best_input = None
    for inp in soup.find_all("input"):
        if inp.find_parent("form") is not None:
            continue
        itype = str(inp.get("type") or "text").lower()
        name = str(inp.get("name") or "").strip()
        if itype in ("hidden", "submit", "button", "checkbox", "radio"):
            continue
        nl = name.lower()
        ph = str(inp.get("placeholder") or "").lower()
        score = 0
        if itype == "search":
            score += 5
        if nl in _SEARCH_INPUT_NAMES:
            score += 5
        elif any(k in nl for k in ("search", "key", "kw", "query", "book")):
            score += 3
        if any(k in ph for k in ("搜索", "书名", "作者", "search", "keyword")):
            score += 3
        if score > best_score:
            best_score = score
            best_input = inp

    if best_input is None or best_score < 3:
        return None

    handler_name: str | None = None
    containers = [best_input.parent]
    if best_input.parent is not None and best_input.parent.parent is not None:
        containers.append(best_input.parent.parent)
    for box in containers:
        if box is None:
            continue
        for el in box.find_all(["button", "input", "a"], attrs={"onclick": True}):
            onclick = str(el.get("onclick") or "").strip()
            m_fn = re.search(r"\b([A-Za-z_$][A-Za-z0-9_$]*)\s*\(", onclick)
            if m_fn:
                handler_name = m_fn.group(1)
                break
        if handler_name:
            break

    blobs: list[str] = []
    for sc in soup.find_all("script"):
        if not sc.get("src") and sc.string:
            blobs.append(sc.string)
    if js_texts:
        blobs.extend(t for t in js_texts if t)
    if not blobs:
        return None

    search_scopes: list[str] = []
    if handler_name:
        fn_re = re.compile(
            rf"function\s+{re.escape(handler_name)}\s*\([^)]*\)\s*\{{([^}}]{{0,1200}})\}}",
            re.DOTALL,
        )
        for blob in blobs:
            for m in fn_re.finditer(blob):
                search_scopes.append(m.group(1))
    search_scopes.extend(blobs)

    for scope in search_scopes:
        for m in _JS_REDIRECT_RE.finditer(scope):
            raw_tpl = (m.group(1) or m.group(2) or "").strip()
            if not raw_tpl or "?" not in raw_tpl:
                continue
            path_part, qs_part = raw_tpl.split("?", 1)
            if not qs_part.endswith("="):
                continue
            qs_no_eq = qs_part[:-1]
            if "&" in qs_no_eq:
                prefix_qs, kw_param = qs_no_eq.rsplit("&", 1)
                action_target = f"{path_part}?{prefix_qs}"
            else:
                kw_param = qs_no_eq
                action_target = path_part
            if not kw_param or not re.match(r"^[A-Za-z0-9_.-]+$", kw_param):
                continue
            resolved = urljoin(base_url, action_target).split("#")[0]
            rp = urlparse(resolved)
            if rp.scheme.lower() not in ("http", "https") or not rp.hostname:
                continue
            if f"{rp.scheme.lower()}://{rp.netloc.lower()}" != base_origin:
                continue
            return ("GET", resolved, kw_param, [])
    return None


def _infer_search_form(base_url: str, home_html: str) -> tuple[str, str, str, list[dict[str, str]]] | None:
    """Inspect homepage HTML for a search form -> (method, action_url, keyword_param, static_fields)."""
    soup = BeautifulSoup(home_html, "lxml")
    best_score = -1
    best: tuple[str, str, str, list[dict[str, str]]] | None = None
    for form in soup.find_all("form"):
        inputs = form.find_all("input")
        kw_input = None
        for inp in inputs:
            itype = str(inp.get("type") or "text").lower()
            name = str(inp.get("name") or "").strip()
            if not name or itype in ("hidden", "submit", "button", "checkbox", "radio"):
                continue
            nl = name.lower()
            ph = str(inp.get("placeholder") or "").lower()
            score = 0
            if itype == "search":
                score += 5
            if nl in _SEARCH_INPUT_NAMES:
                score += 5
            elif any(k in nl for k in ("search", "key", "kw", "query", "book")):
                score += 3
            if any(k in ph for k in ("搜索", "书名", "作者", "search", "keyword")):
                score += 3
            if score > best_score:
                best_score = score
                kw_input = name
                action = urljoin(base_url, str(form.get("action") or "/"))
                method = str(form.get("method") or "GET").upper()
                if method not in ("GET", "POST"):
                    method = "GET"
                static_fields: list[dict[str, str]] = []
                seen_names: set[str] = {kw_input}
                for other in inputs:
                    oname = str(other.get("name") or "").strip()
                    otype = str(other.get("type") or "text").lower()
                    if oname and oname not in seen_names and otype == "hidden":
                        static_fields.append({"name": oname, "value": str(other.get("value") or "")})
                        seen_names.add(oname)
                for sel_el in form.find_all("select"):
                    sname = str(sel_el.get("name") or "").strip()
                    if not sname or sname in seen_names:
                        continue
                    opts = sel_el.find_all("option")
                    chosen_val: str | None = None
                    for opt in opts:
                        if opt.has_attr("selected"):
                            val = str(opt.get("value") if opt.get("value") is not None else opt.get_text(strip=True)).strip()
                            if val:
                                chosen_val = val
                                break
                    if chosen_val is None:
                        for opt in opts:
                            val = str(opt.get("value") if opt.get("value") is not None else opt.get_text(strip=True)).strip()
                            if val:
                                chosen_val = val
                                break
                    if chosen_val is not None:
                        static_fields.append({"name": sname, "value": chosen_val})
                        seen_names.add(sname)
                best = (method, action, kw_input, static_fields)
    return best if best_score >= 3 else None


def _pick_first_url_from_stage(
    spec: SourceSpec | None,
    stage: str,
    sample: PageSample,
    base_url: str,
) -> tuple[str | None, str | None]:
    urls = _pick_first_urls_from_stage(spec, stage, sample, base_url)
    return (urls[0] if urls else None), None


def _filter_toc_chapter_urls(urls: list[str]) -> list[str]:
    """Exclude obvious non-chapter links (/author/, /sort/, /rank/, etc.) unless every item matches."""
    filtered = [u for u in urls if not _NON_BOOK_PATH_SEG_RE.search(urlparse(u).path)]
    return filtered if filtered else urls


def _pick_first_urls_from_stage(
    spec: SourceSpec | None,
    stage: str,
    sample: PageSample,
    base_url: str,
) -> list[str]:
    """Extract navigation URLs (first 2 items for TOC, first item otherwise) using spec or heuristics."""
    if spec is not None:
        try:
            res = runner.test_stage(spec, stage, sample)  # type: ignore[arg-type]
            if res.ok and res.extracted:
                if stage == "search" and isinstance(res.extracted, list):
                    u = res.extracted[0].get("bookUrl")
                    return [str(u)] if u else []
                if stage == "detail" and isinstance(res.extracted, dict):
                    u = res.extracted.get("tocUrl") or sample.pageUrl
                    return [str(u)] if u else []
                if stage == "toc" and isinstance(res.extracted, list):
                    raw_urls = [str(it.get("chapterUrl")) for it in res.extracted if it.get("chapterUrl")]
                    return _filter_toc_chapter_urls(raw_urls)[:2]
        except Exception:
            pass

    # Fallback: run heuristics on single stage
    try:
        from uuid import uuid4

        hs = suggest_full_spec({stage: sample}, base_url=base_url, name="auto", spec_id=str(uuid4()))  # type: ignore[arg-type]
        cand = hs.get("candidateSpec")
        val = validate_source(cand) if isinstance(cand, dict) else None
        if val and val.valid and val.spec is not None:
            res = runner.test_stage(val.spec, stage, sample)  # type: ignore[arg-type]
            if res.ok and res.extracted:
                if stage == "search" and isinstance(res.extracted, list):
                    u = res.extracted[0].get("bookUrl")
                    return [str(u)] if u else []
                if stage == "detail" and isinstance(res.extracted, dict):
                    u = res.extracted.get("tocUrl") or sample.pageUrl
                    return [str(u)] if u else []
                if stage == "toc" and isinstance(res.extracted, list):
                    raw_urls = [str(it.get("chapterUrl")) for it in res.extracted if it.get("chapterUrl")]
                    return _filter_toc_chapter_urls(raw_urls)[:2]
    except Exception:
        pass
    return []


_SAME_CHAPTER_SUFFIX_RE = re.compile(r"(?:_\d+\.html?|-\d+\.html?|[?&]page=\d+)$", re.IGNORECASE)
_CHAPTER_STEM_RE = re.compile(r"^(.*?)(?:_\d+|-\d+)?(\.html?)$", re.IGNORECASE)
_ACTIVE_PAGER_CLASSES = frozenset({"curr", "current", "active", "on"})


def _content_body_fingerprint(html: str) -> str:
    """Return whitespace-normalized body text from the primary content container for duplicate-page checks."""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup.find_all(["script", "style", "noscript"]):
        tag.decompose()
    for sel in ("#content", "#chapter-content", "#booktxt", "#txt", "#text", "article", ".read-content", ".content", "body"):
        node = soup.select_one(sel)
        if node is not None:
            txt = re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()
            if txt:
                return txt
    return ""


def _find_same_chapter_next_url(
    html: str,
    current_url: str,
    *,
    page_index: int,
    visited_urls: set[str] | None = None,
) -> str | None:
    """Fallback continuation matcher for both 1-based (_2.html) and 0-based (_1.html -> _2.html) suffixes."""
    cur_clean = current_url.split("#")[0]
    cur_parsed = urlparse(cur_clean)
    m_stem = _CHAPTER_STEM_RE.match(cur_parsed.path)
    cur_stem = m_stem.group(1) if m_stem else ""
    candidates_nums = (page_index + 1, page_index) if page_index >= 1 else (page_index + 1,)

    soup = BeautifulSoup(html, "lxml")
    anchors = soup.find_all("a", href=True)
    for next_num in candidates_nums:
        for a in anchors:
            cls_tokens = {str(c).lower() for c in (a.get("class") or [])}
            if cls_tokens & _ACTIVE_PAGER_CLASSES:
                continue
            href = str(a["href"]).strip()
            if not href or href.startswith(("javascript:", "#")):
                continue
            target = urljoin(current_url, href).split("#")[0]
            if target == cur_clean or not _SAME_CHAPTER_SUFFIX_RE.search(target):
                continue
            if visited_urls and target in visited_urls:
                continue
            tp = urlparse(target)
            if tp.scheme.lower() != cur_parsed.scheme.lower() or tp.netloc.lower() != cur_parsed.netloc.lower():
                continue
            if cur_stem and (
                tp.path == f"{cur_stem}_{next_num}{m_stem.group(2)}"
                or tp.path == f"{cur_stem}-{next_num}{m_stem.group(2)}"
            ):
                return target
            if tp.path == cur_parsed.path and re.search(rf"[?&]page={next_num}(?:&|$)", target, re.IGNORECASE):
                return target
    return None


def _find_next_page_link(html: str, current_url: str, *, keywords: tuple[str, ...]) -> str | None:
    soup = BeautifulSoup(html, "lxml")
    cur_clean = current_url.split("#")[0]
    for a in soup.find_all("a", href=True):
        txt = a.get_text(" ", strip=True)
        cls = " ".join(a.get("class") or []).lower()
        rel = " ".join(a.get("rel") or []).lower()
        if any(k in txt for k in keywords) or "next" in rel or "next-page" in cls or "toc-next" in cls:
            href = str(a["href"]).strip()
            if not href or href.startswith(("javascript:", "#")):
                continue
            target = urljoin(current_url, href)
            target_clean = target.split("#")[0]
            if target_clean == cur_clean:
                continue
            # If text says 下一章 (without 下一页/下页), only treat it as continuation when URL has same-chapter suffix or rel="next".
            if (
                "下一章" in txt
                and "下一页" not in txt
                and "下页" not in txt
                and "next" not in rel
                and not _SAME_CHAPTER_SUFFIX_RE.search(target_clean)
            ):
                continue
            return target
    return None


async def auto_crawl_stages(
    *,
    base_url: str,
    keyword: str = "",
    book_url: str | None = None,
    spec_dict: dict[str, Any] | None = None,
    mode: FetchMode = "auto",
    timeout: float = 15.0,
    verify_ssl: bool = True,
    profiles_root: Path,
    browser_channel: str | None = None,
    follow_pagination: bool = True,
) -> dict[str, Any]:
    """Discover and fetch up to 4 novel stages (+ page 2 for TOC/content when detected)."""
    spec: SourceSpec | None = None
    if isinstance(spec_dict, dict):
        v = validate_source(spec_dict)
        if v.valid:
            spec = v.spec

    captured: list[dict[str, Any]] = []
    notes: list[str] = []
    samples: dict[str, PageSample] = {}
    home_fp: FetchedPage | None = None

    async def _grab(stage: str, url: str, *, method: str = "GET", form_data: dict[str, str] | None = None, charset: str = "auto", referer: str | None = None, page_index: int = 0) -> FetchedPage | None:
        try:
            fp = await fetch_page(
                url,
                mode=mode,
                method=method,
                form_data=form_data,
                charset=charset,
                timeout=timeout,
                verify_ssl=verify_ssl,
                referer=referer,
                profiles_root=profiles_root,
                browser_channel=browser_channel,
            )
            captured.append({"stage": stage, "pageIndex": page_index, "page": fp})
            notes.extend(fp.notes)
            return fp
        except Exception as exc:
            notes.append(f"{stage}[p{page_index}] fetch failed ({url}): {exc}")
            return None

    # 1. Search stage (if keyword provided and not skipped)
    chosen_book_url = (book_url or "").strip() or None
    detected_form_info: tuple[str, str, str, list[dict[str, str]]] | None = None

    async def _run_form_search(
        f_info: tuple[str, str, str, list[dict[str, str]]],
        kw_val: str,
        *,
        h_fp: FetchedPage,
    ) -> FetchedPage | None:
        f_method, f_action, kw_param, static_fields = f_info
        norm_charset = "gbk" if h_fp.charset == "gbk" else "utf-8"
        if f_method == "POST":
            form_map = {f["name"]: f["value"] for f in static_fields}
            form_map[kw_param] = kw_val
            fp = await _grab(
                "search",
                f_action,
                method="POST",
                form_data=form_map,
                charset=h_fp.charset,
                referer=h_fp.final_url,
            )
            if fp is not None:
                fp.request_meta = {
                    "method": "POST",
                    "urlTemplate": f_action,
                    "charset": norm_charset,
                    "formFields": [
                        *[{"name": f["name"], "value": f["value"]} for f in static_fields],
                        {"name": kw_param, "value": "{keyword}"},
                    ],
                }
            return fp
        from urllib.parse import quote, urlencode

        params = [(f["name"], f["value"]) for f in static_fields]
        enc = "gb18030" if h_fp.charset == "gbk" else "utf-8"
        qs = "&".join(
            [urlencode(params)] + [f"{quote(kw_param)}={quote(kw_val.encode(enc))}"]
            if params
            else [f"{quote(kw_param)}={quote(kw_val.encode(enc))}"]
        )
        sep = "&" if "?" in f_action else "?"
        tpl_qs = "&".join(
            [urlencode(params)] + [f"{quote(kw_param)}={{keyword}}"]
            if params
            else [f"{quote(kw_param)}={{keyword}}"]
        )
        fp = await _grab(
            "search",
            f"{f_action}{sep}{qs}",
            charset=h_fp.charset,
            referer=h_fp.final_url,
        )
        if fp is not None:
            fp.request_meta = {
                "method": "GET",
                "urlTemplate": f"{f_action}{sep}{tpl_qs}",
                "charset": norm_charset,
            }
        return fp

    if keyword.strip():
        search_fp: FetchedPage | None = None
        if spec is not None:
            rendered = runner.render_search_request(spec, keyword.strip())
            form_map = None
            if rendered.method == "POST" and rendered.formFields:
                form_map = {k: v for k, v in rendered.formFields}
            search_fp = await _grab(
                "search",
                rendered.url,
                method=rendered.method,
                form_data=form_map,
                charset=spec.search.charset,
                referer=base_url,
            )
        else:
            home_fp = await _grab("_home", base_url)
            if home_fp is not None:
                captured.pop()  # don't store homepage as a stage snapshot
                form_info = _infer_search_form(home_fp.final_url, home_fp.text)
                if form_info is None and home_fp.sample_format == "html":
                    form_info = _infer_js_search_endpoint(home_fp.final_url, home_fp.text, [])
                    if form_info is None:
                        js_texts: list[str] = []
                        for s_url in _extract_candidate_script_urls(home_fp.final_url, home_fp.text):
                            try:
                                s_fp = await fetch_with_http(
                                    s_url,
                                    timeout=min(timeout, 8.0),
                                    verify_ssl=verify_ssl,
                                    referer=home_fp.final_url,
                                    profiles_root=profiles_root,
                                )
                                if 200 <= s_fp.status_code < 400 and s_fp.text:
                                    js_texts.append(s_fp.text)
                            except Exception:
                                continue
                        if js_texts:
                            form_info = _infer_js_search_endpoint(home_fp.final_url, home_fp.text, js_texts)
                    if form_info is not None:
                        notes.append(f"Detected JS search endpoint: {form_info[1]}?{form_info[2]}=")
                if form_info:
                    detected_form_info = form_info
                    search_fp = await _run_form_search(form_info, keyword.strip(), h_fp=home_fp)
                else:
                    notes.append("Could not auto-detect a search form on homepage; provide a bookUrl or search URL directly.")
                    if not chosen_book_url and home_fp.sample_format == "html":
                        fallback_book = _pick_book_link_from_homepage(home_fp.final_url, home_fp.text)
                        if fallback_book:
                            chosen_book_url = fallback_book
                            notes.append(f"Fallback: using homepage book link for 3-stage book-chain crawl ({fallback_book}).")
        if search_fp is not None:
            spa_s = detect_spa_redirect_shell(search_fp.url, search_fp.final_url, search_fp.text)
            if spa_s is not None:
                notes.append(f"[{spa_s['code']}] {spa_s['message']}")
            samples["search"] = PageSample(
                pageUrl=search_fp.final_url,
                requestedUrl=search_fp.url,
                stage="search",
                html=search_fp.text,
                sampleFormat=search_fp.sample_format,
                requestMethod=search_fp.request_method,
                requestBodySha256=search_fp.request_body_sha256,
            )
            if not chosen_book_url:
                picked, _ = _pick_first_url_from_stage(spec, "search", samples["search"], base_url)
                if picked:
                    chosen_book_url = picked
                elif detected_form_info is not None and home_fp is not None and home_fp.sample_format == "html":
                    retry_kw = _pick_homepage_book_title(home_fp.final_url, home_fp.text)
                    if retry_kw and retry_kw != keyword.strip():
                        notes.append(f"Search for '{keyword.strip()}' returned no bookUrl; retrying with homepage title '{retry_kw}'.")
                        prev_len = len(captured)
                        retry_fp = await _run_form_search(detected_form_info, retry_kw, h_fp=home_fp)
                        if retry_fp is not None:
                            retry_sample = PageSample(
                                pageUrl=retry_fp.final_url,
                                requestedUrl=retry_fp.url,
                                stage="search",
                                html=retry_fp.text,
                                sampleFormat=retry_fp.sample_format,
                                requestMethod=retry_fp.request_method,
                                requestBodySha256=retry_fp.request_body_sha256,
                            )
                            retry_picked, _ = _pick_first_url_from_stage(spec, "search", retry_sample, base_url)
                            if retry_picked:
                                # Remove the empty first search capture so retry becomes search[p0]
                                if prev_len > 0 and captured[prev_len - 1]["stage"] == "search":
                                    captured.pop(prev_len - 1)
                                samples["search"] = retry_sample
                                chosen_book_url = retry_picked
                            else:
                                # Drop unsuccessful retry capture
                                if len(captured) > prev_len:
                                    captured.pop()
                if not chosen_book_url:
                    if len(keyword.strip()) < 2:
                        notes.append(
                            "Search returned no book links for a 1-character keyword; many sites require 2+ characters (e.g. '末世' or '都市')."
                        )
                    notes.append("Search fetched, but could not automatically pick a bookUrl.")

    # Pre-fetch explore[0] if search produced no bookUrl, so discovery-first sites can still crawl stages 2-4.
    explore_captured = False
    if not chosen_book_url and home_fp is not None and home_fp.sample_format == "html":
        nav_links_early = extract_explore_nav_links(home_fp.final_url, home_fp.text)
        if nav_links_early:
            exp_fp_early = await _grab("explore", nav_links_early[0]["url"], referer=home_fp.final_url, page_index=0)
            explore_captured = True
            if exp_fp_early is not None:
                captured.append({"stage": "explore", "pageIndex": 1, "page": home_fp})
                if exp_fp_early.sample_format == "html":
                    fb_from_exp = _pick_book_link_from_homepage(exp_fp_early.final_url, exp_fp_early.text)
                    if fb_from_exp:
                        chosen_book_url = fb_from_exp
                        notes.append(f"Fallback: picked bookUrl from explore page ({fb_from_exp}).")
            else:
                captured.append({"stage": "explore", "pageIndex": 0, "page": home_fp})

    # 2. Detail stage
    if chosen_book_url:
        detail_fp = await _grab("detail", chosen_book_url, referer=base_url)
        if detail_fp is not None:
            samples["detail"] = PageSample(
                pageUrl=detail_fp.final_url,
                requestedUrl=detail_fp.url,
                stage="detail",
                html=detail_fp.text,
                sampleFormat=detail_fp.sample_format,
            )
            # 3. TOC stage (may be same page as detail)
            toc_url, _ = _pick_first_url_from_stage(spec, "detail", samples["detail"], base_url)
            if not toc_url:
                toc_url = detail_fp.final_url
            if toc_url == detail_fp.final_url:
                toc_fp = FetchedPage(
                    url=detail_fp.url,
                    final_url=detail_fp.final_url,
                    status_code=detail_fp.status_code,
                    text=detail_fp.text,
                    byte_size=detail_fp.byte_size,
                    sha256=detail_fp.sha256,
                    charset=detail_fp.charset,
                    sample_format=detail_fp.sample_format,
                    fetch_mode=detail_fp.fetch_mode,
                )
                captured.append({"stage": "toc", "pageIndex": 0, "page": toc_fp})
            else:
                toc_fp = await _grab("toc", toc_url, referer=detail_fp.final_url)

            if toc_fp is not None:
                samples["toc"] = PageSample(
                    pageUrl=toc_fp.final_url,
                    requestedUrl=toc_fp.url,
                    stage="toc",
                    html=toc_fp.text,
                    sampleFormat=toc_fp.sample_format,
                )
                if follow_pagination and toc_fp.sample_format == "html":
                    next_toc = _find_next_page_link(toc_fp.text, toc_fp.final_url, keywords=("下一页", "下页", "下一頁"))
                    if next_toc:
                        await _grab("toc", next_toc, referer=toc_fp.final_url, page_index=1)

                # 4. Content stage
                toc_ch_urls = _pick_first_urls_from_stage(spec, "toc", samples["toc"], base_url)
                ch_url = toc_ch_urls[0] if toc_ch_urls else None
                ch2_clean = toc_ch_urls[1].split("#")[0] if len(toc_ch_urls) > 1 else None
                if ch_url:
                    content_fp = await _grab("content", ch_url, referer=toc_fp.final_url)
                    if content_fp is not None:
                        spa_c = detect_spa_redirect_shell(content_fp.url, content_fp.final_url, content_fp.text)
                        if spa_c is not None:
                            notes.append(f"[{spa_c['code']}] {spa_c['message']}")
                    if content_fp is not None and follow_pagination and content_fp.sample_format == "html":
                        visited_content: set[str] = {content_fp.final_url.split("#")[0], content_fp.url.split("#")[0]}
                        seen_body_fps: set[str] = set()
                        init_fp_body = _content_body_fingerprint(content_fp.text)
                        if len(init_fp_body) >= 80:
                            seen_body_fps.add(init_fp_body)
                        cur_content_fp = content_fp
                        accepted_page_idx = 1
                        for _attempt in range(6):
                            if accepted_page_idx > 5:
                                break
                            next_p = _find_next_page_link(
                                cur_content_fp.text,
                                cur_content_fp.final_url,
                                keywords=("下一页", "下页", "下一頁", "下一章"),
                            )
                            if next_p and next_p.split("#")[0] in visited_content:
                                next_p = None
                            if not next_p:
                                next_p = _find_same_chapter_next_url(
                                    cur_content_fp.text,
                                    cur_content_fp.final_url,
                                    page_index=accepted_page_idx,
                                    visited_urls=visited_content,
                                )
                            if not next_p:
                                break
                            next_clean = next_p.split("#")[0]
                            if next_clean in visited_content or (ch2_clean and next_clean == ch2_clean):
                                break
                            visited_content.add(next_clean)
                            nxt_fp = await _grab(
                                "content",
                                next_p,
                                referer=cur_content_fp.final_url,
                                page_index=accepted_page_idx,
                            )
                            if nxt_fp is None or nxt_fp.sample_format != "html":
                                break
                            nxt_final_clean = nxt_fp.final_url.split("#")[0]
                            if ch2_clean and nxt_final_clean == ch2_clean:
                                captured.pop()
                                break
                            visited_content.add(nxt_final_clean)
                            nxt_body_fp = _content_body_fingerprint(nxt_fp.text)
                            if len(nxt_body_fp) >= 80 and nxt_body_fp in seen_body_fps:
                                captured.pop()
                                notes.append(f"Skipped duplicate chapter continuation alias: {nxt_fp.final_url}")
                                continue
                            if len(nxt_body_fp) >= 80:
                                seen_body_fps.add(nxt_body_fp)
                            accepted_page_idx += 1
                            cur_content_fp = nxt_fp
                else:
                    notes.append("TOC fetched, but could not automatically pick a chapterUrl.")

    # 5. Explore (discovery) stage: capture homepage nav links + best category/ranking list page
    if not explore_captured:
        if home_fp is None:
            tmp_home = await _grab("_home", base_url)
            if tmp_home is not None:
                captured.pop()
                home_fp = tmp_home
        if home_fp is not None and home_fp.sample_format == "html":
            nav_links = extract_explore_nav_links(home_fp.final_url, home_fp.text)
            if nav_links:
                top_cat = nav_links[0]
                exp_fp = await _grab("explore", top_cat["url"], referer=home_fp.final_url, page_index=0)
                if exp_fp is not None:
                    captured.append({"stage": "explore", "pageIndex": 1, "page": home_fp})
                else:
                    captured.append({"stage": "explore", "pageIndex": 0, "page": home_fp})
            else:
                captured.append({"stage": "explore", "pageIndex": 0, "page": home_fp})

    return {"captured": captured, "notes": notes}
