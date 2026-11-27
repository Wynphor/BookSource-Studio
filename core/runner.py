"""Deterministic stage and 4-stage chain test runner for SourceSpec v1."""

from __future__ import annotations

import hashlib
import time
from datetime import datetime, timezone
from typing import Any, Literal
from urllib.parse import quote

from bs4 import BeautifulSoup
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .css_subset import (
    MAX_DOM_NODES,
    SelectorValidationError,
    check_dom_budget,
    extract_field,
    origin_of,
    parse_http_url_origin,
    validate_css_selector,
)
from .source_spec import Diagnostic, SourceSpec

StageName = Literal["search", "detail", "toc", "content"]
MAX_SAMPLE_BYTES = 2 * 1024 * 1024


class PageSample(BaseModel):
    """Controlled HTML snapshot input with integrity digest verification."""

    model_config = ConfigDict(extra="forbid")

    pageUrl: str
    stage: StageName | None = None
    inputKind: Literal["fixture", "memory", "http", "playwright"] = "fixture"
    html: str
    sha256: str | None = None
    byteSize: int | None = None
    capturedAt: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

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

        self.sha256 = computed_hash
        self.byteSize = computed_size
        return self

    def summary(self) -> dict[str, Any]:
        return {
            "pageUrl": self.pageUrl,
            "stage": self.stage,
            "inputKind": self.inputKind,
            "sha256": self.sha256,
            "byteSize": self.byteSize,
            "capturedAt": self.capturedAt.isoformat(),
        }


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


class ChainTestResult(BaseModel):
    """End-to-end 4-stage chain execution report."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    renderedSearchUrl: str
    stages: dict[StageName, StageTestResult] = Field(default_factory=dict)
    diagnostics: list[Diagnostic] = Field(default_factory=list)


def render_search_url(url_template: str, keyword: str) -> str:
    """Encode keyword once with UTF-8 for search.urlTemplate."""
    encoded_keyword = quote(keyword, encoding="utf-8", safe="")
    return url_template.replace("{keyword}", encoded_keyword)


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


def test_stage(spec: SourceSpec, stage: StageName, sample: PageSample) -> StageTestResult:
    """Execute one stage of SourceSpec against a PageSample."""
    started = time.monotonic()
    res = _execute_stage(spec, stage, sample)
    res.durationMs = int((time.monotonic() - started) * 1000)
    return res


def _execute_stage(spec: SourceSpec, stage: StageName, sample: PageSample) -> StageTestResult:
    diagnostics: list[Diagnostic] = []
    missing_fields: list[str] = []
    allowed_origin = origin_of(spec.baseUrl)
    assert allowed_origin is not None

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
    if sample_origin != allowed_origin:
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="semantic",
                code="CROSS_ORIGIN_SAMPLE",
                message=f"Sample pageUrl origin '{sample_origin}' does not match baseUrl origin '{allowed_origin}'.",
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

    soup = _parse_html(sample.html, diagnostics, stage)
    if soup is None:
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
        try:
            validate_css_selector(spec.search.listSelector)
        except SelectorValidationError as exc:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="selector",
                    code=exc.code,
                    message=exc.message,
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
        items = soup.select(spec.search.listSelector)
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
                res = extract_field(
                    item,
                    scope=rule.scope,
                    selector=rule.selector,
                    extract=rule.extract,
                    attr=rule.attr,
                    base_page_url=sample.pageUrl,
                    allowed_origin=allowed_origin,
                    is_url=is_url,
                )
                fp = f"search.{field_name}"
                if res.warning_code:
                    diagnostics.append(
                        Diagnostic(
                            severity="warning",
                            category="runtime",
                            code=res.warning_code,
                            message=res.warning_message or "",
                            fieldPath=fp,
                        )
                    )
                if res.error_code:
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="runtime",
                            code=res.error_code,
                            message=res.error_message or "",
                            fieldPath=fp,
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
                                message=f"Required field '{fp}' extracted empty on item {idx}.",
                                fieldPath=fp,
                            )
                        )
                row[field_name] = res.value
            rows.append(row)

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
            res = extract_field(
                soup,
                scope=rule.scope,
                selector=rule.selector,
                extract=rule.extract,
                attr=rule.attr,
                base_page_url=sample.pageUrl,
                allowed_origin=allowed_origin,
                is_url=is_url,
            )
            fp = f"detail.{field_name}"
            if res.warning_code:
                diagnostics.append(
                    Diagnostic(
                        severity="warning",
                        category="runtime",
                        code=res.warning_code,
                        message=res.warning_message or "",
                        fieldPath=fp,
                    )
                )
            if res.error_code:
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="runtime",
                        code=res.error_code,
                        message=res.error_message or "",
                        fieldPath=fp,
                    )
                )
            if res.value is None and required:
                missing_fields.append(fp)
                if not res.error_code:
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="runtime",
                            code="MISSING_REQUIRED_FIELD",
                            message=f"Required field '{fp}' extracted empty.",
                            fieldPath=fp,
                        )
                    )
            data[field_name] = res.value

        if data.get("tocUrl") is None and not any(d.fieldPath == "detail.tocUrl" and d.severity == "error" for d in diagnostics):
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
        items = soup.select(spec.toc.listSelector)
        if not items:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="EMPTY_LIST_MATCH",
                    message="TOC listSelector matched 0 chapters.",
                    fieldPath="toc.listSelector",
                )
            )
            return StageTestResult(
                stage="toc",
                ok=False,
                matchCount=0,
                missingFields=["toc.listSelector"],
                extracted=[],
                diagnostics=diagnostics,
                sampleSummary=sample.summary(),
            )

        chapters: list[dict[str, Any]] = []
        for idx, item in enumerate(items):
            chapter: dict[str, Any] = {}
            for field_name, is_url in (("title", False), ("chapterUrl", True)):
                rule = getattr(spec.toc, field_name)
                res = extract_field(
                    item,
                    scope=rule.scope,
                    selector=rule.selector,
                    extract=rule.extract,
                    attr=rule.attr,
                    base_page_url=sample.pageUrl,
                    allowed_origin=allowed_origin,
                    is_url=is_url,
                )
                fp = f"toc.{field_name}"
                if res.warning_code:
                    diagnostics.append(
                        Diagnostic(
                            severity="warning",
                            category="runtime",
                            code=res.warning_code,
                            message=res.warning_message or "",
                            fieldPath=fp,
                        )
                    )
                if res.error_code:
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="runtime",
                            code=res.error_code,
                            message=res.error_message or "",
                            fieldPath=fp,
                        )
                    )
                if res.value is None:
                    if fp not in missing_fields:
                        missing_fields.append(fp)
                    if not res.error_code:
                        diagnostics.append(
                            Diagnostic(
                                severity="error",
                                category="runtime",
                                code="MISSING_REQUIRED_FIELD",
                                message=f"Required field '{fp}' extracted empty on chapter {idx}.",
                                fieldPath=fp,
                            )
                        )
                chapter[field_name] = res.value
            chapters.append(chapter)

        has_errors = any(d.severity == "error" for d in diagnostics)
        return StageTestResult(
            stage="toc",
            ok=not has_errors,
            matchCount=len(chapters),
            missingFields=missing_fields,
            extracted=chapters,
            diagnostics=diagnostics,
            sampleSummary=sample.summary(),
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
        res = extract_field(
            soup,
            scope=rule.scope,
            selector=rule.selector,
            extract=rule.extract,
            attr=rule.attr,
            base_page_url=sample.pageUrl,
            allowed_origin=allowed_origin,
            is_url=False,
            preserve_newlines=preserve_newlines,
        )
        fp = f"content.{field_name}"
        if res.warning_code:
            diagnostics.append(
                Diagnostic(
                    severity="warning",
                    category="runtime",
                    code=res.warning_code,
                    message=res.warning_message or "",
                    fieldPath=fp,
                )
            )
        if res.value is None and required:
            missing_fields.append(fp)
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="runtime",
                    code="MISSING_REQUIRED_FIELD",
                    message=f"Required field '{fp}' extracted empty.",
                    fieldPath=fp,
                )
            )
        data[field_name] = res.value

    has_errors = any(d.severity == "error" for d in diagnostics)
    return StageTestResult(
        stage="content",
        ok=not has_errors,
        matchCount=1 if data.get("body") else 0,
        missingFields=missing_fields,
        extracted=data,
        diagnostics=diagnostics,
        sampleSummary=sample.summary(),
    )


def _execute_chain_assertions(
    assertions: ChainAssertions | None,
    detail_res: StageTestResult,
    detail_url: str,
    toc_url: str,
    first_chapter: dict[str, Any],
    first_chapter_url: str,
    content_res: StageTestResult,
    all_diags: list[Diagnostic],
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
                fieldPath="search.bookUrl",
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


def test_chain_by_stage(
    spec: SourceSpec,
    samples_by_stage: dict[StageName, PageSample],
    keyword: str,
    assertions: ChainAssertions | None = None,
) -> ChainTestResult:
    """Link search -> detail -> toc -> content using stage-bound snapshots and verify URL continuity."""
    rendered_search_url = render_search_url(spec.search.urlTemplate, keyword)
    all_diags: list[Diagnostic] = []
    stages: dict[StageName, StageTestResult] = {}

    search_sample = samples_by_stage.get("search")
    if search_sample is None or search_sample.pageUrl != rendered_search_url:
        found_url = search_sample.pageUrl if search_sample else "missing"
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="BROKEN_CHAIN_LINK",
                message=(
                    f"Rendered search URL '{rendered_search_url}' does not match bound search sample URL '{found_url}'."
                ),
                fieldPath="search.urlTemplate",
            )
        )
        return ChainTestResult(ok=False, renderedSearchUrl=rendered_search_url, stages=stages, diagnostics=all_diags)

    search_res = test_stage(spec, "search", search_sample)
    stages["search"] = search_res
    all_diags.extend(search_res.diagnostics)
    if not search_res.ok or not isinstance(search_res.extracted, list) or not search_res.extracted:
        return ChainTestResult(ok=False, renderedSearchUrl=rendered_search_url, stages=stages, diagnostics=all_diags)

    first_hit = search_res.extracted[0]
    detail_url = first_hit.get("bookUrl")
    detail_sample = samples_by_stage.get("detail")
    if not detail_url or detail_sample is None or detail_sample.pageUrl != detail_url:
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
        return ChainTestResult(ok=False, renderedSearchUrl=rendered_search_url, stages=stages, diagnostics=all_diags)

    detail_res = test_stage(spec, "detail", detail_sample)
    stages["detail"] = detail_res
    all_diags.extend(detail_res.diagnostics)
    if not detail_res.ok or not isinstance(detail_res.extracted, dict):
        return ChainTestResult(ok=False, renderedSearchUrl=rendered_search_url, stages=stages, diagnostics=all_diags)

    toc_url = detail_res.extracted.get("resolvedTocUrl")
    toc_field_path = "detail.tocUrl" if detail_res.extracted.get("tocUrl") else "detail"
    toc_sample = samples_by_stage.get("toc")
    if not toc_url or toc_sample is None or toc_sample.pageUrl != toc_url:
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
        return ChainTestResult(ok=False, renderedSearchUrl=rendered_search_url, stages=stages, diagnostics=all_diags)

    toc_res = test_stage(spec, "toc", toc_sample)
    stages["toc"] = toc_res
    all_diags.extend(toc_res.diagnostics)
    if not toc_res.ok or not isinstance(toc_res.extracted, list) or not toc_res.extracted:
        return ChainTestResult(ok=False, renderedSearchUrl=rendered_search_url, stages=stages, diagnostics=all_diags)

    first_chapter = toc_res.extracted[0]
    first_chapter_url = first_chapter.get("chapterUrl")
    content_sample = samples_by_stage.get("content")
    if not first_chapter_url or content_sample is None or content_sample.pageUrl != first_chapter_url:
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
        return ChainTestResult(ok=False, renderedSearchUrl=rendered_search_url, stages=stages, diagnostics=all_diags)

    content_res = test_stage(spec, "content", content_sample)
    stages["content"] = content_res
    all_diags.extend(content_res.diagnostics)
    if not content_res.ok or not isinstance(content_res.extracted, dict):
        return ChainTestResult(ok=False, renderedSearchUrl=rendered_search_url, stages=stages, diagnostics=all_diags)

    _execute_chain_assertions(
        assertions,
        detail_res,
        detail_url,
        toc_url,
        first_chapter,
        first_chapter_url,
        content_res,
        all_diags,
    )

    has_errors = any(d.severity == "error" for d in all_diags)
    return ChainTestResult(
        ok=not has_errors,
        renderedSearchUrl=rendered_search_url,
        stages=stages,
        diagnostics=all_diags,
    )


def test_chain(
    spec: SourceSpec,
    samples_by_url: dict[str, PageSample],
    keyword: str,
    assertions: ChainAssertions | None = None,
) -> ChainTestResult:
    """Link search -> detail -> toc -> content by resolved URLs and check assertions."""
    rendered_search_url = render_search_url(spec.search.urlTemplate, keyword)
    all_diags: list[Diagnostic] = []
    stages: dict[StageName, StageTestResult] = {}

    search_sample = samples_by_url.get(rendered_search_url)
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
        return ChainTestResult(ok=False, renderedSearchUrl=rendered_search_url, stages=stages, diagnostics=all_diags)

    search_res = test_stage(spec, "search", search_sample)
    stages["search"] = search_res
    all_diags.extend(search_res.diagnostics)
    if not search_res.ok or not isinstance(search_res.extracted, list) or not search_res.extracted:
        return ChainTestResult(ok=False, renderedSearchUrl=rendered_search_url, stages=stages, diagnostics=all_diags)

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
        return ChainTestResult(ok=False, renderedSearchUrl=rendered_search_url, stages=stages, diagnostics=all_diags)

    detail_res = test_stage(spec, "detail", samples_by_url[detail_url])
    stages["detail"] = detail_res
    all_diags.extend(detail_res.diagnostics)
    if not detail_res.ok or not isinstance(detail_res.extracted, dict):
        return ChainTestResult(ok=False, renderedSearchUrl=rendered_search_url, stages=stages, diagnostics=all_diags)

    toc_url = detail_res.extracted.get("resolvedTocUrl")
    toc_field_path = "detail.tocUrl" if detail_res.extracted.get("tocUrl") else "detail"
    if not toc_url or toc_url not in samples_by_url:
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="BROKEN_CHAIN_LINK",
                message=f"Detail tocUrl '{toc_url}' cannot be resolved to a TOC sample.",
                fieldPath=toc_field_path,
            )
        )
        return ChainTestResult(ok=False, renderedSearchUrl=rendered_search_url, stages=stages, diagnostics=all_diags)

    toc_res = test_stage(spec, "toc", samples_by_url[toc_url])
    stages["toc"] = toc_res
    all_diags.extend(toc_res.diagnostics)
    if not toc_res.ok or not isinstance(toc_res.extracted, list) or not toc_res.extracted:
        return ChainTestResult(ok=False, renderedSearchUrl=rendered_search_url, stages=stages, diagnostics=all_diags)

    first_chapter = toc_res.extracted[0]
    first_chapter_url = first_chapter.get("chapterUrl")
    if not first_chapter_url or first_chapter_url not in samples_by_url:
        all_diags.append(
            Diagnostic(
                severity="error",
                category="runtime",
                code="BROKEN_CHAIN_LINK",
                message=f"TOC first chapterUrl '{first_chapter_url}' cannot be resolved to a content sample.",
                fieldPath="toc.chapterUrl",
            )
        )
        return ChainTestResult(ok=False, renderedSearchUrl=rendered_search_url, stages=stages, diagnostics=all_diags)

    content_res = test_stage(spec, "content", samples_by_url[first_chapter_url])
    stages["content"] = content_res
    all_diags.extend(content_res.diagnostics)
    if not content_res.ok or not isinstance(content_res.extracted, dict):
        return ChainTestResult(ok=False, renderedSearchUrl=rendered_search_url, stages=stages, diagnostics=all_diags)

    _execute_chain_assertions(
        assertions,
        detail_res,
        detail_url,
        toc_url,
        first_chapter,
        first_chapter_url,
        content_res,
        all_diags,
    )

    has_errors = any(d.severity == "error" for d in all_diags)
    return ChainTestResult(
        ok=not has_errors,
        renderedSearchUrl=rendered_search_url,
        stages=stages,
        diagnostics=all_diags,
    )
