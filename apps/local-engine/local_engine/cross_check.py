"""Lightweight live anti-false-green cross-check (2nd book / 2nd category / explore page 2)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from core import runner
from core.heuristics import book_url_skeleton
from core.runner import PageSample
from core.source_spec import SourceSpec, validate_source

from .ai_engine import detect_content_obfuscation
from .fetcher import AntiBotChallengeError, fetch_page


def _format_exc(exc: BaseException) -> str:
    msg = str(exc).strip()
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


def _norm_url(url: str) -> str:
    return (url or "").split("#")[0].rstrip("/")


def _collect_candidate_books(
    spec: SourceSpec,
    stage_samples: dict[str, list[PageSample]],
    *,
    exclude_url: str,
) -> list[str]:
    excl_norm = _norm_url(exclude_url)
    detail_skel = book_url_skeleton(exclude_url) if exclude_url else None
    preferred: list[str] = []
    fallback: list[str] = []
    seen: set[str] = {excl_norm}

    def _add_rows(rows: Any) -> None:
        if not isinstance(rows, list):
            return
        for row in rows:
            if not isinstance(row, dict):
                continue
            bu = str(row.get("bookUrl") or "").strip()
            bn = _norm_url(bu)
            if not bu or bn in seen:
                continue
            seen.add(bn)
            if detail_skel and detail_skel != "/" and book_url_skeleton(bu) == detail_skel:
                preferred.append(bu)
            else:
                fallback.append(bu)

    search_list = stage_samples.get("search") or []
    if search_list:
        s_res = runner.test_stage(spec, "search", search_list[0])
        if s_res.ok:
            _add_rows(s_res.extracted)

    explore_list = stage_samples.get("explore") or []
    if explore_list and spec.explore is not None:
        e_res = runner.test_explore_list(spec, explore_list[0])
        if e_res.ok:
            _add_rows(e_res.extracted)

    return preferred + fallback


async def _fetch_http_sample(
    url: str,
    stage: str,
    *,
    referer: str | None,
    profiles_root: Path,
    timeout: float,
    verify_ssl: bool,
    browser_channel: str | None,
) -> PageSample:
    fp = await fetch_page(
        url,
        mode="http",
        method="GET",
        timeout=timeout,
        verify_ssl=verify_ssl,
        referer=referer,
        profiles_root=profiles_root,
        browser_channel=browser_channel,
    )
    return PageSample(
        pageUrl=fp.final_url,
        requestedUrl=fp.url,
        stage=stage,  # type: ignore[arg-type]
        html=fp.text,
        sampleFormat=fp.sample_format,
        requestMethod=fp.request_method,
        requestBodySha256=fp.request_body_sha256,
    )


async def run_live_cross_check(
    spec_dict: dict[str, Any],
    stage_samples: dict[str, list[PageSample]],
    *,
    profiles_root: Path,
    timeout: float = 12.0,
    verify_ssl: bool = True,
    browser_channel: str | None = None,
) -> dict[str, Any]:
    """Run 3 lightweight live HTTP checks to disprove single-sample overfitting."""
    val = validate_source(spec_dict)
    if not val.valid or val.spec is None:
        return {
            "ok": False,
            "executedCount": 0,
            "passedCount": 0,
            "failedCount": 1,
            "skippedCount": 0,
            "totalLatencyMs": 0,
            "error": "SourceSpec 校验未通过，无法执行在线抽检",
            "steps": [],
        }

    spec = val.spec
    detail_list = stage_samples.get("detail") or []
    bound_detail_url = detail_list[0].pageUrl if detail_list else ""
    detail_skel = book_url_skeleton(bound_detail_url) if bound_detail_url else None
    explore_list = stage_samples.get("explore") or []
    bound_explore_url = _norm_url(explore_list[0].pageUrl) if explore_list else ""

    steps: list[dict[str, Any]] = []
    t_all = time.monotonic()

    # Check 1: second_book (detail -> toc -> content)
    candidates = _collect_candidate_books(spec, stage_samples, exclude_url=bound_detail_url)
    if not candidates:
        steps.append(
            {
                "id": "second_book",
                "label": "第2本书全链实测",
                "status": "skip",
                "latencyMs": 0,
                "error": "搜索与发现样本中没有找到除测试书之外的第 2 本书链接",
            }
        )
    else:
        b2_url = candidates[0]
        t0 = time.monotonic()
        try:
            d_sample = await _fetch_http_sample(
                b2_url,
                "detail",
                referer=spec.baseUrl,
                profiles_root=profiles_root,
                timeout=timeout,
                verify_ssl=verify_ssl,
                browser_channel=browser_channel,
            )
            d_res = runner.test_stage(spec, "detail", d_sample)
            if not d_res.ok or not isinstance(d_res.extracted, dict) or not d_res.extracted.get("title"):
                raise RuntimeError(f"第2本书详情提取失败：{d_res.diagnostics[0].message if d_res.diagnostics else '标题为空'}")
            book_title = str(d_res.extracted["title"])
            toc_url = str(d_res.extracted.get("tocUrl") or d_sample.pageUrl)

            if _norm_url(toc_url) == _norm_url(d_sample.pageUrl):
                t_sample = PageSample(
                    pageUrl=d_sample.pageUrl,
                    requestedUrl=d_sample.requestedUrl,
                    stage="toc",
                    html=d_sample.html,
                    sampleFormat=d_sample.sampleFormat,
                )
            else:
                t_sample = await _fetch_http_sample(
                    toc_url,
                    "toc",
                    referer=d_sample.pageUrl,
                    profiles_root=profiles_root,
                    timeout=timeout,
                    verify_ssl=verify_ssl,
                    browser_channel=browser_channel,
                )
            t_res = runner.test_stage(spec, "toc", t_sample)
            if not t_res.ok or not isinstance(t_res.extracted, list) or not t_res.extracted:
                raise RuntimeError(f"第2本书目录提取失败：{t_res.diagnostics[0].message if t_res.diagnostics else '章节为空'}")
            ch_url = str(t_res.extracted[0].get("chapterUrl") or "")
            if not ch_url:
                raise RuntimeError("第2本书首章链接为空")

            c_sample = await _fetch_http_sample(
                ch_url,
                "content",
                referer=t_sample.pageUrl,
                profiles_root=profiles_root,
                timeout=timeout,
                verify_ssl=verify_ssl,
                browser_channel=browser_channel,
            )
            c_res = runner.test_stage(spec, "content", c_sample)
            body = str((c_res.extracted or {}).get("body") or "") if isinstance(c_res.extracted, dict) else ""
            non_pag_errors = [
                d for d in c_res.diagnostics
                if d.severity == "error"
                and d.code not in ("PAGINATION_MISSING_PAGE", "PAGINATION_CONTINUATION_UNVERIFIED")
            ]
            if non_pag_errors or len(body.strip()) < 60:
                reason = non_pag_errors[0].message if non_pag_errors else f"正文过短（{len(body.strip())} 字）"
                raise RuntimeError(f"第2本书正文提取失败：{reason}")
            obf = detect_content_obfuscation(body)
            if obf is not None:
                raise RuntimeError(f"第2本书正文检测到疑似字体混淆（{obf['ratio']*100:.1f}%）")

            steps.append(
                {
                    "id": "second_book",
                    "label": "第2本书全链实测",
                    "status": "pass",
                    "latencyMs": int((time.monotonic() - t0) * 1000),
                    "bookUrl": b2_url,
                    "bookTitle": book_title,
                    "chapterCount": len(t_res.extracted),
                    "bodyChars": len(body.strip()),
                    "bodySnippet": body.strip()[:120],
                    "error": None,
                }
            )
        except AntiBotChallengeError as exc:
            steps.append(
                {
                    "id": "second_book",
                    "label": "第2本书全链实测",
                    "status": "fail",
                    "latencyMs": int((time.monotonic() - t0) * 1000),
                    "bookUrl": b2_url,
                    "error": f"触发反爬验证（不自动绕过）：{exc}",
                }
            )
        except Exception as exc:
            steps.append(
                {
                    "id": "second_book",
                    "label": "第2本书全链实测",
                    "status": "fail",
                    "latencyMs": int((time.monotonic() - t0) * 1000),
                    "bookUrl": b2_url,
                    "error": _format_exc(exc),
                }
            )

    # Check 2: second_category
    if spec.explore is None or len(spec.explore.categories) < 2:
        steps.append(
            {
                "id": "second_category",
                "label": "第2个发现分类实测",
                "status": "skip",
                "latencyMs": 0,
                "error": "发现分类少于 2 个，跳过交叉检查",
            }
        )
    else:
        cat2 = next(
            (c for c in spec.explore.categories if _norm_url(c.url.replace("{page}", "1")) != bound_explore_url),
            spec.explore.categories[1],
        )
        cat2_url = cat2.url.replace("{page}", "1")
        t0 = time.monotonic()
        try:
            e2_sample = await _fetch_http_sample(
                cat2_url,
                "explore",
                referer=spec.baseUrl,
                profiles_root=profiles_root,
                timeout=timeout,
                verify_ssl=verify_ssl,
                browser_channel=browser_channel,
            )
            e2_res = runner.test_explore_list(spec, e2_sample)
            rows = e2_res.extracted if isinstance(e2_res.extracted, list) else []
            if not e2_res.ok or len(rows) < 2:
                raise RuntimeError(f"分类「{cat2.title}」命中不足（{len(rows)} 条）")
            if detail_skel and detail_skel != "/":
                skel_hits = sum(1 for r in rows if book_url_skeleton(str(r.get("bookUrl") or "")) == detail_skel)
                if skel_hits == 0:
                    raise RuntimeError(f"分类「{cat2.title}」提取链接均不匹配 detail 路径骨架 {detail_skel}")
            steps.append(
                {
                    "id": "second_category",
                    "label": "第2个发现分类实测",
                    "status": "pass",
                    "latencyMs": int((time.monotonic() - t0) * 1000),
                    "categoryTitle": cat2.title,
                    "url": cat2_url,
                    "matchCount": len(rows),
                    "sampleTitles": [str(r.get("title") or "")[:30] for r in rows[:3]],
                    "error": None,
                }
            )
        except Exception as exc:
            steps.append(
                {
                    "id": "second_category",
                    "label": "第2个发现分类实测",
                    "status": "fail",
                    "latencyMs": int((time.monotonic() - t0) * 1000),
                    "categoryTitle": cat2.title,
                    "url": cat2_url,
                    "error": _format_exc(exc),
                }
            )

    # Check 3: explore_page2
    paged_cat = None
    if spec.explore is not None:
        paged_cats = [c for c in spec.explore.categories if "{page}" in c.url]
        if paged_cats:
            paged_cat = next(
                (c for c in paged_cats if _norm_url(c.url.replace("{page}", "1")) == bound_explore_url),
                paged_cats[0],
            )
    if paged_cat is None:
        steps.append(
            {
                "id": "explore_page2",
                "label": "发现源第2页翻页实测",
                "status": "skip",
                "latencyMs": 0,
                "error": "未配置含 {page} 占位符的发现分类，跳过翻页实测",
            }
        )
    else:
        p1_url = paged_cat.url.replace("{page}", "1")
        p2_url = paged_cat.url.replace("{page}", "2")
        t0 = time.monotonic()
        try:
            if explore_list and _norm_url(p1_url) == bound_explore_url:
                p1_sample = explore_list[0]
            else:
                p1_sample = await _fetch_http_sample(
                    p1_url,
                    "explore",
                    referer=spec.baseUrl,
                    profiles_root=profiles_root,
                    timeout=timeout,
                    verify_ssl=verify_ssl,
                    browser_channel=browser_channel,
                )
            p1_res = runner.test_explore_list(spec, p1_sample)
            p1_urls = {
                _norm_url(str(r.get("bookUrl") or ""))
                for r in (p1_res.extracted if isinstance(p1_res.extracted, list) else [])
                if isinstance(r, dict) and r.get("bookUrl")
            }

            p2_sample = await _fetch_http_sample(
                p2_url,
                "explore",
                referer=p1_url,
                profiles_root=profiles_root,
                timeout=timeout,
                verify_ssl=verify_ssl,
                browser_channel=browser_channel,
            )
            p2_res = runner.test_explore_list(spec, p2_sample)
            p2_rows = p2_res.extracted if isinstance(p2_res.extracted, list) else []
            p2_urls = {
                _norm_url(str(r.get("bookUrl") or ""))
                for r in p2_rows
                if isinstance(r, dict) and r.get("bookUrl")
            }
            if not p2_res.ok or len(p2_rows) < 2:
                raise RuntimeError(f"第2页命中不足（{len(p2_rows)} 条）")
            new_books = p2_urls - p1_urls
            if not new_books:
                raise RuntimeError("第2页结果与第1页完全重复，疑似假翻页模板")
            steps.append(
                {
                    "id": "explore_page2",
                    "label": "发现源第2页翻页实测",
                    "status": "pass",
                    "latencyMs": int((time.monotonic() - t0) * 1000),
                    "categoryTitle": paged_cat.title,
                    "url": p2_url,
                    "matchCount": len(p2_rows),
                    "newBookCount": len(new_books),
                    "error": None,
                }
            )
        except Exception as exc:
            steps.append(
                {
                    "id": "explore_page2",
                    "label": "发现源第2页翻页实测",
                    "status": "fail",
                    "latencyMs": int((time.monotonic() - t0) * 1000),
                    "categoryTitle": paged_cat.title,
                    "url": p2_url,
                    "error": _format_exc(exc),
                }
            )

    passed = sum(1 for s in steps if s["status"] == "pass")
    failed = sum(1 for s in steps if s["status"] == "fail")
    skipped = sum(1 for s in steps if s["status"] == "skip")
    return {
        "ok": failed == 0 and passed > 0,
        "executedCount": passed + failed,
        "passedCount": passed,
        "failedCount": failed,
        "skippedCount": skipped,
        "totalLatencyMs": int((time.monotonic() - t_all) * 1000),
        "steps": steps,
    }
