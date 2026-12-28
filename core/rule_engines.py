"""Declarative XPath, JSONPath, and post-extraction Regex validators & bounded executors."""

from __future__ import annotations

import atexit
import copy
import json
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from re import _parser as sre_parse
from typing import Any, Literal, Sequence

import lxml.html
import soupsieve
from bs4 import BeautifulSoup, Tag
from lxml import etree

from .css_subset import (
    MAX_DOM_NODES,
    FieldExtraction,
    SelectorValidationError,
    extract_all_urls as extract_css_all_urls,
    extract_field as extract_css_field,
    resolve_and_validate_url,
    validate_css_selector,
)

RuleType = Literal["css_v1", "xpath", "jsonpath"]
SampleFormat = Literal["html", "json"]
RegexFlags = Literal["", "i", "m", "s", "im", "is", "ms", "ims"]

# XPath execution & complexity budgets
MAX_XPATH_LENGTH = 240
MAX_XPATH_STEPS = 24
MAX_XPATH_PREDICATES = 12
MAX_XPATH_PREDICATE_DEPTH = 2
MAX_XPATH_UNIONS = 6

# JSONPath & JSON document budgets
MAX_JSONPATH_LENGTH = 200
MAX_JSONPATH_SEGMENTS = 24
MAX_JSONPATH_WILDCARDS = 4
MAX_JSONPATH_UNION_ITEMS = 16
MAX_JSON_DEPTH = 32
MAX_JSON_NODES = 20_000
MAX_JSON_STEPS_VISITED = 50_000

# Shared extraction result & runtime budgets
MAX_RULE_MATCHES = 2000
MAX_RULE_EXECUTION_MS = 500

# Regex complexity & input budgets
MAX_REGEX_PATTERN_LENGTH = 256
MAX_REGEX_GROUP_INDEX = 20
MAX_REGEX_AST_NODES = 128
MAX_REGEX_REPEAT_BOUND = 100
MAX_REPLACE_RULES = 10
MAX_REPLACEMENT_LENGTH = 200
MAX_REGEX_INPUT_CHARS = 200_000

_LXML_HTML_PARSER = lxml.html.HTMLParser(recover=True, remove_comments=True)
_BLOCK_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "figcaption",
        "figure",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tr",
        "ul",
    }
)

_FORBIDDEN_XPATH_FN_RE = re.compile(r"\b(?:document|key|id)\s*\(", re.IGNORECASE)
_FORBIDDEN_XPATH_AXIS_RE = re.compile(
    r"(?<![A-Za-z_-])(?:namespace|preceding|following|ancestor|ancestor-or-self)\s*::",
    re.IGNORECASE,
)
_ITEM_PARENT_AXIS_RE = re.compile(r"(?<![A-Za-z_-])parent\s*::", re.IGNORECASE)
_ITEM_ESCAPE_AXIS_RE = re.compile(
    r"(?<![A-Za-z_-])(?:parent|preceding-sibling|following-sibling)\s*::",
    re.IGNORECASE,
)
_ITEM_DOTDOT_RE = re.compile(r"(?<![A-Za-z0-9_.-])\.\.(?![A-Za-z0-9_.-])")
_XPATH_TOKEN_RE = re.compile(
    r"//|!=|<=|>=|::|\.\.|''|[()\[\],|/=+\-*<>@]|\d+(?:\.\d+)?|[A-Za-z_][A-Za-z0-9_.:-]*|\."
)
_XPATH_TEXT_OR_ATTR_END_RE = re.compile(
    r"(?:^|/)(?:text|allText|node)\s*\(\s*\)$|(?:^|/)@[A-Za-z_][A-Za-z0-9_.:-]*$"
)
_XPATH_SCALAR_FN_START_RE = re.compile(
    r"^(?:string|normalize-space|count|concat|number|boolean|substring|substring-before|"
    r"substring-after|string-length|translate|round|floor|ceiling|sum)\s*\(",
    re.IGNORECASE,
)
_XPATH_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")


def strip_xpath_literals(expr: str) -> str:
    """Replace single- and double-quoted XPath string literals with '' for safe structural checks."""
    out: list[str] = []
    quote: str | None = None
    for ch in expr:
        if quote is not None:
            if ch == quote:
                quote = None
                out.append("'")
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append("'")
        else:
            out.append(ch)
    return "".join(out)


def split_xpath_unions(expr: str) -> list[str]:
    """Split an XPath expression on top-level union '|' operators outside quotes/brackets/parens."""
    parts: list[str] = []
    cur: list[str] = []
    bracket_depth = 0
    paren_depth = 0
    quote: str | None = None
    for ch in expr:
        if quote is not None:
            cur.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            cur.append(ch)
        elif ch == "[":
            bracket_depth += 1
            cur.append(ch)
        elif ch == "]" and bracket_depth > 0:
            bracket_depth -= 1
            cur.append(ch)
        elif ch == "(":
            paren_depth += 1
            cur.append(ch)
        elif ch == ")" and paren_depth > 0:
            paren_depth -= 1
            cur.append(ch)
        elif ch == "|" and bracket_depth == 0 and paren_depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur).strip())
    return parts


def xpath_returns_non_element_syntax(expr: str) -> bool:
    """Return True if any union branch targets text()/node()/@attr or calls a scalar XPath function."""
    for branch in split_xpath_unions(expr.strip()):
        stripped = strip_xpath_literals(branch).strip()
        if not stripped:
            continue
        if _XPATH_TEXT_OR_ATTR_END_RE.search(stripped) or _XPATH_SCALAR_FN_START_RE.match(stripped):
            return True
    return False


def _max_xpath_predicate_depth(stripped_expr: str) -> int:
    depth = 0
    max_depth = 0
    for ch in stripped_expr:
        if ch == "[":
            depth += 1
            if depth > max_depth:
                max_depth = depth
        elif ch == "]" and depth > 0:
            depth -= 1
    return max_depth


def _find_xpath_item_scope_violation(stripped_expr: str) -> str | None:
    """Detect absolute paths, '..' steps, or item-escaping axes anywhere in an XPath expression."""
    if _ITEM_ESCAPE_AXIS_RE.search(stripped_expr) or _ITEM_DOTDOT_RE.search(stripped_expr):
        return (
            f"XPath '{stripped_expr}' with scope='item' must not traverse outside the list item "
            "via '..', 'parent::', 'preceding-sibling::', or 'following-sibling::'."
        )

    tokens = _XPATH_TOKEN_RE.findall(stripped_expr)
    # In XPath 1.0 grammar, '*' and named operators ('and', 'or', 'mod', 'div') behave as
    # binary operators (so a following '/' begins an absolute root path) ONLY when the
    # immediately preceding token was a complete expression atom, not an operator/delimiter.
    sep_tokens = {"(", "[", "|", ",", "@", "::", "/", "//", "=", "!=", "<", "<=", ">", ">=", "+", "-"}
    prev_was_op_or_sep = True
    for tok in tokens:
        low = tok.lower()
        if tok in ("/", "//"):
            if prev_was_op_or_sep:
                return (
                    f"XPath '{stripped_expr}' with scope='item' contains an absolute path '{tok}' "
                    "outside item context; use relative './/' or './'."
                )
            prev_was_op_or_sep = True
            continue

        if tok in sep_tokens:
            prev_was_op_or_sep = True
        elif tok == "*":
            prev_was_op_or_sep = not prev_was_op_or_sep
        elif low in ("and", "or", "mod", "div"):
            prev_was_op_or_sep = not prev_was_op_or_sep
        else:
            prev_was_op_or_sep = False
    return None


def validate_xpath_expression(
    expr: str,
    *,
    scope: str = "document",
    require_elements: bool = False,
    attr_conflict_code: str = "XPATH_ELEMENT_REQUIRED",
) -> etree.XPath:
    """Validate and compile a bounded declarative XPath 1.0 expression (pre-execution checks)."""
    if not isinstance(expr, str):
        raise SelectorValidationError("XPATH_INVALID_SYNTAX", "XPath expression must be a string.")
    if "\x00" in expr or "\r" in expr or "\n" in expr:
        raise SelectorValidationError(
            "XPATH_INVALID_SYNTAX",
            "XPath expression must not contain NUL bytes or newlines.",
        )
    cleaned = expr.strip()
    if not cleaned:
        raise SelectorValidationError("EMPTY_SELECTOR", "XPath expression must not be empty.")
    if len(cleaned) > MAX_XPATH_LENGTH:
        raise SelectorValidationError(
            "XPATH_TOO_LONG",
            f"XPath length {len(cleaned)} exceeds {MAX_XPATH_LENGTH} characters.",
        )

    branches = split_xpath_unions(cleaned)
    if len(branches) > MAX_XPATH_UNIONS:
        raise SelectorValidationError(
            "XPATH_TOO_MANY_BRANCHES",
            f"XPath has {len(branches)} union branches; max is {MAX_XPATH_UNIONS}.",
        )
    if any(not b for b in branches):
        raise SelectorValidationError("XPATH_INVALID_SYNTAX", "XPath contains an empty union branch.")

    stripped_all = strip_xpath_literals(cleaned)
    if _FORBIDDEN_XPATH_FN_RE.search(stripped_all) or _FORBIDDEN_XPATH_AXIS_RE.search(stripped_all):
        raise SelectorValidationError(
            "XPATH_FORBIDDEN_AXIS_OR_FUNCTION",
            "XPath uses a disallowed axis or external-lookup function (document/key/id/namespace/preceding/following/ancestor).",
        )

    if scope == "item":
        violation = _find_xpath_item_scope_violation(stripped_all)
        if violation is not None:
            raise SelectorValidationError("XPATH_ITEM_SCOPE_MUST_BE_RELATIVE", violation)

    predicate_count = stripped_all.count("[")
    if predicate_count > MAX_XPATH_PREDICATES:
        raise SelectorValidationError(
            "XPATH_TOO_COMPLEX",
            f"XPath uses {predicate_count} predicates; max is {MAX_XPATH_PREDICATES}.",
        )
    pred_depth = _max_xpath_predicate_depth(stripped_all)
    if pred_depth > MAX_XPATH_PREDICATE_DEPTH:
        raise SelectorValidationError(
            "XPATH_TOO_COMPLEX",
            f"XPath nested predicate depth {pred_depth} exceeds max {MAX_XPATH_PREDICATE_DEPTH}.",
        )

    total_steps = 0
    for branch in branches:
        stripped_branch = strip_xpath_literals(branch).strip()
        normalized_slashes = re.sub(r"/+", "/", stripped_branch)
        total_steps += len([seg for seg in normalized_slashes.split("/") if seg])

    if total_steps > MAX_XPATH_STEPS:
        raise SelectorValidationError(
            "XPATH_TOO_COMPLEX",
            f"XPath uses {total_steps} path steps; max is {MAX_XPATH_STEPS}.",
        )

    if require_elements and xpath_returns_non_element_syntax(cleaned):
        raise SelectorValidationError(
            attr_conflict_code,
            "This XPath field requires matching HTML elements rather than text(), @attr, or scalar functions.",
        )

    try:
        return etree.XPath(cleaned)
    except etree.XPathSyntaxError as exc:
        raise SelectorValidationError("XPATH_INVALID_SYNTAX", f"Invalid XPath expression: {exc}") from exc


def parse_html_lxml(html: str, *, max_nodes: int = MAX_DOM_NODES) -> etree._Element:
    """Parse HTML safely into an lxml element tree and enforce the DOM node budget."""
    text = html if html and html.strip() else "<html><body></body></html>"
    tree = lxml.html.fromstring(text, parser=_LXML_HTML_PARSER)
    count = sum(1 for _ in tree.iter())
    if count > max_nodes:
        raise ValueError(f"HTML DOM node count {count} exceeds budget {max_nodes}.")
    return tree


def _as_lxml_element(node: Tag | etree._Element) -> etree._Element:
    if isinstance(node, etree._Element):
        return node
    raw_html = str(node)
    parsed = lxml.html.fromstring(raw_html or "<div></div>", parser=_LXML_HTML_PARSER)
    return parsed


def _as_bs4_tag(node: Tag | BeautifulSoup | etree._Element) -> Tag:
    if isinstance(node, Tag):
        return node
    raw_html = lxml.html.tostring(node, encoding="unicode")
    soup = BeautifulSoup(raw_html, "lxml")
    body = soup.body
    if body is not None:
        first_child = body.find(True)
        if isinstance(first_child, Tag):
            return first_child
    first_tag = soup.find(True)
    assert isinstance(first_tag, Tag)
    return first_tag


def _normalize_text(text: str, *, preserve_newlines: bool) -> str | None:
    if preserve_newlines:
        lines = [" ".join(line.split()) for line in text.splitlines()]
        joined = "\n".join(line for line in lines if line)
        return joined or None
    cleaned = " ".join(text.split())
    return cleaned or None


def _lxml_element_text(el: etree._Element, *, preserve_newlines: bool) -> str | None:
    if not preserve_newlines:
        return _normalize_text(" ".join(el.itertext()), preserve_newlines=False)
    parts: list[str] = []

    def _walk(node: etree._Element) -> None:
        tag = str(node.tag).lower() if isinstance(node.tag, str) else ""
        if tag in _BLOCK_TAGS:
            parts.append("\n")
        if node.text:
            parts.append(node.text)
        for child in node:
            if isinstance(child.tag, str):
                _walk(child)
            if child.tail:
                parts.append(child.tail)
        if tag in _BLOCK_TAGS:
            parts.append("\n")

    _walk(el)
    return _normalize_text("".join(parts), preserve_newlines=True)


def _read_lxml_result_value(
    item: Any,
    *,
    extract: str,
    attr: str | None,
    preserve_newlines: bool,
) -> tuple[str | None, str | None, str | None]:
    if isinstance(item, etree._Element):
        if extract == "attr":
            assert attr is not None
            raw_attr = item.get(attr)
            if raw_attr is None:
                return None, None, None
            cleaned = str(raw_attr).strip()
            return (cleaned or None), None, None
        return _lxml_element_text(item, preserve_newlines=preserve_newlines), None, None

    if extract == "attr":
        return (
            None,
            "XPATH_ATTR_REQUIRES_ELEMENT",
            "FieldRule with extract='attr' requires XPath to match an HTML element, not text or scalar values.",
        )

    if item is None:
        return None, None, None
    if isinstance(item, bool):
        return ("true" if item else "false"), None, None
    if isinstance(item, float) and item.is_integer():
        return str(int(item)), None, None
    return _normalize_text(str(item), preserve_newlines=preserve_newlines), None, None


def compute_lxml_xpath_preview(el: etree._Element) -> str:
    """Compute a concise human-readable XPath-like location preview for an element."""
    segs: list[str] = []
    cur: etree._Element | None = el
    while cur is not None and isinstance(cur.tag, str):
        tag = cur.tag.lower()
        el_id = (cur.get("id") or "").strip()
        if el_id and _XPATH_IDENT_RE.match(el_id):
            segs.append(f"{tag}[@id='{el_id}']")
            break
        cls_attr = (cur.get("class") or "").strip()
        classes = [c for c in cls_attr.split() if _XPATH_IDENT_RE.match(c)]
        if classes:
            segs.append(f"{tag}[@class='{classes[0]}']")
        else:
            segs.append(tag)
        if tag == "body" or len(segs) >= 6:
            break
        cur = cur.getparent()
    segs.reverse()
    return "//" + "/".join(segs) if segs else "//*"


def select_xpath_nodes(
    root: etree._Element,
    expr: str,
    *,
    scope: str = "document",
    require_elements: bool = False,
    max_execution_ms: float = MAX_RULE_EXECUTION_MS,
) -> tuple[list[Any], str | None, str | None]:
    """Compile and evaluate an XPath expression with item isolation and budgeted execution.

    Budget enforcement split:
    - Pre-execution hard limits (before C-level libxml2 evaluation): `MAX_DOM_NODES`,
      `MAX_XPATH_LENGTH`, `MAX_XPATH_STEPS`, `MAX_XPATH_PREDICATES`,
      `MAX_XPATH_PREDICATE_DEPTH`, `MAX_XPATH_UNIONS`, disallowed external/reverse axes &
      functions, and nested/absolute `scope="item"` lexical isolation.
    - Runtime subtree isolation: for `scope="item"` on attached nodes, evaluation runs
      against a detached copy (`copy.deepcopy(root)`) so sibling/parent/document nodes
      are physically unreachable even at C evaluation time.
    - Post-execution checks (checked immediately after in-process `lxml` C call returns,
      not asynchronously interruptible mid-C-call): `max_execution_ms` (`RULE_BUDGET_EXCEEDED`)
      and `MAX_RULE_MATCHES` (`RULE_RESULT_BUDGET_EXCEEDED`).
    """
    compiled = validate_xpath_expression(expr, scope=scope, require_elements=require_elements)
    eval_root = copy.deepcopy(root) if (scope == "item" and root.getparent() is not None) else root
    started = time.monotonic()
    try:
        raw_res = compiled(eval_root)
    except etree.XPathError as exc:
        return [], "XPATH_EVAL_ERROR", f"XPath evaluation failed: {exc}"
    elapsed_ms = (time.monotonic() - started) * 1000.0
    if elapsed_ms > max_execution_ms:
        return (
            [],
            "RULE_BUDGET_EXCEEDED",
            f"XPath execution time {elapsed_ms:.1f}ms exceeded budget {max_execution_ms:.0f}ms.",
        )
    matches = list(raw_res) if isinstance(raw_res, list) else [raw_res]
    if len(matches) > MAX_RULE_MATCHES:
        return (
            [],
            "RULE_RESULT_BUDGET_EXCEEDED",
            f"XPath matched {len(matches)} items, exceeding budget {MAX_RULE_MATCHES}.",
        )
    if require_elements and any(not isinstance(m, etree._Element) for m in matches):
        return (
            [],
            "XPATH_ELEMENT_REQUIRED",
            "List XPath expression must return HTML elements, not text or scalar values.",
        )
    return matches, None, None


# ---------------------------------------------------------------------------
# JSONPath parser, validator & bounded evaluator
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class JsonPathSegment:
    kind: Literal["child", "index", "wildcard", "slice", "union", "recursive"]
    key: str | None = None
    index: int | None = None
    start: int | None = None
    end: int | None = None
    items: tuple[str | int, ...] = ()


@dataclass(frozen=True, slots=True)
class ParsedJsonPath:
    raw: str
    segments: tuple[JsonPathSegment, ...]
    is_definite: bool


def _read_quoted_jsonpath_string(expr: str, pos: int) -> tuple[str, int]:
    quote = expr[pos]
    pos += 1
    chars: list[str] = []
    while pos < len(expr):
        ch = expr[pos]
        if ch == "\\":
            pos += 1
            if pos >= len(expr):
                raise SelectorValidationError("JSONPATH_INVALID_SYNTAX", "Unterminated escape in JSONPath string.")
            chars.append(expr[pos])
            pos += 1
        elif ch == quote:
            return "".join(chars), pos + 1
        else:
            chars.append(ch)
            pos += 1
    raise SelectorValidationError("JSONPATH_INVALID_SYNTAX", "Unterminated quoted key in JSONPath expression.")


def _parse_jsonpath_bracket(expr: str, pos: int) -> tuple[JsonPathSegment, int]:
    # pos points to '['
    n = len(expr)
    pos += 1
    while pos < n and expr[pos].isspace():
        pos += 1
    if pos >= n:
        raise SelectorValidationError("JSONPATH_INVALID_SYNTAX", "Unterminated '[' in JSONPath expression.")

    # Reject filter predicates / scripts immediately
    if expr[pos] == "?":
        raise SelectorValidationError(
            "JSONPATH_UNSUPPORTED_SYNTAX",
            "JSONPath filter predicates '[?(...)]' are outside the declarative subset.",
        )

    # Wildcard [*]
    if expr[pos] == "*":
        pos += 1
        while pos < n and expr[pos].isspace():
            pos += 1
        if pos >= n or expr[pos] != "]":
            raise SelectorValidationError("JSONPATH_INVALID_SYNTAX", "Expected ']' after wildcard '*'.")
        return JsonPathSegment(kind="wildcard"), pos + 1

    # Inspect bracket content up to matching ']' outside quotes
    items: list[tuple[Literal["str", "int"], str | int]] = []
    has_colon = False
    slice_start: int | None = None
    slice_end: int | None = None

    # Check if this is a slice containing ':' outside quotes
    scan = pos
    q: str | None = None
    found_colon = False
    found_comma = False
    close_pos = -1
    while scan < n:
        c = expr[scan]
        if q is not None:
            if c == "\\":
                scan += 2
                continue
            if c == q:
                q = None
        else:
            if c in ("'", '"'):
                q = c
            elif c == "]":
                close_pos = scan
                break
            elif c == ":":
                found_colon = True
            elif c == ",":
                found_comma = True
            elif c in ("?", "@", "(", ")"):
                raise SelectorValidationError(
                    "JSONPATH_UNSUPPORTED_SYNTAX",
                    "JSONPath filters and script expressions are outside the declarative subset.",
                )
        scan += 1
    if close_pos == -1:
        raise SelectorValidationError("JSONPATH_INVALID_SYNTAX", "Unclosed '[' in JSONPath expression.")

    inner = expr[pos:close_pos].strip()
    if not inner:
        raise SelectorValidationError("JSONPATH_INVALID_SYNTAX", "Empty '[]' bracket in JSONPath expression.")

    if found_colon and not found_comma:
        has_colon = True
        colon_parts = inner.split(":")
        if len(colon_parts) != 2:
            raise SelectorValidationError(
                "JSONPATH_UNSUPPORTED_SYNTAX",
                "JSONPath slices only support '[start:end]' (step slices are not supported).",
            )
        raw_s, raw_e = colon_parts[0].strip(), colon_parts[1].strip()
        try:
            slice_start = int(raw_s) if raw_s else None
            slice_end = int(raw_e) if raw_e else None
        except ValueError as exc:
            raise SelectorValidationError("JSONPATH_INVALID_SYNTAX", "JSONPath slice bounds must be integers.") from exc
        return JsonPathSegment(kind="slice", start=slice_start, end=slice_end), close_pos + 1

    if has_colon:
        raise SelectorValidationError("JSONPATH_INVALID_SYNTAX", "Cannot combine slice and union inside '[...]'.")

    # Parse single item or comma-separated union
    cur = pos
    while cur < close_pos:
        while cur < close_pos and expr[cur].isspace():
            cur += 1
        if cur >= close_pos:
            raise SelectorValidationError("JSONPATH_INVALID_SYNTAX", "Trailing comma in JSONPath bracket.")
        if expr[cur] in ("'", '"'):
            s_val, cur = _read_quoted_jsonpath_string(expr, cur)
            items.append(("str", s_val))
        else:
            num_start = cur
            if expr[cur] == "-":
                cur += 1
            while cur < close_pos and expr[cur].isdigit():
                cur += 1
            raw_num = expr[num_start:cur]
            if not raw_num or raw_num == "-":
                raise SelectorValidationError(
                    "JSONPATH_INVALID_SYNTAX",
                    f"Unexpected token '{expr[num_start:close_pos]}' inside JSONPath '[...]'.",
                )
            items.append(("int", int(raw_num)))
        while cur < close_pos and expr[cur].isspace():
            cur += 1
        if cur < close_pos:
            if expr[cur] != ",":
                raise SelectorValidationError("JSONPATH_INVALID_SYNTAX", "Expected ',' or ']' in JSONPath bracket.")
            cur += 1
            if cur >= close_pos:
                raise SelectorValidationError("JSONPATH_INVALID_SYNTAX", "Trailing comma in JSONPath bracket.")

    if len(items) == 1:
        kind_tag, val = items[0]
        if kind_tag == "str":
            return JsonPathSegment(kind="child", key=str(val)), close_pos + 1
        return JsonPathSegment(kind="index", index=int(val)), close_pos + 1

    if len(items) > MAX_JSONPATH_UNION_ITEMS:
        raise SelectorValidationError(
            "JSONPATH_TOO_COMPLEX",
            f"JSONPath union has {len(items)} items; max is {MAX_JSONPATH_UNION_ITEMS}.",
        )
    return JsonPathSegment(kind="union", items=tuple(v for _, v in items)), close_pos + 1


def validate_jsonpath_expression(expr: str) -> ParsedJsonPath:
    """Validate and parse a bounded declarative JSONPath expression."""
    if not isinstance(expr, str):
        raise SelectorValidationError("JSONPATH_INVALID_SYNTAX", "JSONPath expression must be a string.")
    if "\x00" in expr or "\r" in expr or "\n" in expr:
        raise SelectorValidationError(
            "JSONPATH_INVALID_SYNTAX",
            "JSONPath expression must not contain NUL bytes or newlines.",
        )
    cleaned = expr.strip()
    if not cleaned:
        raise SelectorValidationError("EMPTY_SELECTOR", "JSONPath expression must not be empty.")
    if len(cleaned) > MAX_JSONPATH_LENGTH:
        raise SelectorValidationError(
            "JSONPATH_TOO_LONG",
            f"JSONPath length {len(cleaned)} exceeds {MAX_JSONPATH_LENGTH} characters.",
        )
    if not cleaned.startswith("$"):
        raise SelectorValidationError(
            "JSONPATH_INVALID_SYNTAX",
            "JSONPath expression must start with '$'.",
        )

    pos = 1
    n = len(cleaned)
    segments: list[JsonPathSegment] = []
    wildcard_count = 0

    while pos < n:
        if cleaned.startswith("..", pos):
            pos += 2
            wildcard_count += 1
            if pos >= n:
                raise SelectorValidationError("JSONPATH_INVALID_SYNTAX", "Trailing '..' in JSONPath expression.")
            if cleaned[pos] == "*":
                pos += 1
                segments.append(JsonPathSegment(kind="recursive", key=None))
                wildcard_count += 1
            elif cleaned[pos] == "[":
                seg, pos = _parse_jsonpath_bracket(cleaned, pos)
                if seg.kind == "child" and seg.key is not None:
                    segments.append(JsonPathSegment(kind="recursive", key=seg.key))
                elif seg.kind == "wildcard":
                    segments.append(JsonPathSegment(kind="recursive", key=None))
                    wildcard_count += 1
                else:
                    raise SelectorValidationError(
                        "JSONPATH_UNSUPPORTED_SYNTAX",
                        "Recursive descent '..' only supports a key name or wildcard.",
                    )
            else:
                ident_start = pos
                while pos < n and cleaned[pos] not in (".", "["):
                    if cleaned[pos] in ("(", ")", "?", "@", "*", "]", "'", '"'):
                        raise SelectorValidationError(
                            "JSONPATH_INVALID_SYNTAX",
                            f"Invalid character '{cleaned[pos]}' in JSONPath recursive key.",
                        )
                    pos += 1
                key = cleaned[ident_start:pos]
                if not key:
                    raise SelectorValidationError("JSONPATH_INVALID_SYNTAX", "Missing property name after '..'.")
                segments.append(JsonPathSegment(kind="recursive", key=key))
        elif cleaned[pos] == ".":
            pos += 1
            if pos >= n:
                raise SelectorValidationError("JSONPATH_INVALID_SYNTAX", "Trailing '.' in JSONPath expression.")
            if cleaned[pos] == "*":
                pos += 1
                wildcard_count += 1
                segments.append(JsonPathSegment(kind="wildcard"))
            else:
                ident_start = pos
                while pos < n and cleaned[pos] not in (".", "["):
                    if cleaned[pos] in ("(", ")", "?", "@", "*", "]", "'", '"'):
                        raise SelectorValidationError(
                            "JSONPATH_INVALID_SYNTAX",
                            f"Invalid character '{cleaned[pos]}' in JSONPath property name.",
                        )
                    pos += 1
                key = cleaned[ident_start:pos]
                if not key:
                    raise SelectorValidationError("JSONPATH_INVALID_SYNTAX", "Empty property name after '.'.")
                if pos < n and cleaned[pos] == "(":
                    raise SelectorValidationError(
                        "JSONPATH_UNSUPPORTED_SYNTAX",
                        "JSONPath function calls are outside the declarative subset.",
                    )
                segments.append(JsonPathSegment(kind="child", key=key))
        elif cleaned[pos] == "[":
            seg, pos = _parse_jsonpath_bracket(cleaned, pos)
            if seg.kind in ("wildcard", "slice"):
                wildcard_count += 1
            segments.append(seg)
        else:
            raise SelectorValidationError(
                "JSONPATH_INVALID_SYNTAX",
                f"Unexpected character '{cleaned[pos]}' at position {pos} in JSONPath expression.",
            )

        if len(segments) > MAX_JSONPATH_SEGMENTS:
            raise SelectorValidationError(
                "JSONPATH_TOO_COMPLEX",
                f"JSONPath has {len(segments)} segments; max is {MAX_JSONPATH_SEGMENTS}.",
            )
        if wildcard_count > MAX_JSONPATH_WILDCARDS:
            raise SelectorValidationError(
                "JSONPATH_TOO_COMPLEX",
                f"JSONPath uses {wildcard_count} wildcards/slices/descents; max is {MAX_JSONPATH_WILDCARDS}.",
            )

    is_definite = all(seg.kind in ("child", "index") for seg in segments)
    return ParsedJsonPath(raw=cleaned, segments=tuple(segments), is_definite=is_definite)


def parse_json_document(
    payload: str,
    *,
    max_depth: int = MAX_JSON_DEPTH,
    max_nodes: int = MAX_JSON_NODES,
) -> Any:
    """Parse JSON text safely and enforce structural root, nesting depth, and node budgets."""
    data = json.loads(payload)
    if not isinstance(data, (dict, list)):
        raise ValueError("[JSON:INVALID_JSON_ROOT] JSON sample root must be a JSON object or array.")

    node_count = 0
    stack: list[tuple[Any, int]] = [(data, 1)]
    while stack:
        val, depth = stack.pop()
        node_count += 1
        if depth > max_depth:
            raise ValueError(f"[JSON:JSON_DEPTH_EXCEEDED] JSON nesting depth {depth} exceeds budget {max_depth}.")
        if node_count > max_nodes:
            raise ValueError(f"[JSON:JSON_BUDGET_EXCEEDED] JSON node count exceeds budget {max_nodes}.")
        if isinstance(val, dict):
            for child in val.values():
                stack.append((child, depth + 1))
        elif isinstance(val, list):
            for child in val:
                stack.append((child, depth + 1))
    return data


def looks_like_json_document(payload: str) -> bool:
    """Return True if a text payload looks like a valid JSON object or array."""
    stripped = payload.lstrip()
    if not stripped or stripped[0] not in ("{", "["):
        return False
    try:
        parsed = json.loads(payload)
    except Exception:
        return False
    return isinstance(parsed, (dict, list))


def _format_json_child_path(base_path: str, key: str | int) -> str:
    if isinstance(key, int):
        return f"{base_path}[{key}]"
    if re.match(r"^[A-Za-z_][A-Za-z0-9_-]*$", key):
        return f"{base_path}.{key}"
    escaped = key.replace("\\", "\\\\").replace("'", "\\'")
    return f"{base_path}['{escaped}']"


def evaluate_jsonpath(
    root: Any,
    parsed: ParsedJsonPath,
    *,
    max_matches: int = MAX_RULE_MATCHES,
    max_steps: int = MAX_JSON_STEPS_VISITED,
    max_execution_ms: float = MAX_RULE_EXECUTION_MS,
) -> tuple[list[tuple[Any, str]], str | None, str | None]:
    """Evaluate a ParsedJsonPath against parsed JSON within step, result, and interruptible time budgets."""
    current: list[tuple[Any, str]] = [(root, "$")]
    steps = 0
    started = time.monotonic()

    def _bump(count: int = 1) -> tuple[str | None, str | None]:
        nonlocal steps
        steps += count
        if steps > max_steps:
            return "RULE_BUDGET_EXCEEDED", f"JSONPath evaluation exceeded {max_steps} traversal steps."
        if (steps & 255) == 0:
            elapsed_ms = (time.monotonic() - started) * 1000.0
            if elapsed_ms > max_execution_ms:
                return (
                    "RULE_BUDGET_EXCEEDED",
                    f"JSONPath execution time {elapsed_ms:.1f}ms exceeded budget {max_execution_ms:.0f}ms.",
                )
        return None, None

    for seg in parsed.segments:
        next_items: list[tuple[Any, str]] = []
        for node, path in current:
            err_c, err_m = _bump()
            if err_c is not None:
                return [], err_c, err_m
            if seg.kind == "child":
                assert seg.key is not None
                if isinstance(node, dict) and seg.key in node:
                    next_items.append((node[seg.key], _format_json_child_path(path, seg.key)))
            elif seg.kind == "index":
                assert seg.index is not None
                if isinstance(node, list):
                    idx = seg.index if seg.index >= 0 else len(node) + seg.index
                    if 0 <= idx < len(node):
                        next_items.append((node[idx], f"{path}[{idx}]"))
            elif seg.kind == "wildcard":
                if isinstance(node, dict):
                    for k, v in node.items():
                        err_c, err_m = _bump()
                        if err_c is not None:
                            return [], err_c, err_m
                        next_items.append((v, _format_json_child_path(path, str(k))))
                        if len(next_items) > max_matches:
                            return [], "RULE_RESULT_BUDGET_EXCEEDED", f"JSONPath matched more than {max_matches} items."
                elif isinstance(node, list):
                    for idx, v in enumerate(node):
                        err_c, err_m = _bump()
                        if err_c is not None:
                            return [], err_c, err_m
                        next_items.append((v, f"{path}[{idx}]"))
                        if len(next_items) > max_matches:
                            return [], "RULE_RESULT_BUDGET_EXCEEDED", f"JSONPath matched more than {max_matches} items."
            elif seg.kind == "slice":
                if isinstance(node, list):
                    sliced_indices = range(*slice(seg.start, seg.end).indices(len(node)))
                    for idx in sliced_indices:
                        err_c, err_m = _bump()
                        if err_c is not None:
                            return [], err_c, err_m
                        next_items.append((node[idx], f"{path}[{idx}]"))
                        if len(next_items) > max_matches:
                            return [], "RULE_RESULT_BUDGET_EXCEEDED", f"JSONPath matched more than {max_matches} items."
            elif seg.kind == "union":
                for u_item in seg.items:
                    if isinstance(u_item, str) and isinstance(node, dict) and u_item in node:
                        next_items.append((node[u_item], _format_json_child_path(path, u_item)))
                    elif isinstance(u_item, int) and isinstance(node, list):
                        idx = u_item if u_item >= 0 else len(node) + u_item
                        if 0 <= idx < len(node):
                            next_items.append((node[idx], f"{path}[{idx}]"))
                    if len(next_items) > max_matches:
                        return [], "RULE_RESULT_BUDGET_EXCEEDED", f"JSONPath matched more than {max_matches} items."
            elif seg.kind == "recursive":
                stack: list[tuple[Any, str]] = [(node, path)]
                while stack:
                    cur_node, cur_path = stack.pop()
                    err_c, err_m = _bump()
                    if err_c is not None:
                        return [], err_c, err_m
                    if isinstance(cur_node, dict):
                        if seg.key is None:
                            for k, v in cur_node.items():
                                next_items.append((v, _format_json_child_path(cur_path, str(k))))
                        elif seg.key in cur_node:
                            next_items.append((cur_node[seg.key], _format_json_child_path(cur_path, seg.key)))
                        for k, v in reversed(list(cur_node.items())):
                            if isinstance(v, (dict, list)):
                                stack.append((v, _format_json_child_path(cur_path, str(k))))
                    elif isinstance(cur_node, list):
                        if seg.key is None:
                            for idx, v in enumerate(cur_node):
                                next_items.append((v, f"{cur_path}[{idx}]"))
                        for idx in range(len(cur_node) - 1, -1, -1):
                            v = cur_node[idx]
                            if isinstance(v, (dict, list)):
                                stack.append((v, f"{cur_path}[{idx}]"))
                    if len(next_items) > max_matches:
                        return [], "RULE_RESULT_BUDGET_EXCEEDED", f"JSONPath matched more than {max_matches} items."

            if len(next_items) > max_matches:
                return [], "RULE_RESULT_BUDGET_EXCEEDED", f"JSONPath matched more than {max_matches} items."
        current = next_items
        if not current:
            break

    return current, None, None


def evaluate_jsonpath_list(
    root: Any,
    expr: str,
) -> tuple[list[tuple[Any, str]], str | None, str | None]:
    """Evaluate a JSONPath list expression, expanding definite array targets or preserving wildcard streams."""
    parsed = validate_jsonpath_expression(expr)
    matches, err_code, err_msg = evaluate_jsonpath(root, parsed)
    if err_code is not None:
        return [], err_code, err_msg
    if not matches:
        return [], None, None

    if parsed.is_definite:
        val, path = matches[0]
        if val is None:
            return [], None, None
        if isinstance(val, list):
            if len(val) > MAX_RULE_MATCHES:
                return (
                    [],
                    "RULE_RESULT_BUDGET_EXCEEDED",
                    f"JSONPath array has {len(val)} items, exceeding budget {MAX_RULE_MATCHES}.",
                )
            return [(item, f"{path}[{idx}]") for idx, item in enumerate(val)], None, None
        return (
            [],
            "JSONPATH_LIST_TYPE_MISMATCH",
            f"List JSONPath '{expr}' matched a {type(val).__name__} instead of a JSON array.",
        )

    return matches, None, None


# ---------------------------------------------------------------------------
# Post-extraction Regex validator & bounded executor
# ---------------------------------------------------------------------------

_REGEX_FLAG_BITS = {
    "i": re.IGNORECASE,
    "m": re.MULTILINE,
    "s": re.DOTALL,
}


def normalize_regex_flags(flags: str | None) -> RegexFlags | None:
    if flags is None:
        return None
    clean = flags.strip().lower()
    if not clean:
        return ""
    seen: set[str] = set()
    for ch in clean:
        if ch not in _REGEX_FLAG_BITS:
            raise SelectorValidationError(
                "REGEX_INVALID_FLAGS",
                f"Unsupported regex flag '{ch}'. Allowed flags are 'i', 'm', 's'.",
            )
        seen.add(ch)
    ordered = "".join(ch for ch in ("i", "m", "s") if ch in seen)
    return ordered  # type: ignore[return-value]


def _regex_flag_bits(flags: str | None) -> int:
    norm = normalize_regex_flags(flags) or ""
    bits = 0
    for ch in norm:
        bits |= _REGEX_FLAG_BITS[ch]
    return bits


def _subpattern_has_repeat_gt1(subpat: Any) -> bool:
    for op, av in subpat:
        if op in (sre_parse.MAX_REPEAT, sre_parse.MIN_REPEAT):
            _min_rep, max_rep, inner = av
            if max_rep == sre_parse.MAXREPEAT or max_rep > 1:
                return True
            if _subpattern_has_repeat_gt1(inner):
                return True
        elif op == sre_parse.SUBPATTERN:
            if _subpattern_has_repeat_gt1(av[-1]):
                return True
        elif op == sre_parse.BRANCH:
            for branch in av[1]:
                if _subpattern_has_repeat_gt1(branch):
                    return True
    return False


def _subpattern_has_any_or_repeat(subpat: Any) -> bool:
    for op, av in subpat:
        if op == sre_parse.ANY:
            return True
        if op in (sre_parse.MAX_REPEAT, sre_parse.MIN_REPEAT):
            return True
        if op == sre_parse.SUBPATTERN and _subpattern_has_any_or_repeat(av[-1]):
            return True
        if op == sre_parse.BRANCH and any(_subpattern_has_any_or_repeat(b) for b in av[1]):
            return True
    return False


def _leading_atoms(subpat: Any) -> set[str] | None:
    """Return conservative leading char/category markers, or None if unbounded/wildcard."""
    for op, av in subpat:
        if op == sre_parse.AT:
            continue
        if op == sre_parse.LITERAL:
            return {f"lit:{av}"}
        if op == sre_parse.NOT_LITERAL:
            return None
        if op == sre_parse.ANY:
            return None
        if op == sre_parse.IN:
            tags: set[str] = set()
            for item_op, item_av in av:
                if item_op == sre_parse.NEGATE:
                    return None
                if item_op == sre_parse.LITERAL:
                    tags.add(f"lit:{item_av}")
                elif item_op == sre_parse.CATEGORY:
                    tags.add(f"cat:{item_av}")
                elif item_op == sre_parse.RANGE:
                    lo, hi = item_av
                    if hi - lo <= 64:
                        for c in range(lo, hi + 1):
                            tags.add(f"lit:{c}")
                    else:
                        return None
            return tags
        if op == sre_parse.SUBPATTERN:
            return _leading_atoms(av[-1])
        return None
    return None


def _inspect_regex_ast(subpat: Any, *, inside_repeat_gt1: bool, counter: list[int]) -> None:
    for op, av in subpat:
        counter[0] += 1
        if counter[0] > MAX_REGEX_AST_NODES:
            raise SelectorValidationError(
                "REGEX_TOO_COMPLEX",
                f"Regex AST node count exceeds budget {MAX_REGEX_AST_NODES}.",
            )
        if op in (sre_parse.GROUPREF, getattr(sre_parse, "GROUPREF_EXISTS", None)):
            raise SelectorValidationError(
                "REGEX_UNSUPPORTED_SYNTAX",
                "Regex backreferences are disallowed for safety and portability.",
            )
        if op in (sre_parse.MAX_REPEAT, sre_parse.MIN_REPEAT):
            min_rep, max_rep, inner = av
            if min_rep > MAX_REGEX_REPEAT_BOUND or (
                max_rep != sre_parse.MAXREPEAT and max_rep > MAX_REGEX_REPEAT_BOUND
            ):
                raise SelectorValidationError(
                    "REGEX_REPEAT_TOO_LARGE",
                    f"Regex repetition bound exceeds {MAX_REGEX_REPEAT_BOUND}.",
                )
            is_gt1 = max_rep == sre_parse.MAXREPEAT or max_rep > 1
            if inside_repeat_gt1 and is_gt1:
                raise SelectorValidationError(
                    "REGEX_UNSAFE_QUANTIFIER",
                    "Nested quantifiers are rejected to prevent catastrophic backtracking.",
                )
            _inspect_regex_ast(inner, inside_repeat_gt1=(inside_repeat_gt1 or is_gt1), counter=counter)
        elif op == sre_parse.SUBPATTERN:
            _inspect_regex_ast(av[-1], inside_repeat_gt1=inside_repeat_gt1, counter=counter)
        elif op == sre_parse.BRANCH:
            branches = av[1]
            if inside_repeat_gt1:
                if any(_subpattern_has_any_or_repeat(b) for b in branches):
                    raise SelectorValidationError(
                        "REGEX_UNSAFE_QUANTIFIER",
                        "Repeated alternation containing wildcards or quantifiers is rejected for ReDoS safety.",
                    )
                seen_atoms: set[str] = set()
                for b in branches:
                    atoms = _leading_atoms(b)
                    if atoms is None or (seen_atoms & atoms):
                        raise SelectorValidationError(
                            "REGEX_UNSAFE_QUANTIFIER",
                            "Ambiguous overlapping alternation inside a quantifier is rejected for ReDoS safety.",
                        )
                    seen_atoms |= atoms
            for b in branches:
                _inspect_regex_ast(b, inside_repeat_gt1=inside_repeat_gt1, counter=counter)
        elif op in (sre_parse.ASSERT, sre_parse.ASSERT_NOT):
            _inspect_regex_ast(av[1], inside_repeat_gt1=False, counter=counter)


def validate_regex_rule(
    pattern: str,
    *,
    group: int = 0,
    flags: str | None = None,
) -> re.Pattern[str]:
    """Validate regex syntax, safety (anti-ReDoS), flags, and capture group existence."""
    if not isinstance(pattern, str):
        raise SelectorValidationError("REGEX_INVALID_SYNTAX", "Regex pattern must be a string.")
    if "\x00" in pattern:
        raise SelectorValidationError("REGEX_INVALID_SYNTAX", "Regex pattern must not contain NUL bytes.")
    if not pattern:
        raise SelectorValidationError("EMPTY_REGEX", "Regex pattern must not be empty.")
    if len(pattern) > MAX_REGEX_PATTERN_LENGTH:
        raise SelectorValidationError(
            "REGEX_TOO_LONG",
            f"Regex pattern length {len(pattern)} exceeds {MAX_REGEX_PATTERN_LENGTH} characters.",
        )
    if isinstance(group, bool) or not isinstance(group, int) or not (0 <= group <= MAX_REGEX_GROUP_INDEX):
        raise SelectorValidationError(
            "REGEX_GROUP_OUT_OF_RANGE",
            f"Regex capture group must be an integer in 0..{MAX_REGEX_GROUP_INDEX}.",
        )

    flag_bits = _regex_flag_bits(flags)
    try:
        parsed = sre_parse.parse(pattern, flag_bits)
        compiled = re.compile(pattern, flag_bits)
    except SelectorValidationError:
        raise
    except Exception as exc:
        raise SelectorValidationError("REGEX_INVALID_SYNTAX", f"Invalid regex pattern: {exc}") from exc

    _inspect_regex_ast(parsed, inside_repeat_gt1=False, counter=[0])

    if group > compiled.groups:
        raise SelectorValidationError(
            "REGEX_GROUP_OUT_OF_RANGE",
            f"Regex capture group {group} does not exist (pattern defines {compiled.groups} capture group(s)).",
        )
    return compiled


_REPLACE_GROUP_REF_RE = re.compile(r"\$(\d+)")


def _compile_replacement_for_python(replacement: str) -> str:
    """Translate portable Legado-style $1..$9 backreferences into Python \\g<1>..\\g<9>."""
    escaped = replacement.replace("\\", "\\\\")
    return _REPLACE_GROUP_REF_RE.sub(lambda m: f"\\g<{m.group(1)}>", escaped)


def validate_regex_replace_rule(
    pattern: str,
    replacement: str = "",
    flags: str | None = None,
) -> re.Pattern[str]:
    """Validate a bounded regex purification/replacement rule (ReDoS-checked)."""
    compiled = validate_regex_rule(pattern, group=0, flags=flags)
    if not isinstance(replacement, str):
        raise SelectorValidationError("REGEX_INVALID_REPLACEMENT", "Replacement must be a string.")
    if len(replacement) > MAX_REPLACEMENT_LENGTH:
        raise SelectorValidationError(
            "REGEX_REPLACEMENT_TOO_LONG",
            f"Replacement length {len(replacement)} exceeds max {MAX_REPLACEMENT_LENGTH}.",
        )
    if "\r" in replacement or "\n" in replacement:
        raise SelectorValidationError(
            "REGEX_INVALID_REPLACEMENT",
            "Replacement string must not contain CR/LF newlines.",
        )
    for m in _REPLACE_GROUP_REF_RE.finditer(replacement):
        grp = int(m.group(1))
        if grp == 0 or grp > 9:
            raise SelectorValidationError(
                "REGEX_GROUP_OUT_OF_RANGE",
                f"Replacement backreference '${grp}' must be between $1 and $9.",
            )
        if grp > compiled.groups:
            raise SelectorValidationError(
                "REGEX_GROUP_OUT_OF_RANGE",
                f"Replacement backreference '${grp}' exceeds pattern capture group count ({compiled.groups}).",
            )
    return compiled


_REGEX_WORKER_SCRIPT = r"""
import functools, json, re, sys

@functools.lru_cache(maxsize=256)
def _compile(pattern: str, flag_bits: int) -> re.Pattern[str]:
    return re.compile(pattern, flag_bits)

for raw_line in sys.stdin:
    if not raw_line:
        break
    try:
        req = json.loads(raw_line)
        compiled = _compile(req["p"], int(req["f"]))
        op = req.get("op", "search")
        if op == "sub":
            replaced = compiled.sub(req["r"], req["t"])
            resp = {"ok": True, "matched": True, "value": replaced}
        else:
            matched = compiled.search(req["t"])
            if matched is None:
                resp = {"ok": True, "matched": False}
            else:
                resp = {"ok": True, "matched": True, "value": matched.group(int(req["g"]))}
    except Exception as exc:
        resp = {"ok": False, "error": str(exc)}
    sys.stdout.write(json.dumps(resp, ensure_ascii=True) + "\n")
    sys.stdout.flush()
""".strip()


class _RegexSandboxWorker:
    """Thread-safe persistent isolated subprocess worker for hard-interruptible regex search."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None

    def _kill_proc_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=2.0)
        except Exception:
            pass
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    def _ensure_proc_locked(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._kill_proc_locked()
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._proc = subprocess.Popen(
            [sys.executable, "-I", "-u", "-c", _REGEX_WORKER_SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            creationflags=creation_flags,
        )
        return self._proc

    def close(self) -> None:
        with self._lock:
            self._kill_proc_locked()

    def sub(
        self,
        pattern: str,
        py_replacement: str,
        text: str,
        *,
        flag_bits: int,
        timeout_ms: int,
    ) -> tuple[bool, str | None, str | None, str | None]:
        """Execute regex substitution inside the isolated subprocess killed on timeout."""
        payload = json.dumps(
            {"op": "sub", "p": pattern, "f": flag_bits, "r": py_replacement, "t": text},
            ensure_ascii=True,
        ) + "\n"
        return self._run_payload(payload, timeout_ms=timeout_ms)

    def _run_payload(
        self,
        payload: str,
        *,
        timeout_ms: int,
    ) -> tuple[bool, str | None, str | None, str | None]:
        timeout_sec = max(0.001, float(timeout_ms) / 1000.0)

        with self._lock:
            for attempt in range(2):
                proc = self._ensure_proc_locked()
                assert proc.stdin is not None and proc.stdout is not None
                try:
                    proc.stdin.write(payload)
                    proc.stdin.flush()
                except Exception:
                    self._kill_proc_locked()
                    if attempt == 0:
                        continue
                    return False, None, "REGEX_WORKER_ERROR", "Regex sandbox worker failed while receiving input."

                out_box: list[str] = []

                def _read_one() -> None:
                    try:
                        line = proc.stdout.readline()  # type: ignore[union-attr]
                        out_box.append(line)
                    except Exception:
                        pass

                reader = threading.Thread(target=_read_one, daemon=True)
                reader.start()
                reader.join(timeout=timeout_sec)

                if reader.is_alive():
                    self._kill_proc_locked()
                    reader.join(timeout=1.0)
                    return (
                        False,
                        None,
                        "RULE_BUDGET_EXCEEDED",
                        f"Regex execution exceeded interruptible timeout budget {timeout_ms}ms and was terminated.",
                    )

                raw_resp = out_box[0] if out_box else ""
                if not raw_resp:
                    self._kill_proc_locked()
                    if attempt == 0:
                        continue
                    return False, None, "REGEX_WORKER_ERROR", "Regex sandbox worker exited unexpectedly."

                try:
                    resp = json.loads(raw_resp)
                except Exception as exc:
                    self._kill_proc_locked()
                    return False, None, "REGEX_WORKER_ERROR", f"Invalid response from regex worker: {exc}"

                if not resp.get("ok"):
                    return False, None, "REGEX_INVALID_SYNTAX", f"Regex execution failed: {resp.get('error', 'unknown')}"
                return bool(resp.get("matched")), resp.get("value"), None, None

        return False, None, "REGEX_WORKER_ERROR", "Regex sandbox worker unavailable."

    def search(
        self,
        pattern: str,
        text: str,
        *,
        group: int,
        flag_bits: int,
        timeout_ms: int,
    ) -> tuple[bool, str | None, str | None, str | None]:
        """Execute regex search inside an isolated subprocess killed on timeout.

        Returns:
            (matched, captured_value_or_none, error_code, error_message)
        """
        payload = json.dumps(
            {"op": "search", "p": pattern, "f": flag_bits, "g": group, "t": text},
            ensure_ascii=True,
        ) + "\n"
        return self._run_payload(payload, timeout_ms=timeout_ms)


_REGEX_WORKER = _RegexSandboxWorker()
atexit.register(_REGEX_WORKER.close)


def run_regex_search_bounded(
    pattern: str,
    text: str,
    *,
    group: int = 0,
    flags: str | None = None,
    timeout_ms: int = MAX_RULE_EXECUTION_MS,
) -> tuple[bool, str | None, str | None, str | None]:
    """Validate regex rule and run search under an interruptible subprocess timeout."""
    validate_regex_rule(pattern, group=group, flags=flags)
    flag_bits = _regex_flag_bits(flags)
    return _REGEX_WORKER.search(pattern, text, group=group, flag_bits=flag_bits, timeout_ms=timeout_ms)


def run_regex_replace_bounded(
    pattern: str,
    replacement: str,
    text: str,
    *,
    flags: str | None = None,
    timeout_ms: int = MAX_RULE_EXECUTION_MS,
) -> tuple[str | None, str | None, str | None]:
    """Validate regex replace rule and run substitution under an interruptible subprocess timeout."""
    validate_regex_replace_rule(pattern, replacement, flags=flags)
    py_repl = _compile_replacement_for_python(replacement)
    flag_bits = _regex_flag_bits(flags)
    ok, value, err_code, err_msg = _REGEX_WORKER.sub(
        pattern, py_repl, text, flag_bits=flag_bits, timeout_ms=timeout_ms
    )
    if err_code is not None or not ok:
        return None, err_code or "REGEX_WORKER_ERROR", err_msg
    return value, None, None


def _extract_replace_rule_tuple(rule: Any) -> tuple[str, str, str | None]:
    if isinstance(rule, dict):
        return str(rule.get("pattern", "")), str(rule.get("replacement", "")), rule.get("flags")
    return str(getattr(rule, "pattern")), str(getattr(rule, "replacement", "")), getattr(rule, "flags", None)


def apply_content_replace_regex(
    body: str,
    replace_rules: Sequence[Any] | None,
    *,
    timeout_ms: int = MAX_RULE_EXECUTION_MS,
) -> tuple[str | None, str | None, str | None]:
    """Apply ordered regex purification rules to merged chapter body text."""
    if not replace_rules:
        return body, None, None
    current = body
    for idx, rule in enumerate(replace_rules):
        if len(current) > MAX_REGEX_INPUT_CHARS:
            return (
                None,
                "REGEX_INPUT_TOO_LARGE",
                f"Content length {len(current)} exceeds regex input budget {MAX_REGEX_INPUT_CHARS}.",
            )
        pattern, replacement, flags = _extract_replace_rule_tuple(rule)
        try:
            validate_regex_replace_rule(pattern, replacement, flags=flags)
        except SelectorValidationError as exc:
            return None, exc.code, f"replaceRegex[{idx}]: {exc.message}"
        replaced, err_code, err_msg = run_regex_replace_bounded(
            pattern, replacement, current, flags=flags, timeout_ms=timeout_ms
        )
        if err_code is not None or replaced is None:
            return None, err_code or "REGEX_WORKER_ERROR", err_msg
        current = replaced
    normalized = _normalize_text(current, preserve_newlines=True)
    return normalized, None, None


def _apply_replace_rules_to_extraction(
    ext: FieldExtraction,
    replace_rules: Sequence[Any] | None,
    *,
    preserve_newlines: bool,
    required: bool,
    timeout_ms: int = MAX_RULE_EXECUTION_MS,
) -> FieldExtraction:
    if not replace_rules or ext.error_code is not None or ext.value is None:
        return ext
    current = ext.value
    for idx, rule in enumerate(replace_rules):
        if len(current) > MAX_REGEX_INPUT_CHARS:
            return FieldExtraction(
                value=None,
                match_count=ext.match_count,
                warning_code=ext.warning_code,
                warning_message=ext.warning_message,
                warning_field_subpath=ext.warning_field_subpath,
                error_code="REGEX_INPUT_TOO_LARGE",
                error_message=(
                    f"Extracted text length {len(current)} exceeds regex input budget {MAX_REGEX_INPUT_CHARS}."
                ),
                error_field_subpath=f"replaceRules[{idx}]",
            )
        pattern, replacement, flags = _extract_replace_rule_tuple(rule)
        try:
            validate_regex_replace_rule(pattern, replacement, flags=flags)
        except SelectorValidationError as exc:
            return FieldExtraction(
                value=None,
                match_count=ext.match_count,
                warning_code=ext.warning_code,
                warning_message=ext.warning_message,
                warning_field_subpath=ext.warning_field_subpath,
                error_code=exc.code,
                error_message=exc.message,
                error_field_subpath=f"replaceRules[{idx}]",
            )
        replaced, err_code, err_msg = run_regex_replace_bounded(
            pattern, replacement, current, flags=flags, timeout_ms=timeout_ms
        )
        if err_code is not None or replaced is None:
            return FieldExtraction(
                value=None,
                match_count=ext.match_count,
                warning_code=ext.warning_code,
                warning_message=ext.warning_message,
                warning_field_subpath=ext.warning_field_subpath,
                error_code=err_code or "REGEX_WORKER_ERROR",
                error_message=err_msg,
                error_field_subpath=f"replaceRules[{idx}]",
            )
        current = replaced

    normalized = _normalize_text(current, preserve_newlines=preserve_newlines)
    if normalized is None:
        if required:
            return FieldExtraction(
                value=None,
                match_count=ext.match_count,
                warning_code=ext.warning_code,
                warning_message=ext.warning_message,
                warning_field_subpath=ext.warning_field_subpath,
                error_code="REGEX_EMPTY_RESULT",
                error_message="Post-extraction replaceRules produced an empty string.",
                error_field_subpath="replaceRules",
            )
        return FieldExtraction(
            value=None,
            match_count=ext.match_count,
            warning_code="REGEX_EMPTY_RESULT",
            warning_message="Post-extraction replaceRules produced an empty string.",
            warning_field_subpath="replaceRules",
        )
    return FieldExtraction(
        value=normalized,
        match_count=ext.match_count,
        warning_code=ext.warning_code,
        warning_message=ext.warning_message,
        warning_field_subpath=ext.warning_field_subpath,
    )


def apply_regex_post(
    raw_value: str,
    *,
    pattern: str,
    group: int = 0,
    flags: str | None = None,
    preserve_newlines: bool = False,
    required: bool = True,
) -> tuple[str | None, str | None, str | None, str | None, str | None, str | None]:
    """Apply validated post-extraction regex matching/grouping.

    Returns:
        (value, warning_code, warning_message, warning_subpath, error_code, error_message, error_subpath)
        packed via FieldExtraction helper below — see `_apply_regex_to_extraction`.
    """
    raise NotImplementedError("Use _apply_regex_to_extraction directly.")


def _apply_regex_to_extraction(
    ext: FieldExtraction,
    *,
    regex_pattern: str,
    regex_group: int,
    regex_flags: str | None,
    preserve_newlines: bool,
    required: bool,
    timeout_ms: int = MAX_RULE_EXECUTION_MS,
) -> FieldExtraction:
    if ext.error_code is not None or ext.value is None:
        return ext
    if len(ext.value) > MAX_REGEX_INPUT_CHARS:
        return FieldExtraction(
            value=None,
            match_count=ext.match_count,
            warning_code=ext.warning_code,
            warning_message=ext.warning_message,
            warning_field_subpath=ext.warning_field_subpath,
            error_code="REGEX_INPUT_TOO_LARGE",
            error_message=(
                f"Extracted text length {len(ext.value)} exceeds regex input budget {MAX_REGEX_INPUT_CHARS}."
            ),
            error_field_subpath="regex",
        )

    try:
        validate_regex_rule(regex_pattern, group=regex_group, flags=regex_flags)
    except SelectorValidationError as exc:
        sub = "regex.group" if exc.code == "REGEX_GROUP_OUT_OF_RANGE" else "regex.pattern"
        return FieldExtraction(
            value=None,
            match_count=ext.match_count,
            error_code=exc.code,
            error_message=exc.message,
            error_field_subpath=sub,
        )

    matched_ok, captured, exec_err_code, exec_err_msg = _REGEX_WORKER.search(
        regex_pattern,
        ext.value,
        group=regex_group,
        flag_bits=_regex_flag_bits(regex_flags),
        timeout_ms=timeout_ms,
    )
    if exec_err_code is not None:
        return FieldExtraction(
            value=None,
            match_count=ext.match_count,
            warning_code=ext.warning_code,
            warning_message=ext.warning_message,
            warning_field_subpath=ext.warning_field_subpath,
            error_code=exec_err_code,
            error_message=exec_err_msg,
            error_field_subpath="regex",
        )

    if not matched_ok:
        if required:
            return FieldExtraction(
                value=None,
                match_count=ext.match_count,
                warning_code=ext.warning_code,
                warning_message=ext.warning_message,
                warning_field_subpath=ext.warning_field_subpath,
                error_code="REGEX_NO_MATCH",
                error_message="Post-extraction regex matched nothing against extracted text.",
                error_field_subpath="regex",
            )
        return FieldExtraction(
            value=None,
            match_count=ext.match_count,
            warning_code="REGEX_NO_MATCH",
            warning_message="Post-extraction regex matched nothing against optional field text.",
            warning_field_subpath="regex",
        )

    if captured is None:
        if required:
            return FieldExtraction(
                value=None,
                match_count=ext.match_count,
                warning_code=ext.warning_code,
                warning_message=ext.warning_message,
                warning_field_subpath=ext.warning_field_subpath,
                error_code="REGEX_GROUP_UNMATCHED",
                error_message=f"Regex matched overall text, but optional capture group {regex_group} did not participate.",
                error_field_subpath="regex.group",
            )
        return FieldExtraction(
            value=None,
            match_count=ext.match_count,
            warning_code="REGEX_GROUP_UNMATCHED",
            warning_message=f"Regex matched overall text, but optional capture group {regex_group} did not participate.",
            warning_field_subpath="regex.group",
        )

    normalized = _normalize_text(captured, preserve_newlines=preserve_newlines)
    if normalized is None:
        if required:
            return FieldExtraction(
                value=None,
                match_count=ext.match_count,
                warning_code=ext.warning_code,
                warning_message=ext.warning_message,
                warning_field_subpath=ext.warning_field_subpath,
                error_code="REGEX_NO_MATCH",
                error_message="Post-extraction regex capture group produced an empty string.",
                error_field_subpath="regex",
            )
        return FieldExtraction(
            value=None,
            match_count=ext.match_count,
            warning_code="REGEX_NO_MATCH",
            warning_message="Post-extraction regex capture group produced an empty string.",
            warning_field_subpath="regex",
        )

    return FieldExtraction(
        value=normalized,
        match_count=ext.match_count,
        warning_code=ext.warning_code,
        warning_message=ext.warning_message,
        warning_field_subpath=ext.warning_field_subpath,
    )


# ---------------------------------------------------------------------------
# Unified multi-engine list & field extractors
# ---------------------------------------------------------------------------


def select_list_items(
    doc: Any,
    *,
    list_rule_type: RuleType,
    list_selector: str,
) -> tuple[list[Any], list[str], str | None, str | None]:
    """Select list items for search/toc/explore using css_v1, xpath, or jsonpath."""
    if list_rule_type == "css_v1":
        validate_css_selector(list_selector)
        soup = doc if isinstance(doc, (BeautifulSoup, Tag)) else _as_bs4_tag(doc)
        items = list(soupsieve.select(list_selector, soup))
        if len(items) > MAX_RULE_MATCHES:
            return (
                [],
                [],
                "RULE_RESULT_BUDGET_EXCEEDED",
                f"CSS listSelector matched {len(items)} items, exceeding budget {MAX_RULE_MATCHES}.",
            )
        return items, ["" for _ in items], None, None

    if list_rule_type == "xpath":
        el = doc if isinstance(doc, etree._Element) else _as_lxml_element(doc)
        matches, err_code, err_msg = select_xpath_nodes(
            el, list_selector, scope="document", require_elements=True
        )
        if err_code is not None:
            return [], [], err_code, err_msg
        return matches, [compute_lxml_xpath_preview(m) for m in matches[:5]], None, None

    # jsonpath
    matches_with_paths, err_code, err_msg = evaluate_jsonpath_list(doc, list_selector)
    if err_code is not None:
        return [], [], err_code, err_msg
    return (
        [item for item, _ in matches_with_paths],
        [p for _, p in matches_with_paths[:5]],
        None,
        None,
    )


def extract_rule_field(
    root_node: Any,
    *,
    rule_type: RuleType,
    scope: str,
    selector: str | None,
    extract: str,
    attr: str | None,
    base_page_url: str,
    allowed_origin: str,
    is_url: bool = False,
    preserve_newlines: bool = False,
    regex_pattern: str | None = None,
    regex_group: int = 0,
    regex_flags: str | None = None,
    replace_rules: Sequence[Any] | None = None,
    extra_allowed_origins: tuple[str, ...] = (),
    required: bool = True,
) -> FieldExtraction:
    """Extract a scalar field using css_v1, xpath, or jsonpath plus optional post-regex & replaceRules."""
    if rule_type == "css_v1":
        target = root_node if isinstance(root_node, (BeautifulSoup, Tag)) else _as_bs4_tag(root_node)
        if regex_pattern is None and not replace_rules:
            return extract_css_field(
                target,
                scope=scope,
                selector=selector,
                extract=extract,
                attr=attr,
                base_page_url=base_page_url,
                allowed_origin=allowed_origin,
                is_url=is_url,
                preserve_newlines=preserve_newlines,
                extra_allowed_origins=extra_allowed_origins,
            )
        # Extract raw text/attr first, apply regex + replaceRules, then resolve URL if is_url
        raw_ext = extract_css_field(
            target,
            scope=scope,
            selector=selector,
            extract=extract,
            attr=attr,
            base_page_url=base_page_url,
            allowed_origin=allowed_origin,
            is_url=False,
            preserve_newlines=preserve_newlines,
        )
        post_ext = raw_ext
        if regex_pattern is not None:
            post_ext = _apply_regex_to_extraction(
                post_ext,
                regex_pattern=regex_pattern,
                regex_group=regex_group,
                regex_flags=regex_flags,
                preserve_newlines=preserve_newlines,
                required=required,
            )
        if replace_rules:
            post_ext = _apply_replace_rules_to_extraction(
                post_ext,
                replace_rules,
                preserve_newlines=preserve_newlines,
                required=required,
            )
        if post_ext.error_code is not None or post_ext.value is None or not is_url:
            return post_ext
        resolved, url_err, url_msg = resolve_and_validate_url(
            post_ext.value,
            base_page_url=base_page_url,
            allowed_origin=allowed_origin,
            extra_allowed_origins=extra_allowed_origins,
        )
        if url_err is not None:
            return FieldExtraction(
                value=None,
                match_count=post_ext.match_count,
                warning_code=post_ext.warning_code,
                warning_message=post_ext.warning_message,
                error_code=url_err,
                error_message=url_msg,
            )
        return FieldExtraction(
            value=resolved,
            match_count=post_ext.match_count,
            warning_code=post_ext.warning_code,
            warning_message=post_ext.warning_message,
        )

    if rule_type == "xpath":
        el = root_node if isinstance(root_node, etree._Element) else _as_lxml_element(root_node)
        if scope == "self":
            matches: list[Any] = [el]
        else:
            assert selector is not None
            matches, err_code, err_msg = select_xpath_nodes(
                el,
                selector,
                scope=scope,
                require_elements=(extract == "attr"),
            )
            if err_code is not None:
                return FieldExtraction(
                    value=None,
                    match_count=0,
                    error_code=err_code,
                    error_message=err_msg,
                    error_field_subpath="selector",
                )

        match_count = len(matches)
        if match_count == 0:
            return FieldExtraction(value=None, match_count=0)

        warning_code: str | None = None
        warning_message: str | None = None
        if match_count > 1:
            warning_code = "AMBIGUOUS_MATCH"
            warning_message = f"Selector matched {match_count} nodes; using the first match."

        raw_value, val_err_code, val_err_msg = _read_lxml_result_value(
            matches[0],
            extract=extract,
            attr=attr,
            preserve_newlines=preserve_newlines,
        )
        if val_err_code is not None:
            return FieldExtraction(
                value=None,
                match_count=match_count,
                warning_code=warning_code,
                warning_message=warning_message,
                error_code=val_err_code,
                error_message=val_err_msg,
                error_field_subpath="extract",
            )
        ext = FieldExtraction(
            value=raw_value,
            match_count=match_count,
            warning_code=warning_code,
            warning_message=warning_message,
        )
        if regex_pattern is not None:
            ext = _apply_regex_to_extraction(
                ext,
                regex_pattern=regex_pattern,
                regex_group=regex_group,
                regex_flags=regex_flags,
                preserve_newlines=preserve_newlines,
                required=required,
            )
        if replace_rules:
            ext = _apply_replace_rules_to_extraction(
                ext,
                replace_rules,
                preserve_newlines=preserve_newlines,
                required=required,
            )
        if ext.error_code is not None or ext.value is None or not is_url:
            return ext
        resolved, url_err, url_msg = resolve_and_validate_url(
            ext.value,
            base_page_url=base_page_url,
            allowed_origin=allowed_origin,
            extra_allowed_origins=extra_allowed_origins,
        )
        if url_err is not None:
            return FieldExtraction(
                value=None,
                match_count=ext.match_count,
                warning_code=ext.warning_code,
                warning_message=ext.warning_message,
                error_code=url_err,
                error_message=url_msg,
            )
        return FieldExtraction(
            value=resolved,
            match_count=ext.match_count,
            warning_code=ext.warning_code,
            warning_message=ext.warning_message,
        )

    # jsonpath
    if extract == "attr" or attr is not None:
        return FieldExtraction(
            value=None,
            match_count=0,
            error_code="JSONPATH_ATTR_UNSUPPORTED",
            error_message="JSONPath rules must use extract='text' without 'attr'.",
            error_field_subpath="extract",
        )
    if scope == "self":
        matches_jp = [(root_node, "$")]
    else:
        assert selector is not None
        if scope == "item" and not isinstance(root_node, (dict, list)):
            return FieldExtraction(
                value=None,
                match_count=0,
                error_code="JSONPATH_TYPE_MISMATCH",
                error_message=(
                    f"List item is a scalar ({type(root_node).__name__}); use scope='self' instead of selector '{selector}'."
                ),
                error_field_subpath="scope",
            )
        parsed = validate_jsonpath_expression(selector)
        matches_jp, err_code, err_msg = evaluate_jsonpath(root_node, parsed)
        if err_code is not None:
            return FieldExtraction(
                value=None,
                match_count=0,
                error_code=err_code,
                error_message=err_msg,
                error_field_subpath="selector",
            )

    match_count = len(matches_jp)
    if match_count == 0:
        return FieldExtraction(value=None, match_count=0)

    warning_code = None
    warning_message = None
    if match_count > 1:
        warning_code = "AMBIGUOUS_MATCH"
        warning_message = f"JSONPath matched {match_count} values; using the first match."

    first_val = matches_jp[0][0]
    if first_val is None:
        return FieldExtraction(
            value=None,
            match_count=match_count,
            warning_code=warning_code,
            warning_message=warning_message,
        )
    if isinstance(first_val, (dict, list)):
        return FieldExtraction(
            value=None,
            match_count=match_count,
            warning_code=warning_code,
            warning_message=warning_message,
            error_code="JSONPATH_TYPE_MISMATCH",
            error_message=(
                f"Scalar JSONPath field matched a JSON {type(first_val).__name__}; select a scalar leaf value."
            ),
            error_field_subpath="selector",
        )
    if is_url and not isinstance(first_val, str):
        return FieldExtraction(
            value=None,
            match_count=match_count,
            warning_code=warning_code,
            warning_message=warning_message,
            error_code="JSONPATH_TYPE_MISMATCH",
            error_message=f"URL JSONPath field requires a string value, got {type(first_val).__name__}.",
            error_field_subpath="selector",
        )
    if isinstance(first_val, bool):
        raw_str: str | None = "true" if first_val else "false"
    elif isinstance(first_val, (int, float)):
        raw_str = str(first_val)
    else:
        raw_str = _normalize_text(str(first_val), preserve_newlines=preserve_newlines)

    ext = FieldExtraction(
        value=raw_str,
        match_count=match_count,
        warning_code=warning_code,
        warning_message=warning_message,
    )
    if regex_pattern is not None:
        ext = _apply_regex_to_extraction(
            ext,
            regex_pattern=regex_pattern,
            regex_group=regex_group,
            regex_flags=regex_flags,
            preserve_newlines=preserve_newlines,
            required=required,
        )
    if replace_rules:
        ext = _apply_replace_rules_to_extraction(
            ext,
            replace_rules,
            preserve_newlines=preserve_newlines,
            required=required,
        )
    if ext.error_code is not None or ext.value is None or not is_url:
        return ext
    resolved, url_err, url_msg = resolve_and_validate_url(
        ext.value,
        base_page_url=base_page_url,
        allowed_origin=allowed_origin,
        extra_allowed_origins=extra_allowed_origins,
    )
    if url_err is not None:
        return FieldExtraction(
            value=None,
            match_count=ext.match_count,
            warning_code=ext.warning_code,
            warning_message=ext.warning_message,
            error_code=url_err,
            error_message=url_msg,
        )
    return FieldExtraction(
        value=resolved,
        match_count=ext.match_count,
        warning_code=ext.warning_code,
        warning_message=ext.warning_message,
    )


def extract_rule_all_urls(
    root_node: Any,
    *,
    rule_type: RuleType,
    scope: str,
    selector: str | None,
    extract: str,
    attr: str | None,
    base_page_url: str,
    allowed_origin: str,
    regex_pattern: str | None = None,
    regex_group: int = 0,
    regex_flags: str | None = None,
) -> tuple[list[str], int, str | None, str | None]:
    """Resolve and deduplicate every non-empty URL matched by a css_v1, xpath, or jsonpath rule."""
    if rule_type == "css_v1" and regex_pattern is None:
        target = root_node if isinstance(root_node, (BeautifulSoup, Tag)) else _as_bs4_tag(root_node)
        return extract_css_all_urls(
            target,
            scope=scope,
            selector=selector,
            extract=extract,
            attr=attr,
            base_page_url=base_page_url,
            allowed_origin=allowed_origin,
        )

    raw_candidates: list[str] = []
    raw_match_count = 0

    if rule_type == "css_v1":
        target = root_node if isinstance(root_node, (BeautifulSoup, Tag)) else _as_bs4_tag(root_node)
        if scope == "self":
            nodes: list[Tag] = [target] if isinstance(target, Tag) else []
        else:
            assert selector is not None
            validate_css_selector(selector)
            nodes = list(soupsieve.select(selector, target))
        raw_match_count = len(nodes)
        for node in nodes:
            ext = extract_css_field(
                node,
                scope="self",
                selector=None,
                extract=extract,
                attr=attr,
                base_page_url=base_page_url,
                allowed_origin=allowed_origin,
                is_url=False,
            )
            if ext.value is not None:
                raw_candidates.append(ext.value)
    elif rule_type == "xpath":
        el = root_node if isinstance(root_node, etree._Element) else _as_lxml_element(root_node)
        if scope == "self":
            x_matches: list[Any] = [el]
        else:
            assert selector is not None
            x_matches, err_code, err_msg = select_xpath_nodes(
                el, selector, scope=scope, require_elements=(extract == "attr")
            )
            if err_code is not None:
                return [], 0, err_code, err_msg
        raw_match_count = len(x_matches)
        for item in x_matches:
            val, v_err, v_msg = _read_lxml_result_value(
                item, extract=extract, attr=attr, preserve_newlines=False
            )
            if v_err is not None:
                return [], raw_match_count, v_err, v_msg
            if val is not None:
                raw_candidates.append(val)
    else:
        if extract == "attr" or attr is not None:
            return [], 0, "JSONPATH_ATTR_UNSUPPORTED", "JSONPath rules must use extract='text' without 'attr'."
        if scope == "self":
            jp_matches = [(root_node, "$")]
        else:
            assert selector is not None
            parsed = validate_jsonpath_expression(selector)
            jp_matches, err_code, err_msg = evaluate_jsonpath(root_node, parsed)
            if err_code is not None:
                return [], 0, err_code, err_msg
        raw_match_count = len(jp_matches)
        for val, _ in jp_matches:
            if val is None:
                continue
            if not isinstance(val, str):
                return (
                    [],
                    raw_match_count,
                    "JSONPATH_TYPE_MISMATCH",
                    f"URL JSONPath field requires a string value, got {type(val).__name__}.",
                )
            if val.strip():
                raw_candidates.append(val.strip())

    if raw_match_count == 0:
        return [], 0, None, None

    distinct_urls: list[str] = []
    seen: set[str] = set()
    for cand in raw_candidates:
        effective = cand
        if regex_pattern is not None:
            post = _apply_regex_to_extraction(
                FieldExtraction(value=cand, match_count=1),
                regex_pattern=regex_pattern,
                regex_group=regex_group,
                regex_flags=regex_flags,
                preserve_newlines=False,
                required=True,
            )
            if post.error_code is not None:
                return distinct_urls, raw_match_count, post.error_code, post.error_message
            if post.value is None:
                continue
            effective = post.value
        resolved, err_code, err_msg = resolve_and_validate_url(
            effective, base_page_url=base_page_url, allowed_origin=allowed_origin
        )
        if err_code is not None or resolved is None:
            return distinct_urls, raw_match_count, err_code or "INVALID_URL", err_msg
        if resolved not in seen:
            seen.add(resolved)
            distinct_urls.append(resolved)

    return distinct_urls, raw_match_count, None, None
