"""Safe HTML DOM tree builder and stage field-hit debugger for BookSource Studio."""

from __future__ import annotations

import re
import time
from typing import Any, Literal

import soupsieve
from bs4 import BeautifulSoup, Tag
from lxml import etree
from pydantic import BaseModel, ConfigDict, Field

from .css_subset import (
    MAX_DOM_NODES,
    SelectorValidationError,
    check_dom_budget,
    extract_field,
    origin_of,
    validate_css_selector,
)
from .rule_engines import (
    RuleType,
    compute_lxml_xpath_preview,
    evaluate_jsonpath,
    select_list_items,
    select_xpath_nodes,
    validate_jsonpath_expression,
)
from .runner import (
    ContentPaginationReport,
    PageSample,
    StageName,
    TocPaginationReport,
    _extract_spec_field,
    _prepare_stage_document,
    _StageDocument,
    test_stage,
)
from .source_spec import Diagnostic, FieldRule, SourceSpec

_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_SAFE_DISPLAY_ATTRS = ("href", "src", "title", "alt", "aria-label", "id", "class")


class DomTreeNode(BaseModel):
    """Sanitized DOM tree node rendered strictly as text in the workbench."""

    model_config = ConfigDict(extra="forbid")

    nodeId: str
    tag: str
    idAttr: str | None = None
    classes: list[str] = Field(default_factory=list)
    attrs: dict[str, str] = Field(default_factory=dict)
    cssPath: str
    textPreview: str = ""
    childCount: int = 0
    truncatedChildren: bool = False
    children: list[DomTreeNode] = Field(default_factory=list)


class DomTreeResult(BaseModel):
    """Bounded HTML structure tree for a snapshot."""

    model_config = ConfigDict(extra="forbid")

    totalElements: int
    truncated: bool
    root: DomTreeNode | None = None


class FieldHitPreview(BaseModel):
    """Detailed field-level selector hit preview and failure reason."""

    model_config = ConfigDict(extra="forbid")

    fieldPath: str
    ruleType: RuleType | None = None
    selector: str | None = None
    extract: Literal["list", "text", "attr"]
    attr: str | None = None
    scope: Literal["document", "item", "self"]
    regex: dict[str, Any] | None = None
    required: bool
    matchedCount: int
    status: Literal["matched", "ambiguous", "missing", "error", "omitted"]
    sampleValues: list[str] = Field(default_factory=list)
    matchedPaths: list[str] = Field(default_factory=list)
    failureReason: str | None = None


class StageDebugPreview(BaseModel):
    """Single-stage diagnostic report with field hit locations and failure summaries."""

    model_config = ConfigDict(extra="forbid")

    stage: StageName
    ok: bool
    matchCount: int
    missingFields: list[str] = Field(default_factory=list)
    extracted: dict[str, Any] | list[dict[str, Any]] | None = None
    fieldHits: list[FieldHitPreview] = Field(default_factory=list)
    diagnostics: list[Diagnostic] = Field(default_factory=list)
    failureSummary: list[str] = Field(default_factory=list)
    sampleSummary: dict[str, Any]
    pagination: ContentPaginationReport | None = None
    tocPagination: TocPaginationReport | None = None
    durationMs: int = 0


def _segment_for_tag(tag: Tag) -> str:
    tag_name = str(tag.name or "div").lower()
    raw_id = tag.get("id")
    if isinstance(raw_id, str):
        clean_id = raw_id.strip()
        if clean_id and _SAFE_IDENT_RE.match(clean_id):
            return f"{tag_name}#{clean_id}"
    raw_classes = tag.get("class")
    if isinstance(raw_classes, list):
        valid_classes = [c.strip() for c in raw_classes if isinstance(c, str) and _SAFE_IDENT_RE.match(c.strip())]
        if valid_classes:
            return f"{tag_name}.{'.'.join(valid_classes[:2])}"
    return tag_name


def compute_element_css_path(tag: Tag) -> str:
    """Build a concise v1-subset CSS path from body/html down to tag."""
    segments: list[str] = []
    cur: Tag | None = tag
    while cur is not None and isinstance(cur, Tag) and cur.name != "[document]":
        segments.append(_segment_for_tag(cur))
        if cur.name == "body":
            break
        parent = cur.parent
        cur = parent if isinstance(parent, Tag) else None
    segments.reverse()
    if len(segments) > 8:
        segments = segments[-8:]
    joined = " > ".join(segments) if segments else str(tag.name or "div").lower()
    if len(joined) > 155:
        while len(segments) > 1 and len(" > ".join(segments)) > 155:
            segments.pop(0)
        joined = " > ".join(segments)
    return joined


def _safe_attrs(tag: Tag) -> tuple[str | None, list[str], dict[str, str]]:
    id_attr: str | None = None
    classes: list[str] = []
    attrs: dict[str, str] = {}
    for key, val in tag.attrs.items():
        if not isinstance(key, str):
            continue
        k_lower = key.lower()
        if k_lower.startswith("on"):
            continue
        if isinstance(val, list):
            val_str = " ".join(str(x) for x in val).strip()
        else:
            val_str = str(val).strip()
        if k_lower == "id" and val_str:
            id_attr = val_str[:80]
        elif k_lower == "class":
            classes = [c for c in val_str.split() if c][:8]
        elif k_lower in _SAFE_DISPLAY_ATTRS or k_lower.startswith("data-"):
            if val_str:
                attrs[k_lower] = val_str[:120]
    return id_attr, classes, attrs


def _direct_text_preview(tag: Tag) -> str:
    if tag.name in ("script", "style"):
        return ""
    # Prefer direct text nodes first; fallback to compact descendant text for leaf/heading tags
    direct = " ".join(
        str(child).strip()
        for child in tag.children
        if not isinstance(child, Tag) and str(child).strip()
    )
    text = " ".join(direct.split())
    if not text and not any(isinstance(c, Tag) for c in tag.children):
        text = " ".join(tag.get_text(" ", strip=True).split())
    if len(text) > 80:
        return text[:77] + "..."
    return text


def build_dom_tree(
    html: str,
    *,
    max_depth: int = 8,
    max_nodes: int = 400,
    max_children_per_node: int = 40,
) -> DomTreeResult:
    """Parse HTML safely within budget and return a bounded structural DOM tree."""
    soup = BeautifulSoup(html, "lxml")
    check_dom_budget(soup, max_nodes=MAX_DOM_NODES)

    total_elements = sum(1 for _ in soup.find_all(True))
    root_tag = soup.body or soup.html or soup.find(True)
    if root_tag is None or not isinstance(root_tag, Tag):
        return DomTreeResult(totalElements=total_elements, truncated=False, root=None)

    visited = 0
    truncated = False

    def _visit(tag: Tag, depth: int, node_idx: str) -> DomTreeNode:
        nonlocal visited, truncated
        visited += 1
        id_attr, classes, attrs = _safe_attrs(tag)
        tag_children = [c for c in tag.children if isinstance(c, Tag)]
        child_count = len(tag_children)
        built_children: list[DomTreeNode] = []
        node_truncated = False

        if depth < max_depth:
            for idx, child in enumerate(tag_children):
                if idx >= max_children_per_node or visited >= max_nodes:
                    node_truncated = True
                    truncated = True
                    break
                built_children.append(_visit(child, depth + 1, f"{node_idx}.{idx}"))
        elif child_count > 0:
            node_truncated = True
            truncated = True

        return DomTreeNode(
            nodeId=node_idx,
            tag=str(tag.name or "div").lower(),
            idAttr=id_attr,
            classes=classes,
            attrs=attrs,
            cssPath=compute_element_css_path(tag),
            textPreview=_direct_text_preview(tag),
            childCount=child_count,
            truncatedChildren=node_truncated,
            children=built_children,
        )

    root_node = _visit(root_tag, 0, "0")
    return DomTreeResult(totalElements=total_elements, truncated=truncated, root=root_node)


def _trunc_val(value: str, limit: int = 200) -> str:
    clean = " ".join(value.split())
    return clean[: limit - 3] + "..." if len(clean) > limit else clean


def _failure_reason_for_field(field_path: str, diagnostics: list[Diagnostic]) -> str | None:
    errs = [
        d
        for d in diagnostics
        if d.severity == "error"
        and (d.fieldPath == field_path or d.fieldPath.startswith(f"{field_path}."))
    ]
    if errs:
        return "; ".join(f"{e.code}: {e.message}" for e in errs)
    return None


def _rule_regex_summary(rule: FieldRule) -> dict[str, Any] | None:
    if rule.regex is None:
        return None
    return rule.regex.model_dump(mode="json", exclude_none=True)


def _preview_matched_paths(root_node: Any, rule: FieldRule) -> tuple[list[str], str | None]:
    rtype = rule.effective_rule_type()
    if rule.scope == "self":
        if rtype == "css_v1" and isinstance(root_node, Tag):
            return [compute_element_css_path(root_node)], None
        if rtype == "xpath" and isinstance(root_node, etree._Element):
            return [compute_lxml_xpath_preview(root_node)], None
        return ["$"], None

    assert rule.selector is not None
    if rtype == "css_v1":
        try:
            validate_css_selector(rule.selector)
            matches = list(soupsieve.select(rule.selector, root_node))
            return [compute_element_css_path(m) for m in matches[:5]], None
        except SelectorValidationError as exc:
            return [], f"{exc.code}: {exc.message}"
    if rtype == "xpath":
        try:
            matches, err_code, err_msg = select_xpath_nodes(
                root_node,
                rule.selector,
                scope=rule.scope,
                require_elements=(rule.extract == "attr"),
            )
        except SelectorValidationError as exc:
            return [], f"{exc.code}: {exc.message}"
        if err_code is not None:
            return [], f"{err_code}: {err_msg}"
        return [
            compute_lxml_xpath_preview(m) if isinstance(m, etree._Element) else f"({type(m).__name__})"
            for m in matches[:5]
        ], None

    try:
        parsed = validate_jsonpath_expression(rule.selector)
        matches_jp, err_code, err_msg = evaluate_jsonpath(root_node, parsed)
    except SelectorValidationError as exc:
        return [], f"{exc.code}: {exc.message}"
    if err_code is not None:
        return [], f"{err_code}: {err_msg}"
    return [p for _, p in matches_jp[:5]], None


def _inspect_document_field(
    doc: _StageDocument,
    *,
    field_path: str,
    rule: FieldRule | None,
    required: bool,
    is_url: bool,
    preserve_newlines: bool,
    base_page_url: str,
    allowed_origin: str,
    diagnostics: list[Diagnostic],
    extra_allowed_origins: tuple[str, ...] = (),
) -> FieldHitPreview:
    if rule is None:
        return FieldHitPreview(
            fieldPath=field_path,
            ruleType=None,
            selector=None,
            extract="text",
            attr=None,
            scope="document",
            regex=None,
            required=required,
            matchedCount=0,
            status="omitted",
            sampleValues=[],
            matchedPaths=[],
            failureReason=None,
        )

    rtype = rule.effective_rule_type()
    regex_meta = _rule_regex_summary(rule)
    root_node = doc.root_for(rtype)
    matched_paths, path_err = _preview_matched_paths(root_node, rule)
    if path_err is not None:
        return FieldHitPreview(
            fieldPath=field_path,
            ruleType=rtype,
            selector=rule.selector,
            extract=rule.extract,
            attr=rule.attr,
            scope=rule.scope,
            regex=regex_meta,
            required=required,
            matchedCount=0,
            status="error",
            sampleValues=[],
            matchedPaths=[],
            failureReason=path_err,
        )

    res = _extract_spec_field(
        root_node,
        rule,
        base_page_url=base_page_url,
        allowed_origin=allowed_origin,
        is_url=is_url,
        preserve_newlines=preserve_newlines,
        required=required,
        extra_allowed_origins=extra_allowed_origins,
    )
    sample_vals = [_trunc_val(res.value)] if res.value else []
    diag_err = _failure_reason_for_field(field_path, diagnostics)

    if res.error_code or diag_err:
        status: Literal["matched", "ambiguous", "missing", "error", "omitted"] = "error"
        reason = diag_err or f"{res.error_code}: {res.error_message}"
    elif res.value is None:
        status = "missing"
        reason = f"规则 '{rule.selector}' 匹配 {res.match_count} 项，但提取为空。"
    elif res.match_count > 1:
        status = "ambiguous"
        reason = res.warning_message
    else:
        status = "matched"
        reason = None

    return FieldHitPreview(
        fieldPath=field_path,
        ruleType=rtype,
        selector=rule.selector,
        extract=rule.extract,
        attr=rule.attr,
        scope=rule.scope,
        regex=regex_meta,
        required=required,
        matchedCount=res.match_count,
        status=status,
        sampleValues=sample_vals,
        matchedPaths=matched_paths,
        failureReason=reason,
    )


def _inspect_list_stage(
    doc: _StageDocument,
    *,
    stage: Literal["search", "toc"],
    list_rule_type: RuleType,
    list_selector: str,
    field_specs: list[tuple[str, FieldRule | None, bool, bool]],
    base_page_url: str,
    allowed_origin: str,
    diagnostics: list[Diagnostic],
) -> list[FieldHitPreview]:
    hits: list[FieldHitPreview] = []
    list_fp = f"{stage}.listSelector"
    list_err = _failure_reason_for_field(list_fp, diagnostics)
    try:
        items, raw_paths, sel_err_code, sel_err_msg = select_list_items(
            doc.root_for(list_rule_type),
            list_rule_type=list_rule_type,
            list_selector=list_selector,
        )
    except SelectorValidationError as exc:
        items = []
        raw_paths = []
        sel_err_code = exc.code
        sel_err_msg = exc.message

    if sel_err_code is not None:
        hits.append(
            FieldHitPreview(
                fieldPath=list_fp,
                ruleType=list_rule_type,
                selector=list_selector,
                extract="list",
                attr=None,
                scope="document",
                regex=None,
                required=True,
                matchedCount=0,
                status="error",
                sampleValues=[],
                matchedPaths=[],
                failureReason=list_err or f"{sel_err_code}: {sel_err_msg}",
            )
        )
    else:
        if list_rule_type == "css_v1":
            list_paths = [compute_element_css_path(it) for it in items[:5] if isinstance(it, Tag)]
        else:
            list_paths = raw_paths[:5]
        hits.append(
            FieldHitPreview(
                fieldPath=list_fp,
                ruleType=list_rule_type,
                selector=list_selector,
                extract="list",
                attr=None,
                scope="document",
                regex=None,
                required=True,
                matchedCount=len(items),
                status="error" if list_err else ("matched" if items else "missing"),
                sampleValues=[f"{len(items)} items"] if items else [],
                matchedPaths=list_paths,
                failureReason=list_err or (None if items else f"列表规则 '{list_selector}' 命中 0 项。"),
            )
        )

    for field_name, rule, is_url, required in field_specs:
        fp = f"{stage}.{field_name}"
        if rule is None:
            hits.append(
                FieldHitPreview(
                    fieldPath=fp,
                    ruleType=None,
                    selector=None,
                    extract="text",
                    attr=None,
                    scope="item",
                    regex=None,
                    required=required,
                    matchedCount=0,
                    status="omitted",
                    sampleValues=[],
                    matchedPaths=[],
                    failureReason=None,
                )
            )
            continue

        rtype = rule.effective_rule_type()
        regex_meta = _rule_regex_summary(rule)
        sample_values: list[str] = []
        matched_paths: list[str] = []
        total_matches = 0
        first_err: str | None = _failure_reason_for_field(fp, diagnostics)
        ambiguous_msg: str | None = None

        for idx, item in enumerate(items[:5]):
            res = _extract_spec_field(
                item,
                rule,
                base_page_url=base_page_url,
                allowed_origin=allowed_origin,
                is_url=is_url,
                required=required,
            )
            total_matches += res.match_count
            if res.match_count > 0 and len(matched_paths) < 5:
                if rtype == "css_v1" and isinstance(item, Tag):
                    p_list, _ = _preview_matched_paths(item, rule)
                    if p_list:
                        matched_paths.append(p_list[0])
                elif rtype == "xpath" and isinstance(item, etree._Element):
                    p_list, _ = _preview_matched_paths(item, rule)
                    if p_list:
                        matched_paths.append(p_list[0])
                elif rtype == "jsonpath":
                    item_prefix = raw_paths[idx] if idx < len(raw_paths) and raw_paths[idx] else f"$[{idx}]"
                    if rule.scope == "self":
                        matched_paths.append(item_prefix)
                    elif rule.selector:
                        sub_p = rule.selector[1:] if rule.selector.startswith("$") else f".{rule.selector}"
                        matched_paths.append(f"{item_prefix}{sub_p}")

            if res.warning_message and ambiguous_msg is None:
                ambiguous_msg = res.warning_message
            if res.error_code and first_err is None:
                first_err = f"{res.error_code}: {res.error_message}"
            if res.value and len(sample_values) < 5:
                sample_values.append(_trunc_val(res.value))
            if res.error_code in ("RULE_BUDGET_EXCEEDED", "XPATH_EVAL_ERROR"):
                break

        if first_err:
            status: Literal["matched", "ambiguous", "missing", "error", "omitted"] = "error"
            reason: str | None = first_err
        elif not items:
            status = "missing"
            reason = f"列表规则 '{list_selector}' 未命中任何项。"
        elif not sample_values:
            status = "missing"
            reason = f"字段 '{fp}' 在前 {min(len(items), 5)} 个列表项中提取为空。"
        elif ambiguous_msg is not None:
            status = "ambiguous"
            reason = ambiguous_msg
        else:
            status = "matched"
            reason = None

        hits.append(
            FieldHitPreview(
                fieldPath=fp,
                ruleType=rtype,
                selector=rule.selector,
                extract=rule.extract,
                attr=rule.attr,
                scope=rule.scope,
                regex=regex_meta,
                required=required,
                matchedCount=total_matches,
                status=status,
                sampleValues=sample_values,
                matchedPaths=matched_paths,
                failureReason=reason,
            )
        )

    return hits


def preview_stage_with_hits(
    spec: SourceSpec,
    stage: StageName,
    sample: PageSample,
    *,
    continuation_samples: list[PageSample] | None = None,
    stop_urls: set[str] | None = None,
) -> StageDebugPreview:
    """Run stage extraction plus detailed field-hit DOM/JSON paths and failure reasons."""
    started = time.monotonic()
    res = test_stage(
        spec,
        stage,
        sample,
        continuation_samples=continuation_samples,
        stop_urls=stop_urls,
    )
    allowed_origin = origin_of(spec.baseUrl) or ""
    doc = _prepare_stage_document(spec, stage, sample, [])

    field_hits: list[FieldHitPreview] = []
    if doc is not None:
        if stage == "search":
            field_hits = _inspect_list_stage(
                doc,
                stage="search",
                list_rule_type=spec.search.effective_list_rule_type(),
                list_selector=spec.search.listSelector,
                field_specs=[
                    ("title", spec.search.title, False, True),
                    ("bookUrl", spec.search.bookUrl, True, True),
                    ("author", spec.search.author, False, False),
                ],
                base_page_url=sample.pageUrl,
                allowed_origin=allowed_origin,
                diagnostics=res.diagnostics,
            )
        elif stage == "detail":
            for field_name, is_url, required in (
                ("title", False, True),
                ("author", False, False),
                ("description", False, False),
                ("coverUrl", True, False),
                ("tocUrl", True, False),
            ):
                field_hits.append(
                    _inspect_document_field(
                        doc,
                        field_path=f"detail.{field_name}",
                        rule=getattr(spec.detail, field_name),
                        required=required,
                        is_url=is_url,
                        preserve_newlines=False,
                        base_page_url=sample.pageUrl,
                        allowed_origin=allowed_origin,
                        diagnostics=res.diagnostics,
                        extra_allowed_origins=(
                            tuple(spec.allowedCoverOrigins or ()) if field_name == "coverUrl" else ()
                        ),
                    )
                )
        elif stage == "toc":
            field_hits = _inspect_list_stage(
                doc,
                stage="toc",
                list_rule_type=spec.toc.effective_list_rule_type(),
                list_selector=spec.toc.listSelector,
                field_specs=[
                    ("title", spec.toc.title, False, True),
                    ("chapterUrl", spec.toc.chapterUrl, True, True),
                ],
                base_page_url=sample.pageUrl,
                allowed_origin=allowed_origin,
                diagnostics=res.diagnostics,
            )
        else:
            for field_name, required, preserve_newlines in (
                ("body", True, True),
                ("title", False, False),
            ):
                field_hits.append(
                    _inspect_document_field(
                        doc,
                        field_path=f"content.{field_name}",
                        rule=getattr(spec.content, field_name),
                        required=required,
                        is_url=False,
                        preserve_newlines=preserve_newlines,
                        base_page_url=sample.pageUrl,
                        allowed_origin=allowed_origin,
                        diagnostics=res.diagnostics,
                    )
                )
            field_hits.append(
                _inspect_document_field(
                    doc,
                    field_path="content.pagination.nextPageUrl",
                    rule=spec.content.pagination.nextPageUrl if spec.content.pagination is not None else None,
                    required=False,
                    is_url=True,
                    preserve_newlines=False,
                    base_page_url=sample.pageUrl,
                    allowed_origin=allowed_origin,
                    diagnostics=res.diagnostics,
                )
            )

    failure_summary = [
        f"[{d.category}/{d.code}] {d.fieldPath}: {d.message}"
        for d in res.diagnostics
        if d.severity == "error"
    ]
    elapsed_ms = max(res.durationMs, int((time.monotonic() - started) * 1000))
    return StageDebugPreview(
        stage=stage,
        ok=res.ok,
        matchCount=res.matchCount,
        missingFields=res.missingFields,
        extracted=res.extracted,
        fieldHits=field_hits,
        diagnostics=res.diagnostics,
        failureSummary=failure_summary,
        sampleSummary=res.sampleSummary,
        pagination=res.pagination,
        tocPagination=res.tocPagination,
        durationMs=elapsed_ms,
    )
