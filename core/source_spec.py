"""SourceSpec v1 Pydantic model, JSON Schema export, and diagnostic validator."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal
from urllib.parse import parse_qs, parse_qsl, urlparse
from uuid import UUID

import jsonschema
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .css_subset import SelectorValidationError, origin_of, parse_http_url_origin, validate_css_selector
from .rule_engines import (
    MAX_REPLACE_RULES,
    MAX_REPLACEMENT_LENGTH,
    RegexFlags,
    RuleType,
    SampleFormat,
    normalize_regex_flags,
    validate_jsonpath_expression,
    validate_regex_replace_rule,
    validate_regex_rule,
    validate_xpath_expression,
)

CharsetName = Literal["utf-8", "gbk"]

_ATTR_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]*$")
DEFAULT_CONTENT_MAX_PAGES = 20
MAX_CONTENT_MAX_PAGES = 50


def _semantic_error(code: str, message: str, *, field_path: str | None = None) -> ValueError:
    if field_path:
        return ValueError(f"[SEMANTIC:{code}@{field_path}] {message}")
    return ValueError(f"[SEMANTIC:{code}] {message}")


class RegexRule(BaseModel):
    """Optional post-extraction regex match/capture rule applied to extracted text."""

    model_config = ConfigDict(extra="forbid")

    pattern: str = Field(description="Regular expression pattern applied to extracted text.")
    group: int = Field(
        default=0,
        description="Capture group index (0 = full match, 1..20 = capturing group).",
    )
    flags: RegexFlags | None = Field(
        default=None,
        description="Optional regex flags subset from 'i', 'm', 's'.",
    )

    @field_validator("flags", mode="before")
    @classmethod
    def _validate_flags(cls, v: Any) -> RegexFlags | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("[SELECTOR:REGEX_INVALID_FLAGS] Regex flags must be a string.")
        try:
            return normalize_regex_flags(v)
        except SelectorValidationError as exc:
            raise ValueError(f"[SELECTOR:{exc.code}] {exc.message}") from exc

    @model_validator(mode="after")
    def _validate_regex(self) -> RegexRule:
        try:
            validate_regex_rule(self.pattern, group=self.group, flags=self.flags)
        except SelectorValidationError as exc:
            sub = ".group" if exc.code == "REGEX_GROUP_OUT_OF_RANGE" else ".pattern"
            raise ValueError(f"[SELECTOR:{exc.code}@{sub}] {exc.message}") from exc
        return self


def _rule_sample_format(rule_type: RuleType) -> SampleFormat:
    return "json" if rule_type == "jsonpath" else "html"


def _validate_list_selector_by_type(list_selector: str, list_rule_type: RuleType) -> None:
    try:
        if list_rule_type == "css_v1":
            validate_css_selector(list_selector)
        elif list_rule_type == "xpath":
            validate_xpath_expression(list_selector, scope="document", require_elements=True)
        else:
            validate_jsonpath_expression(list_selector)
    except SelectorValidationError as exc:
        raise ValueError(f"[SELECTOR:{exc.code}@.listSelector] {exc.message}") from exc


def _validate_stage_format_consistency(stage_name: str, rules: list[tuple[str, RuleType]]) -> None:
    if not rules:
        return
    base_fp, base_rt = rules[0]
    base_fmt = _rule_sample_format(base_rt)
    for fp, rt in rules[1:]:
        fmt = _rule_sample_format(rt)
        if fmt != base_fmt:
            raise _semantic_error(
                "MIXED_STAGE_SAMPLE_FORMAT",
                (
                    f"Stage '{stage_name}' cannot mix JSONPath ({'json' if fmt == 'json' else 'html'}) "
                    f"and HTML CSS/XPath rules in the same stage ('{base_fp}' is {base_rt}, '{fp}' is {rt})."
                ),
                field_path=f".{fp}.ruleType",
            )


class RegexReplaceRule(BaseModel):
    """Optional post-extraction regex purification/replacement rule (Legado ##pat##repl semantics)."""

    model_config = ConfigDict(extra="forbid")

    pattern: str = Field(description="Regular expression pattern to replace globally.")
    replacement: str = Field(
        default="",
        max_length=MAX_REPLACEMENT_LENGTH,
        description="Replacement text (supports $1..$9 group backreferences; empty removes matches).",
    )
    flags: RegexFlags | None = Field(
        default=None,
        description="Optional regex flags subset from 'i', 'm', 's'.",
    )

    @field_validator("flags", mode="before")
    @classmethod
    def _validate_flags(cls, v: Any) -> RegexFlags | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("[SELECTOR:REGEX_INVALID_FLAGS] Regex flags must be a string.")
        try:
            return normalize_regex_flags(v)
        except SelectorValidationError as exc:
            raise ValueError(f"[SELECTOR:{exc.code}] {exc.message}") from exc

    @model_validator(mode="after")
    def _validate_replace(self) -> RegexReplaceRule:
        try:
            validate_regex_replace_rule(self.pattern, self.replacement, flags=self.flags)
        except SelectorValidationError as exc:
            sub = ".replacement" if exc.code in ("REGEX_INVALID_REPLACEMENT", "REGEX_REPLACEMENT_TOO_LONG", "REGEX_GROUP_OUT_OF_RANGE") else ".pattern"
            raise ValueError(f"[SELECTOR:{exc.code}@{sub}] {exc.message}") from exc
        return self


class RequestHeaders(BaseModel):
    """Strict allowlist of non-sensitive HTTP request headers."""

    model_config = ConfigDict(extra="forbid")

    userAgent: str | None = Field(default=None, min_length=1, max_length=300)
    referer: str | None = Field(default=None, min_length=8, max_length=256)
    acceptLanguage: str | None = Field(default=None, min_length=1, max_length=100)

    @field_validator("userAgent", "acceptLanguage")
    @classmethod
    def _validate_plain_header(cls, v: str | None) -> str | None:
        if v is None:
            return None
        clean = v.strip()
        if not clean or any(ord(ch) < 32 or ord(ch) == 127 for ch in clean):
            raise _semantic_error("INVALID_REQUEST_HEADER", "Header value must be non-empty without control characters.")
        return clean

    @field_validator("referer")
    @classmethod
    def _validate_referer(cls, v: str | None) -> str | None:
        if v is None:
            return None
        clean = v.strip()
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in clean):
            raise _semantic_error("INVALID_REQUEST_HEADER", "Referer header must not contain control characters.")
        origin, err_code, err_msg = parse_http_url_origin(clean)
        if err_code is not None or origin is None:
            raise _semantic_error(
                err_code if err_code in ("INVALID_URL_PORT", "URL_USERINFO_FORBIDDEN") else "INVALID_REQUEST_HEADER",
                err_msg or "Referer must be an absolute http:// or https:// URL without credentials.",
            )
        if not origin.startswith(("http://", "https://")):
            raise _semantic_error(
                "INVALID_REQUEST_HEADER",
                "Referer must be an absolute http:// or https:// URL without credentials.",
            )
        return clean


class FieldRule(BaseModel):
    """Single declarative extraction rule (css_v1, xpath, or jsonpath) plus optional regex & replaceRules."""

    model_config = ConfigDict(extra="forbid")

    ruleType: RuleType | None = Field(
        default=None,
        description="Extraction rule engine: 'css_v1' (default when omitted), 'xpath', or 'jsonpath'.",
    )
    selector: str | None = Field(
        default=None,
        description="CSS selector, XPath, or JSONPath expression. Required unless scope is 'self'.",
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
    regex: RegexRule | None = Field(
        default=None,
        description="Optional post-extraction regex match/capture rule applied to extracted text.",
    )
    replaceRules: list[RegexReplaceRule] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_REPLACE_RULES,
        description="Optional ordered regex purification/replacement rules applied after extraction.",
    )

    def effective_rule_type(self) -> RuleType:
        return self.ruleType or "css_v1"

    @model_validator(mode="after")
    def _validate_rule(self) -> FieldRule:
        rtype = self.effective_rule_type()
        if rtype == "jsonpath":
            if self.extract == "attr":
                raise _semantic_error(
                    "JSONPATH_ATTR_UNSUPPORTED",
                    "FieldRule with ruleType='jsonpath' must use extract='text'.",
                    field_path=".extract",
                )
            if self.attr is not None:
                raise _semantic_error(
                    "JSONPATH_ATTR_UNSUPPORTED",
                    "FieldRule with ruleType='jsonpath' must not specify 'attr'.",
                    field_path=".attr",
                )
        else:
            if self.extract == "attr":
                if not self.attr or not _ATTR_NAME_RE.match(self.attr):
                    raise _semantic_error(
                        "INVALID_ATTR_RULE",
                        "FieldRule with extract='attr' requires a valid attribute name.",
                        field_path=".attr",
                    )
            elif self.attr is not None:
                raise _semantic_error(
                    "UNEXPECTED_ATTR_NAME",
                    "FieldRule with extract='text' must not specify 'attr'.",
                    field_path=".attr",
                )

        if self.scope == "self":
            if self.selector is not None:
                raise _semantic_error(
                    "UNEXPECTED_SELF_SELECTOR",
                    "FieldRule with scope='self' must omit 'selector'.",
                    field_path=".selector",
                )
        else:
            if not self.selector:
                raise _semantic_error(
                    "MISSING_SELECTOR",
                    f"FieldRule with scope='{self.scope}' requires a non-empty 'selector'.",
                    field_path=".selector",
                )
            try:
                if rtype == "css_v1":
                    validate_css_selector(self.selector)
                elif rtype == "xpath":
                    validate_xpath_expression(
                        self.selector,
                        scope=self.scope,
                        require_elements=(self.extract == "attr"),
                        attr_conflict_code="XPATH_ATTR_EXTRACT_CONFLICT",
                    )
                else:
                    validate_jsonpath_expression(self.selector)
            except SelectorValidationError as exc:
                sub = ".extract" if exc.code == "XPATH_ATTR_EXTRACT_CONFLICT" else ".selector"
                raise ValueError(f"[SELECTOR:{exc.code}@{sub}] {exc.message}") from exc
        return self


class SearchFormField(BaseModel):
    """Ordered key-value form field for POST application/x-www-form-urlencoded search."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    value: str = Field(max_length=512)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        if any(ch in v for ch in ("\r", "\n")) or not v.strip():
            raise _semantic_error(
                "INVALID_FORM_FIELD_NAME",
                "search.formFields[].name must be non-empty and must not contain newlines.",
            )
        if "{keyword}" in v:
            raise _semantic_error(
                "KEYWORD_IN_FORM_FIELD_NAME_FORBIDDEN",
                "'{keyword}' must not appear in a POST form field name.",
            )
        return v

    @field_validator("value")
    @classmethod
    def _validate_value(cls, v: str) -> str:
        if any(ch in v for ch in ("\r", "\n")):
            raise _semantic_error(
                "INVALID_FORM_FIELD_VALUE",
                "search.formFields[].value must not contain newlines.",
            )
        return v


class SearchStage(BaseModel):
    """Novel search page extraction stage (GET/POST, UTF-8/GBK, optional explicit cross-origin)."""

    model_config = ConfigDict(extra="forbid")

    method: Literal["GET", "POST"] = "GET"
    charset: CharsetName = "utf-8"
    responseCharset: CharsetName | None = None
    allowedOrigin: str | None = None
    urlTemplate: str = Field(min_length=1, max_length=512)
    checkKeyword: str | None = Field(default=None, min_length=1, max_length=60)
    formFields: list[SearchFormField] | None = Field(default=None, min_length=1, max_length=32)
    listRuleType: RuleType | None = Field(
        default=None,
        description="List rule engine: 'css_v1' (default when omitted), 'xpath', or 'jsonpath'.",
    )
    listSelector: str = Field(min_length=1, max_length=240)
    title: FieldRule
    bookUrl: FieldRule
    author: FieldRule | None = None

    def effective_list_rule_type(self) -> RuleType:
        return self.listRuleType or "css_v1"

    @field_validator("allowedOrigin")
    @classmethod
    def _validate_allowed_origin(cls, v: str | None) -> str | None:
        if v is None:
            return None
        candidate = v.strip()
        if not candidate:
            raise _semantic_error(
                "INVALID_ALLOWED_ORIGIN",
                "search.allowedOrigin must be an exact http:// or https://<host>[:<port>] origin.",
            )
        origin, err_code, err_msg = parse_http_url_origin(candidate)
        if err_code is not None or origin is None:
            code = (
                err_code
                if err_code in ("INVALID_URL_PORT", "URL_USERINFO_FORBIDDEN")
                else "INVALID_ALLOWED_ORIGIN"
            )
            raise _semantic_error(
                code,
                err_msg or "search.allowedOrigin must be an exact http:// or https://<host>[:<port>] origin.",
            )
        parsed = urlparse(candidate)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            raise _semantic_error(
                "INVALID_ALLOWED_ORIGIN",
                "search.allowedOrigin must use the http:// or https:// scheme with a valid host.",
            )
        if parsed.path or parsed.params or parsed.query or parsed.fragment:
            raise _semantic_error(
                "INVALID_ALLOWED_ORIGIN",
                "search.allowedOrigin must be an exact origin without path, query, or fragment.",
            )
        return origin

    @field_validator("checkKeyword")
    @classmethod
    def _validate_check_keyword(cls, v: str | None) -> str | None:
        if v is None:
            return None
        clean = v.strip()
        if not clean or any(ch in clean for ch in ("\r", "\n")):
            raise _semantic_error(
                "INVALID_CHECK_KEYWORD",
                "search.checkKeyword must be non-empty and must not contain newlines.",
            )
        return clean

    @field_validator("urlTemplate")
    @classmethod
    def _validate_url_template(cls, v: str) -> str:
        probed = v.replace("{keyword}", "probe").replace("{page}", "1")
        origin, err_code, err_msg = parse_http_url_origin(probed)
        if err_code is not None or origin is None:
            code = err_code if err_code in ("INVALID_URL_PORT", "URL_USERINFO_FORBIDDEN") else "INVALID_SEARCH_URL"
            raise _semantic_error(code, err_msg or "search.urlTemplate must be an absolute http:// or https:// URL.")
        parsed = urlparse(probed)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            raise _semantic_error(
                "INVALID_SEARCH_URL",
                "search.urlTemplate must be an absolute http:// or https:// URL.",
            )
        if parsed.fragment:
            raise _semantic_error(
                "URL_FRAGMENT_FORBIDDEN",
                "search.urlTemplate must not contain a URL fragment.",
            )
        return v

    @model_validator(mode="after")
    def _validate_stage(self) -> SearchStage:
        parsed_raw = urlparse(self.urlTemplate)
        raw_query = parsed_raw.query
        raw_path = parsed_raw.path
        if "{keyword}" in (parsed_raw.netloc or "") or "{page}" in (parsed_raw.netloc or ""):
            raise _semantic_error(
                "PLACEHOLDER_IN_HOST_FORBIDDEN",
                "Placeholders '{keyword}' and '{page}' must not appear in URL scheme or host.",
                field_path="search.urlTemplate",
            )
        if self.method == "GET":
            if self.formFields is not None:
                raise _semantic_error(
                    "FORM_FIELDS_FORBIDDEN_FOR_GET",
                    "search.formFields must be omitted when search.method is 'GET'.",
                    field_path="search.formFields",
                )
            if self.urlTemplate.count("{keyword}") != 1:
                raise _semantic_error(
                    "INVALID_KEYWORD_TEMPLATE",
                    "search.urlTemplate must contain exactly one '{keyword}' placeholder.",
                    field_path="search.urlTemplate",
                )
            query_params = parse_qs(raw_query, keep_blank_values=True)
            in_query_value = any(
                "{keyword}" in val for vals in query_params.values() for val in vals
            )
            in_path = "{keyword}" in raw_path
            if not in_query_value and not in_path:
                raise _semantic_error(
                    "KEYWORD_NOT_IN_QUERY_VALUE",
                    "'{keyword}' must appear inside a query parameter value or URL path segment in search.urlTemplate.",
                    field_path="search.urlTemplate",
                )
            page_count = self.urlTemplate.count("{page}")
            if page_count > 1:
                raise _semantic_error(
                    "INVALID_PAGE_TEMPLATE",
                    "search.urlTemplate may contain at most one '{page}' placeholder.",
                    field_path="search.urlTemplate",
                )
            if page_count == 1:
                page_in_query = any("{page}" in val for vals in query_params.values() for val in vals)
                if not page_in_query and "{page}" not in raw_path:
                    raise _semantic_error(
                        "INVALID_PAGE_TEMPLATE",
                        "'{page}' must appear inside a query parameter value or URL path segment.",
                        field_path="search.urlTemplate",
                    )
        else:
            if "{keyword}" in self.urlTemplate:
                raise _semantic_error(
                    "KEYWORD_IN_POST_URL_FORBIDDEN",
                    "search.urlTemplate must not contain '{keyword}' when search.method is 'POST'; place '{keyword}' in search.formFields.",
                    field_path="search.urlTemplate",
                )
            if not self.formFields:
                raise _semantic_error(
                    "MISSING_POST_FORM_FIELDS",
                    "search.formFields is required and must be non-empty when search.method is 'POST'.",
                    field_path="search.formFields",
                )
            kw_count = sum(f.value.count("{keyword}") for f in self.formFields)
            if kw_count != 1:
                raise _semantic_error(
                    "INVALID_POST_KEYWORD_TEMPLATE",
                    "search.formFields values must contain exactly one '{keyword}' placeholder in total.",
                    field_path="search.formFields",
                )
            page_total = self.urlTemplate.count("{page}") + sum(f.value.count("{page}") for f in self.formFields)
            if page_total > 1:
                raise _semantic_error(
                    "INVALID_PAGE_TEMPLATE",
                    "POST search may contain at most one '{page}' placeholder across urlTemplate and formFields.",
                    field_path="search.formFields",
                )
            for idx, field_item in enumerate(self.formFields):
                if "{page}" in field_item.name:
                    raise _semantic_error(
                        "INVALID_PAGE_TEMPLATE",
                        "'{page}' must not appear in a POST form field name.",
                        field_path=f"search.formFields[{idx}].name",
                    )
                try:
                    field_item.name.encode(self.charset)
                except UnicodeEncodeError as exc:
                    raise _semantic_error(
                        "FORM_FIELD_CHARSET_UNENCODABLE",
                        f"search.formFields[{idx}].name cannot be encoded with charset '{self.charset}'.",
                        field_path=f"search.formFields[{idx}].name",
                    ) from exc
                static_val = field_item.value.replace("{keyword}", "").replace("{page}", "")
                try:
                    static_val.encode(self.charset)
                except UnicodeEncodeError as exc:
                    raise _semantic_error(
                        "FORM_FIELD_CHARSET_UNENCODABLE",
                        f"search.formFields[{idx}].value cannot be encoded with charset '{self.charset}'.",
                        field_path=f"search.formFields[{idx}].value",
                    ) from exc

        _validate_list_selector_by_type(self.listSelector, self.effective_list_rule_type())
        stage_rules: list[tuple[str, RuleType]] = [("listSelector", self.effective_list_rule_type())]
        for field_name in ("title", "bookUrl", "author"):
            rule = getattr(self, field_name)
            if rule is not None:
                stage_rules.append((field_name, rule.effective_rule_type()))
                if rule.scope not in ("item", "self"):
                    raise _semantic_error(
                        "INVALID_ITEM_SCOPE",
                        f"search.{field_name}.scope must be 'item' or 'self'.",
                        field_path=f"search.{field_name}.scope",
                    )
        _validate_stage_format_consistency("search", stage_rules)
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
        stage_rules: list[tuple[str, RuleType]] = []
        for field_name in ("title", "author", "description", "coverUrl", "tocUrl"):
            rule = getattr(self, field_name)
            if rule is not None:
                stage_rules.append((field_name, rule.effective_rule_type()))
                if rule.scope != "document":
                    raise _semantic_error(
                        "INVALID_DOCUMENT_SCOPE",
                        f"detail.{field_name}.scope must be 'document'.",
                        field_path=f".{field_name}.scope",
                    )
        _validate_stage_format_consistency("detail", stage_rules)
        return self


class TocStage(BaseModel):
    """Table of contents extraction stage."""

    model_config = ConfigDict(extra="forbid")

    listRuleType: RuleType | None = Field(
        default=None,
        description="List rule engine: 'css_v1' (default when omitted), 'xpath', or 'jsonpath'.",
    )
    listSelector: str = Field(min_length=1, max_length=240)
    title: FieldRule
    chapterUrl: FieldRule
    nextPageUrl: FieldRule | None = None
    reverse: bool | None = Field(
        default=None,
        description="Reverse the extracted (merged, deduplicated) chapter list order (Legado '-' prefix).",
    )

    def effective_list_rule_type(self) -> RuleType:
        return self.listRuleType or "css_v1"

    @model_validator(mode="after")
    def _validate_stage(self) -> TocStage:
        _validate_list_selector_by_type(self.listSelector, self.effective_list_rule_type())
        stage_rules: list[tuple[str, RuleType]] = [("listSelector", self.effective_list_rule_type())]
        for field_name in ("title", "chapterUrl"):
            rule = getattr(self, field_name)
            stage_rules.append((field_name, rule.effective_rule_type()))
            if rule.scope not in ("item", "self"):
                raise _semantic_error(
                    "INVALID_ITEM_SCOPE",
                    f"toc.{field_name}.scope must be 'item' or 'self'.",
                    field_path=f".{field_name}.scope",
                )
        if self.nextPageUrl is not None:
            rule = self.nextPageUrl
            if (
                rule.scope != "document" or rule.effective_rule_type() not in ("css_v1", "xpath")
                or rule.extract != "attr" or rule.attr != "href" or rule.regex is not None
                or rule.replaceRules is not None
            ):
                raise _semantic_error(
                    "INVALID_TOC_NEXT_PAGE_RULE",
                    "目录下一页须使用文档范围的 CSS 或 XPath 提取 href。",
                    field_path=".nextPageUrl",
                )
            stage_rules.append(("nextPageUrl", rule.effective_rule_type()))
        _validate_stage_format_consistency("toc", stage_rules)
        return self


class ContentPaginationRule(BaseModel):
    """Intra-chapter pagination rule for multi-page chapter bodies."""

    model_config = ConfigDict(extra="forbid")

    nextPageUrl: FieldRule
    maxPages: int = Field(
        default=DEFAULT_CONTENT_MAX_PAGES,
        ge=2,
        le=MAX_CONTENT_MAX_PAGES,
        description="Maximum number of pages (including page 1) allowed within a single chapter.",
    )

    @model_validator(mode="after")
    def _validate_pagination(self) -> ContentPaginationRule:
        if self.nextPageUrl.scope != "document":
            raise _semantic_error(
                "INVALID_DOCUMENT_SCOPE",
                "content.pagination.nextPageUrl.scope must be 'document'.",
            )
        return self


class ContentStage(BaseModel):
    """Chapter content extraction stage."""

    model_config = ConfigDict(extra="forbid")

    body: FieldRule
    title: FieldRule | None = None
    pagination: ContentPaginationRule | None = None
    replaceRegex: list[RegexReplaceRule] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_REPLACE_RULES,
        description="Ordered regex purification rules applied to merged chapter body (Legado ruleContent.replaceRegex).",
    )

    @model_validator(mode="after")
    def _validate_stage(self) -> ContentStage:
        stage_rules: list[tuple[str, RuleType]] = []
        for field_name in ("body", "title"):
            rule = getattr(self, field_name)
            if rule is not None:
                stage_rules.append((field_name, rule.effective_rule_type()))
                if rule.scope != "document":
                    raise _semantic_error(
                        "INVALID_DOCUMENT_SCOPE",
                        f"content.{field_name}.scope must be 'document'.",
                        field_path=f".{field_name}.scope",
                    )
        if self.pagination is not None:
            stage_rules.append(("pagination.nextPageUrl", self.pagination.nextPageUrl.effective_rule_type()))
        _validate_stage_format_consistency("content", stage_rules)
        return self


_EXPLORE_FORBIDDEN_TOKENS = ("::", "&&", "\r", "\n")


class ExploreCategory(BaseModel):
    """Single explore/discovery category entry compatible with Legado exploreUrl."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=80)
    url: str = Field(min_length=8, max_length=512)

    @field_validator("title")
    @classmethod
    def _validate_title(cls, v: str) -> str:
        clean = v.strip()
        if not clean or any(tok in clean for tok in _EXPLORE_FORBIDDEN_TOKENS):
            raise _semantic_error(
                "INVALID_EXPLORE_CATEGORY_TITLE",
                "explore category title must be non-empty and must not contain '::', '&&', or newlines.",
            )
        return clean

    @field_validator("url")
    @classmethod
    def _validate_url(cls, v: str) -> str:
        clean = v.strip()
        if any(tok in clean for tok in _EXPLORE_FORBIDDEN_TOKENS):
            raise _semantic_error(
                "INVALID_EXPLORE_URL",
                "explore category url must not contain '::', '&&', or newlines.",
            )
        if clean.count("{page}") > 1:
            raise _semantic_error(
                "INVALID_PAGE_TEMPLATE",
                "explore category url may contain at most one '{page}' placeholder.",
            )
        raw_parsed = urlparse(clean)
        if "{page}" in (raw_parsed.netloc or ""):
            raise _semantic_error(
                "PLACEHOLDER_IN_HOST_FORBIDDEN",
                "'{page}' must not appear in URL scheme or host.",
            )
        probed = clean.replace("{page}", "1")
        origin, err_code, err_msg = parse_http_url_origin(probed)
        if err_code is not None or origin is None:
            code = err_code if err_code in ("INVALID_URL_PORT", "URL_USERINFO_FORBIDDEN") else "INVALID_EXPLORE_URL"
            raise _semantic_error(code, err_msg or "explore category url must be an absolute http:// or https:// URL.")
        parsed = urlparse(probed)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            raise _semantic_error(
                "INVALID_EXPLORE_URL",
                "explore category url must be an absolute http:// or https:// URL.",
            )
        if parsed.fragment:
            raise _semantic_error(
                "URL_FRAGMENT_FORBIDDEN",
                "explore category url must not contain a URL fragment.",
            )
        return clean


class ExploreStage(BaseModel):
    """Optional novel explore/discovery page extraction stage (GET + UTF-8)."""

    model_config = ConfigDict(extra="forbid")

    method: Literal["GET"] = "GET"
    charset: Literal["utf-8"] = "utf-8"
    categories: list[ExploreCategory] = Field(min_length=1, max_length=20)
    listRuleType: RuleType | None = Field(
        default=None,
        description="List rule engine: 'css_v1' (default when omitted), 'xpath', or 'jsonpath'.",
    )
    listSelector: str = Field(min_length=1, max_length=240)
    title: FieldRule
    bookUrl: FieldRule
    author: FieldRule | None = None
    coverUrl: FieldRule | None = None
    description: FieldRule | None = None

    def effective_list_rule_type(self) -> RuleType:
        return self.listRuleType or "css_v1"

    @model_validator(mode="after")
    def _validate_stage(self) -> ExploreStage:
        _validate_list_selector_by_type(self.listSelector, self.effective_list_rule_type())
        stage_rules: list[tuple[str, RuleType]] = [("listSelector", self.effective_list_rule_type())]
        for field_name in ("title", "bookUrl", "author", "coverUrl", "description"):
            rule = getattr(self, field_name)
            if rule is not None:
                stage_rules.append((field_name, rule.effective_rule_type()))
                if rule.scope not in ("item", "self"):
                    raise _semantic_error(
                        "INVALID_ITEM_SCOPE",
                        f"explore.{field_name}.scope must be 'item' or 'self'.",
                        field_path=f".{field_name}.scope",
                    )
        _validate_stage_format_consistency("explore", stage_rules)
        return self


class SourceSpec(BaseModel):
    """Unified BookSource Studio SourceSpec v1 for declarative novel rules."""

    model_config = ConfigDict(extra="forbid")

    schemaVersion: Literal[1] = 1
    id: UUID
    kind: Literal["novel"] = "novel"
    name: str = Field(min_length=1, max_length=120)
    group: str | None = Field(default=None, min_length=1, max_length=60)
    bookUrlPattern: str | None = Field(default=None, min_length=1, max_length=240)
    allowedCoverOrigins: list[str] | None = Field(default=None, min_length=1, max_length=5)
    headers: RequestHeaders | None = None
    baseUrl: str = Field(min_length=8, max_length=256)
    responseCharset: CharsetName | None = None
    loginUrl: str | None = Field(default=None, min_length=8, max_length=256)
    search: SearchStage
    detail: DetailStage
    toc: TocStage
    content: ContentStage
    explore: ExploreStage | None = None

    @field_validator("group")
    @classmethod
    def _validate_group(cls, v: str | None) -> str | None:
        if v is None:
            return None
        clean = v.strip()
        if not clean or any(ch in clean for ch in ("\r", "\n")):
            raise _semantic_error("INVALID_SOURCE_GROUP", "group must be non-empty without newlines.")
        return clean

    @field_validator("bookUrlPattern")
    @classmethod
    def _validate_book_url_pattern(cls, v: str | None) -> str | None:
        if v is None:
            return None
        try:
            validate_regex_rule(v, group=0)
        except SelectorValidationError as exc:
            raise ValueError(f"[SELECTOR:{exc.code}@bookUrlPattern] {exc.message}") from exc
        return v

    @field_validator("allowedCoverOrigins")
    @classmethod
    def _validate_cover_origins(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        normalized: list[str] = []
        for idx, item in enumerate(v):
            clean = item.strip()
            origin, err_code, err_msg = parse_http_url_origin(clean)
            if err_code is not None or origin is None:
                raise _semantic_error(
                    err_code if err_code in ("INVALID_URL_PORT", "URL_USERINFO_FORBIDDEN") else "INVALID_COVER_ORIGIN",
                    err_msg or f"allowedCoverOrigins[{idx}] must be an exact http:// or https://<host>[:<port>] origin.",
                    field_path=f"allowedCoverOrigins[{idx}]",
                )
            parsed = urlparse(clean)
            if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname or parsed.path or parsed.params or parsed.query or parsed.fragment:
                raise _semantic_error(
                    "INVALID_COVER_ORIGIN",
                    f"allowedCoverOrigins[{idx}] must be an exact http:// or https://<host>[:<port>] origin without path, query, or fragment.",
                    field_path=f"allowedCoverOrigins[{idx}]",
                )
            if origin not in normalized:
                normalized.append(origin)
        return normalized

    @field_validator("baseUrl")
    @classmethod
    def _validate_base_url(cls, v: str) -> str:
        origin, err_code, err_msg = parse_http_url_origin(v)
        if err_code is not None or origin is None:
            code = err_code if err_code in ("INVALID_URL_PORT", "URL_USERINFO_FORBIDDEN") else "INVALID_BASE_URL"
            raise _semantic_error(code, err_msg or "baseUrl must be an absolute http:// or https:// URL.")
        parsed = urlparse(v)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            raise _semantic_error(
                "INVALID_BASE_URL",
                "baseUrl must be an absolute http:// or https:// URL.",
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
        if self.loginUrl is not None:
            parsed_login = urlparse(self.loginUrl)
            if (
                origin_of(self.loginUrl) != base_origin or parsed_login.query or parsed_login.fragment
                or parsed_login.username or parsed_login.password
                or any(char.isspace() or char in "<>{}\\," for char in self.loginUrl)
            ):
                raise _semantic_error(
                    "INVALID_READER_LOGIN_URL",
                    "登录地址须为同站点的 HTTPS 网页地址，且不能包含查询、片段或凭据。",
                    field_path="loginUrl",
                )
        expected_search_origin = self.search.allowedOrigin or base_origin
        search_origin = origin_of(self.search.urlTemplate.replace("{keyword}", "probe").replace("{page}", "1"))
        if expected_search_origin != search_origin:
            if self.search.allowedOrigin is not None:
                msg = (
                    f"search.urlTemplate origin '{search_origin}' must match declared "
                    f"search.allowedOrigin '{self.search.allowedOrigin}'."
                )
            else:
                msg = (
                    f"search.urlTemplate origin '{search_origin}' must match baseUrl origin '{base_origin}'."
                )
            raise _semantic_error(
                "CROSS_ORIGIN_SEARCH_URL",
                msg,
                field_path="search.urlTemplate",
            )
        if self.explore is not None:
            for idx, cat in enumerate(self.explore.categories):
                cat_origin = origin_of(cat.url.replace("{page}", "1"))
                if base_origin != cat_origin:
                    raise _semantic_error(
                        "CROSS_ORIGIN_EXPLORE_URL",
                        f"explore.categories[{idx}].url origin '{cat_origin}' must match baseUrl origin '{base_origin}'.",
                        field_path=f"explore.categories[{idx}].url",
                    )
        return self

    def effective_search_origin(self) -> str:
        """Return the exact authorized origin for initiating search requests."""
        base_origin = origin_of(self.baseUrl)
        assert base_origin is not None
        return self.search.allowedOrigin or base_origin

    def search_allowed_origins(self) -> tuple[str, ...]:
        """Return deduplicated allowed origins for search requests/redirects: (declared, base) or (base,)."""
        base_origin = origin_of(self.baseUrl)
        assert base_origin is not None
        declared = self.search.allowedOrigin
        if declared is not None and declared != base_origin:
            return (declared, base_origin)
        return (base_origin,)

    def stage_allowed_origins(self, stage: str) -> tuple[str, ...]:
        """Return allowed origins for a given stage; detail/toc/content/explore are strictly baseUrl origin."""
        if stage == "search":
            return self.search_allowed_origins()
        base_origin = origin_of(self.baseUrl)
        assert base_origin is not None
        return (base_origin,)

    def effective_search_request_charset(self) -> CharsetName:
        """Return the charset used to encode the search keyword and POST form fields."""
        return self.search.charset

    def effective_response_charset(self, stage: str = "detail") -> CharsetName:
        """Return the HTML response decoding charset for the given stage (default 'utf-8')."""
        if stage == "search" and self.search.responseCharset is not None:
            return self.search.responseCharset
        return self.responseCharset or "utf-8"

    def stage_expected_sample_format(self, stage: str) -> SampleFormat:
        """Return expected sample document format ('html' or 'json') for the given stage."""
        if stage == "search":
            return _rule_sample_format(self.search.effective_list_rule_type())
        if stage == "detail":
            return _rule_sample_format(self.detail.title.effective_rule_type())
        if stage == "toc":
            return _rule_sample_format(self.toc.effective_list_rule_type())
        if stage == "content":
            return _rule_sample_format(self.content.body.effective_rule_type())
        if stage == "explore" and self.explore is not None:
            return _rule_sample_format(self.explore.effective_list_rule_type())
        return "html"

    def search_keyword_target(self) -> dict[str, str]:
        """Return the explicit location and parameter/field name that carries '{keyword}'."""
        if self.search.method == "POST":
            for field_item in self.search.formFields or []:
                if "{keyword}" in field_item.value:
                    return {"location": "form", "fieldName": field_item.name}
            return {"location": "form", "fieldName": ""}
        parsed_tpl = urlparse(self.search.urlTemplate)
        raw_query = parsed_tpl.query
        for key, val in parse_qsl(raw_query, keep_blank_values=True):
            if "{keyword}" in val:
                return {"location": "query", "paramName": key}
        if "{keyword}" in parsed_tpl.path:
            return {"location": "path", "paramName": ""}
        return {"location": "query", "paramName": ""}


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


def _format_pydantic_loc(loc: tuple[Any, ...] | list[Any]) -> str:
    if not loc:
        return "$"
    parts: list[str] = []
    for part in loc:
        if isinstance(part, int):
            if parts:
                parts[-1] = f"{parts[-1]}[{part}]"
            else:
                parts.append(f"[{part}]")
        else:
            parts.append(str(part))
    return ".".join(parts) or "$"


_DIAG_TAG_RE = re.compile(r"^([^\s\[\]]+(?:\[\d+\][^\s\[\]]*)*)\]\s*(.*)$", re.DOTALL)


def _classify_pydantic_error(err: dict[str, Any]) -> tuple[str, str, str, str]:
    msg = str(err.get("msg", "Validation error"))
    field_path = _format_pydantic_loc(err.get("loc", ()))
    for prefix, category in (("[SELECTOR:", "selector"), ("[SEMANTIC:", "semantic")):
        if prefix in msg:
            after = msg.split(prefix, 1)[1]
            matched = _DIAG_TAG_RE.match(after)
            if matched:
                code_part, rest = matched.group(1), matched.group(2)
            else:
                code_part, _, rest = after.partition("]")
            if "@" in code_part:
                code, _, override_fp = code_part.partition("@")
                override_clean = override_fp.strip()
                if override_clean.startswith("."):
                    field_path = (
                        f"{field_path}{override_clean}"
                        if field_path and field_path != "$"
                        else override_clean.lstrip(".")
                    )
                elif override_clean:
                    field_path = override_clean
            else:
                code = code_part
            return category, code.strip(), rest.strip(), field_path
    return "schema", "SCHEMA_VALIDATION_ERROR", msg, field_path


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
            category, code, message, field_path = _classify_pydantic_error(err)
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
