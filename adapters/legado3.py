"""Android Legado 3 BookSource adapter (P0 deterministic export)."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from bs4 import BeautifulSoup

from core.css_subset import (
    SelectorValidationError,
    has_top_level_selector_comma,
    origin_of,
    validate_css_selector,
)
from core.rule_engines import (
    RuleType,
    extract_rule_all_urls,
    split_xpath_unions,
    strip_xpath_literals,
    validate_jsonpath_expression,
    xpath_returns_non_element_syntax,
)
from core.runner import (
    PageSample,
    _normalize_url_for_compare,
    _prepare_stage_document,
    extract_toc_immediate_next_url,
    extract_toc_stop_urls,
    test_stage,
)
from core.source_spec import Diagnostic, FieldRule, SourceSpec

from .base import AdapterCapabilities, AdapterCheckResult, AdapterExportError, ExportArtifact

LEGADO_UPSTREAM_REF = (
    "LegadoTeam/legado@330e606c4d57e08adc056ff8ab7a4132c784da9a (release 3.26101819)"
)
SUPPORTED_TARGETS = ["3.26101819"]

_LEGADO_URL_PARAM_RE = re.compile(r",\s*\{")
_LEGADO_JS_OR_TPL_RE = re.compile(r"\{\{|\}\}|@js:|<js>", re.IGNORECASE)
_LEGADO_RULE_CONFLICT_RE = re.compile(r"##|&&|\|\||%%|@js:|<js>|\{\{|\}\}|@put:|@get:", re.IGNORECASE)
_LEGADO_REGEX_CONFLICT_RE = re.compile(r"##|\{\{|\}\}|@js:|<js>|@put:|@get:", re.IGNORECASE)
_LEGADO_UNSUPPORTED_XPATH_FN_RE = re.compile(
    r"\b(?:translate|substring-before|substring-after|namespace-uri|local-name|lang|sum|floor|ceiling|round)\s*\(",
    re.IGNORECASE,
)
_LEGADO_PORTABLE_INLINE_REGEX_FLAGS = frozenset({"i", "m", "s", "x"})


def _has_legado_python_only_regex_syntax(pattern: str) -> bool:
    """Detect Python-only regex extensions or inline flags rejected by Java java.util.regex.Pattern.

    Covers named groups (?P<...>), (?P=...), comments (?#...), and global/scoped inline
    modifiers outside character classes whose flag letters include non-Java modifiers
    such as 'a', 'L', or 'u' (e.g. (?a:...), (?ai:...), (?iL:...), (?u:...), (?a)).
    """
    i = 0
    n = len(pattern)
    in_class = False
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "[" and not in_class:
            in_class = True
            i += 1
            continue
        if ch == "]" and in_class:
            in_class = False
            i += 1
            continue
        if not in_class and ch == "(" and pattern[i : i + 2] == "(?":
            rest = pattern[i + 2 :]
            if rest.startswith(("P<", "P=", "#")):
                return True
            m = re.match(r"^([A-Za-z-]+)(?=[):])", rest)
            if m:
                for flag_ch in m.group(1):
                    if flag_ch == "-":
                        continue
                    if flag_ch not in _LEGADO_PORTABLE_INLINE_REGEX_FLAGS:
                        return True
        i += 1
    return False


def _has_regex_context_assertion(pattern: str) -> bool:
    """Detect lookarounds or boundary anchors whose behavior diverges under AnalyzeRule.kt:554-555."""
    i = 0
    n = len(pattern)
    in_class = False
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 < n:
                nxt = pattern[i + 1]
                if not in_class and nxt in ("b", "B", "A", "Z", "z"):
                    return True
                i += 2
                continue
            i += 1
            continue
        if ch == "[" and not in_class:
            in_class = True
        elif ch == "]" and in_class:
            in_class = False
        elif not in_class and ch == "(" and pattern[i : i + 2] == "(?":
            if pattern[i : i + 3] in ("(?=", "(?!") or pattern[i : i + 4] in ("(?<=", "(?<!"):
                return True
        i += 1
    return False


def _to_legado_field_rule(rule: FieldRule) -> str:
    """Map v1 FieldRule (css_v1/xpath/jsonpath + optional regex) into Legado rule string."""
    rtype = rule.effective_rule_type()
    if rtype == "css_v1":
        if rule.scope == "self":
            base = "text" if rule.extract == "text" else str(rule.attr)
        else:
            suffix = "text" if rule.extract == "text" else str(rule.attr)
            base = f"@css:{rule.selector}@{suffix}"
    elif rtype == "xpath":
        if rule.scope == "self":
            base = "text" if rule.extract == "text" else str(rule.attr)
        else:
            assert rule.selector is not None
            branches = split_xpath_unions(rule.selector)
            if rule.extract == "attr":
                xpath_body = " | ".join(f"{b}/@{rule.attr}" for b in branches)
                base = f"@XPath:{xpath_body}"
            elif xpath_returns_non_element_syntax(rule.selector):
                base = f"@XPath:{rule.selector}"
            else:
                xpath_body = " | ".join(f"{b}/allText()" for b in branches)
                base = f"@XPath:{xpath_body}"
    else:
        base = "@Json:$" if rule.scope == "self" else f"@Json:{rule.selector}"

    if rule.regex is not None:
        pat = f"(?{rule.regex.flags}){rule.regex.pattern}" if rule.regex.flags else rule.regex.pattern
        return f"{base}##{pat}##${rule.regex.group}###"
    return base


def _to_legado_list_rule(selector: str, rule_type: RuleType = "css_v1") -> str:
    if rule_type == "xpath":
        return f"@XPath:{selector}"
    if rule_type == "jsonpath":
        return f"@Json:{selector}"
    return f"@css:{selector}"


def _check_legado_rule_expr(
    *,
    field_path: str,
    rule_type: RuleType,
    selector: str | None,
    scope: str,
    extract: str,
    is_scalar_field: bool,
    diagnostics: list[Diagnostic],
) -> None:
    if scope == "self" or not selector:
        return
    if rule_type == "css_v1":
        try:
            validate_css_selector(selector)
        except SelectorValidationError as exc:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="selector",
                    code=exc.code,
                    message=exc.message,
                    fieldPath=field_path,
                )
            )
        return

    if rule_type == "xpath":
        if _LEGADO_RULE_CONFLICT_RE.search(selector):
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="ADAPTER_LEGADO_RULE_SYNTAX_CONFLICT",
                    message=(
                        f"Legado {SUPPORTED_TARGETS[0]} AnalyzeRule/AnalyzeByXPath splits on '##', '&&', '||', "
                        "'%%', '@js:', '<js>', '{{', '}}', '@put:', and '@get:'; remove reserved tokens from XPath."
                    ),
                    fieldPath=field_path,
                )
            )
            return
        stripped = strip_xpath_literals(selector)
        if _LEGADO_UNSUPPORTED_XPATH_FN_RE.search(stripped):
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="ADAPTER_LEGADO_XPATH_UNSUPPORTED",
                    message=(
                        f"Legado {SUPPORTED_TARGETS[0]} (JsoupXpath 2.5.3) does not support XPath function(s) "
                        "such as translate/substring-before/substring-after/namespace-uri/local-name/sum/round."
                    ),
                    fieldPath=field_path,
                )
            )
        return

    # jsonpath
    if _LEGADO_RULE_CONFLICT_RE.search(selector) or "{$" in selector:
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="adapter",
                code="ADAPTER_LEGADO_RULE_SYNTAX_CONFLICT",
                message=(
                    f"Legado {SUPPORTED_TARGETS[0]} AnalyzeByJSonPath splits on '##', '&&', '||', '%%', "
                    "'{$.', '@js:', '<js>', '{{', '}}', '@put:', and '@get:'; remove reserved tokens from JSONPath."
                ),
                fieldPath=field_path,
            )
        )
        return
    try:
        parsed = validate_jsonpath_expression(selector)
    except SelectorValidationError as exc:
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="selector",
                code=exc.code,
                message=exc.message,
                fieldPath=field_path,
            )
        )
        return
    if is_scalar_field and not parsed.is_definite:
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="adapter",
                code="ADAPTER_LEGADO_JSONPATH_SCALAR_LIST_UNSUPPORTED",
                message=(
                    f"Legado {SUPPORTED_TARGETS[0]} ({LEGADO_UPSTREAM_REF}) AnalyzeByJSonPath.kt:49-50 joins "
                    "non-definite JSONPath array matches with '\\n' instead of taking the first scalar item. "
                    "Use a definite index such as '[0]' for scalar fields."
                ),
                fieldPath=field_path,
            )
        )


class Legado3Adapter:
    """Adapter targeting Android Legado 3 BookSource JSON array format."""

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            id="legado-3",
            displayName="Android Legado 3",
            adapterVersion="0.1.0",
            targetVersions=list(SUPPORTED_TARGETS),
            upstreamRef=LEGADO_UPSTREAM_REF,
            contentKinds=["novel"],
            selectors=["css_v1", "xpath", "jsonpath", "regex_post"],
            httpMethods=["GET"],
            charsets=["utf-8", "gbk"],
            stages=["search", "detail", "toc", "content"],
            contentPagination=True,
            explore=True,
            xpath=True,
            jsonpath=True,
            regexPostProcess=True,
            crossOriginSearch=True,
            postFormSearch=False,
            gbkGetRequestEncoding=True,
            gbkPostRequestEncoding=False,
            responseCharsetOverride=False,
        )

    def check(
        self,
        spec: SourceSpec,
        target_version: str = "3.26101819",
        *,
        content_samples: list[PageSample] | None = None,
        toc_sample: PageSample | None = None,
        stop_urls: set[str] | None = None,
    ) -> AdapterCheckResult:
        diagnostics: list[Diagnostic] = []

        if target_version not in SUPPORTED_TARGETS:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="UNSUPPORTED_TARGET_VERSION",
                    message=f"Target version '{target_version}' is not in {SUPPORTED_TARGETS}.",
                    fieldPath="targetVersion",
                )
            )

        if spec.kind != "novel":
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="UNSUPPORTED_CONTENT_KIND",
                    message=f"Legado3Adapter v1 only supports kind='novel', got '{spec.kind}'.",
                    fieldPath="kind",
                )
            )

        if spec.search.method == "POST":
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="ADAPTER_LEGADO_POST_FORM_UNSUPPORTED",
                    message=(
                        f"Legado {SUPPORTED_TARGETS[0]} ({LEGADO_UPSTREAM_REF}) AnalyzeUrl.kt:180,218-265,346-374 "
                        "splices raw {{key}} into the UrlOption JSON body string before JSON parsing and '&'/'=' form "
                        "splitting (breaking UrlOption JSON into an empty GET on '\"' or '\\' and splitting form fields "
                        "on '&'), and provides no safe declarative non-JS POST form-field binding."
                    ),
                    fieldPath="search.method",
                )
            )
        elif spec.search.method != "GET":
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="UNSUPPORTED_HTTP_METHOD",
                    message="Legado3Adapter only exports declarative GET search requests.",
                    fieldPath="search.method",
                )
            )

        if spec.search.charset not in ("utf-8", "gbk"):
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="UNSUPPORTED_CHARSET",
                    message="Legado3Adapter only supports utf-8 or gbk search request charsets.",
                    fieldPath="search.charset",
                )
            )

        if _LEGADO_URL_PARAM_RE.search(spec.search.urlTemplate) or _LEGADO_JS_OR_TPL_RE.search(
            spec.search.urlTemplate
        ):
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="ADAPTER_LEGADO_URL_SYNTAX_CONFLICT",
                    message=(
                        f"Legado {SUPPORTED_TARGETS[0]} AnalyzeUrl.kt parses ',{{', '{{{{', '}}}}', '@js:', and '<js>' "
                        "as option/template/script syntax; remove reserved tokens from search.urlTemplate."
                    ),
                    fieldPath="search.urlTemplate",
                )
            )

        for fp, sel, rt in (
            ("search.listSelector", spec.search.listSelector, spec.search.effective_list_rule_type()),
            ("toc.listSelector", spec.toc.listSelector, spec.toc.effective_list_rule_type()),
        ):
            _check_legado_rule_expr(
                field_path=fp,
                rule_type=rt,
                selector=sel,
                scope="document",
                extract="text",
                is_scalar_field=False,
                diagnostics=diagnostics,
            )

        rule_fields: list[tuple[str, FieldRule | None, bool]] = [
            ("search.title", spec.search.title, True),
            ("search.bookUrl", spec.search.bookUrl, True),
            ("search.author", spec.search.author, False),
            ("detail.title", spec.detail.title, True),
            ("detail.author", spec.detail.author, False),
            ("detail.description", spec.detail.description, False),
            ("detail.coverUrl", spec.detail.coverUrl, False),
            ("detail.tocUrl", spec.detail.tocUrl, False),
            ("toc.title", spec.toc.title, True),
            ("toc.chapterUrl", spec.toc.chapterUrl, True),
            ("content.body", spec.content.body, True),
            ("content.title", spec.content.title, False),
            (
                "content.pagination.nextPageUrl",
                spec.content.pagination.nextPageUrl if spec.content.pagination is not None else None,
                False,
            ),
        ]
        if spec.explore is not None:
            if spec.explore.method != "GET":
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="adapter",
                        code="UNSUPPORTED_HTTP_METHOD",
                        message="Legado3Adapter v1 only exports GET explore requests.",
                        fieldPath="explore.method",
                    )
                )
            if spec.explore.charset != "utf-8":
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="adapter",
                        code="UNSUPPORTED_CHARSET",
                        message="Legado3Adapter v1 only supports utf-8 explore charset.",
                        fieldPath="explore.charset",
                    )
                )
            _check_legado_rule_expr(
                field_path="explore.listSelector",
                rule_type=spec.explore.effective_list_rule_type(),
                selector=spec.explore.listSelector,
                scope="document",
                extract="text",
                is_scalar_field=False,
                diagnostics=diagnostics,
            )
            for idx, cat in enumerate(spec.explore.categories):
                if any(tok in cat.title for tok in ("::", "&&", "\r", "\n")):
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="adapter",
                            code="ADAPTER_LEGADO_EXPLORE_SYNTAX_CONFLICT",
                            message="Legado exploreUrl splits on '::', '&&', and newlines; remove reserved tokens from category title.",
                            fieldPath=f"explore.categories[{idx}].title",
                        )
                    )
                if any(tok in cat.url for tok in ("::", "&&", "\r", "\n")):
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="adapter",
                            code="ADAPTER_LEGADO_EXPLORE_SYNTAX_CONFLICT",
                            message="Legado exploreUrl splits on '::', '&&', and newlines; remove reserved tokens from category url.",
                            fieldPath=f"explore.categories[{idx}].url",
                        )
                    )
            rule_fields.extend(
                [
                    ("explore.title", spec.explore.title, True),
                    ("explore.bookUrl", spec.explore.bookUrl, True),
                    ("explore.author", spec.explore.author, False),
                    ("explore.coverUrl", spec.explore.coverUrl, False),
                    ("explore.description", spec.explore.description, False),
                ]
            )

        for fp, rule, _required in rule_fields:
            if rule is None:
                continue
            _check_legado_rule_expr(
                field_path=f"{fp}.selector",
                rule_type=rule.effective_rule_type(),
                selector=rule.selector,
                scope=rule.scope,
                extract=rule.extract,
                is_scalar_field=True,
                diagnostics=diagnostics,
            )
            if rule.regex is not None:
                pat = rule.regex.pattern
                if _LEGADO_REGEX_CONFLICT_RE.search(pat):
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="adapter",
                            code="ADAPTER_LEGADO_REGEX_SYNTAX_CONFLICT",
                            message=(
                                f"Legado {SUPPORTED_TARGETS[0]} splits post-regex segments on '##' and parses "
                                "'{{', '}}', '@js:', '<js>', '@put:', '@get:'; remove reserved tokens from regex."
                            ),
                            fieldPath=f"{fp}.regex.pattern",
                        )
                    )
                elif _has_regex_context_assertion(pat):
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="adapter",
                            code="ADAPTER_LEGADO_REGEX_CONTEXT_ASSERTION_UNSUPPORTED",
                            message=(
                                f"Legado {SUPPORTED_TARGETS[0]} ({LEGADO_UPSTREAM_REF}) AnalyzeRule.kt:554-555 "
                                "re-runs the regex against matcher.group(0) in replaceFirst, breaking lookarounds "
                                "(?= / ?! / ?<= / ?<!) and context boundary anchors (\\b / \\B / \\A / \\Z / \\z)."
                            ),
                            fieldPath=f"{fp}.regex.pattern",
                        )
                    )
                elif _has_legado_python_only_regex_syntax(pat):
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="adapter",
                            code="ADAPTER_LEGADO_REGEX_UNSUPPORTED_SYNTAX",
                            message=(
                                f"Legado {SUPPORTED_TARGETS[0]} uses Java Pattern syntax and does not support "
                                "Python-only '(?P<...>', '(?P=...)', '(?#...)', or non-portable inline/scoped flags "
                                "(such as '(?a)', '(?a:...)', '(?L)', '(?L:...)', '(?u)', '(?u:...)')."
                            ),
                            fieldPath=f"{fp}.regex.pattern",
                        )
                    )

        # Optional display field omissions become explicit warnings rather than blockers.
        for opt_fp, opt_rule in (
            ("search.author", spec.search.author),
            ("detail.author", spec.detail.author),
            ("detail.description", spec.detail.description),
            ("detail.coverUrl", spec.detail.coverUrl),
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

        if spec.content.title is None:
            diagnostics.append(
                Diagnostic(
                    severity="warning",
                    category="adapter",
                    code="CHAPTER_TITLE_FROM_TOC",
                    message="content.title is omitted; Legado will use the chapter name from ruleToc.chapterName.",
                    fieldPath="content.title",
                )
            )

        if spec.search.responseCharset == "gbk":
            diagnostics.append(
                Diagnostic(
                    severity="warning",
                    category="adapter",
                    code="ADAPTER_RESPONSE_CHARSET_AUTO_DETECTED",
                    message=(
                        f"Legado {SUPPORTED_TARGETS[0]} ({LEGADO_UPSTREAM_REF}) does not accept a declarative response "
                        "charset override; OkHttpUtils.kt/EncodingDetect.kt auto-detects GBK/GB18030 via HTTP "
                        "Content-Type -> HTML <meta charset> -> ICU4J CharsetDetector."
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
                        f"Legado {SUPPORTED_TARGETS[0]} ({LEGADO_UPSTREAM_REF}) does not accept a declarative response "
                        "charset override across stages; OkHttpUtils.kt/EncodingDetect.kt auto-detects GBK/GB18030 via "
                        "HTTP Content-Type -> HTML <meta charset> -> ICU4J CharsetDetector."
                    ),
                    fieldPath="responseCharset",
                )
            )

        if spec.content.pagination is not None:
            next_rule = spec.content.pagination.nextPageUrl
            next_rt = next_rule.effective_rule_type()
            is_multi_branch = False
            if next_rule.scope != "self" and next_rule.selector:
                if next_rt == "css_v1":
                    is_multi_branch = has_top_level_selector_comma(next_rule.selector)
                elif next_rt == "xpath":
                    is_multi_branch = len(split_xpath_unions(next_rule.selector)) > 1
                else:
                    try:
                        is_multi_branch = not validate_jsonpath_expression(next_rule.selector).is_definite
                    except SelectorValidationError:
                        is_multi_branch = False
            if is_multi_branch:
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="adapter",
                        code="ADAPTER_LEGADO_NEXT_CONTENT_MULTI_SELECTOR",
                        message=(
                            f"Legado {SUPPORTED_TARGETS[0]} evaluates ruleContent.nextContentUrl with getStringList(); "
                            "a multi-branch or non-definite selector can match multiple URLs simultaneously (switching "
                            "BookContent.kt into concurrent mapAsync without nextChapterUrl boundary protection). "
                            "Use a single-target selector for nextPageUrl."
                        ),
                        fieldPath="content.pagination.nextPageUrl.selector",
                    )
                )
            elif content_samples:
                allowed_origin = origin_of(spec.baseUrl)
                if allowed_origin is not None:
                    for idx, sample in enumerate(content_samples, start=1):
                        s_doc = _prepare_stage_document(spec, "content", sample, [])
                        if s_doc is None:
                            continue
                        urls, _raw_cnt, err_code, _err_msg = extract_rule_all_urls(
                            s_doc.root_for(next_rt),
                            rule_type=next_rt,
                            scope=next_rule.scope,
                            selector=next_rule.selector,
                            extract=next_rule.extract,
                            attr=next_rule.attr,
                            base_page_url=sample.pageUrl,
                            allowed_origin=allowed_origin,
                            regex_pattern=next_rule.regex.pattern if next_rule.regex is not None else None,
                            regex_group=next_rule.regex.group if next_rule.regex is not None else 0,
                            regex_flags=next_rule.regex.flags if next_rule.regex is not None else None,
                        )
                        if err_code is None and len(urls) > 1:
                            diagnostics.append(
                                Diagnostic(
                                    severity="error",
                                    category="adapter",
                                    code="ADAPTER_LEGADO_NEXT_CONTENT_MULTI_MATCH",
                                    message=(
                                        f"Sample page {idx} ('{sample.pageUrl}') matched {len(urls)} distinct URLs for "
                                        f"content.pagination.nextPageUrl ({', '.join(urls)}). In Legado {SUPPORTED_TARGETS[0]}, "
                                        "contentData.second.size > 1 skips nextChapterUrl boundary checks and getNextPageUrl."
                                    ),
                                    fieldPath="content.pagination.nextPageUrl",
                                )
                            )
                            break
                    resolved_stop_urls: set[str] = set(stop_urls or set())
                    if toc_sample is not None:
                        resolved_stop_urls |= extract_toc_stop_urls(
                            spec,
                            toc_sample,
                            current_content_url=content_samples[0].pageUrl,
                        )
                    if resolved_stop_urls:
                        stage_res = test_stage(
                            spec,
                            "content",
                            content_samples[0],
                            continuation_samples=content_samples[1:],
                            stop_urls=resolved_stop_urls,
                        )
                        if stage_res.pagination is not None:
                            for trace in stage_res.pagination.pages:
                                if trace.status == "stopped" and trace.stopReason == "NEXT_CHAPTER_BOUNDARY":
                                    if (
                                        trace.requestedUrl
                                        and _normalize_url_for_compare(trace.requestedUrl)
                                        != _normalize_url_for_compare(trace.pageUrl)
                                    ):
                                        diagnostics.append(
                                            Diagnostic(
                                                severity="error",
                                                category="adapter",
                                                code="ADAPTER_LEGADO_REDIRECT_BOUNDARY_UNSUPPORTED",
                                                message=(
                                                    f"Pagination link '{trace.requestedUrl}' redirected to TOC next-chapter "
                                                    f"boundary '{trace.pageUrl}'. In Legado {SUPPORTED_TARGETS[0]} "
                                                    f"({LEGADO_UPSTREAM_REF}), BookContent.kt checks nextChapterUrl before "
                                                    "fetching nextContentUrl and does not re-check redirected res.url "
                                                    "against mNextChapterUrl; exporting would merge the next chapter."
                                                ),
                                                fieldPath="content.pagination.nextPageUrl",
                                            )
                                        )
                                        break
                                    if toc_sample is not None:
                                        immediate_next = extract_toc_immediate_next_url(
                                            spec,
                                            toc_sample,
                                            current_content_url=content_samples[0].pageUrl,
                                        )
                                        if (
                                            immediate_next is None
                                            or _normalize_url_for_compare(trace.pageUrl)
                                            != _normalize_url_for_compare(immediate_next)
                                        ):
                                            diagnostics.append(
                                                Diagnostic(
                                                    severity="error",
                                                    category="adapter",
                                                    code="ADAPTER_LEGADO_NON_ADJACENT_CHAPTER_BOUNDARY_UNSUPPORTED",
                                                    message=(
                                                        f"Pagination link stopped at TOC chapter '{trace.pageUrl}', which is not "
                                                        f"the immediately following chapter ('{immediate_next}') after current chapter "
                                                        f"'{content_samples[0].pageUrl}'. In Legado {SUPPORTED_TARGETS[0]} "
                                                        f"({LEGADO_UPSTREAM_REF}), BookContent.kt only compares nextUrl against "
                                                        "mNextChapterUrl (immediately adjacent chapter) and does not stop at later chapters."
                                                    ),
                                                    fieldPath="content.pagination.nextPageUrl",
                                                )
                                            )
                                            break
            diagnostics.append(
                Diagnostic(
                    severity="warning",
                    category="adapter",
                    code="ADAPTER_MAX_PAGES_NOT_ENFORCED",
                    message=(
                        f"Legado {SUPPORTED_TARGETS[0]} follows ruleContent.nextContentUrl until empty, "
                        "matching nextChapterUrl, or revisiting a URL; SourceSpec content.pagination.maxPages "
                        f"({spec.content.pagination.maxPages}) is not enforced by Legado."
                    ),
                    fieldPath="content.pagination.maxPages",
                )
            )

        has_errors = any(d.severity == "error" for d in diagnostics)
        return AdapterCheckResult(
            ok=not has_errors,
            adapterId="legado-3",
            targetVersion=target_version,
            diagnostics=diagnostics,
        )

    def export(
        self,
        spec: SourceSpec,
        target_version: str = "3.26101819",
        *,
        content_samples: list[PageSample] | None = None,
        toc_sample: PageSample | None = None,
        stop_urls: set[str] | None = None,
    ) -> ExportArtifact:
        check_res = self.check(
            spec,
            target_version,
            content_samples=content_samples,
            toc_sample=toc_sample,
            stop_urls=stop_urls,
        )
        if not check_res.ok:
            raise AdapterExportError(check_res)

        url_part = spec.search.urlTemplate.replace("{keyword}", "{{key}}")
        if spec.search.charset != "utf-8":
            option_json = json.dumps(
                {"charset": spec.search.charset},
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            search_url = f"{url_part},{option_json}"
        else:
            search_url = url_part

        rule_search: dict[str, Any] = {
            "bookList": _to_legado_list_rule(spec.search.listSelector, spec.search.effective_list_rule_type()),
            "name": _to_legado_field_rule(spec.search.title),
            "bookUrl": _to_legado_field_rule(spec.search.bookUrl),
        }
        if spec.search.author is not None:
            rule_search["author"] = _to_legado_field_rule(spec.search.author)

        rule_book_info: dict[str, Any] = {
            "name": _to_legado_field_rule(spec.detail.title),
        }
        if spec.detail.author is not None:
            rule_book_info["author"] = _to_legado_field_rule(spec.detail.author)
        if spec.detail.description is not None:
            rule_book_info["intro"] = _to_legado_field_rule(spec.detail.description)
        if spec.detail.coverUrl is not None:
            rule_book_info["coverUrl"] = _to_legado_field_rule(spec.detail.coverUrl)
        if spec.detail.tocUrl is not None:
            rule_book_info["tocUrl"] = _to_legado_field_rule(spec.detail.tocUrl)

        rule_toc: dict[str, Any] = {
            "chapterList": _to_legado_list_rule(spec.toc.listSelector, spec.toc.effective_list_rule_type()),
            "chapterName": _to_legado_field_rule(spec.toc.title),
            "chapterUrl": _to_legado_field_rule(spec.toc.chapterUrl),
        }

        rule_content: dict[str, Any] = {
            "content": _to_legado_field_rule(spec.content.body),
        }
        if spec.content.title is not None:
            rule_content["title"] = _to_legado_field_rule(spec.content.title)
        if spec.content.pagination is not None:
            rule_content["nextContentUrl"] = _to_legado_field_rule(spec.content.pagination.nextPageUrl)

        book_source_obj: dict[str, Any] = {
            "bookSourceComment": f"Generated by BookSource Studio (SourceSpec v{spec.schemaVersion}, id={spec.id})",
            "bookSourceName": spec.name,
            "bookSourceType": 0,
            "bookSourceUrl": spec.baseUrl.rstrip("/"),
            "customOrder": 0,
            "enabled": True,
            "enabledCookieJar": False,
            "enabledExplore": spec.explore is not None,
            "lastUpdateTime": 0,
            "respondTime": 180000,
            "ruleBookInfo": rule_book_info,
            "ruleContent": rule_content,
            "ruleSearch": rule_search,
            "ruleToc": rule_toc,
            "searchUrl": search_url,
            "weight": 0,
        }
        if spec.explore is not None:
            rule_explore: dict[str, Any] = {
                "bookList": _to_legado_list_rule(spec.explore.listSelector, spec.explore.effective_list_rule_type()),
                "name": _to_legado_field_rule(spec.explore.title),
                "bookUrl": _to_legado_field_rule(spec.explore.bookUrl),
            }
            if spec.explore.author is not None:
                rule_explore["author"] = _to_legado_field_rule(spec.explore.author)
            if spec.explore.coverUrl is not None:
                rule_explore["coverUrl"] = _to_legado_field_rule(spec.explore.coverUrl)
            if spec.explore.description is not None:
                rule_explore["intro"] = _to_legado_field_rule(spec.explore.description)
            book_source_obj["exploreUrl"] = "\n".join(f"{cat.title}::{cat.url}" for cat in spec.explore.categories)
            book_source_obj["ruleExplore"] = rule_explore

        payload = json.dumps([book_source_obj], ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        sha256 = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        warnings = [d for d in check_res.diagnostics if d.severity == "warning"]

        return ExportArtifact(
            adapterId="legado-3",
            adapterVersion="0.1.0",
            targetVersion=target_version,
            filename=f"legado3-{spec.id}.json",
            mimeType="application/json",
            content=payload,
            sha256=sha256,
            warnings=warnings,
        )
