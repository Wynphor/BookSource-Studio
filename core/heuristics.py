"""Executor-backed HTML heuristic rule suggestion and SourceSpec diff utilities."""

from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, unquote_plus, urldefrag, urljoin, urlparse

from bs4 import BeautifulSoup, Tag

from core.css_subset import (
    MAX_DOM_NODES,
    MAX_SELECTOR_LENGTH,
    SelectorValidationError,
    check_dom_budget,
    origin_of,
    validate_css_selector,
)
from core.rule_engines import looks_like_json_document, parse_json_document
from core.runner import PageSample, StageName, extract_toc_stop_urls, test_stage
from core.source_spec import Diagnostic, SourceSpec, validate_source

_DUMMY_UUID = "00000000-0000-4000-8000-000000000001"

_TOC_NAV_RE = re.compile(r"(?:^|[\s_-])(?:toc|catalog|chapter|chapters|contents|index)(?:$|[\s_-])|目录|章节", re.I)
_CHROME_RE = re.compile(
    r"(?:^|[\s_-])(?:navbar|topbar|header|footer|sidebar|menu|menulast|nav-links|social-media|"
    r"pagination|breadcrumb|ebooks-navigation|landmarks|buyacopy|toolbar|copyright)(?:$|[\s_-])",
    re.I,
)
_RECOMMEND_RE = re.compile(
    r"(?:recommend|related|also-like|similar|carousel|ebook-carousel|hot-?books?|rank|ranking|"
    r"popular|guess|promo|sponsor|friendlink)|推荐|猜你喜欢|热门|强推|排行榜|相关推荐|友情链接|同作者",
    re.I,
)
_LATEST_CHAPTER_RE = re.compile(
    r"最新章节|最近更新|最新更新|latest\s*chapters?|recent\s*chapters?|newest\s*chapters?|latest\s*update",
    re.I,
)
_NAV_LINK_TEXTS = frozenset(
    {
        "home",
        "home / news",
        "ebooks",
        "about",
        "about this site",
        "contact",
        "contact us",
        "privacy",
        "privacy policy",
        "copyright",
        "copyright info",
        "blog",
        "newsletter",
        "donate",
        "contribute",
        "get involved",
        "feeds",
        "ebook feeds",
        "bulk downloads",
        "accessibility",
        "search",
        "your bookshelf",
        "author index",
        "title index",
        "category index",
        "back to ebook",
        "table of contents",
        "return to the search form",
        "[return to the search form]",
        "[author index]",
        "首页",
        "网站首页",
        "返回首页",
        "我的书架",
        "书架",
        "玄幻小说",
        "修真小说",
        "都市小说",
        "历史小说",
        "网游小说",
        "科幻小说",
        "排行榜",
        "完本小说",
        "登录",
        "注册",
        "加入书架",
        "书签",
        "上一页",
        "下一页",
        "上一章",
        "下一章",
    }
)
_FRONTMATTER_RE = re.compile(
    r"^(?:title\s*page|imprint|cover|half\s*title|copyright|dedication|epigraph|frontispiece|preface|foreword)$",
    re.I,
)
_FRONTMATTER_HREF_RE = re.compile(r"(?:titlepage|imprint|halftitle|copyright|dedication|epigraph|cover)(?:[./]|$)", re.I)
_NARRATIVE_SECTION_HREF_RE = re.compile(
    r"(?:^|/)(?:prologue|epilogue|afterword|interlude|postscript|appendix|prelude|finale)(?:[./-]|$)",
    re.I,
)
_NARRATIVE_SECTION_TITLE_RE = re.compile(
    r"^(?:prologue|epilogue|afterword|interlude|postscript|appendix|prelude|finale|序章|楔子|尾声|终章|后记|番外)$",
    re.I,
)
_BACKMATTER_RE = re.compile(
    r"^(?:endnotes?|footnotes?|notes?|colophon|uncopyright|index|glossary|bibliography|"
    r"acknowledgments?|acknowledgements?|about\s+the\s+author|list\s+of\s+illustrations|loi|lot)$",
    re.I,
)
_BACKMATTER_HREF_RE = re.compile(
    r"(?:^|/)(?:endnotes?|footnotes?|colophon|uncopyright|glossary|bibliography|acknowledg|loi|lot)(?:[./-]|$)",
    re.I,
)
_CHAPTER_TITLE_NUM_RE = re.compile(
    r"(?:第\s*([0-9零一二三四五六七八九十百千万两]+)\s*[章节回卷集部篇]|"
    r"\bchapter\s+(\d+|[ivxlcdm]+)\b|"
    r"^(\d+)[.\s、:-]|"
    r"^([ivxlcdm]+)$)",
    re.I,
)
_ROMAN_VAL = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}
_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000}
_BOOK_URL_HINT_RE = re.compile(r"(?:/books?/|/ebooks?/|/novel/|/read/|/info/|/fiction/|book_\w+\.aspx)", re.I)
_TOC_LINK_ACTION_REJECT_RE = re.compile(r"(?:bookmark=|/shelf|add to shelf|书架|收藏|下载|epub|azw3|kindle|back to)", re.I)
_TOC_LINK_POSITIVE_RE = re.compile(r"(?:table of contents|contents|catalog|目录|全部章节|章节列表)", re.I)


def _is_valid_v1_selector(selector: str) -> bool:
    try:
        validate_css_selector(selector)
        return True
    except SelectorValidationError:
        return False


def _first_matching_selector(soup: BeautifulSoup | Tag, candidates: list[str]) -> tuple[str | None, list[Tag]]:
    for sel in candidates:
        if not _is_valid_v1_selector(sel):
            continue
        matches = list(soup.select(sel))
        if matches:
            return sel, matches
    return None, []


def _tag_attr_blob(tag: Tag) -> str:
    parts: list[str] = []
    for key in ("id", "aria-label", "epub:type", "role", "typeof", "property"):
        val = tag.get(key)
        if isinstance(val, list):
            parts.extend(str(x) for x in val)
        elif val:
            parts.append(str(val))
    cls = tag.get("class")
    if isinstance(cls, list):
        parts.extend(str(x) for x in cls)
    elif cls:
        parts.append(str(cls))
    return " ".join(parts)


def _is_legitimate_toc_nav(tag: Tag) -> bool:
    if tag.name != "nav":
        return False
    blob = _tag_attr_blob(tag)
    if _CHROME_RE.search(blob):
        return False
    if _TOC_NAV_RE.search(blob):
        for anc in tag.parents:
            if isinstance(anc, Tag) and anc.name in ("header", "footer"):
                return False
        return True
    return False


def _is_chrome_ancestor(tag: Tag, *, allow_toc_nav: bool = False) -> bool:
    nodes = [tag, *[anc for anc in tag.parents if isinstance(anc, Tag)]]
    for node in nodes:
        if node.name in ("header", "footer"):
            return True
        if node.name == "aside":
            return True
        if node.name == "nav":
            if allow_toc_nav and _is_legitimate_toc_nav(node):
                continue
            return True
        if _CHROME_RE.search(_tag_attr_blob(node)):
            return True
    return False


def _is_recommendation_container(tag: Tag) -> bool:
    nodes = [tag, *[anc for anc in tag.parents if isinstance(anc, Tag)]]
    for node in nodes:
        if _RECOMMEND_RE.search(_tag_attr_blob(node)):
            return True
    prev = tag.find_previous_sibling(["h1", "h2", "h3", "h4", "dt", "p", "div", "span"])
    if isinstance(prev, Tag):
        prev_txt = prev.get_text(" ", strip=True)
        if len(prev_txt) <= 40 and _RECOMMEND_RE.search(prev_txt):
            return True
    return False


def _is_site_nav_or_social_link(title: str | None, url: str | None, page_url: str, base_url: str) -> bool:
    clean_title = (title or "").strip()
    low_title = clean_title.lower()
    if low_title in _NAV_LINK_TEXTS:
        return True
    if not url:
        return True
    low_url = url.strip().lower()
    if low_url.startswith(("javascript:", "mailto:", "#")):
        return True
    base_clean = base_url.rstrip("/")
    page_clean = page_url.rstrip("/")
    url_clean = url.rstrip("/")
    if url_clean in (base_clean, page_clean):
        return True
    url_origin = origin_of(url)
    base_origin = origin_of(base_url)
    if base_origin and url_origin and url_origin != base_origin:
        return True
    parsed = urlparse(url)
    if parsed.path in ("", "/"):
        return True
    if any(seg in parsed.path.lower() for seg in ("/about", "/privacy", "/contact", "/login", "/register", "/bookcase")):
        return True
    return False


def _parse_roman(text: str) -> int | None:
    s = text.strip().lower()
    if not s or any(ch not in _ROMAN_VAL for ch in s):
        return None
    total = 0
    prev = 0
    for ch in reversed(s):
        val = _ROMAN_VAL[ch]
        if val < prev:
            total -= val
        else:
            total += val
            prev = val
    return total if total > 0 else None


def _parse_cn_num(text: str) -> int | None:
    s = text.strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    total = 0
    cur = 0
    for ch in s:
        if ch in _CN_DIGITS:
            cur = _CN_DIGITS[ch]
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            if unit == 10000:
                total = (total + cur) * unit
                cur = 0
            else:
                if cur == 0:
                    cur = 1
                total += cur * unit
                cur = 0
        else:
            return None
    return total + cur


def _extract_chapter_index(title: str) -> int | None:
    m = _CHAPTER_TITLE_NUM_RE.search(title.strip())
    if not m:
        return None
    cn, ch_num, lead_num, bare_roman = m.groups()
    if cn:
        return _parse_cn_num(cn)
    if ch_num:
        return int(ch_num) if ch_num.isdigit() else _parse_roman(ch_num)
    if lead_num:
        return int(lead_num)
    if bare_roman:
        return _parse_roman(bare_roman)
    return None


def _chapter_sequence_stats(chapters: list[dict[str, Any]]) -> tuple[int, int, int]:
    """Return (chapter_marker_hits, ascending_steps, descending_steps)."""
    indices: list[int] = []
    marker_hits = 0
    for ch in chapters[:60]:
        title = str(ch.get("title") or "").strip()
        if not title:
            continue
        idx = _extract_chapter_index(title)
        if idx is not None:
            marker_hits += 1
            indices.append(idx)
    asc = 0
    desc = 0
    for a, b in zip(indices, indices[1:]):
        if b > a:
            asc += 1
        elif b < a:
            desc += 1
    return marker_hits, asc, desc


def _build_probe_spec(
    *,
    base_url: str,
    search: dict[str, Any] | None = None,
    detail: dict[str, Any] | None = None,
    toc: dict[str, Any] | None = None,
    content: dict[str, Any] | None = None,
) -> SourceSpec | None:
    clean_base = base_url.rstrip("/")
    raw = {
        "schemaVersion": 1,
        "id": _DUMMY_UUID,
        "kind": "novel",
        "name": "Heuristic Probe",
        "baseUrl": clean_base,
        "search": search
        or {
            "method": "GET",
            "charset": "utf-8",
            "urlTemplate": f"{clean_base}/search?q={{keyword}}",
            "listSelector": ".book-card",
            "title": {"selector": "a", "extract": "text", "scope": "item"},
            "bookUrl": {"selector": "a", "extract": "attr", "attr": "href", "scope": "item"},
        },
        "detail": detail or {"title": {"selector": "h1", "extract": "text", "scope": "document"}},
        "toc": toc
        or {
            "listSelector": "ul > li > a",
            "title": {"extract": "text", "scope": "self"},
            "chapterUrl": {"extract": "attr", "attr": "href", "scope": "self"},
        },
        "content": content or {"body": {"selector": "#chapter-content", "extract": "text", "scope": "document"}},
    }
    res = validate_source(raw)
    return res.spec if res.valid else None


def _tag_css_selector(tag: Tag) -> str | None:
    tid = tag.get("id")
    if isinstance(tid, str) and tid.strip() and re.match(r"^[A-Za-z_][A-Za-z0-9_-]*$", tid.strip()):
        sel = f"#{tid.strip()}"
        if _is_valid_v1_selector(sel):
            return sel
    classes = tag.get("class")
    if isinstance(classes, list) and classes:
        valid_cls = [c for c in classes if isinstance(c, str) and re.match(r"^[A-Za-z_][A-Za-z0-9_-]*$", c)]
        if valid_cls:
            sel = f"{tag.name}.{valid_cls[0]}"
            if _is_valid_v1_selector(sel):
                return sel
    return None


def _selector_specificity_bonus(selector: str) -> int:
    if "#" in selector:
        return 14
    if "." in selector:
        return 10
    if "[" in selector:
        return 8
    if ">" in selector:
        return 4
    return 0


_KEYWORD_PARAM_NAMES = ("q", "query", "keyword", "kw", "key", "searchkey", "search", "wd", "s", "titlesearch")
_NON_KEYWORD_PARAM_NAMES = frozenset(
    {
        "lang",
        "language",
        "locale",
        "hl",
        "page",
        "p",
        "pg",
        "sort",
        "order",
        "orderby",
        "dir",
        "type",
        "cat",
        "category",
        "tab",
        "mode",
        "limit",
        "size",
        "per_page",
        "offset",
        "filter",
        "format",
        "site",
        "source",
        "from",
        "ref",
        "utm_source",
    }
)


@dataclass(slots=True)
class _UrlTemplateInference:
    template: str
    confident: bool
    reason: str | None = None
    param_names: tuple[str, ...] = ()


def _parse_raw_query_pairs(query: str) -> list[tuple[str, str, str, bool]]:
    pairs: list[tuple[str, str, str, bool]] = []
    if not query:
        return pairs
    for seg in query.split("&"):
        if not seg:
            continue
        if "=" in seg:
            rk, rv = seg.split("=", 1)
            has_eq = True
        else:
            rk, rv = seg, ""
            has_eq = False
        pairs.append((unquote_plus(rk), rk, rv, has_eq))
    return pairs


def _rebuild_search_template(
    origin: str,
    path: str,
    raw_pairs: list[tuple[str, str, str, bool]],
    target_idx: int,
) -> str:
    rebuilt: list[str] = []
    for idx, (_dk, rk, rv, has_eq) in enumerate(raw_pairs):
        if idx == target_idx:
            rebuilt.append(f"{rk}={{keyword}}")
        elif has_eq:
            rebuilt.append(f"{rk}={rv}")
        else:
            rebuilt.append(rk)
    return f"{origin}{path}?{'&'.join(rebuilt)}"


_PRESERVED_SEARCH_REQUEST_KEYS = frozenset(
    {"method", "charset", "responseCharset", "allowedOrigin", "formFields"}
)


def _extract_preserved_search_request_config(existing_stage: dict[str, Any] | None) -> dict[str, Any]:
    """Extract user-configured HTTP request/origin/encoding settings from an existing search stage."""
    cfg: dict[str, Any] = {"method": "GET", "charset": "utf-8"}
    if not isinstance(existing_stage, dict):
        return cfg
    raw_method = existing_stage.get("method")
    if raw_method in ("GET", "POST"):
        cfg["method"] = raw_method
    raw_charset = existing_stage.get("charset")
    if raw_charset in ("utf-8", "gbk"):
        cfg["charset"] = raw_charset
    raw_resp_charset = existing_stage.get("responseCharset")
    if raw_resp_charset in ("utf-8", "gbk"):
        cfg["responseCharset"] = raw_resp_charset
    raw_allowed_origin = existing_stage.get("allowedOrigin")
    if isinstance(raw_allowed_origin, str) and raw_allowed_origin.strip():
        cfg["allowedOrigin"] = raw_allowed_origin.strip()
    if cfg["method"] == "POST" and isinstance(existing_stage.get("formFields"), list):
        cfg["formFields"] = copy.deepcopy(existing_stage["formFields"])
    return cfg


def _is_valid_search_url_template(
    url_template: Any,
    base_url: str,
    *,
    request_config: dict[str, Any] | None = None,
) -> bool:
    cfg = dict(request_config or {"method": "GET", "charset": "utf-8"})
    if not isinstance(url_template, str) or not url_template.strip():
        return False
    if cfg.get("method", "GET") == "GET" and url_template.count("{keyword}") != 1:
        return False
    probe = _build_probe_spec(
        base_url=base_url,
        search={
            **cfg,
            "urlTemplate": url_template,
            "listSelector": ".book-card",
            "title": {"selector": "a", "extract": "text", "scope": "item"},
            "bookUrl": {"selector": "a", "extract": "attr", "attr": "href", "scope": "item"},
        },
    )
    return probe is not None


def _url_template_matches_sample_url(
    url_template: str,
    sample_url: str,
    base_url: str,
    *,
    request_config: dict[str, Any] | None = None,
) -> bool:
    if not _is_valid_search_url_template(url_template, base_url, request_config=request_config):
        return False
    if (request_config or {}).get("method") == "POST":
        return True
    prefix, suffix = url_template.split("{keyword}", 1)
    if "?" not in prefix:
        return False
    if not sample_url.startswith(prefix):
        return False
    if suffix and not sample_url.endswith(suffix):
        return False
    end_idx = len(sample_url) - len(suffix) if suffix else len(sample_url)
    if end_idx <= len(prefix):
        return False
    raw_kw = sample_url[len(prefix) : end_idx]
    return bool(raw_kw) and not any(ch in raw_kw for ch in ("&", "#", "?", "="))


def _infer_search_url_template_info(base_url: str, search_page_url: str | None) -> _UrlTemplateInference:
    clean_base = base_url.rstrip("/")
    if not search_page_url:
        return _UrlTemplateInference(
            template=f"{clean_base}/search?q={{keyword}}",
            confident=False,
            reason="缺少有效搜索页 URL，无法推断关键词参数位置，请人工确认 search.urlTemplate。",
        )
    parsed = urlparse(search_page_url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return _UrlTemplateInference(
            template=f"{clean_base}/search?q={{keyword}}",
            confident=False,
            reason="搜索页 URL 格式无效，无法推断关键词参数位置，请人工确认 search.urlTemplate。",
        )
    origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    path = parsed.path or "/search"
    raw_pairs = _parse_raw_query_pairs(parsed.query)
    if not raw_pairs:
        return _UrlTemplateInference(
            template=f"{origin}{path}?q={{keyword}}",
            confident=False,
            reason="搜索样本 URL 不含查询参数，无法可靠推断关键词参数位置，请人工确认 search.urlTemplate。",
        )
    param_names = tuple(dk for dk, _rk, _rv, _eq in raw_pairs)
    if len(raw_pairs) == 1:
        return _UrlTemplateInference(
            template=_rebuild_search_template(origin, path, raw_pairs, 0),
            confident=True,
            param_names=param_names,
        )

    matched_indices = [
        idx for idx, (dk, _rk, _rv, _eq) in enumerate(raw_pairs) if dk.lower() in _KEYWORD_PARAM_NAMES
    ]
    if len(matched_indices) == 1:
        return _UrlTemplateInference(
            template=_rebuild_search_template(origin, path, raw_pairs, matched_indices[0]),
            confident=True,
            param_names=param_names,
        )

    if len(matched_indices) > 1:
        target_idx = matched_indices[0]
    else:
        non_filter = [
            idx for idx, (dk, _rk, _rv, _eq) in enumerate(raw_pairs) if dk.lower() not in _NON_KEYWORD_PARAM_NAMES
        ]
        target_idx = non_filter[0] if non_filter else (len(raw_pairs) - 1)
    return _UrlTemplateInference(
        template=_rebuild_search_template(origin, path, raw_pairs, target_idx),
        confident=False,
        reason=(
            f"搜索样本 URL 含多个查询参数（{', '.join(param_names)}），"
            "无法可靠判断关键词参数位置，已保留其余查询参数，请人工确认 search.urlTemplate。"
        ),
        param_names=param_names,
    )


def _infer_search_url_template(base_url: str, search_page_url: str | None) -> str:
    return _infer_search_url_template_info(base_url, search_page_url).template


def _resolve_search_url_template(
    base_url: str,
    sample_url: str,
    existing_url_template: str | None,
    *,
    request_config: dict[str, Any] | None = None,
) -> tuple[str, bool, bool, str | None]:
    """Resolve effective search urlTemplate and track whether updating it has independent evidence."""
    cfg = dict(request_config or {"method": "GET", "charset": "utf-8"})
    clean_base = base_url.rstrip("/")
    allowed_search_origin = str(cfg.get("allowedOrigin") or "").rstrip("/") or clean_base

    if cfg.get("method") == "POST":
        if existing_url_template and _is_valid_search_url_template(
            existing_url_template, clean_base, request_config=cfg
        ):
            return existing_url_template, False, False, None
        fallback_post_url = existing_url_template or sample_url or f"{allowed_search_origin}/search"
        return (
            fallback_post_url,
            False,
            True,
            "POST 搜索模式请人工确认 search.urlTemplate 与 search.formFields 配置。",
        )

    default_template = f"{clean_base}/search?q={{keyword}}"
    existing_valid = _is_valid_search_url_template(existing_url_template, clean_base, request_config=cfg)
    if (
        existing_valid
        and existing_url_template is not None
        and _url_template_matches_sample_url(existing_url_template, sample_url, clean_base, request_config=cfg)
    ):
        return existing_url_template, False, False, None

    inferred = _infer_search_url_template_info(allowed_search_origin, sample_url)
    if inferred.confident and _is_valid_search_url_template(inferred.template, clean_base, request_config=cfg):
        return inferred.template, True, False, None

    if existing_valid and existing_url_template is not None and existing_url_template != default_template:
        return existing_url_template, False, True, inferred.reason

    if _is_valid_search_url_template(inferred.template, clean_base, request_config=cfg):
        return inferred.template, True, True, inferred.reason

    if existing_valid and existing_url_template is not None:
        return existing_url_template, False, True, inferred.reason

    return inferred.template, True, True, inferred.reason


def _discover_search_list_selectors(soup: BeautifulSoup) -> list[str]:
    discovered: list[str] = []
    # 1. Parent containers (ol/ul/div) with repeating item children containing links
    for parent in soup.find_all(["ol", "ul", "div", "section", "table"]):
        if _is_chrome_ancestor(parent) or _is_recommendation_container(parent):
            continue
        parent_sel = _tag_css_selector(parent)
        if not parent_sel:
            continue
        child_tags = [c for c in parent.find_all(recursive=False) if isinstance(c, Tag)]
        if not child_tags:
            continue
        if parent.name in ("ol", "ul") and all(c.name == "li" for c in child_tags):
            if any(c.find("a", href=True) for c in child_tags):
                # Skip a header-like first <li> with no anchor link using safe CSS :nth-child(n+2).
                if len(child_tags) >= 2 and child_tags[0].find("a", href=True) is None and all(
                    c.find("a", href=True) is not None for c in child_tags[1:min(len(child_tags), 4)]
                ):
                    skip_cand = f"{parent_sel} > li:nth-child(n+2)"
                    if _is_valid_v1_selector(skip_cand) and skip_cand not in discovered:
                        discovered.append(skip_cand)
                cand = f"{parent_sel} > li"
                if _is_valid_v1_selector(cand) and cand not in discovered:
                    discovered.append(cand)
        elif parent.name == "table":
            rows = parent.select("tr")
            if len(rows) >= 2 and rows[0].find("a", href=True) is None and rows[1].find("a", href=True) is not None:
                skip_cand = f"{parent_sel} tr:nth-child(n+2)"
                if _is_valid_v1_selector(skip_cand) and skip_cand not in discovered:
                    discovered.append(skip_cand)
        elif parent.name in ("div", "section"):
            # Repeating child classes like .searchresult / .book-item
            cls_counts: dict[str, int] = {}
            for c in child_tags:
                c_cls = c.get("class")
                if isinstance(c_cls, list) and c_cls:
                    c_sel = _tag_css_selector(c)
                    if c_sel and c.find("a", href=True):
                        cls_counts[c_sel] = cls_counts.get(c_sel, 0) + 1
            for c_sel in cls_counts:
                if _is_valid_v1_selector(c_sel) and c_sel not in discovered:
                    discovered.append(c_sel)
    return discovered


def _search_field_candidates(first_item: Tag) -> list[tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]]:
    if first_item.name == "a" and first_item.get("href"):
        return [
            (
                {"extract": "text", "scope": "self"},
                {"extract": "attr", "attr": "href", "scope": "self"},
                None,
            )
        ]

    title_selectors = [
        ".book-title a",
        ".title a",
        "h2 a",
        "h3 a",
        "a.book-link",
        "p:not(.author) > a",
        "p > a",
        "a[href]",
        "a",
    ]
    link_selectors = [
        "a.book-link",
        ".book-title a",
        ".title a",
        "h2 a",
        "h3 a",
        "p:not(.author) > a[href]",
        "p > a[href]",
        "a[href]",
    ]
    author_selectors = [
        "p.author > a",
        ".book-author",
        ".author",
        ".writer",
        "span.author",
        "p.author",
    ]

    valid_titles: list[str] = []
    for sel in title_selectors:
        if not _is_valid_v1_selector(sel):
            continue
        matches = first_item.select(sel)
        if matches and matches[0].get_text(" ", strip=True):
            valid_titles.append(sel)
    if not valid_titles:
        valid_titles = ["a"]

    valid_links: list[str] = []
    for sel in link_selectors:
        if not _is_valid_v1_selector(sel):
            continue
        matches = first_item.select(sel)
        if matches and matches[0].get("href"):
            valid_links.append(sel)
    if not valid_links:
        valid_links = ["a[href]"]

    author_sel, _ = _first_matching_selector(first_item, author_selectors)
    author_rule = {"selector": author_sel, "extract": "text", "scope": "item"} if author_sel else None

    combos: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for t_sel in valid_titles[:4]:
        for l_sel in valid_links[:4]:
            if (t_sel, l_sel) in seen_pairs:
                continue
            seen_pairs.add((t_sel, l_sel))
            combos.append(
                (
                    {"selector": t_sel, "extract": "text", "scope": "item"},
                    {"selector": l_sel, "extract": "attr", "attr": "href", "scope": "item"},
                    author_rule,
                )
            )
    return combos


def _evaluate_search_candidate(
    *,
    soup: BeautifulSoup,
    sample: PageSample,
    base_url: str,
    url_template: str,
    list_sel: str,
    title_rule: dict[str, Any],
    book_url_rule: dict[str, Any],
    author_rule: dict[str, Any] | None,
    detail_page_url: str | None,
    request_config: dict[str, Any] | None = None,
) -> tuple[float, dict[str, Any], Any, list[str]]:
    cfg = copy.deepcopy(request_config) if request_config else {"method": "GET", "charset": "utf-8"}
    stage_rule: dict[str, Any] = {
        **cfg,
        "urlTemplate": url_template,
        "listSelector": list_sel,
        "title": title_rule,
        "bookUrl": book_url_rule,
    }
    if author_rule is not None:
        stage_rule["author"] = author_rule

    probe_spec = _build_probe_spec(base_url=base_url, search=stage_rule)
    if probe_spec is None:
        return -999.0, stage_rule, None, ["invalid_spec"]

    res = test_stage(probe_spec, "search", sample)
    rows = res.extracted if isinstance(res.extracted, list) else []
    items = soup.select(list_sel)
    noise_signals: list[str] = []

    chrome_hits = sum(1 for el in items if _is_chrome_ancestor(el))
    rec_hits = sum(1 for el in items if _is_recommendation_container(el))
    nav_rows = 0
    valid_book_rows = 0
    book_hint_rows = 0
    for row in rows:
        t = row.get("title")
        u = row.get("bookUrl")
        if _is_site_nav_or_social_link(t, u, sample.pageUrl, base_url):
            nav_rows += 1
        elif t and u:
            valid_book_rows += 1
            if _BOOK_URL_HINT_RE.search(str(u)):
                book_hint_rows += 1

    if chrome_hits > 0:
        noise_signals.append("site_navigation_chrome")
    if rec_hits > 0:
        noise_signals.append("recommendation_section")
    if any(d.code == "CROSS_ORIGIN_URL" for d in res.diagnostics):
        noise_signals.append("cross_origin_social_or_external_links")
    if nav_rows > 0:
        noise_signals.append("navigation_link_items")

    total = max(len(rows), 1)
    score = 0.0
    if res.ok:
        score += 100.0
    else:
        score -= 40.0
    score += 50.0 * (valid_book_rows / total)
    score += 20.0 * (book_hint_rows / total)
    score -= 80.0 * (chrome_hits / max(len(items), 1))
    score -= 60.0 * (rec_hits / max(len(items), 1))
    score -= 70.0 * (nav_rows / total)
    ambiguous_cnt = sum(1 for d in res.diagnostics if d.code == "AMBIGUOUS_MATCH")
    score -= min(25.0, ambiguous_cnt * 5.0)
    score += _selector_specificity_bonus(list_sel)
    if author_rule is not None and rows and rows[0].get("author"):
        score += 15.0
    if detail_page_url and rows and rows[0].get("bookUrl") == detail_page_url:
        score += 12.0
    if len(rows) == 1 and valid_book_rows == 1 and res.ok:
        score += 8.0
    return score, stage_rule, res, noise_signals


def _suggest_search_stage(
    soup: BeautifulSoup,
    base_url: str,
    sample: PageSample,
    *,
    detail_page_url: str | None = None,
    existing_url_template: str | None = None,
    existing_stage: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str, list[str], list[Diagnostic], dict[str, Any], set[str], set[str]]:
    uncertainties: list[str] = []
    diags: list[Diagnostic] = []
    request_config = _extract_preserved_search_request_config(existing_stage)
    effective_existing_tpl = existing_url_template
    if effective_existing_tpl is None and isinstance(existing_stage, dict) and isinstance(existing_stage.get("urlTemplate"), str):
        effective_existing_tpl = existing_stage["urlTemplate"]
    url_template, url_template_evidenced, url_template_uncertain, url_template_reason = _resolve_search_url_template(
        base_url,
        sample.requestedUrl or sample.pageUrl,
        effective_existing_tpl,
        request_config=request_config,
    )
    if url_template_uncertain and url_template_reason:
        uncertainties.append(url_template_reason)
        diags.append(
            Diagnostic(
                severity="warning",
                category="runtime",
                code="HEURISTIC_SEARCH_URL_TEMPLATE_UNCERTAIN",
                message=url_template_reason,
                fieldPath="search.urlTemplate",
            )
        )

    curated_list_candidates = [
        "#search-results .book-card",
        ".search-results .book-card",
        ".book-card",
        ".book-item",
        ".result-item",
        ".novel-item",
        ".searchresult",
        ".search-result",
        "ol.ebooks-list > li",
        ".ebooks-list > li",
        "#search-results li",
        ".search-list > li",
        "main article",
    ]
    dynamic_candidates = _discover_search_list_selectors(soup)
    fallback_candidates = ["ul > li", "table tr"]

    ordered_list_candidates: list[str] = []
    for sel in curated_list_candidates + dynamic_candidates + fallback_candidates:
        if _is_valid_v1_selector(sel) and sel not in ordered_list_candidates:
            ordered_list_candidates.append(sel)

    best_score = float("-inf")
    best_rule: dict[str, Any] | None = None
    best_res: Any = None
    best_noise: list[str] = []
    best_list_sel = "article"
    rejected_noise: list[str] = []

    for list_sel in ordered_list_candidates:
        items = list(soup.select(list_sel))
        if not items:
            continue
        combos = _search_field_candidates(items[0])
        for title_rule, book_url_rule, author_rule in combos:
            score, stage_rule, res, noise = _evaluate_search_candidate(
                soup=soup,
                sample=sample,
                base_url=base_url,
                url_template=url_template,
                list_sel=list_sel,
                title_rule=title_rule,
                book_url_rule=book_url_rule,
                author_rule=author_rule,
                detail_page_url=detail_page_url,
                request_config=request_config,
            )
            if score > best_score:
                best_score = score
                best_rule = stage_rule
                best_res = res
                best_noise = noise
                best_list_sel = list_sel
            elif noise:
                for sig in noise:
                    if sig not in rejected_noise:
                        rejected_noise.append(sig)

    if best_rule is None or best_res is None:
        fallback_rule = {
            **copy.deepcopy(request_config),
            "urlTemplate": url_template,
            "listSelector": "article",
            "title": {"selector": "a", "extract": "text", "scope": "item"},
            "bookUrl": {"selector": "a[href]", "extract": "attr", "attr": "href", "scope": "item"},
        }
        probe = _build_probe_spec(base_url=base_url, search=fallback_rule)
        res = test_stage(probe, "search", sample) if probe else None
        reason = "未在页面中识别到包含书名和同源书籍链接的搜索结果列表，需人工检查搜索页 HTML 与选择器。"
        uncertainties.append(reason)
        diags.append(
            Diagnostic(
                severity="warning",
                category="runtime",
                code="HEURISTIC_LOW_CONFIDENCE",
                message=reason,
                fieldPath="search.listSelector",
            )
        )
        combined_reason = f"{reason} {url_template_reason}" if (url_template_uncertain and url_template_reason) else reason
        preview = _build_stage_preview(
            stage="search",
            res=res,
            selected_selector="article",
            noise_signals=["empty_or_unmatched"],
            needs_manual_review=True,
            manual_review_reason=combined_reason,
            extra_diagnostics=diags,
        )
        evidenced_fallback = {"urlTemplate"} if url_template_evidenced else set()
        return (
            fallback_rule,
            f"搜索阶段未匹配到有效书籍结果列表，保留基础模板 ({fallback_rule['listSelector']})。",
            uncertainties,
            diags,
            preview,
            evidenced_fallback,
            set(),
        )

    if "author" not in best_rule:
        uncertainties.append("搜索列表项中未检测到作者节点，已省略 search.author。")

    rows = best_res.extracted if isinstance(best_res.extracted, list) else []
    valid_book_rows = sum(
        1
        for r in rows
        if r.get("title") and r.get("bookUrl") and not _is_site_nav_or_social_link(r.get("title"), r.get("bookUrl"), sample.pageUrl, base_url)
    )
    needs_review = (not best_res.ok) or valid_book_rows == 0 or bool(best_noise) or url_template_uncertain
    manual_reason: str | None = None
    if not best_res.ok:
        manual_reason = "搜索候选在执行器验证中存在错误或缺失字段，请核对 search.listSelector 与字段选择器。"
        uncertainties.append(manual_reason)
        diags.append(
            Diagnostic(
                severity="warning",
                category="runtime",
                code="HEURISTIC_LOW_CONFIDENCE",
                message=manual_reason,
                fieldPath="search.listSelector",
            )
        )
    elif best_noise or valid_book_rows == 0:
        manual_reason = f"搜索候选仍可能混入干扰项（{', '.join(best_noise or ['unverified_links'])}），建议人工复核首条命中。"
        uncertainties.append(manual_reason)
        diags.append(
            Diagnostic(
                severity="warning",
                category="runtime",
                code="HEURISTIC_NOISE_DETECTED",
                message=manual_reason,
                fieldPath="search.listSelector",
            )
        )

    if url_template_uncertain and url_template_reason:
        manual_reason = f"{manual_reason} {url_template_reason}" if manual_reason else url_template_reason

    all_noise = list(dict.fromkeys(best_noise))
    preview = _build_stage_preview(
        stage="search",
        res=best_res,
        selected_selector=best_list_sel,
        noise_signals=all_noise,
        needs_manual_review=needs_review,
        manual_review_reason=manual_reason,
        extra_diagnostics=diags,
    )
    rationale = f"搜索阶段经执行器验证选中 '{best_list_sel}'（{best_res.matchCount} 项，有效书目 {valid_book_rows} 项）。"
    evidenced = {
        k
        for k in best_rule.keys()
        if k != "urlTemplate" and k not in _PRESERVED_SEARCH_REQUEST_KEYS
    }
    if url_template_evidenced:
        evidenced.add("urlTemplate")
    return best_rule, rationale, uncertainties, diags, preview, evidenced, set()


def _suggest_detail_stage(
    soup: BeautifulSoup,
    base_url: str,
    sample: PageSample,
    *,
    toc_page_url: str | None = None,
    allow_description_metadata: bool = True,
) -> tuple[dict[str, Any], str, list[str], list[Diagnostic], dict[str, Any], set[str], set[str]]:
    uncertainties: list[str] = []
    diags: list[Diagnostic] = []
    evidenced_fields: set[str] = set()
    removed_fields: set[str] = set()
    allowed_origin = origin_of(base_url)

    title_candidates = [
        ("#book-detail .detail-title", "text", None),
        (".detail-title", "text", None),
        (".detail-box .info h1", "text", None),
        ("main article.ebook h1", "text", None),
        ("h1.readerhead1", "text", None),
        ("h1.title", "text", None),
        ("#book-detail h1", "text", None),
        (".book .info h2", "text", None),
        ("main h1", "text", None),
        (".book-title", "text", None),
        ("meta[property='og:title']", "attr", "content"),
        ("h1", "text", None),
        ("h2", "text", None),
    ]
    title_rule: dict[str, Any] = {"selector": "h1", "extract": "text", "scope": "document"}
    selected_title_sel = "h1"
    found_title = False
    for sel, ext, attr in title_candidates:
        if not _is_valid_v1_selector(sel):
            continue
        matches = soup.select(sel)
        if len(matches) != 1:
            continue
        rule = {"selector": sel, "extract": ext, "scope": "document"}
        if attr:
            rule["attr"] = attr
        probe = _build_probe_spec(base_url=base_url, detail={"title": rule})
        if probe is None:
            continue
        res = test_stage(probe, "detail", sample)
        if res.ok and isinstance(res.extracted, dict) and res.extracted.get("title"):
            title_rule = rule
            selected_title_sel = sel
            found_title = True
            evidenced_fields.add("title")
            break
    if not found_title:
        uncertainties.append("详情页未检测到明确标题节点，回退为 'h1'。")

    stage_dict: dict[str, Any] = {"title": title_rule}

    author_candidates = [
        ("#book-detail .detail-author span", "text", None),
        (".detail-author span", "text", None),
        ("#book-detail .detail-author", "text", None),
        (".detail-author", "text", None),
        ("main article.ebook a[property='schema:author']", "text", None),
        ("a[property='schema:author']", "text", None),
        (".author span", "text", None),
        (".author", "text", None),
        ("meta[property='og:novel:author']", "attr", "content"),
    ]
    for sel, ext, attr in author_candidates:
        if not _is_valid_v1_selector(sel):
            continue
        if not soup.select(sel):
            continue
        rule = {"selector": sel, "extract": ext, "scope": "document"}
        if attr:
            rule["attr"] = attr
        probe = _build_probe_spec(base_url=base_url, detail={**stage_dict, "author": rule})
        if probe is not None:
            res = test_stage(probe, "detail", sample)
            if res.ok and isinstance(res.extracted, dict) and res.extracted.get("author"):
                stage_dict["author"] = rule
                evidenced_fields.add("author")
                break

    desc_candidates: list[tuple[str, str | None]] = [
        ("#book-detail .detail-intro", None),
        (".detail-intro", None),
        (".book-intro", None),
        (".intro", None),
        ("#intro", None),
        (".description", None),
    ]
    if allow_description_metadata and found_title:
        desc_candidates.append(("meta[property='og:novel:description']", "content"))
        if soup.select_one("meta[property^='og:novel:']"):
            desc_candidates.append(("meta[property='og:description']", "content"))
    for sel, attr in desc_candidates:
        if not _is_valid_v1_selector(sel):
            continue
        if not soup.select(sel):
            continue
        rule = {"selector": sel, "extract": "attr" if attr else "text", "scope": "document"}
        if attr:
            rule["attr"] = attr
        probe = _build_probe_spec(base_url=base_url, detail={**stage_dict, "description": rule})
        if probe is not None:
            res = test_stage(probe, "detail", sample)
            if res.ok and isinstance(res.extracted, dict) and res.extracted.get("description"):
                stage_dict["description"] = rule
                evidenced_fields.add("description")
                break

    cover_candidates = [
        "#book-detail img.detail-cover",
        "img.detail-cover",
        ".cover img",
        "#book-detail img",
        "meta[property='og:image']",
    ]
    for sel in cover_candidates:
        if not _is_valid_v1_selector(sel):
            continue
        matches = soup.select(sel)
        if not matches:
            continue
        if sel.startswith("meta"):
            rule = {"selector": sel, "extract": "attr", "attr": "content", "scope": "document"}
        elif matches[0].get("src"):
            rule = {"selector": sel, "extract": "attr", "attr": "src", "scope": "document"}
        else:
            continue
        probe = _build_probe_spec(base_url=base_url, detail={**stage_dict, "coverUrl": rule})
        if probe is not None:
            res = test_stage(probe, "detail", sample)
            if res.ok and isinstance(res.extracted, dict) and res.extracted.get("coverUrl"):
                stage_dict["coverUrl"] = rule
                evidenced_fields.add("coverUrl")
                break

    # Skip separate tocUrl if bound TOC sample is already on the same page URL
    same_url_toc = bool(toc_page_url and toc_page_url.rstrip("/") == sample.pageUrl.rstrip("/"))
    if same_url_toc:
        removed_fields.add("tocUrl")
    else:
        toc_candidates = [
            "#book-detail a.toc-entry",
            "a.toc-entry",
            "a.catalog-link",
            ".novel-actions a[href$='/chapters']",
            "a[href$='/chapters']",
            "main article.ebook a[href$='/text']",
            "article a[href$='/text']",
            "a[href$='/text']",
            "a[href*='toc']",
            "a[href*='catalog']",
        ]
        for sel in toc_candidates:
            if not _is_valid_v1_selector(sel):
                continue
            matches = soup.select(sel)
            if not matches:
                continue
            first_a = matches[0]
            href = str(first_a.get("href") or "")
            link_txt = first_a.get_text(" ", strip=True)
            blob = f"{link_txt} {href}"
            if _TOC_LINK_ACTION_REJECT_RE.search(blob):
                continue
            if not (
                "toc" in sel
                or "catalog" in sel
                or href.rstrip("/").endswith("/text")
                or _TOC_LINK_POSITIVE_RE.search(blob)
            ):
                continue
            toc_rule = {"selector": sel, "extract": "attr", "attr": "href", "scope": "document"}
            probe = _build_probe_spec(base_url=base_url, detail={**stage_dict, "tocUrl": toc_rule})
            if probe is not None:
                res = test_stage(probe, "detail", sample)
                if res.ok and isinstance(res.extracted, dict) and res.extracted.get("tocUrl"):
                    if allowed_origin is None or origin_of(str(res.extracted["tocUrl"])) == allowed_origin:
                        stage_dict["tocUrl"] = toc_rule
                        evidenced_fields.add("tocUrl")
                        break

    if "tocUrl" not in stage_dict:
        uncertainties.append("详情页未找到独立目录链接，将默认使用详情页 URL 作为目录地址。")

    final_probe = _build_probe_spec(base_url=base_url, detail=stage_dict)
    final_res = test_stage(final_probe, "detail", sample) if final_probe else None
    needs_review = not found_title or (final_res is not None and not final_res.ok)
    manual_reason = "详情页未能稳定提取书名或存在错误诊断，请人工确认 detail 选择器。" if needs_review else None
    if manual_reason:
        diags.append(
            Diagnostic(
                severity="warning",
                category="runtime",
                code="HEURISTIC_LOW_CONFIDENCE",
                message=manual_reason,
                fieldPath="detail.title",
            )
        )

    preview = _build_stage_preview(
        stage="detail",
        res=final_res,
        selected_selector=selected_title_sel,
        noise_signals=[],
        needs_manual_review=needs_review,
        manual_review_reason=manual_reason,
        extra_diagnostics=diags,
    )
    return (
        stage_dict,
        f"详情阶段提取主标题 '{selected_title_sel}'。",
        uncertainties,
        diags,
        preview,
        evidenced_fields,
        removed_fields,
    )


def _scoped_toc_list_selector(soup: BeautifulSoup, box: Tag, selector: str) -> str | None:
    """Disambiguate repeated list classes without enumerating individual chapter links."""
    if len(soup.select(selector, limit=2)) < 2:
        return None
    child_selector = selector
    child = box
    for _ in range(3):
        parent = child.parent
        if not isinstance(parent, Tag) or parent.name in ("html", "[document]"):
            break
        siblings = child.find_previous_siblings(child.name)
        if siblings or child.find_next_sibling(child.name) is not None:
            head, sep, tail = child_selector.partition(" > ")
            child_selector = f"{head}:nth-of-type({len(siblings) + 1}){sep}{tail}"
        parent_selector = _tag_css_selector(parent) or parent.name
        child_selector = f"{parent_selector} > {child_selector}"
        if _is_valid_v1_selector(child_selector):
            matches = soup.select(child_selector, limit=2)
            if len(matches) == 1 and matches[0] is box:
                return child_selector
        child = parent
    return None


def _discover_toc_candidates(soup: BeautifulSoup) -> tuple[list[tuple[str, bool]], list[str]]:
    """Return ([(selector, is_legit_toc_nav)], pre_detected_contamination_messages)."""
    candidates: list[tuple[str, bool]] = []
    contamination_notes: list[str] = []

    def add(sel: str, is_legit_nav: bool = False) -> None:
        if _is_valid_v1_selector(sel) and all(s != sel for s, _ in candidates):
            candidates.append((sel, is_legit_nav))

    # 1. Legitimate <nav> TOC containers (e.g., Standard Ebooks nav#toc, or <nav aria-label="章节目录">)
    for nav in soup.find_all("nav"):
        if not _is_legitimate_toc_nav(nav):
            continue
        raw_nav_id = str(nav.get("id") or "").strip()
        if raw_nav_id and re.match(r"^[A-Za-z][A-Za-z0-9_-]*$", raw_nav_id):
            nav_sel = f"nav#{raw_nav_id}"
        else:
            nav_sel = _tag_css_selector(nav) or "nav"
        anchors = [a for a in nav.find_all("a", href=True) if a.get_text(" ", strip=True)]
        if not anchors:
            continue
        hrefs = [str(a.get("href") or "") for a in anchors]
        # Check if leading links are frontmatter while majority share a chapter prefix like 'text/chapter-'
        ch_prefix_hits = [h for h in hrefs if "chapter-" in h]
        if len(ch_prefix_hits) >= 2:
            sample_href = ch_prefix_hits[0]
            prefix = sample_href[: sample_href.index("chapter-") + len("chapter-")]
            if prefix and "'" not in prefix:
                extra_hrefs: list[str] = []
                for anc_el in anchors:
                    ahref = str(anc_el.get("href") or "")
                    atitle = anc_el.get_text(" ", strip=True)
                    if ahref.startswith(prefix) or "'" in ahref:
                        continue
                    if _FRONTMATTER_RE.match(atitle) or _FRONTMATTER_HREF_RE.search(ahref):
                        continue
                    if _BACKMATTER_RE.match(atitle) or _BACKMATTER_HREF_RE.search(ahref):
                        continue
                    if _NARRATIVE_SECTION_HREF_RE.search(ahref) or _NARRATIVE_SECTION_TITLE_RE.match(atitle):
                        if ahref not in extra_hrefs:
                            extra_hrefs.append(ahref)
                if 1 <= len(extra_hrefs) <= 3:
                    combined_sel = f"{nav_sel} a[href^='{prefix}'], " + ", ".join(
                        f"{nav_sel} a[href='{eh}']" for eh in extra_hrefs
                    )
                    if len(combined_sel) <= MAX_SELECTOR_LENGTH:
                        add(combined_sel, True)
                add(f"{nav_sel} a[href^='{prefix}']", True)
        if nav.select("ol > li > a"):
            add(f"{nav_sel} ol > li > a", True)
        if nav.select("ul > li > a"):
            add(f"{nav_sel} ul > li > a", True)
        add(f"{nav_sel} a", True)

    # 2. Repeating <div class="toc"> style wrappers (e.g. Literature Page)
    toc_divs = soup.select("div.toc > a[href]")
    if toc_divs:
        add("div.toc > a", False)

    # 3. <dl> containers with <dt>最新章节</dt> + <dt>正文</dt> partitions (e.g. blqiuge.cc)
    for dl in soup.find_all("dl"):
        if _is_chrome_ancestor(dl) or _is_recommendation_container(dl):
            continue
        dl_parent = dl.parent if isinstance(dl.parent, Tag) else None
        container_sel = _tag_css_selector(dl)
        if container_sel is None and dl_parent is not None:
            p_sel = _tag_css_selector(dl_parent)
            if p_sel:
                container_sel = f"{p_sel} dl"
        if container_sel is None:
            continue

        children = [c for c in dl.find_all(["dt", "dd"], recursive=False)]
        dt_indices = [i for i, c in enumerate(children) if c.name == "dt"]
        if len(dt_indices) >= 2:
            first_dt_text = children[dt_indices[0]].get_text(" ", strip=True)
            second_dt_text = children[dt_indices[1]].get_text(" ", strip=True)
            if _LATEST_CHAPTER_RE.search(first_dt_text) and not _LATEST_CHAPTER_RE.search(second_dt_text):
                latest_dd_count = sum(1 for c in children[dt_indices[0] + 1 : dt_indices[1]] if c.name == "dd")
                main_dd_count = sum(1 for c in children[dt_indices[1] + 1 :] if c.name == "dd")
                if latest_dd_count > 0 and main_dd_count >= 1:
                    if latest_dd_count <= 6:
                        nots = "".join(f":not(:nth-of-type({i}))" for i in range(1, latest_dd_count + 1))
                        filtered_sel = f"{container_sel} dd{nots} > a"
                        if len(filtered_sel) <= MAX_SELECTOR_LENGTH and _is_valid_v1_selector(filtered_sel):
                            add(filtered_sel, False)
                    else:
                        contamination_notes.append(
                            f"检测到 '{container_sel}' 顶部包含 {latest_dd_count} 条「{first_dt_text}」分区，超出 CSS v1 安全自动过滤上限（6 条），请人工设置精确目录选择器。"
                        )
        add(f"{container_sel} dd > a", False)

    # 4. Other non-chrome, non-recommendation list containers (ul/ol/div with id or class)
    for box in soup.find_all(["ul", "ol", "div"]):
        if _is_chrome_ancestor(box, allow_toc_nav=True) or _is_recommendation_container(box):
            continue
        box_sel = _tag_css_selector(box)
        if not box_sel:
            continue
        if box.name in ("ul", "ol"):
            links = box.select(":scope > li > a[href]") if hasattr(box, "select") else []
            if len(links) >= 2:
                add(f"{box_sel} > li > a", False)
                scoped = _scoped_toc_list_selector(soup, box, box_sel)
                if scoped:
                    add(f"{scoped} > li > a", False)
        elif box.name == "div":
            blob = _tag_attr_blob(box)
            if _TOC_NAV_RE.search(blob) or "list" in blob.lower() or "bookcont" in blob.lower():
                if box.select("a[href]"):
                    add(f"{box_sel} a", False)

    return candidates, contamination_notes


def _evaluate_toc_candidate(
    *,
    soup: BeautifulSoup,
    sample: PageSample,
    base_url: str,
    list_sel: str,
    is_legit_nav: bool,
    content_page_url: str | None,
) -> tuple[float, dict[str, Any], Any, list[str]]:
    items = list(soup.select(list_sel))
    if items and items[0].name == "a":
        title_rule: dict[str, Any] = {"extract": "text", "scope": "self"}
        chapter_url_rule: dict[str, Any] = {"extract": "attr", "attr": "href", "scope": "self"}
    else:
        title_rule = {"selector": "a", "extract": "text", "scope": "item"}
        chapter_url_rule = {"selector": "a", "extract": "attr", "attr": "href", "scope": "item"}

    stage_rule = {
        "listSelector": list_sel,
        "title": title_rule,
        "chapterUrl": chapter_url_rule,
    }
    probe = _build_probe_spec(base_url=base_url, toc=stage_rule)
    if probe is None:
        return -999.0, stage_rule, None, ["invalid_spec"]

    res = test_stage(probe, "toc", sample)
    chapters = res.extracted if isinstance(res.extracted, list) else []
    noise_signals: list[str] = []

    chrome_hits = sum(1 for el in items if _is_chrome_ancestor(el, allow_toc_nav=True))
    rec_hits = sum(1 for el in items if _is_recommendation_container(el))
    nav_rows = sum(
        1
        for ch in chapters
        if _is_site_nav_or_social_link(ch.get("title"), ch.get("chapterUrl"), sample.pageUrl, base_url)
    )

    if chrome_hits > 0:
        noise_signals.append("site_navigation_chrome")
    if rec_hits > 0:
        noise_signals.append("recommendation_section")
    if nav_rows > 0:
        noise_signals.append("navigation_link_items")

    marker_hits, asc_steps, desc_steps = _chapter_sequence_stats(chapters)
    # Also detect explicit <dt>最新章节</dt> when using unfiltered dd > a inside a multi-dt <dl>
    has_latest_prefix = False
    if items and items[0].parent and isinstance(items[0].parent, Tag):
        first_item = items[0]
        dd_node = first_item.parent if first_item.name == "a" and first_item.parent.name == "dd" else first_item
        if isinstance(dd_node, Tag) and dd_node.name == "dd":
            prev_dt = dd_node.find_previous_sibling("dt")
            if isinstance(prev_dt, Tag) and _LATEST_CHAPTER_RE.search(prev_dt.get_text(" ", strip=True)):
                has_latest_prefix = True
    if has_latest_prefix or (desc_steps > asc_steps and desc_steps >= 2):
        noise_signals.append("latest_chapters_section")
    # Short descending preview blocks (<=15) are commonly "最新章节" lists; longer ones can be reversed TOCs.
    if desc_steps > asc_steps and desc_steps >= 2 and len(chapters) <= 15:
        score_penalty_short_latest = 20.0
    else:
        score_penalty_short_latest = 0.0

    frontmatter_head = False
    if chapters:
        first_t = str(chapters[0].get("title") or "")
        first_u = str(chapters[0].get("chapterUrl") or "")
        if _FRONTMATTER_RE.match(first_t) or _FRONTMATTER_HREF_RE.search(first_u):
            frontmatter_head = True

    distinct_urls = len({str(ch.get("chapterUrl")) for ch in chapters if ch.get("chapterUrl")})
    if distinct_urls < len(chapters):
        noise_signals.append("duplicate_chapter_urls")
    total = max(len(chapters), 1)
    distinct_ratio = distinct_urls / total

    score = 0.0
    if res.ok:
        score += 100.0
    else:
        score -= 40.0
    if is_legit_nav:
        score += 25.0
    score += 20.0 * distinct_ratio
    score += min(25.0, math.log2(max(distinct_urls, 1)) * 4.5)
    score += min(20.0, marker_hits * 2.5)
    if asc_steps > 0 and asc_steps >= desc_steps:
        score += min(20.0, asc_steps * 2.5)
    if desc_steps > asc_steps and desc_steps >= 2:
        score -= 30.0
    score -= score_penalty_short_latest
    if has_latest_prefix:
        score -= 45.0
    if frontmatter_head:
        score -= 20.0
    score -= 90.0 * (chrome_hits / max(len(items), 1))
    score -= 70.0 * (rec_hits / max(len(items), 1))
    score -= 70.0 * (nav_rows / total)
    score += _selector_specificity_bonus(list_sel)
    if content_page_url and chapters and chapters[0].get("chapterUrl") == content_page_url:
        score += 12.0

    return score, stage_rule, res, noise_signals


def _suggest_toc_stage(
    soup: BeautifulSoup,
    base_url: str,
    sample: PageSample,
    *,
    content_page_url: str | None = None,
    existing_next_page_rule: bool = False,
) -> tuple[dict[str, Any], str, list[str], list[Diagnostic], dict[str, Any], set[str], set[str]]:
    uncertainties: list[str] = []
    diags: list[Diagnostic] = []

    curated: list[tuple[str, bool]] = [
        ("#chapter-list > li > a", False),
        ("#chapter-list a", False),
        (".chapter-list > li > a", False),
        (".chapter-list a", False),
        ("nav#toc a[href^='text/chapter-']", True),
        ("nav#toc ol > li > a", True),
        ("nav#toc ul > li > a", True),
        ("nav#toc a", True),
        ("#toc ol > li > a", False),
        ("div.toc > a", False),
        (".toc > a", False),
        (".bookcont a", False),
        ("#list dd > a", False),
        ("#list a", False),
        (".listmain dl dd > a", False),
    ]
    discovered, contamination_notes = _discover_toc_candidates(soup)
    fallbacks = [("nav ul > li > a", False), ("ul > li > a", False), ("#chapter-list > li", False), ("ul > li", False)]

    ordered: list[tuple[str, bool]] = []
    for sel, legit in discovered + curated + fallbacks:
        if _is_valid_v1_selector(sel) and all(s != sel for s, _ in ordered):
            ordered.append((sel, legit))

    best_score = float("-inf")
    best_rule: dict[str, Any] | None = None
    best_res: Any = None
    best_noise: list[str] = []
    best_sel = "ul > li > a"

    evaluated: list[tuple[float, dict[str, Any], Any, list[str], str, frozenset[str]]] = []
    equivalent_unique_lists: set[frozenset[str]] = set()
    for sel, legit in ordered:
        if not soup.select(sel):
            continue
        score, rule, res, noise = _evaluate_toc_candidate(
            soup=soup,
            sample=sample,
            base_url=base_url,
            list_sel=sel,
            is_legit_nav=legit,
            content_page_url=content_page_url,
        )
        chapters = res.extracted if res and isinstance(res.extracted, list) else []
        urls = frozenset(str(ch["chapterUrl"]) for ch in chapters if ch.get("chapterUrl"))
        evaluated.append((score, rule, res, noise, sel, urls))
        if urls and res.ok and not noise:
            equivalent_unique_lists.add(urls)

    for score, rule, res, noise, sel, urls in evaluated:
        # With equal chapter coverage, a sample pointing into the preview list must not
        # give the broader duplicated selector an advantage over the full directory.
        if "duplicate_chapter_urls" in noise and urls in equivalent_unique_lists:
            continue
        if score > best_score:
            best_score = score
            best_rule = rule
            best_res = res
            best_noise = noise
            best_sel = sel

    if best_rule is None or best_res is None:
        fallback_rule = {
            "listSelector": "ul > li > a",
            "title": {"extract": "text", "scope": "self"},
            "chapterUrl": {"extract": "attr", "attr": "href", "scope": "self"},
        }
        probe = _build_probe_spec(base_url=base_url, toc=fallback_rule)
        res = test_stage(probe, "toc", sample) if probe else None
        reason = "目录页未检测到有效的章节列表容器，回退为 'ul > li > a'，请人工调整。"
        uncertainties.append(reason)
        diags.append(
            Diagnostic(
                severity="warning",
                category="runtime",
                code="HEURISTIC_LOW_CONFIDENCE",
                message=reason,
                fieldPath="toc.listSelector",
            )
        )
        preview = _build_stage_preview(
            stage="toc",
            res=res,
            selected_selector="ul > li > a",
            noise_signals=["empty_or_unmatched"],
            needs_manual_review=True,
            manual_review_reason=reason,
            extra_diagnostics=diags,
        )
        return (
            fallback_rule,
            "目录页未检测到章节列表容器，回退为 'ul > li > a'。",
            uncertainties,
            diags,
            preview,
            set(),
            set(),
        )

    chapters = best_res.extracted if isinstance(best_res.extracted, list) else []
    all_noise = list(dict.fromkeys(best_noise))
    if contamination_notes and "latest_chapters_section" in all_noise:
        for note in contamination_notes:
            uncertainties.append(note)
            diags.append(
                Diagnostic(
                    severity="warning",
                    category="runtime",
                    code="HEURISTIC_LATEST_CHAPTERS_CONTAMINATION",
                    message=note,
                    fieldPath="toc.listSelector",
                )
            )
    elif contamination_notes and ":not(:nth-of-type" not in best_sel:
        for note in contamination_notes:
            uncertainties.append(note)
            diags.append(
                Diagnostic(
                    severity="warning",
                    category="runtime",
                    code="HEURISTIC_LATEST_CHAPTERS_CONTAMINATION",
                    message=note,
                    fieldPath="toc.listSelector",
                )
            )

    matched_els = list(soup.select(best_sel))
    matched_ids = {id(el) for el in matched_els}
    excluded_suspected: list[str] = []
    for nav in soup.find_all("nav"):
        if not _is_legitimate_toc_nav(nav):
            continue
        nav_anchors = [a for a in nav.find_all("a", href=True) if a.get_text(" ", strip=True)]
        if not any(id(a) in matched_ids for a in nav_anchors):
            continue
        for anc_el in nav_anchors:
            if id(anc_el) in matched_ids:
                continue
            ahref = str(anc_el.get("href") or "")
            atitle = anc_el.get_text(" ", strip=True)
            if _FRONTMATTER_RE.match(atitle) or _FRONTMATTER_HREF_RE.search(ahref):
                continue
            if _BACKMATTER_RE.match(atitle) or _BACKMATTER_HREF_RE.search(ahref):
                continue
            if _is_site_nav_or_social_link(atitle, ahref, sample.pageUrl, base_url):
                continue
            if atitle not in excluded_suspected:
                excluded_suspected.append(atitle)

    if excluded_suspected:
        if "excluded_suspected_chapters" not in all_noise:
            all_noise.append("excluded_suspected_chapters")
        sample_names = "、".join(excluded_suspected[:5])
        excl_msg = (
            f"目录选择器 '{best_sel}' 在可信目录区排除了 {len(excluded_suspected)} 项疑似有效章节"
            f"（{sample_names}），请人工复核是否应包含（或改用 'nav#toc ol > li > a'）。"
        )
        uncertainties.append(excl_msg)
        diags.append(
            Diagnostic(
                severity="warning",
                category="runtime",
                code="HEURISTIC_TOC_EXCLUDED_CHAPTERS",
                message=excl_msg,
                fieldPath="toc.listSelector",
            )
        )

    nav_rows = sum(
        1
        for ch in chapters
        if _is_site_nav_or_social_link(ch.get("title"), ch.get("chapterUrl"), sample.pageUrl, base_url)
    )
    needs_review = (not best_res.ok) or bool(all_noise) or nav_rows > 0 or bool(diags)
    manual_reason: str | None = None
    if not best_res.ok:
        manual_reason = "目录候选在执行器验证中存在缺失字段或错误，请人工调整 toc.listSelector。"
    elif "latest_chapters_section" in all_noise:
        manual_reason = diags[0].message if diags else "目录候选顶部仍混入「最新章节」分区，请人工调整选择器。"
    elif "excluded_suspected_chapters" in all_noise:
        manual_reason = next(
            (d.message for d in diags if d.code == "HEURISTIC_TOC_EXCLUDED_CHAPTERS"),
            "目录选择器在可信目录区排除了疑似有效章节，请人工复核 toc.listSelector。",
        )
    elif "duplicate_chapter_urls" in all_noise:
        manual_reason = "目录候选包含重复章节链接，未找到覆盖相同章节的去重选择器，请人工复核 toc.listSelector。"
    elif all_noise or nav_rows > 0:
        manual_reason = f"目录候选可能包含非章节链接（{', '.join(all_noise)}），请人工确认首章与章节顺序。"

    if manual_reason and manual_reason not in uncertainties:
        uncertainties.append(manual_reason)
    if manual_reason and not diags:
        diags.append(
            Diagnostic(
                severity="warning",
                category="runtime",
                code="HEURISTIC_NOISE_DETECTED",
                message=manual_reason,
                fieldPath="toc.listSelector",
            )
        )

    preview = _build_stage_preview(
        stage="toc",
        res=best_res,
        selected_selector=best_sel,
        noise_signals=all_noise,
        needs_manual_review=needs_review,
        manual_review_reason=manual_reason,
        extra_diagnostics=diags,
    )
    rationale = f"目录阶段经执行器验证匹配 '{best_sel}'（{len(chapters)} 章）。"
    evidenced = {"listSelector", "title", "chapterUrl"} if chapters else set()
    # If the selected full chapter list is strongly descending (and not a mixed latest+body list), suggest Legado reverse ('-').
    _markers, _asc, _desc = _chapter_sequence_stats(chapters)
    if (
        _desc >= 3
        and _desc > _asc * 2
        and len(chapters) >= 4
        and not contamination_notes
        and "duplicate_chapter_urls" not in all_noise
    ):
        best_rule = {**best_rule, "reverse": True}
        evidenced.add("reverse")
        rationale += " 检测到章节序号倒序，已自动建议 reverse=true。"
    # A text-only pager must remain on the same catalog path.
    if chapters and not existing_next_page_rule:
        candidates = [{"selector": "a[rel='next'][href]"}]
        current = urlparse(sample.pageUrl)
        seen_labels: set[str] = set()
        for link in soup.select("a[href]"):
            label = link.get_text(strip=True)
            if label not in ("下一页", "下一頁", "Next") or label in seen_labels:
                continue
            try:
                target = urlparse(urljoin(sample.pageUrl, str(link["href"])))
            except ValueError:
                continue
            if target.path == current.path and target.query and target.query != current.query:
                seen_labels.add(label)
                candidates.append({
                    "selector": f"//a[@href][contains(text(),'{label}')]",
                    "ruleType": "xpath",
                })
        for template in candidates:
            next_rule = {**template, "extract": "attr", "attr": "href", "scope": "document"}
            candidate_rule = {**best_rule, "nextPageUrl": next_rule}
            probe = _build_probe_spec(base_url=base_url, toc=candidate_rule)
            res = test_stage(probe, "toc", sample) if probe is not None else None
            if res is not None and res.ok and any(d.code == "TOC_NEXT_PAGE_NOT_REPLAYED" for d in res.diagnostics):
                best_rule = candidate_rule
                evidenced.add("nextPageUrl")
                uncertainties.append("检测到目录下一页，当前样本只能验证这一页。")
                break
    return best_rule, rationale, uncertainties, diags, preview, evidenced, set()


def _suggest_content_stage(
    soup: BeautifulSoup,
    base_url: str,
    sample: PageSample,
    *,
    continuation_samples: list[PageSample] | None = None,
    existing_pagination: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str, list[str], list[Diagnostic], dict[str, Any], set[str], set[str]]:
    uncertainties: list[str] = []
    diags: list[Diagnostic] = []
    evidenced_fields: set[str] = set()
    removed_fields: set[str] = set()

    body_candidates = [
        "#chapter-content",
        ".chapter-content",
        "#content.showtxt",
        "#content",
        ".read-content",
        "main > section",
        "td.content",
        ".content",
        "#chapter",
        "article.reading-container",
        "article",
        "main",
    ]
    body_sel, _ = _first_matching_selector(soup, body_candidates)
    found_body = bool(body_sel)
    if not body_sel:
        body_sel = "body"
        uncertainties.append("正文页未识别到独立正文容器，回退为 'body'。")
    else:
        evidenced_fields.add("body")

    stage_dict: dict[str, Any] = {
        "body": {"selector": body_sel, "extract": "text", "scope": "document"},
    }
    title_candidates = [
        "#chapter .chapter-heading",
        ".chapter-heading",
        ".chapter-title",
        ".book.reader h1",
        "h2.readerhead2",
        "main section h2",
        "article h1",
        "main h1",
        "main h2",
        "h1",
        "h2",
    ]
    for title_sel in title_candidates:
        if not _is_valid_v1_selector(title_sel) or not soup.select(title_sel):
            continue
        title_rule = {"selector": title_sel, "extract": "text", "scope": "document"}
        probe_title = _build_probe_spec(
            base_url=base_url,
            content={"body": stage_dict["body"], "title": title_rule},
        )
        if probe_title is None:
            continue
        title_res = test_stage(probe_title, "content", sample)
        if title_res.ok and isinstance(title_res.extracted, dict) and title_res.extracted.get("title"):
            stage_dict["title"] = title_rule
            evidenced_fields.add("title")
            break

    if continuation_samples and not existing_pagination:
        target_p2 = urldefrag(continuation_samples[0].pageUrl)[0]
        for a_el in soup.select("a[href]"):
            raw_href = str(a_el.get("href") or "").strip()
            if not raw_href:
                continue
            try:
                resolved = urldefrag(urljoin(sample.pageUrl, raw_href))[0]
            except ValueError:
                continue
            if resolved != target_p2:
                continue
            cand_sels: list[str] = []
            el_id = a_el.get("id")
            if isinstance(el_id, str) and el_id.strip():
                cand_sels.append(f"a#{el_id.strip()}")
            el_cls = a_el.get("class")
            if isinstance(el_cls, list) and el_cls:
                cand_sels.append(f"a.{el_cls[0]}")
            if a_el.get("rel"):
                cand_sels.append("a[rel='next']")
            for sel in cand_sels:
                if not _is_valid_v1_selector(sel):
                    continue
                if len(soup.select(sel)) == 1:
                    stage_dict["pagination"] = {
                        "nextPageUrl": {"selector": sel, "extract": "attr", "attr": "href", "scope": "document"},
                        "maxPages": 20,
                    }
                    evidenced_fields.add("pagination")
                    break
            if "pagination" in stage_dict:
                break

    probe = _build_probe_spec(base_url=base_url, content=stage_dict)
    res = test_stage(probe, "content", sample) if probe else None
    if not found_body and not (res is not None and res.ok):
        evidenced_fields.discard("body")
    needs_review = body_sel == "body" or (res is not None and not res.ok)
    manual_reason = "正文页未识别到独立正文容器或正文提取失败，请人工确认 content.body 选择器。" if needs_review else None
    if manual_reason:
        diags.append(
            Diagnostic(
                severity="warning",
                category="runtime",
                code="HEURISTIC_LOW_CONFIDENCE",
                message=manual_reason,
                fieldPath="content.body",
            )
        )

    preview = _build_stage_preview(
        stage="content",
        res=res,
        selected_selector=body_sel,
        noise_signals=[],
        needs_manual_review=needs_review,
        manual_review_reason=manual_reason,
        extra_diagnostics=diags,
    )
    return (
        stage_dict,
        f"正文阶段识别容器 '{body_sel}'。",
        uncertainties,
        diags,
        preview,
        evidenced_fields,
        removed_fields,
    )


def _extract_first_hit(stage: StageName, res: Any) -> Any:
    if res is None:
        return None
    ext = res.extracted
    if isinstance(ext, list):
        return ext[0] if ext else None
    if isinstance(ext, dict):
        if stage == "content":
            body = str(ext.get("body") or "")
            return {
                **({"title": ext["title"]} if ext.get("title") else {}),
                "bodyCharacters": len(body),
                "bodyPreview": body[:160],
            }
        return ext
    return None


def _build_stage_preview(
    *,
    stage: StageName,
    res: Any,
    selected_selector: str | None,
    noise_signals: list[str],
    needs_manual_review: bool,
    manual_review_reason: str | None,
    extra_diagnostics: list[Diagnostic],
) -> dict[str, Any]:
    exec_diags: list[dict[str, Any]] = [d.model_dump() for d in (res.diagnostics if res is not None else [])]
    extra_dicts = [d.model_dump() for d in extra_diagnostics]
    merged_diags = exec_diags + [d for d in extra_dicts if d not in exec_diags]
    return {
        "stage": stage,
        "ok": bool(res.ok) if res is not None else False,
        "matchCount": int(res.matchCount) if res is not None else 0,
        "firstHit": _extract_first_hit(stage, res),
        "missingFields": list(res.missingFields) if res is not None else [],
        "diagnostics": merged_diags,
        "noiseSignals": list(noise_signals),
        "needsManualReview": bool(needs_manual_review),
        "manualReviewReason": manual_review_reason,
        "selectedSelector": selected_selector,
    }


def _flatten_spec(value: Any, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(value, dict):
        for key in sorted(value.keys()):
            next_prefix = f"{prefix}.{key}" if prefix else str(key)
            child = value[key]
            if isinstance(child, dict):
                out.update(_flatten_spec(child, next_prefix))
            else:
                out[next_prefix] = child
    elif prefix:
        out[prefix] = value
    return out


def compute_spec_diff(before: dict[str, Any] | None, after: dict[str, Any]) -> list[dict[str, Any]]:
    """Compute fieldPath-indexed structured diff between two SourceSpec objects."""
    before_flat = _flatten_spec(before or {})
    after_flat = _flatten_spec(after)
    all_keys = sorted(set(before_flat.keys()) | set(after_flat.keys()))
    diffs: list[dict[str, Any]] = []
    for key in all_keys:
        in_before = key in before_flat
        in_after = key in after_flat
        if not in_before and in_after:
            diffs.append({"fieldPath": key, "before": None, "after": after_flat[key], "changeType": "added"})
        elif in_before and not in_after:
            diffs.append({"fieldPath": key, "before": before_flat[key], "after": None, "changeType": "removed"})
        elif before_flat[key] != after_flat[key]:
            diffs.append(
                {"fieldPath": key, "before": before_flat[key], "after": after_flat[key], "changeType": "modified"}
            )
    return diffs


@dataclass(slots=True)
class StageSuggestion:
    stage: StageName
    stage_rule: dict[str, Any]
    rationale: str
    uncertainties: list[str]
    diagnostics: list[Diagnostic] = field(default_factory=list)
    preview: dict[str, Any] = field(default_factory=dict)
    evidenced_fields: set[str] = field(default_factory=set)
    removed_fields: set[str] = field(default_factory=set)


_REQUIRED_STAGE_FIELDS: dict[StageName, tuple[str, ...]] = {
    "search": ("method", "charset", "urlTemplate", "listSelector", "title", "bookUrl"),
    "detail": ("title",),
    "toc": ("listSelector", "title", "chapterUrl"),
    "content": ("body",),
}


def _merge_stage_rule(
    stage_name: StageName,
    existing_stage: dict[str, Any] | None,
    suggestion: StageSuggestion,
) -> dict[str, Any]:
    """Merge heuristic field evidence into existing stage rules while preserving unrecognized fields."""
    if not isinstance(existing_stage, dict):
        return copy.deepcopy(suggestion.stage_rule)
    merged = copy.deepcopy(existing_stage)
    for field_key in suggestion.evidenced_fields:
        if field_key in suggestion.stage_rule:
            merged[field_key] = copy.deepcopy(suggestion.stage_rule[field_key])
    for field_key in suggestion.removed_fields:
        merged.pop(field_key, None)
    for req_key in _REQUIRED_STAGE_FIELDS.get(stage_name, ()):
        if merged.get(req_key) is None and req_key in suggestion.stage_rule:
            merged[req_key] = copy.deepcopy(suggestion.stage_rule[req_key])
    return merged


_JSON_LIST_PRIORITY_KEYS = ("books", "list", "items", "records", "chapters", "catalog", "results", "data")
_JSON_FIELD_KEYS: dict[str, tuple[str, ...]] = {
    "title": ("title", "name", "bookName", "book_name", "chapterName", "chapter_name"),
    "bookUrl": ("bookUrl", "book_url", "url", "href", "detailUrl", "link"),
    "chapterUrl": ("chapterUrl", "chapter_url", "url", "href", "link"),
    "author": ("author", "authorName", "author_name", "writer"),
    "description": ("description", "intro", "summary", "abstract", "desc"),
    "coverUrl": ("coverUrl", "cover_url", "cover", "image", "img", "pic"),
    "tocUrl": ("tocUrl", "toc_url", "catalogUrl", "chapterListUrl"),
    "body": ("body", "content", "text", "chapterContent", "chapter_content"),
}


def _jp_child(path: str, key: str) -> str:
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
        return f"{path}.{key}"
    return f"{path}['{key}']"


def _find_json_arrays(obj: Any, path: str = "$", depth: int = 0) -> list[tuple[str, list[dict[str, Any]]]]:
    out: list[tuple[str, list[dict[str, Any]]]] = []
    if depth > 6:
        return out
    if isinstance(obj, list) and obj and all(isinstance(x, dict) for x in obj[:5]):
        out.append((f"{path}[*]", [x for x in obj if isinstance(x, dict)]))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            out.extend(_find_json_arrays(v, _jp_child(path, str(k)), depth + 1))
    return out


def _pick_json_key_path(
    sample_dict: dict[str, Any],
    candidates: tuple[str, ...],
    *,
    prefix: str = "$",
) -> str | None:
    lower_map = {k.lower(): k for k in sample_dict}
    for cand in candidates:
        if cand in sample_dict and isinstance(sample_dict[cand], (str, int, float)) and str(sample_dict[cand]).strip():
            return _jp_child(prefix, cand)
        actual = lower_map.get(cand.lower())
        if actual is not None and isinstance(sample_dict[actual], (str, int, float)) and str(sample_dict[actual]).strip():
            return _jp_child(prefix, actual)
    return None


def _pick_json_doc_field(obj: Any, candidates: tuple[str, ...], path: str = "$", depth: int = 0) -> str | None:
    if depth > 4 or not isinstance(obj, dict):
        return None
    hit = _pick_json_key_path(obj, candidates, prefix=path)
    if hit:
        return hit
    for container_key in ("data", "book", "chapter", "result", "item", "info"):
        if container_key in obj and isinstance(obj[container_key], dict):
            sub = _pick_json_doc_field(obj[container_key], candidates, _jp_child(path, container_key), depth + 1)
            if sub:
                return sub
    return None


def _suggest_json_stage(
    stage: StageName,
    sample: PageSample,
    *,
    base_url: str,
    existing_stage: dict[str, Any] | None = None,
) -> StageSuggestion:
    doc = parse_json_document(sample.html)
    evidenced: set[str] = set()
    diags: list[Diagnostic] = []
    uncertainties: list[str] = []

    if stage in ("search", "toc"):
        arrays = _find_json_arrays(doc)
        best_tuple: tuple[float, str, dict[str, Any], Any] | None = None
        url_field = "bookUrl" if stage == "search" else "chapterUrl"
        for arr_path, items in arrays:
            first = items[0]
            title_sel = _pick_json_key_path(first, _JSON_FIELD_KEYS["title"])
            url_sel = _pick_json_key_path(first, _JSON_FIELD_KEYS[url_field])
            if not title_sel or not url_sel:
                continue
            rule: dict[str, Any] = {
                "listRuleType": "jsonpath",
                "listSelector": arr_path,
                "title": {"ruleType": "jsonpath", "selector": title_sel, "extract": "text", "scope": "item"},
                url_field: {"ruleType": "jsonpath", "selector": url_sel, "extract": "text", "scope": "item"},
            }
            if stage == "search":
                author_sel = _pick_json_key_path(first, _JSON_FIELD_KEYS["author"])
                if author_sel:
                    rule["author"] = {"ruleType": "jsonpath", "selector": author_sel, "extract": "text", "scope": "item"}
                tpl = (existing_stage or {}).get("urlTemplate") or f"{base_url}/search?q={{keyword}}"
                rule.update({"method": "GET", "charset": "utf-8", "urlTemplate": tpl})
            probe = _build_probe_spec(base_url=base_url, **{stage: rule})
            res = test_stage(probe, stage, sample) if probe is not None else None
            score = (100.0 if res and res.ok else 0.0) + min(20.0, len(items))
            if any(pk in arr_path.lower() for pk in _JSON_LIST_PRIORITY_KEYS):
                score += 10.0
            if best_tuple is None or score > best_tuple[0]:
                best_tuple = (score, arr_path, rule, res)

        if best_tuple is not None:
            _score, arr_path, rule, res = best_tuple
            evidenced = {"listSelector", "title", url_field}
            if stage == "search" and "author" in rule:
                evidenced.add("author")
            preview = _build_stage_preview(
                stage=stage,
                res=res,
                selected_selector=arr_path,
                noise_signals=[],
                needs_manual_review=not (res is not None and res.ok),
                manual_review_reason=None if (res is not None and res.ok) else "JSONPath 候选执行校验存在问题，请人工复核。",
                extra_diagnostics=diags,
            )
            return StageSuggestion(
                stage=stage,
                stage_rule=rule,
                rationale=f"{stage} JSON 接口自动推断列表路径 '{arr_path}'。",
                uncertainties=uncertainties,
                diagnostics=diags,
                preview=preview,
                evidenced_fields=evidenced,
            )
        uncertainties.append(f"JSON {stage} 样本未识别到包含标题和链接的对象数组。")
        return StageSuggestion(stage=stage, stage_rule={}, rationale="未找到匹配的 JSON 列表。", uncertainties=uncertainties)

    # detail / content JSON
    rule = {}
    if stage == "detail":
        for fn in ("title", "author", "description", "coverUrl", "tocUrl"):
            sel = _pick_json_doc_field(doc, _JSON_FIELD_KEYS[fn])
            if sel:
                rule[fn] = {"ruleType": "jsonpath", "selector": sel, "extract": "text", "scope": "document"}
                evidenced.add(fn)
    else:
        for fn in ("body", "title"):
            sel = _pick_json_doc_field(doc, _JSON_FIELD_KEYS[fn])
            if sel:
                rule[fn] = {"ruleType": "jsonpath", "selector": sel, "extract": "text", "scope": "document"}
                evidenced.add(fn)
    probe = _build_probe_spec(base_url=base_url, **{stage: rule}) if rule else None
    res = test_stage(probe, stage, sample) if probe is not None else None
    selected = (rule.get("title") or rule.get("body") or {}).get("selector")
    preview = _build_stage_preview(
        stage=stage,
        res=res,
        selected_selector=selected,
        noise_signals=[],
        needs_manual_review=not (res is not None and res.ok),
        manual_review_reason=None if (res is not None and res.ok) else "JSONPath 字段规则校验未完全通过，请人工复核。",
        extra_diagnostics=diags,
    )
    return StageSuggestion(
        stage=stage,
        stage_rule=rule,
        rationale=f"{stage} JSON 接口自动推断字段：{', '.join(sorted(evidenced)) or '无'}。",
        uncertainties=uncertainties,
        diagnostics=diags,
        preview=preview,
        evidenced_fields=evidenced,
    )


def suggest_rules(
    stage: StageName,
    sample: PageSample,
    *,
    base_url: str | None = None,
    all_samples: dict[StageName, PageSample] | None = None,
    existing_stage: dict[str, Any] | None = None,
    content_continuation_samples: list[PageSample] | None = None,
) -> StageSuggestion:
    """Suggest declarative rules (HTML CSS/XPath or JSONPath) for a single stage using executor verification."""
    inferred_base = (base_url or origin_of(sample.pageUrl) or "https://example.invalid").rstrip("/")
    if sample.sampleFormat == "json" or (sample.sampleFormat is None and looks_like_json_document(sample.html)):
        return _suggest_json_stage(stage, sample, base_url=inferred_base, existing_stage=existing_stage)
    soup = BeautifulSoup(sample.html, "lxml")
    check_dom_budget(soup, max_nodes=MAX_DOM_NODES)
    ctx_samples = all_samples or {}

    if stage == "search":
        detail_sample = ctx_samples.get("detail")
        existing_url_template = (
            existing_stage.get("urlTemplate")
            if isinstance(existing_stage, dict) and isinstance(existing_stage.get("urlTemplate"), str)
            else None
        )
        rule, rationale, uncertainties, diags, preview, evidenced_fields, removed_fields = _suggest_search_stage(
            soup,
            inferred_base,
            sample,
            detail_page_url=detail_sample.pageUrl if detail_sample else None,
            existing_url_template=existing_url_template,
            existing_stage=existing_stage if isinstance(existing_stage, dict) else None,
        )
    elif stage == "detail":
        toc_sample = ctx_samples.get("toc")
        rule, rationale, uncertainties, diags, preview, evidenced_fields, removed_fields = _suggest_detail_stage(
            soup,
            inferred_base,
            sample,
            toc_page_url=toc_sample.pageUrl if toc_sample else None,
            allow_description_metadata=not (existing_stage or {}).get("description"),
        )
    elif stage == "toc":
        content_sample = ctx_samples.get("content")
        rule, rationale, uncertainties, diags, preview, evidenced_fields, removed_fields = _suggest_toc_stage(
            soup,
            inferred_base,
            sample,
            content_page_url=content_sample.pageUrl if content_sample else None,
            existing_next_page_rule=bool((existing_stage or {}).get("nextPageUrl")),
        )
    else:
        rule, rationale, uncertainties, diags, preview, evidenced_fields, removed_fields = _suggest_content_stage(
            soup,
            inferred_base,
            sample,
            continuation_samples=content_continuation_samples,
            existing_pagination=(existing_stage or {}).get("pagination"),
        )

    return StageSuggestion(
        stage=stage,
        stage_rule=rule,
        rationale=rationale,
        uncertainties=uncertainties,
        diagnostics=diags,
        preview=preview,
        evidenced_fields=evidenced_fields,
        removed_fields=removed_fields,
    )


def suggest_full_spec(
    samples: dict[StageName, PageSample],
    *,
    base_url: str,
    name: str,
    spec_id: str,
    base_spec: dict[str, Any] | None = None,
    all_context_samples: dict[StageName, PageSample] | None = None,
    content_continuation_samples: list[PageSample] | None = None,
) -> dict[str, Any]:
    """Generate a validated full SourceSpec v1 candidate from available stage samples."""
    clean_base = base_url.rstrip("/")
    source_base = copy.deepcopy(base_spec) if isinstance(base_spec, dict) else None
    candidate: dict[str, Any] = {
        "schemaVersion": 1,
        "id": spec_id,
        "kind": "novel",
        "name": name,
        "baseUrl": clean_base,
        "search": copy.deepcopy((source_base or {}).get("search"))
        or {
            "method": "GET",
            "charset": "utf-8",
            "urlTemplate": f"{clean_base}/search?q={{keyword}}",
            "listSelector": ".book-card",
            "title": {"selector": "a", "extract": "text", "scope": "item"},
            "bookUrl": {"selector": "a", "extract": "attr", "attr": "href", "scope": "item"},
        },
        "detail": copy.deepcopy((source_base or {}).get("detail"))
        or {"title": {"selector": "h1", "extract": "text", "scope": "document"}},
        "toc": copy.deepcopy((source_base or {}).get("toc"))
        or {
            "listSelector": "ul > li > a",
            "title": {"extract": "text", "scope": "self"},
            "chapterUrl": {"extract": "attr", "attr": "href", "scope": "self"},
        },
        "content": copy.deepcopy((source_base or {}).get("content"))
        or {"body": {"selector": "#chapter-content", "extract": "text", "scope": "document"}},
    }
    if source_base and source_base.get("responseCharset") is not None:
        candidate["responseCharset"] = source_base["responseCharset"]
    if source_base and source_base.get("loginUrl") is not None:
        candidate["loginUrl"] = source_base["loginUrl"]
    for meta_key in ("group", "bookUrlPattern", "allowedCoverOrigins", "headers"):
        if source_base and source_base.get(meta_key) is not None:
            candidate[meta_key] = copy.deepcopy(source_base[meta_key])
    if source_base and source_base.get("explore") is not None:
        candidate["explore"] = copy.deepcopy(source_base["explore"])

    context_samples = dict(all_context_samples) if all_context_samples is not None else dict(samples)
    rationales: list[str] = []
    uncertainties: list[str] = []
    heuristic_diags: list[Diagnostic] = []
    stage_previews: dict[str, Any] = {}
    suggestions_by_stage: dict[StageName, StageSuggestion] = {}

    for stage_name in ("search", "detail", "toc", "content"):
        sample = samples.get(stage_name)  # type: ignore[arg-type]
        if sample is None:
            uncertainties.append(f"缺少 {stage_name} 样本，沿用当前草稿或默认规则。")
            continue
        existing_stage = (source_base or {}).get(stage_name)
        suggestion = suggest_rules(
            stage_name,  # type: ignore[arg-type]
            sample,
            base_url=clean_base,
            all_samples=context_samples,
            existing_stage=existing_stage if isinstance(existing_stage, dict) else None,
            content_continuation_samples=content_continuation_samples if stage_name == "content" else None,
        )
        suggestions_by_stage[stage_name] = suggestion  # type: ignore[index]
        candidate[stage_name] = _merge_stage_rule(
            stage_name,  # type: ignore[arg-type]
            existing_stage if isinstance(existing_stage, dict) else None,
            suggestion,
        )
        rationales.append(suggestion.rationale)
        uncertainties.extend(suggestion.uncertainties)
        heuristic_diags.extend(suggestion.diagnostics)

    validation = validate_source(candidate)
    diagnostics: list[Diagnostic] = list(validation.diagnostics)
    if validation.valid and validation.spec is not None:
        candidate = validation.spec.model_dump(mode="json", exclude_none=True)

    toc_sample_for_stops = context_samples.get("toc")
    for stage_name, sample in samples.items():
        sug = suggestions_by_stage.get(stage_name)
        if validation.valid and validation.spec is not None:
            stop_urls: set[str] | None = None
            cont_samples: list[PageSample] | None = None
            if stage_name == "content" and validation.spec.content.pagination is not None:
                cont_samples = content_continuation_samples
                if toc_sample_for_stops is not None:
                    toc_stops = extract_toc_stop_urls(
                        validation.spec,
                        toc_sample_for_stops,
                        current_content_url=sample.pageUrl,
                    )
                    if toc_stops:
                        stop_urls = toc_stops
            res = test_stage(
                validation.spec,
                stage_name,
                sample,
                continuation_samples=cont_samples,
                stop_urls=stop_urls,
            )
            merged_selector = sug.preview.get("selectedSelector") if sug else None
            if stage_name == "search":
                merged_selector = validation.spec.search.listSelector
            elif stage_name == "detail":
                merged_selector = validation.spec.detail.title.selector
            elif stage_name == "toc":
                merged_selector = validation.spec.toc.listSelector
            elif stage_name == "content":
                merged_selector = validation.spec.content.body.selector
            sug_needs_review = bool(sug.preview.get("needsManualReview")) if sug else False
            needs_review = (not res.ok) or sug_needs_review
            manual_reason = sug.preview.get("manualReviewReason") if sug else None
            if not res.ok and not manual_reason:
                manual_reason = f"{stage_name} 合并后规则在执行器验证中存在错误，请人工复核。"
            preview = _build_stage_preview(
                stage=stage_name,
                res=res,
                selected_selector=merged_selector,
                noise_signals=list(sug.preview.get("noiseSignals") or []) if sug else [],
                needs_manual_review=needs_review,
                manual_review_reason=manual_reason,
                extra_diagnostics=sug.diagnostics if sug else [],
            )
            stage_previews[stage_name] = preview
            for d in res.diagnostics:
                if d not in diagnostics:
                    diagnostics.append(d)
        elif sug is not None and sug.preview:
            stage_previews[stage_name] = sug.preview

    for hd in heuristic_diags:
        if hd not in diagnostics:
            diagnostics.append(hd)

    diff = compute_spec_diff(source_base, candidate)
    return {
        "candidateSpec": candidate,
        "schemaValid": validation.valid,
        "diagnostics": [d.model_dump() for d in diagnostics],
        "diff": diff,
        "rationale": " ".join(rationales) if rationales else "基于当前样本生成的启发式候选。",
        "uncertainties": uncertainties,
        "stagePreviews": stage_previews,
    }
