"""Cloud-05: Roadmap Item 4 Batch 1 cross-origin POST+GBK, request/redirect evidence, Worker replay, re-export & legacy compat."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select

from cloud_api.config import CloudConfig
from cloud_api.db.models import CloudPageSnapshot
from cloud_api.main import create_cloud_app
from cloud_api.schemas import CreateCloudSnapshotRequest
from cloud_api.sqlite_exporter import export_sqlite_to_package
from cloud_api.worker import CloudWorker
from local_engine.db.models import (
    ContentPageAlias,
    PageSnapshot,
    Project,
    RuleSet,
    RuleSetSample,
    SnapshotRequestEvidence,
    SourceModel,
    Website,
)
from local_engine.db.session import (
    create_session_factory as create_sqlite_session_factory,
    create_sqlite_engine,
    run_migrations as run_sqlite_migrations,
    write_snapshot_atomic,
)
from tests.helpers import FIXTURES_DIR


def _create_cross_origin_post_gbk_sqlite_fixture(
    tmp_path: Path,
    *,
    subdir: str = "local-batch1",
    keyword_body_bytes: bytes = b"searchkey=%D0%C7%BA%A3&type=articlename",
    observed_redirects: list[dict] | None = None,
) -> tuple[Path, Path, dict, str]:
    db_path = tmp_path / subdir / "db" / "studio.db"
    snaps_dir = tmp_path / subdir / "snapshots"
    run_sqlite_migrations(db_path)
    engine = create_sqlite_engine(db_path)
    sf = create_sqlite_session_factory(engine)

    spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json").read_text(encoding="utf-8"))
    spec["name"] = "云端跨站POST-GBK小说站"
    spec["baseUrl"] = "https://book.example.test"
    spec["responseCharset"] = "gbk"
    spec["search"]["method"] = "POST"
    spec["search"]["charset"] = "gbk"
    spec["search"]["responseCharset"] = "gbk"
    spec["search"]["allowedOrigin"] = "https://search.example.test"
    spec["search"]["urlTemplate"] = "https://search.example.test/modules/article/search.php"
    spec["search"]["formFields"] = [
        {"name": "searchkey", "value": "{keyword}"},
        {"name": "type", "value": "articlename"},
    ]

    search_html = (
        "<!doctype html><html><head><meta charset='gbk'></head><body>"
        "<div id='search-results'><div class='book-card'>"
        "<h2 class='book-title'><a class='book-link' href='/book/2001.html'>轨道回声</a></h2>"
        "<span class='book-author'>陈昼</span>"
        "</div></div></body></html>"
    )
    sp_dir = FIXTURES_DIR / "novel_site_same_page"
    book_and_toc_html = (sp_dir / "book_and_toc.html").read_text(encoding="utf-8")
    chapter1_html = (sp_dir / "chapter1.html").read_text(encoding="utf-8")

    body_sha = hashlib.sha256(keyword_body_bytes).hexdigest()
    now = datetime.now(timezone.utc)
    pid, wid, sid, rs1 = f"{subdir}-proj", f"{subdir}-site", f"{subdir}-src", f"{subdir}-rs-v1"
    with sf() as sqs:
        sqs.add(Project(id=pid, name=spec["name"], kind="novel", revision=1, created_at=now, updated_at=now))
        sqs.add(Website(id=wid, project_id=pid, base_url=spec["baseUrl"], fetch_strategy="http", created_at=now))
        sqs.add(
            SourceModel(
                id=sid,
                project_id=pid,
                website_id=wid,
                current_version_id=rs1,
                draft_spec_json=json.dumps(spec, ensure_ascii=False),
                draft_samples_json="{}",
                draft_updated_at=now,
                created_at=now,
            )
        )
        sqs.flush()
        sqs.add(
            RuleSet(
                id=rs1,
                source_id=sid,
                version=1,
                schema_version=1,
                spec_json=json.dumps(spec, ensure_ascii=False),
                parent_version_id=None,
                origin="manual",
                created_at=now,
            )
        )
        sqs.flush()

        stage_rows = (
            ("search", search_html, "https://book.example.test/search-landed"),
            ("detail", book_and_toc_html, "https://book.example.test/book/2001.html"),
            ("toc", book_and_toc_html, "https://book.example.test/book/2001.html"),
            ("content", chapter1_html, "https://book.example.test/book/2001/ch-1.html"),
        )
        for st, html_text, purl in stage_rows:
            rel = f"{pid}/{st}.html"
            _, sha, bsz = write_snapshot_atomic(snaps_dir, rel, html_text.encode("utf-8"))
            sn_id = f"{subdir}-snap-{st}"
            sqs.add(
                PageSnapshot(
                    id=sn_id,
                    website_id=wid,
                    stage=st,
                    status="captured",
                    rel_path=rel,
                    sha256=sha,
                    byte_size=bsz,
                    encoding="utf-8",
                    page_url=purl,
                    input_kind="http",
                    captured_at=now,
                )
            )
            sqs.flush()
            sqs.add(RuleSetSample(rule_set_id=rs1, stage=st, snapshot_id=sn_id))

        sqs.add(
            ContentPageAlias(
                snapshot_id=f"{subdir}-snap-search",
                requested_url="https://search.example.test/modules/article/search.php",
            )
        )
        sqs.add(
            SnapshotRequestEvidence(
                snapshot_id=f"{subdir}-snap-search",
                request_method="POST",
                request_body_sha256=body_sha,
                observed_redirects_json=(
                    json.dumps(observed_redirects, ensure_ascii=False)
                    if observed_redirects is not None
                    else None
                ),
            )
        )
        sqs.commit()
    engine.dispose()
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
    return db_path, snaps_dir, spec, body_sha


@pytest.mark.asyncio
async def test_cloud_05_cross_origin_post_gbk_import_worker_export_reexport_and_legacy_compat(
    tmp_path: Path, cloud_database_url: str
) -> None:
    redir_303 = [
        {
            "fromOrigin": "https://search.example.test",
            "toOrigin": "https://book.example.test",
            "status": 303,
            "fromMethod": "POST",
            "toMethod": "GET",
            "bodyPreserved": False,
        }
    ]
    sqlite_db, snaps_dir, expected_spec, expected_body_sha = _create_cross_origin_post_gbk_sqlite_fixture(
        tmp_path,
        subdir="local-b1-303",
        keyword_body_bytes=b"searchkey=%D0%C7%BA%A3&type=articlename",  # "星海" in GBK
        observed_redirects=redir_303,
    )
    app = create_cloud_app(
        CloudConfig(
            database_url=cloud_database_url,
            storage_dir=tmp_path / "cloud-batch1-storage",
            signing_secret="cloud-05-batch1-secret",
            worker_lease_seconds=20,
        )
    )
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://cloud.test") as client:
            await client.post(
                "/api/v1/auth/register",
                json={"username": "b1_cloud_user", "password": "StrongPassword!9"},
            )
            login = await client.post(
                "/api/v1/auth/login",
                json={"username": "b1_cloud_user", "password": "StrongPassword!9"},
            )
            headers = {"Authorization": f"Bearer {login.json()['token']}"}

            async def _import_sqlite(db_file: Path, sn_dir: Path) -> tuple[dict, dict]:
                pkg_obj, _meta = export_sqlite_to_package(
                    sqlite_path=db_file,
                    snapshots_dir=sn_dir,
                    include_samples=True,
                )
                pkg_d = pkg_obj.model_dump(mode="json")
                up_r = await client.post("/api/v1/import/uploads", headers=headers, json={"package": pkg_d})
                assert up_r.status_code == 201, up_r.text
                up_id = up_r.json()["uploadId"]
                prev_r = await client.post("/api/v1/import/package/preview", headers=headers, json={"uploadId": up_id})
                assert prev_r.status_code == 200, prev_r.text
                conf_r = await client.post(
                    "/api/v1/import/package/confirm",
                    headers=headers,
                    json={"uploadId": up_id, "previewToken": prev_r.json()["previewToken"]},
                )
                assert conf_r.status_code == 201, conf_r.text
                return pkg_d, conf_r.json()["project"]

            # 1. SQLite -> ProjectPackageV1 preserves requestedUrl, requestMethod, requestBodySha256 & observedRedirects
            pkg_dict, proj_detail = await _import_sqlite(sqlite_db, snaps_dir)
            search_sample_entry = next(s for s in pkg_dict["samples"] if s["stage"] == "search")
            assert search_sample_entry["pageUrl"] == "https://book.example.test/search-landed"
            assert search_sample_entry["requestedUrl"] == "https://search.example.test/modules/article/search.php"
            assert search_sample_entry["requestMethod"] == "POST"
            assert search_sample_entry["requestBodySha256"] == expected_body_sha
            assert search_sample_entry["observedRedirects"] == redir_303

            pid = proj_detail["project"]["projectId"]
            wid = proj_detail["project"]["websiteId"]
            sid = proj_detail["project"]["sourceId"]
            rs_id = proj_detail["project"]["currentVersionId"]
            assert rs_id is not None

            # Verify direct snapshot creation allows search.allowedOrigin for search, rejects for detail
            snap_ok = await client.post(
                f"/api/v1/websites/{wid}/snapshots",
                headers=headers,
                json={
                    "stage": "search",
                    "pageUrl": "https://search.example.test/modules/article/search.php",
                    "html": "<html><body><div id='search-results'></div></body></html>",
                },
            )
            assert snap_ok.status_code == 201, snap_ok.text
            snap_bad = await client.post(
                f"/api/v1/websites/{wid}/snapshots",
                headers=headers,
                json={
                    "stage": "detail",
                    "pageUrl": "https://search.example.test/book/2001.html",
                    "html": "<html><body>detail on search origin</body></html>",
                },
            )
            assert snap_bad.status_code == 422

            worker = CloudWorker(
                session_factory=app.state.session_factory,
                storage=app.state.storage,
                worker_id="worker-b1",
            )

            # 2a. Cloud Worker replay with captured keyword "星海" -> PASSES!
            j_pass = await client.post(
                "/api/v1/tests/jobs",
                headers=headers,
                json={
                    "sourceId": sid,
                    "ruleSetId": rs_id,
                    "keyword": "星海",
                    "assertions": {
                        "expectedBookTitle": "轨道回声",
                        "expectedFirstChapterTitle": "第一章 静止轨道",
                        "expectedContentSnippet": "规律的短脉冲",
                    },
                    "idempotencyKey": "b1-cloud-chain-pass",
                },
            )
            assert j_pass.status_code == 202, j_pass.text
            assert worker.run_once() == "SUCCEEDED"
            j_pass_done = (await client.get(f"/api/v1/jobs/{j_pass.json()['jobId']}", headers=headers)).json()
            assert j_pass_done["status"] == "SUCCEEDED"
            run_dto = (
                await client.get(f"/api/v1/tests/runs/{j_pass_done['result']['testRunId']}", headers=headers)
            ).json()
            assert run_dto["ok"] is True
            assert run_dto["stages"]["search"]["ok"] is True
            assert run_dto["stages"]["detail"]["extracted"]["title"] == "轨道回声"
            assert run_dto["stages"]["toc"]["extracted"][0]["title"] == "第一章 静止轨道"
            assert "规律的短脉冲" in run_dto["stages"]["content"]["extracted"]["body"]

            # 2b. Cloud Worker replay with mismatched keyword "灯塔" -> FAILS with SEARCH_REQUEST_BODY_MISMATCH (search.formFields)!
            j_fail = await client.post(
                "/api/v1/tests/jobs",
                headers=headers,
                json={
                    "sourceId": sid,
                    "ruleSetId": rs_id,
                    "keyword": "灯塔",
                    "idempotencyKey": "b1-cloud-chain-mismatch",
                },
            )
            assert j_fail.status_code == 202, j_fail.text
            assert worker.run_once() == "SUCCEEDED"
            j_fail_done = (await client.get(f"/api/v1/jobs/{j_fail.json()['jobId']}", headers=headers)).json()
            run_mismatch = (
                await client.get(f"/api/v1/tests/runs/{j_fail_done['result']['testRunId']}", headers=headers)
            ).json()
            assert run_mismatch["ok"] is False
            assert any(
                d["code"] == "SEARCH_REQUEST_BODY_MISMATCH" and d["fieldPath"] == "search.formFields"
                for d in run_mismatch["diagnostics"]
            ), run_mismatch["diagnostics"]

            # 3. Cloud adapter check & export on cross-origin 303->GET:
            #    - Code Novel Reader PASSES with OBSERVED_REDIRECTS_VERIFIED & exports cleanly
            #    - Legado 3 BLOCKS with ADAPTER_LEGADO_POST_FORM_UNSUPPORTED (fieldPath=search.method)
            chk_cnr = await client.post(
                "/api/v1/adapters/code-novel-reader/check",
                headers=headers,
                json={"spec": expected_spec, "targetVersion": "0.7.4", "ruleSetId": rs_id},
            )
            assert chk_cnr.status_code == 200 and chk_cnr.json()["ok"] is True, chk_cnr.text
            assert chk_cnr.json()["verificationScope"] == "OBSERVED_REDIRECTS_VERIFIED"

            exp_cnr = await client.post(
                f"/api/v1/sources/{sid}/export",
                headers=headers,
                json={"ruleSetId": rs_id, "adapterId": "code-novel-reader", "targetVersion": "0.7.4"},
            )
            assert exp_cnr.status_code == 200, exp_cnr.text
            exported_cnr = json.loads(exp_cnr.json()["content"])
            assert exported_cnr["domains"] == ["book.example.test", "search.example.test"]
            assert exported_cnr["search"]["method"] == "POST"
            assert exported_cnr["search"]["charset"] == "gbk"
            assert exported_cnr["search"]["form"] == {"searchkey": "{keyword}", "type": "articlename"}

            chk_leg = await client.post(
                "/api/v1/adapters/legado-3/check",
                headers=headers,
                json={"spec": expected_spec, "targetVersion": "3.26101819", "ruleSetId": rs_id},
            )
            assert chk_leg.status_code == 200 and chk_leg.json()["ok"] is False
            assert any(
                d["code"] == "ADAPTER_LEGADO_POST_FORM_UNSUPPORTED" and d["fieldPath"] == "search.method"
                for d in chk_leg.json()["diagnostics"]
            )
            exp_leg = await client.post(
                f"/api/v1/sources/{sid}/export",
                headers=headers,
                json={"ruleSetId": rs_id, "adapterId": "legado-3", "targetVersion": "3.26101819"},
            )
            assert exp_leg.status_code == 422

            # 4. Cloud package re-export preserves requestedUrl, requestMethod, requestBodySha256, observedRedirects & search.*
            re_exp = await client.post(
                f"/api/v1/projects/{pid}/package/export",
                headers=headers,
                json={"includeSamples": True},
            )
            assert re_exp.status_code == 200, re_exp.text
            re_pkg = re_exp.json()
            re_search_sample = next(
                s for s in re_pkg["samples"] if s["stage"] == "search" and s.get("requestMethod") == "POST"
            )
            assert re_search_sample["pageUrl"] == "https://book.example.test/search-landed"
            assert re_search_sample["requestedUrl"] == "https://search.example.test/modules/article/search.php"
            assert re_search_sample["requestMethod"] == "POST"
            assert re_search_sample["requestBodySha256"] == expected_body_sha
            assert re_search_sample["observedRedirects"] == redir_303
            re_spec = re_pkg["versions"][0]["spec"]
            assert re_spec["responseCharset"] == "gbk"
            assert re_spec["search"]["method"] == "POST"
            assert re_spec["search"]["charset"] == "gbk"
            assert re_spec["search"]["responseCharset"] == "gbk"
            assert re_spec["search"]["allowedOrigin"] == "https://search.example.test"

            # 5. Cloud check_adapter & export_rule_version redirect evidence matrix for Code Novel Reader:
            #    (a) cross-origin 307 & 308 preserving POST -> BLOCKED (ADAPTER_CNR_CROSS_ORIGIN_POST_REDIRECT_UNSUPPORTED)
            for status_code in (307, 308):
                db_bad, sn_bad, sp_bad, _ = _create_cross_origin_post_gbk_sqlite_fixture(
                    tmp_path,
                    subdir=f"local-b1-cross-{status_code}",
                    observed_redirects=[
                        {
                            "fromOrigin": "https://search.example.test",
                            "toOrigin": "https://book.example.test",
                            "status": status_code,
                            "fromMethod": "POST",
                            "toMethod": "POST",
                            "bodyPreserved": True,
                        }
                    ],
                )
                _, proj_bad = await _import_sqlite(db_bad, sn_bad)
                bad_sid = proj_bad["project"]["sourceId"]
                bad_rs = proj_bad["project"]["currentVersionId"]

                chk_bad = await client.post(
                    "/api/v1/adapters/code-novel-reader/check",
                    headers=headers,
                    json={"spec": sp_bad, "targetVersion": "0.7.4", "ruleSetId": bad_rs},
                )
                assert chk_bad.status_code == 200 and chk_bad.json()["ok"] is False
                assert chk_bad.json()["verificationScope"] == "OBSERVED_REDIRECTS_VERIFIED"
                assert any(
                    d["code"] == "ADAPTER_CNR_CROSS_ORIGIN_POST_REDIRECT_UNSUPPORTED"
                    and d["fieldPath"] == "search.urlTemplate"
                    for d in chk_bad.json()["diagnostics"]
                )
                exp_bad = await client.post(
                    f"/api/v1/sources/{bad_sid}/export",
                    headers=headers,
                    json={"ruleSetId": bad_rs, "adapterId": "code-novel-reader", "targetVersion": "0.7.4"},
                )
                assert exp_bad.status_code == 422

            #    (b) same-origin 307 preserving POST -> ALLOWED (OBSERVED_REDIRECTS_VERIFIED)
            db_same, sn_same, sp_same, _ = _create_cross_origin_post_gbk_sqlite_fixture(
                tmp_path,
                subdir="local-b1-same-307",
                observed_redirects=[
                    {
                        "fromOrigin": "https://search.example.test",
                        "toOrigin": "https://search.example.test",
                        "status": 307,
                        "fromMethod": "POST",
                        "toMethod": "POST",
                        "bodyPreserved": True,
                    }
                ],
            )
            _, proj_same = await _import_sqlite(db_same, sn_same)
            same_sid = proj_same["project"]["sourceId"]
            same_rs = proj_same["project"]["currentVersionId"]
            chk_same = await client.post(
                "/api/v1/adapters/code-novel-reader/check",
                headers=headers,
                json={"spec": sp_same, "targetVersion": "0.7.4", "ruleSetId": same_rs},
            )
            assert chk_same.status_code == 200 and chk_same.json()["ok"] is True
            assert chk_same.json()["verificationScope"] == "OBSERVED_REDIRECTS_VERIFIED"
            exp_same = await client.post(
                f"/api/v1/sources/{same_sid}/export",
                headers=headers,
                json={"ruleSetId": same_rs, "adapterId": "code-novel-reader", "targetVersion": "0.7.4"},
            )
            assert exp_same.status_code == 200

            #    (c) missing redirect evidence (observedRedirects=None) -> STATIC_RULE_ONLY_REDIRECT_UNVERIFIED + warning
            db_unv, sn_unv, sp_unv, _ = _create_cross_origin_post_gbk_sqlite_fixture(
                tmp_path,
                subdir="local-b1-unverified",
                observed_redirects=None,
            )
            _, proj_unv = await _import_sqlite(db_unv, sn_unv)
            unv_rs = proj_unv["project"]["currentVersionId"]
            chk_unv = await client.post(
                "/api/v1/adapters/code-novel-reader/check",
                headers=headers,
                json={"spec": sp_unv, "targetVersion": "0.7.4", "ruleSetId": unv_rs},
            )
            assert chk_unv.status_code == 200 and chk_unv.json()["ok"] is True
            assert chk_unv.json()["verificationScope"] == "STATIC_RULE_ONLY_REDIRECT_UNVERIFIED"
            assert any(
                d["code"] == "ADAPTER_CNR_POST_REDIRECT_UNVERIFIED" and d["fieldPath"] == "search.urlTemplate"
                for d in chk_unv.json()["diagnostics"]
            )

            # 6. Backward compatibility: legacy ProjectPackageV1 omitting requestMethod/requestBodySha256/observedRedirects/requestedUrl
            legacy_spec = json.loads(
                (FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json").read_text(encoding="utf-8")
            )
            legacy_db = tmp_path / "legacy-sqlite" / "studio.db"
            legacy_snaps = tmp_path / "legacy-sqlite" / "snapshots"
            run_sqlite_migrations(legacy_db)
            l_eng = create_sqlite_engine(legacy_db)
            l_sf = create_sqlite_session_factory(l_eng)
            sp_dir = FIXTURES_DIR / "novel_site_same_page"
            now = datetime.now(timezone.utc)
            with l_sf() as sqs:
                sqs.add(Project(id="leg-p1", name="旧版兼容包", kind="novel", revision=1, created_at=now, updated_at=now))
                sqs.add(Website(id="leg-w1", project_id="leg-p1", base_url="https://fixture.example.test", fetch_strategy="http", created_at=now))
                sqs.add(
                    SourceModel(
                        id="leg-s1",
                        project_id="leg-p1",
                        website_id="leg-w1",
                        current_version_id="leg-rs1",
                        draft_spec_json=json.dumps(legacy_spec, ensure_ascii=False),
                        draft_samples_json="{}",
                        draft_updated_at=now,
                        created_at=now,
                    )
                )
                sqs.flush()
                sqs.add(
                    RuleSet(
                        id="leg-rs1",
                        source_id="leg-s1",
                        version=1,
                        schema_version=1,
                        spec_json=json.dumps(legacy_spec, ensure_ascii=False),
                        parent_version_id=None,
                        origin="manual",
                        created_at=now,
                    )
                )
                sqs.flush()
                for st, fname, purl in (
                    ("search", "search.html", "https://fixture.example.test/search?q=%E8%BD%A8%E9%81%93"),
                    ("detail", "book_and_toc.html", "https://fixture.example.test/book/2001.html"),
                    ("toc", "book_and_toc.html", "https://fixture.example.test/book/2001.html"),
                    ("content", "chapter1.html", "https://fixture.example.test/book/2001/ch-1.html"),
                ):
                    rel = f"leg-p1/{st}.html"
                    _, sha, bsz = write_snapshot_atomic(legacy_snaps, rel, (sp_dir / fname).read_bytes())
                    sn_id = f"leg-snap-{st}"
                    sqs.add(
                        PageSnapshot(
                            id=sn_id,
                            website_id="leg-w1",
                            stage=st,
                            status="captured",
                            rel_path=rel,
                            sha256=sha,
                            byte_size=bsz,
                            encoding="utf-8",
                            page_url=purl,
                            input_kind="fixture",
                            captured_at=now,
                        )
                    )
                    sqs.flush()
                    sqs.add(RuleSetSample(rule_set_id="leg-rs1", stage=st, snapshot_id=sn_id))
                sqs.commit()
            l_eng.dispose()

            leg_pkg_obj, _ = export_sqlite_to_package(
                sqlite_path=legacy_db,
                snapshots_dir=legacy_snaps,
                include_samples=True,
            )
            leg_pkg = leg_pkg_obj.model_dump(mode="json")
            for sample_item in leg_pkg["samples"]:
                sample_item.pop("requestedUrl", None)
                sample_item.pop("requestMethod", None)
                sample_item.pop("requestBodySha256", None)
                sample_item.pop("observedRedirects", None)

            up_leg = await client.post("/api/v1/import/uploads", headers=headers, json={"package": leg_pkg})
            assert up_leg.status_code == 201, up_leg.text
            leg_up_id = up_leg.json()["uploadId"]
            prev_leg = await client.post("/api/v1/import/package/preview", headers=headers, json={"uploadId": leg_up_id})
            assert prev_leg.status_code == 200, prev_leg.text
            conf_leg = await client.post(
                "/api/v1/import/package/confirm",
                headers=headers,
                json={"uploadId": leg_up_id, "previewToken": prev_leg.json()["previewToken"]},
            )
            assert conf_leg.status_code == 201, conf_leg.text
            leg_proj = conf_leg.json()["project"]
            leg_sid = leg_proj["project"]["sourceId"]
            leg_rs = leg_proj["project"]["currentVersionId"]

            j_leg = await client.post(
                "/api/v1/tests/jobs",
                headers=headers,
                json={
                    "sourceId": leg_sid,
                    "ruleSetId": leg_rs,
                    "keyword": "轨道",
                    "idempotencyKey": "b1-legacy-compat-1",
                },
            )
            assert j_leg.status_code == 202, j_leg.text
            assert worker.run_once() == "SUCCEEDED"
            j_leg_done = (await client.get(f"/api/v1/jobs/{j_leg.json()['jobId']}", headers=headers)).json()
            assert j_leg_done["status"] == "SUCCEEDED"
            leg_run = (
                await client.get(f"/api/v1/tests/runs/{j_leg_done['result']['testRunId']}", headers=headers)
            ).json()
            assert leg_run["ok"] is True
    finally:
        app.state.engine.dispose()


@pytest.mark.asyncio
async def test_cloud_05_create_snapshot_validates_observed_redirects_before_storage_write(
    tmp_path: Path,
    cloud_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage_dir = tmp_path / "cloud-snap-evidence-storage"
    app = create_cloud_app(
        CloudConfig(
            database_url=cloud_database_url,
            storage_dir=storage_dir,
            signing_secret="cloud-05-snap-ev-secret",
        )
    )
    try:
        def count_snapshots() -> int:
            with app.state.session_factory() as s:
                return int(s.execute(select(func.count()).select_from(CloudPageSnapshot)).scalar_one())

        def count_storage_files() -> int:
            if not storage_dir.exists():
                return 0
            return sum(1 for p in storage_dir.rglob("*") if p.is_file())

        put_calls = 0
        orig_put_bytes = app.state.storage.put_bytes

        def tracked_put_bytes(*args, **kwargs):
            nonlocal put_calls
            put_calls += 1
            return orig_put_bytes(*args, **kwargs)

        monkeypatch.setattr(app.state.storage, "put_bytes", tracked_put_bytes)

        assert count_snapshots() == 0
        assert count_storage_files() == 0

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://cloud.test") as client:
            reg = await client.post(
                "/api/v1/auth/register",
                json={"username": "snap_ev_user", "password": "StrongPassword!9"},
            )
            assert reg.status_code == 201, reg.text
            owner_id = reg.json()["userId"]
            login = await client.post(
                "/api/v1/auth/login",
                json={"username": "snap_ev_user", "password": "StrongPassword!9"},
            )
            assert login.status_code == 200, login.text
            headers = {"Authorization": f"Bearer {login.json()['token']}"}

            spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json").read_text(encoding="utf-8"))
            spec["baseUrl"] = "https://book.example.test"
            spec["search"]["allowedOrigin"] = "https://search.example.test"
            spec["search"]["urlTemplate"] = "https://search.example.test/post_search.php"
            proj_r = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={
                    "name": "云端快照跳转证据原子性测试",
                    "baseUrl": "https://book.example.test",
                    "initialSpec": spec,
                },
            )
            assert proj_r.status_code == 201, proj_r.text
            wid = proj_r.json()["project"]["websiteId"]

            # 1. Invalid observedRedirects + repeated rejections: 422 INVALID_OBSERVED_REDIRECTS, 0 DB rows, 0 files written
            invalid_cases = (
                [
                    {
                        "fromOrigin": "https://search.example.test",
                        "toOrigin": "https://book.example.test",
                        "status": 200,
                        "fromMethod": "POST",
                        "toMethod": "GET",
                        "bodyPreserved": False,
                    }
                ],
                [
                    {
                        "fromOrigin": "ftp://search.example.test",
                        "toOrigin": "https://book.example.test",
                        "status": 303,
                        "fromMethod": "POST",
                        "toMethod": "GET",
                        "bodyPreserved": False,
                    }
                ],
                [
                    {
                        "fromOrigin": "https://search.example.test",
                        "toOrigin": "https://book.example.test",
                        "status": 303,
                        "fromMethod": "POST",
                        "toMethod": "PUT",
                        "bodyPreserved": False,
                    }
                ],
                [
                    {
                        "fromOrigin": "https://search.example.test",
                        "toOrigin": "https://book.example.test",
                        "status": 303,
                        "fromMethod": "POST",
                        "toMethod": "GET",
                        "bodyPreserved": "yes",
                    }
                ],
            )
            for bad_redirects in invalid_cases:
                bad_r = await client.post(
                    f"/api/v1/websites/{wid}/snapshots",
                    headers=headers,
                    json={
                        "stage": "search",
                        "pageUrl": "https://search.example.test/post_search.php",
                        "html": "<html><body>invalid redirects must not touch storage</body></html>",
                        "observedRedirects": bad_redirects,
                    },
                )
                assert bad_r.status_code == 422, bad_r.text
                err = bad_r.json()["error"]
                assert err["code"] == "INVALID_OBSERVED_REDIRECTS"
                assert err["fieldPath"] == "observedRedirects"
                assert count_snapshots() == 0
                assert count_storage_files() == 0
                assert put_calls == 0

            # 2. Valid request with observedRedirects -> normalized origin-only & persisted
            req_body_sha_upper = ("AB" * 32)
            valid_html = "<html><body><div id='search-results'>ok</div></body></html>"
            ok_r = await client.post(
                f"/api/v1/websites/{wid}/snapshots",
                headers=headers,
                json={
                    "stage": "search",
                    "pageUrl": "https://book.example.test/search-landed",
                    "requestedUrl": "https://search.example.test/post_search.php",
                    "html": valid_html,
                    "requestMethod": "POST",
                    "requestBodySha256": req_body_sha_upper,
                    "observedRedirects": [
                        {
                            "fromOrigin": "https://search.example.test/post?token=secret#frag",
                            "toOrigin": "https://book.example.test/search-landed?x=1",
                            "status": 303,
                            "fromMethod": "post",
                            "toMethod": "get",
                            "bodyPreserved": False,
                        }
                    ],
                },
            )
            assert ok_r.status_code == 201, ok_r.text
            ok_snap = ok_r.json()
            expected_norm_redirects = [
                {
                    "fromOrigin": "https://search.example.test",
                    "toOrigin": "https://book.example.test",
                    "status": 303,
                    "fromMethod": "POST",
                    "toMethod": "GET",
                    "bodyPreserved": False,
                }
            ]
            assert ok_snap["observedRedirects"] == expected_norm_redirects
            assert ok_snap["requestMethod"] == "POST"
            assert ok_snap["requestBodySha256"] == req_body_sha_upper.lower()
            assert count_snapshots() == 1
            assert count_storage_files() == 1
            assert put_calls == 1

            get_ok = await client.get(f"/api/v1/snapshots/{ok_snap['snapshotId']}", headers=headers)
            assert get_ok.status_code == 200, get_ok.text
            assert get_ok.json()["html"] == valid_html
            assert get_ok.json()["snapshot"]["observedRedirects"] == expected_norm_redirects

            # Also accept explicit empty observedRedirects=[] (verified 0 redirects)
            zero_r = await client.post(
                f"/api/v1/websites/{wid}/snapshots",
                headers=headers,
                json={
                    "stage": "search",
                    "pageUrl": "https://search.example.test/post_search.php",
                    "html": "<html><body>zero redirects</body></html>",
                    "observedRedirects": [],
                },
            )
            assert zero_r.status_code == 201, zero_r.text
            assert zero_r.json()["observedRedirects"] == []
            assert count_snapshots() == 2
            assert count_storage_files() == 2
            assert put_calls == 2

            # 3. Legacy request omitting evidence -> succeeds with None evidence fields
            leg_html = "<html><body>legacy detail snapshot</body></html>"
            leg_r = await client.post(
                f"/api/v1/websites/{wid}/snapshots",
                headers=headers,
                json={
                    "stage": "detail",
                    "pageUrl": "https://book.example.test/book/2001.html",
                    "html": leg_html,
                },
            )
            assert leg_r.status_code == 201, leg_r.text
            leg_snap = leg_r.json()
            assert leg_snap["observedRedirects"] is None
            assert leg_snap["requestMethod"] is None
            assert leg_snap["requestBodySha256"] is None
            assert leg_snap["requestedUrl"] is None
            assert count_snapshots() == 3
            assert count_storage_files() == 3
            assert put_calls == 3

            get_leg = await client.get(f"/api/v1/snapshots/{leg_snap['snapshotId']}", headers=headers)
            assert get_leg.status_code == 200, get_leg.text
            assert get_leg.json()["html"] == leg_html
            assert get_leg.json()["snapshot"]["observedRedirects"] is None

        # 4. Post-write DB commit failure -> rolls back & deletes written object file (no orphan)
        rows_before = count_snapshots()
        files_before = count_storage_files()
        puts_before = put_calls
        orig_sf = app.state.cloud_service._session_factory

        class _FailingCommitSession:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, exc_type, exc, tb):
                return self._inner.__exit__(exc_type, exc, tb)

            def commit(self):
                raise RuntimeError("simulated pg commit failure")

            def __getattr__(self, name):
                return getattr(self._inner, name)

        def failing_session_factory():
            return _FailingCommitSession(orig_sf())

        monkeypatch.setattr(app.state.cloud_service, "_session_factory", failing_session_factory)
        with pytest.raises(RuntimeError, match="simulated pg commit failure"):
            app.state.cloud_service.create_snapshot(
                owner_id,
                wid,
                CreateCloudSnapshotRequest(
                    stage="search",
                    pageUrl="https://search.example.test/post_search.php",
                    html="<html><body>should rollback and delete object</body></html>",
                    observedRedirects=[],
                ),
            )
        monkeypatch.setattr(app.state.cloud_service, "_session_factory", orig_sf)

        assert put_calls == puts_before + 1
        assert count_snapshots() == rows_before
        assert count_storage_files() == files_before
    finally:
        app.state.engine.dispose()
