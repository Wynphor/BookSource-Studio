"""Declarative v1 CSS selector subset validation and safe HTML extraction."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

import soupsieve
from bs4 import BeautifulSoup, Tag

MAX_SELECTOR_LENGTH = 160
MAX_SELECTOR_BRANCHES = 6
MAX_COMBINATORS = 16
MAX_DOM_NODES = 5000

_FORBIDDEN_SELECTOR_RE = re.compile(
    r"[\r\n{};+~]|::|:(?:has|contains|matches|is|where)\s*\(",
    re.IGNORECASE,
)


class SelectorValidationError(ValueError):
    """Raised when a CSS selector violates the v1 subset or syntax."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[SELECTOR:{code}] {message}")


def _split_top_level_commas(selector: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    bracket_depth = 0
    paren_depth = 0
    quote: str | None = None
    for ch in selector:
        if quote:
            current.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            current.append(ch)
        elif ch == "[":
            bracket_depth += 1
            current.append(ch)
        elif ch == "]" and bracket_depth > 0:
            bracket_depth -= 1
            current.append(ch)
        elif ch == "(":
            paren_depth += 1
            current.append(ch)
        elif ch == ")" and paren_depth > 0:
            paren_depth -= 1
            current.append(ch)
        elif ch == "," and bracket_depth == 0 and paren_depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    parts.append("".join(current).strip())
    return parts


def has_top_level_selector_comma(selector: str) -> bool:
    """Return True if selector contains a top-level comma separating multiple CSS branches."""
    return len(_split_top_level_commas(selector.strip())) > 1


def validate_css_selector(selector: str) -> list[str]:
    """Validate selector against v1 declarative CSS subset and compile via soupsieve."""
    if not isinstance(selector, str):
        raise SelectorValidationError("INVALID_SELECTOR", "Selector must be a string.")
    cleaned = selector.strip()
    if not cleaned:
        raise SelectorValidationError("EMPTY_SELECTOR", "Selector must not be empty.")
    if len(cleaned) > MAX_SELECTOR_LENGTH:
        raise SelectorValidationError(
            "SELECTOR_TOO_LONG",
            f"Selector length {len(cleaned)} exceeds {MAX_SELECTOR_LENGTH} characters.",
        )
    if _FORBIDDEN_SELECTOR_RE.search(cleaned):
        raise SelectorValidationError(
            "UNSUPPORTED_CSS_SYNTAX",
            "Selector contains syntax outside the v1 CSS subset (only tag, class, ID, attribute, space, >).",
        )

    branches = _split_top_level_commas(cleaned)
    if len(branches) > MAX_SELECTOR_BRANCHES:
        raise SelectorValidationError(
            "TOO_MANY_SELECTOR_BRANCHES",
            f"Selector has {len(branches)} comma-separated branches; max is {MAX_SELECTOR_BRANCHES}.",
        )
    if any(not b for b in branches):
        raise SelectorValidationError("INVALID_SELECTOR", "Selector contains an empty comma branch.")

    combinators = 0
    for branch in branches:
        normalized = re.sub(r"\s*>\s*", ">", branch)
        combinators += normalized.count(">") + len(re.findall(r"\s+", normalized))
    if combinators > MAX_COMBINATORS:
        raise SelectorValidationError(
            "SELECTOR_TOO_COMPLEX",
            f"Selector uses {combinators} combinators; max is {MAX_COMBINATORS}.",
        )

    try:
        soupsieve.compile(cleaned)
    except Exception as exc:
        raise SelectorValidationError("INVALID_SELECTOR", f"Invalid CSS selector: {exc}") from exc

    return branches


def parse_http_url_origin(url: str) -> tuple[str | None, str | None, str | None]:
    """Parse HTTP(S) URL and return (origin, error_code, error_message) without raising."""
    candidate = url.strip()
    if not candidate:
        return None, "EMPTY_URL", "URL is empty."
    try:
        parsed = urlparse(candidate)
    except ValueError as exc:
        return None, "INVALID_URL", f"Malformed URL: {exc}"

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        return None, "INVALID_URL_SCHEME", f"Disallowed or incomplete URL scheme '{scheme or 'none'}'."
    if parsed.username or parsed.password:
        return None, "URL_USERINFO_FORBIDDEN", "URLs with embedded credentials are not allowed."

    try:
        port = parsed.port
    except ValueError as exc:
        return None, "INVALID_URL_PORT", f"Malformed URL port: {exc}"
    if port is not None and not (1 <= port <= 65535):
        return None, "INVALID_URL_PORT", f"URL port {port} is out of valid range 1..65535."

    host = parsed.hostname.lower()
    default_port = 443 if scheme == "https" else 80
    if port is None or port == default_port:
        return f"{scheme}://{host}", None, None
    return f"{scheme}://{host}:{port}", None, None


def origin_of(url: str) -> str | None:
    """Return normalized scheme://host[:port] origin for a valid HTTP(S) URL, else None."""
    origin, err_code, _ = parse_http_url_origin(url)
    return origin if err_code is None else None


def resolve_and_validate_url(
    raw_url: str,
    base_page_url: str,
    allowed_origin: str,
) -> tuple[str | None, str | None, str | None]:
    """Resolve URL relative to base_page_url and check scheme, port, userinfo, and same-origin."""
    candidate = raw_url.strip()
    if not candidate:
        return None, "EMPTY_URL", "Extracted URL is empty."
    try:
        resolved = urljoin(base_page_url, candidate)
    except ValueError as exc:
        return None, "INVALID_URL", f"Failed to resolve URL '{candidate}': {exc}"

    resolved_origin, err_code, err_msg = parse_http_url_origin(resolved)
    if err_code is not None:
        return None, err_code, err_msg
    if resolved_origin != allowed_origin:
        return (
            None,
            "CROSS_ORIGIN_URL",
            f"URL origin '{resolved_origin}' does not match allowed origin '{allowed_origin}'.",
        )
    return resolved, None, None


@dataclass(slots=True)
class FieldExtraction:
    value: str | None
    match_count: int
    warning_code: str | None = None
    warning_message: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    error_field_subpath: str | None = None
    warning_field_subpath: str | None = None


def check_dom_budget(soup: BeautifulSoup, max_nodes: int = MAX_DOM_NODES) -> int:
    """Ensure parsed HTML stays within node budget to prevent pathological selector scans."""
    count = sum(1 for _ in soup.descendants)
    if count > max_nodes:
        raise ValueError(f"HTML DOM node count {count} exceeds budget {max_nodes}.")
    return count


def _read_node_raw_value(
    node: Tag,
    *,
    extract: str,
    attr: str | None,
    preserve_newlines: bool,
) -> str | None:
    if extract == "text":
        if preserve_newlines:
            lines = [
                " ".join(line.split())
                for line in node.get_text("\n").splitlines()
            ]
            raw_value: str | None = "\n".join(line for line in lines if line)
        else:
            raw_value = " ".join(node.get_text(" ", strip=True).split())
    else:
        assert attr is not None
        attr_val: Any = node.get(attr)
        if attr_val is None:
            raw_value = None
        elif isinstance(attr_val, list):
            raw_value = " ".join(str(x) for x in attr_val).strip()
        else:
            raw_value = str(attr_val).strip()
    return raw_value if raw_value is not None and raw_value != "" else None


def extract_all_urls(
    root_node: Tag | BeautifulSoup,
    *,
    scope: str,
    selector: str | None,
    extract: str,
    attr: str | None,
    base_page_url: str,
    allowed_origin: str,
) -> tuple[list[str], int, str | None, str | None]:
    """Resolve and deduplicate every non-empty URL matched by a FieldRule in DOM order."""
    if scope == "self":
        matches: list[Tag] = [root_node] if isinstance(root_node, Tag) else []
    else:
        assert selector is not None
        validate_css_selector(selector)
        matches = list(soupsieve.select(selector, root_node))

    raw_match_count = len(matches)
    if raw_match_count == 0:
        return [], 0, None, None

    distinct_urls: list[str] = []
    seen: set[str] = set()
    for node in matches:
        raw_val = _read_node_raw_value(node, extract=extract, attr=attr, preserve_newlines=False)
        if raw_val is None:
            continue
        resolved, err_code, err_msg = resolve_and_validate_url(
            raw_val, base_page_url=base_page_url, allowed_origin=allowed_origin
        )
        if err_code is not None or resolved is None:
            return distinct_urls, raw_match_count, err_code or "INVALID_URL", err_msg
        if resolved not in seen:
            seen.add(resolved)
            distinct_urls.append(resolved)

    return distinct_urls, raw_match_count, None, None


def extract_field(
    root_node: Tag | BeautifulSoup,
    *,
    scope: str,
    selector: str | None,
    extract: str,
    attr: str | None,
    base_page_url: str,
    allowed_origin: str,
    is_url: bool = False,
    preserve_newlines: bool = False,
) -> FieldExtraction:
    """Extract a scalar text or attribute value using a validated v1 FieldRule."""
    if scope == "self":
        matches: list[Tag] = [root_node] if isinstance(root_node, Tag) else []
    else:
        assert selector is not None
        validate_css_selector(selector)
        matches = list(soupsieve.select(selector, root_node))

    match_count = len(matches)
    if match_count == 0:
        return FieldExtraction(value=None, match_count=0)

    warning_code: str | None = None
    warning_message: str | None = None
    if match_count > 1:
        warning_code = "AMBIGUOUS_MATCH"
        warning_message = f"Selector matched {match_count} nodes; using the first match."

    raw_value = _read_node_raw_value(
        matches[0],
        extract=extract,
        attr=attr,
        preserve_newlines=preserve_newlines,
    )

    if raw_value is None:
        return FieldExtraction(
            value=None,
            match_count=match_count,
            warning_code=warning_code,
            warning_message=warning_message,
        )

    if is_url:
        resolved, err_code, err_msg = resolve_and_validate_url(
            raw_value, base_page_url=base_page_url, allowed_origin=allowed_origin
        )
        if err_code is not None:
            return FieldExtraction(
                value=None,
                match_count=match_count,
                warning_code=warning_code,
                warning_message=warning_message,
                error_code=err_code,
                error_message=err_msg,
            )
        return FieldExtraction(
            value=resolved,
            match_count=match_count,
            warning_code=warning_code,
            warning_message=warning_message,
        )

    return FieldExtraction(
        value=raw_value,
        match_count=match_count,
        warning_code=warning_code,
        warning_message=warning_message,
    )
