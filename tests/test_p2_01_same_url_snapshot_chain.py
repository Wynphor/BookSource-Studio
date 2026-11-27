"""P2-01: Same-URL snapshot chain linking, link continuity verification, and draft/version snapshot binding."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import httpx
import pytest

import core.runner as runner
from core.runner import ChainAssertions, PageSample
from core.source_spec import validate_source
from local_engine.config import EngineConfig
from local_engine.main import create_app
from tests.helpers import FIXTURES_DIR, REPO_ROOT, find_free_port, run_uvicorn_server

SAME_URL_REPORT_ARTIFACT = REPO_ROOT / "tests" / "artifacts" / "p2_same_url_chain_report.json"


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_p2_01_same_url_stage_runner_distinguishes_html_and_checks_links() -> None:
    same_page_spec = validate_source(_load_json(FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json")).spec
    assert same_page_spec is not None

    sp_dir = FIXTURES_DIR / "novel_site_same_page"
    shared_url = "https://fixture.example.test/book/2001.html"

    # Intentionally split detail HTML (no #chapter-list) and toc HTML (no #book-detail) at the EXACT SAME URL
    detail_only_html = (
        "<!doctype html><html><body>"
        "<section id='book-detail'><h1 class='detail-title'>轨道回声</h1>"
        "<div class='detail-author'>作者：<span>陈昼</span></div></section>"
        "</body></html>"
    )
    toc_only_html = (
        "<!doctype html><html><body>"
        "<ul id='chapter-list'><li><a href='/book/2001/ch-1.html'>第一章 静止轨道</a></li>"
        "<li><a href='/book/2001/ch-2.html'>第二章 蓝移脉冲</a></li></ul>"
        "</body></html>"
    )
    assert hashlib.sha256(detail_only_html.encode()).hexdigest() != hashlib.sha256(toc_only_html.encode()).hexdigest()

    samples_by_stage = {
        "search": PageSample(
            pageUrl="https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7",
            stage="search",
            html=(sp_dir / "search.html").read_text(encoding="utf-8"),
        ),
        "detail": PageSample(pageUrl=shared_url, stage="detail", html=detail_only_html),
        "toc": PageSample(pageUrl=shared_url, stage="toc", html=toc_only_html),
        "content": PageSample(
            pageUrl="https://fixture.example.test/book/2001/ch-1.html",
            stage="content",
            html=(sp_dir / "chapter1.html").read_text(encoding="utf-8"),
        ),
    }

    res = runner.test_chain_by_stage(
        same_page_spec,
        samples_by_stage,
        keyword="星海",
        assertions=ChainAssertions(
            expectedBookTitle="轨道回声",
            expectedDetailUrl=shared_url,
            expectedTocUrl=shared_url,
            expectedFirstChapterTitle="第一章 静止轨道",
            expectedFirstChapterUrl="https://fixture.example.test/book/2001/ch-1.html",
            expectedContentSnippet="近地轨道维修舱",
        ),
    )
    assert res.ok, res.diagnostics
    assert res.stages["detail"].sampleSummary["sha256"] != res.stages["toc"].sampleSummary["sha256"]
    assert res.stages["detail"].extracted["resolvedTocUrl"] == shared_url

    # Link continuity check: mismatched next-stage sample URL must fail with BROKEN_CHAIN_LINK
    bad_toc_url = dict(samples_by_stage)
    bad_toc_url["toc"] = PageSample(
        pageUrl="https://fixture.example.test/book/9999.html",
        stage="toc",
        html=toc_only_html,
    )
    broken = runner.test_chain_by_stage(same_page_spec, bad_toc_url, keyword="星海")
    assert not broken.ok
    assert any(d.code == "BROKEN_CHAIN_LINK" and d.fieldPath == "detail" for d in broken.diagnostics)

    bad_chapter_url = dict(samples_by_stage)
    bad_chapter_url["content"] = PageSample(
        pageUrl="https://fixture.example.test/book/2001/ch-999.html",
        stage="content",
        html=samples_by_stage["content"].html,
    )
    broken_ch = runner.test_chain_by_stage(same_page_spec, bad_chapter_url, keyword="星海")
    assert not broken_ch.ok
    assert any(d.code == "BROKEN_CHAIN_LINK" and d.fieldPath == "toc.chapterUrl" for d in broken_ch.diagnostics)


@pytest.mark.asyncio
async def test_p2_01_same_url_draft_and_version_chain_api_and_different_url_regression(tmp_path: Path) -> None:
    sp_dir = FIXTURES_DIR / "novel_site_same_page"
    novel_dir = FIXTURES_DIR / "novel_site"
    same_page_spec = _load_json(FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json")
    diff_url_spec = _load_json(FIXTURES_DIR / "specs" / "valid_novel_v1.json")

    shared_url = "https://fixture.example.test/book/2001.html"
    detail_html_v1 = (
        "<!doctype html><html><body>"
        "<section id='book-detail'><h1 class='detail-title'>轨道回声 v1</h1>"
        "<div class='detail-author'>作者：<span>陈昼</span></div></section>"
        "</body></html>"
    )
    toc_html_v1 = (
        "<!doctype html><html><body>"
        "<ul id='chapter-list'><li><a href='/book/2001/ch-1.html'>第一章 静止轨道 v1</a></li></ul>"
        "</body></html>"
    )
    detail_html_v2 = (
        "<!doctype html><html><body>"
        "<section id='book-detail'><h1 class='detail-title'>轨道回声 v2</h1>"
        "<div class='detail-author'>作者：<span>陈昼</span></div></section>"
        "</body></html>"
    )
    toc_html_v2 = (
        "<!doctype html><html><body>"
        "<ul id='chapter-list'><li><a href='/book/2001/ch-1.html'>第一章 静止轨道 v2</a></li>"
        "<li><a href='/book/2001/ch-2.html'>第二章 蓝移脉冲 v2</a></li></ul>"
        "</body></html>"
    )

    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "same-url-data"))
    base = f"http://127.0.0.1:{port}"

    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=base) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            # 1. Same-URL detail & toc project
            created = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "Same URL Novel", "baseUrl": "https://fixture.example.test", "initialSpec": same_page_spec},
            )
            assert created.status_code == 201
            pid = created.json()["project"]["projectId"]
            wid = created.json()["project"]["websiteId"]
            sid = created.json()["project"]["sourceId"]
            rev = created.json()["project"]["revision"]

            v1_snap_ids: dict[str, str] = {}
            v1_shas: dict[str, str] = {}
            for st, url, html in (
                ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", (sp_dir / "search.html").read_text(encoding="utf-8")),
                ("detail", shared_url, detail_html_v1),
                ("toc", shared_url, toc_html_v1),
                ("content", "https://fixture.example.test/book/2001/ch-1.html", (sp_dir / "chapter1.html").read_text(encoding="utf-8")),
            ):
                cap = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={"stage": st, "mode": "manual", "pageUrl": url, "html": html, "expectedRevision": rev},
                )
                assert cap.status_code == 200, cap.text
                rev = cap.json()["projectRevision"]
                v1_snap_ids[st] = cap.json()["snapshot"]["snapshotId"]
                v1_shas[st] = cap.json()["snapshot"]["sha256"]

            assert v1_snap_ids["detail"] != v1_snap_ids["toc"]
            assert v1_shas["detail"] != v1_shas["toc"]

            # Run draft chain test on same-URL snapshots
            draft_run_1 = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={
                    "projectId": pid,
                    "keyword": "星海",
                    "assertions": {
                        "expectedBookTitle": "轨道回声 v1",
                        "expectedDetailUrl": shared_url,
                        "expectedTocUrl": shared_url,
                        "expectedFirstChapterTitle": "第一章 静止轨道 v1",
                    },
                },
            )
            assert draft_run_1.status_code == 200, draft_run_1.text
            r1 = draft_run_1.json()
            assert r1["ok"] is True
            assert r1["stageSnapshotIds"]["detail"] == v1_snap_ids["detail"]
            assert r1["stageSnapshotIds"]["toc"] == v1_snap_ids["toc"]
            assert r1["stages"]["detail"]["sampleSummary"]["sha256"] == v1_shas["detail"]
            assert r1["stages"]["toc"]["sampleSummary"]["sha256"] == v1_shas["toc"]

            # Save formal version v1
            v1_resp = await client.post(
                f"/api/v1/sources/{sid}/versions",
                headers=headers,
                json={"expectedRevision": rev, "origin": "manual"},
            )
            assert v1_resp.status_code == 201
            v1_id = v1_resp.json()["versionId"]
            rev += 1

            # Replace draft's detail and toc snapshots with NEW HTML at the SAME URL
            v2_snap_ids = dict(v1_snap_ids)
            v2_shas = dict(v1_shas)
            for st, html in (("detail", detail_html_v2), ("toc", toc_html_v2)):
                cap2 = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={"stage": st, "mode": "manual", "pageUrl": shared_url, "html": html, "expectedRevision": rev},
                )
                assert cap2.status_code == 200
                rev = cap2.json()["projectRevision"]
                v2_snap_ids[st] = cap2.json()["snapshot"]["snapshotId"]
                v2_shas[st] = cap2.json()["snapshot"]["sha256"]

            # Run formal version v1 -> MUST still read v1 bound snapshots
            v1_run = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": pid, "ruleSetId": v1_id, "keyword": "星海"},
            )
            assert v1_run.status_code == 200, v1_run.text
            v1_data = v1_run.json()
            assert v1_data["ok"] is True
            assert v1_data["targetKind"] == "version"
            assert v1_data["stages"]["detail"]["snapshotId"] == v1_snap_ids["detail"]
            assert v1_data["stages"]["toc"]["snapshotId"] == v1_snap_ids["toc"]
            assert v1_data["stages"]["detail"]["sampleSummary"]["sha256"] == v1_shas["detail"]
            assert v1_data["stages"]["toc"]["sampleSummary"]["sha256"] == v1_shas["toc"]
            assert v1_data["stages"]["detail"]["extracted"]["title"] == "轨道回声 v1"
            assert v1_data["stages"]["toc"]["extracted"][0]["title"] == "第一章 静止轨道 v1"

            # Run draft -> MUST read new v2 snapshots
            draft_run_2 = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": pid, "keyword": "星海"},
            )
            assert draft_run_2.status_code == 200, draft_run_2.text
            d2_data = draft_run_2.json()
            assert d2_data["ok"] is True
            assert d2_data["targetKind"] == "draft"
            assert d2_data["stages"]["detail"]["snapshotId"] == v2_snap_ids["detail"]
            assert d2_data["stages"]["toc"]["snapshotId"] == v2_snap_ids["toc"]
            assert d2_data["stages"]["detail"]["sampleSummary"]["sha256"] == v2_shas["detail"]
            assert d2_data["stages"]["toc"]["sampleSummary"]["sha256"] == v2_shas["toc"]
            assert d2_data["stages"]["detail"]["extracted"]["title"] == "轨道回声 v2"
            assert len(d2_data["stages"]["toc"]["extracted"]) == 2

            # 2. Different-URL regression check (detail.html != toc.html)
            proj_diff = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "Different URL Novel", "baseUrl": "https://fixture.example.test", "initialSpec": diff_url_spec},
            )
            assert proj_diff.status_code == 201
            dpid = proj_diff.json()["project"]["projectId"]
            dwid = proj_diff.json()["project"]["websiteId"]
            drev = proj_diff.json()["project"]["revision"]
            for st, url, fname in (
                ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
                ("detail", "https://fixture.example.test/book/1001.html", "detail.html"),
                ("toc", "https://fixture.example.test/book/1001/toc.html", "toc.html"),
                ("content", "https://fixture.example.test/book/1001/ch-1.html", "chapter1.html"),
            ):
                cap_d = await client.post(
                    f"/api/v1/websites/{dwid}/capture",
                    headers=headers,
                    json={
                        "stage": st,
                        "mode": "manual",
                        "pageUrl": url,
                        "html": (novel_dir / fname).read_text(encoding="utf-8"),
                        "expectedRevision": drev,
                    },
                )
                assert cap_d.status_code == 200
                drev = cap_d.json()["projectRevision"]
            diff_run = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": dpid, "keyword": "星海"},
            )
            assert diff_run.status_code == 200 and diff_run.json()["ok"] is True

            SAME_URL_REPORT_ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
            SAME_URL_REPORT_ARTIFACT.write_text(
                json.dumps(
                    {
                        "sharedPageUrl": shared_url,
                        "version1Run": v1_data,
                        "draftUpdatedRun": d2_data,
                        "differentUrlRegressionOk": diff_run.json()["ok"],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
