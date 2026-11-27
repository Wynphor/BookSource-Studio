"""Deterministic HTML heuristic rule suggestion and SourceSpec diff utilities."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlparse

from bs4 import BeautifulSoup, Tag

from core.css_subset import MAX_DOM_NODES, SelectorValidationError, check_dom_budget, validate_css_selector
from core.runner import PageSample, StageName, test_stage
from core.source_spec import Diagnostic, validate_source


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


def _infer_search_url_template(base_url: str, search_page_url: str | None) -> str:
    clean_base = base_url.rstrip("/")
    if not search_page_url:
        return f"{clean_base}/search?q={{keyword}}"
    parsed = urlparse(search_page_url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return f"{clean_base}/search?q={{keyword}}"
    origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    path = parsed.path or "/search"
    params = parse_qsl(parsed.query, keep_blank_values=True)
    if params:
        # Replace the most likely query param value with {keyword}
        preferred = ("q", "keyword", "kw", "key", "searchkey", "search", "wd", "s")
        target_idx = 0
        for idx, (k, _v) in enumerate(params):
            if k.lower() in preferred:
                target_idx = idx
                break
        rebuilt: list[str] = []
        for idx, (k, v) in enumerate(params):
            val = "{keyword}" if idx == target_idx else v
            rebuilt.append(f"{k}={val}")
        return f"{origin}{path}?{'&'.join(rebuilt)}"
    return f"{origin}{path}?q={{keyword}}"


def _suggest_search_stage(soup: BeautifulSoup, base_url: str, page_url: str) -> tuple[dict[str, Any], str, list[str]]:
    uncertainties: list[str] = []
    list_candidates = [
        "#search-results .book-card",
        ".search-results .book-card",
        ".book-card",
        ".book-item",
        ".result-item",
        ".novel-item",
        "#search-results li",
        ".search-list > li",
        "main article",
        "ul > li",
        "table tr",
    ]
    list_sel, items = _first_matching_selector(soup, list_candidates)
    if list_sel is None:
        list_sel = "article"
        uncertainties.append("未识别到明确的搜索结果列表容器，使用了回退选择器 'article'。")

    url_template = _infer_search_url_template(base_url, page_url)
    if not items:
        return (
            {
                "method": "GET",
                "charset": "utf-8",
                "urlTemplate": url_template,
                "listSelector": list_sel,
                "title": {"selector": "a", "extract": "text", "scope": "item"},
                "bookUrl": {"selector": "a", "extract": "attr", "attr": "href", "scope": "item"},
            },
            f"搜索阶段未匹配到列表元素，保留基础模板 ({list_sel})。",
            uncertainties,
        )

    first_item = items[0]
    if first_item.name == "a" and first_item.get("href"):
        title_rule: dict[str, Any] = {"extract": "text", "scope": "self"}
        book_url_rule: dict[str, Any] = {"extract": "attr", "attr": "href", "scope": "self"}
    else:
        title_sel, _ = _first_matching_selector(
            first_item,
            [".book-title a", ".title a", "h2 a", "h3 a", "a.book-link", "a", ".book-title", "h2", "h3"],
        )
        link_sel, _ = _first_matching_selector(
            first_item,
            ["a.book-link", ".book-title a", "h2 a", "h3 a", "a[href]"],
        )
        title_rule = {"selector": title_sel or "a", "extract": "text", "scope": "item"}
        book_url_rule = {"selector": link_sel or "a", "extract": "attr", "attr": "href", "scope": "item"}

    author_sel, _ = _first_matching_selector(
        first_item,
        [".book-author", ".author", ".writer", "span.author", "p.author"],
    )
    stage_dict: dict[str, Any] = {
        "method": "GET",
        "charset": "utf-8",
        "urlTemplate": url_template,
        "listSelector": list_sel,
        "title": title_rule,
        "bookUrl": book_url_rule,
    }
    if author_sel:
        stage_dict["author"] = {"selector": author_sel, "extract": "text", "scope": "item"}
    else:
        uncertainties.append("搜索列表项中未检测到作者节点，已省略 search.author。")

    return stage_dict, f"搜索阶段匹配列表 '{list_sel}'（{len(items)} 项）。", uncertainties


def _suggest_detail_stage(soup: BeautifulSoup) -> tuple[dict[str, Any], str, list[str]]:
    uncertainties: list[str] = []
    title_sel, _ = _first_matching_selector(
        soup,
        ["#book-detail .detail-title", ".detail-title", "#book-detail h1", "h1.title", "h1", ".book-title", "h2"],
    )
    if not title_sel:
        title_sel = "h1"
        uncertainties.append("详情页未检测到明确标题节点，回退为 'h1'。")

    stage_dict: dict[str, Any] = {
        "title": {"selector": title_sel, "extract": "text", "scope": "document"},
    }

    author_sel, _ = _first_matching_selector(
        soup,
        ["#book-detail .detail-author span", ".detail-author span", "#book-detail .detail-author", ".detail-author", ".author span", ".author"],
    )
    if author_sel:
        stage_dict["author"] = {"selector": author_sel, "extract": "text", "scope": "document"}

    desc_sel, _ = _first_matching_selector(
        soup,
        ["#book-detail .detail-intro", ".detail-intro", ".book-intro", ".intro", "#intro", ".description"],
    )
    if desc_sel:
        stage_dict["description"] = {"selector": desc_sel, "extract": "text", "scope": "document"}

    cover_sel, cover_matches = _first_matching_selector(
        soup,
        ["#book-detail img.detail-cover", "img.detail-cover", ".cover img", "#book-detail img", "img"],
    )
    if cover_sel and cover_matches[0].get("src"):
        stage_dict["coverUrl"] = {"selector": cover_sel, "extract": "attr", "attr": "src", "scope": "document"}

    toc_sel, toc_matches = _first_matching_selector(
        soup,
        ["#book-detail a.toc-entry", "a.toc-entry", "a.catalog-link", "a[href*='toc']", "a[href*='catalog']"],
    )
    if toc_sel and toc_matches[0].get("href"):
        stage_dict["tocUrl"] = {"selector": toc_sel, "extract": "attr", "attr": "href", "scope": "document"}
    else:
        uncertainties.append("详情页未找到独立目录链接，将默认使用详情页 URL 作为目录地址。")

    return stage_dict, f"详情阶段提取主标题 '{title_sel}'。", uncertainties


def _suggest_toc_stage(soup: BeautifulSoup) -> tuple[dict[str, Any], str, list[str]]:
    uncertainties: list[str] = []
    list_sel, items = _first_matching_selector(
        soup,
        [
            "#chapter-list > li > a",
            "#chapter-list a",
            ".chapter-list > li > a",
            ".chapter-list a",
            "#list dd > a",
            "#list a",
            "nav ul > li > a",
            "ul > li > a",
            "#chapter-list > li",
            "ul > li",
        ],
    )
    if list_sel is None:
        list_sel = "ul > li > a"
        uncertainties.append("目录页未检测到章节列表容器，回退为 'ul > li > a'。")

    if items and items[0].name == "a":
        title_rule: dict[str, Any] = {"extract": "text", "scope": "self"}
        chapter_url_rule: dict[str, Any] = {"extract": "attr", "attr": "href", "scope": "self"}
    else:
        title_rule = {"selector": "a", "extract": "text", "scope": "item"}
        chapter_url_rule = {"selector": "a", "extract": "attr", "attr": "href", "scope": "item"}

    stage_dict = {
        "listSelector": list_sel,
        "title": title_rule,
        "chapterUrl": chapter_url_rule,
    }
    return stage_dict, f"目录阶段匹配 '{list_sel}'（{len(items)} 章）。", uncertainties


def _suggest_content_stage(soup: BeautifulSoup) -> tuple[dict[str, Any], str, list[str]]:
    uncertainties: list[str] = []
    body_sel, _ = _first_matching_selector(
        soup,
        [
            "#chapter-content",
            ".chapter-content",
            "#content",
            ".content",
            ".read-content",
            "#chapter",
            "article",
            "main",
        ],
    )
    if not body_sel:
        body_sel = "body"
        uncertainties.append("正文页未识别到独立正文容器，回退为 'body'。")

    stage_dict: dict[str, Any] = {
        "body": {"selector": body_sel, "extract": "text", "scope": "document"},
    }
    title_sel, _ = _first_matching_selector(
        soup,
        ["#chapter .chapter-heading", ".chapter-heading", ".chapter-title", "article h1", "h1", "h2"],
    )
    if title_sel:
        stage_dict["title"] = {"selector": title_sel, "extract": "text", "scope": "document"}

    return stage_dict, f"正文阶段识别容器 '{body_sel}'。", uncertainties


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


def suggest_rules(stage: StageName, sample: PageSample, *, base_url: str | None = None) -> StageSuggestion:
    """Suggest declarative v1 CSS rules for a single page stage."""
    soup = BeautifulSoup(sample.html, "lxml")
    check_dom_budget(soup, max_nodes=MAX_DOM_NODES)
    inferred_base = base_url or "https://example.invalid"

    if stage == "search":
        rule, rationale, uncertainties = _suggest_search_stage(soup, inferred_base, sample.pageUrl)
    elif stage == "detail":
        rule, rationale, uncertainties = _suggest_detail_stage(soup)
    elif stage == "toc":
        rule, rationale, uncertainties = _suggest_toc_stage(soup)
    else:
        rule, rationale, uncertainties = _suggest_content_stage(soup)

    return StageSuggestion(stage=stage, stage_rule=rule, rationale=rationale, uncertainties=uncertainties)


def suggest_full_spec(
    samples: dict[StageName, PageSample],
    *,
    base_url: str,
    name: str,
    spec_id: str,
    base_spec: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate a validated full SourceSpec v1 candidate from available stage samples."""
    clean_base = base_url.rstrip("/")
    candidate: dict[str, Any] = {
        "schemaVersion": 1,
        "id": spec_id,
        "kind": "novel",
        "name": name,
        "baseUrl": clean_base,
        "search": (base_spec or {}).get("search")
        or {
            "method": "GET",
            "charset": "utf-8",
            "urlTemplate": f"{clean_base}/search?q={{keyword}}",
            "listSelector": ".book-card",
            "title": {"selector": "a", "extract": "text", "scope": "item"},
            "bookUrl": {"selector": "a", "extract": "attr", "attr": "href", "scope": "item"},
        },
        "detail": (base_spec or {}).get("detail")
        or {"title": {"selector": "h1", "extract": "text", "scope": "document"}},
        "toc": (base_spec or {}).get("toc")
        or {
            "listSelector": "ul > li > a",
            "title": {"extract": "text", "scope": "self"},
            "chapterUrl": {"extract": "attr", "attr": "href", "scope": "self"},
        },
        "content": (base_spec or {}).get("content")
        or {"body": {"selector": "#chapter-content", "extract": "text", "scope": "document"}},
    }

    rationales: list[str] = []
    uncertainties: list[str] = []
    for stage_name in ("search", "detail", "toc", "content"):
        sample = samples.get(stage_name)  # type: ignore[arg-type]
        if sample is None:
            uncertainties.append(f"缺少 {stage_name} 样本，沿用当前草稿或默认规则。")
            continue
        suggestion = suggest_rules(stage_name, sample, base_url=clean_base)  # type: ignore[arg-type]
        candidate[stage_name] = suggestion.stage_rule
        rationales.append(suggestion.rationale)
        uncertainties.extend(suggestion.uncertainties)

    validation = validate_source(candidate)
    stage_previews: dict[str, Any] = {}
    diagnostics: list[Diagnostic] = list(validation.diagnostics)
    if validation.valid and validation.spec is not None:
        for stage_name, sample in samples.items():
            res = test_stage(validation.spec, stage_name, sample)
            stage_previews[stage_name] = {
                "ok": res.ok,
                "matchCount": res.matchCount,
                "missingFields": res.missingFields,
                "extracted": res.extracted,
            }

    diff = compute_spec_diff(base_spec, candidate)
    return {
        "candidateSpec": candidate,
        "schemaValid": validation.valid,
        "diagnostics": [d.model_dump() for d in diagnostics],
        "diff": diff,
        "rationale": " ".join(rationales) if rationales else "基于当前样本生成的启发式候选。",
        "uncertainties": uncertainties,
        "stagePreviews": stage_previews,
    }
