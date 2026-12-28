"""VS Code Code Novel Reader (xiaoyangxea/code-novel-reader) independent adapter."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from typing import Any
from urllib.parse import urlparse

from core.css_subset import SelectorValidationError, _split_top_level_commas, origin_of, validate_css_selector
from core.runner import PageSample, normalize_observed_redirects
from core.source_spec import Diagnostic, FieldRule, SourceSpec

from .base import AdapterCapabilities, AdapterCheckResult, AdapterExportError, ExportArtifact

CODE_NOVEL_UPSTREAM_REF = (
    "xiaoyangxea/code-novel-reader@7d8215c7fdc539a0939420eff8dabf6aca9769b5 (v0.7.4)"
)
CODE_NOVEL_SUPPORTED_TARGETS = ["0.7.4"]

_DOMAIN_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$", re.IGNORECASE)
_FORBIDDEN_KEY_RE = re.compile(
    r'"(?:script|javascript|eval|headers?|cookies?|authorization|password|token|secret|command)"\s*:',
    re.IGNORECASE,
)
_FORBIDDEN_FORM_FIELD_RE = re.compile(
    r"^(?:script|javascript|eval|headers?|cookies?|authorization|password|token|secret|command)$",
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
    if (
        spec.toc.effective_list_rule_type() != "css_v1"
        or title_rule.effective_rule_type() != "css_v1"
        or url_rule.effective_rule_type() != "css_v1"
    ):
        return None, []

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
            httpMethods=["GET", "POST"],
            charsets=["utf-8", "gbk"],
            stages=["search", "catalog", "chapter"],
            contentPagination=False,
            xpath=False,
            jsonpath=False,
            regexPostProcess=False,
            crossOriginSearch=True,
            postFormSearch=True,
            gbkGetRequestEncoding=False,
            gbkPostRequestEncoding=True,
            responseCharsetOverride=False,
        )

    def check(
        self,
        spec: SourceSpec,
        target_version: str = "0.7.4",
        *,
        search_sample: PageSample | None = None,
        search_observed_redirects: list[dict[str, Any]] | None = None,
    ) -> AdapterCheckResult:
        diagnostics: list[Diagnostic] = []
        verification_scope: str | None = None
        for field, configured, code, message in (
            ("toc.nextPageUrl", spec.toc.nextPageUrl, "ADAPTER_TOC_PAGINATION_UNSUPPORTED",
             "Code Novel Reader 0.7.4 无法表示此目录翻页规则。"),
            ("loginUrl", spec.loginUrl, "ADAPTER_READER_LOGIN_UNSUPPORTED",
             "Code Novel Reader 0.7.4 无法表示阅读器内登录。"),
        ):
            if configured is not None:
                diagnostics.append(Diagnostic(
                    severity="error", category="adapter", code=code, message=message, fieldPath=field,
                ))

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

        if spec.toc.reverse:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="ADAPTER_CNR_TOC_REVERSE_UNSUPPORTED",
                    message="Code Novel Reader does not support toc.reverse.",
                    fieldPath="toc.reverse",
                )
            )
        if spec.content.replaceRegex:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="ADAPTER_CNR_REPLACE_REGEX_UNSUPPORTED",
                    message="Code Novel Reader does not support content.replaceRegex.",
                    fieldPath="content.replaceRegex",
                )
            )
        if spec.headers is not None:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="ADAPTER_CNR_HEADERS_UNSUPPORTED",
                    message="Code Novel Reader does not support custom request headers.",
                    fieldPath="headers",
                )
            )
        if "{page}" in spec.search.urlTemplate or any(
            "{page}" in f.value for f in (spec.search.formFields or [])
        ):
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="ADAPTER_CNR_PAGE_TEMPLATE_UNSUPPORTED",
                    message="Code Novel Reader does not support {page} templates in search requests.",
                    fieldPath="search.urlTemplate",
                )
            )
        for fp, r in (
            ("search.title", spec.search.title),
            ("search.bookUrl", spec.search.bookUrl),
            ("search.author", spec.search.author),
            ("detail.title", spec.detail.title),
            ("detail.author", spec.detail.author),
            ("detail.description", spec.detail.description),
            ("detail.coverUrl", spec.detail.coverUrl),
            ("detail.tocUrl", spec.detail.tocUrl),
            ("toc.title", spec.toc.title),
            ("toc.chapterUrl", spec.toc.chapterUrl),
            ("content.body", spec.content.body),
            ("content.title", spec.content.title),
        ):
            if r is not None and r.replaceRules:
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="adapter",
                        code="ADAPTER_CNR_REPLACE_REGEX_UNSUPPORTED",
                        message=f"Code Novel Reader does not support replaceRules on '{fp}'.",
                        fieldPath=f"{fp}.replaceRules",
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

        if spec.search.method not in ("GET", "POST"):
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="UNSUPPORTED_HTTP_METHOD",
                    message="CodeNovelReaderAdapter only exports GET or POST search requests.",
                    fieldPath="search.method",
                )
            )

        if spec.search.charset not in ("utf-8", "gbk"):
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="UNSUPPORTED_CHARSET",
                    message="CodeNovelReaderAdapter only supports utf-8 or gbk search request charsets.",
                    fieldPath="search.charset",
                )
            )

        if spec.search.method == "GET" and spec.search.charset == "gbk":
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="ADAPTER_CNR_GET_CHARSET_UNSUPPORTED",
                    message=(
                        f"Code Novel Reader {CODE_NOVEL_SUPPORTED_TARGETS[0]} ({CODE_NOVEL_UPSTREAM_REF}) "
                        "hardcodes encodeURIComponent() (UTF-8 only) for GET search.url in src/source-rules.ts:218 "
                        "and ignores search.charset on GET requests; only POST form search supports gbk request encoding."
                    ),
                    fieldPath="search.charset",
                )
            )

        if spec.search.method == "POST":
            if not spec.search.formFields:
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="adapter",
                        code="ADAPTER_CNR_POST_FORM_REQUIRED",
                        message=(
                            f"Code Novel Reader {CODE_NOVEL_SUPPORTED_TARGETS[0]} (src/source-rules.ts:96) requires "
                            "non-empty search.form when search.method is POST."
                        ),
                        fieldPath="search.formFields",
                    )
                )
            else:
                if len(spec.search.formFields) > 20:
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="adapter",
                            code="ADAPTER_CNR_FORM_LIMIT_EXCEEDED",
                            message=(
                                f"Code Novel Reader {CODE_NOVEL_SUPPORTED_TARGETS[0]} (src/source-rules.ts:90) allows "
                                f"at most 20 search.form fields (got {len(spec.search.formFields)})."
                            ),
                            fieldPath="search.formFields",
                        )
                    )
                seen_form_names: set[str] = set()
                for idx, field in enumerate(spec.search.formFields):
                    if len(field.name) > 100:
                        diagnostics.append(
                            Diagnostic(
                                severity="error",
                                category="adapter",
                                code="ADAPTER_CNR_FORM_LIMIT_EXCEEDED",
                                message=(
                                    f"Code Novel Reader {CODE_NOVEL_SUPPORTED_TARGETS[0]} (src/source-rules.ts:90) limits "
                                    "search.form key length to 100 characters."
                                ),
                                fieldPath=f"search.formFields[{idx}].name",
                            )
                        )
                    if len(field.value) > 500:
                        diagnostics.append(
                            Diagnostic(
                                severity="error",
                                category="adapter",
                                code="ADAPTER_CNR_FORM_LIMIT_EXCEEDED",
                                message=(
                                    f"Code Novel Reader {CODE_NOVEL_SUPPORTED_TARGETS[0]} (src/source-rules.ts:91) limits "
                                    "search.form value length to 500 characters."
                                ),
                                fieldPath=f"search.formFields[{idx}].value",
                            )
                        )
                    if field.name in seen_form_names:
                        diagnostics.append(
                            Diagnostic(
                                severity="error",
                                category="adapter",
                                code="ADAPTER_CNR_DUPLICATE_FORM_FIELD",
                                message=(
                                    f"Code Novel Reader {CODE_NOVEL_SUPPORTED_TARGETS[0]} represents search.form as a JSON "
                                    f"object and cannot represent duplicate field name '{field.name}'."
                                ),
                                fieldPath=f"search.formFields[{idx}].name",
                            )
                        )
                    else:
                        seen_form_names.add(field.name)
                    if _FORBIDDEN_FORM_FIELD_RE.match(field.name.strip()):
                        diagnostics.append(
                            Diagnostic(
                                severity="error",
                                category="adapter",
                                code="ADAPTER_CNR_FORBIDDEN_FORM_FIELD",
                                message=(
                                    f"Code Novel Reader {CODE_NOVEL_SUPPORTED_TARGETS[0]} (src/source-rules.ts:58,91) "
                                    f"rejects form field name '{field.name}' as a forbidden script/header/credential key."
                                ),
                                fieldPath=f"search.formFields[{idx}].name",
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

        base_origin = origin_of(spec.baseUrl)
        if spec.search.allowedOrigin is not None:
            search_hostname = urlparse(spec.search.allowedOrigin).hostname
            if not _is_valid_domain(search_hostname):
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="adapter",
                        code="ADAPTER_UNSUPPORTED_DOMAIN",
                        message=(
                            f"Code Novel Reader domains[] requires search.allowedOrigin to use a valid public DNS "
                            f"hostname (got '{search_hostname}')."
                        ),
                        fieldPath="search.allowedOrigin",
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

        # Structural check 1b: v0.7.4 custom NovelSource does not execute intra-chapter pagination.
        if spec.content.pagination is not None:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="ADAPTER_CONTENT_PAGINATION_UNSUPPORTED",
                    message=(
                        "Code Novel Reader v0.7.4 NovelSourceChapterRule has no nextContentUrl/pagination field "
                        "(loadChapter skips pagination when a custom NovelSource is active); exporting "
                        "content.pagination would silently drop continuation pages."
                    ),
                    fieldPath="content.pagination",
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
            if url_rule.effective_rule_type() != "css_v1":
                continue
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

        # Structural check 5: Code Novel Reader v0.7.4 supports CSS selectors (cheerio) ONLY — block XPath, JSONPath, and Regex.
        for list_fp, list_rt in (
            ("search.listRuleType", spec.search.effective_list_rule_type()),
            ("toc.listRuleType", spec.toc.effective_list_rule_type()),
        ):
            if list_rt == "xpath":
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="adapter",
                        code="ADAPTER_CNR_XPATH_UNSUPPORTED",
                        message=(
                            f"Code Novel Reader {CODE_NOVEL_SUPPORTED_TARGETS[0]} ({CODE_NOVEL_UPSTREAM_REF}, "
                            "src/source-rules.ts:26-40) only supports CSS selectors (cheerio); XPath is unsupported."
                        ),
                        fieldPath=list_fp,
                    )
                )
            elif list_rt == "jsonpath":
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="adapter",
                        code="ADAPTER_CNR_JSONPATH_UNSUPPORTED",
                        message=(
                            f"Code Novel Reader {CODE_NOVEL_SUPPORTED_TARGETS[0]} ({CODE_NOVEL_UPSTREAM_REF}, "
                            "src/source-rules.ts:26-40) only supports HTML CSS selectors; JSONPath is unsupported."
                        ),
                        fieldPath=list_fp,
                    )
                )

        all_mapped_rules: list[tuple[str, FieldRule | None]] = [
            ("search.title", spec.search.title),
            ("search.bookUrl", spec.search.bookUrl),
            ("search.author", spec.search.author),
            ("detail.title", spec.detail.title),
            ("detail.author", spec.detail.author),
            ("toc.title", spec.toc.title),
            ("toc.chapterUrl", spec.toc.chapterUrl),
            ("content.body", spec.content.body),
            ("content.title", spec.content.title),
        ]
        for fp, rule in all_mapped_rules:
            if rule is None:
                continue
            rt = rule.effective_rule_type()
            if rt == "xpath":
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="adapter",
                        code="ADAPTER_CNR_XPATH_UNSUPPORTED",
                        message=(
                            f"Code Novel Reader {CODE_NOVEL_SUPPORTED_TARGETS[0]} ({CODE_NOVEL_UPSTREAM_REF}, "
                            "src/source-rules.ts:26-40) only supports CSS selectors; XPath is unsupported."
                        ),
                        fieldPath=f"{fp}.ruleType",
                    )
                )
            elif rt == "jsonpath":
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="adapter",
                        code="ADAPTER_CNR_JSONPATH_UNSUPPORTED",
                        message=(
                            f"Code Novel Reader {CODE_NOVEL_SUPPORTED_TARGETS[0]} ({CODE_NOVEL_UPSTREAM_REF}, "
                            "src/source-rules.ts:26-40) only supports HTML CSS selectors; JSONPath is unsupported."
                        ),
                        fieldPath=f"{fp}.ruleType",
                    )
                )
            if rule.regex is not None:
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="adapter",
                        code="ADAPTER_CNR_REGEX_UNSUPPORTED",
                        message=(
                            f"Code Novel Reader {CODE_NOVEL_SUPPORTED_TARGETS[0]} ({CODE_NOVEL_UPSTREAM_REF}) "
                            "has no post-extraction regex matching/grouping rule; regex post-processing is unsupported."
                        ),
                        fieldPath=f"{fp}.regex",
                    )
                )

        # Validate CSS selectors across all mapped css_v1 fields.
        selectors_to_check: list[tuple[str, str | None]] = [
            (
                "search.listSelector",
                spec.search.listSelector if spec.search.effective_list_rule_type() == "css_v1" else None,
            ),
            (
                "search.title",
                _resolve_search_selector(spec.search.listSelector, spec.search.title)
                if spec.search.title.effective_rule_type() == "css_v1"
                and (spec.search.title.scope != "self" or spec.search.effective_list_rule_type() == "css_v1")
                else None,
            ),
            (
                "search.bookUrl",
                _resolve_search_selector(spec.search.listSelector, spec.search.bookUrl)
                if spec.search.bookUrl.effective_rule_type() == "css_v1"
                and (spec.search.bookUrl.scope != "self" or spec.search.effective_list_rule_type() == "css_v1")
                else None,
            ),
            (
                "search.author",
                _resolve_search_selector(spec.search.listSelector, spec.search.author)
                if spec.search.author is not None
                and spec.search.author.effective_rule_type() == "css_v1"
                and (spec.search.author.scope != "self" or spec.search.effective_list_rule_type() == "css_v1")
                else None,
            ),
            (
                "detail.title",
                spec.detail.title.selector if spec.detail.title.effective_rule_type() == "css_v1" else None,
            ),
            (
                "detail.author",
                spec.detail.author.selector
                if spec.detail.author is not None and spec.detail.author.effective_rule_type() == "css_v1"
                else None,
            ),
            ("toc.listSelector", chapter_selector),
            (
                "content.body",
                spec.content.body.selector if spec.content.body.effective_rule_type() == "css_v1" else None,
            ),
            (
                "content.title",
                spec.content.title.selector
                if spec.content.title is not None and spec.content.title.effective_rule_type() == "css_v1"
                else None,
            ),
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
        if (
            spec.search.allowedOrigin is not None
            and base_origin is not None
            and spec.search.allowedOrigin != base_origin
        ):
            diagnostics.append(
                Diagnostic(
                    severity="warning",
                    category="adapter",
                    code="ADAPTER_CNR_DOMAIN_SCOPE_WIDENED",
                    message=(
                        f"Code Novel Reader {CODE_NOVEL_SUPPORTED_TARGETS[0]} ({CODE_NOVEL_UPSTREAM_REF}) enforces "
                        "domains[] globally across search, catalog, and chapter (matching subdomains and both "
                        "http/https) rather than restricting the extra origin to search only, and rejects cross-origin "
                        "307/308 POST redirects (src/net.ts:350)."
                    ),
                    fieldPath="search.allowedOrigin",
                )
            )
        if spec.search.responseCharset == "gbk":
            diagnostics.append(
                Diagnostic(
                    severity="warning",
                    category="adapter",
                    code="ADAPTER_RESPONSE_CHARSET_AUTO_DETECTED",
                    message=(
                        f"Code Novel Reader {CODE_NOVEL_SUPPORTED_TARGETS[0]} ({CODE_NOVEL_UPSTREAM_REF}) does not "
                        "accept a declarative response charset override; src/net.ts:84-111,355-357 auto-detects "
                        "GBK/GB18030 via HTTP Content-Type -> HTML <meta charset> -> strict-UTF-8 fallback to gb18030."
                    ),
                    fieldPath="search.responseCharset",
                )
            )
        if spec.responseCharset == "gbk":
            diagnostics.append(
                Diagnostic(
                    severity="warning",
                    category="adapter",
                    code="ADAPTER_RESPONSE_CHARSET_AUTO_DETECTED",
                    message=(
                        f"Code Novel Reader {CODE_NOVEL_SUPPORTED_TARGETS[0]} ({CODE_NOVEL_UPSTREAM_REF}) does not "
                        "accept a declarative response charset override across stages; src/net.ts:84-111,355-357 "
                        "auto-detects GBK/GB18030 via HTTP Content-Type -> HTML <meta charset> -> strict-UTF-8 fallback to gb18030."
                    ),
                    fieldPath="responseCharset",
                )
            )
        if spec.explore is not None:
            diagnostics.append(
                Diagnostic(
                    severity="warning",
                    category="adapter",
                    code="OPTIONAL_FIELD_DROPPED_BY_TARGET",
                    message="Code Novel Reader v0.7.4 has no explore/discovery channel; explore will be omitted on export.",
                    fieldPath="explore",
                )
            )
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

        if spec.search.method == "POST":
            redirects: list[dict[str, Any]] | None
            if search_observed_redirects is not None:
                redirects = normalize_observed_redirects(search_observed_redirects)
            elif search_sample is not None:
                redirects = normalize_observed_redirects(search_sample.observedRedirects)
            else:
                redirects = None

            if redirects is None:
                verification_scope = "STATIC_RULE_ONLY_REDIRECT_UNVERIFIED"
                diagnostics.append(
                    Diagnostic(
                        severity="warning",
                        category="adapter",
                        code="ADAPTER_CNR_POST_REDIRECT_UNVERIFIED",
                        message=(
                            f"No observed HTTP redirect trace is bound to this POST search spec; compatibility is "
                            f"verified for static rules only and Code Novel Reader {CODE_NOVEL_SUPPORTED_TARGETS[0]} "
                            f"({CODE_NOVEL_UPSTREAM_REF}, src/net.ts:350) cross-origin 307/308 POST redirect rejection "
                            "remains unverified."
                        ),
                        fieldPath="search.urlTemplate",
                    )
                )
            else:
                verification_scope = "OBSERVED_REDIRECTS_VERIFIED"
                for hop in redirects:
                    if (
                        hop["status"] in (307, 308)
                        and hop["fromMethod"] == "POST"
                        and hop["toMethod"] == "POST"
                        and hop["bodyPreserved"] is True
                        and hop["fromOrigin"] != hop["toOrigin"]
                    ):
                        diagnostics.append(
                            Diagnostic(
                                severity="error",
                                category="adapter",
                                code="ADAPTER_CNR_CROSS_ORIGIN_POST_REDIRECT_UNSUPPORTED",
                                message=(
                                    f"Observed HTTP {hop['status']} POST redirect from '{hop['fromOrigin']}' to "
                                    f"'{hop['toOrigin']}' preserves POST body across origins. Pinned Code Novel Reader "
                                    f"{CODE_NOVEL_SUPPORTED_TARGETS[0]} ({CODE_NOVEL_UPSTREAM_REF}, src/net.ts:350) "
                                    "explicitly rejects cross-origin 307/308 POST form redirects."
                                ),
                                fieldPath="search.urlTemplate",
                            )
                        )
                        break

        has_errors = any(d.severity == "error" for d in diagnostics)
        return AdapterCheckResult(
            ok=not has_errors,
            adapterId="code-novel-reader",
            targetVersion=target_version,
            diagnostics=diagnostics,
            verificationScope=verification_scope,
        )

    def export(
        self,
        spec: SourceSpec,
        target_version: str = "0.7.4",
        *,
        search_sample: PageSample | None = None,
        search_observed_redirects: list[dict[str, Any]] | None = None,
    ) -> ExportArtifact:
        check_res = self.check(
            spec,
            target_version,
            search_sample=search_sample,
            search_observed_redirects=search_observed_redirects,
        )
        if not check_res.ok:
            raise AdapterExportError(check_res)

        base_host = (urlparse(spec.baseUrl).hostname or "").strip().lower()
        search_host = (
            urlparse(spec.search.allowedOrigin or spec.search.urlTemplate.replace("{keyword}", "probe")).hostname or ""
        ).strip().lower()
        domains = [base_host] if (not search_host or search_host == base_host) else [base_host, search_host]
        derived_id = f"custom-{hashlib.sha1(f'{spec.name}:{','.join(domains)}'.encode('utf-8')).hexdigest()[:16]}"

        chapter_selector, _ = _resolve_toc_chapter_selector(spec)
        assert chapter_selector is not None
        assert spec.content.title is not None and spec.content.title.selector is not None
        assert spec.content.body.selector is not None
        assert spec.detail.title.selector is not None

        if spec.search.method == "POST":
            assert spec.search.formFields is not None
            search_obj: dict[str, Any] = {
                "url": spec.search.urlTemplate,
                "method": "POST",
                "form": {f.name: f.value for f in spec.search.formFields},
                "charset": spec.search.charset,
                "resultSelector": spec.search.listSelector,
                "titleSelector": _resolve_search_selector(spec.search.listSelector, spec.search.title),
                "urlSelector": _resolve_search_selector(spec.search.listSelector, spec.search.bookUrl),
            }
        else:
            search_obj = {
                "url": spec.search.urlTemplate,
                "method": "GET",
                "charset": spec.search.charset,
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
