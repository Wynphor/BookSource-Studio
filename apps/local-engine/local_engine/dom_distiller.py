"""Novel-specialized HTML/JSON DOM distiller for compact, high-signal LLM prompts."""

from __future__ import annotations

import json
import re
from typing import Any

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

STRIP_TAGS = ("script", "style", "svg", "noscript", "iframe", "canvas", "link", "meta", "template")
KEEP_ATTRS = frozenset(
    {"id", "class", "href", "src", "action", "method", "name", "type", "placeholder", "value", "title", "rel"}
)
LIST_CONTAINERS = frozenset({"ul", "ol", "dl", "tbody", "table", "div", "section", "main", "nav"})


def _truncate_json_obj(obj: Any, *, depth: int = 0) -> Any:
    if depth > 6:
        return "..."
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in list(obj.items())[:20]:
            out[str(k)] = _truncate_json_obj(v, depth=depth + 1)
        if len(obj) > 20:
            out["__omitted_keys__"] = len(obj) - 20
        return out
    if isinstance(obj, list):
        if len(obj) <= 4:
            return [_truncate_json_obj(x, depth=depth + 1) for x in obj]
        return (
            [_truncate_json_obj(x, depth=depth + 1) for x in obj[:3]]
            + [f"... ({len(obj) - 4} similar items omitted) ..."]
            + [_truncate_json_obj(obj[-1], depth=depth + 1)]
        )
    if isinstance(obj, str) and len(obj) > 280:
        return obj[:280] + "..."
    return obj


def _collapse_repeated_siblings(container: Tag, *, stage: str, head_keep: int = 4, tail_keep: int = 2) -> None:
    """Collapse long runs of same-tag child elements while keeping head & tail (preserves reverse & pagination)."""
    children = [c for c in container.children if isinstance(c, Tag)]
    threshold = 9 if stage == "content" else 10
    if len(children) <= threshold:
        return

    # Group consecutive same-tag runs
    i = 0
    while i < len(children):
        tag_name = children[i].name
        j = i + 1
        while j < len(children) and children[j].name == tag_name:
            j += 1
        run_len = j - i
        if run_len > head_keep + tail_keep + 2:
            if stage == "content" and tag_name == "p":
                keep_h, keep_t = 6, 3
            else:
                keep_h, keep_t = head_keep, tail_keep
            if run_len > keep_h + keep_t + 1:
                omitted = run_len - keep_h - keep_t
                for node in children[i + keep_h : j - keep_t]:
                    node.decompose()
                marker = Comment(f" ... omitted {omitted} similar <{tag_name}> items ... ")
                children[j - keep_t].insert_before(marker)
        i = j


def _collapse_text(node: Tag, *, max_len: int) -> None:
    for text in list(node.find_all(string=True)):
        if isinstance(text, Comment):
            continue
        if not isinstance(text, NavigableString):
            continue
        cleaned = re.sub(r"\s+", " ", str(text)).strip()
        if not cleaned:
            text.extract()
        elif len(cleaned) > max_len:
            text.replace_with(cleaned[:max_len] + "...")
        elif cleaned != str(text):
            text.replace_with(cleaned)


def distill_html_for_ai(
    raw: str,
    stage: str,
    *,
    sample_format: str = "html",
    max_chars: int = 12000,
) -> str:
    """Distill noisy novel HTML/JSON down to a compact, selector-faithful representation."""
    text = (raw or "").strip()
    if not text:
        return ""

    if sample_format == "json" or (text.startswith(("{", "[")) and stage != "content_html"):
        try:
            parsed = json.loads(text)
            compact = json.dumps(_truncate_json_obj(parsed), ensure_ascii=False, indent=2)
            return compact[:max_chars] + ("\n... (truncated)" if len(compact) > max_chars else "")
        except json.JSONDecodeError:
            pass

    soup = BeautifulSoup(text, "lxml")

    # Strip comments first
    for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()

    # Strip non-content / noisy tags
    for tag in soup.find_all(STRIP_TAGS):
        tag.decompose()

    # Keep only selector-relevant attributes
    for tag in soup.find_all(True):
        attrs = dict(tag.attrs)
        new_attrs: dict[str, Any] = {}
        for k, v in attrs.items():
            kl = k.lower()
            if kl in KEEP_ATTRS:
                if kl == "href" and isinstance(v, str) and len(v) > 220:
                    new_attrs[k] = v[:220]
                elif kl == "src" and isinstance(v, str) and v.startswith("data:"):
                    continue
                else:
                    new_attrs[k] = v
        tag.attrs = new_attrs

    # Collapse repeated children inside common list containers (bottom-up so nested lists collapse cleanly)
    containers = [t for t in soup.find_all(LIST_CONTAINERS)]
    for container in reversed(containers):
        if container.parent is None:
            continue
        _collapse_repeated_siblings(container, stage=stage)

    root = soup.body if soup.body is not None else soup
    max_text_len = 260 if stage == "content" else 100
    _collapse_text(root, max_len=max_text_len)

    # Also keep <title> if present for context
    title_str = ""
    if soup.title and soup.title.string:
        t = re.sub(r"\s+", " ", soup.title.string).strip()
        if t:
            title_str = f"<title>{t[:80]}</title>\n"

    rendered = title_str + str(root)
    # Remove blank lines / excessive whitespace between tags
    rendered = re.sub(r">\s+<", ">\n<", rendered)
    rendered = re.sub(r"\n{2,}", "\n", rendered).strip()

    if len(rendered) > max_chars:
        head_budget = int(max_chars * 0.65)
        tail_budget = max_chars - head_budget - 60
        rendered = (
            rendered[:head_budget]
            + "\n<!-- ... middle truncated for token budget ... -->\n"
            + rendered[-tail_budget:]
        )
    return rendered
