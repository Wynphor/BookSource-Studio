"""P2-04: Code Novel Reader adapter, shared-subset parity, incompatible diagnostics, syntax gating, and legacy migration."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

import httpx
import pytest
from alembic import command
from alembic.config import Config
from bs4 import BeautifulSoup
from sqlalchemy import inspect, text

import core.runner as runner
from adapters.base import AdapterExportError, build_default_registry
from adapters.code_novel_reader import CodeNovelReaderAdapter
from adapters.legado3 import Legado3Adapter
from core.source_spec import validate_source
from local_engine.config import EngineConfig
from local_engine.db.models import PageSnapshot, Project, RuleSet, RuleSetSample, SourceModel, Website
from local_engine.db.session import create_session_factory, create_sqlite_engine, write_snapshot_atomic
from local_engine.main import create_app
from tests.helpers import FIXTURES_DIR, REPO_ROOT, find_free_port, run_uvicorn_server

LEGADO_SAME_PAGE_ARTIFACT = REPO_ROOT / "tests" / "artifacts" / "p2_legado_same_page_export.json"
CNR_SAME_PAGE_ARTIFACT = REPO_ROOT / "tests" / "artifacts" / "p2_code_novel_reader_export.json"


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _alembic_cfg(db_path: Path) -> Config:
    cfg = Config(str(REPO_ROOT / "apps" / "local-engine" / "alembic.ini"))
    cfg.set_main_option(
        "script_location",
        str(REPO_ROOT / "apps" / "local-engine" / "local_engine" / "db" / "migrations"),
    )
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    return cfg


def _validate_and_execute_code_novel_reader_contract(
    exported: dict,
    *,
    keyword: str,
    search_html: str,
    catalog_html: str,
    chapter_html: str,
    search_url: str,
    catalog_url: str,
    chapter_url: str,
) -> dict:
    """Mirror pinned xiaoyangxea/code-novel-reader@7d8215c7 src/source-rules.ts & src/adapters.ts contracts."""
    assert exported["version"] == 1
    serialized = json.dumps(exported, ensure_ascii=False)
    assert not re.search(r'"(?:script|javascript|eval|headers?|cookies?|authorization|password|command)"\s*:', serialized, re.I)

    domains = exported["domains"]
    assert isinstance(domains, list) and 1 <= len(domains) <= 20
    expected_id = f"custom-{hashlib.sha1(f'{exported['name']}:{','.join(domains)}'.encode('utf-8')).hexdigest()[:16]}"
    assert exported["id"] == expected_id

    def allows(raw_url: str) -> bool:
        parsed = urlparse(raw_url)
        if parsed.scheme not in ("http", "https") or parsed.username or parsed.password or not parsed.hostname:
            return False
        h = parsed.hostname.lower()
        return any(h == d or h.endswith(f".{d}") for d in domains)

    search_rule = exported["search"]
    rendered_search = search_rule["url"].replace("{keyword}", quote(keyword, safe=""))
    assert allows(rendered_search)
    assert rendered_search == search_url

    def scoped_first(scope_tag, sel: str):
        # Mirrors cheerio scoped(scope, selectorValue): scope.is(sel) ? scope.first() : scope.find(sel).first()
        from soupsieve import match as sv_match
        if sv_match(sel, scope_tag):
            return scope_tag
        return scope_tag.select_one(sel)

    # 1. Search parsing
    s_soup = BeautifulSoup(search_html, "lxml")
    search_hits = []
    for item in s_soup.select(search_rule["resultSelector"]):
        title_node = scoped_first(item, search_rule["titleSelector"])
        url_node = scoped_first(item, search_rule["urlSelector"])
        title = " ".join(title_node.get_text(" ", strip=True).split()) if title_node else ""
        href = url_node.get("href") if url_node else None
        if not href and url_node:
            a_child = url_node.select_one("a[href]")
            href = a_child.get("href") if a_child else None
        resolved = urljoin(search_url, href) if href else None
        if title and resolved and allows(resolved):
            search_hits.append({"title": title, "url": resolved})
    assert len(search_hits) >= 1
    assert search_hits[0]["url"] == catalog_url

    # 2. Catalog parsing (mirrors src/adapters.ts lines 439-456: selected.filter('a[href]').add(selected.find('a[href]')) + dedupeChapters)
    c_soup = BeautifulSoup(catalog_html, "lxml")
    cat_rule = exported["catalog"]
    book_title = " ".join(c_soup.select_one(cat_rule["titleSelector"]).get_text(" ", strip=True).split())
    assert book_title
    chapters = []
    seen_anchor_ids: set[int] = set()
    seen_urls: set[str] = set()
    for node in c_soup.select(cat_rule["chapterSelector"]):
        candidates = [node] if (node.name == "a" and node.has_attr("href")) else []
        candidates.extend(node.select("a[href]"))
        for anchor in candidates:
            if id(anchor) in seen_anchor_ids:
                continue
            seen_anchor_ids.add(id(anchor))
            ch_title = " ".join(anchor.get_text(" ", strip=True).split())
            ch_url = urljoin(catalog_url, str(anchor.get("href") or ""))
            if ch_title and ch_url and ch_url != catalog_url and allows(ch_url) and ch_url not in seen_urls:
                seen_urls.add(ch_url)
                chapters.append({"title": ch_title, "url": ch_url})
    assert len(chapters) >= 2
    assert chapters[0]["url"] == chapter_url

    # 3. Chapter parsing (titleSelector required + content length >= 80)
    ch_soup = BeautifulSoup(chapter_html, "lxml")
    ch_rule = exported["chapter"]
    ch_title_node = ch_soup.select_one(ch_rule["titleSelector"])
    ch_body_node = ch_soup.select_one(ch_rule["contentSelector"])
    assert ch_title_node is not None and ch_body_node is not None
    ch_title = " ".join(ch_title_node.get_text(" ", strip=True).split())
    ch_body = " ".join(ch_body_node.get_text(" ", strip=True).split())
    assert ch_title
    assert len(ch_body) >= 80, f"Code Novel Reader requires >= 80 chars, got {len(ch_body)}"

    return {
        "searchHits": search_hits,
        "bookTitle": book_title,
        "chapters": chapters,
        "chapterTitle": ch_title,
        "chapterLength": len(ch_body),
    }


def test_p2_04_shared_subset_dual_export_determinism_and_incompatible_diagnostics() -> None:
    same_page_raw = _load_json(FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json")
    same_page_spec = validate_source(same_page_raw).spec
    assert same_page_spec is not None

    registry = build_default_registry()
    legado = registry.get("legado-3")
    cnr = registry.get("code-novel-reader")
    assert isinstance(legado, Legado3Adapter)
    assert isinstance(cnr, CodeNovelReaderAdapter)

    # Determinism: identical inputs produce byte-for-byte identical exports and SHA-256
    leg_a = legado.export(same_page_spec, "3.26101819")
    leg_b = legado.export(same_page_spec, "3.26101819")
    assert leg_a.content == leg_b.content and leg_a.sha256 == leg_b.sha256

    cnr_a = cnr.export(same_page_spec, "0.7.4")
    cnr_b = cnr.export(same_page_spec, "0.7.4")
    assert cnr_a.content == cnr_b.content and cnr_a.sha256 == cnr_b.sha256

    golden_cnr = (FIXTURES_DIR / "golden" / "code-novel-reader-sample.json").read_text(encoding="utf-8")
    assert cnr_a.content == golden_cnr

    LEGADO_SAME_PAGE_ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    LEGADO_SAME_PAGE_ARTIFACT.write_text(leg_a.content, encoding="utf-8")
    CNR_SAME_PAGE_ARTIFACT.write_text(cnr_a.content, encoding="utf-8")

    # Static upstream contract execution against same-page controlled fixtures
    sp_dir = FIXTURES_DIR / "novel_site_same_page"
    contract_exec = _validate_and_execute_code_novel_reader_contract(
        json.loads(cnr_a.content),
        keyword="星海",
        search_html=(sp_dir / "search.html").read_text(encoding="utf-8"),
        catalog_html=(sp_dir / "book_and_toc.html").read_text(encoding="utf-8"),
        chapter_html=(sp_dir / "chapter1.html").read_text(encoding="utf-8"),
        search_url="https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7",
        catalog_url="https://fixture.example.test/book/2001.html",
        chapter_url="https://fixture.example.test/book/2001/ch-1.html",
    )
    assert contract_exec["bookTitle"] == "轨道回声"
    assert contract_exec["chapterTitle"] == "第一章 静止轨道"
    assert contract_exec["chapterLength"] >= 80

    # Incompatible Case 1: Separate TOC page (detail.tocUrl present) -> blocks export with fieldPath="detail.tocUrl"
    sep_toc_raw = json.loads(json.dumps(same_page_raw))
    sep_toc_raw["detail"]["tocUrl"] = {"selector": "a.toc-entry", "extract": "attr", "attr": "href", "scope": "document"}
    sep_spec = validate_source(sep_toc_raw).spec
    assert sep_spec is not None
    chk_sep = cnr.check(sep_spec, "0.7.4")
    assert not chk_sep.ok
    assert any(d.code == "ADAPTER_SEPARATE_TOC_UNSUPPORTED" and d.fieldPath == "detail.tocUrl" for d in chk_sep.diagnostics)
    with pytest.raises(AdapterExportError):
        cnr.export(sep_spec, "0.7.4")

    # Incompatible Case 2: Custom link attributes (data-href / data-url) -> field-level diagnostics & blocked
    custom_attr_raw = json.loads(json.dumps(same_page_raw))
    custom_attr_raw["search"]["bookUrl"]["attr"] = "data-href"
    custom_attr_raw["toc"]["chapterUrl"]["attr"] = "data-url"
    custom_attr_spec = validate_source(custom_attr_raw).spec
    assert custom_attr_spec is not None
    chk_attr = cnr.check(custom_attr_spec, "0.7.4")
    assert not chk_attr.ok
    attr_paths = {d.fieldPath for d in chk_attr.diagnostics if d.code == "ADAPTER_CUSTOM_ATTR_UNSUPPORTED"}
    assert "search.bookUrl.attr" in attr_paths
    assert "toc.chapterUrl.attr" in attr_paths
    with pytest.raises(AdapterExportError):
        cnr.export(custom_attr_spec, "0.7.4")

    # Incompatible Case 3: Missing content.title -> blocked with fieldPath="content.title"
    no_title_raw = json.loads(json.dumps(same_page_raw))
    del no_title_raw["content"]["title"]
    no_title_spec = validate_source(no_title_raw).spec
    assert no_title_spec is not None
    chk_no_title = cnr.check(no_title_spec, "0.7.4")
    assert not chk_no_title.ok
    assert any(d.code == "ADAPTER_REQUIRED_FIELD_MISSING" and d.fieldPath == "content.title" for d in chk_no_title.diagnostics)
    with pytest.raises(AdapterExportError):
        cnr.export(no_title_spec, "0.7.4")

    # Incompatible Case 4: Split TOC title and chapterUrl selectors -> blocked
    split_toc_raw = json.loads(json.dumps(same_page_raw))
    split_toc_raw["toc"] = {
        "listSelector": "#chapter-list > li",
        "title": {"selector": "span.ch-name", "extract": "text", "scope": "item"},
        "chapterUrl": {"selector": "a.ch-link", "extract": "attr", "attr": "href", "scope": "item"},
    }
    split_spec = validate_source(split_toc_raw).spec
    assert split_spec is not None
    chk_split = cnr.check(split_spec, "0.7.4")
    assert not chk_split.ok
    assert any(d.code == "ADAPTER_SPLIT_TOC_SELECTOR_UNSUPPORTED" for d in chk_split.diagnostics)

    # Incompatible Case 5: Non-domain baseUrl (e.g. IP address) -> blocked with fieldPath="baseUrl"
    ip_raw = json.loads(json.dumps(same_page_raw))
    ip_raw["baseUrl"] = "https://127.0.0.1"
    ip_raw["search"]["urlTemplate"] = "https://127.0.0.1/search?q={keyword}"
    ip_spec = validate_source(ip_raw).spec
    assert ip_spec is not None
    chk_ip = cnr.check(ip_spec, "0.7.4")
    assert not chk_ip.ok
    assert any(d.code == "ADAPTER_UNSUPPORTED_DOMAIN" and d.fieldPath == "baseUrl" for d in chk_ip.diagnostics)

    # Syntax gating regression: default css_v1 rejects unflagged XPath/JSONPath/Regex/:has();
    # capabilities reflect verified adapter support (Legado 3: css_v1+xpath+jsonpath+regex_post; CNR: css_v1 only).
    caps_by_id = {cap.id: cap for cap in registry.list_capabilities()}
    assert caps_by_id["legado-3"].selectors == ["css_v1", "xpath", "jsonpath", "regex_post"]
    assert caps_by_id["code-novel-reader"].selectors == ["css_v1"]
    for bad_sel in ("//div[@class='book']", "$.data.books[*]", "regex:ch-\\d+", "div:has(a)"):
        bad_raw = json.loads(json.dumps(same_page_raw))
        bad_raw["search"]["listSelector"] = bad_sel
        val = validate_source(bad_raw)
        assert not val.valid
        assert any(d.category == "selector" and d.fieldPath == "search.listSelector" for d in val.diagnostics)


@pytest.mark.asyncio
async def test_p2_04_adapter_http_endpoints_and_legacy_migration_open_test_export(tmp_path: Path) -> None:
    same_page_raw = _load_json(FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json")
    sp_dir = FIXTURES_DIR / "novel_site_same_page"

    # 1. Test upgrading legacy_v0001_sample.db -> head (0004) and opening via API
    data_dir_legacy = tmp_path / "legacy-v1-data"
    db_dir = data_dir_legacy / "db"
    db_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(FIXTURES_DIR / "db" / "legacy_v0001_sample.db", db_dir / "studio.db")

    port1 = find_free_port()
    app1 = create_app(EngineConfig(host="127.0.0.1", port=port1, data_dir=data_dir_legacy))
    base1 = f"http://127.0.0.1:{port1}"

    with run_uvicorn_server(app1, host="127.0.0.1", port=port1):
        inspector = inspect(app1.state.db_engine)
        assert {"jobs", "job_events"}.issubset(set(inspector.get_table_names()))

        async with httpx.AsyncClient(base_url=base1) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base1})
            headers = {"Origin": base1, "Authorization": f"Bearer {sess.json()['token']}"}

            # Open migrated legacy v1 project -> inspect -> export to Legado
            detail = await client.get("/api/v1/projects/proj-legacy-1", headers=headers)
            assert detail.status_code == 200
            assert detail.json()["project"]["name"] == "Legacy Novel Project"

            exp_legado = await client.post(
                "/api/v1/sources/src-legacy-1/export",
                headers=headers,
                json={"versionId": "rs-legacy-1", "adapterId": "legado-3", "targetVersion": "3.26101819"},
            )
            assert exp_legado.status_code == 200

            # Check incompatibility on legacy project (which has detail.tocUrl) for code-novel-reader
            chk_http = await client.post(
                "/api/v1/adapters/code-novel-reader/check",
                headers=headers,
                json={"sourceId": "src-legacy-1", "versionId": "rs-legacy-1", "targetVersion": "0.7.4"},
            )
            assert chk_http.status_code == 200
            assert chk_http.json()["ok"] is False
            assert any(d["code"] == "ADAPTER_SEPARATE_TOC_UNSUPPORTED" for d in chk_http.json()["diagnostics"])

            exp_blocked = await client.post(
                "/api/v1/sources/src-legacy-1/export",
                headers=headers,
                json={"versionId": "rs-legacy-1", "adapterId": "code-novel-reader", "targetVersion": "0.7.4"},
            )
            assert exp_blocked.status_code == 422
            assert exp_blocked.json()["error"]["code"] == "ADAPTER_SEPARATE_TOC_UNSUPPORTED"

    # 2. Construct a P1 (0003) database with a full same-page project + 4 snapshots on disk,
    #    then boot P2 app (auto-migrates 0003 -> 0004), open, chain-test, and export BOTH formats!
    data_dir_p1 = tmp_path / "p1-upgrade-data"
    p1_db = data_dir_p1 / "db" / "studio.db"
    p1_snaps = data_dir_p1 / "snapshots"
    p1_db.parent.mkdir(parents=True, exist_ok=True)
    command.upgrade(_alembic_cfg(p1_db), "0003_p1_novel_mvp")

    p1_engine = create_sqlite_engine(p1_db)
    P1Session = create_session_factory(p1_engine)
    shared_url = "https://fixture.example.test/book/2001.html"
    p1_src_uuid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    with P1Session() as s:
        s.add(Project(id="proj-p1-1", name="Migrated SamePage Novel", kind="novel", revision=5))
        s.flush()
        s.execute(
            text(
                "INSERT INTO websites (id, project_id, base_url, fetch_strategy, created_at) "
                "VALUES (:id, :project_id, :base_url, :fetch_strategy, CURRENT_TIMESTAMP)"
            ),
            {
                "id": "site-p1-1",
                "project_id": "proj-p1-1",
                "base_url": "https://fixture.example.test",
                "fetch_strategy": "http",
            },
        )
        src_spec = json.loads(json.dumps(same_page_raw))
        src_spec["id"] = p1_src_uuid
        s.add(
            SourceModel(
                id=p1_src_uuid,
                project_id="proj-p1-1",
                website_id="site-p1-1",
                current_version_id="rs-p1-1",
                draft_spec_json=json.dumps(src_spec, ensure_ascii=False),
                draft_samples_json="{}",
            )
        )
        s.add(
            RuleSet(
                id="rs-p1-1",
                source_id=p1_src_uuid,
                version=1,
                schema_version=1,
                spec_json=json.dumps(src_spec, ensure_ascii=False),
                origin="manual",
            )
        )
        draft_map = {}
        for st, url, fname in (
            ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
            ("detail", shared_url, "book_and_toc.html"),
            ("toc", shared_url, "book_and_toc.html"),
            ("content", "https://fixture.example.test/book/2001/ch-1.html", "chapter1.html"),
        ):
            raw_bytes = (sp_dir / fname).read_bytes()
            rel = f"site-p1-1/{st}.html"
            _, digest, sz = write_snapshot_atomic(p1_snaps, rel, raw_bytes)
            snap_id = f"snap-p1-{st}"
            s.execute(
                text(
                    "INSERT INTO page_snapshots "
                    "(id, website_id, stage, status, rel_path, sha256, byte_size, encoding, page_url, input_kind, captured_at) "
                    "VALUES (:id, :website_id, :stage, :status, :rel_path, :sha256, :byte_size, :encoding, :page_url, :input_kind, CURRENT_TIMESTAMP)"
                ),
                {
                    "id": snap_id,
                    "website_id": "site-p1-1",
                    "stage": st,
                    "status": "captured",
                    "rel_path": rel,
                    "sha256": digest,
                    "byte_size": sz,
                    "encoding": "utf-8",
                    "page_url": url,
                    "input_kind": "manual",
                },
            )
            s.flush()
            s.add(RuleSetSample(rule_set_id="rs-p1-1", stage=st, snapshot_id=snap_id))
            draft_map[st] = snap_id
        s.get(SourceModel, p1_src_uuid).draft_samples_json = json.dumps(draft_map)
        s.commit()
    p1_engine.dispose()

    port2 = find_free_port()
    app2 = create_app(EngineConfig(host="127.0.0.1", port=port2, data_dir=data_dir_p1))
    base2 = f"http://127.0.0.1:{port2}"
    with run_uvicorn_server(app2, host="127.0.0.1", port=port2):
        async with httpx.AsyncClient(base_url=base2) as client2:
            sess2 = await client2.post("/api/v1/system/local-session", headers={"Origin": base2})
            headers2 = {"Origin": base2, "Authorization": f"Bearer {sess2.json()['token']}"}

            reopened = await client2.get("/api/v1/projects/proj-p1-1", headers=headers2)
            assert reopened.status_code == 200

            chain = await client2.post(
                "/api/v1/tests/runs",
                headers=headers2,
                json={"projectId": "proj-p1-1", "ruleSetId": "rs-p1-1", "keyword": "星海"},
            )
            assert chain.status_code == 200, chain.text
            assert chain.json()["ok"] is True

            exp_leg = await client2.post(
                f"/api/v1/sources/{p1_src_uuid}/export",
                headers=headers2,
                json={"versionId": "rs-p1-1", "adapterId": "legado-3", "targetVersion": "3.26101819"},
            )
            assert exp_leg.status_code == 200

            exp_cnr = await client2.post(
                f"/api/v1/sources/{p1_src_uuid}/export",
                headers=headers2,
                json={"versionId": "rs-p1-1", "adapterId": "code-novel-reader", "targetVersion": "0.7.4"},
            )
            assert exp_cnr.status_code == 200
            cnr_json = json.loads(exp_cnr.json()["content"])
            assert cnr_json["domains"] == ["fixture.example.test"]
            assert cnr_json["chapter"]["titleSelector"] == "#chapter .chapter-heading"


def test_p2_04_multi_link_toc_item_blocking_and_semantic_parity() -> None:
    same_page_raw = _load_json(FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json")
    sp_dir = FIXTURES_DIR / "novel_site_same_page"
    catalog_url = "https://fixture.example.test/book/2001.html"
    multi_link_catalog_html = (
        "<!doctype html><html><body>"
        "<section id='book-detail'><h1 class='detail-title'>轨道回声</h1>"
        "<div class='detail-author'>作者：<span>陈昼</span></div></section>"
        "<ul id='chapter-list'>"
        "<li><a class='chapter-link' href='/book/2001/ch-1.html'>第一章 静止轨道</a>"
        "<a class='note-link' href='/book/2001/note-1.html'>作者感言一</a></li>"
        "<li><a class='chapter-link' href='/book/2001/ch-2.html'>第二章 蓝移脉冲</a>"
        "<a class='note-link' href='/book/2001/note-2.html'>作者感言二</a></li>"
        "</ul></body></html>"
    )

    cnr = CodeNovelReaderAdapter()
    legado = Legado3Adapter()

    # Case A: scope="item" where each <li> has 2 <a> elements (chapter-link + note-link).
    # Studio picks 1st <a> per <li> (2 chapters), whereas combined "#chapter-list > li a" in
    # Code Novel Reader expands all 4 <a> nodes! Adapter must block with field-level diagnostics.
    item_scope_raw = json.loads(json.dumps(same_page_raw))
    item_scope_raw["toc"] = {
        "listSelector": "#chapter-list > li",
        "title": {"selector": "a", "extract": "text", "scope": "item"},
        "chapterUrl": {"selector": "a", "extract": "attr", "attr": "href", "scope": "item"},
    }
    item_scope_spec = validate_source(item_scope_raw).spec
    assert item_scope_spec is not None
    studio_item_toc = runner.test_stage(
        item_scope_spec,
        "toc",
        runner.PageSample(pageUrl=catalog_url, stage="toc", inputKind="memory", html=multi_link_catalog_html),
    )
    assert len(studio_item_toc.extracted) == 2

    chk_item = cnr.check(item_scope_spec, "0.7.4")
    assert not chk_item.ok
    item_diag_paths = {d.fieldPath for d in chk_item.diagnostics if d.code == "ADAPTER_ITEM_SCOPE_TOC_UNSUPPORTED"}
    assert "toc.title.scope" in item_diag_paths
    assert "toc.chapterUrl.scope" in item_diag_paths
    with pytest.raises(AdapterExportError):
        cnr.export(item_scope_spec, "0.7.4")

    # Case B: scope="self" with container listSelector "#chapter-list > li" also expands descendant anchors in target.
    container_self_raw = json.loads(json.dumps(same_page_raw))
    container_self_raw["toc"] = {
        "listSelector": "#chapter-list > li",
        "title": {"extract": "text", "scope": "self"},
        "chapterUrl": {"extract": "attr", "attr": "href", "scope": "self"},
    }
    container_self_spec = validate_source(container_self_raw).spec
    assert container_self_spec is not None
    chk_container = cnr.check(container_self_spec, "0.7.4")
    assert not chk_container.ok
    assert any(
        d.code == "ADAPTER_TOC_ANCHOR_SELECTOR_REQUIRED" and d.fieldPath == "toc.listSelector"
        for d in chk_container.diagnostics
    )
    with pytest.raises(AdapterExportError):
        cnr.export(container_self_spec, "0.7.4")

    # Case C: Explicit anchor selector "#chapter-list > li > a.chapter-link" + scope="self"
    # preserves exact chapter names, count (2), order, and URLs across Studio & pinned Code Novel Reader.
    exact_anchor_raw = json.loads(json.dumps(same_page_raw))
    exact_anchor_raw["toc"] = {
        "listSelector": "#chapter-list > li > a.chapter-link",
        "title": {"extract": "text", "scope": "self"},
        "chapterUrl": {"extract": "attr", "attr": "href", "scope": "self"},
    }
    exact_spec = validate_source(exact_anchor_raw).spec
    assert exact_spec is not None
    assert cnr.check(exact_spec, "0.7.4").ok is True
    assert legado.check(exact_spec, "3.26101819").ok is True

    cnr_exported = json.loads(cnr.export(exact_spec, "0.7.4").content)
    assert cnr_exported["catalog"]["chapterSelector"] == "#chapter-list > li > a.chapter-link"

    studio_toc = runner.test_stage(
        exact_spec,
        "toc",
        runner.PageSample(pageUrl=catalog_url, stage="toc", inputKind="memory", html=multi_link_catalog_html),
    )
    assert studio_toc.ok is True
    studio_chapters = [{"title": item["title"], "url": item["chapterUrl"]} for item in studio_toc.extracted]

    target_exec = _validate_and_execute_code_novel_reader_contract(
        cnr_exported,
        keyword="星海",
        search_html=(sp_dir / "search.html").read_text(encoding="utf-8"),
        catalog_html=multi_link_catalog_html,
        chapter_html=(sp_dir / "chapter1.html").read_text(encoding="utf-8"),
        search_url="https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7",
        catalog_url=catalog_url,
        chapter_url="https://fixture.example.test/book/2001/ch-1.html",
    )
    assert len(target_exec["chapters"]) == 2
    assert target_exec["chapters"] == studio_chapters
