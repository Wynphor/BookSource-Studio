"""P2-02: Debug workbench (HTML DOM tree, field hit preview, historical version binding, and version compare)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from local_engine.config import EngineConfig
from local_engine.main import create_app
from tests.helpers import FIXTURES_DIR, find_free_port, run_uvicorn_server


@pytest.mark.asyncio
async def test_p2_02_dom_tree_stage_debug_version_binding_and_compare(tmp_path: Path) -> None:
    novel_dir = FIXTURES_DIR / "novel_site"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))

    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "debug-data"))
    base = f"http://127.0.0.1:{port}"

    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=base) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            proj = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "Debug Inspector Novel", "baseUrl": "https://fixture.example.test", "initialSpec": valid_spec},
            )
            assert proj.status_code == 201
            pid = proj.json()["project"]["projectId"]
            wid = proj.json()["project"]["websiteId"]
            sid = proj.json()["project"]["sourceId"]
            rev = proj.json()["project"]["revision"]

            snap_ids: dict[str, str] = {}
            for st, url, fname in (
                ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
                ("detail", "https://fixture.example.test/book/1001.html", "detail.html"),
                ("toc", "https://fixture.example.test/book/1001/toc.html", "toc.html"),
                ("content", "https://fixture.example.test/book/1001/ch-1.html", "chapter1.html"),
            ):
                cap = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={
                        "stage": st,
                        "mode": "manual",
                        "pageUrl": url,
                        "html": (novel_dir / fname).read_text(encoding="utf-8"),
                        "expectedRevision": rev,
                    },
                )
                assert cap.status_code == 200
                rev = cap.json()["projectRevision"]
                snap_ids[st] = cap.json()["snapshot"]["snapshotId"]

            # 1. DOM tree endpoint returns sanitized node hierarchy + cssPath + no onerror/script execution attrs
            xss_cap = await client.post(
                f"/api/v1/websites/{wid}/capture",
                headers=headers,
                json={
                    "stage": "content",
                    "mode": "manual",
                    "pageUrl": "https://fixture.example.test/book/1001/ch-1.html",
                    "html": (novel_dir / "xss_payload.html").read_text(encoding="utf-8"),
                    "expectedRevision": rev,
                },
            )
            assert xss_cap.status_code == 200
            rev = xss_cap.json()["projectRevision"]
            xss_snap_id = xss_cap.json()["snapshot"]["snapshotId"]

            tree_resp = await client.get(f"/api/v1/snapshots/{xss_snap_id}/dom-tree", headers=headers)
            assert tree_resp.status_code == 200
            tree_data = tree_resp.json()
            assert tree_data["totalElements"] >= 4
            assert tree_data["root"]["tag"] == "body"

            def _collect_attr_keys(node: dict) -> list[str]:
                keys = list((node.get("attrs") or {}).keys())
                for ch in node.get("children") or []:
                    keys.extend(_collect_attr_keys(ch))
                return keys

            all_attr_keys = _collect_attr_keys(tree_data["root"])
            assert all(not k.lower().startswith("on") for k in all_attr_keys), f"Event handler attrs leaked: {all_attr_keys}"

            # Restore normal chapter1 snapshot and save v1
            cap_c1 = await client.post(
                f"/api/v1/websites/{wid}/capture",
                headers=headers,
                json={
                    "stage": "content",
                    "mode": "manual",
                    "pageUrl": "https://fixture.example.test/book/1001/ch-1.html",
                    "html": (novel_dir / "chapter1.html").read_text(encoding="utf-8"),
                    "expectedRevision": rev,
                },
            )
            assert cap_c1.status_code == 200
            rev = cap_c1.json()["projectRevision"]
            v1_content_snap_id = cap_c1.json()["snapshot"]["snapshotId"]

            v1 = await client.post(
                f"/api/v1/sources/{sid}/versions",
                headers=headers,
                json={"expectedRevision": rev, "origin": "manual"},
            )
            assert v1.status_code == 201
            v1_id = v1.json()["versionId"]
            rev += 1

            # 2. Single-stage debug on draft with failing selector reports fieldPath, matchedPaths, and failureReason
            broken_spec = json.loads(json.dumps(valid_spec))
            broken_spec["id"] = sid
            broken_spec["detail"]["title"]["selector"] = "#nonexistent-title"
            dbg_fail = await client.post(
                f"/api/v1/projects/{pid}/debug/stage",
                headers=headers,
                json={"stage": "detail", "spec": broken_spec},
            )
            assert dbg_fail.status_code == 200
            fail_data = dbg_fail.json()
            assert fail_data["ok"] is False
            assert fail_data["targetKind"] == "draft"
            assert fail_data["snapshot"]["snapshotId"] == snap_ids["detail"]
            title_hit = [h for h in fail_data["fieldHits"] if h["fieldPath"] == "detail.title"][0]
            assert title_hit["status"] == "error"
            assert title_hit["matchedCount"] == 0
            assert "MISSING_REQUIRED_FIELD" in title_hit["failureReason"]
            assert any("detail.title" in line for line in fail_data["failureSummary"])

            # 3. Modify draft spec & replace content snapshot, save v2
            edited_spec = json.loads(json.dumps(valid_spec))
            edited_spec["id"] = sid
            edited_spec["name"] = "Debug Inspector Novel v2"
            edited_spec["content"]["title"] = {"selector": "h1.chapter-heading", "extract": "text", "scope": "document"}
            patch = await client.patch(
                f"/api/v1/projects/{pid}",
                headers=headers,
                json={"expectedRevision": rev, "name": "Debug Inspector Novel v2", "draftSpec": edited_spec},
            )
            assert patch.status_code == 200
            rev = patch.json()["project"]["revision"]

            new_ch_html = (
                "<!doctype html><html><body><article id='chapter'>"
                "<h1 class='chapter-heading'>新版第一章标题</h1>"
                "<div id='chapter-content'><p>新版正文内容足够清晰。</p></div>"
                "</article></body></html>"
            )
            cap_c2 = await client.post(
                f"/api/v1/websites/{wid}/capture",
                headers=headers,
                json={
                    "stage": "content",
                    "mode": "manual",
                    "pageUrl": "https://fixture.example.test/book/1001/ch-1.html",
                    "html": new_ch_html,
                    "expectedRevision": rev,
                },
            )
            assert cap_c2.status_code == 200
            v2_content_snap_id = cap_c2.json()["snapshot"]["snapshotId"]
            rev = cap_c2.json()["projectRevision"]

            v2 = await client.post(
                f"/api/v1/sources/{sid}/versions",
                headers=headers,
                json={"expectedRevision": rev, "expectedParentVersionId": v1_id, "origin": "manual"},
            )
            assert v2.status_code == 201
            v2_id = v2.json()["versionId"]

            # Historical version v1 debug MUST use v1 bound snapshot & v1 spec, and forbid overrides
            dbg_v1 = await client.post(
                f"/api/v1/projects/{pid}/debug/stage",
                headers=headers,
                json={"stage": "content", "ruleSetId": v1_id},
            )
            assert dbg_v1.status_code == 200
            v1_dbg_data = dbg_v1.json()
            assert v1_dbg_data["targetKind"] == "version"
            assert v1_dbg_data["targetVersionNumber"] == 1
            assert v1_dbg_data["snapshot"]["snapshotId"] == v1_content_snap_id
            body_hit = [h for h in v1_dbg_data["fieldHits"] if h["fieldPath"] == "content.body"][0]
            assert body_hit["status"] == "matched"
            assert "木卫二监听站" in body_hit["sampleValues"][0]
            assert any("chapter-content" in p for p in body_hit["matchedPaths"])

            override_attempt = await client.post(
                f"/api/v1/projects/{pid}/debug/stage",
                headers=headers,
                json={"stage": "content", "ruleSetId": v1_id, "snapshotId": v2_content_snap_id},
            )
            assert override_attempt.status_code == 422
            assert override_attempt.json()["error"]["code"] == "IMMUTABLE_VERSION_BINDING"

            # 4. Compare v1 vs v2 and v1 vs draft
            cmp_resp = await client.get(
                f"/api/v1/sources/{sid}/versions/compare",
                headers=headers,
                params={"left": v1_id, "right": v2_id},
            )
            assert cmp_resp.status_code == 200
            cmp_data = cmp_resp.json()
            assert cmp_data["leftLabel"] == "正式版本 v1"
            assert cmp_data["rightLabel"] == "正式版本 v2"
            assert any(d["fieldPath"] == "content.title.selector" and d["changeType"] == "modified" for d in cmp_data["specDiff"])
            content_sample_diff = [s for s in cmp_data["sampleDiff"] if s["stage"] == "content"][0]
            assert content_sample_diff["changeType"] == "modified"
            assert content_sample_diff["left"]["snapshotId"] == v1_content_snap_id
            assert content_sample_diff["right"]["snapshotId"] == v2_content_snap_id
