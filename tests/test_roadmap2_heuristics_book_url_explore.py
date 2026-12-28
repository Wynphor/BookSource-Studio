"""Roadmap Item 2: Executor-backed heuristics, Book URL 3-stage chain, and Legado Explore verification."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from playwright.async_api import async_playwright
from sqlalchemy import inspect

from adapters.code_novel_reader import CodeNovelReaderAdapter
from adapters.legado3 import LEGADO_UPSTREAM_REF, Legado3Adapter
from core.heuristics import suggest_full_spec
import core.runner as runner
from core.runner import ChainAssertions, PageSample
from core.source_spec import validate_source
from local_engine.ai.mock_provider import MockProviderState, create_mock_provider_app
from local_engine.config import EngineConfig
from local_engine.db.session import create_session_factory, create_sqlite_engine
from local_engine.main import create_app
from tests.helpers import FIXTURES_DIR, REPO_ROOT, WEB_DIST_DIR, find_free_port, run_uvicorn_server


def _noisy_dir() -> Path:
    return FIXTURES_DIR / "novel_site_noisy"


def _paginated_dir() -> Path:
    return FIXTURES_DIR / "novel_site_paginated"


def _same_page_dir() -> Path:
    return FIXTURES_DIR / "novel_site_same_page"


def test_roadmap2_heuristics_noise_filtering_and_nav_toc_preservation() -> None:
    ndir = _noisy_dir()
    base_url = "https://noisy.example.test"
    samples = {
        "search": PageSample(
            pageUrl=f"{base_url}/ebooks?query=time",
            stage="search",
            html=(ndir / "search_noisy.html").read_text(encoding="utf-8"),
        ),
        "detail": PageSample(
            pageUrl=f"{base_url}/book/3001.html",
            stage="detail",
            html=(ndir / "detail_toc_separate.html").read_text(encoding="utf-8"),
        ),
        "toc": PageSample(
            pageUrl=f"{base_url}/book/3001/text",
            stage="toc",
            html=(ndir / "toc_nav_toc.html").read_text(encoding="utf-8"),
        ),
        "content": PageSample(
            pageUrl=f"{base_url}/book/3001/text/chapter-1",
            stage="content",
            html=(ndir / "chapter1_nav_toc.html").read_text(encoding="utf-8"),
        ),
    }

    cand = suggest_full_spec(
        samples,
        base_url=base_url,
        name="Noisy Fixture",
        spec_id="11111111-2222-4333-8444-555555555555",
    )
    assert cand["schemaValid"] is True
    previews = cand["stagePreviews"]
    assert previews["search"]["ok"] is True
    assert previews["search"]["firstHit"]["title"] == "时间旅行者手记"
    assert previews["search"]["firstHit"]["bookUrl"] == f"{base_url}/book/3001.html"
    assert previews["search"]["firstHit"]["author"] == "林墨"

    # Legitimate nav#toc must be preserved while header nav / landmarks / aside are ignored
    assert "nav#toc" in cand["candidateSpec"]["toc"]["listSelector"]
    assert previews["toc"]["ok"] is True
    assert previews["toc"]["firstHit"]["title"] == "I"
    assert previews["toc"]["firstHit"]["chapterUrl"] == f"{base_url}/book/3001/text/chapter-1"

    # Heuristic candidate must directly pass the 4-stage chain test
    spec = validate_source(cand["candidateSpec"]).spec
    assert spec is not None
    chain = runner.test_chain_by_stage(
        spec,
        samples,
        keyword="time",
        assertions=ChainAssertions(
            expectedBookTitle="时间旅行者手记",
            expectedDetailUrl=f"{base_url}/book/3001.html",
            expectedTocUrl=f"{base_url}/book/3001/text",
            expectedFirstChapterTitle="I",
            expectedFirstChapterUrl=f"{base_url}/book/3001/text/chapter-1",
            expectedContentSnippet="量子时钟在近地轨道开始倒数",
        ),
    )
    assert chain.ok is True, chain.diagnostics
    assert chain.chainMode == "full_chain"
    assert chain.verifiedStages == ["search", "detail", "toc", "content"]
    assert chain.unverifiedStages == []


def test_roadmap2_heuristics_latest_chapters_and_insufficient_evidence_diagnostics() -> None:
    ndir = _noisy_dir()
    base_url = "https://latest.example.test"

    # 1. <= 6 latest chapters in <dl>: automatically skips latest section and starts at 第一章
    res_6 = suggest_full_spec(
        {
            "toc": PageSample(
                pageUrl=f"{base_url}/book/4001/",
                stage="toc",
                html=(ndir / "toc_latest_6.html").read_text(encoding="utf-8"),
            )
        },
        base_url=base_url,
        name="Latest 6",
        spec_id="22222222-2222-4333-8444-555555555555",
    )
    toc6 = res_6["stagePreviews"]["toc"]
    assert toc6["ok"] is True
    assert toc6["firstHit"]["title"] == "第一章 初遇"
    assert toc6["firstHit"]["chapterUrl"] == f"{base_url}/book/4001/101.html"
    assert toc6["matchCount"] == 3

    # 2. > 6 latest chapters in <dl>: flags latest-chapters contamination & requires manual adjustment
    res_10 = suggest_full_spec(
        {
            "toc": PageSample(
                pageUrl=f"{base_url}/book/4001/",
                stage="toc",
                html=(ndir / "toc_latest_10.html").read_text(encoding="utf-8"),
            )
        },
        base_url=base_url,
        name="Latest 10",
        spec_id="33333333-2222-4333-8444-555555555555",
    )
    toc10 = res_10["stagePreviews"]["toc"]
    assert toc10["needsManualReview"] is True
    assert any(d["code"] == "HEURISTIC_LATEST_CHAPTERS_CONTAMINATION" for d in toc10["diagnostics"])

    # 3. Insufficient search evidence: shows missingFields, locatable fieldPath, and manual review hint
    res_insuf = suggest_full_spec(
        {
            "search": PageSample(
                pageUrl=f"{base_url}/search?q=none",
                stage="search",
                html=(ndir / "search_insufficient.html").read_text(encoding="utf-8"),
            )
        },
        base_url=base_url,
        name="Insufficient Search",
        spec_id="44444444-2222-4333-8444-555555555555",
    )
    sp = res_insuf["stagePreviews"]["search"]
    assert sp["ok"] is False
    assert sp["needsManualReview"] is True
    assert sp["manualReviewReason"]
    assert len(sp["missingFields"]) > 0
    assert any(d["fieldPath"].startswith("search.") for d in sp["diagnostics"])


@pytest.mark.parametrize("shared_list_class", [True, False])
def test_heuristics_prefers_complete_directory_over_duplicate_preview(shared_list_class: bool) -> None:
    base = "https://books.example.test"
    toc_url = f"{base}/novel/"
    # A latest section uses absolute URLs while the directory uses relative links.
    latest = "".join(f'<li><a href="{toc_url}{i}.html">第{i}章</a></li>' for i in (8, 7, 6))
    directory = "".join(f'<li><a href="{i}.html">第{i}章</a></li>' for i in range(1, 9))
    directory_attr = 'class="chapters"' if shared_list_class else 'id="complete-directory"'
    toc = PageSample(
        pageUrl=toc_url,
        stage="toc",
        html=f'<div id="list"><h2>最新章节</h2><ul class="chapters">{latest}</ul>'
        f'<h2>正文</h2><ul {directory_attr}>{directory}</ul></div>',
    )
    # The bound sample must not make the duplicated latest-list selector win.
    chapter = PageSample(pageUrl=f"{toc_url}8.html", stage="content", html='<div id="content">正文</div>')
    candidate = suggest_full_spec(
        {"toc": toc}, base_url=base, name="Directory",
        spec_id="55555555-2222-4333-8444-555555555555", all_context_samples={"toc": toc, "content": chapter},
    )
    spec = validate_source(candidate["candidateSpec"]).spec
    assert spec is not None
    result = runner.test_stage(spec, "toc", toc)
    assert result.ok
    assert [item["chapterUrl"] for item in result.extracted] == [f"{toc_url}{i}.html" for i in range(1, 9)]
    assert candidate["stagePreviews"]["toc"]["needsManualReview"] is False


def test_roadmap2_book_url_3stage_core_modes_and_regressions() -> None:
    # 1. Same-page detail + TOC (detail.tocUrl omitted)
    sp_dir = _same_page_dir()
    same_page_spec = validate_source(
        json.loads((FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json").read_text(encoding="utf-8"))
    ).spec
    assert same_page_spec is not None
    book_url = "https://fixture.example.test/book/2001.html"
    sp_samples = {
        "detail": PageSample(pageUrl=book_url, stage="detail", html=(sp_dir / "book_and_toc.html").read_text(encoding="utf-8")),
        "toc": PageSample(pageUrl=book_url, stage="toc", html=(sp_dir / "book_and_toc.html").read_text(encoding="utf-8")),
        "content": PageSample(
            pageUrl="https://fixture.example.test/book/2001/ch-1.html",
            stage="content",
            html=(sp_dir / "chapter1.html").read_text(encoding="utf-8"),
        ),
    }
    res_same = runner.test_book_chain_by_stage(
        same_page_spec,
        sp_samples,
        book_url=book_url,
        assertions=ChainAssertions(expectedBookTitle="轨道回声", expectedContentSnippet="规律的短脉冲"),
    )
    assert res_same.ok is True, res_same.diagnostics
    assert res_same.chainMode == "book_url"
    assert res_same.entryBookUrl == book_url
    assert res_same.verifiedStages == ["detail", "toc", "content"]
    assert res_same.unverifiedStages == ["search"]
    assert res_same.stageStatuses["search"] == "UNVERIFIED"

    # 2. Separate detail + TOC + paginated content
    pg_dir = _paginated_dir()
    pg_spec = validate_source(
        json.loads((FIXTURES_DIR / "specs" / "valid_novel_paginated_v1.json").read_text(encoding="utf-8"))
    ).spec
    assert pg_spec is not None
    pg_book_url = "https://fixture.example.test/book/1001.html"
    pg_samples = {
        "detail": PageSample(pageUrl=pg_book_url, stage="detail", html=(pg_dir / "detail.html").read_text(encoding="utf-8")),
        "toc": PageSample(
            pageUrl="https://fixture.example.test/book/1001/toc.html",
            stage="toc",
            html=(pg_dir / "toc.html").read_text(encoding="utf-8"),
        ),
        "content": PageSample(
            pageUrl="https://fixture.example.test/book/1001/ch-1-p1.html",
            stage="content",
            html=(pg_dir / "book" / "1001" / "ch-1-p1.html").read_text(encoding="utf-8"),
        ),
    }
    pg_cont = [
        PageSample(
            pageUrl="https://fixture.example.test/book/1001/sub/ch-1-p2.html",
            stage="content",
            html=(pg_dir / "book" / "1001" / "sub" / "ch-1-p2.html").read_text(encoding="utf-8"),
        ),
    ]
    res_pg = runner.test_book_chain_by_stage(
        pg_spec,
        pg_samples,
        book_url=pg_book_url,
        content_continuation_samples=pg_cont,
    )
    assert res_pg.ok is True, res_pg.diagnostics
    assert res_pg.contentVerificationScope == "FULL_CHAPTER_VERIFIED"
    assert res_pg.stageStatuses["search"] == "UNVERIFIED"
    assert "ALPHA-CONTINUE-99" in res_pg.stages["content"].extracted["body"]

    # 3. Failure regressions: cross-origin bookUrl, link mismatch, TOC partition contamination
    cross = runner.test_book_chain_by_stage(same_page_spec, sp_samples, book_url="https://other.example.test/book/2001.html")
    assert cross.ok is False
    assert any(d.code == "CROSS_ORIGIN_BOOK_URL" and d.fieldPath == "bookUrl" for d in cross.diagnostics)

    mismatch = runner.test_book_chain_by_stage(same_page_spec, sp_samples, book_url="https://fixture.example.test/book/9999.html")
    assert mismatch.ok is False
    assert any(d.code == "BROKEN_CHAIN_LINK" and d.fieldPath == "bookUrl" for d in mismatch.diagnostics)

    # TOC partition regression: unfiltered latest chapters picks /book/4001/106.html instead of chapter 1 (/101.html)
    ndir = _noisy_dir()
    part_raw = json.loads((FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json").read_text(encoding="utf-8"))
    part_raw["baseUrl"] = "https://latest.example.test"
    part_raw["search"]["urlTemplate"] = "https://latest.example.test/search?q={keyword}"
    part_raw["detail"] = {"title": {"selector": ".book .info h2", "extract": "text", "scope": "document"}}
    part_raw["toc"]["listSelector"] = ".listmain dl dd > a"
    part_spec = validate_source(part_raw).spec
    assert part_spec is not None
    part_html = (ndir / "toc_latest_6.html").read_text(encoding="utf-8")
    part_broken = runner.test_book_chain_by_stage(
        part_spec,
        {
            "detail": PageSample(pageUrl="https://latest.example.test/book/4001/", stage="detail", html=part_html),
            "toc": PageSample(pageUrl="https://latest.example.test/book/4001/", stage="toc", html=part_html),
            "content": PageSample(
                pageUrl="https://latest.example.test/book/4001/101.html",
                stage="content",
                html="<div id='chapter-content'>第一章内容</div>",
            ),
        },
        book_url="https://latest.example.test/book/4001/",
    )
    assert part_broken.ok is False
    assert any(d.code == "BROKEN_CHAIN_LINK" and d.fieldPath == "toc.chapterUrl" for d in part_broken.diagnostics)


def test_roadmap2_legado_explore_spec_runner_and_adapters() -> None:
    ndir = _noisy_dir()
    base_url = "https://noisy.example.test"
    raw_spec = {
        "schemaVersion": 1,
        "id": "55555555-2222-4333-8444-555555555555",
        "kind": "novel",
        "name": "Explore Test Source",
        "baseUrl": base_url,
        "search": {
            "method": "GET",
            "charset": "utf-8",
            "urlTemplate": f"{base_url}/search?q={{keyword}}",
            "listSelector": ".ebooks-list > li",
            "title": {"selector": "p > a", "extract": "text", "scope": "item"},
            "bookUrl": {"selector": "p > a", "extract": "attr", "attr": "href", "scope": "item"},
        },
        "detail": {
            "title": {"selector": "h1[property='schema:name']", "extract": "text", "scope": "document"},
            "author": {"selector": "a[property='schema:author']", "extract": "text", "scope": "document"},
            "tocUrl": {"selector": "a[href$='/text']", "extract": "attr", "attr": "href", "scope": "document"},
        },
        "toc": {
            "listSelector": "nav#toc a[href^='/book/3001/text/chapter-']",
            "title": {"extract": "text", "scope": "self"},
            "chapterUrl": {"extract": "attr", "attr": "href", "scope": "self"},
        },
        "content": {
            "body": {"selector": "main section[id^='chapter-']", "extract": "text", "scope": "document"},
            "title": {"selector": "main section[id^='chapter-'] h2", "extract": "text", "scope": "document"},
        },
        "explore": {
            "method": "GET",
            "charset": "utf-8",
            "categories": [
                {"title": "科幻精选", "url": f"{base_url}/explore/scifi"},
                {"title": "全部作品", "url": f"{base_url}/ebooks"},
            ],
            "listSelector": "ol.ebooks-list > li",
            "title": {"selector": "p:not(.author) > a", "extract": "text", "scope": "item"},
            "bookUrl": {"selector": "p:not(.author) > a", "extract": "attr", "attr": "href", "scope": "item"},
            "author": {"selector": "p.author > a", "extract": "text", "scope": "item"},
        },
    }
    val = validate_source(raw_spec)
    assert val.valid and val.spec is not None

    # Cross-origin & reserved token checks
    bad_origin = json.loads(json.dumps(raw_spec))
    bad_origin["explore"]["categories"][0]["url"] = "https://evil.example.test/ebooks"
    assert validate_source(bad_origin).diagnostics[0].code == "CROSS_ORIGIN_EXPLORE_URL"

    bad_title = json.loads(json.dumps(raw_spec))
    bad_title["explore"]["categories"][0]["title"] = "科幻::违规"
    assert validate_source(bad_title).diagnostics[0].code == "INVALID_EXPLORE_CATEGORY_TITLE"

    # Explore list & independent chain verification
    explore_sample = PageSample(
        pageUrl=f"{base_url}/explore/scifi",
        stage="explore",
        html=(ndir / "explore_category.html").read_text(encoding="utf-8"),
    )
    list_res = runner.test_explore_list(val.spec, explore_sample)
    assert list_res.ok is True
    assert list_res.categoryTitle == "科幻精选"
    assert list_res.matchCount == 2
    assert list_res.extracted[0]["bookUrl"] == f"{base_url}/book/3001.html"

    chain_res = runner.test_explore_chain(
        val.spec,
        explore_sample,
        {
            "detail": PageSample(
                pageUrl=f"{base_url}/book/3001.html",
                stage="detail",
                html=(ndir / "detail_toc_separate.html").read_text(encoding="utf-8"),
            ),
            "toc": PageSample(
                pageUrl=f"{base_url}/book/3001/text",
                stage="toc",
                html=(ndir / "toc_nav_toc.html").read_text(encoding="utf-8"),
            ),
            "content": PageSample(
                pageUrl=f"{base_url}/book/3001/text/chapter-1",
                stage="content",
                html=(ndir / "chapter1_nav_toc.html").read_text(encoding="utf-8"),
            ),
        },
        assertions=ChainAssertions(expectedBookTitle="时间旅行者手记", expectedContentSnippet="量子时钟"),
    )
    assert chain_res.ok is True, chain_res.diagnostics
    assert chain_res.searchStatus == "UNVERIFIED"
    assert chain_res.unverifiedStages == ["search"]
    assert chain_res.bookChain is not None and chain_res.bookChain.stageStatuses["search"] == "UNVERIFIED"

    # Legado 3.26101819 export with explore
    legado = Legado3Adapter()
    assert legado.capabilities().explore is True
    assert legado.capabilities().upstreamRef == LEGADO_UPSTREAM_REF
    artifact = legado.export(val.spec, "3.26101819")
    exported = json.loads(artifact.content)[0]
    assert exported["enabledExplore"] is True
    assert exported["exploreUrl"] == f"科幻精选::{base_url}/explore/scifi\n全部作品::{base_url}/ebooks"
    assert exported["ruleExplore"]["bookList"] == "@css:ol.ebooks-list > li"
    assert exported["ruleExplore"]["name"] == "@css:p:not(.author) > a@text"
    assert exported["ruleExplore"]["bookUrl"] == "@css:p:not(.author) > a@href"
    assert exported["ruleExplore"]["author"] == "@css:p.author > a@text"

    # Code Novel Reader drops explore with explicit warning
    same_raw = json.loads((FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json").read_text(encoding="utf-8"))
    same_raw["explore"] = {
        "method": "GET",
        "charset": "utf-8",
        "categories": [{"title": "推荐", "url": "https://fixture.example.test/ebooks"}],
        "listSelector": "ol.ebooks-list > li",
        "title": {"selector": "a", "extract": "text", "scope": "item"},
        "bookUrl": {"selector": "a", "extract": "attr", "attr": "href", "scope": "item"},
    }
    same_spec = validate_source(same_raw).spec
    assert same_spec is not None
    cnr_check = CodeNovelReaderAdapter().check(same_spec, "0.7.4")
    assert cnr_check.ok is True
    assert any(d.code == "OPTIONAL_FIELD_DROPPED_BY_TARGET" and d.fieldPath == "explore" for d in cnr_check.diagnostics)


def test_roadmap2_legacy_db_migrates_to_0010(tmp_path: Path) -> None:
    legacy_copy = tmp_path / "legacy_0010.db"
    shutil.copy2(FIXTURES_DIR / "db" / "legacy_v0001_sample.db", legacy_copy)
    cfg = Config(str(REPO_ROOT / "apps" / "local-engine" / "alembic.ini"))
    cfg.set_main_option(
        "script_location",
        str(REPO_ROOT / "apps" / "local-engine" / "local_engine" / "db" / "migrations"),
    )
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{legacy_copy.as_posix()}")
    command.upgrade(cfg, "head")

    engine = create_sqlite_engine(legacy_copy)
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert "test_run_entries" in tables
    website_cols = {c["name"] for c in inspector.get_columns("websites")}
    assert "entry_book_url" in website_cols
    engine.dispose()


@pytest.mark.asyncio
async def test_roadmap2_api_book_url_3stage_explore_and_submission_guard(tmp_path: Path) -> None:
    ndir = _noisy_dir()
    base_url = "https://noisy.example.test"
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "rm2-api-data"))
    base = f"http://127.0.0.1:{port}"

    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=base) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            # Create project starting solely from bookUrl (no search sample ever captured)
            proj = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "书籍链接三段项目", "bookUrl": f"{base_url}/book/3001.html"},
            )
            assert proj.status_code == 201, proj.text
            p_data = proj.json()
            assert p_data["project"]["baseUrl"] == base_url
            pid = p_data["project"]["projectId"]
            wid = p_data["project"]["websiteId"]
            sid = p_data["project"]["sourceId"]
            rev = p_data["project"]["revision"]

            for st, url, fname in (
                ("detail", f"{base_url}/book/3001.html", "detail_toc_separate.html"),
                ("toc", f"{base_url}/book/3001/text", "toc_nav_toc.html"),
                ("content", f"{base_url}/book/3001/text/chapter-1", "chapter1_nav_toc.html"),
            ):
                cap = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={"stage": st, "mode": "manual", "pageUrl": url, "html": (ndir / fname).read_text(encoding="utf-8"), "expectedRevision": rev},
                )
                assert cap.status_code == 200
                rev = cap.json()["projectRevision"]

            # Heuristic candidate generation + stale revision check + explicit apply
            cand_resp = await client.post(f"/api/v1/websites/{wid}/analyze", headers=headers, json={"stage": "all"})
            assert cand_resp.status_code == 200
            cand = cand_resp.json()
            assert set(cand["stagePreviews"].keys()) == {"detail", "toc", "content"}
            assert "nav#toc" in cand["candidateSpec"]["toc"]["listSelector"]

            # Add explore config to draft, verify applyCandidate stale guard still enforces baseRevision
            applied = await client.post(
                f"/api/v1/rules/candidates/{cand['candidateId']}/apply",
                headers=headers,
                json={"expectedRevision": rev},
            )
            assert applied.status_code == 200
            rev = applied.json()["project"]["revision"]
            draft_spec = applied.json()["draftSpec"]
            draft_spec["explore"] = {
                "method": "GET",
                "charset": "utf-8",
                "categories": [{"title": "科幻精选", "url": f"{base_url}/explore/scifi"}],
                "listSelector": "ol.ebooks-list > li",
                "title": {"selector": "p:not(.author) > a", "extract": "text", "scope": "item"},
                "bookUrl": {"selector": "p:not(.author) > a", "extract": "attr", "attr": "href", "scope": "item"},
            }
            patched = await client.patch(
                f"/api/v1/projects/{pid}",
                headers=headers,
                json={"expectedRevision": rev, "draftSpec": draft_spec},
            )
            assert patched.status_code == 200
            rev = patched.json()["project"]["revision"]

            # 4-stage full_chain MUST still reject missing search sample
            four_missing = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": pid, "chainMode": "full_chain", "keyword": "时间"},
            )
            assert four_missing.status_code == 422
            assert four_missing.json()["error"]["code"] == "MISSING_STAGE_SAMPLES"

            # 3-stage book_url chain succeeds and marks search UNVERIFIED
            three_ok = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={
                    "projectId": pid,
                    "chainMode": "book_url",
                    "bookUrl": f"{base_url}/book/3001.html",
                    "assertions": {"expectedBookTitle": "时间旅行者手记", "expectedContentSnippet": "量子时钟"},
                },
            )
            assert three_ok.status_code == 200, three_ok.text
            t_data = three_ok.json()
            assert t_data["ok"] is True
            assert t_data["chainMode"] == "book_url"
            assert t_data["verifiedStages"] == ["detail", "toc", "content"]
            assert t_data["unverifiedStages"] == ["search"]
            assert t_data["stageStatuses"]["search"] == "UNVERIFIED"

            detail_after = (await client.get(f"/api/v1/projects/{pid}", headers=headers)).json()
            assert detail_after["project"]["verificationStatus"] == "PARTIAL_PASSED"

            # Save formal version v1 & replay 3-stage chain on v1
            v1 = await client.post(
                f"/api/v1/sources/{sid}/versions",
                headers=headers,
                json={"expectedRevision": rev, "origin": "manual", "changeSummary": "3-stage book url v1"},
            )
            assert v1.status_code == 201
            v1_id = v1.json()["versionId"]
            v1_run = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": pid, "ruleSetId": v1_id, "chainMode": "book_url"},
            )
            assert v1_run.status_code == 200 and v1_run.json()["ok"] is True
            assert v1_run.json()["targetKind"] == "version"
            assert v1_run.json()["unverifiedStages"] == ["search"]

            # Export Legado JSON from 3-stage formal version works with exploreUrl & ruleExplore
            exp = await client.post(
                f"/api/v1/sources/{sid}/export",
                headers=headers,
                json={"versionId": v1_id, "adapterId": "legado-3", "targetVersion": "3.26101819"},
            )
            assert exp.status_code == 200
            exp_obj = json.loads(exp.json()["content"])[0]
            assert exp_obj["enabledExplore"] is True
            assert "exploreUrl" in exp_obj and "ruleExplore" in exp_obj

            # Community submission eligibility MUST reject 3-stage-only formal version
            sub_prev = await client.post(
                f"/api/v1/sources/{sid}/submission-package/preview",
                headers=headers,
                json={
                    "versionId": v1_id,
                    "entryId": "book-url-only-test",
                    "revision": 1,
                    "contributor": "tester",
                    "license": "MIT",
                    "changeSummary": "should fail without search",
                    "targets": [{"adapterId": "legado-3", "targetVersion": "3.26101819"}],
                },
            )
            assert sub_prev.status_code == 200
            assert sub_prev.json()["eligible"] is False
            codes = {d["code"] for d in sub_prev.json()["diagnostics"]}
            assert "SUBMISSION_MISSING_STAGE_SAMPLE" in codes
            assert "SUBMISSION_MISSING_CHAIN_TEST" in codes

            # Independent Explore test endpoint does NOT alter search UNVERIFIED status
            exp_test = await client.post(
                "/api/v1/rules/explore/test",
                headers=headers,
                json={
                    "projectId": pid,
                    "ruleSetId": v1_id,
                    "exploreSample": {
                        "pageUrl": f"{base_url}/explore/scifi",
                        "html": (ndir / "explore_category.html").read_text(encoding="utf-8"),
                    },
                },
            )
            assert exp_test.status_code == 200, exp_test.text
            ex_data = exp_test.json()
            assert ex_data["ok"] is True
            assert ex_data["searchStatus"] == "UNVERIFIED"
            assert ex_data["unverifiedStages"] == ["search"]
            assert ex_data["bookChain"]["ok"] is True
            assert ex_data["bookChain"]["stageStatuses"]["search"] == "UNVERIFIED"

            detail_final = (await client.get(f"/api/v1/projects/{pid}", headers=headers)).json()
            assert detail_final["project"]["verificationStatus"] == "PARTIAL_PASSED"
            assert detail_final["latestTestRun"]["stageStatuses"]["search"] == "UNVERIFIED"


@pytest.mark.asyncio
async def test_roadmap2_browser_e2e_book_url_and_candidate_previews(tmp_path: Path) -> None:
    assert (WEB_DIST_DIR / "index.html").is_file(), "Run Vue build before Roadmap 2 browser E2E."
    ndir = _noisy_dir()
    base_url = "https://noisy.example.test"
    port = find_free_port()
    app = create_app(
        EngineConfig(
            host="127.0.0.1",
            port=port,
            data_dir=tmp_path / "rm2-e2e-data",
            web_dist_dir=WEB_DIST_DIR,
        )
    )

    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = await browser.new_page()
                page_errors: list[str] = []
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                await page.goto(f"http://127.0.0.1:{port}/#/workbench?view=all", wait_until="networkidle")
                await page.wait_for_selector('[data-testid="capabilities-box"]')

                # Create project from bookUrl
                await page.fill('[data-testid="new-project-name-input"]', "E2E书籍链接三段")
                await page.fill('[data-testid="new-project-bookurl-input"]', f"{base_url}/book/3001.html")
                await page.click('[data-testid="create-project-btn"]')
                await page.wait_for_selector('[data-testid="active-project-workspace"]')

                # Capture detail, toc, content (skip search)
                for st, url, fname in (
                    ("detail", f"{base_url}/book/3001.html", "detail_toc_separate.html"),
                    ("toc", f"{base_url}/book/3001/text", "toc_nav_toc.html"),
                    ("content", f"{base_url}/book/3001/text/chapter-1", "chapter1_nav_toc.html"),
                ):
                    await page.click(f'[data-testid="sample-tab-{st}"]')
                    await page.fill(f'[data-testid="sample-url-input-{st}"]', url)
                    await page.fill('[data-testid="sample-html-textarea"]', (ndir / fname).read_text(encoding="utf-8"))
                    await page.click('[data-testid="capture-sample-btn"]')
                    await page.wait_for_function(
                        f"() => document.querySelector('[data-testid=\"bound-snapshot-card-{st}\"]')?.textContent?.includes('SHA-256')"
                    )

                # Run heuristic analysis and inspect candidate stage previews
                await page.click('[data-testid="run-heuristic-btn"]')
                await page.wait_for_selector('[data-testid="candidate-stage-previews"]')
                toc_hit = await page.text_content('[data-testid="candidate-preview-first-hit-toc"]')
                assert toc_hit and "chapter-1" in toc_hit

                await page.locator('[data-testid^="apply-candidate-btn-"]').first.click()
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"candidate-panel-notice\"]')?.textContent?.includes('已应用')"
                )

                # Run 3-stage book_url chain test and verify search stays UNVERIFIED
                await page.select_option('[data-testid="chain-mode-select"]', "book_url")
                await page.click('[data-testid="run-chain-test-btn"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"latest-test-run-ok\"]')?.textContent?.includes('三段通过（搜索未验证）')"
                )
                search_card_txt = await page.text_content('[data-testid="chain-stage-status-search"]')
                assert search_card_txt and "未验证" in search_card_txt
                status_txt = await page.text_content('[data-testid="project-verification-status"]')
                assert status_txt and "三段通过" in status_txt
                assert not page_errors
            finally:
                await browser.close()


@pytest.mark.asyncio
async def test_roadmap2_fix1_preserve_pagination_and_explore_across_full_and_single_stage_candidates(
    tmp_path: Path,
) -> None:
    pg_dir = _paginated_dir()
    base_url = "https://fixture.example.test"
    pag_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_paginated_v1.json").read_text(encoding="utf-8"))
    pag_spec["explore"] = {
        "method": "GET",
        "charset": "utf-8",
        "categories": [{"title": "科幻精选", "url": f"{base_url}/explore/scifi"}],
        "listSelector": "#search-results .book-card",
        "title": {"selector": ".book-title a", "extract": "text", "scope": "item"},
        "bookUrl": {"selector": "a.book-link", "extract": "attr", "attr": "href", "scope": "item"},
    }

    search_html = (pg_dir / "search.html").read_text(encoding="utf-8")
    detail_html = (pg_dir / "detail.html").read_text(encoding="utf-8")
    toc_html = (pg_dir / "toc.html").read_text(encoding="utf-8")
    ch1_p1_html = (pg_dir / "book" / "1001" / "ch-1-p1.html").read_text(encoding="utf-8")
    ch1_p2_html = (pg_dir / "book" / "1001" / "sub" / "ch-1-p2.html").read_text(encoding="utf-8")

    # Direct core unit verification (single-stage content & full analysis)
    broken_base = json.loads(json.dumps(pag_spec))
    broken_base["content"]["body"]["selector"] = "#wrong-body"
    single_res = suggest_full_spec(
        {
            "content": PageSample(
                pageUrl=f"{base_url}/book/1001/ch-1-p1.html",
                stage="content",
                html=ch1_p1_html,
            )
        },
        base_url=base_url,
        name="分章续页",
        spec_id=pag_spec["id"],
        base_spec=broken_base,
        all_context_samples={
            "toc": PageSample(pageUrl=f"{base_url}/book/1001/toc.html", stage="toc", html=toc_html),
            "content": PageSample(pageUrl=f"{base_url}/book/1001/ch-1-p1.html", stage="content", html=ch1_p1_html),
        },
        content_continuation_samples=[
            PageSample(pageUrl=f"{base_url}/book/1001/sub/ch-1-p2.html", stage="content", html=ch1_p2_html)
        ],
    )
    assert single_res["candidateSpec"]["content"]["pagination"] == pag_spec["content"]["pagination"]
    assert single_res["candidateSpec"]["explore"] == pag_spec["explore"]
    assert not any(
        d["changeType"] == "removed"
        and (d["fieldPath"].startswith("content.pagination") or d["fieldPath"].startswith("explore"))
        for d in single_res["diff"]
    )
    assert single_res["stagePreviews"]["content"]["ok"] is True

    # End-to-end API flow for BOTH ("all" and "content") heuristic paths:
    # paginated draft -> analyze -> apply -> chain test -> Legado export
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "fix1-data"))
    base = f"http://127.0.0.1:{port}"
    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=base, timeout=20.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            for mode in ("content", "all"):
                proj = (
                    await client.post(
                        "/api/v1/projects",
                        headers=headers,
                        json={"name": f"保留分页-{mode}", "baseUrl": base_url},
                    )
                ).json()["project"]
                pid, wid, sid, rev = proj["projectId"], proj["websiteId"], proj["sourceId"], proj["revision"]

                # Bind 4 primary stages + page 2 continuation snapshot
                for st, url, html in (
                    ("search", f"{base_url}/search?q=%E6%98%9F%E6%B5%B7", search_html),
                    ("detail", f"{base_url}/book/1001.html", detail_html),
                    ("toc", f"{base_url}/book/1001/toc.html", toc_html),
                    ("content", f"{base_url}/book/1001/ch-1-p1.html", ch1_p1_html),
                ):
                    cap = await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={"stage": st, "mode": "manual", "pageUrl": url, "html": html, "expectedRevision": rev},
                    )
                    assert cap.status_code == 200
                    rev = cap.json()["projectRevision"]
                cap2 = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={
                        "stage": "content",
                        "mode": "manual",
                        "contentPageRole": "continuation",
                        "pageUrl": f"{base_url}/book/1001/sub/ch-1-p2.html",
                        "html": ch1_p2_html,
                        "expectedRevision": rev,
                    },
                )
                assert cap2.status_code == 200
                rev = cap2.json()["projectRevision"]

                draft_with_pag = json.loads(json.dumps(pag_spec))
                draft_with_pag["id"] = sid
                draft_with_pag["name"] = proj["name"]
                draft_with_pag["content"]["body"]["selector"] = "#broken-body"
                if mode == "all":
                    draft_with_pag["detail"]["title"]["selector"] = "#broken-title"
                upd = await client.patch(
                    f"/api/v1/projects/{pid}",
                    headers=headers,
                    json={"expectedRevision": rev, "draftSpec": draft_with_pag},
                )
                assert upd.status_code == 200
                rev = upd.json()["project"]["revision"]

                cand_resp = await client.post(
                    f"/api/v1/websites/{wid}/analyze",
                    headers=headers,
                    json={"stage": mode},
                )
                assert cand_resp.status_code == 200, cand_resp.text
                cand = cand_resp.json()
                assert cand["candidateSpec"]["content"]["pagination"] == pag_spec["content"]["pagination"]
                assert cand["candidateSpec"]["explore"] == pag_spec["explore"]
                assert not any(
                    d["changeType"] == "removed"
                    and (d["fieldPath"].startswith("content.pagination") or d["fieldPath"].startswith("explore"))
                    for d in cand["diff"]
                )
                assert cand["stagePreviews"]["content"]["ok"] is True

                applied = await client.post(
                    f"/api/v1/rules/candidates/{cand['candidateId']}/apply",
                    headers=headers,
                    json={"expectedRevision": rev},
                )
                assert applied.status_code == 200
                applied_detail = applied.json()
                rev = applied_detail["project"]["revision"]
                # Saved draftSpec matches preview candidateSpec identically
                assert applied_detail["draftSpec"] == cand["candidateSpec"]

                run_resp = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={
                        "projectId": pid,
                        "keyword": "星海",
                        "assertions": {"expectedContinuationSnippet": "ALPHA-CONTINUE-99"},
                    },
                )
                assert run_resp.status_code == 200, run_resp.text
                run_data = run_resp.json()
                assert run_data["ok"] is True, run_data["diagnostics"]
                assert run_data["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
                assert "ALPHA-CONTINUE-99" in run_data["stages"]["content"]["extracted"]["body"]

                ver = await client.post(
                    f"/api/v1/sources/{sid}/versions",
                    headers=headers,
                    json={"expectedRevision": rev, "origin": "heuristic", "changeSummary": f"fix1-{mode}"},
                )
                assert ver.status_code == 201
                exp = await client.post(
                    f"/api/v1/sources/{sid}/export",
                    headers=headers,
                    json={"versionId": ver.json()["versionId"], "adapterId": "legado-3", "targetVersion": "3.26101819"},
                )
                assert exp.status_code == 200, exp.text
                exp_json = json.loads(exp.json()["content"])[0]
                assert "nextContentUrl" in exp_json["ruleContent"]
                assert exp_json["enabledExplore"] is True


def test_roadmap2_fix2_standard_ebooks_epilogue_and_excluded_chapter_review() -> None:
    ndir = _noisy_dir()
    base_url = "https://standardebooks.example.test"
    detail_html = (ndir / "detail_toc_separate.html").read_text(encoding="utf-8")
    toc_epilogue_html = (ndir / "toc_nav_toc_epilogue.html").read_text(encoding="utf-8")
    ch1_html = (ndir / "chapter1_nav_toc.html").read_text(encoding="utf-8")
    epilogue_html = (ndir / "epilogue_nav_toc.html").read_text(encoding="utf-8")

    # 1. All 12 numbered chapters + Epilogue matched cleanly, and candidate content extracts both Ch1 and Epilogue
    samples = {
        "detail": PageSample(pageUrl=f"{base_url}/book/3001.html", stage="detail", html=detail_html),
        "toc": PageSample(pageUrl=f"{base_url}/book/3001/text", stage="toc", html=toc_epilogue_html),
        "content": PageSample(pageUrl=f"{base_url}/book/3001/text/chapter-1", stage="content", html=ch1_html),
    }
    res = suggest_full_spec(
        samples,
        base_url=base_url,
        name="Time Machine Epilogue Fixture",
        spec_id="55555555-2222-4333-8444-555555555555",
    )
    assert res["schemaValid"] is True
    val = validate_source(res["candidateSpec"])
    assert val.spec is not None

    toc_res = runner.test_stage(val.spec, "toc", samples["toc"])
    assert toc_res.ok is True
    assert toc_res.matchCount == 13
    titles = [row["title"] for row in toc_res.extracted]
    assert titles == ["I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII", "Epilogue"]
    assert res["stagePreviews"]["toc"]["needsManualReview"] is False

    ch1_res = runner.test_stage(val.spec, "content", samples["content"])
    epi_res = runner.test_stage(
        val.spec,
        "content",
        PageSample(pageUrl=f"{base_url}/book/3001/text/epilogue", stage="content", html=epilogue_html),
    )
    assert ch1_res.ok is True and "量子时钟" in ch1_res.extracted["body"]
    assert epi_res.ok is True and epi_res.extracted.get("title") == "Epilogue"
    assert "two strange white flowers" in epi_res.extracted["body"]

    # Export compatibility check for combined nav#toc + Epilogue selector
    assert Legado3Adapter().check(val.spec, "3.26101819").ok is True
    cnr_raw = json.loads(json.dumps(res["candidateSpec"]))
    cnr_raw["detail"].pop("tocUrl", None)
    cnr_spec = validate_source(cnr_raw).spec
    assert cnr_spec is not None
    assert CodeNovelReaderAdapter().check(cnr_spec, "0.7.4").ok is True

    # 2. Ambiguous excluded chapter inside trusted nav#toc triggers locatable manual review warning
    amb_res = suggest_full_spec(
        {
            "toc": PageSample(
                pageUrl=f"{base_url}/book/3001/text",
                stage="toc",
                html=(ndir / "toc_nav_toc_ambiguous.html").read_text(encoding="utf-8"),
            )
        },
        base_url=base_url,
        name="Ambiguous TOC",
        spec_id="66666666-2222-4333-8444-555555555555",
    )
    toc_prev = amb_res["stagePreviews"]["toc"]
    assert toc_prev["needsManualReview"] is True
    assert "Secret Extra" in (toc_prev["manualReviewReason"] or "")
    assert any(
        d["code"] == "HEURISTIC_TOC_EXCLUDED_CHAPTERS" and d["fieldPath"] == "toc.listSelector"
        for d in toc_prev["diagnostics"]
    )


@pytest.mark.asyncio
async def test_roadmap2_fix3_book_url_3stage_ai_review_and_repair_lifecycle(tmp_path: Path) -> None:
    ndir = _noisy_dir()
    base_url = "https://noisy.example.test"
    rev_state = MockProviderState(
        expected_api_key="sk-rm2-rev",
        models=["mock-review-v1"],
        review_payload={
            "summary": "detail.title 选择器失效",
            "suspectedFields": ["detail.title"],
            "findings": [
                {
                    "severity": "error",
                    "stage": "detail",
                    "fieldPath": "detail.title.selector",
                    "issue": "未匹配到书籍主标题",
                    "suggestedAction": "改为 main article.ebook h1",
                }
            ],
            "rationale": "DOM 中 h1 位于 main article.ebook 下",
            "uncertainties": [],
        },
    )
    rep_state = MockProviderState(
        expected_api_key="sk-rm2-rep",
        models=["mock-repair-v1"],
        repair_payload={
            "patches": [
                {"op": "replace", "fieldPath": "detail.title.selector", "value": "main article.ebook h1"}
            ],
            "rationale": "修复 detail.title.selector 为页面真实书名节点",
            "uncertainties": [],
        },
    )
    rev_port = find_free_port()
    rep_port = find_free_port()
    eng_port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=eng_port, data_dir=tmp_path / "fix3-data"))
    base = f"http://127.0.0.1:{eng_port}"

    with (
        run_uvicorn_server(create_mock_provider_app(rev_state), host="127.0.0.1", port=rev_port),
        run_uvicorn_server(create_mock_provider_app(rep_state), host="127.0.0.1", port=rep_port),
        run_uvicorn_server(app, host="127.0.0.1", port=eng_port),
    ):
        async with httpx.AsyncClient(base_url=base, timeout=20.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            for pid_name, port_num, model_name, sec, task_name in (
                ("rev-p", rev_port, "mock-review-v1", "sk-rm2-rev", "rule_review"),
                ("rep-p", rep_port, "mock-repair-v1", "sk-rm2-rep", "rule_repair"),
            ):
                assert (
                    await client.post(
                        "/api/v1/ai/providers",
                        headers=headers,
                        json={
                            "providerId": pid_name,
                            "name": pid_name,
                            "endpoint": f"http://127.0.0.1:{port_num}",
                            "defaultModel": model_name,
                            "apiKey": sec,
                        },
                    )
                ).status_code == 200
                assert (
                    await client.put(
                        f"/api/v1/ai/bindings/{task_name}",
                        headers=headers,
                        json={"providerId": pid_name, "model": model_name},
                    )
                ).status_code == 200

            # Case A: Draft without search sample -> failed book_url chain test -> review & repair -> apply v1
            proj = (
                await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "三段AI修复", "bookUrl": f"{base_url}/book/3001.html"},
                )
            ).json()["project"]
            pid, wid, sid, rev = proj["projectId"], proj["websiteId"], proj["sourceId"], proj["revision"]

            for st, url, fname in (
                ("detail", f"{base_url}/book/3001.html", "detail_toc_separate.html"),
                ("toc", f"{base_url}/book/3001/text", "toc_nav_toc.html"),
                ("content", f"{base_url}/book/3001/text/chapter-1", "chapter1_nav_toc.html"),
            ):
                cap = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={
                        "stage": st,
                        "mode": "manual",
                        "pageUrl": url,
                        "html": (ndir / fname).read_text(encoding="utf-8"),
                        "expectedRevision": rev,
                    },
                )
                assert cap.status_code == 200
                rev = cap.json()["projectRevision"]

            cand = (await client.post(f"/api/v1/websites/{wid}/analyze", headers=headers, json={"stage": "all"})).json()
            broken_spec = json.loads(json.dumps(cand["candidateSpec"]))
            broken_spec["detail"]["title"]["selector"] = "#nonexistent-title"
            rev = (
                await client.patch(
                    f"/api/v1/projects/{pid}",
                    headers=headers,
                    json={"expectedRevision": rev, "draftSpec": broken_spec},
                )
            ).json()["project"]["revision"]

            fail_run = (
                await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid, "chainMode": "book_url", "bookUrl": f"{base_url}/book/3001.html"},
                )
            ).json()
            assert fail_run["ok"] is False

            rev_prev = (
                await client.post(
                    "/api/v1/repairs/preview-payload",
                    headers=headers,
                    json={
                        "projectId": pid,
                        "task": "rule_review",
                        "triggerKind": "chain_test",
                        "testRunId": fail_run["runId"],
                    },
                )
            ).json()
            assert rev_prev["chainMode"] == "book_url"
            assert rev_prev["entryBookUrl"] == f"{base_url}/book/3001.html"
            assert rev_prev["affectedStages"] == ["detail"]

            rev_exec = await client.post(
                "/api/v1/repairs",
                headers=headers,
                json={
                    "projectId": pid,
                    "task": "rule_review",
                    "triggerKind": "chain_test",
                    "testRunId": fail_run["runId"],
                    "userConfirmedSend": True,
                    "previewToken": rev_prev["previewToken"],
                },
            )
            assert rev_exec.status_code == 200, rev_exec.text
            rev_id = rev_exec.json()["repairId"]

            rep_prev = (
                await client.post(
                    "/api/v1/repairs/preview-payload",
                    headers=headers,
                    json={
                        "projectId": pid,
                        "task": "rule_repair",
                        "triggerKind": "chain_test",
                        "testRunId": fail_run["runId"],
                        "reviewRunId": rev_id,
                    },
                )
            ).json()
            assert rep_prev["chainMode"] == "book_url"
            rep_exec = await client.post(
                "/api/v1/repairs",
                headers=headers,
                json={
                    "projectId": pid,
                    "task": "rule_repair",
                    "triggerKind": "chain_test",
                    "testRunId": fail_run["runId"],
                    "reviewRunId": rev_id,
                    "userConfirmedSend": True,
                    "previewToken": rep_prev["previewToken"],
                },
            )
            assert rep_exec.status_code == 200, rep_exec.text
            rep_data = rep_exec.json()
            assert rep_data["chainMode"] == "book_url"
            assert rep_data["retestOk"] is True
            reg = rep_data["retestReport"]["chainRegression"]
            assert reg["chainMode"] == "book_url"
            assert reg["ok"] is True
            assert reg["verifiedStages"] == ["detail", "toc", "content"]
            assert reg["unverifiedStages"] == ["search"]
            assert reg["stageStatuses"]["search"] == "UNVERIFIED"

            applied_v1 = await client.post(
                f"/api/v1/repairs/{rep_data['repairId']}/apply",
                headers=headers,
                json={"expectedRevision": rev},
            )
            assert applied_v1.status_code == 200, applied_v1.text
            v1_id = applied_v1.json()["appliedVersion"]["versionId"]
            rev = applied_v1.json()["project"]["project"]["revision"]

            # Case B: Formal 3-stage broken version + chain_test & stage_debug repair preview + stale check
            # Create broken v2 (no search sample bound)
            rev = (
                await client.patch(
                    f"/api/v1/projects/{pid}",
                    headers=headers,
                    json={"expectedRevision": rev, "draftSpec": broken_spec},
                )
            ).json()["project"]["revision"]
            v2_id = (
                await client.post(
                    f"/api/v1/sources/{sid}/versions",
                    headers=headers,
                    json={"expectedRevision": rev, "origin": "manual", "changeSummary": "broken 3stage v2"},
                )
            ).json()["versionId"]
            rev = (await client.get(f"/api/v1/projects/{pid}", headers=headers)).json()["project"]["revision"]

            v2_fail_run = (
                await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid, "ruleSetId": v2_id, "chainMode": "book_url"},
                )
            ).json()
            assert v2_fail_run["ok"] is False

            v2_chain_prev = await client.post(
                "/api/v1/repairs/preview-payload",
                headers=headers,
                json={
                    "projectId": pid,
                    "task": "rule_repair",
                    "triggerKind": "chain_test",
                    "testRunId": v2_fail_run["runId"],
                },
            )
            assert v2_chain_prev.status_code == 200
            assert v2_chain_prev.json()["chainMode"] == "book_url"
            assert v2_chain_prev.json()["baseVersionId"] == v2_id

            v2_debug_prev = await client.post(
                "/api/v1/repairs/preview-payload",
                headers=headers,
                json={
                    "projectId": pid,
                    "task": "rule_repair",
                    "triggerKind": "stage_debug",
                    "stage": "detail",
                    "baseVersionId": v2_id,
                },
            )
            assert v2_debug_prev.status_code == 200
            assert v2_debug_prev.json()["chainMode"] == "book_url"

            # Case C: Draft WITH a search sample still supports 3-stage book_url repair, preserves search snapshot, and detects real TOC snapshot change
            cap_search = await client.post(
                f"/api/v1/websites/{wid}/capture",
                headers=headers,
                json={
                    "stage": "search",
                    "mode": "manual",
                    "pageUrl": f"{base_url}/ebooks?query=time",
                    "html": (ndir / "search_noisy.html").read_text(encoding="utf-8"),
                    "expectedRevision": rev,
                },
            )
            assert cap_search.status_code == 200
            rev = cap_search.json()["projectRevision"]
            search_snap_id = cap_search.json()["snapshot"]["snapshotId"]

            draft_fail_with_search = (
                await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid, "chainMode": "book_url"},
                )
            ).json()
            assert draft_fail_with_search["ok"] is False

            rep_with_search_prev = (
                await client.post(
                    "/api/v1/repairs/preview-payload",
                    headers=headers,
                    json={
                        "projectId": pid,
                        "task": "rule_repair",
                        "triggerKind": "chain_test",
                        "testRunId": draft_fail_with_search["runId"],
                    },
                )
            ).json()
            rep_with_search = (
                await client.post(
                    "/api/v1/repairs",
                    headers=headers,
                    json={
                        "projectId": pid,
                        "task": "rule_repair",
                        "triggerKind": "chain_test",
                        "testRunId": draft_fail_with_search["runId"],
                        "userConfirmedSend": True,
                        "previewToken": rep_with_search_prev["previewToken"],
                    },
                )
            ).json()
            assert rep_with_search["retestOk"] is True
            assert rep_with_search["retestReport"]["chainRegression"]["unverifiedStages"] == ["search"]

            applied_with_search = await client.post(
                f"/api/v1/repairs/{rep_with_search['repairId']}/apply",
                headers=headers,
                json={"expectedRevision": rev},
            )
            assert applied_with_search.status_code == 200, applied_with_search.text
            assert applied_with_search.json()["project"]["stageSnapshots"]["search"]["snapshotId"] == search_snap_id
            rev = applied_with_search.json()["project"]["project"]["revision"]

            # Changing bound TOC snapshot must reject stale draft test run on preview-payload
            rev = (
                await client.patch(
                    f"/api/v1/projects/{pid}",
                    headers=headers,
                    json={"expectedRevision": rev, "draftSpec": broken_spec},
                )
            ).json()["project"]["revision"]
            stale_fail_run = (
                await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid, "chainMode": "book_url"},
                )
            ).json()
            cap_toc_new = await client.post(
                f"/api/v1/websites/{wid}/capture",
                headers=headers,
                json={
                    "stage": "toc",
                    "mode": "manual",
                    "pageUrl": f"{base_url}/book/3001/text",
                    "html": (ndir / "toc_nav_toc_epilogue.html").read_text(encoding="utf-8"),
                    "expectedRevision": rev,
                },
            )
            assert cap_toc_new.status_code == 200
            stale_prev = await client.post(
                "/api/v1/repairs/preview-payload",
                headers=headers,
                json={
                    "projectId": pid,
                    "task": "rule_repair",
                    "triggerKind": "chain_test",
                    "testRunId": stale_fail_run["runId"],
                },
            )
            assert stale_prev.status_code == 409
            assert stale_prev.json()["error"]["code"] == "TEST_RUN_STALE"


@pytest.mark.asyncio
async def test_roadmap2_fix4_book_url_entry_persistence_reload_switch_restart_and_legacy(tmp_path: Path) -> None:
    assert (WEB_DIST_DIR / "index.html").is_file()
    data_dir = tmp_path / "fix4-data"
    book_entry_url = "https://noisy.example.test/book/3001.html"
    other_base_url = "https://other.example.test"

    # 1. Start engine #1, create Project A (from bookUrl, 0 samples) & Project B (baseUrl only)
    port1 = find_free_port()
    app1 = create_app(EngineConfig(host="127.0.0.1", port=port1, data_dir=data_dir, web_dist_dir=WEB_DIST_DIR))
    base1 = f"http://127.0.0.1:{port1}"

    with run_uvicorn_server(app1, host="127.0.0.1", port=port1):
        async with httpx.AsyncClient(base_url=base1, timeout=20.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base1})
            headers = {"Origin": base1, "Authorization": f"Bearer {sess.json()['token']}"}

            proj_a = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "入口持久化A", "bookUrl": book_entry_url},
            )
            assert proj_a.status_code == 201
            a_data = proj_a.json()["project"]
            assert a_data["baseUrl"] == "https://noisy.example.test"
            assert a_data["entryBookUrl"] == book_entry_url
            pid_a = a_data["projectId"]

            proj_b = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "常规站B", "baseUrl": other_base_url},
            )
            assert proj_b.status_code == 201
            assert proj_b.json()["project"]["entryBookUrl"] is None
            pid_b = proj_b.json()["project"]["projectId"]

        # Browser UI verification with 0 samples captured: refresh, switch project, refresh
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = await browser.new_page()
                await page.goto(f"{base1}/#/workbench?view=all&projectId={pid_a}", wait_until="networkidle")
                await page.wait_for_selector('[data-testid="project-entry-book-url"]')
                assert (await page.text_content('[data-testid="project-entry-book-url"]')) == book_entry_url
                assert (await page.text_content('[data-testid="project-base-url"]')) == "https://noisy.example.test"
                await page.click('[data-testid="sample-tab-detail"]')
                assert (await page.input_value('[data-testid="sample-url-input-detail"]')) == book_entry_url

                # Reload page with 0 samples captured -> restored
                await page.reload(wait_until="networkidle")
                await page.wait_for_selector('[data-testid="project-entry-book-url"]')
                assert (await page.text_content('[data-testid="project-entry-book-url"]')) == book_entry_url

                # Switch to B -> no entryBookUrl; switch back to A -> restored
                await page.click(f'[data-testid="select-project-btn-{pid_b}"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"project-base-url\"]')?.textContent === 'https://other.example.test'"
                )
                assert await page.locator('[data-testid="project-entry-book-url"]').count() == 0

                await page.click(f'[data-testid="select-project-btn-{pid_a}"]')
                await page.wait_for_selector('[data-testid="project-entry-book-url"]')
                assert (await page.text_content('[data-testid="project-entry-book-url"]')) == book_entry_url
            finally:
                await browser.close()

    # 2. Restart engine #2 on the same data_dir -> verify persisted entryBookUrl survives restart
    port2 = find_free_port()
    app2 = create_app(EngineConfig(host="127.0.0.1", port=port2, data_dir=data_dir))
    base2 = f"http://127.0.0.1:{port2}"
    with run_uvicorn_server(app2, host="127.0.0.1", port=port2):
        async with httpx.AsyncClient(base_url=base2, timeout=20.0) as client:
            sess2 = await client.post("/api/v1/system/local-session", headers={"Origin": base2})
            headers2 = {"Origin": base2, "Authorization": f"Bearer {sess2.json()['token']}"}
            detail_a = (await client.get(f"/api/v1/projects/{pid_a}", headers=headers2)).json()
            assert detail_a["project"]["entryBookUrl"] == book_entry_url
            assert detail_a["project"]["baseUrl"] == "https://noisy.example.test"
            all_list = (await client.get("/api/v1/projects", headers=headers2)).json()
            assert next(p for p in all_list if p["projectId"] == pid_a)["entryBookUrl"] == book_entry_url
            assert next(p for p in all_list if p["projectId"] == pid_b)["entryBookUrl"] is None

    # 3. Verify legacy v0001 DB migrated via create_app returns entryBookUrl=None cleanly
    legacy_dir = tmp_path / "legacy-runtime"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(FIXTURES_DIR / "db" / "legacy_v0001_sample.db", legacy_dir / "studio.db")
    port3 = find_free_port()
    app3 = create_app(EngineConfig(host="127.0.0.1", port=port3, data_dir=legacy_dir))
    base3 = f"http://127.0.0.1:{port3}"
    with run_uvicorn_server(app3, host="127.0.0.1", port=port3):
        async with httpx.AsyncClient(base_url=base3, timeout=20.0) as client:
            sess3 = await client.post("/api/v1/system/local-session", headers={"Origin": base3})
            headers3 = {"Origin": base3, "Authorization": f"Bearer {sess3.json()['token']}"}
            migrated_projs = (await client.get("/api/v1/projects", headers=headers3)).json()
            assert all(p["entryBookUrl"] is None for p in migrated_projs)


@pytest.mark.asyncio
async def test_roadmap2_fix5_explore_formal_version_locked_vs_draft_inline(tmp_path: Path) -> None:
    pg_dir = _paginated_dir()
    ndir = _noisy_dir()
    base_url = "https://fixture.example.test"
    explore_html = (
        (ndir / "explore_category.html")
        .read_text(encoding="utf-8")
        .replace("/book/3001.html", "/book/1001.html")
    )

    pag_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_paginated_v1.json").read_text(encoding="utf-8"))
    pag_spec["explore"] = {
        "method": "GET",
        "charset": "utf-8",
        "categories": [{"title": "科幻精选", "url": f"{base_url}/explore/scifi"}],
        "listSelector": "ol.ebooks-list > li",
        "title": {"selector": "p:not(.author) > a", "extract": "text", "scope": "item"},
        "bookUrl": {"selector": "p:not(.author) > a", "extract": "attr", "attr": "href", "scope": "item"},
    }
    non_pag_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_paginated_v1.json").read_text(encoding="utf-8"))
    non_pag_spec["content"].pop("pagination", None)
    non_pag_spec["explore"] = pag_spec["explore"]

    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "fix5-data"))
    base = f"http://127.0.0.1:{port}"

    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=base, timeout=20.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            p1 = (
                await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "发现正式版锁定", "baseUrl": base_url, "initialSpec": pag_spec},
                )
            ).json()["project"]
            pid1, wid1, sid1, rev1 = p1["projectId"], p1["websiteId"], p1["sourceId"], p1["revision"]

            p2 = (
                await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "另一项目", "baseUrl": base_url},
                )
            ).json()["project"]
            pid2 = p2["projectId"]

            for st, url, html in (
                ("detail", f"{base_url}/book/1001.html", (pg_dir / "detail.html").read_text(encoding="utf-8")),
                ("toc", f"{base_url}/book/1001/toc.html", (pg_dir / "toc.html").read_text(encoding="utf-8")),
                ("content", f"{base_url}/book/1001/ch-1-p1.html", (pg_dir / "book" / "1001" / "ch-1-p1.html").read_text(encoding="utf-8")),
            ):
                cap = await client.post(
                    f"/api/v1/websites/{wid1}/capture",
                    headers=headers,
                    json={"stage": st, "mode": "manual", "pageUrl": url, "html": html, "expectedRevision": rev1},
                )
                assert cap.status_code == 200
                rev1 = cap.json()["projectRevision"]

            cap_p2 = await client.post(
                f"/api/v1/websites/{wid1}/capture",
                headers=headers,
                json={
                    "stage": "content",
                    "mode": "manual",
                    "contentPageRole": "continuation",
                    "pageUrl": f"{base_url}/book/1001/sub/ch-1-p2.html",
                    "html": (pg_dir / "book" / "1001" / "sub" / "ch-1-p2.html").read_text(encoding="utf-8"),
                    "expectedRevision": rev1,
                },
            )
            assert cap_p2.status_code == 200
            rev1 = cap_p2.json()["projectRevision"]

            v1 = (
                await client.post(
                    f"/api/v1/sources/{sid1}/versions",
                    headers=headers,
                    json={"expectedRevision": rev1, "origin": "manual", "changeSummary": "locked paginated v1"},
                )
            ).json()
            v1_id = v1["versionId"]

            explore_sample_payload = {"pageUrl": f"{base_url}/explore/scifi", "html": explore_html}

            # 1. Valid formal-version explore test: caller provides exploreSample; engine locks rules & book snapshots
            ok_resp = await client.post(
                "/api/v1/rules/explore/test",
                headers=headers,
                json={"projectId": pid1, "ruleSetId": v1_id, "exploreSample": explore_sample_payload},
            )
            assert ok_resp.status_code == 200, ok_resp.text
            ok_data = ok_resp.json()
            assert ok_data["ok"] is True
            assert ok_data["searchStatus"] == "UNVERIFIED"
            assert ok_data["bookChain"]["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
            assert "ALPHA-CONTINUE-99" in ok_data["bookChain"]["stages"]["content"]["extracted"]["body"]

            # 2. Reject caller attempts to override formal version rules, samples, or continuations
            for field_name, override_body in (
                ("spec", {"spec": non_pag_spec}),
                ("detailSample", {"detailSample": {"pageUrl": f"{base_url}/book/1001.html", "html": "<h1>Fake</h1>"}}),
                ("tocSample", {"tocSample": {"pageUrl": f"{base_url}/book/1001/toc.html", "html": "<ul id='chapter-list'></ul>"}}),
                ("contentSample", {"contentSample": {"pageUrl": f"{base_url}/book/1001/ch-1-p1.html", "html": "<div id='chapter-content'>Tampered</div>"}}),
                ("continuationSamples", {"continuationSamples": []}),
            ):
                bad = await client.post(
                    "/api/v1/rules/explore/test",
                    headers=headers,
                    json={"projectId": pid1, "ruleSetId": v1_id, "exploreSample": explore_sample_payload, **override_body},
                )
                assert bad.status_code == 422, (field_name, bad.text)
                err = bad.json()["error"]
                assert err["code"] == "IMMUTABLE_VERSION_OVERRIDE"
                assert err["fieldPath"] == field_name

            # 3. Reject mismatched projectId
            mismatch_proj = await client.post(
                "/api/v1/rules/explore/test",
                headers=headers,
                json={"projectId": pid2, "ruleSetId": v1_id, "exploreSample": explore_sample_payload},
            )
            assert mismatch_proj.status_code == 422
            assert mismatch_proj.json()["error"]["code"] == "RULE_VERSION_PROJECT_MISMATCH"
            assert mismatch_proj.json()["error"]["fieldPath"] == "projectId"

            # 4. Draft / ad-hoc (ruleSetId omitted) still allows temporary inline spec/samples
            draft_override = await client.post(
                "/api/v1/rules/explore/test",
                headers=headers,
                json={
                    "projectId": pid1,
                    "spec": non_pag_spec,
                    "exploreSample": explore_sample_payload,
                    "contentSample": {
                        "pageUrl": f"{base_url}/book/1001/ch-1-p1.html",
                        "html": "<article id='chapter'><h1 class='chapter-heading'>临时第一章</h1><div id='chapter-content'>临时正文内容</div></article>",
                    },
                    "continuationSamples": [],
                },
            )
            assert draft_override.status_code == 200, draft_override.text
            assert "临时正文内容" in draft_override.json()["bookChain"]["stages"]["content"]["extracted"]["body"]


@pytest.mark.asyncio
async def test_roadmap2_review2_apply_3stage_repair_preserves_draft_search_sample(tmp_path: Path) -> None:
    ndir = _noisy_dir()
    base_url = "https://noisy.example.test"
    search_html_a = (ndir / "search_noisy.html").read_text(encoding="utf-8")
    search_html_b = search_html_a + "\n<!-- draft search sample B -->\n"
    detail_html = (ndir / "detail_toc_separate.html").read_text(encoding="utf-8")
    toc_html = (ndir / "toc_nav_toc.html").read_text(encoding="utf-8")
    ch1_html = (ndir / "chapter1_nav_toc.html").read_text(encoding="utf-8")

    rep_state = MockProviderState(
        expected_api_key="sk-rm2-rev2-rep",
        models=["mock-repair-v2"],
        repair_payload={
            "patches": [
                {"op": "replace", "fieldPath": "detail.title.selector", "value": "main article.ebook h1"}
            ],
            "rationale": "修复 detail.title.selector 为主标题选择器",
            "uncertainties": [],
        },
    )
    rep_port = find_free_port()
    eng_port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=eng_port, data_dir=tmp_path / "rev2-fix1-data"))
    base = f"http://127.0.0.1:{eng_port}"

    with (
        run_uvicorn_server(create_mock_provider_app(rep_state), host="127.0.0.1", port=rep_port),
        run_uvicorn_server(app, host="127.0.0.1", port=eng_port),
    ):
        async with httpx.AsyncClient(base_url=base, timeout=20.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            assert (
                await client.post(
                    "/api/v1/ai/providers",
                    headers=headers,
                    json={
                        "providerId": "rep-rev2",
                        "name": "rep-rev2",
                        "endpoint": f"http://127.0.0.1:{rep_port}",
                        "defaultModel": "mock-repair-v2",
                        "apiKey": "sk-rm2-rev2-rep",
                    },
                )
            ).status_code == 200
            assert (
                await client.put(
                    "/api/v1/ai/bindings/rule_repair",
                    headers=headers,
                    json={"providerId": "rep-rev2", "model": "mock-repair-v2"},
                )
            ).status_code == 200

            async def setup_broken_v1(label: str, initial_search_html: str | None) -> tuple[str, str, str, int, str, dict, str | None]:
                proj = (
                    await client.post(
                        "/api/v1/projects",
                        headers=headers,
                        json={"name": label, "bookUrl": f"{base_url}/book/3001.html"},
                    )
                ).json()["project"]
                pid, wid, sid, rev = proj["projectId"], proj["websiteId"], proj["sourceId"], proj["revision"]
                snap_a_id: str | None = None
                if initial_search_html is not None:
                    cap_s = await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={
                            "stage": "search",
                            "mode": "manual",
                            "pageUrl": f"{base_url}/ebooks?query=time",
                            "html": initial_search_html,
                            "expectedRevision": rev,
                        },
                    )
                    assert cap_s.status_code == 200
                    rev = cap_s.json()["projectRevision"]
                    snap_a_id = cap_s.json()["snapshot"]["snapshotId"]

                for st, url, html in (
                    ("detail", f"{base_url}/book/3001.html", detail_html),
                    ("toc", f"{base_url}/book/3001/text", toc_html),
                    ("content", f"{base_url}/book/3001/text/chapter-1", ch1_html),
                ):
                    cap = await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={"stage": st, "mode": "manual", "pageUrl": url, "html": html, "expectedRevision": rev},
                    )
                    assert cap.status_code == 200
                    rev = cap.json()["projectRevision"]

                cand = (await client.post(f"/api/v1/websites/{wid}/analyze", headers=headers, json={"stage": "all"})).json()
                broken_spec = json.loads(json.dumps(cand["candidateSpec"]))
                broken_spec["detail"]["title"]["selector"] = "#nonexistent-title"
                rev = (
                    await client.patch(
                        f"/api/v1/projects/{pid}",
                        headers=headers,
                        json={"expectedRevision": rev, "draftSpec": broken_spec},
                    )
                ).json()["project"]["revision"]
                v1_resp = await client.post(
                    f"/api/v1/sources/{sid}/versions",
                    headers=headers,
                    json={"expectedRevision": rev, "origin": "manual", "changeSummary": "broken v1"},
                )
                assert v1_resp.status_code == 201
                v1_id = v1_resp.json()["versionId"]
                detail_now = (await client.get(f"/api/v1/projects/{pid}", headers=headers)).json()
                rev = detail_now["project"]["revision"]
                return pid, wid, sid, rev, v1_id, broken_spec, snap_a_id

            # Scenario 1: Old formal v1 has NO search sample; draft then captures a new search sample
            pid1, wid1, sid1, rev1, v1_id_1, _broken1, _ = await setup_broken_v1("三段保留新增搜索", None)
            cap_new = await client.post(
                f"/api/v1/websites/{wid1}/capture",
                headers=headers,
                json={
                    "stage": "search",
                    "mode": "manual",
                    "pageUrl": f"{base_url}/ebooks?query=time",
                    "html": search_html_a,
                    "expectedRevision": rev1,
                },
            )
            assert cap_new.status_code == 200
            rev1 = cap_new.json()["projectRevision"]
            snap_new_id = cap_new.json()["snapshot"]["snapshotId"]

            fail_v1_1 = (
                await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid1, "ruleSetId": v1_id_1, "chainMode": "book_url"},
                )
            ).json()
            assert fail_v1_1["ok"] is False
            assert fail_v1_1["stageStatuses"]["search"] == "UNVERIFIED"

            prev_1 = (
                await client.post(
                    "/api/v1/repairs/preview-payload",
                    headers=headers,
                    json={"projectId": pid1, "task": "rule_repair", "triggerKind": "chain_test", "testRunId": fail_v1_1["runId"]},
                )
            ).json()
            assert prev_1["canApply"] is True
            assert prev_1["chainMode"] == "book_url"

            rep_1 = (
                await client.post(
                    "/api/v1/repairs",
                    headers=headers,
                    json={
                        "projectId": pid1,
                        "task": "rule_repair",
                        "triggerKind": "chain_test",
                        "testRunId": fail_v1_1["runId"],
                        "userConfirmedSend": True,
                        "previewToken": prev_1["previewToken"],
                    },
                )
            ).json()
            assert rep_1["retestOk"] is True
            assert rep_1["retestReport"]["chainRegression"]["unverifiedStages"] == ["search"]
            assert rep_1["retestReport"]["chainRegression"]["stageStatuses"]["search"] == "UNVERIFIED"

            app_1 = await client.post(
                f"/api/v1/repairs/{rep_1['repairId']}/apply",
                headers=headers,
                json={"expectedRevision": rev1},
            )
            assert app_1.status_code == 200, app_1.text
            app1_data = app_1.json()
            assert app1_data["project"]["stageSnapshots"]["search"]["snapshotId"] == snap_new_id
            assert app1_data["appliedVersion"]["sampleRefs"]["search"]["snapshotId"] == snap_new_id
            assert app1_data["appliedVersion"]["sampleRefs"] == app1_data["project"]["stageSnapshots"]
            old_v1_1 = next(v for v in app1_data["project"]["versions"] if v["versionId"] == v1_id_1)
            assert "search" not in old_v1_1["sampleRefs"]

            v2_1_id = app1_data["appliedVersion"]["versionId"]
            v2_1_run = (
                await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid1, "ruleSetId": v2_1_id, "chainMode": "book_url"},
                )
            ).json()
            assert v2_1_run["ok"] is True
            assert v2_1_run["stageStatuses"]["search"] == "UNVERIFIED"

            sub1 = (
                await client.post(
                    f"/api/v1/sources/{sid1}/submission-package/preview",
                    headers=headers,
                    json={
                        "versionId": v2_1_id,
                        "entryId": "rm2-3stage-new-search",
                        "revision": 1,
                        "contributor": "tester",
                        "license": "MIT",
                        "changeSummary": "3-stage only",
                        "targets": [{"adapterId": "legado-3", "targetVersion": "3.26101819"}],
                    },
                )
            ).json()
            assert sub1["eligible"] is False
            assert "SUBMISSION_MISSING_CHAIN_TEST" in {d["code"] for d in sub1["diagnostics"]}

            # Scenario 2: Old formal v1 bound search snapshot A; draft then captures distinct search snapshot B
            pid2, wid2, sid2, rev2, v1_id_2, broken2, snap_a_id = await setup_broken_v1("三段保留搜索B", search_html_a)
            assert snap_a_id is not None

            cap_b = await client.post(
                f"/api/v1/websites/{wid2}/capture",
                headers=headers,
                json={
                    "stage": "search",
                    "mode": "manual",
                    "pageUrl": f"{base_url}/ebooks?query=time",
                    "html": search_html_b,
                    "expectedRevision": rev2,
                },
            )
            assert cap_b.status_code == 200
            rev2 = cap_b.json()["projectRevision"]
            snap_b_id = cap_b.json()["snapshot"]["snapshotId"]
            assert snap_b_id != snap_a_id

            fail_v1_2 = (
                await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid2, "ruleSetId": v1_id_2, "chainMode": "book_url"},
                )
            ).json()
            assert fail_v1_2["ok"] is False
            assert fail_v1_2["stageStatuses"]["search"] == "UNVERIFIED"

            prev_2 = (
                await client.post(
                    "/api/v1/repairs/preview-payload",
                    headers=headers,
                    json={"projectId": pid2, "task": "rule_repair", "triggerKind": "chain_test", "testRunId": fail_v1_2["runId"]},
                )
            ).json()
            assert prev_2["canApply"] is True

            rep_2 = (
                await client.post(
                    "/api/v1/repairs",
                    headers=headers,
                    json={
                        "projectId": pid2,
                        "task": "rule_repair",
                        "triggerKind": "chain_test",
                        "testRunId": fail_v1_2["runId"],
                        "userConfirmedSend": True,
                        "previewToken": prev_2["previewToken"],
                    },
                )
            ).json()
            assert rep_2["retestOk"] is True
            assert rep_2["retestReport"]["chainRegression"]["stageStatuses"]["search"] == "UNVERIFIED"

            app_2 = await client.post(
                f"/api/v1/repairs/{rep_2['repairId']}/apply",
                headers=headers,
                json={"expectedRevision": rev2},
            )
            assert app_2.status_code == 200, app_2.text
            app2_data = app_2.json()
            rev2 = app2_data["project"]["project"]["revision"]
            assert app2_data["project"]["stageSnapshots"]["search"]["snapshotId"] == snap_b_id
            assert app2_data["appliedVersion"]["sampleRefs"]["search"]["snapshotId"] == snap_b_id
            assert app2_data["appliedVersion"]["sampleRefs"] == app2_data["project"]["stageSnapshots"]
            old_v1_2 = next(v for v in app2_data["project"]["versions"] if v["versionId"] == v1_id_2)
            assert old_v1_2["sampleRefs"]["search"]["snapshotId"] == snap_a_id

            v2_2_id = app2_data["appliedVersion"]["versionId"]
            v2_2_run = (
                await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid2, "ruleSetId": v2_2_id, "chainMode": "book_url"},
                )
            ).json()
            assert v2_2_run["ok"] is True
            assert v2_2_run["stageStatuses"]["search"] == "UNVERIFIED"

            sub2 = (
                await client.post(
                    f"/api/v1/sources/{sid2}/submission-package/preview",
                    headers=headers,
                    json={
                        "versionId": v2_2_id,
                        "entryId": "rm2-3stage-search-b",
                        "revision": 1,
                        "contributor": "tester",
                        "license": "MIT",
                        "changeSummary": "3-stage only v2",
                        "targets": [{"adapterId": "legado-3", "targetVersion": "3.26101819"}],
                    },
                )
            ).json()
            assert sub2["eligible"] is False
            assert "SUBMISSION_MISSING_CHAIN_TEST" in {d["code"] for d in sub2["diagnostics"]}

            # Conflict guard check: changing a 3-stage-relevant draft snapshot (toc) MUST still block apply
            rev2 = (
                await client.patch(
                    f"/api/v1/projects/{pid2}",
                    headers=headers,
                    json={"expectedRevision": rev2, "draftSpec": broken2},
                )
            ).json()["project"]["revision"]
            v3_id = (
                await client.post(
                    f"/api/v1/sources/{sid2}/versions",
                    headers=headers,
                    json={"expectedRevision": rev2, "origin": "manual", "changeSummary": "broken v3"},
                )
            ).json()["versionId"]
            rev2 = (await client.get(f"/api/v1/projects/{pid2}", headers=headers)).json()["project"]["revision"]
            fail_v3 = (
                await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={"projectId": pid2, "ruleSetId": v3_id, "chainMode": "book_url"},
                )
            ).json()
            prev_3 = (
                await client.post(
                    "/api/v1/repairs/preview-payload",
                    headers=headers,
                    json={"projectId": pid2, "task": "rule_repair", "triggerKind": "chain_test", "testRunId": fail_v3["runId"]},
                )
            ).json()
            rep_3 = (
                await client.post(
                    "/api/v1/repairs",
                    headers=headers,
                    json={
                        "projectId": pid2,
                        "task": "rule_repair",
                        "triggerKind": "chain_test",
                        "testRunId": fail_v3["runId"],
                        "userConfirmedSend": True,
                        "previewToken": prev_3["previewToken"],
                    },
                )
            ).json()
            assert rep_3["canApply"] is True

            cap_toc_changed = await client.post(
                f"/api/v1/websites/{wid2}/capture",
                headers=headers,
                json={
                    "stage": "toc",
                    "mode": "manual",
                    "pageUrl": f"{base_url}/book/3001/text",
                    "html": toc_html + "\n<!-- changed toc -->\n",
                    "expectedRevision": rev2,
                },
            )
            assert cap_toc_changed.status_code == 200
            rev2 = cap_toc_changed.json()["projectRevision"]

            prev_3_after_toc = (
                await client.post(
                    "/api/v1/repairs/preview-payload",
                    headers=headers,
                    json={"projectId": pid2, "task": "rule_repair", "triggerKind": "chain_test", "testRunId": fail_v3["runId"]},
                )
            ).json()
            assert prev_3_after_toc["canApply"] is False
            assert prev_3_after_toc["applyRestrictionCode"] == "REPAIR_DRAFT_DIVERGED_FROM_VERSION"

            blocked_apply = await client.post(
                f"/api/v1/repairs/{rep_3['repairId']}/apply",
                headers=headers,
                json={"expectedRevision": rev2},
            )
            assert blocked_apply.status_code == 409
            assert blocked_apply.json()["error"]["code"] == "REPAIR_STALE_BASE_REVISION"


@pytest.mark.asyncio
async def test_roadmap2_review2_heuristics_field_level_merge_preserves_manual_detail_fields(tmp_path: Path) -> None:
    pg_dir = _paginated_dir()
    base_url = "https://fixture.example.test"
    pag_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_paginated_v1.json").read_text(encoding="utf-8"))
    pag_spec["explore"] = {
        "method": "GET",
        "charset": "utf-8",
        "categories": [{"title": "科幻精选", "url": f"{base_url}/explore/scifi"}],
        "listSelector": "#search-results .book-card",
        "title": {"selector": ".book-title a", "extract": "text", "scope": "item"},
        "bookUrl": {"selector": "a.book-link", "extract": "attr", "attr": "href", "scope": "item"},
    }
    manual_desc = {"selector": ".custom-synopsis", "extract": "text", "scope": "document"}
    manual_cover = {"selector": "img.poster-img", "extract": "attr", "attr": "data-poster", "scope": "document"}
    pag_spec["detail"]["description"] = manual_desc
    pag_spec["detail"]["coverUrl"] = manual_cover

    search_html = (pg_dir / "search.html").read_text(encoding="utf-8")
    custom_detail_html = """<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>星海远航 - 详情</title></head>
<body>
  <div id="book-detail">
    <h1 class="detail-title">星海远航</h1>
    <div class="detail-author">作者：<span>林间风</span></div>
    <section class="custom-synopsis">手工配置的星海简介文本</section>
    <figure class="custom-poster"><img class="poster-img" data-poster="/covers/custom-1001.jpg" alt="poster"></figure>
    <a class="toc-entry" href="/book/1001/toc.html">阅读目录</a>
  </div>
</body>
</html>"""
    toc_html = (pg_dir / "toc.html").read_text(encoding="utf-8")
    ch1_p1_html = (pg_dir / "book" / "1001" / "ch-1-p1.html").read_text(encoding="utf-8")
    ch1_p2_html = (pg_dir / "book" / "1001" / "sub" / "ch-1-p2.html").read_text(encoding="utf-8")

    # 1. Explicit evidence-backed field deletion must appear in diff while preserving manual description/coverUrl
    same_page_base = json.loads(json.dumps(pag_spec))
    same_page_base["detail"]["title"]["selector"] = "#broken-title"
    detail_sample = PageSample(pageUrl=f"{base_url}/book/1001.html", stage="detail", html=custom_detail_html)
    same_toc_sample = PageSample(pageUrl=f"{base_url}/book/1001.html", stage="toc", html=custom_detail_html)
    del_res = suggest_full_spec(
        {"detail": detail_sample},
        base_url=base_url,
        name="显式删除tocUrl",
        spec_id=pag_spec["id"],
        base_spec=same_page_base,
        all_context_samples={"detail": detail_sample, "toc": same_toc_sample},
    )
    assert del_res["candidateSpec"]["detail"]["description"] == manual_desc
    assert del_res["candidateSpec"]["detail"]["coverUrl"] == manual_cover
    assert "tocUrl" not in del_res["candidateSpec"]["detail"]
    assert any(
        d["changeType"] == "removed" and d["fieldPath"].startswith("detail.tocUrl.")
        for d in del_res["diff"]
    )
    assert del_res["stagePreviews"]["detail"]["ok"] is True
    assert del_res["stagePreviews"]["detail"]["firstHit"]["description"] == "手工配置的星海简介文本"
    assert del_res["stagePreviews"]["detail"]["firstHit"]["coverUrl"] == f"{base_url}/covers/custom-1001.jpg"

    # 2. Full API lifecycle for BOTH "detail" and "all" modes
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "rev2-fix2-data"))
    base = f"http://127.0.0.1:{port}"
    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=base, timeout=20.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            for mode in ("detail", "all"):
                proj = (
                    await client.post(
                        "/api/v1/projects",
                        headers=headers,
                        json={"name": f"字段级合并-{mode}", "baseUrl": base_url},
                    )
                ).json()["project"]
                pid, wid, sid, rev = proj["projectId"], proj["websiteId"], proj["sourceId"], proj["revision"]

                for st, url, html in (
                    ("search", f"{base_url}/search?q=%E6%98%9F%E6%B5%B7", search_html),
                    ("detail", f"{base_url}/book/1001.html", custom_detail_html),
                    ("toc", f"{base_url}/book/1001/toc.html", toc_html),
                    ("content", f"{base_url}/book/1001/ch-1-p1.html", ch1_p1_html),
                ):
                    cap = await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={"stage": st, "mode": "manual", "pageUrl": url, "html": html, "expectedRevision": rev},
                    )
                    assert cap.status_code == 200
                    rev = cap.json()["projectRevision"]
                cap2 = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={
                        "stage": "content",
                        "mode": "manual",
                        "contentPageRole": "continuation",
                        "pageUrl": f"{base_url}/book/1001/sub/ch-1-p2.html",
                        "html": ch1_p2_html,
                        "expectedRevision": rev,
                    },
                )
                assert cap2.status_code == 200
                rev = cap2.json()["projectRevision"]

                draft_spec = json.loads(json.dumps(pag_spec))
                draft_spec["id"] = sid
                draft_spec["name"] = proj["name"]
                draft_spec["detail"]["title"]["selector"] = "#broken-title"
                if mode == "all":
                    draft_spec["content"]["body"]["selector"] = "#broken-body"
                upd = await client.patch(
                    f"/api/v1/projects/{pid}",
                    headers=headers,
                    json={"expectedRevision": rev, "draftSpec": draft_spec},
                )
                assert upd.status_code == 200
                rev = upd.json()["project"]["revision"]

                cand_resp = await client.post(
                    f"/api/v1/websites/{wid}/analyze",
                    headers=headers,
                    json={"stage": mode},
                )
                assert cand_resp.status_code == 200, cand_resp.text
                cand = cand_resp.json()
                assert cand["candidateSpec"]["detail"]["title"]["selector"] == "#book-detail .detail-title"
                assert cand["candidateSpec"]["detail"]["description"] == manual_desc
                assert cand["candidateSpec"]["detail"]["coverUrl"] == manual_cover
                assert cand["candidateSpec"]["content"]["pagination"] == pag_spec["content"]["pagination"]
                assert cand["candidateSpec"]["explore"] == pag_spec["explore"]
                assert any(
                    d["changeType"] == "modified" and d["fieldPath"] == "detail.title.selector"
                    for d in cand["diff"]
                )
                assert not any(
                    d["changeType"] == "removed"
                    and (
                        d["fieldPath"].startswith("detail.description")
                        or d["fieldPath"].startswith("detail.coverUrl")
                        or d["fieldPath"].startswith("content.pagination")
                        or d["fieldPath"].startswith("explore")
                    )
                    for d in cand["diff"]
                )
                det_prev = cand["stagePreviews"]["detail"]
                assert det_prev["ok"] is True
                assert det_prev["firstHit"]["description"] == "手工配置的星海简介文本"
                assert det_prev["firstHit"]["coverUrl"] == f"{base_url}/covers/custom-1001.jpg"

                applied = await client.post(
                    f"/api/v1/rules/candidates/{cand['candidateId']}/apply",
                    headers=headers,
                    json={"expectedRevision": rev},
                )
                assert applied.status_code == 200
                applied_detail = applied.json()
                rev = applied_detail["project"]["revision"]
                assert applied_detail["draftSpec"] == cand["candidateSpec"]
                assert applied_detail["draftSpec"]["detail"]["description"] == manual_desc
                assert applied_detail["draftSpec"]["detail"]["coverUrl"] == manual_cover

                run_resp = await client.post(
                    "/api/v1/tests/runs",
                    headers=headers,
                    json={
                        "projectId": pid,
                        "keyword": "星海",
                        "assertions": {"expectedContinuationSnippet": "ALPHA-CONTINUE-99"},
                    },
                )
                assert run_resp.status_code == 200, run_resp.text
                run_data = run_resp.json()
                assert run_data["ok"] is True
                assert run_data["stages"]["detail"]["extracted"]["description"] == "手工配置的星海简介文本"
                assert run_data["stages"]["detail"]["extracted"]["coverUrl"] == f"{base_url}/covers/custom-1001.jpg"
                assert run_data["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
                assert "ALPHA-CONTINUE-99" in run_data["stages"]["content"]["extracted"]["body"]

                ver = await client.post(
                    f"/api/v1/sources/{sid}/versions",
                    headers=headers,
                    json={"expectedRevision": rev, "origin": "heuristic", "changeSummary": f"rev2-merge-{mode}"},
                )
                assert ver.status_code == 201
                exp = await client.post(
                    f"/api/v1/sources/{sid}/export",
                    headers=headers,
                    json={"versionId": ver.json()["versionId"], "adapterId": "legado-3", "targetVersion": "3.26101819"},
                )
                assert exp.status_code == 200, exp.text
                exp_json = json.loads(exp.json()["content"])[0]
                assert "nextContentUrl" in exp_json["ruleContent"]
                assert exp_json["enabledExplore"] is True


@pytest.mark.asyncio
async def test_roadmap2_review3_search_url_template_preservation_and_inference(tmp_path: Path) -> None:
    pg_dir = _paginated_dir()
    base_url = "https://fixture.example.test"
    pag_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_paginated_v1.json").read_text(encoding="utf-8"))
    pag_spec["explore"] = {
        "method": "GET",
        "charset": "utf-8",
        "categories": [{"title": "科幻精选", "url": f"{base_url}/explore/scifi"}],
        "listSelector": "#search-results .book-card",
        "title": {"selector": ".book-title a", "extract": "text", "scope": "item"},
        "bookUrl": {"selector": "a.book-link", "extract": "attr", "attr": "href", "scope": "item"},
    }
    search_html = (pg_dir / "search.html").read_text(encoding="utf-8")
    detail_html = (pg_dir / "detail.html").read_text(encoding="utf-8")
    toc_html = (pg_dir / "toc.html").read_text(encoding="utf-8")
    ch1_p1_html = (pg_dir / "book" / "1001" / "ch-1-p1.html").read_text(encoding="utf-8")
    ch1_p2_html = (pg_dir / "book" / "1001" / "sub" / "ch-1-p2.html").read_text(encoding="utf-8")

    # 1. Unit checks:
    # (a) Existing custom template with non-standard param name is preserved verbatim
    custom_spec = json.loads(json.dumps(pag_spec))
    custom_spec["search"]["urlTemplate"] = f"{base_url}/search?lang=zh&custom_kw={{keyword}}"
    custom_spec["search"]["listSelector"] = "#broken-card"
    custom_sample = PageSample(
        pageUrl=f"{base_url}/search?lang=zh&custom_kw=demo",
        stage="search",
        html=search_html,
    )
    custom_res = suggest_full_spec(
        {"search": custom_sample},
        base_url=base_url,
        name="保留非标准参数名",
        spec_id=pag_spec["id"],
        base_spec=custom_spec,
        all_context_samples={"search": custom_sample},
    )
    assert custom_res["candidateSpec"]["search"]["urlTemplate"] == f"{base_url}/search?lang=zh&custom_kw={{keyword}}"
    assert custom_res["candidateSpec"]["search"]["listSelector"] == "#search-results .book-card"
    assert not any(d["fieldPath"] == "search.urlTemplate" for d in custom_res["diff"])
    assert custom_res["stagePreviews"]["search"]["ok"] is True
    assert custom_res["stagePreviews"]["search"]["needsManualReview"] is False

    # (b) Ambiguous multiple candidate keyword params (e.g., ?q=demo&search=novel) triggers warning and keeps extra params
    amb_sample = PageSample(
        pageUrl=f"{base_url}/search?q=demo&search=novel",
        stage="search",
        html=search_html,
    )
    amb_res = suggest_full_spec(
        {"search": amb_sample},
        base_url=base_url,
        name="多关键词参数待确认",
        spec_id=pag_spec["id"],
    )
    assert amb_res["candidateSpec"]["search"]["urlTemplate"] == f"{base_url}/search?q={{keyword}}&search=novel"
    assert amb_res["stagePreviews"]["search"]["needsManualReview"] is True
    assert any(
        d["code"] == "HEURISTIC_SEARCH_URL_TEMPLATE_UNCERTAIN" and d["fieldPath"] == "search.urlTemplate"
        for d in amb_res["stagePreviews"]["search"]["diagnostics"]
    )

    # (c) Existing custom non-default template vs ambiguous mismatched sample keeps existing template + warns user
    mismatch_res = suggest_full_spec(
        {
            "search": PageSample(
                pageUrl=f"{base_url}/search?lang=zh&cat=scifi&val=demo",
                stage="search",
                html=search_html,
            )
        },
        base_url=base_url,
        name="不覆盖已有自定义模板",
        spec_id=pag_spec["id"],
        base_spec=custom_spec,
    )
    assert mismatch_res["candidateSpec"]["search"]["urlTemplate"] == f"{base_url}/search?lang=zh&custom_kw={{keyword}}"
    assert not any(d["fieldPath"] == "search.urlTemplate" for d in mismatch_res["diff"])
    assert mismatch_res["stagePreviews"]["search"]["needsManualReview"] is True
    assert any(
        d["code"] == "HEURISTIC_SEARCH_URL_TEMPLATE_UNCERTAIN" and d["fieldPath"] == "search.urlTemplate"
        for d in mismatch_res["stagePreviews"]["search"]["diagnostics"]
    )

    # 2. Full API checks:
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "rev3-search-tpl-data"))
    base = f"http://127.0.0.1:{port}"
    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=base, timeout=20.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            # (d) Exact reproduction: existing ?lang=zh&query={keyword} + sample ?lang=zh&query=demo
            # tested on BOTH stage="search" and stage="all"
            dual_template = f"{base_url}/search?lang=zh&query={{keyword}}"
            dual_sample_url = f"{base_url}/search?lang=zh&query=demo"
            for mode in ("search", "all"):
                proj = (
                    await client.post(
                        "/api/v1/projects",
                        headers=headers,
                        json={"name": f"双参数搜索模板-{mode}", "baseUrl": base_url},
                    )
                ).json()["project"]
                pid, wid, sid, rev = proj["projectId"], proj["websiteId"], proj["sourceId"], proj["revision"]

                for st, url, html in (
                    ("search", dual_sample_url, search_html),
                    ("detail", f"{base_url}/book/1001.html", detail_html),
                    ("toc", f"{base_url}/book/1001/toc.html", toc_html),
                    ("content", f"{base_url}/book/1001/ch-1-p1.html", ch1_p1_html),
                ):
                    cap = await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={"stage": st, "mode": "manual", "pageUrl": url, "html": html, "expectedRevision": rev},
                    )
                    assert cap.status_code == 200
                    rev = cap.json()["projectRevision"]
                cap2 = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={
                        "stage": "content",
                        "mode": "manual",
                        "contentPageRole": "continuation",
                        "pageUrl": f"{base_url}/book/1001/sub/ch-1-p2.html",
                        "html": ch1_p2_html,
                        "expectedRevision": rev,
                    },
                )
                assert cap2.status_code == 200
                rev = cap2.json()["projectRevision"]

                orig_spec = json.loads(json.dumps(pag_spec))
                orig_spec["id"] = sid
                orig_spec["name"] = proj["name"]
                orig_spec["search"]["urlTemplate"] = dual_template
                rev = (
                    await client.patch(
                        f"/api/v1/projects/{pid}",
                        headers=headers,
                        json={"expectedRevision": rev, "draftSpec": orig_spec},
                    )
                ).json()["project"]["revision"]

                # Original spec passes 4-stage chain test with keyword="demo"
                baseline_run = (
                    await client.post(
                        "/api/v1/tests/runs",
                        headers=headers,
                        json={"projectId": pid, "keyword": "demo"},
                    )
                ).json()
                assert baseline_run["ok"] is True, baseline_run["diagnostics"]

                # Break selector(s) while preserving dual_template, then analyze
                broken_spec = json.loads(json.dumps(orig_spec))
                broken_spec["search"]["listSelector"] = "#broken-card"
                if mode == "all":
                    broken_spec["detail"]["title"]["selector"] = "#broken-title"
                rev = (
                    await client.patch(
                        f"/api/v1/projects/{pid}",
                        headers=headers,
                        json={"expectedRevision": rev, "draftSpec": broken_spec},
                    )
                ).json()["project"]["revision"]

                cand_resp = await client.post(
                    f"/api/v1/websites/{wid}/analyze",
                    headers=headers,
                    json={"stage": mode},
                )
                assert cand_resp.status_code == 200, cand_resp.text
                cand = cand_resp.json()
                assert cand["candidateSpec"]["search"]["listSelector"] == "#search-results .book-card"
                assert cand["candidateSpec"]["search"]["urlTemplate"] == dual_template
                assert cand["candidateSpec"]["content"]["pagination"] == pag_spec["content"]["pagination"]
                assert cand["candidateSpec"]["explore"] == pag_spec["explore"]
                assert any(
                    d["changeType"] == "modified" and d["fieldPath"] == "search.listSelector"
                    for d in cand["diff"]
                )
                assert not any(d["fieldPath"] == "search.urlTemplate" for d in cand["diff"])
                search_prev = cand["stagePreviews"]["search"]
                assert search_prev["ok"] is True
                assert search_prev["needsManualReview"] is False

                applied = await client.post(
                    f"/api/v1/rules/candidates/{cand['candidateId']}/apply",
                    headers=headers,
                    json={"expectedRevision": rev},
                )
                assert applied.status_code == 200
                applied_detail = applied.json()
                rev = applied_detail["project"]["revision"]
                assert applied_detail["draftSpec"] == cand["candidateSpec"]
                assert applied_detail["draftSpec"]["search"]["urlTemplate"] == dual_template

                after_run = (
                    await client.post(
                        "/api/v1/tests/runs",
                        headers=headers,
                        json={
                            "projectId": pid,
                            "keyword": "demo",
                            "assertions": {"expectedContinuationSnippet": "ALPHA-CONTINUE-99"},
                        },
                    )
                ).json()
                assert after_run["ok"] is True, after_run["diagnostics"]
                assert not any(d["code"] == "BROKEN_CHAIN_LINK" for d in after_run["diagnostics"])
                assert after_run["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"

            # (e) Fresh project single-param initial inference (?term=demo -> ?term={keyword})
            p_single = (
                await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "新项目单参数推断", "baseUrl": base_url},
                )
            ).json()["project"]
            pid_s, wid_s, rev_s = p_single["projectId"], p_single["websiteId"], p_single["revision"]
            for st, url, html in (
                ("search", f"{base_url}/ebooks?term=demo", search_html),
                ("detail", f"{base_url}/book/1001.html", detail_html),
                ("toc", f"{base_url}/book/1001/toc.html", toc_html),
                ("content", f"{base_url}/book/1001/ch-1-p1.html", ch1_p1_html),
            ):
                cap = await client.post(
                    f"/api/v1/websites/{wid_s}/capture",
                    headers=headers,
                    json={"stage": st, "mode": "manual", "pageUrl": url, "html": html, "expectedRevision": rev_s},
                )
                assert cap.status_code == 200
                rev_s = cap.json()["projectRevision"]

            cand_s = (
                await client.post(f"/api/v1/websites/{wid_s}/analyze", headers=headers, json={"stage": "all"})
            ).json()
            assert cand_s["candidateSpec"]["search"]["urlTemplate"] == f"{base_url}/ebooks?term={{keyword}}"
            assert any(
                d["changeType"] == "modified" and d["fieldPath"] == "search.urlTemplate"
                for d in cand_s["diff"]
            )
            assert cand_s["stagePreviews"]["search"]["needsManualReview"] is False
            assert not any(
                d["code"] == "HEURISTIC_SEARCH_URL_TEMPLATE_UNCERTAIN"
                for d in cand_s["stagePreviews"]["search"]["diagnostics"]
            )
            app_s = await client.post(
                f"/api/v1/rules/candidates/{cand_s['candidateId']}/apply",
                headers=headers,
                json={"expectedRevision": rev_s},
            )
            assert app_s.status_code == 200
            assert app_s.json()["draftSpec"] == cand_s["candidateSpec"]
            chain_s = (
                await client.post("/api/v1/tests/runs", headers=headers, json={"projectId": pid_s, "keyword": "demo"})
            ).json()
            assert chain_s["ok"] is True, chain_s["diagnostics"]

            # (f) Fresh project ambiguous multi-param URL preserves remaining params + surfaces manual review prompt
            p_multi = (
                await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "新项目多参数提示", "baseUrl": base_url},
                )
            ).json()["project"]
            wid_m, rev_m = p_multi["websiteId"], p_multi["revision"]
            cap_m = await client.post(
                f"/api/v1/websites/{wid_m}/capture",
                headers=headers,
                json={
                    "stage": "search",
                    "mode": "manual",
                    "pageUrl": f"{base_url}/search?lang=zh&cat=scifi&val=demo",
                    "html": search_html,
                    "expectedRevision": rev_m,
                },
            )
            assert cap_m.status_code == 200
            rev_m = cap_m.json()["projectRevision"]

            cand_m = (
                await client.post(f"/api/v1/websites/{wid_m}/analyze", headers=headers, json={"stage": "search"})
            ).json()
            tpl_m = cand_m["candidateSpec"]["search"]["urlTemplate"]
            assert tpl_m == f"{base_url}/search?lang=zh&cat=scifi&val={{keyword}}"
            assert any(
                d["changeType"] == "modified"
                and d["fieldPath"] == "search.urlTemplate"
                and d["after"] == tpl_m
                for d in cand_m["diff"]
            )
            prev_m = cand_m["stagePreviews"]["search"]
            assert prev_m["needsManualReview"] is True
            assert "多" in (prev_m["manualReviewReason"] or "") or "参数" in (prev_m["manualReviewReason"] or "")
            assert any(
                d["code"] == "HEURISTIC_SEARCH_URL_TEMPLATE_UNCERTAIN"
                and d["fieldPath"] == "search.urlTemplate"
                and d["severity"] == "warning"
                for d in prev_m["diagnostics"]
            )
            assert any(
                d["code"] == "HEURISTIC_SEARCH_URL_TEMPLATE_UNCERTAIN" and d["fieldPath"] == "search.urlTemplate"
                for d in cand_m["diagnostics"]
            )
            app_m = await client.post(
                f"/api/v1/rules/candidates/{cand_m['candidateId']}/apply",
                headers=headers,
                json={"expectedRevision": rev_m},
            )
            assert app_m.status_code == 200
            assert app_m.json()["draftSpec"] == cand_m["candidateSpec"]
