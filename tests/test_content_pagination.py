"""Core verification suite for intra-chapter novel content pagination and Legado 3 export."""

from __future__ import annotations

import hashlib
import json

from adapters.base import build_default_registry
from adapters.legado3 import Legado3Adapter
from core import runner as core_runner
from core.runner import ChainAssertions, PageSample
from core.source_spec import validate_source
from tests.helpers import FIXTURES_DIR


def _sample(stage: str, url: str, html: str) -> PageSample:
    raw = html.encode("utf-8")
    return PageSample(
        pageUrl=url,
        stage=stage,  # type: ignore[arg-type]
        html=html,
        sha256=hashlib.sha256(raw).hexdigest(),
        byteSize=len(raw),
    )


def _load_paginated_fixtures() -> tuple[dict, dict[str, str]]:
    spec_raw = json.loads((FIXTURES_DIR / "specs" / "valid_novel_paginated_v1.json").read_text(encoding="utf-8"))
    base = FIXTURES_DIR / "novel_site_paginated"
    pages = {
        "search": (base / "search.html").read_text(encoding="utf-8"),
        "detail": (base / "detail.html").read_text(encoding="utf-8"),
        "toc": (base / "toc.html").read_text(encoding="utf-8"),
        "ch1_p1": (base / "book" / "1001" / "ch-1-p1.html").read_text(encoding="utf-8"),
        "ch1_p2": (base / "book" / "1001" / "sub" / "ch-1-p2.html").read_text(encoding="utf-8"),
        "ch2_p1": (base / "book" / "1001" / "ch-2-p1.html").read_text(encoding="utf-8"),
        "ch_cycle_p2": (base / "book" / "1001" / "sub" / "ch-cycle-p2.html").read_text(encoding="utf-8"),
        "ch_dup_p2": (base / "book" / "1001" / "sub" / "ch-dup-p2.html").read_text(encoding="utf-8"),
    }
    return spec_raw, pages


def test_content_pagination_core_happy_path_and_edge_cases() -> None:
    spec_raw, pages = _load_paginated_fixtures()
    val = validate_source(spec_raw)
    assert val.valid and val.spec is not None
    spec = val.spec

    base_url = "https://fixture.example.test"
    search_sample = _sample("search", f"{base_url}/search?q=%E6%98%9F%E6%B5%B7", pages["search"])
    detail_sample = _sample("detail", f"{base_url}/book/1001.html", pages["detail"])
    toc_sample = _sample("toc", f"{base_url}/book/1001/toc.html", pages["toc"])
    ch1_p1 = _sample("content", f"{base_url}/book/1001/ch-1-p1.html", pages["ch1_p1"])
    ch1_p2 = _sample("content", f"{base_url}/book/1001/sub/ch-1-p2.html", pages["ch1_p2"])
    ch2_p1 = _sample("content", f"{base_url}/book/1001/ch-2-p1.html", pages["ch2_p1"])

    res_ok = core_runner.test_chain_by_stage(
        spec,
        {"search": search_sample, "detail": detail_sample, "toc": toc_sample, "content": ch1_p1},
        "星海",
        content_continuation_samples=[ch1_p2],
        assertions=ChainAssertions(
            expectedBookTitle="星海远航",
            expectedContentSnippet="第一页第一段：星舰在晨雾中缓缓离开泊位。",
            expectedContinuationSnippet="ALPHA-CONTINUE-99",
            forbiddenNextChapterSnippet="BETA-CHAPTER2-FORBIDDEN",
            expectedMinContentPages=2,
        ),
    )
    assert res_ok.ok is True
    assert res_ok.contentVerificationScope == "FULL_CHAPTER_VERIFIED"
    pag = res_ok.stages["content"].pagination
    assert pag is not None
    assert pag.pagesMerged == 2
    assert pag.fullChapterVerified is True
    assert pag.stopReason == "NEXT_CHAPTER_BOUNDARY"
    assert pag.stoppedAtUrl == f"{base_url}/book/1001/ch-2-p1.html"
    merged_body = res_ok.stages["content"].extracted["body"]
    assert "ALPHA-CONTINUE-99" in merged_body
    assert "BETA-CHAPTER2-FORBIDDEN" not in merged_body

    # First-page only -> FULL_CHAPTER_PENDING
    res_p1_only = core_runner.test_chain_by_stage(
        spec,
        {"search": search_sample, "detail": detail_sample, "toc": toc_sample, "content": ch1_p1},
        "星海",
        content_continuation_samples=[],
    )
    assert res_p1_only.ok is False
    assert res_p1_only.contentVerificationScope == "FULL_CHAPTER_PENDING"

    # Missing page 3
    p2_need_p3 = _sample(
        "content",
        f"{base_url}/book/1001/sub/ch-1-p2.html",
        pages["ch1_p2"].replace("../ch-2-p1.html", "ch-1-p3.html"),
    )
    res_missing_p3 = core_runner.test_chain_by_stage(
        spec,
        {"search": search_sample, "detail": detail_sample, "toc": toc_sample, "content": ch1_p1},
        "星海",
        content_continuation_samples=[p2_need_p3],
    )
    assert res_missing_p3.ok is False
    assert res_missing_p3.stages["content"].pagination.stopReason == "MISSING_NEXT_PAGE"

    # Cycle detection
    p1_to_cycle = _sample(
        "content",
        f"{base_url}/book/1001/ch-1-p1.html",
        pages["ch1_p1"].replace("sub/ch-1-p2.html", "sub/ch-cycle-p2.html"),
    )
    ch_cycle_p2 = _sample("content", f"{base_url}/book/1001/sub/ch-cycle-p2.html", pages["ch_cycle_p2"])
    res_cycle = core_runner.test_chain_by_stage(
        spec,
        {"search": search_sample, "detail": detail_sample, "toc": toc_sample, "content": p1_to_cycle},
        "星海",
        content_continuation_samples=[ch_cycle_p2],
    )
    assert res_cycle.ok is False
    assert res_cycle.stages["content"].pagination.stopReason == "CYCLE_DETECTED"

    # Duplicate content detection
    p1_to_dup = _sample(
        "content",
        f"{base_url}/book/1001/ch-1-p1.html",
        pages["ch1_p1"].replace("sub/ch-1-p2.html", "sub/ch-dup-p2.html"),
    )
    ch_dup_p2 = _sample("content", f"{base_url}/book/1001/sub/ch-dup-p2.html", pages["ch_dup_p2"])
    res_dup = core_runner.test_chain_by_stage(
        spec,
        {"search": search_sample, "detail": detail_sample, "toc": toc_sample, "content": p1_to_dup},
        "星海",
        content_continuation_samples=[ch_dup_p2],
    )
    assert res_dup.ok is False
    assert res_dup.stages["content"].pagination.stopReason == "DUPLICATE_CONTENT"

    # Single-page backward compatibility
    single_spec = validate_source(json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))).spec
    assert single_spec is not None
    novel_dir = FIXTURES_DIR / "novel_site"
    single_samples = [
        _sample("search", f"{base_url}/search?q=%E6%98%9F%E6%B5%B7", (novel_dir / "search.html").read_text(encoding="utf-8")),
        _sample("detail", f"{base_url}/book/1001.html", (novel_dir / "detail.html").read_text(encoding="utf-8")),
        _sample("toc", f"{base_url}/book/1001/toc.html", (novel_dir / "toc.html").read_text(encoding="utf-8")),
        _sample("content", f"{base_url}/book/1001/ch-1.html", (novel_dir / "chapter1.html").read_text(encoding="utf-8")),
    ]
    res_single = core_runner.test_chain(single_spec, {s.pageUrl: s for s in single_samples}, "星海")
    assert res_single.ok is True
    assert res_single.contentVerificationScope == "FIRST_PAGE_SAMPLE"
    assert ch2_p1.pageUrl.endswith("ch-2-p1.html")


def test_content_pagination_legado_adapter() -> None:
    spec_raw, _pages = _load_paginated_fixtures()
    pag_spec = validate_source(spec_raw).spec
    assert pag_spec is not None

    registry = build_default_registry()
    legado = registry.get("legado-3")
    assert isinstance(legado, Legado3Adapter)
    assert legado.capabilities().contentPagination is True

    leg_chk = legado.check(pag_spec, "3.26101819")
    assert leg_chk.ok is True
    assert any(d.code == "ADAPTER_MAX_PAGES_NOT_ENFORCED" for d in leg_chk.diagnostics)

    leg_obj = json.loads(legado.export(pag_spec, "3.26101819").content)
    assert leg_obj[0]["ruleContent"]["nextContentUrl"] == "@css:a.next-page@href"

    single_spec = validate_source(json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))).spec
    assert single_spec is not None
    single_leg_obj = json.loads(legado.export(single_spec, "3.26101819").content)
    assert "nextContentUrl" not in single_leg_obj[0]["ruleContent"]


def test_content_pagination_full_chapter_determination() -> None:
    spec_raw, pages = _load_paginated_fixtures()
    spec = validate_source(spec_raw).spec
    assert spec is not None
    base_url = "https://fixture.example.test"

    search_s = _sample("search", f"{base_url}/search?q=%E6%98%9F%E6%B5%B7", pages["search"])
    detail_s = _sample("detail", f"{base_url}/book/1001.html", pages["detail"])
    toc_s = _sample("toc", f"{base_url}/book/1001/toc.html", pages["toc"])

    p1_no_next = _sample(
        "content",
        f"{base_url}/book/1001/ch-1-p1.html",
        pages["ch1_p1"].replace('<a class="next-page" href="sub/ch-1-p2.html">下一页（章内续页）</a>', ""),
    )
    res_p1_zero = core_runner.test_chain_by_stage(
        spec,
        {"search": search_s, "detail": detail_s, "toc": toc_s, "content": p1_no_next},
        "星海",
        content_continuation_samples=[],
    )
    assert res_p1_zero.ok is False
    assert res_p1_zero.stages["content"].pagination.stopReason == "FIRST_PAGE_NO_NEXT_LINK"

    p2_final = _sample(
        "content",
        f"{base_url}/book/1001/sub/ch-1-p2.html",
        pages["ch1_p2"].replace('<a class="next-page" href="../ch-2-p1.html">下一章：第二章 归途</a>', ""),
    )
    res_zero_bound = core_runner.test_chain_by_stage(
        spec,
        {"search": search_s, "detail": detail_s, "toc": toc_s, "content": p1_no_next},
        "星海",
        content_continuation_samples=[p2_final],
    )
    assert res_zero_bound.ok is False
    assert res_zero_bound.stages["content"].pagination.stopReason == "UNCONSUMED_CONTINUATIONS"

    p1_to_p2 = _sample("content", f"{base_url}/book/1001/ch-1-p1.html", pages["ch1_p1"])
    res_true_end = core_runner.test_chain_by_stage(
        spec,
        {"search": search_s, "detail": detail_s, "toc": toc_s, "content": p1_to_p2},
        "星海",
        content_continuation_samples=[p2_final],
    )
    assert res_true_end.ok is True
    assert res_true_end.contentVerificationScope == "FULL_CHAPTER_VERIFIED"
    assert res_true_end.stages["content"].pagination.stopReason == "NO_NEXT_LINK"
