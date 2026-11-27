"""Android Legado 3 BookSource adapter (P0 deterministic export)."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from core.css_subset import SelectorValidationError, validate_css_selector
from core.source_spec import Diagnostic, FieldRule, SourceSpec

from .base import AdapterCapabilities, AdapterCheckResult, AdapterExportError, ExportArtifact

LEGADO_UPSTREAM_REF = (
    "LegadoTeam/legado@330e606c4d57e08adc056ff8ab7a4132c784da9a (release 3.26101819)"
)
SUPPORTED_TARGETS = ["3.26101819"]


def _to_legado_field_rule(rule: FieldRule) -> str:
    """Map v1 FieldRule into Legado AnalyzeByJSoup rule string.

    When scope == 'self', Legado's AnalyzeByJSoup throws on `@css:@...` because
    `element.select("")` is invalid; Mode.Default `text` or `<attr>` targets the
    current list element directly.
    """
    if rule.scope == "self":
        return "text" if rule.extract == "text" else str(rule.attr)
    suffix = "text" if rule.extract == "text" else str(rule.attr)
    return f"@css:{rule.selector}@{suffix}"


def _to_legado_list_rule(selector: str) -> str:
    return f"@css:{selector}"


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
            selectors=["css_v1"],
            httpMethods=["GET"],
            charsets=["utf-8"],
            stages=["search", "detail", "toc", "content"],
        )

    def check(self, spec: SourceSpec, target_version: str = "3.26101819") -> AdapterCheckResult:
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

        if spec.search.method != "GET":
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="UNSUPPORTED_HTTP_METHOD",
                    message="Legado3Adapter v1 only exports GET search requests.",
                    fieldPath="search.method",
                )
            )

        if spec.search.charset != "utf-8":
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="adapter",
                    code="UNSUPPORTED_CHARSET",
                    message="Legado3Adapter v1 only supports utf-8 charset.",
                    fieldPath="search.charset",
                )
            )

        for fp, sel in (
            ("search.listSelector", spec.search.listSelector),
            ("toc.listSelector", spec.toc.listSelector),
        ):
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
        ]

        for fp, rule, _required in rule_fields:
            if rule is None:
                continue
            if rule.scope != "self" and rule.selector:
                try:
                    validate_css_selector(rule.selector)
                except SelectorValidationError as exc:
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="selector",
                            code=exc.code,
                            message=exc.message,
                            fieldPath=f"{fp}.selector",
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

        has_errors = any(d.severity == "error" for d in diagnostics)
        return AdapterCheckResult(
            ok=not has_errors,
            adapterId="legado-3",
            targetVersion=target_version,
            diagnostics=diagnostics,
        )

    def export(self, spec: SourceSpec, target_version: str = "3.26101819") -> ExportArtifact:
        check_res = self.check(spec, target_version)
        if not check_res.ok:
            raise AdapterExportError(check_res)

        search_url = spec.search.urlTemplate.replace("{keyword}", "{{key}}")

        rule_search: dict[str, Any] = {
            "bookList": _to_legado_list_rule(spec.search.listSelector),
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
            "chapterList": _to_legado_list_rule(spec.toc.listSelector),
            "chapterName": _to_legado_field_rule(spec.toc.title),
            "chapterUrl": _to_legado_field_rule(spec.toc.chapterUrl),
        }

        rule_content: dict[str, Any] = {
            "content": _to_legado_field_rule(spec.content.body),
        }
        if spec.content.title is not None:
            rule_content["title"] = _to_legado_field_rule(spec.content.title)

        book_source_obj = {
            "bookSourceComment": f"Generated by BookSource Studio (SourceSpec v{spec.schemaVersion}, id={spec.id})",
            "bookSourceName": spec.name,
            "bookSourceType": 0,
            "bookSourceUrl": spec.baseUrl.rstrip("/"),
            "customOrder": 0,
            "enabled": True,
            "enabledCookieJar": False,
            "enabledExplore": False,
            "lastUpdateTime": 0,
            "respondTime": 180000,
            "ruleBookInfo": rule_book_info,
            "ruleContent": rule_content,
            "ruleSearch": rule_search,
            "ruleToc": rule_toc,
            "searchUrl": search_url,
            "weight": 0,
        }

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
