"""Read-only reverse importer from external Legado 3 JSON book sources into SourceSpec v1.

Zero JavaScript execution: script rules (@js:, <js>, @webjs, jsLib), unsafe headers,
and non-declarative JSOUP/connector syntax are reported as explicit diagnostics.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal
from urllib.parse import parse_qsl, urlparse
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from .css_subset import SelectorValidationError, origin_of, parse_http_url_origin, validate_css_selector
from .rule_engines import validate_jsonpath_expression, validate_regex_replace_rule, validate_xpath_expression
from .source_spec import validate_source

_JS_MARKER_RE = re.compile(r"@js:|<js>|</js>|java\.", re.IGNORECASE)
_WEBJS_MARKER_RE = re.compile(r"@webjs\b|\bwebJs\b", re.IGNORECASE)
_JSOUP_DEFAULT_RE = re.compile(r"^(?:class|id|tag|text|children)\.", re.IGNORECASE)
_CONNECTOR_RE = re.compile(r"&&|\|\||%%")
_PUT_GET_RE = re.compile(r"@put:|@get:", re.IGNORECASE)
_SAFE_HEADER_MAP = {
    "user-agent": "userAgent",
    "referer": "referer",
    "accept-language": "acceptLanguage",
}


class LegadoImportDiagnostic(BaseModel):
    """Structured diagnostic emitted while reverse-importing an external Legado JSON source."""

    model_config = ConfigDict(extra="forbid")

    severity: Literal["warning", "error"]
    code: str
    fieldPath: str
    message: str
    rawValue: str | None = None


_CRYPTO_MARKER_RE = re.compile(r"\b(?:privPkcs8|CryptoJS|AES|decrypt|PKCS\d*|RSA)\b", re.IGNORECASE)
_PRIVATE_API_RE = re.compile(r"(?:api-www\.|app-api\.|minipapi\.|/api/)", re.IGNORECASE)
_COMIC_NAME_RE = re.compile(r"(?:漫画|漫读|漫畫|comic|wnacg)", re.IGNORECASE)


def screen_legado_source(src: dict[str, Any]) -> tuple[Literal["ok", "caution", "discourage"], list[dict[str, str]]]:
    """Static pre-screen of an external Legado JSON source (zero JS execution)."""
    advisories: list[dict[str, str]] = []
    verdict: Literal["ok", "caution", "discourage"] = "ok"

    def _add(level: Literal["caution", "discourage"], code: str, message: str) -> None:
        nonlocal verdict
        advisories.append({"level": level, "code": code, "message": message})
        if level == "discourage":
            verdict = "discourage"
        elif verdict == "ok":
            verdict = "caution"

    btype = src.get("bookSourceType")
    if btype not in (None, 0, "0"):
        _add(
            "discourage",
            "NON_NOVEL_SOURCE_TYPE",
            "非纯文本小说源（漫画/有声/文件下载），BookSource Studio 仅面向小说文本书源。",
        )
    elif _COMIC_NAME_RE.search(str(src.get("bookSourceName") or "")):
        _add(
            "caution",
            "SUSPECTED_COMIC_BY_NAME",
            "书源名称疑似漫画源（但 bookSourceType 标为 0），本工具仅支持小说文本。",
        )

    raw_url = str(src.get("bookSourceUrl") or "").split("#")[0].strip()
    origin, url_err, _ = parse_http_url_origin(raw_url)
    if url_err or not origin or not origin.startswith(("http://", "https://")):
        _add(
            "discourage",
            "AGGREGATOR_OR_INVALID_URL",
            "bookSourceUrl 非有效 HTTP(S) 域名（常见于付费聚合壳或本地脚本源），无法直接改造为声明式书源。",
        )

    if src.get("loginUrl") or src.get("loginUi"):
        _add(
            "discourage",
            "LOGIN_OR_VIP_REQUIRED",
            "该书源包含 loginUrl/loginUi（需登录、Cookie 或 VIP 账号），不适合免登录声明式改造。",
        )

    raw_blob = json.dumps(src, ensure_ascii=False)
    if _CRYPTO_MARKER_RE.search(raw_blob):
        _add(
            "discourage",
            "CRYPTO_JS_REQUIRED",
            "规则疑似包含加密/私钥解密逻辑（PKCS8/CryptoJS/AES/RSA），声明式书源无法执行此类解密。",
        )
    if re.search(r'@webjs\b|"webView"\s*:\s*true\b|"webJs"\s*:\s*"[^"]+"', raw_blob, re.IGNORECASE):
        _add(
            "discourage",
            "WEBVIEW_JS_REQUIRED",
            "规则依赖 @webjs 或 webView 渲染，不在声明式 SourceSpec v1 支持范围内。",
        )

    has_js = bool(_JS_MARKER_RE.search(raw_blob) or "java.ajax" in raw_blob.lower())
    url_blob = f"{raw_url} {src.get('searchUrl') or ''}"
    if has_js and _PRIVATE_API_RE.search(url_blob):
        _add(
            "discourage",
            "PRIVATE_API_JS_SOURCE",
            "书源调用私有 App/JSON API 并依赖 JS 脚本解析，建议改找静态 HTML 镜像站。",
        )
    elif has_js:
        _add(
            "caution",
            "CONTAINS_JS_SCRIPTS",
            "书源含 @js:/<js>/java.ajax 脚本；建议直接填写站点网址让本工具重新生成干净的声明式规则。",
        )

    return verdict, advisories


class LegadoImportResult(BaseModel):
    """Result of translating one external Legado book source into a SourceSpec v1 candidate."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    sourceName: str | None = None
    baseUrl: str | None = None
    candidateSpec: dict[str, Any] | None = None
    importedFields: list[str] = Field(default_factory=list)
    droppedFields: list[str] = Field(default_factory=list)
    diagnostics: list[LegadoImportDiagnostic] = Field(default_factory=list)
    screenVerdict: Literal["ok", "caution", "discourage"] = "ok"
    advisories: list[dict[str, str]] = Field(default_factory=list)


def _trunc(val: Any, limit: int = 160) -> str:
    text = str(val)
    return text if len(text) <= limit else text[:limit] + "..."


def _check_unsupported_markers(raw_val: str, fp: str, diags: list[LegadoImportDiagnostic]) -> bool:
    """Return True if rule contains unsupported script/extension markers that prevent conversion."""
    if _WEBJS_MARKER_RE.search(raw_val):
        diags.append(
            LegadoImportDiagnostic(
                severity="error",
                code="UNSUPPORTED_WEBJS_RULE",
                fieldPath=fp,
                message="Rule relies on reader-specific @webjs extension unsupported by declarative SourceSpec / standard Legado.",
                rawValue=_trunc(raw_val),
            )
        )
        return True
    if _JS_MARKER_RE.search(raw_val):
        diags.append(
            LegadoImportDiagnostic(
                severity="error",
                code="UNSUPPORTED_JS_RULE",
                fieldPath=fp,
                message="Rule contains JavaScript (@js:/<js>/java.) which Studio does not execute or auto-import.",
                rawValue=_trunc(raw_val),
            )
        )
        return True
    if _PUT_GET_RE.search(raw_val):
        diags.append(
            LegadoImportDiagnostic(
                severity="warning",
                code="UNSUPPORTED_STATE_TOKEN",
                fieldPath=fp,
                message="Rule contains @put:/@get: stateful tokens which cannot be represented declaratively.",
                rawValue=_trunc(raw_val),
            )
        )
        return True
    if _CONNECTOR_RE.search(raw_val):
        diags.append(
            LegadoImportDiagnostic(
                severity="warning",
                code="UNSUPPORTED_CONNECTOR_OPERATOR",
                fieldPath=fp,
                message="Rule uses Legado connector operator (&&, ||, or %%); convert manually to a single declarative selector.",
                rawValue=_trunc(raw_val),
            )
        )
        return True
    return False


def _split_regex_suffix(expr: str) -> tuple[str, dict[str, Any] | None, list[dict[str, Any]] | None]:
    """Split trailing ##pat##repl or ##pat##$n### from a Legado rule expression."""
    if "##" not in expr:
        return expr.strip(), None, None
    parts = expr.split("##")
    base = parts[0].strip()
    pat = parts[1] if len(parts) > 1 else ""
    repl_raw = parts[2] if len(parts) > 2 else ""
    only_one = len(parts) >= 4 and expr.endswith("###")
    if not pat:
        return base, None, None
    if only_one:
        m = re.match(r"^\$([0-9]+)$", repl_raw.strip())
        if m:
            return base, {"pattern": pat, "group": int(m.group(1))}, None
    return base, None, [{"pattern": pat, "replacement": repl_raw}]


def _parse_list_rule(
    raw: Any,
    fp: str,
    diags: list[LegadoImportDiagnostic],
    *,
    allow_reverse: bool = False,
) -> tuple[str | None, str | None, bool]:
    """Return (rule_type, selector, reversed_flag)."""
    if not isinstance(raw, str) or not raw.strip():
        return None, None, False
    val = raw.strip()
    if _check_unsupported_markers(val, fp, diags):
        return None, None, False
    reverse = False
    if allow_reverse and val.startswith("-"):
        reverse = True
        val = val[1:].strip()
    if val.startswith(":"):
        diags.append(
            LegadoImportDiagnostic(
                severity="error",
                code="UNSUPPORTED_ALL_IN_ONE_REGEX",
                fieldPath=fp,
                message="AllInOne regex list rules (starting with ':') are not supported.",
                rawValue=_trunc(val),
            )
        )
        return None, None, reverse
    if val.startswith(("@XPath:", "@xpath:", "//")):
        sel = val.split(":", 1)[1].strip() if val.lower().startswith("@xpath:") else val
        try:
            validate_xpath_expression(sel, scope="document", require_elements=True)
        except SelectorValidationError as exc:
            diags.append(LegadoImportDiagnostic(severity="warning", code=exc.code, fieldPath=fp, message=exc.message, rawValue=_trunc(val)))
        return "xpath", sel, reverse
    if val.startswith(("@Json:", "@json:", "$.", "$[")):
        sel = val.split(":", 1)[1].strip() if val.lower().startswith("@json:") else val
        try:
            validate_jsonpath_expression(sel)
        except SelectorValidationError as exc:
            diags.append(LegadoImportDiagnostic(severity="warning", code=exc.code, fieldPath=fp, message=exc.message, rawValue=_trunc(val)))
        return "jsonpath", sel, reverse
    if val.lower().startswith("@css:"):
        sel = val[5:].strip()
    elif _JSOUP_DEFAULT_RE.match(val):
        diags.append(
            LegadoImportDiagnostic(
                severity="warning",
                code="UNSUPPORTED_JSOUP_DEFAULT_SYNTAX",
                fieldPath=fp,
                message="JSOUP Default syntax (class./id./tag./text./children.) must be rewritten to CSS or XPath.",
                rawValue=_trunc(val),
            )
        )
        return None, None, reverse
    else:
        sel = val
    try:
        validate_css_selector(sel)
    except SelectorValidationError as exc:
        diags.append(LegadoImportDiagnostic(severity="warning", code=exc.code, fieldPath=fp, message=exc.message, rawValue=_trunc(val)))
    return "css_v1", sel, reverse


def _parse_field_rule(
    raw: Any,
    fp: str,
    diags: list[LegadoImportDiagnostic],
    *,
    is_list_item: bool,
    is_url: bool = False,
) -> dict[str, Any] | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    val = raw.strip()
    if _check_unsupported_markers(val, fp, diags):
        return None
    base, regex_rule, replace_rules = _split_regex_suffix(val)
    if not base:
        return None

    rule: dict[str, Any] | None = None
    default_scope = "item" if is_list_item else "document"

    # JSONPath
    if base.lower().startswith("@json:") or base.startswith(("$.", "$[")):
        sel = base.split(":", 1)[1].strip() if base.lower().startswith("@json:") else base
        if sel == "$":
            rule = {"ruleType": "jsonpath", "extract": "text", "scope": "self"}
        else:
            rule = {"ruleType": "jsonpath", "selector": sel, "extract": "text", "scope": default_scope}
            try:
                validate_jsonpath_expression(sel)
            except SelectorValidationError as exc:
                diags.append(LegadoImportDiagnostic(severity="warning", code=exc.code, fieldPath=fp, message=exc.message, rawValue=_trunc(val)))

    # XPath
    elif base.lower().startswith("@xpath:") or base.startswith(("//", ".//")):
        expr = base.split(":", 1)[1].strip() if base.lower().startswith("@xpath:") else base
        extract: Literal["text", "attr"] = "text"
        attr: str | None = None
        m_attr = re.match(r"^(.*)/@([a-zA-Z][a-zA-Z0-9_-]*)$", expr)
        if m_attr:
            expr = m_attr.group(1).strip() or "."
            extract = "attr"
            attr = m_attr.group(2)
        elif expr.endswith("/allText()"):
            expr = expr[: -len("/allText()")].strip()
        elif expr.endswith("/text()"):
            expr = expr[: -len("/text()")].strip()
        if expr in (".", ""):
            rule = {"ruleType": "xpath", "extract": extract, "scope": "self"}
        else:
            rule = {"ruleType": "xpath", "selector": expr, "extract": extract, "scope": default_scope}
        if attr:
            rule["attr"] = attr

    # Bare self extraction inside list items: text, href, src, content
    elif is_list_item and re.match(r"^(?:text|href|src|data-src|data-original)$", base, re.I):
        if base.lower() == "text":
            rule = {"extract": "text", "scope": "self"}
        else:
            rule = {"extract": "attr", "attr": base, "scope": "self"}

    # JSOUP Default
    elif _JSOUP_DEFAULT_RE.match(base):
        diags.append(
            LegadoImportDiagnostic(
                severity="warning",
                code="UNSUPPORTED_JSOUP_DEFAULT_SYNTAX",
                fieldPath=fp,
                message="JSOUP Default syntax (class./id./tag./text./children.) must be rewritten to CSS or XPath.",
                rawValue=_trunc(val),
            )
        )
        return None

    # CSS (@css:sel@attr or sel@attr)
    else:
        body = base[5:].strip() if base.lower().startswith("@css:") else base
        extract_mode: Literal["text", "attr"] = "text"
        attr_name: str | None = None
        if "@" in body:
            sel_part, tail = body.rsplit("@", 1)
            sel_part = sel_part.strip()
            tail = tail.strip()
            if tail.lower() in ("text", "textnodes", "owntext", "html", "all"):
                if tail.lower() not in ("text",):
                    diags.append(
                        LegadoImportDiagnostic(
                            severity="warning",
                            code="SIMPLIFIED_EXTRACTION_MODE",
                            fieldPath=fp,
                            message=f"Legado extractor '@{tail}' mapped to declarative 'text'; verify output.",
                            rawValue=_trunc(val),
                        )
                    )
                extract_mode = "text"
            elif re.match(r"^[a-zA-Z][a-zA-Z0-9_-]*$", tail):
                extract_mode = "attr"
                attr_name = tail
            else:
                sel_part = body
        else:
            sel_part = body
            if is_url:
                extract_mode = "attr"
                attr_name = "href"
        if not sel_part and is_list_item:
            rule = {"extract": extract_mode, "scope": "self"}
        else:
            rule = {"selector": sel_part, "extract": extract_mode, "scope": default_scope}
            try:
                validate_css_selector(sel_part)
            except SelectorValidationError as exc:
                diags.append(LegadoImportDiagnostic(severity="warning", code=exc.code, fieldPath=fp, message=exc.message, rawValue=_trunc(val)))
        if attr_name:
            rule["attr"] = attr_name

    if rule is None:
        return None
    if regex_rule is not None:
        rule["regex"] = regex_rule
    if replace_rules:
        valid_reps: list[dict[str, Any]] = []
        for rr in replace_rules:
            try:
                validate_regex_replace_rule(rr["pattern"], rr.get("replacement", ""))
                valid_reps.append(rr)
            except SelectorValidationError as exc:
                diags.append(
                    LegadoImportDiagnostic(
                        severity="warning",
                        code=exc.code,
                        fieldPath=f"{fp}.replaceRules",
                        message=exc.message,
                        rawValue=_trunc(rr["pattern"]),
                    )
                )
        if valid_reps:
            rule["replaceRules"] = valid_reps
    return rule


def _parse_search_url(
    raw_search_url: Any,
    base_url: str,
    diags: list[LegadoImportDiagnostic],
) -> dict[str, Any]:
    fallback = {
        "method": "GET",
        "charset": "utf-8",
        "urlTemplate": f"{base_url.rstrip('/')}/search?q={{keyword}}",
    }
    if not isinstance(raw_search_url, str) or not raw_search_url.strip():
        return fallback
    val = raw_search_url.strip()
    if _check_unsupported_markers(val, "searchUrl", diags):
        return fallback

    opts: dict[str, Any] = {}
    url_part = val
    m_opt = re.search(r",\s*(\{.*\})\s*$", val, re.S)
    if m_opt:
        url_part = val[: m_opt.start()].strip()
        try:
            parsed_opt = json.loads(m_opt.group(1))
            if isinstance(parsed_opt, dict):
                opts = parsed_opt
        except json.JSONDecodeError as exc:
            diags.append(
                LegadoImportDiagnostic(
                    severity="warning",
                    code="INVALID_SEARCH_OPTIONS",
                    fieldPath="searchUrl",
                    message=f"Failed to parse searchUrl JSON options: {exc}",
                    rawValue=_trunc(m_opt.group(1)),
                )
            )
    if opts.get("webView"):
        diags.append(
            LegadoImportDiagnostic(
                severity="warning",
                code="UNSUPPORTED_WEBVIEW_FLAG",
                fieldPath="searchUrl",
                message="searchUrl uses webView=true; re-verify rendered DOM via Playwright capture.",
            )
        )

    if url_part.startswith("/"):
        url_part = base_url.rstrip("/") + url_part
    url_tpl = url_part.replace("{{key}}", "{keyword}").replace("{{page}}", "{page}")
    charset_raw = str(opts.get("charset") or "utf-8").strip().lower()
    charset: Literal["utf-8", "gbk"] = "gbk" if charset_raw in ("gbk", "gb2312", "gb18030", "cp936") else "utf-8"
    method: Literal["GET", "POST"] = "POST" if str(opts.get("method") or "GET").upper() == "POST" else "GET"

    result: dict[str, Any] = {"method": method, "charset": charset, "urlTemplate": url_tpl}
    if charset_raw in ("gbk", "gb2312", "gb18030", "cp936") and str(opts.get("type") or "").lower() == "bin":
        result["responseCharset"] = "gbk"
    if method == "POST":
        raw_body = str(opts.get("body") or "")
        body_tpl = raw_body.replace("{{key}}", "{keyword}").replace("{{page}}", "{page}")
        pairs = parse_qsl(body_tpl, keep_blank_values=True)
        if pairs:
            result["formFields"] = [{"name": k, "value": v} for k, v in pairs]
        else:
            diags.append(
                LegadoImportDiagnostic(
                    severity="warning",
                    code="MISSING_POST_FORM_FIELDS",
                    fieldPath="searchUrl",
                    message="POST searchUrl body could not be parsed into form key=value pairs.",
                    rawValue=_trunc(raw_body),
                )
            )
    return result


def import_legado_book_source(
    raw: str | dict[str, Any] | list[Any],
    *,
    index: int = 0,
) -> LegadoImportResult:
    """Translate an external Legado 3 JSON book source into a SourceSpec v1 candidate without executing JS."""
    diags: list[LegadoImportDiagnostic] = []
    imported: list[str] = []
    dropped: list[str] = []

    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            return LegadoImportResult(
                ok=False,
                diagnostics=[
                    LegadoImportDiagnostic(
                        severity="error",
                        code="INVALID_JSON",
                        fieldPath="$",
                        message=f"Input is not valid JSON: {exc}",
                    )
                ],
            )
    else:
        data = raw

    if isinstance(data, list):
        if not data:
            return LegadoImportResult(
                ok=False,
                diagnostics=[
                    LegadoImportDiagnostic(
                        severity="error",
                        code="EMPTY_SOURCE_LIST",
                        fieldPath="$",
                        message="Legado JSON array is empty.",
                    )
                ],
            )
        if index < 0 or index >= len(data):
            return LegadoImportResult(
                ok=False,
                diagnostics=[
                    LegadoImportDiagnostic(
                        severity="error",
                        code="SOURCE_INDEX_OUT_OF_RANGE",
                        fieldPath="$",
                        message=f"Requested index {index} is out of range (array length {len(data)}).",
                    )
                ],
            )
        src = data[index]
    else:
        src = data

    if not isinstance(src, dict):
        return LegadoImportResult(
            ok=False,
            diagnostics=[
                LegadoImportDiagnostic(
                    severity="error",
                    code="INVALID_SOURCE_OBJECT",
                    fieldPath="$",
                    message="Legado book source entry must be a JSON object.",
                )
            ],
        )

    source_name = str(src.get("bookSourceName") or "").strip() or "导入的 Legado 书源"
    screen_verdict, advisories = screen_legado_source(src)
    raw_base_url = str(src.get("bookSourceUrl") or "").strip()
    origin, url_err, url_msg = parse_http_url_origin(raw_base_url)
    if url_err or not origin:
        diags.append(
            LegadoImportDiagnostic(
                severity="error",
                code=url_err or "INVALID_BASE_URL",
                fieldPath="bookSourceUrl",
                message=url_msg or "bookSourceUrl must be a valid HTTP(S) URL.",
                rawValue=_trunc(raw_base_url),
            )
        )
        base_url = raw_base_url
    elif not origin.startswith(("http://", "https://")):
        diags.append(
            LegadoImportDiagnostic(
                severity="error",
                code="INVALID_BASE_URL",
                fieldPath="bookSourceUrl",
                message="bookSourceUrl must use http:// or https://.",
                rawValue=_trunc(raw_base_url),
            )
        )
        base_url = origin
    else:
        base_url = origin
        imported.append("baseUrl")

    # Flag unsupported top-level JS / extension properties
    for bad_key, code in (
        ("jsLib", "UNSUPPORTED_JSLIB"),
        ("customButton", "UNSUPPORTED_EXTENSION_FIELD"),
        ("eventListener", "UNSUPPORTED_EXTENSION_FIELD"),
        ("loginCheckJs", "UNSUPPORTED_JS_RULE"),
        ("loginUi", "UNSUPPORTED_EXTENSION_FIELD"),
        ("preUpdateJs", "UNSUPPORTED_JS_RULE"),
    ):
        if src.get(bad_key):
            dropped.append(bad_key)
            diags.append(
                LegadoImportDiagnostic(
                    severity="warning",
                    code=code,
                    fieldPath=bad_key,
                    message=f"Top-level Legado field '{bad_key}' is outside the declarative SourceSpec and was dropped.",
                )
            )

    candidate: dict[str, Any] = {
        "schemaVersion": 1,
        "id": str(uuid4()),
        "kind": "novel",
        "name": source_name[:120],
        "baseUrl": base_url,
    }
    imported.append("name")

    if isinstance(src.get("bookSourceGroup"), str) and src["bookSourceGroup"].strip():
        candidate["group"] = src["bookSourceGroup"].strip()[:60]
        imported.append("group")
    if isinstance(src.get("bookUrlPattern"), str) and src["bookUrlPattern"].strip():
        candidate["bookUrlPattern"] = src["bookUrlPattern"].strip()[:240]
        imported.append("bookUrlPattern")
    if isinstance(src.get("loginUrl"), str) and src["loginUrl"].strip():
        raw_login = src["loginUrl"].strip()
        if origin_of(raw_login) == base_url and "?" not in raw_login and "#" not in raw_login:
            candidate["loginUrl"] = raw_login
            imported.append("loginUrl")
        else:
            dropped.append("loginUrl")
            diags.append(
                LegadoImportDiagnostic(
                    severity="warning",
                    code="DROPPED_LOGIN_URL",
                    fieldPath="loginUrl",
                    message="loginUrl must be same-origin HTTPS without query/fragment and was dropped.",
                    rawValue=_trunc(raw_login),
                )
            )

    # Headers (strict allowlist)
    raw_header = src.get("header")
    if isinstance(raw_header, str) and raw_header.strip():
        if _check_unsupported_markers(raw_header, "header", diags):
            dropped.append("header")
        else:
            try:
                parsed_h = json.loads(raw_header)
                if isinstance(parsed_h, dict):
                    safe_h: dict[str, str] = {}
                    for hk, hv in parsed_h.items():
                        mapped = _SAFE_HEADER_MAP.get(str(hk).strip().lower())
                        if mapped and isinstance(hv, str) and hv.strip():
                            safe_h[mapped] = hv.strip()
                        else:
                            dropped.append(f"header.{hk}")
                            diags.append(
                                LegadoImportDiagnostic(
                                    severity="warning",
                                    code="DROPPED_UNSAFE_HEADER",
                                    fieldPath=f"header.{hk}",
                                    message=f"Header '{hk}' is not in the declarative allowlist (User-Agent, Referer, Accept-Language) and was dropped.",
                                )
                            )
                    if safe_h:
                        candidate["headers"] = safe_h
                        imported.append("headers")
            except json.JSONDecodeError as exc:
                dropped.append("header")
                diags.append(
                    LegadoImportDiagnostic(
                        severity="warning",
                        code="INVALID_HEADER_JSON",
                        fieldPath="header",
                        message=f"Failed to parse header JSON: {exc}",
                    )
                )

    # Search
    search_req = _parse_search_url(src.get("searchUrl"), base_url, diags)
    rs = src.get("ruleSearch") if isinstance(src.get("ruleSearch"), dict) else {}
    s_rt, s_list, _ = _parse_list_rule(rs.get("bookList"), "ruleSearch.bookList", diags)
    search_dict: dict[str, Any] = dict(search_req)
    if s_rt and s_list:
        if s_rt != "css_v1":
            search_dict["listRuleType"] = s_rt
        search_dict["listSelector"] = s_list
        imported.append("search.listSelector")
    else:
        search_dict["listSelector"] = ".book-item"
    s_title = _parse_field_rule(rs.get("name"), "ruleSearch.name", diags, is_list_item=True)
    s_url = _parse_field_rule(rs.get("bookUrl"), "ruleSearch.bookUrl", diags, is_list_item=True, is_url=True)
    s_author = _parse_field_rule(rs.get("author"), "ruleSearch.author", diags, is_list_item=True)
    if s_title:
        search_dict["title"] = s_title
        imported.append("search.title")
    else:
        search_dict["title"] = {"selector": "a", "extract": "text", "scope": "item"}
    if s_url:
        search_dict["bookUrl"] = s_url
        imported.append("search.bookUrl")
    else:
        search_dict["bookUrl"] = {"selector": "a", "extract": "attr", "attr": "href", "scope": "item"}
    if s_author:
        search_dict["author"] = s_author
        imported.append("search.author")
    if isinstance(rs.get("checkKeyWord"), str) and rs["checkKeyWord"].strip():
        search_dict["checkKeyword"] = rs["checkKeyWord"].strip()[:60]
        imported.append("search.checkKeyword")
    candidate["search"] = search_dict

    # Detail
    rb = src.get("ruleBookInfo") if isinstance(src.get("ruleBookInfo"), dict) else {}
    detail_dict: dict[str, Any] = {}
    for leg_k, spec_k, is_u in (
        ("name", "title", False),
        ("author", "author", False),
        ("intro", "description", False),
        ("coverUrl", "coverUrl", True),
        ("tocUrl", "tocUrl", True),
    ):
        parsed_r = _parse_field_rule(rb.get(leg_k), f"ruleBookInfo.{leg_k}", diags, is_list_item=False, is_url=is_u)
        if parsed_r:
            detail_dict[spec_k] = parsed_r
            imported.append(f"detail.{spec_k}")
    if "title" not in detail_dict:
        detail_dict["title"] = {"selector": "h1", "extract": "text", "scope": "document"}
    candidate["detail"] = detail_dict

    # TOC
    rt = src.get("ruleToc") if isinstance(src.get("ruleToc"), dict) else {}
    t_rt, t_list, t_rev = _parse_list_rule(rt.get("chapterList"), "ruleToc.chapterList", diags, allow_reverse=True)
    toc_dict: dict[str, Any] = {}
    if t_rt and t_list:
        if t_rt != "css_v1":
            toc_dict["listRuleType"] = t_rt
        toc_dict["listSelector"] = t_list
        imported.append("toc.listSelector")
    else:
        toc_dict["listSelector"] = "ul > li > a"
    if t_rev:
        toc_dict["reverse"] = True
        imported.append("toc.reverse")
    t_title = _parse_field_rule(rt.get("chapterName"), "ruleToc.chapterName", diags, is_list_item=True)
    t_url = _parse_field_rule(rt.get("chapterUrl"), "ruleToc.chapterUrl", diags, is_list_item=True, is_url=True)
    t_next = _parse_field_rule(rt.get("nextTocUrl"), "ruleToc.nextTocUrl", diags, is_list_item=False, is_url=True)
    toc_dict["title"] = t_title or {"extract": "text", "scope": "self"}
    toc_dict["chapterUrl"] = t_url or {"extract": "attr", "attr": "href", "scope": "self"}
    if t_title:
        imported.append("toc.title")
    if t_url:
        imported.append("toc.chapterUrl")
    if t_next and t_next.get("extract") == "attr" and t_next.get("attr") == "href" and "regex" not in t_next and "replaceRules" not in t_next:
        toc_dict["nextPageUrl"] = t_next
        imported.append("toc.nextPageUrl")
    candidate["toc"] = toc_dict

    # Content
    rc = src.get("ruleContent") if isinstance(src.get("ruleContent"), dict) else {}
    if rc.get("webJs") or rc.get("sourceRegex"):
        dropped.append("ruleContent.webJs/sourceRegex")
        diags.append(
            LegadoImportDiagnostic(
                severity="warning",
                code="UNSUPPORTED_WEBJS_RULE",
                fieldPath="ruleContent",
                message="ruleContent.webJs / sourceRegex are not supported declaratively and were dropped.",
            )
        )
    content_dict: dict[str, Any] = {}
    c_body = _parse_field_rule(rc.get("content"), "ruleContent.content", diags, is_list_item=False)
    c_title = _parse_field_rule(rc.get("title"), "ruleContent.title", diags, is_list_item=False)
    c_next = _parse_field_rule(rc.get("nextContentUrl"), "ruleContent.nextContentUrl", diags, is_list_item=False, is_url=True)
    content_dict["body"] = c_body or {"selector": "#content", "extract": "text", "scope": "document"}
    if c_body:
        imported.append("content.body")
    if c_title:
        content_dict["title"] = c_title
        imported.append("content.title")
    if c_next:
        content_dict["pagination"] = {"nextPageUrl": c_next, "maxPages": 20}
        imported.append("content.pagination")
    if isinstance(rc.get("replaceRegex"), str) and rc["replaceRegex"].strip():
        reps: list[dict[str, Any]] = []
        for raw_ln in rc["replaceRegex"].splitlines():
            ln = raw_ln.strip()
            if not ln:
                continue
            if _check_unsupported_markers(ln, "ruleContent.replaceRegex", diags):
                continue
            if ln.startswith("##"):
                parts = ln.split("##")
                pat = parts[1] if len(parts) > 1 else ""
                repl = parts[2] if len(parts) > 2 else ""
                if pat:
                    try:
                        validate_regex_replace_rule(pat, repl)
                        reps.append({"pattern": pat, "replacement": repl})
                    except SelectorValidationError as exc:
                        diags.append(
                            LegadoImportDiagnostic(
                                severity="warning",
                                code=exc.code,
                                fieldPath="ruleContent.replaceRegex",
                                message=exc.message,
                                rawValue=_trunc(ln),
                            )
                        )
        if reps:
            content_dict["replaceRegex"] = reps
            imported.append("content.replaceRegex")
    candidate["content"] = content_dict

    # Explore (title::url lines)
    rexp = src.get("ruleExplore") if isinstance(src.get("ruleExplore"), dict) else {}
    raw_explore_url = src.get("exploreUrl")
    if isinstance(raw_explore_url, str) and raw_explore_url.strip() and rexp:
        if not raw_explore_url.lstrip().startswith("[") and not _check_unsupported_markers(raw_explore_url, "exploreUrl", diags):
            cats: list[dict[str, str]] = []
            for raw_entry in re.split(r"\r?\n|&&", raw_explore_url):
                entry = raw_entry.strip()
                if "::" not in entry:
                    continue
                ctitle, curl = entry.split("::", 1)
                ctitle, curl = ctitle.strip(), curl.strip()
                if curl.startswith("/"):
                    curl = base_url.rstrip("/") + curl
                curl = curl.replace("{{page}}", "{page}")
                if ctitle and curl.startswith(("http://", "https://")) and origin_of(curl.replace("{page}", "1")) == base_url:
                    cats.append({"title": ctitle[:80], "url": curl[:512]})
            e_rt, e_list, _ = _parse_list_rule(rexp.get("bookList"), "ruleExplore.bookList", diags)
            e_title = _parse_field_rule(rexp.get("name"), "ruleExplore.name", diags, is_list_item=True)
            e_url = _parse_field_rule(rexp.get("bookUrl"), "ruleExplore.bookUrl", diags, is_list_item=True, is_url=True)
            if cats and e_rt and e_list and e_title and e_url:
                exp_dict: dict[str, Any] = {
                    "method": "GET",
                    "charset": "utf-8",
                    "categories": cats[:20],
                    "listSelector": e_list,
                    "title": e_title,
                    "bookUrl": e_url,
                }
                if e_rt != "css_v1":
                    exp_dict["listRuleType"] = e_rt
                for leg_k, spec_k, is_u in (("author", "author", False), ("coverUrl", "coverUrl", True), ("intro", "description", False)):
                    er = _parse_field_rule(rexp.get(leg_k), f"ruleExplore.{leg_k}", diags, is_list_item=True, is_url=is_u)
                    if er:
                        exp_dict[spec_k] = er
                candidate["explore"] = exp_dict
                imported.append("explore")

    # Validate candidate via SourceSpec v1
    validation = validate_source(candidate)
    if validation.valid and validation.spec is not None:
        candidate = validation.spec.model_dump(mode="json", exclude_none=True)
    else:
        for vd in validation.diagnostics:
            diags.append(
                LegadoImportDiagnostic(
                    severity="error" if vd.severity == "error" else "warning",
                    code=vd.code,
                    fieldPath=vd.fieldPath or "$",
                    message=vd.message,
                )
            )

    has_error = any(d.severity == "error" for d in diags)
    return LegadoImportResult(
        ok=validation.valid and not has_error,
        sourceName=source_name,
        baseUrl=base_url if base_url else None,
        candidateSpec=candidate,
        importedFields=imported,
        droppedFields=list(dict.fromkeys(dropped)),
        diagnostics=diags,
        screenVerdict=screen_verdict,
        advisories=advisories,
    )
