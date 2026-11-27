"""SourceSpec v1 Pydantic model, JSON Schema export, and diagnostic validator."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal
from urllib.parse import parse_qs, urlparse
from uuid import UUID

import jsonschema
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .css_subset import SelectorValidationError, origin_of, parse_http_url_origin, validate_css_selector

_ATTR_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]*$")


def _semantic_error(code: str, message: str) -> ValueError:
    return ValueError(f"[SEMANTIC:{code}] {message}")


class FieldRule(BaseModel):
    """Single declarative CSS extraction rule for a scalar or item-relative field."""

    model_config = ConfigDict(extra="forbid")

    selector: str | None = Field(
        default=None,
        description="CSS selector within the v1 subset. Required unless scope is 'self'.",
    )
    extract: Literal["text", "attr"] = Field(
        description="Whether to extract normalized text or an element attribute.",
    )
    attr: str | None = Field(
        default=None,
        description="HTML attribute name when extract is 'attr'.",
    )
    scope: Literal["document", "item", "self"] = Field(
        default="document",
        description="Extraction root: whole page ('document'), list item ('item'), or item itself ('self').",
    )

    @field_validator("selector")
    @classmethod
    def _validate_selector_field(cls, v: str | None) -> str | None:
        if v is not None:
            validate_css_selector(v)
        return v

    @model_validator(mode="after")
    def _validate_rule(self) -> FieldRule:
        if self.extract == "attr":
            if not self.attr or not _ATTR_NAME_RE.match(self.attr):
                raise _semantic_error(
                    "INVALID_ATTR_RULE",
                    "FieldRule with extract='attr' requires a valid attribute name.",
                )
        elif self.attr is not None:
            raise _semantic_error(
                "UNEXPECTED_ATTR_NAME",
                "FieldRule with extract='text' must not specify 'attr'.",
            )

        if self.scope == "self":
            if self.selector is not None:
                raise _semantic_error(
                    "UNEXPECTED_SELF_SELECTOR",
                    "FieldRule with scope='self' must omit 'selector'.",
                )
        else:
            if not self.selector:
                raise _semantic_error(
                    "MISSING_SELECTOR",
                    f"FieldRule with scope='{self.scope}' requires a non-empty 'selector'.",
                )
        return self


class SearchStage(BaseModel):
    """Novel search page extraction stage (GET + UTF-8)."""

    model_config = ConfigDict(extra="forbid")

    method: Literal["GET"] = "GET"
    charset: Literal["utf-8"] = "utf-8"
    urlTemplate: str = Field(min_length=1, max_length=512)
    listSelector: str = Field(min_length=1, max_length=160)
    title: FieldRule
    bookUrl: FieldRule
    author: FieldRule | None = None

    @field_validator("listSelector")
    @classmethod
    def _validate_list_selector(cls, v: str) -> str:
        validate_css_selector(v)
        return v

    @field_validator("urlTemplate")
    @classmethod
    def _validate_url_template(cls, v: str) -> str:
        if v.count("{keyword}") != 1:
            raise _semantic_error(
                "INVALID_KEYWORD_TEMPLATE",
                "search.urlTemplate must contain exactly one '{keyword}' placeholder.",
            )
        probed = v.replace("{keyword}", "probe")
        origin, err_code, err_msg = parse_http_url_origin(probed)
        if err_code is not None or origin is None:
            code = err_code if err_code in ("INVALID_URL_PORT", "URL_USERINFO_FORBIDDEN") else "INVALID_SEARCH_URL"
            raise _semantic_error(code, err_msg or "search.urlTemplate must be an absolute https:// URL.")
        parsed = urlparse(probed)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            raise _semantic_error(
                "INVALID_SEARCH_URL",
                "search.urlTemplate must be an absolute https:// URL.",
            )
        if parsed.fragment:
            raise _semantic_error(
                "URL_FRAGMENT_FORBIDDEN",
                "search.urlTemplate must not contain a URL fragment.",
            )
        raw_query = urlparse(v).query
        query_params = parse_qs(raw_query, keep_blank_values=True)
        in_query_value = any(
            "{keyword}" in val for vals in query_params.values() for val in vals
        )
        if not in_query_value:
            raise _semantic_error(
                "KEYWORD_NOT_IN_QUERY_VALUE",
                "'{keyword}' must appear inside a query parameter value in search.urlTemplate.",
            )
        return v

    @model_validator(mode="after")
    def _validate_stage(self) -> SearchStage:
        for field_name in ("title", "bookUrl", "author"):
            rule = getattr(self, field_name)
            if rule is not None and rule.scope not in ("item", "self"):
                raise _semantic_error(
                    "INVALID_ITEM_SCOPE",
                    f"search.{field_name}.scope must be 'item' or 'self'.",
                )
        return self


class DetailStage(BaseModel):
    """Book detail page extraction stage."""

    model_config = ConfigDict(extra="forbid")

    title: FieldRule
    author: FieldRule | None = None
    description: FieldRule | None = None
    coverUrl: FieldRule | None = None
    tocUrl: FieldRule | None = None

    @model_validator(mode="after")
    def _validate_stage(self) -> DetailStage:
        for field_name in ("title", "author", "description", "coverUrl", "tocUrl"):
            rule = getattr(self, field_name)
            if rule is not None and rule.scope != "document":
                raise _semantic_error(
                    "INVALID_DOCUMENT_SCOPE",
                    f"detail.{field_name}.scope must be 'document'.",
                )
        return self


class TocStage(BaseModel):
    """Table of contents extraction stage."""

    model_config = ConfigDict(extra="forbid")

    listSelector: str = Field(min_length=1, max_length=160)
    title: FieldRule
    chapterUrl: FieldRule

    @field_validator("listSelector")
    @classmethod
    def _validate_list_selector(cls, v: str) -> str:
        validate_css_selector(v)
        return v

    @model_validator(mode="after")
    def _validate_stage(self) -> TocStage:
        for field_name in ("title", "chapterUrl"):
            rule = getattr(self, field_name)
            if rule.scope not in ("item", "self"):
                raise _semantic_error(
                    "INVALID_ITEM_SCOPE",
                    f"toc.{field_name}.scope must be 'item' or 'self'.",
                )
        return self


class ContentStage(BaseModel):
    """Chapter content extraction stage."""

    model_config = ConfigDict(extra="forbid")

    body: FieldRule
    title: FieldRule | None = None

    @model_validator(mode="after")
    def _validate_stage(self) -> ContentStage:
        for field_name in ("body", "title"):
            rule = getattr(self, field_name)
            if rule is not None and rule.scope != "document":
                raise _semantic_error(
                    "INVALID_DOCUMENT_SCOPE",
                    f"content.{field_name}.scope must be 'document'.",
                )
        return self


class SourceSpec(BaseModel):
    """Unified BookSource Studio SourceSpec v1 for declarative novel rules."""

    model_config = ConfigDict(extra="forbid")

    schemaVersion: Literal[1] = 1
    id: UUID
    kind: Literal["novel"] = "novel"
    name: str = Field(min_length=1, max_length=120)
    baseUrl: str = Field(min_length=8, max_length=256)
    search: SearchStage
    detail: DetailStage
    toc: TocStage
    content: ContentStage

    @field_validator("baseUrl")
    @classmethod
    def _validate_base_url(cls, v: str) -> str:
        origin, err_code, err_msg = parse_http_url_origin(v)
        if err_code is not None or origin is None:
            code = err_code if err_code in ("INVALID_URL_PORT", "URL_USERINFO_FORBIDDEN") else "INVALID_BASE_URL"
            raise _semantic_error(code, err_msg or "baseUrl must be an absolute https:// URL.")
        parsed = urlparse(v)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            raise _semantic_error(
                "INVALID_BASE_URL",
                "baseUrl must be an absolute https:// URL.",
            )
        if parsed.query or parsed.fragment:
            raise _semantic_error(
                "BASE_URL_HAS_QUERY_OR_FRAGMENT",
                "baseUrl must not contain query parameters or fragments.",
            )
        return v

    @model_validator(mode="after")
    def _validate_spec(self) -> SourceSpec:
        base_origin = origin_of(self.baseUrl)
        search_origin = origin_of(self.search.urlTemplate.replace("{keyword}", "probe"))
        if base_origin != search_origin:
            raise _semantic_error(
                "CROSS_ORIGIN_SEARCH_URL",
                f"search.urlTemplate origin '{search_origin}' must match baseUrl origin '{base_origin}'.",
            )
        return self


class Diagnostic(BaseModel):
    """Structured diagnostic anchored to a fieldPath."""

    model_config = ConfigDict(extra="forbid")

    severity: Literal["error", "warning"]
    category: Literal["schema", "semantic", "selector", "adapter", "runtime"]
    code: str
    message: str
    fieldPath: str


class ValidationResult(BaseModel):
    """Result of validating a raw SourceSpec payload."""

    model_config = ConfigDict(extra="forbid")

    valid: bool
    spec: SourceSpec | None = None
    diagnostics: list[Diagnostic] = Field(default_factory=list)


def export_json_schema() -> dict[str, Any]:
    """Export SourceSpec v1 JSON Schema (Draft 2020-12)."""
    schema = SourceSpec.model_json_schema()
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["$id"] = "https://booksource-studio.local/schemas/source_spec.v1.schema.json"
    return schema


def validate_with_json_schema(raw: dict[str, Any]) -> list[Diagnostic]:
    """Validate raw payload structurally against the exported JSON Schema."""
    schema = export_json_schema()
    validator = jsonschema.Draft202012Validator(schema)
    diagnostics: list[Diagnostic] = []
    for error in sorted(validator.iter_errors(raw), key=lambda e: list(e.path)):
        path = ".".join(str(p) for p in error.path) or "$"
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="schema",
                code="SCHEMA_VALIDATION_ERROR",
                message=error.message,
                fieldPath=path,
            )
        )
    return diagnostics


def _classify_pydantic_error(err: dict[str, Any]) -> tuple[str, str, str]:
    msg = str(err.get("msg", "Validation error"))
    loc = ".".join(str(part) for part in err.get("loc", ())) or "$"
    for prefix, category in (("[SELECTOR:", "selector"), ("[SEMANTIC:", "semantic")):
        if prefix in msg:
            after = msg.split(prefix, 1)[1]
            code, _, rest = after.partition("]")
            return category, code.strip(), rest.strip()
    return "schema", "SCHEMA_VALIDATION_ERROR", msg


def validate_source(raw: dict[str, Any]) -> ValidationResult:
    """Validate a raw dictionary into SourceSpec v1 with structured diagnostics."""
    if not isinstance(raw, dict):
        return ValidationResult(
            valid=False,
            spec=None,
            diagnostics=[
                Diagnostic(
                    severity="error",
                    category="schema",
                    code="SCHEMA_VALIDATION_ERROR",
                    message="SourceSpec input must be a JSON object.",
                    fieldPath="$",
                )
            ],
        )

    try:
        spec = SourceSpec.model_validate(raw)
        return ValidationResult(valid=True, spec=spec, diagnostics=[])
    except ValidationError as exc:
        diagnostics: list[Diagnostic] = []
        for err in exc.errors():
            category, code, message = _classify_pydantic_error(err)
            field_path = ".".join(str(p) for p in err.get("loc", ())) or "$"
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category=category,  # type: ignore[arg-type]
                    code=code,
                    message=message,
                    fieldPath=field_path,
                )
            )
        return ValidationResult(valid=False, spec=None, diagnostics=diagnostics)
    except SelectorValidationError as exc:
        return ValidationResult(
            valid=False,
            spec=None,
            diagnostics=[
                Diagnostic(
                    severity="error",
                    category="selector",
                    code=exc.code,
                    message=exc.message,
                    fieldPath="$",
                )
            ],
        )


def _strip_none(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _strip_none(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [_strip_none(v) for v in obj]
    return obj


def canonical_spec_sha256(spec: dict[str, Any]) -> str:
    """Compute canonical SHA-256 digest of a SourceSpec dictionary ignoring null optional fields."""
    canonical = json.dumps(_strip_none(spec), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def canonical_spec_without_id(spec: dict[str, Any]) -> dict[str, Any]:
    """Return a normalized SourceSpec copy without local source id for cross-project diffing."""
    cleaned = _strip_none(spec)
    if isinstance(cleaned, dict):
        return {k: v for k, v in cleaned.items() if k != "id"}
    return {}
