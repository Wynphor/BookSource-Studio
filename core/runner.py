"""Deterministic stage and 4-stage chain test runner for SourceSpec v1."""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Literal
from urllib.parse import quote, urldefrag, urlencode, urlparse

from bs4 import BeautifulSoup
from lxml import etree
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .css_subset import (
    MAX_DOM_NODES,
    FieldExtraction,
    SelectorValidationError,
    check_dom_budget,
    extract_all_urls,
    extract_field,
    origin_of,
    parse_http_url_origin,
    validate_css_selector,
)
from .rule_engines import (
    RuleType,
    SampleFormat,
    apply_content_replace_regex,
    extract_rule_all_urls,
    extract_rule_field,
    looks_like_json_document,
    parse_html_lxml,
    parse_json_document,
    select_list_items,
)
from .source_spec import MAX_CONTENT_MAX_PAGES, CharsetName, Diagnostic, FieldRule, SourceSpec

StageName = Literal["search", "detail", "toc", "content"]
ChainMode = Literal["full_chain", "book_url"]
StageVerificationStatus = Literal["PASSED", "FAILED", "UNVERIFIED", "NOT_EXECUTED"]
PaginationStopReason = Literal[
    "SINGLE_PAGE",
    "NO_NEXT_LINK",
    "FIRST_PAGE_NO_NEXT_LINK",
    "NEXT_CHAPTER_BOUNDARY",
    "FIRST_PAGE_ONLY",
    "MISSING_NEXT_PAGE",
    "UNCONSUMED_CONTINUATIONS",
    "AMBIGUOUS_NEXT_URL",
    "CYCLE_DETECTED",
    "DUPLICATE_CONTENT",
    "MAX_PAGES_EXCEEDED",
    "INVALID_NEXT_URL",
    "EMPTY_CONTINUATION_BODY",
    "FETCH_FAILED",
]
ContentVerificationScope = Literal[
    "FIRST_PAGE_SAMPLE",
    "FULL_CHAPTER_VERIFIED",
    "FULL_CHAPTER_PENDING",
    "FAILED",
]
MAX_SAMPLE_BYTES = 2 * 1024 * 1024
MAX_TOC_MAX_PAGES = 20
TocPaginationStopReason = Literal[
    "SINGLE_PAGE",
    "NO_NEXT_LINK",
    "FIRST_PAGE_NO_NEXT_LINK",
    "FIRST_PAGE_ONLY",
    "MISSING_NEXT_PAGE",
    "UNCONSUMED_CONTINUATIONS",
    "CYCLE_DETECTED",
    "DUPLICATE_PAGE",
    "MAX_PAGES_EXCEEDED",
    "INVALID_NEXT_URL",
    "EMPTY_CONTINUATION_LIST",
    "FETCH_FAILED",
]
TocVerificationScope = Literal[
    "SINGLE_PAGE_SAMPLE",
    "MULTI_PAGE_VERIFIED",
    "MULTI_PAGE_PENDING",
    "FAILED",
]


_OBSERVED_REDIRECT_ALLOWED_KEYS = frozenset(
    {"fromOrigin", "toOrigin", "status", "fromMethod", "toMethod", "bodyPreserved"}
)


def normalize_observed_redirects(
    hops: list[dict[str, Any]] | None,
    *,
    strict_origin_only: bool = False,
) -> list[dict[str, Any]] | None:
    """Validate and sanitize HTTP redirect hop evidence to origin-only records (zero path/query/userinfo).

    Preserves tri-state semantics:
      - None: redirect evidence not captured/recorded
      - []: verified 0 redirects
      - [...]: ordered sanitized redirect hops
    """
    if hops is None:
        return None
    if not isinstance(hops, list):
        raise ValueError("observedRedirects must be a list of redirect hop objects.")

    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(hops):
        if not isinstance(item, dict):
            raise ValueError(f"observedRedirects[{idx}] must be an object.")
        if strict_origin_only:
            extra_keys = set(item.keys()) - _OBSERVED_REDIRECT_ALLOWED_KEYS
            if extra_keys:
                raise ValueError(
                    f"observedRedirects[{idx}] contains disallowed key(s): {', '.join(sorted(extra_keys))}."
                )
            raw_from = item.get("fromOrigin")
            raw_to = item.get("toOrigin")
        else:
            raw_from = item.get("fromOrigin") if item.get("fromOrigin") is not None else item.get("fromUrl")
            raw_to = item.get("toOrigin") if item.get("toOrigin") is not None else item.get("toUrl")

        if not isinstance(raw_from, str) or not raw_from.strip():
            raise ValueError(f"observedRedirects[{idx}].fromOrigin must be a non-empty HTTP(S) origin.")
        if not isinstance(raw_to, str) or not raw_to.strip():
            raise ValueError(f"observedRedirects[{idx}].toOrigin must be a non-empty HTTP(S) origin.")

        from_origin, from_err, from_msg = parse_http_url_origin(raw_from)
        if from_err is not None or from_origin is None:
            raise ValueError(f"observedRedirects[{idx}].fromOrigin invalid: {from_msg or from_err}")
        to_origin, to_err, to_msg = parse_http_url_origin(raw_to)
        if to_err is not None or to_origin is None:
            raise ValueError(f"observedRedirects[{idx}].toOrigin invalid: {to_msg or to_err}")

        if strict_origin_only:
            for label, raw_val in (("fromOrigin", raw_from.strip()), ("toOrigin", raw_to.strip())):
                parsed = urlparse(raw_val)
                if parsed.path or parsed.params or parsed.query or parsed.fragment:
                    raise ValueError(
                        f"observedRedirects[{idx}].{label} must be origin-only without path, query, or fragment."
                    )

        status = item.get("status")
        if isinstance(status, bool) or not isinstance(status, int) or not (300 <= status <= 399):
            raise ValueError(f"observedRedirects[{idx}].status must be an integer in 300..399.")

        raw_from_method = item.get("fromMethod")
        raw_to_method = item.get("toMethod")
        if not isinstance(raw_from_method, str) or raw_from_method.strip().upper() not in ("GET", "POST"):
            raise ValueError(f"observedRedirects[{idx}].fromMethod must be 'GET' or 'POST'.")
        if not isinstance(raw_to_method, str) or raw_to_method.strip().upper() not in ("GET", "POST"):
            raise ValueError(f"observedRedirects[{idx}].toMethod must be 'GET' or 'POST'.")

        body_preserved = item.get("bodyPreserved")
        if not isinstance(body_preserved, bool):
            raise ValueError(f"observedRedirects[{idx}].bodyPreserved must be a boolean.")

        normalized.append(
            {
                "fromOrigin": from_origin,
                "toOrigin": to_origin,
                "status": status,
                "fromMethod": raw_from_method.strip().upper(),
                "toMethod": raw_to_method.strip().upper(),
                "bodyPreserved": body_preserved,
            }
        )
    return normalized


class PageSample(BaseModel):
    """Controlled HTML or JSON snapshot input with integrity digest verification."""

    model_config = ConfigDict(extra="forbid")

    pageUrl: str
    requestedUrl: str | None = None
    stage: StageName | Literal["explore"] | None = None
    inputKind: Literal["fixture", "memory", "http", "playwright"] = "fixture"
    sampleFormat: SampleFormat | None = None
    html: str
    sha256: str | None = None
    byteSize: int | None = None
    capturedAt: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    encoding: str | None = None
    requestMethod: Literal["GET", "POST"] | None = None
    requestBodySha256: str | None = None
    observedRedirects: list[dict[str, Any]] | None = None

    @model_validator(mode="after")
    def _populate_metadata(self) -> PageSample:
        encoded = self.html.encode("utf-8")
        computed_size = len(encoded)
        if computed_size > MAX_SAMPLE_BYTES:
            raise ValueError(f"[SAMPLE:SAMPLE_TOO_LARGE] PageSample byteSize {computed_size} exceeds limit {MAX_SAMPLE_BYTES}.")
        computed_hash = hashlib.sha256(encoded).hexdigest()

        if self.sha256 is not None and self.sha256.strip() != "":
            provided_hash = self.sha256.strip().lower()
            if provided_hash != computed_hash:
                raise ValueError(
                    f"[SAMPLE:SAMPLE_DIGEST_MISMATCH] Provided sha256 '{provided_hash}' does not match computed '{computed_hash}'."
                )
        if self.byteSize is not None:
            if self.byteSize != computed_size:
                raise ValueError(
                    f"[SAMPLE:SAMPLE_SIZE_MISMATCH] Provided byteSize {self.byteSize} does not match computed {computed_size}."
                )

        if self.requestBodySha256 is not None:
            cleaned_body_sha = self.requestBodySha256.strip().lower()
            self.requestBodySha256 = cleaned_body_sha or None
        if self.observedRedirects is not None:
            self.observedRedirects = normalize_observed_redirects(self.observedRedirects)

        self.sha256 = computed_hash
        self.byteSize = computed_size
        return self

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "pageUrl": self.pageUrl,
            "stage": self.stage,
            "inputKind": self.inputKind,
            "sha256": self.sha256,
            "byteSize": self.byteSize,
            "capturedAt": self.capturedAt.isoformat(),
        }
        if self.encoding is not None:
            out["encoding"] = self.encoding
        if self.sampleFormat is not None:
            out["sampleFormat"] = self.sampleFormat
        if self.requestMethod is not None:
            out["requestMethod"] = self.requestMethod
        if self.requestBodySha256 is not None:
            out["requestBodySha256"] = self.requestBodySha256
        if self.observedRedirects is not None:
            out["observedRedirects"] = self.observedRedirects
        return out


class ContentPageTrace(BaseModel):
    """Per-page execution trace inside chapter content extraction."""

    model_config = ConfigDict(extra="forbid")

    pageIndex: int = Field(ge=1)
    pageUrl: str
    requestedUrl: str | None = None
    snapshotId: str | None = None
    sha256: str | None = None
    byteSize: int | None = None
    bodyCharacters: int = 0
    bodyPreview: str = ""
    nextPageUrl: str | None = None
    matchedNextUrls: list[str] = Field(default_factory=list)
    status: Literal["merged", "stopped", "missing", "failed"] = "merged"
    stopReason: PaginationStopReason | None = None
    errorCode: str | None = None
    errorMessage: str | None = None


class ContentPaginationReport(BaseModel):
    """Summary and per-page trace for chapter content pagination."""

    model_config = ConfigDict(extra="forbid")

    configured: bool = False
    maxPages: int | None = None
    pagesMerged: int = 0
    firstPagePassed: bool = False
    fullChapterVerified: bool = False
    verificationScope: ContentVerificationScope = "FIRST_PAGE_SAMPLE"
    stopReason: PaginationStopReason = "SINGLE_PAGE"
    stoppedAtUrl: str | None = None
    missingNextUrl: str | None = None
    unconsumedUrls: list[str] = Field(default_factory=list)
    continuationBodyCharacters: int = 0
    pages: list[ContentPageTrace] = Field(default_factory=list)


class TocPageTrace(BaseModel):
    """Per-page execution trace inside multi-page TOC extraction."""

    model_config = ConfigDict(extra="forbid")

    pageIndex: int = Field(ge=1)
    pageUrl: str
    requestedUrl: str | None = None
    snapshotId: str | None = None
    sha256: str | None = None
    byteSize: int | None = None
    rawChapterCount: int = 0
    addedChapterCount: int = 0
    duplicateChapterCount: int = 0
    nextPageUrl: str | None = None
    status: Literal["merged", "stopped", "missing", "failed"] = "merged"
    stopReason: TocPaginationStopReason | None = None
    errorCode: str | None = None
    errorMessage: str | None = None


class TocPaginationReport(BaseModel):
    """Summary and per-page trace for multi-page TOC extraction."""

    model_config = ConfigDict(extra="forbid")

    configured: bool = False
    maxPages: int | None = None
    pagesMerged: int = 0
    totalRawChapters: int = 0
    totalUniqueChapters: int = 0
    duplicateChaptersRemoved: int = 0
    firstPagePassed: bool = False
    fullTocVerified: bool = False
    verificationScope: TocVerificationScope = "SINGLE_PAGE_SAMPLE"
    stopReason: TocPaginationStopReason = "SINGLE_PAGE"
    missingNextUrl: str | None = None
    unconsumedUrls: list[str] = Field(default_factory=list)
    verifiedChapterIndex: int | None = None
    verifiedChapterPageIndex: int | None = None
    verifiedChapterTitle: str | None = None
    verifiedChapterUrl: str | None = None
    pages: list[TocPageTrace] = Field(default_factory=list)


class StageTestResult(BaseModel):
    """Result of executing a single SourceSpec stage against a PageSample."""

    model_config = ConfigDict(extra="forbid")

    stage: StageName
    ok: bool
    matchCount: int
    missingFields: list[str] = Field(default_factory=list)
    extracted: dict[str, Any] | list[dict[str, Any]] | None = None
    diagnostics: list[Diagnostic] = Field(default_factory=list)
    sampleSummary: dict[str, Any]
    pagination: ContentPaginationReport | None = None
    tocPagination: TocPaginationReport | None = None
    durationMs: int = 0


class ChainAssertions(BaseModel):
    """Assertions checked across the 4-stage novel chain."""

    model_config = ConfigDict(extra="forbid")

    expectedBookTitle: str | None = None
    expectedDetailUrl: str | None = None
    expectedTocUrl: str | None = None
    expectedFirstChapterTitle: str | None = None
    expectedFirstChapterUrl: str | None = None
    expectedContentSnippet: str | None = None
    expectedContinuationSnippet: str | None = None
    forbiddenNextChapterSnippet: str | None = None
    expectedMinContentPages: int | None = Field(default=None, ge=1, le=MAX_CONTENT_MAX_PAGES)
    expectedMinTocPages: int | None = Field(default=None, ge=1, le=MAX_TOC_MAX_PAGES)


class ChainTestResult(BaseModel):
    """End-to-end 4-stage or 3-stage book-URL chain execution report."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    chainMode: ChainMode = "full_chain"
    entryBookUrl: str | None = None
    renderedSearchUrl: str
    renderedSearchRequest: dict[str, Any] | None = None
    verifiedStages: list[StageName] = Field(default_factory=list)
    unverifiedStages: list[StageName] = Field(default_factory=list)
    stageStatuses: dict[StageName, StageVerificationStatus] = Field(default_factory=dict)
    contentVerificationScope: ContentVerificationScope | None = None
    tocVerificationScope: TocVerificationScope | None = None
    stages: dict[StageName, StageTestResult] = Field(default_factory=dict)
    diagnostics: list[Diagnostic] = Field(default_factory=list)


class ExploreListResult(BaseModel):
    """Result of executing SourceSpec.explore against a category/home HTML sample."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    categoryTitle: str | None = None
    categoryUrl: str
    matchCount: int
    missingFields: list[str] = Field(default_factory=list)
    extracted: list[dict[str, Any]] = Field(default_factory=list)
    diagnostics: list[Diagnostic] = Field(default_factory=list)
    sampleSummary: dict[str, Any]
    durationMs: int = 0


class ExploreChainTestResult(BaseModel):
    """Independent Legado-compatible Explore list + 3-stage book chain verification report."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    categoryTitle: str | None = None
    categoryUrl: str
    selectedBookIndex: int = 0
    selectedBookUrl: str | None = None
    searchStatus: Literal["UNVERIFIED"] = "UNVERIFIED"
    unverifiedStages: list[StageName] = Field(default_factory=lambda: ["search"])
    explore: ExploreListResult
    bookChain: ChainTestResult | None = None
    diagnostics: list[Diagnostic] = Field(default_factory=list)


class SearchRequestRenderError(ValueError):
    """Raised when rendering a search request fails (e.g. keyword unencodable in GBK)."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        field_path: str = "search.charset",
    ) -> None:
        self.code = code
        self.message = message
        self.field_path = field_path
        super().__init__(f"[RUNTIME:{code}] {message}")


@dataclass(frozen=True, slots=True)
class RenderedSearchRequest:
    """Rendered deterministic HTTP search request built from SourceSpec.search and a keyword."""

    method: Literal["GET", "POST"]
    url: str
    headers: dict[str, str]
    body_bytes: bytes | None
    body_text: str | None
    body_sha256: str | None
    request_charset: CharsetName
    response_charset: CharsetName
    allowed_origins: tuple[str, ...]
    keyword_target: dict[str, str]
    display_summary: str

    def to_summary_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "method": self.method,
            "url": self.url,
            "requestCharset": self.request_charset,
            "responseCharset": self.response_charset,
            "allowedOrigins": list(self.allowed_origins),
            "keywordTarget": dict(self.keyword_target),
            "displaySummary": self.display_summary,
        }
        if "Content-Type" in self.headers:
            out["contentType"] = self.headers["Content-Type"]
        if self.body_text is not None:
            out["bodyText"] = self.body_text
        if self.body_sha256 is not None:
            out["bodySha256"] = self.body_sha256
        return out


def render_search_url(
    url_template: str,
    keyword: str,
    *,
    charset: CharsetName = "utf-8",
    page: int = 1,
) -> str:
    """Encode keyword once with the declared charset for GET search.urlTemplate (query or path)."""
    try:
        keyword.encode(charset, errors="strict")
    except UnicodeEncodeError as exc:
        raise SearchRequestRenderError(
            "SEARCH_KEYWORD_ENCODING_FAILED",
            f"Search keyword cannot be encoded with charset '{charset}': {exc}",
            field_path="search.charset",
        ) from exc
    encoded_keyword = quote(keyword, encoding=charset, safe="")
    return url_template.replace("{keyword}", encoded_keyword).replace("{page}", str(page))


def render_search_request(spec: SourceSpec, keyword: str, *, page: int = 1) -> RenderedSearchRequest:
    """Render full GET or POST application/x-www-form-urlencoded search request from SourceSpec."""
    req_charset = spec.effective_search_request_charset()
    resp_charset = spec.effective_response_charset("search")
    allowed_origins = spec.search_allowed_origins()
    keyword_target = spec.search_keyword_target()
    extra_headers: dict[str, str] = {}
    if spec.headers is not None:
        if spec.headers.userAgent:
            extra_headers["User-Agent"] = spec.headers.userAgent
        if spec.headers.referer:
            extra_headers["Referer"] = spec.headers.referer
        if spec.headers.acceptLanguage:
            extra_headers["Accept-Language"] = spec.headers.acceptLanguage

    if spec.search.method == "GET":
        url = render_search_url(spec.search.urlTemplate, keyword, charset=req_charset, page=page)
        display_summary = f"GET {url} (req={req_charset}, resp={resp_charset})"
        return RenderedSearchRequest(
            method="GET",
            url=url,
            headers=extra_headers,
            body_bytes=None,
            body_text=None,
            body_sha256=None,
            request_charset=req_charset,
            response_charset=resp_charset,
            allowed_origins=allowed_origins,
            keyword_target=keyword_target,
            display_summary=display_summary,
        )

    pairs = [
        (field_item.name, field_item.value.replace("{keyword}", keyword).replace("{page}", str(page)))
        for field_item in (spec.search.formFields or [])
    ]
    try:
        body_text = urlencode(pairs, encoding=req_charset, errors="strict")
    except UnicodeEncodeError as exc:
        raise SearchRequestRenderError(
            "SEARCH_KEYWORD_ENCODING_FAILED",
            f"Search POST form cannot be encoded with charset '{req_charset}': {exc}",
            field_path="search.charset",
        ) from exc

    body_bytes = body_text.encode("ascii")
    body_sha256 = hashlib.sha256(body_bytes).hexdigest()
    url = spec.search.urlTemplate.replace("{page}", str(page))
    headers = {"Content-Type": "application/x-www-form-urlencoded", **extra_headers}
    display_summary = f"POST {url} [{body_text}] (req={req_charset}, resp={resp_charset})"
    return RenderedSearchRequest(
        method="POST",
        url=url,
        headers=headers,
        body_bytes=body_bytes,
        body_text=body_text,
        body_sha256=body_sha256,
        request_charset=req_charset,
        response_charset=resp_charset,
        allowed_origins=allowed_origins,
        keyword_target=keyword_target,
        display_summary=display_summary,
    )


def _normalize_charset_label(encoding: str | None) -> str | None:
    if encoding is None:
        return None
    clean = encoding.strip().lower()
    if not clean:
        return None
    if clean in ("utf-8", "utf8"):
        return "utf-8"
    if clean in ("gbk", "gb2312", "gb18030", "cp936"):
        return "gbk"
    return clean


def _parse_html(html: str, diagnostics: list[Diagnostic], field_path: str) -> BeautifulSoup | None:
    soup = BeautifulSoup(html, "lxml")
    try:
        check_dom_budget(soup, max_nodes=MAX_DOM_NODES)
    except ValueError as exc:
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="DOM_BUDGET_EXCEEDED",
                message=str(exc),
                fieldPath=field_path,
            )
        )
        return None
    return soup


@dataclass(slots=True)
class _StageDocument:
    fmt: SampleFormat
    soup: BeautifulSoup | None = None
    lxml_tree: etree._Element | None = None
    json_doc: Any | None = None

    def root_for(self, rule_type: RuleType) -> Any:
        if rule_type == "jsonpath":
            return self.json_doc
        if rule_type == "xpath":
            return self.lxml_tree
        return self.soup


def _stage_rule_types(spec: SourceSpec, stage: str) -> set[RuleType]:
    types: set[RuleType] = set()
    if stage == "search":
        types.add(spec.search.effective_list_rule_type())
        for r in (spec.search.title, spec.search.bookUrl, spec.search.author):
            if r is not None:
                types.add(r.effective_rule_type())
    elif stage == "detail":
        for r in (spec.detail.title, spec.detail.author, spec.detail.description, spec.detail.coverUrl, spec.detail.tocUrl):
            if r is not None:
                types.add(r.effective_rule_type())
    elif stage == "toc":
        types.add(spec.toc.effective_list_rule_type())
        for r in (spec.toc.title, spec.toc.chapterUrl, spec.toc.nextPageUrl):
            if r is not None:
                types.add(r.effective_rule_type())
    elif stage == "content":
        for r in (spec.content.body, spec.content.title):
            if r is not None:
                types.add(r.effective_rule_type())
        if spec.content.pagination is not None:
            types.add(spec.content.pagination.nextPageUrl.effective_rule_type())
    elif stage == "explore" and spec.explore is not None:
        types.add(spec.explore.effective_list_rule_type())
        for r in (
            spec.explore.title,
            spec.explore.bookUrl,
            spec.explore.author,
            spec.explore.coverUrl,
            spec.explore.description,
        ):
            if r is not None:
                types.add(r.effective_rule_type())
    return types or {"css_v1"}


def _prepare_stage_document(
    spec: SourceSpec,
    stage: str,
    sample: PageSample,
    diagnostics: list[Diagnostic],
) -> _StageDocument | None:
    expected_fmt = spec.stage_expected_sample_format(stage)
    rule_types = _stage_rule_types(spec, stage)

    if expected_fmt == "json":
        if sample.sampleFormat == "html":
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="SAMPLE_TYPE_MISMATCH",
                    message=f"Stage '{stage}' rules use JSONPath (expecting JSON sample), but sampleFormat is 'html'.",
                    fieldPath=stage,
                )
            )
            return None
        try:
            json_doc = parse_json_document(sample.html)
        except Exception as exc:
            msg = str(exc)
            if isinstance(exc, ValueError) and msg.startswith("[JSON:"):
                code_part, _, rest = msg[6:].partition("]")
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="runtime",
                        code=code_part.strip(),
                        message=rest.strip(),
                        fieldPath=stage,
                    )
                )
            elif sample.sampleFormat is None and sample.html.lstrip().startswith("<"):
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="runtime",
                        code="SAMPLE_TYPE_MISMATCH",
                        message=f"Stage '{stage}' rules use JSONPath, but provided sample appears to be HTML/XML.",
                        fieldPath=stage,
                    )
                )
            else:
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="runtime",
                        code="INVALID_JSON_SAMPLE",
                        message=f"Stage '{stage}' JSON sample could not be parsed: {exc}",
                        fieldPath=stage,
                    )
                )
            return None
        return _StageDocument(fmt="json", json_doc=json_doc)

    # HTML stage (css_v1 and/or xpath)
    if sample.sampleFormat == "json" or (sample.sampleFormat is None and looks_like_json_document(sample.html)):
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="SAMPLE_TYPE_MISMATCH",
                message=f"Stage '{stage}' uses HTML rules (CSS/XPath), but provided sample is JSON.",
                fieldPath=stage,
            )
        )
        return None

    soup: BeautifulSoup | None = None
    lxml_tree: etree._Element | None = None
    if "css_v1" in rule_types:
        soup = _parse_html(sample.html, diagnostics, stage)
        if soup is None:
            return None
    if "xpath" in rule_types:
        try:
            lxml_tree = parse_html_lxml(sample.html, max_nodes=MAX_DOM_NODES)
        except ValueError as exc:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="DOM_BUDGET_EXCEEDED",
                    message=str(exc),
                    fieldPath=stage,
                )
            )
            return None
    return _StageDocument(fmt="html", soup=soup, lxml_tree=lxml_tree)


def _extract_spec_field(
    root_node: Any,
    rule: FieldRule,
    *,
    base_page_url: str,
    allowed_origin: str,
    is_url: bool,
    preserve_newlines: bool = False,
    required: bool = True,
    extra_allowed_origins: tuple[str, ...] = (),
) -> FieldExtraction:
    return extract_rule_field(
        root_node,
        rule_type=rule.effective_rule_type(),
        scope=rule.scope,
        selector=rule.selector,
        extract=rule.extract,
        attr=rule.attr,
        base_page_url=base_page_url,
        allowed_origin=allowed_origin,
        is_url=is_url,
        preserve_newlines=preserve_newlines,
        regex_pattern=rule.regex.pattern if rule.regex is not None else None,
        regex_group=rule.regex.group if rule.regex is not None else 0,
        regex_flags=rule.regex.flags if rule.regex is not None else None,
        replace_rules=rule.replaceRules,
        extra_allowed_origins=extra_allowed_origins,
        required=required,
    )


def _record_field_extraction(
    res: FieldExtraction,
    *,
    fp: str,
    required: bool,
    diagnostics: list[Diagnostic],
    missing_fields: list[str],
    empty_msg: str,
    warn_if_empty: bool = False,
) -> str | None:
    if res.warning_code:
        w_fp = f"{fp}.{res.warning_field_subpath}" if res.warning_field_subpath else fp
        diagnostics.append(
            Diagnostic(
                severity="warning",
                category="runtime",
                code=res.warning_code,
                message=res.warning_message or "",
                fieldPath=w_fp,
            )
        )
    if res.error_code:
        e_fp = f"{fp}.{res.error_field_subpath}" if res.error_field_subpath else fp
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code=res.error_code,
                message=res.error_message or "",
                fieldPath=e_fp,
            )
        )
    if res.value is None and required:
        if fp not in missing_fields:
            missing_fields.append(fp)
        if not res.error_code:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="MISSING_REQUIRED_FIELD",
                    message=empty_msg,
                    fieldPath=fp,
                )
            )
    elif res.value is None and warn_if_empty and not res.error_code:
        diagnostics.append(_optional_field_unmatched(fp))
    return res.value


def _optional_field_unmatched(field_path: str) -> Diagnostic:
    return Diagnostic(
        severity="warning",
        category="runtime",
        code="OPTIONAL_FIELD_UNMATCHED",
        message=f"Configured optional field '{field_path}' did not produce a value on the sample.",
        fieldPath=field_path,
    )


def _normalize_url_for_compare(url: str) -> str:
    return urldefrag(url.strip()).url


def _normalize_body_for_dedup(text: str) -> str:
    return " ".join(text.split())


def extract_toc_stop_urls(
    spec: SourceSpec,
    toc_sample: PageSample | None,
    *,
    current_content_url: str | None = None,
    toc_continuation_samples: list[PageSample] | None = None,
) -> set[str]:
    """Extract normalized TOC boundary URLs outside the current chapter for pagination stop detection."""
    if toc_sample is None:
        return set()
    toc_res = test_stage(spec, "toc", toc_sample, continuation_samples=toc_continuation_samples)
    if not toc_res.ok or not isinstance(toc_res.extracted, list) or not toc_res.extracted:
        return set()
    anchor_url = current_content_url or str(toc_res.extracted[0].get("chapterUrl") or "")
    anchor_norm = _normalize_url_for_compare(anchor_url) if anchor_url else ""
    stop_urls: set[str] = set()
    for ch in toc_res.extracted:
        cu = ch.get("chapterUrl")
        if cu and _normalize_url_for_compare(str(cu)) != anchor_norm:
            stop_urls.add(str(cu))
    return stop_urls


def extract_toc_immediate_next_url(
    spec: SourceSpec,
    toc_sample: PageSample | None,
    *,
    current_content_url: str | None = None,
    toc_continuation_samples: list[PageSample] | None = None,
) -> str | None:
    """Return the immediately following chapterUrl after the current chapter in extracted TOC order."""
    if toc_sample is None:
        return None
    toc_res = test_stage(spec, "toc", toc_sample, continuation_samples=toc_continuation_samples)
    if not toc_res.ok or not isinstance(toc_res.extracted, list) or not toc_res.extracted:
        return None
    if current_content_url:
        anchor_norm = _normalize_url_for_compare(current_content_url)
        anchor_idx: int | None = None
        for idx, ch in enumerate(toc_res.extracted):
            cu = ch.get("chapterUrl")
            if cu and _normalize_url_for_compare(str(cu)) == anchor_norm:
                anchor_idx = idx
                break
        if anchor_idx is None:
            return None
    else:
        anchor_idx = 0
    if anchor_idx + 1 >= len(toc_res.extracted):
        return None
    next_cu = toc_res.extracted[anchor_idx + 1].get("chapterUrl")
    return str(next_cu) if next_cu else None


def test_stage(
    spec: SourceSpec,
    stage: StageName,
    sample: PageSample,
    *,
    continuation_samples: list[PageSample] | None = None,
    stop_urls: set[str] | None = None,
    fetch_next_page: Callable[[str], PageSample] | None = None,
) -> StageTestResult:
    """Execute one stage of SourceSpec against a PageSample."""
    started = time.monotonic()
    res = _execute_stage(
        spec,
        stage,
        sample,
        continuation_samples=continuation_samples,
        stop_urls=stop_urls,
        fetch_next_page=fetch_next_page,
    )
    res.durationMs = int((time.monotonic() - started) * 1000)
    return res


def _execute_stage(
    spec: SourceSpec,
    stage: StageName,
    sample: PageSample,
    *,
    continuation_samples: list[PageSample] | None = None,
    stop_urls: set[str] | None = None,
    fetch_next_page: Callable[[str], PageSample] | None = None,
) -> StageTestResult:
    diagnostics: list[Diagnostic] = []
    missing_fields: list[str] = []
    if sample.inputKind == "playwright":
        diagnostics.append(Diagnostic(
            severity="warning",
            category="runtime",
            code="DYNAMIC_SAMPLE_REPLAY_ONLY",
            message="这次检查使用浏览器保存的渲染结果，阅读器的动态加载和登录状态需要另行验证。",
            fieldPath=f"{stage}.pageUrl",
        ))
    if stage == "content" and spec.loginUrl is not None:
        diagnostics.append(Diagnostic(
            severity="warning",
            category="runtime",
            code="READER_LOGIN_REPLAY_ONLY",
            message="正文样本通过只表示已保存的内容可解析。请在阅读 App 内登录并复测正文。",
            fieldPath="loginUrl",
        ))
    allowed_origin = origin_of(spec.baseUrl)
    assert allowed_origin is not None
    stage_origins = spec.stage_allowed_origins(stage)

    sample_origin, url_err_code, url_err_msg = parse_http_url_origin(sample.pageUrl)
    if url_err_code is not None:
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="semantic",
                code=url_err_code,
                message=url_err_msg or f"Invalid sample pageUrl '{sample.pageUrl}'.",
                fieldPath=f"{stage}.pageUrl",
            )
        )
        return StageTestResult(
            stage=stage,
            ok=False,
            matchCount=0,
            missingFields=[],
            extracted=None,
            diagnostics=diagnostics,
            sampleSummary=sample.summary(),
        )
    if sample_origin not in stage_origins:
        if stage == "search" and spec.search.allowedOrigin is not None:
            origin_msg = (
                f"Sample pageUrl origin '{sample_origin}' is not in allowed search origins "
                f"{list(stage_origins)}."
            )
        else:
            origin_msg = (
                f"Sample pageUrl origin '{sample_origin}' does not match baseUrl origin '{allowed_origin}'."
            )
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="semantic",
                code="CROSS_ORIGIN_SAMPLE",
                message=origin_msg,
                fieldPath=f"{stage}.pageUrl",
            )
        )
        return StageTestResult(
            stage=stage,
            ok=False,
            matchCount=0,
            missingFields=[],
            extracted=None,
            diagnostics=diagnostics,
            sampleSummary=sample.summary(),
        )

    if stage == "search" and sample.requestedUrl:
        req_origin, req_err_code, req_err_msg = parse_http_url_origin(sample.requestedUrl)
        if req_err_code is not None:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="semantic",
                    code=req_err_code,
                    message=req_err_msg or f"Invalid sample requestedUrl '{sample.requestedUrl}'.",
                    fieldPath="search.pageUrl",
                )
            )
            return StageTestResult(
                stage=stage,
                ok=False,
                matchCount=0,
                missingFields=[],
                extracted=None,
                diagnostics=diagnostics,
                sampleSummary=sample.summary(),
            )
        expected_req_origin = spec.effective_search_origin()
        if req_origin != expected_req_origin:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="semantic",
                    code="CROSS_ORIGIN_SAMPLE",
                    message=(
                        f"Search sample requestedUrl origin '{req_origin}' does not match "
                        f"declared search origin '{expected_req_origin}'."
                    ),
                    fieldPath="search.pageUrl",
                )
            )
            return StageTestResult(
                stage=stage,
                ok=False,
                matchCount=0,
                missingFields=[],
                extracted=None,
                diagnostics=diagnostics,
                sampleSummary=sample.summary(),
            )

    if stage == "search" and spec.search.method == "POST" and (
        sample.requestMethod is None or not sample.requestBodySha256
    ):
        diagnostics.append(
            Diagnostic(
                severity="warning",
                category="runtime",
                code="POST_SEARCH_REQUEST_EVIDENCE_MISSING",
                message=(
                    "POST search sample is missing persisted HTTP request evidence "
                    "(requestMethod/requestBodySha256); preview continues, but 4-stage chain "
                    "verification requires capturing the search stage via POST search."
                ),
                fieldPath="search.formFields",
            )
        )

    norm_sample_enc = _normalize_charset_label(sample.encoding)
    expected_resp_enc = spec.effective_response_charset(stage)
    if norm_sample_enc is not None and norm_sample_enc != expected_resp_enc:
        if stage == "search" and spec.search.responseCharset is not None:
            enc_fp = "search.responseCharset"
        elif spec.responseCharset is not None:
            enc_fp = "responseCharset"
        else:
            enc_fp = "search.responseCharset" if stage == "search" else "responseCharset"
        diagnostics.append(
            Diagnostic(
                severity="warning",
                category="runtime",
                code="SAMPLE_ENCODING_MISMATCH",
                message=(
                    f"Stage '{stage}' sample encoding '{sample.encoding}' differs from "
                    f"configured response charset '{expected_resp_enc}'."
                ),
                fieldPath=enc_fp,
            )
        )

    stage_doc = _prepare_stage_document(spec, stage, sample, diagnostics)
    if stage_doc is None:
        return StageTestResult(
            stage=stage,
            ok=False,
            matchCount=0,
            missingFields=[],
            extracted=None,
            diagnostics=diagnostics,
            sampleSummary=sample.summary(),
        )

    if stage == "search":
        list_rt = spec.search.effective_list_rule_type()
        try:
            items, _item_paths, list_err_code, list_err_msg = select_list_items(
                stage_doc.root_for(list_rt),
                list_rule_type=list_rt,
                list_selector=spec.search.listSelector,
            )
        except SelectorValidationError as exc:
            list_err_code = exc.code
            list_err_msg = exc.message
            items = []
        if list_err_code is not None:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="selector" if list_rt == "css_v1" and list_err_code != "RULE_RESULT_BUDGET_EXCEEDED" else "runtime",
                    code=list_err_code,
                    message=list_err_msg or "Invalid search.listSelector.",
                    fieldPath="search.listSelector",
                )
            )
            return StageTestResult(
                stage="search",
                ok=False,
                matchCount=0,
                missingFields=[],
                extracted=[],
                diagnostics=diagnostics,
                sampleSummary=sample.summary(),
            )
        if not items:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="EMPTY_LIST_MATCH",
                    message="Search listSelector matched 0 items.",
                    fieldPath="search.listSelector",
                )
            )
            return StageTestResult(
                stage="search",
                ok=False,
                matchCount=0,
                missingFields=["search.listSelector"],
                extracted=[],
                diagnostics=diagnostics,
                sampleSummary=sample.summary(),
            )

        rows: list[dict[str, Any]] = []
        abort_search = False
        for idx, item in enumerate(items):
            row: dict[str, Any] = {}
            for field_name, is_url, required in (
                ("title", False, True),
                ("bookUrl", True, True),
                ("author", False, False),
            ):
                rule = getattr(spec.search, field_name)
                if rule is None:
                    continue
                res = _extract_spec_field(
                    item,
                    rule,
                    base_page_url=sample.pageUrl,
                    allowed_origin=allowed_origin,
                    is_url=is_url,
                    required=required,
                )
                fp = f"search.{field_name}"
                row[field_name] = _record_field_extraction(
                    res,
                    fp=fp,
                    required=required,
                    diagnostics=diagnostics,
                    missing_fields=missing_fields,
                    empty_msg=f"Required field '{fp}' extracted empty on item {idx}.",
                )
                if res.error_code in ("RULE_BUDGET_EXCEEDED", "XPATH_EVAL_ERROR"):
                    abort_search = True
                    break
            rows.append(row)
            if abort_search:
                break

        if spec.search.author is not None and rows and not abort_search and not any(row.get("author") for row in rows):
            if not any(d.severity == "error" and d.fieldPath.startswith("search.author") for d in diagnostics):
                diagnostics.append(_optional_field_unmatched("search.author"))
        has_errors = any(d.severity == "error" for d in diagnostics)
        return StageTestResult(
            stage="search",
            ok=not has_errors,
            matchCount=len(items),
            missingFields=missing_fields,
            extracted=rows,
            diagnostics=diagnostics,
            sampleSummary=sample.summary(),
        )

    if stage == "detail":
        data: dict[str, Any] = {}
        for field_name, is_url, required in (
            ("title", False, True),
            ("author", False, False),
            ("description", False, False),
            ("coverUrl", True, False),
            ("tocUrl", True, False),
        ):
            rule = getattr(spec.detail, field_name)
            if rule is None:
                continue
            extra_origins = tuple(spec.allowedCoverOrigins or ()) if field_name == "coverUrl" else ()
            res = _extract_spec_field(
                stage_doc.root_for(rule.effective_rule_type()),
                rule,
                base_page_url=sample.pageUrl,
                allowed_origin=allowed_origin,
                is_url=is_url,
                required=required,
                extra_allowed_origins=extra_origins,
            )
            fp = f"detail.{field_name}"
            data[field_name] = _record_field_extraction(
                res,
                fp=fp,
                required=required,
                diagnostics=diagnostics,
                missing_fields=missing_fields,
                empty_msg=f"Required field '{fp}' extracted empty.",
                warn_if_empty=not required,
            )

        if data.get("tocUrl") is None and not any(
            d.fieldPath.startswith("detail.tocUrl") and d.severity == "error" for d in diagnostics
        ):
            data["resolvedTocUrl"] = sample.pageUrl
        else:
            data["resolvedTocUrl"] = data.get("tocUrl")

        has_errors = any(d.severity == "error" for d in diagnostics)
        return StageTestResult(
            stage="detail",
            ok=not has_errors,
            matchCount=1 if data.get("title") else 0,
            missingFields=missing_fields,
            extracted=data,
            diagnostics=diagnostics,
            sampleSummary=sample.summary(),
        )

    if stage == "toc":
        chapters, toc_pagination = _execute_toc_stage(
            spec=spec,
            sample=sample,
            first_doc=stage_doc,
            allowed_origin=allowed_origin,
            diagnostics=diagnostics,
            missing_fields=missing_fields,
            continuation_samples=continuation_samples,
            fetch_next_page=fetch_next_page,
        )
        if spec.toc.reverse and chapters:
            chapters = list(reversed(chapters))
        has_errors = any(d.severity == "error" for d in diagnostics)
        return StageTestResult(
            stage="toc",
            ok=not has_errors,
            matchCount=len(chapters),
            missingFields=missing_fields,
            extracted=chapters,
            diagnostics=diagnostics,
            sampleSummary=sample.summary(),
            tocPagination=toc_pagination,
        )

    # content stage
    data = {}
    for field_name, required, preserve_newlines in (
        ("body", True, True),
        ("title", False, False),
    ):
        rule = getattr(spec.content, field_name)
        if rule is None:
            continue
        res = _extract_spec_field(
            stage_doc.root_for(rule.effective_rule_type()),
            rule,
            base_page_url=sample.pageUrl,
            allowed_origin=allowed_origin,
            is_url=False,
            preserve_newlines=preserve_newlines,
            required=required,
        )
        fp = f"content.{field_name}"
        data[field_name] = _record_field_extraction(
            res,
            fp=fp,
            required=required,
            diagnostics=diagnostics,
            missing_fields=missing_fields,
            empty_msg=f"Required field '{fp}' extracted empty.",
        )

    pagination_report = _execute_content_pagination(
        spec=spec,
        sample=sample,
        first_doc=stage_doc,
        data=data,
        allowed_origin=allowed_origin,
        diagnostics=diagnostics,
        continuation_samples=continuation_samples,
        stop_urls=stop_urls,
        fetch_next_page=fetch_next_page,
    )

    if spec.content.replaceRegex and isinstance(data.get("body"), str) and data["body"]:
        cleaned_body, rep_err_code, rep_err_msg = apply_content_replace_regex(
            data["body"], spec.content.replaceRegex
        )
        if rep_err_code is not None:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code=rep_err_code,
                    message=rep_err_msg or "Failed to apply content.replaceRegex.",
                    fieldPath="content.replaceRegex",
                )
            )
            data["body"] = None
        elif not cleaned_body:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="REGEX_EMPTY_RESULT",
                    message="content.replaceRegex produced an empty chapter body.",
                    fieldPath="content.replaceRegex",
                )
            )
            data["body"] = None
        else:
            data["body"] = cleaned_body

    has_errors = any(d.severity == "error" for d in diagnostics)
    return StageTestResult(
        stage="content",
        ok=not has_errors,
        matchCount=1 if data.get("body") else 0,
        missingFields=missing_fields,
        extracted=data,
        diagnostics=diagnostics,
        sampleSummary=sample.summary(),
        pagination=pagination_report,
    )


def _extract_single_toc_page(
    *,
    spec: SourceSpec,
    sample: PageSample,
    doc: _StageDocument,
    allowed_origin: str,
    diagnostics: list[Diagnostic],
    missing_fields: list[str],
    empty_code: str = "EMPTY_LIST_MATCH",
    empty_msg: str = "TOC listSelector matched 0 chapters.",
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Extract chapter rows from a single TOC page document."""
    list_rt = spec.toc.effective_list_rule_type()
    try:
        items, _item_paths, list_err_code, list_err_msg = select_list_items(
            doc.root_for(list_rt),
            list_rule_type=list_rt,
            list_selector=spec.toc.listSelector,
        )
    except SelectorValidationError as exc:
        list_err_code = exc.code
        list_err_msg = exc.message
        items = []
    if list_err_code is not None:
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code=list_err_code,
                message=list_err_msg or "Invalid toc.listSelector.",
                fieldPath="toc.listSelector",
            )
        )
        return [], False, False
    if not items:
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code=empty_code,
                message=empty_msg,
                fieldPath="toc.listSelector",
            )
        )
        if "toc.listSelector" not in missing_fields:
            missing_fields.append("toc.listSelector")
        return [], False, False

    chapters: list[dict[str, Any]] = []
    abort_toc = False
    for idx, item in enumerate(items):
        chapter: dict[str, Any] = {}
        for field_name, is_url in (("title", False), ("chapterUrl", True)):
            rule = getattr(spec.toc, field_name)
            res = _extract_spec_field(
                item,
                rule,
                base_page_url=sample.pageUrl,
                allowed_origin=allowed_origin,
                is_url=is_url,
                required=True,
            )
            fp = f"toc.{field_name}"
            val = _record_field_extraction(
                res,
                fp=fp,
                required=True,
                diagnostics=diagnostics,
                missing_fields=missing_fields,
                empty_msg=f"Required field '{fp}' extracted empty on chapter {idx}.",
            )
            chapter[field_name] = val
            if res.error_code in ("RULE_BUDGET_EXCEEDED", "XPATH_EVAL_ERROR"):
                abort_toc = True
                break
        chapters.append(chapter)
        if abort_toc:
            break
    return chapters, True, abort_toc


def _dedup_toc_chapters(
    raw_chapters: list[dict[str, Any]],
    seen_chapter_urls: set[str],
    merged_chapters: list[dict[str, Any]],
) -> tuple[int, int]:
    """Append unseen chapters to merged_chapters, deduplicating by normalized chapterUrl."""
    added = 0
    dups = 0
    for row in raw_chapters:
        raw_url = row.get("chapterUrl")
        if isinstance(raw_url, str) and raw_url.strip():
            norm_url = _normalize_url_for_compare(raw_url)
            if norm_url in seen_chapter_urls:
                dups += 1
                continue
            seen_chapter_urls.add(norm_url)
        merged_chapters.append(row)
        added += 1
    return added, dups


def _inspect_toc_next_page(
    *,
    spec: SourceSpec,
    doc: _StageDocument,
    sample: PageSample,
    allowed_origin: str,
    seen_chapter_urls: set[str],
) -> tuple[str | None, str | None, str | None]:
    """Extract and validate toc.nextPageUrl on a single TOC page.

    Returns (raw_next_url, norm_next_url, error_message).
    """
    next_rule = spec.toc.nextPageUrl
    if next_rule is None:
        return None, None, None
    next_link = _extract_spec_field(
        doc.root_for(next_rule.effective_rule_type()),
        next_rule,
        base_page_url=sample.pageUrl,
        allowed_origin=allowed_origin,
        is_url=True,
        required=False,
    )
    page_url = _normalize_url_for_compare(sample.pageUrl)
    next_url = _normalize_url_for_compare(next_link.value) if next_link.value else None
    if next_link.match_count > 1 or next_link.error_code or next_url == page_url or (next_url and next_url in seen_chapter_urls):
        return (
            next_link.value,
            next_url,
            "目录下一页须唯一、同源，并指向其他目录页。请排除当前页、上一页和章节链接。",
        )
    return next_link.value, next_url, None


def _execute_toc_stage(
    *,
    spec: SourceSpec,
    sample: PageSample,
    first_doc: _StageDocument,
    allowed_origin: str,
    diagnostics: list[Diagnostic],
    missing_fields: list[str],
    continuation_samples: list[PageSample] | None,
    fetch_next_page: Callable[[str], PageSample] | None,
) -> tuple[list[dict[str, Any]], TocPaginationReport | None]:
    p1_raw, p1_matched, abort_toc = _extract_single_toc_page(
        spec=spec,
        sample=sample,
        doc=first_doc,
        allowed_origin=allowed_origin,
        diagnostics=diagnostics,
        missing_fields=missing_fields,
    )
    next_rule = spec.toc.nextPageUrl
    if next_rule is None and not continuation_samples:
        return p1_raw, None

    if not p1_matched or abort_toc:
        return p1_raw, TocPaginationReport(
            configured=next_rule is not None,
            maxPages=MAX_TOC_MAX_PAGES if next_rule is not None else None,
            pagesMerged=0,
            totalRawChapters=len(p1_raw),
            totalUniqueChapters=len(p1_raw),
            duplicateChaptersRemoved=0,
            firstPagePassed=False,
            fullTocVerified=False,
            verificationScope="FAILED",
            stopReason="EMPTY_CONTINUATION_LIST" if not p1_matched else "INVALID_NEXT_URL",
            pages=[
                TocPageTrace(
                    pageIndex=1,
                    pageUrl=sample.pageUrl,
                    requestedUrl=sample.requestedUrl,
                    sha256=sample.sha256,
                    byteSize=sample.byteSize,
                    rawChapterCount=len(p1_raw),
                    addedChapterCount=len(p1_raw),
                    status="failed",
                    stopReason="EMPTY_CONTINUATION_LIST" if not p1_matched else "INVALID_NEXT_URL",
                )
            ],
        )

    merged_chapters: list[dict[str, Any]] = []
    seen_chapter_urls: set[str] = set()
    p1_added, p1_dups = _dedup_toc_chapters(p1_raw, seen_chapter_urls, merged_chapters)
    total_raw = len(p1_raw)
    total_dups = p1_dups

    if next_rule is None:
        unconsumed = [cs.pageUrl for cs in (continuation_samples or [])]
        msg = (
            f"未配置目录翻页规则 (toc.nextPageUrl)，无法合并 {len(unconsumed)} 份目录续页样本: "
            f"{', '.join(unconsumed)}。"
        )
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="TOC_PAGINATION_UNCONSUMED_CONTINUATIONS",
                message=msg,
                fieldPath="toc.nextPageUrl",
            )
        )
        return merged_chapters, TocPaginationReport(
            configured=False,
            maxPages=None,
            pagesMerged=1,
            totalRawChapters=total_raw,
            totalUniqueChapters=len(merged_chapters),
            duplicateChaptersRemoved=total_dups,
            firstPagePassed=True,
            fullTocVerified=False,
            verificationScope="FAILED",
            stopReason="UNCONSUMED_CONTINUATIONS",
            unconsumedUrls=unconsumed,
            pages=[
                TocPageTrace(
                    pageIndex=1,
                    pageUrl=sample.pageUrl,
                    requestedUrl=sample.requestedUrl,
                    sha256=sample.sha256,
                    byteSize=sample.byteSize,
                    rawChapterCount=len(p1_raw),
                    addedChapterCount=p1_added,
                    duplicateChapterCount=p1_dups,
                    status="failed",
                    stopReason="UNCONSUMED_CONTINUATIONS",
                    errorCode="TOC_PAGINATION_UNCONSUMED_CONTINUATIONS",
                    errorMessage=msg,
                )
            ],
        )

    p1_next_raw, p1_next_norm, p1_next_err = _inspect_toc_next_page(
        spec=spec,
        doc=first_doc,
        sample=sample,
        allowed_origin=allowed_origin,
        seen_chapter_urls=seen_chapter_urls,
    )
    if p1_next_err is not None:
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="INVALID_TOC_NEXT_PAGE_LINK",
                message=p1_next_err,
                fieldPath="toc.nextPageUrl",
            )
        )
        return merged_chapters, TocPaginationReport(
            configured=True,
            maxPages=MAX_TOC_MAX_PAGES,
            pagesMerged=1,
            totalRawChapters=total_raw,
            totalUniqueChapters=len(merged_chapters),
            duplicateChaptersRemoved=total_dups,
            firstPagePassed=True,
            fullTocVerified=False,
            verificationScope="FAILED",
            stopReason="INVALID_NEXT_URL",
            pages=[
                TocPageTrace(
                    pageIndex=1,
                    pageUrl=sample.pageUrl,
                    requestedUrl=sample.requestedUrl,
                    sha256=sample.sha256,
                    byteSize=sample.byteSize,
                    rawChapterCount=len(p1_raw),
                    addedChapterCount=p1_added,
                    duplicateChapterCount=p1_dups,
                    nextPageUrl=p1_next_raw,
                    status="failed",
                    stopReason="INVALID_NEXT_URL",
                    errorCode="INVALID_TOC_NEXT_PAGE_LINK",
                    errorMessage=p1_next_err,
                )
            ],
        )

    traces: list[TocPageTrace] = [
        TocPageTrace(
            pageIndex=1,
            pageUrl=sample.pageUrl,
            requestedUrl=sample.requestedUrl,
            sha256=sample.sha256,
            byteSize=sample.byteSize,
            rawChapterCount=len(p1_raw),
            addedChapterCount=p1_added,
            duplicateChapterCount=p1_dups,
            nextPageUrl=p1_next_raw,
            status="merged",
        )
    ]

    if not p1_next_norm:
        if continuation_samples:
            unconsumed = [cs.pageUrl for cs in continuation_samples]
            msg = (
                "目录第 1 页未匹配到下一页链接，导致 "
                f"{len(unconsumed)} 份已绑定目录续页未被使用: {', '.join(unconsumed)}。"
            )
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="TOC_PAGINATION_UNCONSUMED_CONTINUATIONS",
                    message=msg,
                    fieldPath="toc.nextPageUrl",
                )
            )
            traces[0].status = "failed"
            traces[0].stopReason = "UNCONSUMED_CONTINUATIONS"
            traces[0].errorCode = "TOC_PAGINATION_UNCONSUMED_CONTINUATIONS"
            traces[0].errorMessage = msg
            return merged_chapters, TocPaginationReport(
                configured=True,
                maxPages=MAX_TOC_MAX_PAGES,
                pagesMerged=1,
                totalRawChapters=total_raw,
                totalUniqueChapters=len(merged_chapters),
                duplicateChaptersRemoved=total_dups,
                firstPagePassed=True,
                fullTocVerified=False,
                verificationScope="FAILED",
                stopReason="UNCONSUMED_CONTINUATIONS",
                unconsumedUrls=unconsumed,
                pages=traces,
            )
        return merged_chapters, TocPaginationReport(
            configured=True,
            maxPages=MAX_TOC_MAX_PAGES,
            pagesMerged=1,
            totalRawChapters=total_raw,
            totalUniqueChapters=len(merged_chapters),
            duplicateChaptersRemoved=total_dups,
            firstPagePassed=True,
            fullTocVerified=True,
            verificationScope="SINGLE_PAGE_SAMPLE",
            stopReason="FIRST_PAGE_NO_NEXT_LINK",
            pages=traces,
        )

    if not continuation_samples and fetch_next_page is None:
        diagnostics.append(
            Diagnostic(
                severity="warning",
                category="runtime",
                code="TOC_NEXT_PAGE_NOT_REPLAYED",
                message="样本包含目录下一页。此次联测只验证了当前目录页。",
                fieldPath="toc.nextPageUrl",
            )
        )
        traces.append(
            TocPageTrace(
                pageIndex=2,
                pageUrl=p1_next_raw or p1_next_norm,
                status="missing",
                stopReason="MISSING_NEXT_PAGE",
            )
        )
        return merged_chapters, TocPaginationReport(
            configured=True,
            maxPages=MAX_TOC_MAX_PAGES,
            pagesMerged=1,
            totalRawChapters=total_raw,
            totalUniqueChapters=len(merged_chapters),
            duplicateChaptersRemoved=total_dups,
            firstPagePassed=True,
            fullTocVerified=False,
            verificationScope="MULTI_PAGE_PENDING",
            stopReason="FIRST_PAGE_ONLY",
            missingNextUrl=p1_next_raw or p1_next_norm,
            pages=traces,
        )

    visited_page_urls: set[str] = {_normalize_url_for_compare(sample.pageUrl)}
    if sample.requestedUrl:
        visited_page_urls.add(_normalize_url_for_compare(sample.requestedUrl))

    cont_by_exact: dict[str, tuple[int, PageSample]] = {}
    cont_by_norm: dict[str, tuple[int, PageSample]] = {}
    for idx, cs in enumerate(continuation_samples or []):
        cont_by_exact.setdefault(cs.pageUrl, (idx, cs))
        cont_by_norm.setdefault(_normalize_url_for_compare(cs.pageUrl), (idx, cs))
        if cs.requestedUrl:
            cont_by_exact.setdefault(cs.requestedUrl, (idx, cs))
            cont_by_norm.setdefault(_normalize_url_for_compare(cs.requestedUrl), (idx, cs))
    consumed_indices: set[int] = set()

    pages_merged = 1
    next_url: str | None = p1_next_raw or p1_next_norm
    stop_reason: TocPaginationStopReason = "NO_NEXT_LINK"
    missing_next_url: str | None = None
    unconsumed_urls: list[str] = []
    full_toc_verified = False
    verification_scope: TocVerificationScope = "MULTI_PAGE_VERIFIED"

    while next_url:
        norm_next = _normalize_url_for_compare(next_url)
        if norm_next in visited_page_urls:
            msg = f"目录下一页链接 '{next_url}' 指回已访问过的目录页，形成循环。"
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="TOC_PAGINATION_CYCLE_DETECTED",
                    message=msg,
                    fieldPath="toc.nextPageUrl",
                )
            )
            stop_reason = "CYCLE_DETECTED"
            verification_scope = "FAILED"
            traces.append(
                TocPageTrace(
                    pageIndex=pages_merged + 1,
                    pageUrl=next_url,
                    status="failed",
                    stopReason="CYCLE_DETECTED",
                    errorCode="TOC_PAGINATION_CYCLE_DETECTED",
                    errorMessage=msg,
                )
            )
            break

        if pages_merged >= MAX_TOC_MAX_PAGES:
            msg = f"目录翻页超出最大页数限制 ({MAX_TOC_MAX_PAGES})：'{next_url}'。"
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="TOC_PAGINATION_MAX_PAGES_EXCEEDED",
                    message=msg,
                    fieldPath="toc.nextPageUrl",
                )
            )
            stop_reason = "MAX_PAGES_EXCEEDED"
            verification_scope = "FAILED"
            traces.append(
                TocPageTrace(
                    pageIndex=pages_merged + 1,
                    pageUrl=next_url,
                    status="failed",
                    stopReason="MAX_PAGES_EXCEEDED",
                    errorCode="TOC_PAGINATION_MAX_PAGES_EXCEEDED",
                    errorMessage=msg,
                )
            )
            break

        matched_entry = cont_by_exact.get(next_url) or cont_by_norm.get(norm_next)
        cs_idx: int | None = matched_entry[0] if matched_entry is not None else None
        next_sample: PageSample | None = matched_entry[1] if matched_entry is not None else None
        if next_sample is None and fetch_next_page is not None:
            try:
                next_sample = fetch_next_page(next_url)
            except Exception as exc:
                msg = f"采集目录续页 '{next_url}' 失败: {exc}"
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="runtime",
                        code="TOC_PAGINATION_FETCH_FAILED",
                        message=msg,
                        fieldPath="toc.nextPageUrl",
                    )
                )
                stop_reason = "FETCH_FAILED"
                verification_scope = "FAILED"
                traces.append(
                    TocPageTrace(
                        pageIndex=pages_merged + 1,
                        pageUrl=next_url,
                        status="failed",
                        stopReason="FETCH_FAILED",
                        errorCode="TOC_PAGINATION_FETCH_FAILED",
                        errorMessage=msg,
                    )
                )
                break

        if next_sample is None:
            diagnostics.append(
                Diagnostic(
                    severity="warning",
                    category="runtime",
                    code="TOC_NEXT_PAGE_NOT_REPLAYED",
                    message=f"目录下一页 '{next_url}' 尚未采集，此次联测只验证了前 {pages_merged} 页目录。",
                    fieldPath="toc.nextPageUrl",
                )
            )
            stop_reason = "MISSING_NEXT_PAGE"
            missing_next_url = next_url
            verification_scope = "MULTI_PAGE_PENDING"
            traces.append(
                TocPageTrace(
                    pageIndex=pages_merged + 1,
                    pageUrl=next_url,
                    status="missing",
                    stopReason="MISSING_NEXT_PAGE",
                )
            )
            break

        if cs_idx is not None:
            consumed_indices.add(cs_idx)

        cont_origin, cont_err_code, cont_err_msg = parse_http_url_origin(next_sample.pageUrl)
        if cont_err_code is not None or cont_origin != allowed_origin:
            err_code = cont_err_code or "CROSS_ORIGIN_SAMPLE"
            err_msg = cont_err_msg or (
                f"目录续页 '{next_sample.pageUrl}' 来源 '{cont_origin}' 与 baseUrl '{allowed_origin}' 不一致。"
            )
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="semantic",
                    code=err_code,
                    message=err_msg,
                    fieldPath="toc.nextPageUrl",
                )
            )
            stop_reason = "INVALID_NEXT_URL"
            verification_scope = "FAILED"
            traces.append(
                TocPageTrace(
                    pageIndex=pages_merged + 1,
                    pageUrl=next_sample.pageUrl,
                    requestedUrl=next_sample.requestedUrl,
                    sha256=next_sample.sha256,
                    byteSize=next_sample.byteSize,
                    status="failed",
                    stopReason="INVALID_NEXT_URL",
                    errorCode=err_code,
                    errorMessage=err_msg,
                )
            )
            break

        cont_doc = _prepare_stage_document(spec, "toc", next_sample, diagnostics)
        if cont_doc is None:
            stop_reason = "EMPTY_CONTINUATION_LIST"
            verification_scope = "FAILED"
            traces.append(
                TocPageTrace(
                    pageIndex=pages_merged + 1,
                    pageUrl=next_sample.pageUrl,
                    requestedUrl=next_sample.requestedUrl,
                    sha256=next_sample.sha256,
                    byteSize=next_sample.byteSize,
                    status="failed",
                    stopReason="EMPTY_CONTINUATION_LIST",
                )
            )
            break

        page_raw, page_matched, page_aborted = _extract_single_toc_page(
            spec=spec,
            sample=next_sample,
            doc=cont_doc,
            allowed_origin=allowed_origin,
            diagnostics=diagnostics,
            missing_fields=missing_fields,
            empty_code="TOC_EMPTY_CONTINUATION_LIST",
            empty_msg=f"目录第 {pages_merged + 1} 页未匹配到任何章节。",
        )
        if not page_matched or page_aborted:
            stop_reason = "EMPTY_CONTINUATION_LIST"
            verification_scope = "FAILED"
            traces.append(
                TocPageTrace(
                    pageIndex=pages_merged + 1,
                    pageUrl=next_sample.pageUrl,
                    requestedUrl=next_sample.requestedUrl,
                    sha256=next_sample.sha256,
                    byteSize=next_sample.byteSize,
                    rawChapterCount=len(page_raw),
                    status="failed",
                    stopReason="EMPTY_CONTINUATION_LIST",
                    errorCode="TOC_EMPTY_CONTINUATION_LIST",
                )
            )
            break

        added_cnt, dup_cnt = _dedup_toc_chapters(page_raw, seen_chapter_urls, merged_chapters)
        total_raw += len(page_raw)
        total_dups += dup_cnt
        if added_cnt == 0:
            msg = f"目录第 {pages_merged + 1} 页 '{next_sample.pageUrl}' 全部 {len(page_raw)} 章均已存在于前序目录页中。"
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="TOC_PAGINATION_DUPLICATE_PAGE",
                    message=msg,
                    fieldPath="toc.nextPageUrl",
                )
            )
            stop_reason = "DUPLICATE_PAGE"
            verification_scope = "FAILED"
            traces.append(
                TocPageTrace(
                    pageIndex=pages_merged + 1,
                    pageUrl=next_sample.pageUrl,
                    requestedUrl=next_sample.requestedUrl,
                    sha256=next_sample.sha256,
                    byteSize=next_sample.byteSize,
                    rawChapterCount=len(page_raw),
                    addedChapterCount=0,
                    duplicateChapterCount=dup_cnt,
                    status="failed",
                    stopReason="DUPLICATE_PAGE",
                    errorCode="TOC_PAGINATION_DUPLICATE_PAGE",
                    errorMessage=msg,
                )
            )
            break

        visited_page_urls.add(_normalize_url_for_compare(next_sample.pageUrl))
        if next_sample.requestedUrl:
            visited_page_urls.add(_normalize_url_for_compare(next_sample.requestedUrl))
        pages_merged += 1

        next_raw, next_norm, next_err = _inspect_toc_next_page(
            spec=spec,
            doc=cont_doc,
            sample=next_sample,
            allowed_origin=allowed_origin,
            seen_chapter_urls=seen_chapter_urls,
        )
        if next_err is not None:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="INVALID_TOC_NEXT_PAGE_LINK",
                    message=next_err,
                    fieldPath="toc.nextPageUrl",
                )
            )
            stop_reason = "INVALID_NEXT_URL"
            verification_scope = "FAILED"
            traces.append(
                TocPageTrace(
                    pageIndex=pages_merged,
                    pageUrl=next_sample.pageUrl,
                    requestedUrl=next_sample.requestedUrl,
                    sha256=next_sample.sha256,
                    byteSize=next_sample.byteSize,
                    rawChapterCount=len(page_raw),
                    addedChapterCount=added_cnt,
                    duplicateChapterCount=dup_cnt,
                    nextPageUrl=next_raw,
                    status="failed",
                    stopReason="INVALID_NEXT_URL",
                    errorCode="INVALID_TOC_NEXT_PAGE_LINK",
                    errorMessage=next_err,
                )
            )
            break

        traces.append(
            TocPageTrace(
                pageIndex=pages_merged,
                pageUrl=next_sample.pageUrl,
                requestedUrl=next_sample.requestedUrl,
                sha256=next_sample.sha256,
                byteSize=next_sample.byteSize,
                rawChapterCount=len(page_raw),
                addedChapterCount=added_cnt,
                duplicateChapterCount=dup_cnt,
                nextPageUrl=next_raw,
                status="merged",
            )
        )
        if not next_norm:
            stop_reason = "NO_NEXT_LINK"
            full_toc_verified = True
            verification_scope = "MULTI_PAGE_VERIFIED" if pages_merged >= 2 else "SINGLE_PAGE_SAMPLE"
            break
        next_url = next_raw or next_norm

    if full_toc_verified and continuation_samples:
        unconsumed_urls = [
            cs.pageUrl for idx, cs in enumerate(continuation_samples) if idx not in consumed_indices
        ]
        if unconsumed_urls:
            msg = f"有 {len(unconsumed_urls)} 份目录续页样本未被翻页链消费: {', '.join(unconsumed_urls)}。"
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="TOC_PAGINATION_UNCONSUMED_CONTINUATIONS",
                    message=msg,
                    fieldPath="toc.nextPageUrl",
                )
            )
            stop_reason = "UNCONSUMED_CONTINUATIONS"
            verification_scope = "FAILED"
            full_toc_verified = False

    first_page_ok = bool(p1_added > 0) and not any(d.severity == "error" for d in diagnostics)
    return merged_chapters, TocPaginationReport(
        configured=True,
        maxPages=MAX_TOC_MAX_PAGES,
        pagesMerged=pages_merged,
        totalRawChapters=total_raw,
        totalUniqueChapters=len(merged_chapters),
        duplicateChaptersRemoved=total_dups,
        firstPagePassed=first_page_ok or pages_merged >= 1,
        fullTocVerified=full_toc_verified,
        verificationScope=verification_scope,
        stopReason=stop_reason,
        missingNextUrl=missing_next_url,
        unconsumedUrls=unconsumed_urls,
        pages=traces,
    )


def _execute_content_pagination(
    *,
    spec: SourceSpec,
    sample: PageSample,
    first_doc: _StageDocument,
    data: dict[str, Any],
    allowed_origin: str,
    diagnostics: list[Diagnostic],
    continuation_samples: list[PageSample] | None,
    stop_urls: set[str] | None,
    fetch_next_page: Callable[[str], PageSample] | None,
) -> ContentPaginationReport:
    page1_body: str = data.get("body") or ""
    pagination_rule = spec.content.pagination
    if pagination_rule is None:
        first_ok = bool(page1_body) and not any(d.severity == "error" for d in diagnostics)
        return ContentPaginationReport(
            configured=False,
            maxPages=None,
            pagesMerged=1 if page1_body else 0,
            firstPagePassed=first_ok,
            fullChapterVerified=False,
            verificationScope="FIRST_PAGE_SAMPLE" if first_ok else "FAILED",
            stopReason="SINGLE_PAGE",
            pages=[
                ContentPageTrace(
                    pageIndex=1,
                    pageUrl=sample.pageUrl,
                    sha256=sample.sha256,
                    byteSize=sample.byteSize,
                    bodyCharacters=len(page1_body),
                    bodyPreview=page1_body[:160],
                    status="merged" if page1_body else "failed",
                    errorCode=None if page1_body else "MISSING_REQUIRED_FIELD",
                    errorMessage=None if page1_body else "Required field 'content.body' extracted empty.",
                )
            ],
        )

    if not page1_body:
        return ContentPaginationReport(
            configured=True,
            maxPages=pagination_rule.maxPages,
            pagesMerged=0,
            firstPagePassed=False,
            fullChapterVerified=False,
            verificationScope="FAILED",
            stopReason="EMPTY_CONTINUATION_BODY",
            pages=[
                ContentPageTrace(
                    pageIndex=1,
                    pageUrl=sample.pageUrl,
                    requestedUrl=sample.requestedUrl,
                    sha256=sample.sha256,
                    byteSize=sample.byteSize,
                    bodyCharacters=0,
                    bodyPreview="",
                    status="failed",
                    stopReason="EMPTY_CONTINUATION_BODY",
                    errorCode="MISSING_REQUIRED_FIELD",
                    errorMessage="Required field 'content.body' extracted empty on page 1.",
                )
            ],
        )

    next_rule = pagination_rule.nextPageUrl
    first_urls, first_raw_cnt, first_err_code, first_err_msg = _inspect_next_page_urls(
        first_doc.root_for(next_rule.effective_rule_type()),
        next_rule=next_rule,
        base_page_url=sample.pageUrl,
        allowed_origin=allowed_origin,
        diagnostics=diagnostics,
    )
    if first_err_code is not None:
        return ContentPaginationReport(
            configured=True,
            maxPages=pagination_rule.maxPages,
            pagesMerged=1,
            firstPagePassed=True,
            fullChapterVerified=False,
            verificationScope="FAILED",
            stopReason="INVALID_NEXT_URL",
            stoppedAtUrl=None,
            pages=[
                ContentPageTrace(
                    pageIndex=1,
                    pageUrl=sample.pageUrl,
                    requestedUrl=sample.requestedUrl,
                    sha256=sample.sha256,
                    byteSize=sample.byteSize,
                    bodyCharacters=len(page1_body),
                    bodyPreview=page1_body[:160],
                    matchedNextUrls=first_urls,
                    status="failed",
                    stopReason="INVALID_NEXT_URL",
                    errorCode=first_err_code,
                    errorMessage=first_err_msg,
                )
            ],
        )

    if len(first_urls) > 1:
        msg = (
            f"content.pagination.nextPageUrl matched {len(first_urls)} distinct URLs on page 1 "
            f"({', '.join(first_urls)}); selector must match at most 1 continuation URL because Legado "
            "switches to concurrent batch mode without checking nextChapterUrl when multiple URLs match."
        )
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="PAGINATION_AMBIGUOUS_NEXT_URL",
                message=msg,
                fieldPath="content.pagination.nextPageUrl",
            )
        )
        return ContentPaginationReport(
            configured=True,
            maxPages=pagination_rule.maxPages,
            pagesMerged=1,
            firstPagePassed=True,
            fullChapterVerified=False,
            verificationScope="FAILED",
            stopReason="AMBIGUOUS_NEXT_URL",
            pages=[
                ContentPageTrace(
                    pageIndex=1,
                    pageUrl=sample.pageUrl,
                    requestedUrl=sample.requestedUrl,
                    sha256=sample.sha256,
                    byteSize=sample.byteSize,
                    bodyCharacters=len(page1_body),
                    bodyPreview=page1_body[:160],
                    nextPageUrl=first_urls[0],
                    matchedNextUrls=first_urls,
                    status="failed",
                    stopReason="AMBIGUOUS_NEXT_URL",
                    errorCode="PAGINATION_AMBIGUOUS_NEXT_URL",
                    errorMessage=msg,
                )
            ],
        )

    next_url: str | None = first_urls[0] if first_urls else None
    traces: list[ContentPageTrace] = [
        ContentPageTrace(
            pageIndex=1,
            pageUrl=sample.pageUrl,
            requestedUrl=sample.requestedUrl,
            sha256=sample.sha256,
            byteSize=sample.byteSize,
            bodyCharacters=len(page1_body),
            bodyPreview=page1_body[:160],
            nextPageUrl=next_url,
            matchedNextUrls=first_urls,
            status="merged",
        )
    ]

    if not next_url:
        if continuation_samples:
            unconsumed = [cs.pageUrl for cs in continuation_samples]
            msg = (
                "Pagination selector matched 0 links on page 1, leaving "
                f"{len(unconsumed)} bound continuation sample(s) unconsumed: {', '.join(unconsumed)}."
            )
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="PAGINATION_UNCONSUMED_CONTINUATIONS",
                    message=msg,
                    fieldPath="content.pagination.nextPageUrl",
                )
            )
            traces[0].status = "failed"
            traces[0].stopReason = "UNCONSUMED_CONTINUATIONS"
            traces[0].errorCode = "PAGINATION_UNCONSUMED_CONTINUATIONS"
            traces[0].errorMessage = msg
            return ContentPaginationReport(
                configured=True,
                maxPages=pagination_rule.maxPages,
                pagesMerged=1,
                firstPagePassed=True,
                fullChapterVerified=False,
                verificationScope="FAILED",
                stopReason="UNCONSUMED_CONTINUATIONS",
                unconsumedUrls=unconsumed,
                pages=traces,
            )

        msg = (
            "整章待验证：已配置正文续页规则，但首屏正文页未命中任何续页链接（零命中），"
            "无法确认整章是否完整；若为单页站请清除 pagination 规则。"
        )
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="PAGINATION_NEXT_LINK_NOT_FOUND",
                message=msg,
                fieldPath="content.pagination.nextPageUrl",
            )
        )
        traces[0].stopReason = "FIRST_PAGE_NO_NEXT_LINK"
        traces[0].errorCode = "PAGINATION_NEXT_LINK_NOT_FOUND"
        traces[0].errorMessage = msg
        return ContentPaginationReport(
            configured=True,
            maxPages=pagination_rule.maxPages,
            pagesMerged=1,
            firstPagePassed=True,
            fullChapterVerified=False,
            verificationScope="FULL_CHAPTER_PENDING",
            stopReason="FIRST_PAGE_NO_NEXT_LINK",
            pages=traces,
        )

    merged_bodies: list[str] = [page1_body]
    continuation_bodies: list[str] = []
    visited_urls: set[str] = {_normalize_url_for_compare(sample.pageUrl)}
    if sample.requestedUrl:
        visited_urls.add(_normalize_url_for_compare(sample.requestedUrl))
    seen_bodies: set[str] = {_normalize_body_for_dedup(page1_body)}
    normalized_stop_urls: set[str] = {_normalize_url_for_compare(u) for u in (stop_urls or set()) if u}

    cont_by_exact: dict[str, tuple[int, PageSample]] = {}
    cont_by_norm: dict[str, tuple[int, PageSample]] = {}
    for idx, cs in enumerate(continuation_samples or []):
        cont_by_exact.setdefault(cs.pageUrl, (idx, cs))
        cont_by_norm.setdefault(_normalize_url_for_compare(cs.pageUrl), (idx, cs))
        if cs.requestedUrl:
            cont_by_exact.setdefault(cs.requestedUrl, (idx, cs))
            cont_by_norm.setdefault(_normalize_url_for_compare(cs.requestedUrl), (idx, cs))
    consumed_indices: set[int] = set()

    stop_reason: PaginationStopReason = "NO_NEXT_LINK"
    stopped_at_url: str | None = None
    missing_next_url: str | None = None
    unconsumed_urls: list[str] = []
    full_chapter_verified = False

    while next_url:
        norm_next = _normalize_url_for_compare(next_url)
        if norm_next in normalized_stop_urls:
            stop_reason = "NEXT_CHAPTER_BOUNDARY"
            stopped_at_url = next_url
            full_chapter_verified = True
            traces.append(
                ContentPageTrace(
                    pageIndex=len(merged_bodies) + 1,
                    pageUrl=next_url,
                    status="stopped",
                    stopReason="NEXT_CHAPTER_BOUNDARY",
                )
            )
            break

        if norm_next in visited_urls:
            msg = f"Pagination link '{next_url}' forms a cycle back to an already visited chapter page."
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="PAGINATION_CYCLE_DETECTED",
                    message=msg,
                    fieldPath="content.pagination.nextPageUrl",
                )
            )
            stop_reason = "CYCLE_DETECTED"
            stopped_at_url = next_url
            traces.append(
                ContentPageTrace(
                    pageIndex=len(merged_bodies) + 1,
                    pageUrl=next_url,
                    status="failed",
                    stopReason="CYCLE_DETECTED",
                    errorCode="PAGINATION_CYCLE_DETECTED",
                    errorMessage=msg,
                )
            )
            break

        if len(merged_bodies) >= pagination_rule.maxPages:
            msg = f"Chapter pagination exceeded maxPages limit ({pagination_rule.maxPages}) at '{next_url}'."
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="PAGINATION_MAX_PAGES_EXCEEDED",
                    message=msg,
                    fieldPath="content.pagination.maxPages",
                )
            )
            stop_reason = "MAX_PAGES_EXCEEDED"
            stopped_at_url = next_url
            traces.append(
                ContentPageTrace(
                    pageIndex=len(merged_bodies) + 1,
                    pageUrl=next_url,
                    status="failed",
                    stopReason="MAX_PAGES_EXCEEDED",
                    errorCode="PAGINATION_MAX_PAGES_EXCEEDED",
                    errorMessage=msg,
                )
            )
            break

        matched_entry = cont_by_exact.get(next_url) or cont_by_norm.get(norm_next)
        cs_idx: int | None = matched_entry[0] if matched_entry is not None else None
        next_sample: PageSample | None = matched_entry[1] if matched_entry is not None else None
        if next_sample is None and fetch_next_page is not None:
            try:
                next_sample = fetch_next_page(next_url)
            except Exception as exc:
                msg = f"Failed to fetch continuation page '{next_url}': {exc}"
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="runtime",
                        code="PAGINATION_FETCH_FAILED",
                        message=msg,
                        fieldPath="content.pagination.nextPageUrl",
                    )
                )
                stop_reason = "FETCH_FAILED"
                missing_next_url = next_url
                traces.append(
                    ContentPageTrace(
                        pageIndex=len(merged_bodies) + 1,
                        pageUrl=next_url,
                        status="failed",
                        stopReason="FETCH_FAILED",
                        errorCode="PAGINATION_FETCH_FAILED",
                        errorMessage=msg,
                    )
                )
                break

        if next_sample is None:
            if len(merged_bodies) == 1 and not continuation_samples:
                msg = (
                    f"整章待验证：已配置正文续页规则并提取到续页链接 '{next_url}'，"
                    "但仅提供首份正文样本，尚未提供或采集续页样本。"
                )
                err_code = "PAGINATION_CONTINUATION_UNVERIFIED"
                stop_reason = "FIRST_PAGE_ONLY"
            else:
                msg = f"Missing continuation sample for nextPageUrl '{next_url}'."
                err_code = "PAGINATION_MISSING_PAGE"
                stop_reason = "MISSING_NEXT_PAGE"
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code=err_code,
                    message=msg,
                    fieldPath="content.pagination.nextPageUrl",
                )
            )
            missing_next_url = next_url
            traces.append(
                ContentPageTrace(
                    pageIndex=len(merged_bodies) + 1,
                    pageUrl=next_url,
                    status="missing",
                    stopReason=stop_reason,
                    errorCode=err_code,
                    errorMessage=msg,
                )
            )
            break

        if cs_idx is not None:
            consumed_indices.add(cs_idx)

        norm_actual = _normalize_url_for_compare(next_sample.pageUrl)
        trace_req_url = next_url if norm_actual != norm_next else next_sample.requestedUrl

        next_origin, next_url_err, next_url_msg = parse_http_url_origin(next_sample.pageUrl)
        if next_url_err is not None or next_origin != allowed_origin:
            err_code = next_url_err or "CROSS_ORIGIN_SAMPLE"
            err_msg = next_url_msg or (
                f"Continuation sample pageUrl origin '{next_origin}' does not match allowed origin '{allowed_origin}'."
            )
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="semantic",
                    code=err_code,
                    message=err_msg,
                    fieldPath="content.pagination.nextPageUrl",
                )
            )
            stop_reason = "INVALID_NEXT_URL"
            stopped_at_url = next_sample.pageUrl
            traces.append(
                ContentPageTrace(
                    pageIndex=len(merged_bodies) + 1,
                    pageUrl=next_sample.pageUrl,
                    requestedUrl=trace_req_url,
                    sha256=next_sample.sha256,
                    byteSize=next_sample.byteSize,
                    status="failed",
                    stopReason="INVALID_NEXT_URL",
                    errorCode=err_code,
                    errorMessage=err_msg,
                )
            )
            break

        if norm_actual in normalized_stop_urls:
            stop_reason = "NEXT_CHAPTER_BOUNDARY"
            stopped_at_url = next_sample.pageUrl
            full_chapter_verified = True
            traces.append(
                ContentPageTrace(
                    pageIndex=len(merged_bodies) + 1,
                    pageUrl=next_sample.pageUrl,
                    requestedUrl=trace_req_url,
                    sha256=next_sample.sha256,
                    byteSize=next_sample.byteSize,
                    status="stopped",
                    stopReason="NEXT_CHAPTER_BOUNDARY",
                )
            )
            break

        if norm_actual in visited_urls:
            msg = f"Continuation page '{next_sample.pageUrl}' redirects or resolves to an already visited URL."
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="PAGINATION_CYCLE_DETECTED",
                    message=msg,
                    fieldPath="content.pagination.nextPageUrl",
                )
            )
            stop_reason = "CYCLE_DETECTED"
            stopped_at_url = next_sample.pageUrl
            traces.append(
                ContentPageTrace(
                    pageIndex=len(merged_bodies) + 1,
                    pageUrl=next_sample.pageUrl,
                    requestedUrl=trace_req_url,
                    sha256=next_sample.sha256,
                    byteSize=next_sample.byteSize,
                    status="failed",
                    stopReason="CYCLE_DETECTED",
                    errorCode="PAGINATION_CYCLE_DETECTED",
                    errorMessage=msg,
                )
            )
            break

        visited_urls.add(norm_next)
        visited_urls.add(norm_actual)
        if next_sample.requestedUrl:
            visited_urls.add(_normalize_url_for_compare(next_sample.requestedUrl))

        next_diags: list[Diagnostic] = []
        next_doc = _prepare_stage_document(spec, "content", next_sample, next_diags)
        if next_doc is None:
            diagnostics.extend(next_diags)
            first_d = next_diags[0] if next_diags else None
            stop_reason = "FETCH_FAILED"
            traces.append(
                ContentPageTrace(
                    pageIndex=len(merged_bodies) + 1,
                    pageUrl=next_sample.pageUrl,
                    requestedUrl=trace_req_url,
                    sha256=next_sample.sha256,
                    byteSize=next_sample.byteSize,
                    status="failed",
                    stopReason="FETCH_FAILED",
                    errorCode=first_d.code if first_d else "DOM_BUDGET_EXCEEDED",
                    errorMessage=first_d.message if first_d else "Sample budget or format error.",
                )
            )
            break

        body_rule = spec.content.body
        body_res = _extract_spec_field(
            next_doc.root_for(body_rule.effective_rule_type()),
            body_rule,
            base_page_url=next_sample.pageUrl,
            allowed_origin=allowed_origin,
            is_url=False,
            preserve_newlines=True,
            required=True,
        )
        if body_res.warning_code:
            w_fp = f"content.body.{body_res.warning_field_subpath}" if body_res.warning_field_subpath else "content.body"
            diagnostics.append(
                Diagnostic(
                    severity="warning",
                    category="runtime",
                    code=body_res.warning_code,
                    message=body_res.warning_message or "",
                    fieldPath=w_fp,
                )
            )
        if body_res.error_code or body_res.value is None:
            err_code = body_res.error_code or "MISSING_REQUIRED_FIELD"
            e_fp = f"content.body.{body_res.error_field_subpath}" if body_res.error_field_subpath else "content.body"
            msg = body_res.error_message or (
                f"Required field 'content.body' extracted empty on continuation page {len(merged_bodies) + 1} ('{next_sample.pageUrl}')."
            )
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code=err_code,
                    message=msg,
                    fieldPath=e_fp,
                )
            )
            stop_reason = "EMPTY_CONTINUATION_BODY"
            stopped_at_url = next_sample.pageUrl
            traces.append(
                ContentPageTrace(
                    pageIndex=len(merged_bodies) + 1,
                    pageUrl=next_sample.pageUrl,
                    requestedUrl=trace_req_url,
                    sha256=next_sample.sha256,
                    byteSize=next_sample.byteSize,
                    status="failed",
                    stopReason="EMPTY_CONTINUATION_BODY",
                    errorCode=err_code,
                    errorMessage=msg,
                )
            )
            break

        page_body = body_res.value
        norm_body = _normalize_body_for_dedup(page_body)
        if norm_body in seen_bodies:
            msg = f"Continuation page {len(merged_bodies) + 1} ('{next_sample.pageUrl}') contains duplicate body text matching an earlier page."
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="PAGINATION_DUPLICATE_CONTENT",
                    message=msg,
                    fieldPath="content.body",
                )
            )
            stop_reason = "DUPLICATE_CONTENT"
            stopped_at_url = next_sample.pageUrl
            traces.append(
                ContentPageTrace(
                    pageIndex=len(merged_bodies) + 1,
                    pageUrl=next_sample.pageUrl,
                    requestedUrl=trace_req_url,
                    sha256=next_sample.sha256,
                    byteSize=next_sample.byteSize,
                    bodyCharacters=len(page_body),
                    bodyPreview=page_body[:160],
                    status="failed",
                    stopReason="DUPLICATE_CONTENT",
                    errorCode="PAGINATION_DUPLICATE_CONTENT",
                    errorMessage=msg,
                )
            )
            break

        merged_bodies.append(page_body)
        continuation_bodies.append(page_body)
        seen_bodies.add(norm_body)

        following_urls, _f_raw_cnt, f_err_code, f_err_msg = _inspect_next_page_urls(
            next_doc.root_for(next_rule.effective_rule_type()),
            next_rule=next_rule,
            base_page_url=next_sample.pageUrl,
            allowed_origin=allowed_origin,
            diagnostics=diagnostics,
        )
        if f_err_code is not None:
            traces.append(
                ContentPageTrace(
                    pageIndex=len(merged_bodies),
                    pageUrl=next_sample.pageUrl,
                    requestedUrl=trace_req_url,
                    sha256=next_sample.sha256,
                    byteSize=next_sample.byteSize,
                    bodyCharacters=len(page_body),
                    bodyPreview=page_body[:160],
                    matchedNextUrls=following_urls,
                    status="failed",
                    stopReason="INVALID_NEXT_URL",
                    errorCode=f_err_code,
                    errorMessage=f_err_msg,
                )
            )
            stop_reason = "INVALID_NEXT_URL"
            stopped_at_url = next_sample.pageUrl
            break

        if len(following_urls) > 1:
            msg = (
                f"content.pagination.nextPageUrl matched {len(following_urls)} distinct URLs on page {len(merged_bodies)} "
                f"({', '.join(following_urls)}); selector must match at most 1 continuation URL because Legado "
                "switches to concurrent batch mode without checking nextChapterUrl when multiple URLs match."
            )
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="PAGINATION_AMBIGUOUS_NEXT_URL",
                    message=msg,
                    fieldPath="content.pagination.nextPageUrl",
                )
            )
            traces.append(
                ContentPageTrace(
                    pageIndex=len(merged_bodies),
                    pageUrl=next_sample.pageUrl,
                    requestedUrl=trace_req_url,
                    sha256=next_sample.sha256,
                    byteSize=next_sample.byteSize,
                    bodyCharacters=len(page_body),
                    bodyPreview=page_body[:160],
                    nextPageUrl=following_urls[0],
                    matchedNextUrls=following_urls,
                    status="failed",
                    stopReason="AMBIGUOUS_NEXT_URL",
                    errorCode="PAGINATION_AMBIGUOUS_NEXT_URL",
                    errorMessage=msg,
                )
            )
            stop_reason = "AMBIGUOUS_NEXT_URL"
            stopped_at_url = next_sample.pageUrl
            break

        following_url = following_urls[0] if following_urls else None
        traces.append(
            ContentPageTrace(
                pageIndex=len(merged_bodies),
                pageUrl=next_sample.pageUrl,
                requestedUrl=trace_req_url,
                sha256=next_sample.sha256,
                byteSize=next_sample.byteSize,
                bodyCharacters=len(page_body),
                bodyPreview=page_body[:160],
                nextPageUrl=following_url,
                matchedNextUrls=following_urls,
                status="merged",
            )
        )
        if not following_url:
            stop_reason = "NO_NEXT_LINK"
            full_chapter_verified = True
            break
        next_url = following_url

    if full_chapter_verified and continuation_samples:
        unconsumed_urls = [
            cs.pageUrl for idx, cs in enumerate(continuation_samples) if idx not in consumed_indices
        ]
        if unconsumed_urls:
            full_chapter_verified = False
            stop_reason = "UNCONSUMED_CONTINUATIONS"
            msg = (
                f"Pagination stopped at page {len(merged_bodies)}, leaving "
                f"{len(unconsumed_urls)} bound continuation sample(s) unconsumed: {', '.join(unconsumed_urls)}."
            )
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="PAGINATION_UNCONSUMED_CONTINUATIONS",
                    message=msg,
                    fieldPath="content.pagination.nextPageUrl",
                )
            )

    data["body"] = "\n\n".join(merged_bodies)
    has_errors = any(d.severity == "error" for d in diagnostics)
    if full_chapter_verified and not has_errors:
        scope: ContentVerificationScope = "FULL_CHAPTER_VERIFIED"
    elif stop_reason in ("FIRST_PAGE_ONLY", "FIRST_PAGE_NO_NEXT_LINK"):
        scope = "FULL_CHAPTER_PENDING"
    else:
        scope = "FAILED"

    return ContentPaginationReport(
        configured=True,
        maxPages=pagination_rule.maxPages,
        pagesMerged=len(merged_bodies),
        firstPagePassed=True,
        fullChapterVerified=full_chapter_verified and not has_errors,
        verificationScope=scope,
        stopReason=stop_reason,
        stoppedAtUrl=stopped_at_url,
        missingNextUrl=missing_next_url,
        unconsumedUrls=unconsumed_urls,
        continuationBodyCharacters=sum(len(b) for b in continuation_bodies),
        pages=traces,
    )


def _inspect_next_page_urls(
    root_node: Any,
    *,
    next_rule: FieldRule,
    base_page_url: str,
    allowed_origin: str,
    diagnostics: list[Diagnostic],
) -> tuple[list[str], int, str | None, str | None]:
    urls, raw_cnt, err_code, err_msg = extract_rule_all_urls(
        root_node,
        rule_type=next_rule.effective_rule_type(),
        scope=next_rule.scope,
        selector=next_rule.selector,
        extract=next_rule.extract,
        attr=next_rule.attr,
        base_page_url=base_page_url,
        allowed_origin=allowed_origin,
        regex_pattern=next_rule.regex.pattern if next_rule.regex is not None else None,
        regex_group=next_rule.regex.group if next_rule.regex is not None else 0,
        regex_flags=next_rule.regex.flags if next_rule.regex is not None else None,
    )
    if raw_cnt > 1 and len(urls) == 1 and err_code is None:
        diagnostics.append(
            Diagnostic(
                severity="warning",
                category="runtime",
                code="AMBIGUOUS_MATCH",
                message=f"Selector matched {raw_cnt} nodes pointing to the same URL; using '{urls[0]}'.",
                fieldPath="content.pagination.nextPageUrl",
            )
        )
    if err_code is not None:
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code=err_code,
                message=err_msg or "Invalid continuation URL.",
                fieldPath="content.pagination.nextPageUrl",
            )
        )
    return urls, raw_cnt, err_code, err_msg


def _execute_chain_assertions(
    assertions: ChainAssertions | None,
    detail_res: StageTestResult,
    detail_url: str,
    toc_url: str,
    first_chapter: dict[str, Any],
    first_chapter_url: str,
    content_res: StageTestResult,
    all_diags: list[Diagnostic],
    *,
    toc_res: StageTestResult | None = None,
    detail_url_field_path: str = "search.bookUrl",
) -> None:
    if assertions is None:
        return
    assert isinstance(detail_res.extracted, dict)
    assert isinstance(content_res.extracted, dict)
    if assertions.expectedBookTitle and detail_res.extracted.get("title") != assertions.expectedBookTitle:
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="ASSERTION_FAILED",
                message=f"Expected title '{assertions.expectedBookTitle}', got '{detail_res.extracted.get('title')}'.",
                fieldPath="detail.title",
            )
        )
    if assertions.expectedDetailUrl and detail_url != assertions.expectedDetailUrl:
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="ASSERTION_FAILED",
                message=f"Expected detailUrl '{assertions.expectedDetailUrl}', got '{detail_url}'.",
                fieldPath=detail_url_field_path,
            )
        )
    if assertions.expectedTocUrl and toc_url != assertions.expectedTocUrl:
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="ASSERTION_FAILED",
                message=f"Expected tocUrl '{assertions.expectedTocUrl}', got '{toc_url}'.",
                fieldPath="detail.tocUrl",
            )
        )
    if assertions.expectedFirstChapterTitle and first_chapter.get("title") != assertions.expectedFirstChapterTitle:
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="ASSERTION_FAILED",
                message=(
                    f"Expected first chapter title '{assertions.expectedFirstChapterTitle}', "
                    f"got '{first_chapter.get('title')}'."
                ),
                fieldPath="toc.title",
            )
        )
    if assertions.expectedFirstChapterUrl and first_chapter_url != assertions.expectedFirstChapterUrl:
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="ASSERTION_FAILED",
                message=f"Expected first chapter URL '{assertions.expectedFirstChapterUrl}', got '{first_chapter_url}'.",
                fieldPath="toc.chapterUrl",
            )
        )
    body_text = content_res.extracted.get("body") or ""
    if assertions.expectedContentSnippet and assertions.expectedContentSnippet not in body_text:
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="ASSERTION_FAILED",
                message=f"Expected snippet '{assertions.expectedContentSnippet}' not found in content.body.",
                fieldPath="content.body",
            )
        )
    if assertions.expectedContinuationSnippet:
        pag = content_res.pagination
        p1_chars = pag.pages[0].bodyCharacters if pag and pag.pages else len(body_text)
        continuation_text = body_text[p1_chars:] if pag and pag.pagesMerged >= 2 else ""
        if assertions.expectedContinuationSnippet not in continuation_text:
            all_diags.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="ASSERTION_FAILED",
                    message=(
                        f"Expected continuation snippet '{assertions.expectedContinuationSnippet}' "
                        "not found in merged continuation pages."
                    ),
                    fieldPath="content.body",
                )
            )
    if assertions.forbiddenNextChapterSnippet and assertions.forbiddenNextChapterSnippet in body_text:
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="ASSERTION_FAILED",
                message=(
                    f"Forbidden next-chapter snippet '{assertions.forbiddenNextChapterSnippet}' "
                    "was unexpectedly merged into content.body."
                ),
                fieldPath="content.body",
            )
        )
    if assertions.expectedMinContentPages is not None:
        merged_pages = content_res.pagination.pagesMerged if content_res.pagination else (1 if body_text else 0)
        if merged_pages < assertions.expectedMinContentPages:
            all_diags.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="ASSERTION_FAILED",
                    message=(
                        f"Expected at least {assertions.expectedMinContentPages} merged content page(s), "
                        f"got {merged_pages}."
                    ),
                    fieldPath="content.pagination.nextPageUrl",
                )
            )
    if assertions.expectedMinTocPages is not None:
        toc_pages = toc_res.tocPagination.pagesMerged if (toc_res is not None and toc_res.tocPagination is not None) else (1 if toc_res and toc_res.ok else 0)
        if toc_pages < assertions.expectedMinTocPages:
            all_diags.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="ASSERTION_FAILED",
                    message=(
                        f"Expected at least {assertions.expectedMinTocPages} merged TOC page(s), "
                        f"got {toc_pages}."
                    ),
                    fieldPath="toc.nextPageUrl",
                )
            )


def _derive_chain_content_scope(
    content_res: StageTestResult,
    all_diags: list[Diagnostic],
) -> ContentVerificationScope:
    pag = content_res.pagination
    has_errors = any(d.severity == "error" for d in all_diags)
    if not has_errors:
        return pag.verificationScope if pag is not None else "FIRST_PAGE_SAMPLE"
    if pag is not None and pag.stopReason in ("FIRST_PAGE_ONLY", "FIRST_PAGE_NO_NEXT_LINK"):
        other_errors = [
            d
            for d in all_diags
            if d.severity == "error"
            and d.code not in ("PAGINATION_CONTINUATION_UNVERIFIED", "PAGINATION_NEXT_LINK_NOT_FOUND")
        ]
        if not other_errors:
            return "FULL_CHAPTER_PENDING"
    return "FAILED"


_STAGE_ORDER: tuple[StageName, ...] = ("search", "detail", "toc", "content")


def _build_stage_statuses(
    stages: dict[StageName, StageTestResult],
    *,
    chain_mode: ChainMode,
) -> tuple[list[StageName], list[StageName], dict[StageName, StageVerificationStatus]]:
    verified: list[StageName] = []
    unverified: list[StageName] = ["search"] if chain_mode == "book_url" else []
    statuses: dict[StageName, StageVerificationStatus] = {}
    for stage in _STAGE_ORDER:
        if chain_mode == "book_url" and stage == "search":
            statuses[stage] = "UNVERIFIED"
            continue
        res = stages.get(stage)
        if res is None:
            statuses[stage] = "NOT_EXECUTED"
        elif res.ok:
            statuses[stage] = "PASSED"
            verified.append(stage)
        else:
            statuses[stage] = "FAILED"
    return verified, unverified, statuses


def _build_chain_result(
    *,
    chain_mode: ChainMode,
    entry_book_url: str | None,
    rendered_search_url: str,
    rendered_search_request: dict[str, Any] | None = None,
    stages: dict[StageName, StageTestResult],
    all_diags: list[Diagnostic],
    content_scope: ContentVerificationScope | None = None,
    toc_scope: TocVerificationScope | None = None,
) -> ChainTestResult:
    verified, unverified, statuses = _build_stage_statuses(stages, chain_mode=chain_mode)
    has_errors = any(d.severity == "error" for d in all_diags)
    return ChainTestResult(
        ok=not has_errors,
        chainMode=chain_mode,
        entryBookUrl=entry_book_url,
        renderedSearchUrl=rendered_search_url,
        renderedSearchRequest=rendered_search_request,
        verifiedStages=verified,
        unverifiedStages=unverified,
        stageStatuses=statuses,
        contentVerificationScope=content_scope,
        tocVerificationScope=toc_scope,
        stages=stages,
        diagnostics=all_diags,
    )


def _sample_matches_url(sample: PageSample | None, target_url: str | None) -> bool:
    """Return True if target_url matches either the sample's final pageUrl or original requestedUrl."""
    if sample is None or not target_url:
        return False
    norm_target = _normalize_url_for_compare(str(target_url))
    if _normalize_url_for_compare(sample.pageUrl) == norm_target:
        return True
    if sample.requestedUrl and _normalize_url_for_compare(sample.requestedUrl) == norm_target:
        return True
    return False


def _validate_search_sample_continuity(
    search_sample: PageSample | None,
    rendered_req: RenderedSearchRequest,
    all_diags: list[Diagnostic],
    stages: dict[StageName, StageTestResult] | None = None,
) -> bool:
    """Verify URL, HTTP method, and POST body digest continuity between rendered search request and bound sample."""
    effective_url = (search_sample.requestedUrl or search_sample.pageUrl) if search_sample else None
    if search_sample is None or not _sample_matches_url(search_sample, rendered_req.url):
        found_url = effective_url or "missing"
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="BROKEN_CHAIN_LINK",
                message=(
                    f"Rendered search URL '{rendered_req.url}' does not match bound search sample URL '{found_url}'."
                ),
                fieldPath="search.urlTemplate",
            )
        )
        return False

    def _fail_search_evidence(code: str, message: str, field_path: str) -> bool:
        diag = Diagnostic(
            severity="error",
            category="runtime",
            code=code,
            message=message,
            fieldPath=field_path,
        )
        all_diags.append(diag)
        if stages is not None:
            stages["search"] = StageTestResult(
                stage="search",
                ok=False,
                matchCount=0,
                missingFields=[],
                extracted=None,
                diagnostics=[diag],
                sampleSummary=search_sample.summary(),
            )
        return False

    if rendered_req.method == "POST":
        if search_sample.requestMethod is None:
            return _fail_search_evidence(
                "SEARCH_REQUEST_EVIDENCE_REQUIRED",
                (
                    "POST search 4-stage verification requires persisted search request evidence "
                    "(requestMethod='POST' and requestBodySha256); recapture the search stage via POST search."
                ),
                "search.method",
            )
        if search_sample.requestMethod != "POST":
            return _fail_search_evidence(
                "SEARCH_REQUEST_METHOD_MISMATCH",
                f"Bound search sample used HTTP {search_sample.requestMethod}, but SourceSpec requires HTTP POST.",
                "search.method",
            )
        if not search_sample.requestBodySha256:
            return _fail_search_evidence(
                "SEARCH_REQUEST_EVIDENCE_REQUIRED",
                (
                    "POST search 4-stage verification requires persisted requestBodySha256 evidence "
                    "matching search.formFields; recapture the search stage via POST search."
                ),
                "search.formFields",
            )
        if search_sample.requestBodySha256.strip().lower() != (rendered_req.body_sha256 or "").lower():
            return _fail_search_evidence(
                "SEARCH_REQUEST_BODY_MISMATCH",
                (
                    "Bound POST search sample request body digest does not match rendered "
                    "search.formFields for the provided keyword and charset."
                ),
                "search.formFields",
            )
    else:
        if search_sample.requestMethod is not None and search_sample.requestMethod != "GET":
            return _fail_search_evidence(
                "SEARCH_REQUEST_METHOD_MISMATCH",
                f"Bound search sample used HTTP {search_sample.requestMethod}, but SourceSpec requires HTTP GET.",
                "search.method",
            )

    return True


def _execute_detail_toc_content(
    *,
    spec: SourceSpec,
    detail_url: str,
    detail_sample: PageSample,
    toc_sample_resolver: Callable[[str], PageSample | None],
    toc_continuation_samples: list[PageSample] | None = None,
    content_sample_resolver: Callable[[str], tuple[PageSample | None, list[PageSample] | None]],
    assertions: ChainAssertions | None,
    stages: dict[StageName, StageTestResult],
    all_diags: list[Diagnostic],
    detail_url_field_path: str,
) -> tuple[ContentVerificationScope | None, TocVerificationScope | None]:
    detail_res = test_stage(spec, "detail", detail_sample)
    stages["detail"] = detail_res
    all_diags.extend(detail_res.diagnostics)
    if not detail_res.ok or not isinstance(detail_res.extracted, dict):
        return None, None

    toc_url = detail_res.extracted.get("resolvedTocUrl")
    toc_field_path = "detail.tocUrl" if detail_res.extracted.get("tocUrl") else "detail"
    toc_sample = toc_sample_resolver(str(toc_url or ""))
    if not toc_url or not _sample_matches_url(toc_sample, str(toc_url)):
        found_url = toc_sample.pageUrl if toc_sample else "missing"
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="BROKEN_CHAIN_LINK",
                message=f"Detail resolved tocUrl '{toc_url}' does not match bound TOC sample URL '{found_url}'.",
                fieldPath=toc_field_path,
            )
        )
        return None, None

    toc_res = test_stage(
        spec,
        "toc",
        toc_sample,
        continuation_samples=toc_continuation_samples,
    )
    stages["toc"] = toc_res
    all_diags.extend(toc_res.diagnostics)
    toc_scope: TocVerificationScope | None = (
        toc_res.tocPagination.verificationScope if toc_res.tocPagination is not None else None
    )
    if not toc_res.ok or not isinstance(toc_res.extracted, list) or not toc_res.extracted:
        return None, toc_scope

    chapter_page_indices: list[int] = []
    if toc_res.tocPagination is not None:
        for p in toc_res.tocPagination.pages:
            if p.status == "merged" and p.addedChapterCount > 0:
                chapter_page_indices.extend([p.pageIndex] * p.addedChapterCount)
    while len(chapter_page_indices) < len(toc_res.extracted):
        chapter_page_indices.append(1)
    if spec.toc.reverse:
        chapter_page_indices = list(reversed(chapter_page_indices[: len(toc_res.extracted)]))

    first_chapter = toc_res.extracted[0]
    first_chapter_url = first_chapter.get("chapterUrl")
    content_sample, continuation_samples = content_sample_resolver(str(first_chapter_url or ""))

    verified_chapter_idx = 0
    verified_chapter = first_chapter
    verified_chapter_url = first_chapter_url
    verified_page_idx = chapter_page_indices[0] if chapter_page_indices else 1
    matched_content = bool(
        first_chapter_url
        and _sample_matches_url(content_sample, str(first_chapter_url))
    )

    if (
        not matched_content
        and toc_res.tocPagination is not None
        and toc_res.tocPagination.pagesMerged >= 2
    ):
        if content_sample is not None:
            for idx, ch in enumerate(toc_res.extracted):
                if chapter_page_indices[idx] < 2:
                    continue
                cu = ch.get("chapterUrl")
                if cu and _sample_matches_url(content_sample, str(cu)):
                    verified_chapter_idx = idx
                    verified_chapter = ch
                    verified_chapter_url = str(cu)
                    verified_page_idx = chapter_page_indices[idx]
                    matched_content = True
                    break
        else:
            for idx, ch in enumerate(toc_res.extracted):
                if chapter_page_indices[idx] < 2:
                    continue
                cu = ch.get("chapterUrl")
                if not cu:
                    continue
                cand_sample, cand_cont = content_sample_resolver(str(cu))
                if _sample_matches_url(cand_sample, str(cu)):
                    content_sample = cand_sample
                    continuation_samples = cand_cont
                    verified_chapter_idx = idx
                    verified_chapter = ch
                    verified_chapter_url = str(cu)
                    verified_page_idx = chapter_page_indices[idx]
                    matched_content = True
                    break

    if not matched_content or content_sample is None or not verified_chapter_url:
        found_url = content_sample.pageUrl if content_sample else "missing"
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="BROKEN_CHAIN_LINK",
                message=f"TOC first chapterUrl '{first_chapter_url}' does not match bound content sample URL '{found_url}'.",
                fieldPath="toc.chapterUrl",
            )
        )
        return None, toc_scope

    if toc_res.tocPagination is not None:
        toc_res.tocPagination.verifiedChapterIndex = verified_chapter_idx
        toc_res.tocPagination.verifiedChapterPageIndex = verified_page_idx
        toc_res.tocPagination.verifiedChapterTitle = (
            str(verified_chapter.get("title")) if verified_chapter.get("title") is not None else None
        )
        toc_res.tocPagination.verifiedChapterUrl = str(verified_chapter_url)

    stop_urls = extract_toc_stop_urls(
        spec,
        toc_sample,
        current_content_url=str(verified_chapter_url),
        toc_continuation_samples=toc_continuation_samples,
    )
    content_res = test_stage(
        spec,
        "content",
        content_sample,
        continuation_samples=continuation_samples,
        stop_urls=stop_urls,
    )
    stages["content"] = content_res
    all_diags.extend(content_res.diagnostics)
    if not isinstance(content_res.extracted, dict) or (
        not content_res.ok and not (content_res.pagination and content_res.pagination.firstPagePassed)
    ):
        return _derive_chain_content_scope(content_res, all_diags), toc_scope

    _execute_chain_assertions(
        assertions,
        detail_res,
        detail_url,
        str(toc_url),
        first_chapter,
        str(first_chapter_url),
        content_res,
        all_diags,
        toc_res=toc_res,
        detail_url_field_path=detail_url_field_path,
    )
    return _derive_chain_content_scope(content_res, all_diags), toc_scope


def test_chain_by_stage(
    spec: SourceSpec,
    samples_by_stage: dict[StageName, PageSample],
    keyword: str,
    assertions: ChainAssertions | None = None,
    *,
    content_continuation_samples: list[PageSample] | None = None,
    toc_continuation_samples: list[PageSample] | None = None,
) -> ChainTestResult:
    """Link search -> detail -> toc -> content using stage-bound snapshots and verify URL continuity."""
    all_diags: list[Diagnostic] = []
    stages: dict[StageName, StageTestResult] = {}

    try:
        rendered_req = render_search_request(spec, keyword)
    except SearchRequestRenderError as exc:
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code=exc.code,
                message=exc.message,
                fieldPath=exc.field_path,
            )
        )
        return _build_chain_result(
            chain_mode="full_chain",
            entry_book_url=None,
            rendered_search_url="",
            rendered_search_request=None,
            stages=stages,
            all_diags=all_diags,
        )

    rendered_search_url = rendered_req.url
    rendered_search_request = rendered_req.to_summary_dict()

    search_sample = samples_by_stage.get("search")
    if not _validate_search_sample_continuity(search_sample, rendered_req, all_diags, stages=stages):
        return _build_chain_result(
            chain_mode="full_chain",
            entry_book_url=None,
            rendered_search_url=rendered_search_url,
            rendered_search_request=rendered_search_request,
            stages=stages,
            all_diags=all_diags,
        )

    assert search_sample is not None
    search_res = test_stage(spec, "search", search_sample)
    stages["search"] = search_res
    all_diags.extend(search_res.diagnostics)
    if not search_res.ok or not isinstance(search_res.extracted, list) or not search_res.extracted:
        return _build_chain_result(
            chain_mode="full_chain",
            entry_book_url=None,
            rendered_search_url=rendered_search_url,
            rendered_search_request=rendered_search_request,
            stages=stages,
            all_diags=all_diags,
        )

    first_hit = search_res.extracted[0]
    detail_url = first_hit.get("bookUrl")
    detail_sample = samples_by_stage.get("detail")
    if not detail_url or not _sample_matches_url(detail_sample, str(detail_url)):
        found_url = detail_sample.pageUrl if detail_sample else "missing"
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="BROKEN_CHAIN_LINK",
                message=f"Search bookUrl '{detail_url}' does not match bound detail sample URL '{found_url}'.",
                fieldPath="search.bookUrl",
            )
        )
        return _build_chain_result(
            chain_mode="full_chain",
            entry_book_url=None,
            rendered_search_url=rendered_search_url,
            rendered_search_request=rendered_search_request,
            stages=stages,
            all_diags=all_diags,
        )

    content_scope, toc_scope = _execute_detail_toc_content(
        spec=spec,
        detail_url=str(detail_url),
        detail_sample=detail_sample,
        toc_sample_resolver=lambda _u: samples_by_stage.get("toc"),
        toc_continuation_samples=toc_continuation_samples,
        content_sample_resolver=lambda _u: (samples_by_stage.get("content"), content_continuation_samples),
        assertions=assertions,
        stages=stages,
        all_diags=all_diags,
        detail_url_field_path="search.bookUrl",
    )
    return _build_chain_result(
        chain_mode="full_chain",
        entry_book_url=None,
        rendered_search_url=rendered_search_url,
        rendered_search_request=rendered_search_request,
        stages=stages,
        all_diags=all_diags,
        content_scope=content_scope,
        toc_scope=toc_scope,
    )


def test_book_chain_by_stage(
    spec: SourceSpec,
    samples_by_stage: dict[StageName, PageSample],
    book_url: str,
    assertions: ChainAssertions | None = None,
    *,
    content_continuation_samples: list[PageSample] | None = None,
    toc_continuation_samples: list[PageSample] | None = None,
) -> ChainTestResult:
    """Link detail -> toc -> content starting from a same-origin book detail URL (search stays UNVERIFIED)."""
    clean_book_url = book_url.strip()
    all_diags: list[Diagnostic] = []
    stages: dict[StageName, StageTestResult] = {}

    allowed_origin = origin_of(spec.baseUrl)
    book_origin, err_code, err_msg = parse_http_url_origin(clean_book_url)
    if err_code is not None or book_origin is None:
        all_diags.append(
            Diagnostic(
                severity="error",
                category="semantic",
                code=err_code or "INVALID_BOOK_URL",
                message=err_msg or f"Invalid bookUrl '{clean_book_url}'.",
                fieldPath="bookUrl",
            )
        )
        return _build_chain_result(
            chain_mode="book_url",
            entry_book_url=clean_book_url,
            rendered_search_url="",
            stages=stages,
            all_diags=all_diags,
        )
    if book_origin != allowed_origin:
        all_diags.append(
            Diagnostic(
                severity="error",
                category="semantic",
                code="CROSS_ORIGIN_BOOK_URL",
                message=f"bookUrl origin '{book_origin}' does not match baseUrl origin '{allowed_origin}'.",
                fieldPath="bookUrl",
            )
        )
        return _build_chain_result(
            chain_mode="book_url",
            entry_book_url=clean_book_url,
            rendered_search_url="",
            stages=stages,
            all_diags=all_diags,
        )

    detail_sample = samples_by_stage.get("detail")
    if not _sample_matches_url(detail_sample, clean_book_url):
        found_url = detail_sample.pageUrl if detail_sample else "missing"
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="BROKEN_CHAIN_LINK",
                message=f"Entry bookUrl '{clean_book_url}' does not match bound detail sample URL '{found_url}'.",
                fieldPath="bookUrl",
            )
        )
        return _build_chain_result(
            chain_mode="book_url",
            entry_book_url=clean_book_url,
            rendered_search_url="",
            stages=stages,
            all_diags=all_diags,
        )

    content_scope, toc_scope = _execute_detail_toc_content(
        spec=spec,
        detail_url=clean_book_url,
        detail_sample=detail_sample,
        toc_sample_resolver=lambda _u: samples_by_stage.get("toc"),
        toc_continuation_samples=toc_continuation_samples,
        content_sample_resolver=lambda _u: (samples_by_stage.get("content"), content_continuation_samples),
        assertions=assertions,
        stages=stages,
        all_diags=all_diags,
        detail_url_field_path="bookUrl",
    )
    return _build_chain_result(
        chain_mode="book_url",
        entry_book_url=clean_book_url,
        rendered_search_url="",
        stages=stages,
        all_diags=all_diags,
        content_scope=content_scope,
        toc_scope=toc_scope,
    )


def test_chain(
    spec: SourceSpec,
    samples_by_url: dict[str, PageSample],
    keyword: str,
    assertions: ChainAssertions | None = None,
) -> ChainTestResult:
    """Link search -> detail -> toc -> content by resolved URLs and check assertions."""
    all_diags: list[Diagnostic] = []
    stages: dict[StageName, StageTestResult] = {}

    try:
        rendered_req = render_search_request(spec, keyword)
    except SearchRequestRenderError as exc:
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code=exc.code,
                message=exc.message,
                fieldPath=exc.field_path,
            )
        )
        return _build_chain_result(
            chain_mode="full_chain",
            entry_book_url=None,
            rendered_search_url="",
            rendered_search_request=None,
            stages=stages,
            all_diags=all_diags,
        )

    rendered_search_url = rendered_req.url
    rendered_search_request = rendered_req.to_summary_dict()

    search_sample = samples_by_url.get(rendered_search_url)
    if search_sample is None:
        norm_rendered = _normalize_url_for_compare(rendered_search_url)
        search_sample = next(
            (
                s
                for s in samples_by_url.values()
                if s.requestedUrl is not None and _normalize_url_for_compare(s.requestedUrl) == norm_rendered
            ),
            None,
        )
    if search_sample is None:
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="BROKEN_CHAIN_LINK",
                message=f"No sample found for rendered search URL '{rendered_search_url}'.",
                fieldPath="search.urlTemplate",
            )
        )
        return _build_chain_result(
            chain_mode="full_chain",
            entry_book_url=None,
            rendered_search_url=rendered_search_url,
            rendered_search_request=rendered_search_request,
            stages=stages,
            all_diags=all_diags,
        )

    if not _validate_search_sample_continuity(search_sample, rendered_req, all_diags, stages=stages):
        return _build_chain_result(
            chain_mode="full_chain",
            entry_book_url=None,
            rendered_search_url=rendered_search_url,
            rendered_search_request=rendered_search_request,
            stages=stages,
            all_diags=all_diags,
        )

    search_res = test_stage(spec, "search", search_sample)
    stages["search"] = search_res
    all_diags.extend(search_res.diagnostics)
    if not search_res.ok or not isinstance(search_res.extracted, list) or not search_res.extracted:
        return _build_chain_result(
            chain_mode="full_chain",
            entry_book_url=None,
            rendered_search_url=rendered_search_url,
            rendered_search_request=rendered_search_request,
            stages=stages,
            all_diags=all_diags,
        )

    first_hit = search_res.extracted[0]
    detail_url = first_hit.get("bookUrl")
    if not detail_url or detail_url not in samples_by_url:
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="BROKEN_CHAIN_LINK",
                message=f"Search bookUrl '{detail_url}' cannot be resolved to a detail sample.",
                fieldPath="search.bookUrl",
            )
        )
        return _build_chain_result(
            chain_mode="full_chain",
            entry_book_url=None,
            rendered_search_url=rendered_search_url,
            rendered_search_request=rendered_search_request,
            stages=stages,
            all_diags=all_diags,
        )

    detail_sample = samples_by_url[str(detail_url)]
    detail_preview = test_stage(spec, "detail", detail_sample)
    resolved_toc_url = (
        str(detail_preview.extracted.get("resolvedTocUrl") or "")
        if isinstance(detail_preview.extracted, dict)
        else ""
    )
    norm_toc_url = _normalize_url_for_compare(resolved_toc_url) if resolved_toc_url else ""
    toc_conts = [
        s
        for s in samples_by_url.values()
        if s.stage == "toc" and _normalize_url_for_compare(s.pageUrl) != norm_toc_url
    ] or None

    def _resolve_toc_by_url(u: str) -> PageSample | None:
        if u in samples_by_url:
            return samples_by_url[u]
        norm_u = _normalize_url_for_compare(u)
        return next((s for s in samples_by_url.values() if _normalize_url_for_compare(s.pageUrl) == norm_u), None)

    def _resolve_content_by_url(u: str) -> tuple[PageSample | None, list[PageSample] | None]:
        primary = samples_by_url.get(u)
        if primary is None:
            norm_u = _normalize_url_for_compare(u)
            primary = next(
                (s for s in samples_by_url.values() if s.stage == "content" and _normalize_url_for_compare(s.pageUrl) == norm_u),
                None,
            )
        conts = [
            s
            for su, s in samples_by_url.items()
            if s is not primary and su != u and s.stage in ("content", None)
        ]
        return primary, conts

    content_scope, toc_scope = _execute_detail_toc_content(
        spec=spec,
        detail_url=str(detail_url),
        detail_sample=detail_sample,
        toc_sample_resolver=_resolve_toc_by_url,
        toc_continuation_samples=toc_conts,
        content_sample_resolver=_resolve_content_by_url,
        assertions=assertions,
        stages=stages,
        all_diags=all_diags,
        detail_url_field_path="search.bookUrl",
    )
    return _build_chain_result(
        chain_mode="full_chain",
        entry_book_url=None,
        rendered_search_url=rendered_search_url,
        rendered_search_request=rendered_search_request,
        stages=stages,
        all_diags=all_diags,
        content_scope=content_scope,
        toc_scope=toc_scope,
    )


def test_explore_list(spec: SourceSpec, sample: PageSample) -> ExploreListResult:
    """Execute SourceSpec.explore list extraction against an explore category HTML sample."""
    started = time.monotonic()
    diagnostics: list[Diagnostic] = []
    missing_fields: list[str] = []

    if spec.explore is None:
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="semantic",
                code="EXPLORE_RULE_MISSING",
                message="SourceSpec does not define an 'explore' rule block.",
                fieldPath="explore",
            )
        )
        return ExploreListResult(
            ok=False,
            categoryTitle=None,
            categoryUrl=sample.pageUrl,
            matchCount=0,
            missingFields=["explore"],
            extracted=[],
            diagnostics=diagnostics,
            sampleSummary=sample.summary(),
            durationMs=int((time.monotonic() - started) * 1000),
        )

    allowed_origin = origin_of(spec.baseUrl)
    assert allowed_origin is not None
    sample_origin, url_err_code, url_err_msg = parse_http_url_origin(sample.pageUrl)
    if url_err_code is not None:
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="semantic",
                code=url_err_code,
                message=url_err_msg or f"Invalid explore sample pageUrl '{sample.pageUrl}'.",
                fieldPath="explore.pageUrl",
            )
        )
        return ExploreListResult(
            ok=False,
            categoryTitle=None,
            categoryUrl=sample.pageUrl,
            matchCount=0,
            missingFields=[],
            extracted=[],
            diagnostics=diagnostics,
            sampleSummary=sample.summary(),
            durationMs=int((time.monotonic() - started) * 1000),
        )
    if sample_origin != allowed_origin:
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="semantic",
                code="CROSS_ORIGIN_SAMPLE",
                message=f"Explore sample pageUrl origin '{sample_origin}' does not match baseUrl origin '{allowed_origin}'.",
                fieldPath="explore.pageUrl",
            )
        )
        return ExploreListResult(
            ok=False,
            categoryTitle=None,
            categoryUrl=sample.pageUrl,
            matchCount=0,
            missingFields=[],
            extracted=[],
            diagnostics=diagnostics,
            sampleSummary=sample.summary(),
            durationMs=int((time.monotonic() - started) * 1000),
        )

    norm_sample_enc = _normalize_charset_label(sample.encoding)
    expected_resp_enc = spec.effective_response_charset("explore")
    if norm_sample_enc is not None and norm_sample_enc != expected_resp_enc:
        diagnostics.append(
            Diagnostic(
                severity="warning",
                category="runtime",
                code="SAMPLE_ENCODING_MISMATCH",
                message=(
                    f"Stage 'explore' sample encoding '{sample.encoding}' differs from "
                    f"configured response charset '{expected_resp_enc}'."
                ),
                fieldPath="responseCharset",
            )
        )

    norm_sample = _normalize_url_for_compare(sample.pageUrl)
    matched_cat = next(
        (cat for cat in spec.explore.categories if _normalize_url_for_compare(cat.url.replace("{page}", "1")) == norm_sample),
        None,
    )
    if matched_cat is None:
        diagnostics.append(
            Diagnostic(
                severity="warning",
                category="runtime",
                code="EXPLORE_CATEGORY_URL_UNMATCHED",
                message=f"Explore sample pageUrl '{sample.pageUrl}' does not match any declared explore.categories url.",
                fieldPath="explore.categories",
            )
        )

    stage_doc = _prepare_stage_document(spec, "explore", sample, diagnostics)
    if stage_doc is None:
        return ExploreListResult(
            ok=False,
            categoryTitle=matched_cat.title if matched_cat else None,
            categoryUrl=sample.pageUrl,
            matchCount=0,
            missingFields=[],
            extracted=[],
            diagnostics=diagnostics,
            sampleSummary=sample.summary(),
            durationMs=int((time.monotonic() - started) * 1000),
        )

    list_rt = spec.explore.effective_list_rule_type()
    try:
        items, _item_paths, list_err_code, list_err_msg = select_list_items(
            stage_doc.root_for(list_rt),
            list_rule_type=list_rt,
            list_selector=spec.explore.listSelector,
        )
    except SelectorValidationError as exc:
        list_err_code = exc.code
        list_err_msg = exc.message
        items = []
    if list_err_code is not None:
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="selector" if list_rt == "css_v1" and list_err_code != "RULE_RESULT_BUDGET_EXCEEDED" else "runtime",
                code=list_err_code,
                message=list_err_msg or "Invalid explore.listSelector.",
                fieldPath="explore.listSelector",
            )
        )
        return ExploreListResult(
            ok=False,
            categoryTitle=matched_cat.title if matched_cat else None,
            categoryUrl=sample.pageUrl,
            matchCount=0,
            missingFields=[],
            extracted=[],
            diagnostics=diagnostics,
            sampleSummary=sample.summary(),
            durationMs=int((time.monotonic() - started) * 1000),
        )

    if not items:
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="EMPTY_LIST_MATCH",
                message="Explore listSelector matched 0 items.",
                fieldPath="explore.listSelector",
            )
        )
        return ExploreListResult(
            ok=False,
            categoryTitle=matched_cat.title if matched_cat else None,
            categoryUrl=sample.pageUrl,
            matchCount=0,
            missingFields=["explore.listSelector"],
            extracted=[],
            diagnostics=diagnostics,
            sampleSummary=sample.summary(),
            durationMs=int((time.monotonic() - started) * 1000),
        )

    rows: list[dict[str, Any]] = []
    abort_explore = False
    for idx, item in enumerate(items):
        row: dict[str, Any] = {}
        for field_name, is_url, required in (
            ("title", False, True),
            ("bookUrl", True, True),
            ("author", False, False),
            ("coverUrl", True, False),
            ("description", False, False),
        ):
            rule = getattr(spec.explore, field_name)
            if rule is None:
                continue
            extra_origins = tuple(spec.allowedCoverOrigins or ()) if field_name == "coverUrl" else ()
            res = _extract_spec_field(
                item,
                rule,
                base_page_url=sample.pageUrl,
                allowed_origin=allowed_origin,
                is_url=is_url,
                required=required,
                extra_allowed_origins=extra_origins,
            )
            fp = f"explore.{field_name}"
            row[field_name] = _record_field_extraction(
                res,
                fp=fp,
                required=required,
                diagnostics=diagnostics,
                missing_fields=missing_fields,
                empty_msg=f"Required field '{fp}' extracted empty on item {idx}.",
            )
            if res.error_code in ("RULE_BUDGET_EXCEEDED", "XPATH_EVAL_ERROR"):
                abort_explore = True
                break
        rows.append(row)
        if abort_explore:
            break

    has_errors = any(d.severity == "error" for d in diagnostics)
    return ExploreListResult(
        ok=not has_errors,
        categoryTitle=matched_cat.title if matched_cat else None,
        categoryUrl=sample.pageUrl,
        matchCount=len(items),
        missingFields=missing_fields,
        extracted=rows,
        diagnostics=diagnostics,
        sampleSummary=sample.summary(),
        durationMs=int((time.monotonic() - started) * 1000),
    )


def test_explore_chain(
    spec: SourceSpec,
    explore_sample: PageSample,
    samples_by_stage: dict[StageName, PageSample],
    *,
    book_index: int = 0,
    assertions: ChainAssertions | None = None,
    content_continuation_samples: list[PageSample] | None = None,
    toc_continuation_samples: list[PageSample] | None = None,
) -> ExploreChainTestResult:
    """Verify explore list -> detail -> toc -> content independently without changing search verification."""
    explore_res = test_explore_list(spec, explore_sample)
    all_diags: list[Diagnostic] = list(explore_res.diagnostics)

    if not explore_res.ok or not explore_res.extracted:
        return ExploreChainTestResult(
            ok=False,
            categoryTitle=explore_res.categoryTitle,
            categoryUrl=explore_res.categoryUrl,
            selectedBookIndex=book_index,
            selectedBookUrl=None,
            explore=explore_res,
            bookChain=None,
            diagnostics=all_diags,
        )

    if book_index < 0 or book_index >= len(explore_res.extracted):
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="EXPLORE_BOOK_INDEX_OUT_OF_RANGE",
                message=f"Requested book_index={book_index} is out of range for {len(explore_res.extracted)} explore item(s).",
                fieldPath="explore.listSelector",
            )
        )
        return ExploreChainTestResult(
            ok=False,
            categoryTitle=explore_res.categoryTitle,
            categoryUrl=explore_res.categoryUrl,
            selectedBookIndex=book_index,
            selectedBookUrl=None,
            explore=explore_res,
            bookChain=None,
            diagnostics=all_diags,
        )

    selected_book_url = explore_res.extracted[book_index].get("bookUrl")
    if not selected_book_url:
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="MISSING_REQUIRED_FIELD",
                message=f"Explore item {book_index} did not yield a valid bookUrl.",
                fieldPath="explore.bookUrl",
            )
        )
        return ExploreChainTestResult(
            ok=False,
            categoryTitle=explore_res.categoryTitle,
            categoryUrl=explore_res.categoryUrl,
            selectedBookIndex=book_index,
            selectedBookUrl=None,
            explore=explore_res,
            bookChain=None,
            diagnostics=all_diags,
        )

    book_chain = test_book_chain_by_stage(
        spec,
        samples_by_stage,
        str(selected_book_url),
        assertions=assertions,
        content_continuation_samples=content_continuation_samples,
        toc_continuation_samples=toc_continuation_samples,
    )
    all_diags.extend(book_chain.diagnostics)
    has_errors = any(d.severity == "error" for d in all_diags)
    return ExploreChainTestResult(
        ok=not has_errors,
        categoryTitle=explore_res.categoryTitle,
        categoryUrl=explore_res.categoryUrl,
        selectedBookIndex=book_index,
        selectedBookUrl=str(selected_book_url),
        explore=explore_res,
        bookChain=book_chain,
        diagnostics=all_diags,
    )
