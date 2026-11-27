"""VS Code Code Novel Reader (xiaoyangxea/code-novel-reader) independent adapter."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from typing import Any
from urllib.parse import urlparse

from core.css_subset import SelectorValidationError, _split_top_level_commas, validate_css_selector
from core.source_spec import Diagnostic, FieldRule, SourceSpec

from .base import AdapterCapabilities, AdapterCheckResult, AdapterExportError, ExportArtifact

CODE_NOVEL_UPSTREAM_REF = (
    "xiaoyangxea/code-novel-reader@7d8215c7fdc539a0939420eff8dabf6aca9769b5 (v0.7.4)"
)
CODE_NOVEL_SUPPORTED_TARGETS = ["0.7.4"]

_DOMAIN_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$", re.IGNORECASE)
_FORBIDDEN_KEY_RE = re.compile(
    r'"(?:script|javascript|eval|headers?|cookies?|authorization|password|command)"\s*:',
    re.IGNORECASE,
)


def _is_valid_domain(hostname: str | None) -> bool:
    if not hostname:
        return False
    clean = hostname.strip().lower()
    try:
        ipaddress.ip_address(clean)
        return False
    except ValueError:
        pass
    return bool(_DOMAIN_RE.match(clean))


def _resolve_search_selector(list_selector: str, rule: FieldRule) -> str:
    if rule.scope == "self":
        return list_selector
    assert rule.selector is not None
    return rule.selector


_ANCHOR_TAG_SEGMENT_RE = re.compile(r"^a(?:$|[.#\[])", re.IGNORECASE)


def _selector_targets_anchor(selector: str) -> bool:
    """Return True only if every comma branch explicitly selects an <a> element."""
    branches = _split_top_level_commas(selector.strip())
    if not branches:
        return False
    for branch in branches:
        if not branch:
            return False
        normalized = re.sub(r"\s*>\s*", ">", branch.strip())
        segments = [seg for seg in re.split(r"[>\s]+", normalized) if seg]
        if not segments:
            return False
        if not _ANCHOR_TAG_SEGMENT_RE.match(segments[-1]):
            return False
    return True


def _resolve_toc_chapter_selector(spec: SourceSpec) -> tuple[str | None, list[Diagnostic]]:
    title_rule = spec.toc.title
    url_rule = spec.toc.chapterUrl

    # Pinned Code Novel Reader (v0.7.4 src/adapters.ts) runs:
    #   selected = $(source.catalog.chapterSelector)
    #   anchors = selected.filter('a[href]').add(selected.find('a[href]'))
    # When a TOC item contains multiple links, scope='item' (first match per item in Studio)
    # or a container listSelector with scope='self' expands *all* nested anchors and cannot preserve parity.
    if title_rule.scope != "self" or url_rule.scope != "self":
        if title_rule.scope == "item" and url_rule.scope == "item" and title_rule.selector != url_rule.selector:
            return None, [
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="ADAPTER_SPLIT_TOC_SELECTOR_UNSUPPORTED",
                    message=(
                        "Code Novel Reader does not support separate toc.title and toc.chapterUrl selectors; "
                        "both must use scope='self' directly targeting each chapter <a> node."
                    ),
                    fieldPath="toc.chapterUrl",
                )
            ]
        diags: list[Diagnostic] = []
        for fp, rule in (("toc.title.scope", title_rule), ("toc.chapterUrl.scope", url_rule)):
            if rule.scope != "self":
                diags.append(
                    Diagnostic(
                        severity="error",
                        category="adapter",
                        code="ADAPTER_ITEM_SCOPE_TOC_UNSUPPORTED",
                        message=(
                            f"Code Novel Reader expands all matching anchors via a single catalog.chapterSelector "
                            f"and cannot preserve Studio's per-item first-match semantics ({fp}='{rule.scope}') when "
                            "a TOC item contains multiple links. Target the chapter <a> directly via toc.listSelector "
                            "and set scope='self'."
                        ),
                        fieldPath=fp,
                    )
                )
        return None, diags

    try:
        validate_css_selector(spec.toc.listSelector)
    except SelectorValidationError as exc:
        return None, [
            Diagnostic(
                severity="error",
                category="selector",
                code=exc.code,
                message=exc.message,
                fieldPath="toc.listSelector",
            )
        ]

    if not _selector_targets_anchor(spec.toc.listSelector):
        return None, [
            Diagnostic(
                severity="error",
                category="adapter",
                code="ADAPTER_TOC_ANCHOR_SELECTOR_REQUIRED",
                message=(
                    "Code Novel Reader expands descendant a[href] inside non-anchor elements; "
                    "toc.listSelector must directly target chapter <a> elements (e.g. '#chapter-list > li > a') "
                    "to guarantee identical chapter names, count, order, and URLs."
                ),
                fieldPath="toc.listSelector",
            )
        ]

    return spec.toc.listSelector, []


class CodeNovelReaderAdapter:
    """Adapter targeting VS Code Code Novel Reader NovelSource v1 JSON format."""

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            id="code-novel-reader",
            displayName="VS Code Code Novel Reader",
            adapterVersion="0.1.0",
            targetVersions=list(CODE_NOVEL_SUPPORTED_TARGETS),
            upstreamRef=CODE_NOVEL_UPSTREAM_REF,
            contentKinds=["novel"],
            selectors=["css_v1"],
            httpMethods=["GET"],
            charsets=["utf-8"],
            stages=["search", "catalog", "chapter"],
        )

    def check(self, spec: SourceSpec, target_version: str = "0.7.4") -> AdapterCheckResult:
        diagnostics: list[Diagnostic] = []

        if target_version not in CODE_NOVEL_SUPPORTED_TARGETS:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="UNSUPPORTED_TARGET_VERSION",
                    message=f"Target version '{target_version}' is not in {CODE_NOVEL_SUPPORTED_TARGETS}.",
                    fieldPath="targetVersion",
                )
            )

        if spec.kind != "novel":
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="UNSUPPORTED_CONTENT_KIND",
                    message=f"CodeNovelReaderAdapter only supports kind='novel', got '{spec.kind}'.",
                    fieldPath="kind",
                )
            )

        if spec.search.method != "GET":
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="UNSUPPORTED_HTTP_METHOD",
                    message="CodeNovelReaderAdapter v1 only exports GET search requests.",
                    fieldPath="search.method",
                )
            )

        if spec.search.charset != "utf-8":
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="UNSUPPORTED_CHARSET",
                    message="CodeNovelReaderAdapter v1 only supports utf-8 charset.",
                    fieldPath="search.charset",
                )
            )

        hostname = urlparse(spec.baseUrl).hostname
        if not _is_valid_domain(hostname):
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="ADAPTER_UNSUPPORTED_DOMAIN",
                    message=(
                        f"Code Novel Reader domains[] requires a valid public DNS hostname (got '{hostname}')."
                    ),
                    fieldPath="baseUrl",
                )
            )

        # Structural check 1: detail and TOC must share the same page (no detail.tocUrl).
        if spec.detail.tocUrl is not None:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="ADAPTER_SEPARATE_TOC_UNSUPPORTED",
                    message=(
                        "Code Novel Reader has no separate detail->toc hop; detail.tocUrl is unsupported "
                        "and detail + catalog must live on the same page."
                    ),
                    fieldPath="detail.tocUrl",
                )
            )

        # Structural check 2: content.title is mandatory for chapter.titleSelector.
        if spec.content.title is None:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="ADAPTER_REQUIRED_FIELD_MISSING",
                    message=(
                        "Code Novel Reader requires chapter.titleSelector to be non-empty; "
                        "content.title must be specified."
                    ),
                    fieldPath="content.title",
                )
            )

        # Structural check 3: no custom attribute extraction; URL rules must extract 'href', text rules must extract 'text'.
        text_rules: list[tuple[str, FieldRule | None]] = [
            ("search.title", spec.search.title),
            ("search.author", spec.search.author),
            ("detail.title", spec.detail.title),
            ("detail.author", spec.detail.author),
            ("toc.title", spec.toc.title),
            ("content.body", spec.content.body),
            ("content.title", spec.content.title),
        ]
        for fp, rule in text_rules:
            if rule is None:
                continue
            if rule.extract != "text":
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="adapter",
                        code="ADAPTER_CUSTOM_ATTR_UNSUPPORTED",
                        message=(
                            f"Code Novel Reader only extracts text for '{fp}', not attribute '{rule.attr}'."
                        ),
                        fieldPath=f"{fp}.attr" if rule.attr else f"{fp}.extract",
                    )
                )

        for fp, url_rule in (
            ("search.bookUrl", spec.search.bookUrl),
            ("toc.chapterUrl", spec.toc.chapterUrl),
        ):
            if url_rule.extract != "attr" or url_rule.attr != "href":
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="adapter",
                        code="ADAPTER_CUSTOM_ATTR_UNSUPPORTED",
                        message=(
                            f"Code Novel Reader only reads 'href' links for '{fp}', "
                            f"not '{url_rule.attr or url_rule.extract}'."
                        ),
                        fieldPath=f"{fp}.attr" if url_rule.extract == "attr" else f"{fp}.extract",
                    )
                )

        # Structural check 4: TOC title and chapterUrl must map deterministically to anchor nodes.
        chapter_selector, toc_diags = _resolve_toc_chapter_selector(spec)
        if toc_diags:
            diagnostics.extend(toc_diags)

        # Validate CSS selectors across all mapped fields.
        selectors_to_check: list[tuple[str, str | None]] = [
            ("search.listSelector", spec.search.listSelector),
            ("search.title", _resolve_search_selector(spec.search.listSelector, spec.search.title)),
            ("search.bookUrl", _resolve_search_selector(spec.search.listSelector, spec.search.bookUrl)),
            (
                "search.author",
                _resolve_search_selector(spec.search.listSelector, spec.search.author)
                if spec.search.author is not None
                else None,
            ),
            ("detail.title", spec.detail.title.selector),
            ("detail.author", spec.detail.author.selector if spec.detail.author is not None else None),
            ("toc.listSelector", chapter_selector),
            ("content.body", spec.content.body.selector),
            ("content.title", spec.content.title.selector if spec.content.title is not None else None),
        ]
        for fp, sel in selectors_to_check:
            if not sel:
                continue
            try:
                validate_css_selector(sel)
            except SelectorValidationError as exc:
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="selector",
                        code=exc.code,
                        message=exc.message,
                        fieldPath=fp,
                    )
                )

        # Non-blocking warnings for optional metadata omitted or dropped by target format.
        if spec.detail.description is not None:
            diagnostics.append(
                Diagnostic(
                    severity="warning",
                    category="adapter",
                    code="OPTIONAL_FIELD_DROPPED_BY_TARGET",
                    message="Code Novel Reader has no description field; detail.description will be omitted on export.",
                    fieldPath="detail.description",
                )
            )
        if spec.detail.coverUrl is not None:
            diagnostics.append(
                Diagnostic(
                    severity="warning",
                    category="adapter",
                    code="OPTIONAL_FIELD_DROPPED_BY_TARGET",
                    message="Code Novel Reader has no coverUrl field; detail.coverUrl will be omitted on export.",
                    fieldPath="detail.coverUrl",
                )
            )
        for opt_fp, opt_rule in (
            ("search.author", spec.search.author),
            ("detail.author", spec.detail.author),
        ):
            if opt_rule is None:
                diagnostics.append(
                    Diagnostic(
                        severity="warning",
                        category="adapter",
                        code="OPTIONAL_DISPLAY_FIELD_OMITTED",
                        message=f"Optional display rule '{opt_fp}' is omitted in SourceSpec.",
                        fieldPath=opt_fp,
                    )
                )

        has_errors = any(d.severity == "error" for d in diagnostics)
        return AdapterCheckResult(
            ok=not has_errors,
            adapterId="code-novel-reader",
            targetVersion=target_version,
            diagnostics=diagnostics,
        )

    def export(self, spec: SourceSpec, target_version: str = "0.7.4") -> ExportArtifact:
        check_res = self.check(spec, target_version)
        if not check_res.ok:
            raise AdapterExportError(check_res)

        hostname = (urlparse(spec.baseUrl).hostname or "").strip().lower()
        domains = [hostname]
        derived_id = f"custom-{hashlib.sha1(f'{spec.name}:{hostname}'.encode('utf-8')).hexdigest()[:16]}"

        chapter_selector, _ = _resolve_toc_chapter_selector(spec)
        assert chapter_selector is not None
        assert spec.content.title is not None and spec.content.title.selector is not None
        assert spec.content.body.selector is not None
        assert spec.detail.title.selector is not None

        search_obj: dict[str, Any] = {
            "url": spec.search.urlTemplate,
            "method": "GET",
            "charset": "utf-8",
            "resultSelector": spec.search.listSelector,
            "titleSelector": _resolve_search_selector(spec.search.listSelector, spec.search.title),
            "urlSelector": _resolve_search_selector(spec.search.listSelector, spec.search.bookUrl),
        }
        if spec.search.author is not None:
            search_obj["authorSelector"] = _resolve_search_selector(spec.search.listSelector, spec.search.author)

        catalog_obj: dict[str, Any] = {
            "titleSelector": spec.detail.title.selector,
            "chapterSelector": chapter_selector,
        }
        if spec.detail.author is not None and spec.detail.author.selector:
            catalog_obj["authorSelector"] = spec.detail.author.selector

        chapter_obj: dict[str, Any] = {
            "titleSelector": spec.content.title.selector,
            "contentSelector": spec.content.body.selector,
        }

        novel_source_obj = {
            "version": 1,
            "id": derived_id,
            "name": spec.name,
            "domains": domains,
            "enabled": True,
            "search": search_obj,
            "catalog": catalog_obj,
            "chapter": chapter_obj,
            "addedAt": 0,
        }

        payload = json.dumps(novel_source_obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        if _FORBIDDEN_KEY_RE.search(payload):
            raise AdapterExportError(
                AdapterCheckResult(
                    ok=False,
                    adapterId="code-novel-reader",
                    targetVersion=target_version,
                    diagnostics=[
                        Diagnostic(
                            severity="error",
                            category="adapter",
                            code="ADAPTER_FORBIDDEN_KEY",
                            message="Exported payload contains a forbidden key.",
                            fieldPath="$",
                        )
                    ],
                )
            )

        sha256 = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        warnings = [d for d in check_res.diagnostics if d.severity == "warning"]

        return ExportArtifact(
            adapterId="code-novel-reader",
            adapterVersion="0.1.0",
            targetVersion=target_version,
            filename=f"code-novel-reader-{spec.id}.json",
            mimeType="application/json",
            content=payload,
            sha256=sha256,
            warnings=warnings,
        )
