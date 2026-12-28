"""Cloud-06: Roadmap Item 4 Batch 2 hybrid XPath/JSONPath/Regex SQLite import, Worker replay, adapter gates & re-export."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from cloud_api.config import CloudConfig
from cloud_api.db.models import CloudPageSnapshot
from cloud_api.main import create_cloud_app
from cloud_api.sqlite_exporter import export_sqlite_to_package
from cloud_api.worker import CloudWorker
from core.source_spec import canonical_spec_sha256, validate_source
from local_engine.db.models import (
    PageSnapshot,
    Project,
    RuleSet,
    RuleSetSample,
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
from tests.test_roadmap4_batch2_xpath_jsonpath_regex import (
    _build_hybrid_batch2_spec,
    _hybrid_stage_samples,
)


def _create_hybrid_batch2_sqlite_fixture(tmp_path: Path) -> tuple[Path, Path, dict]:
    db_path = tmp_path / "local-b2-pg" / "db" / "studio.db"
    snaps_dir = tmp_path / "local-b2-pg" / "snapshots"
    run_sqlite_migrations(db_path)
    engine = create_sqlite_engine(db_path)
    sf = create_sqlite_session_factory(engine)

    spec = _build_hybrid_batch2_spec("https://fixture.example.test")
    samples = _hybrid_stage_samples("https://fixture.example.test")
    now = datetime.now(timezone.utc)
    pid, wid, sid, rs1 = "b2-pg-proj", "b2-pg-site", "b2-pg-src", "b2-pg-rs-v1"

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
                origin="manual",
                created_at=now,
            )
        )
        sqs.flush()
        for st in ("search", "detail", "toc", "content"):
            ps = samples[st]
            ext = "json" if ps.sampleFormat == "json" else "html"
            rel = f"{wid}/{st}.{ext}"
            _, sha, bsz = write_snapshot_atomic(snaps_dir, rel, ps.html.encode("utf-8"))
            sn_id = f"b2-snap-{st}"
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
                    sample_format=ps.sampleFormat,
                    page_url=ps.pageUrl,
                    input_kind="fixture",
                    captured_at=now,
                )
            )
            sqs.flush()
            sqs.add(RuleSetSample(rule_set_id=rs1, stage=st, snapshot_id=sn_id))
        sqs.commit()
    engine.dispose()
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
    return db_path, snaps_dir, spec


@pytest.mark.asyncio
async def test_cloud_06_hybrid_xpath_jsonpath_regex_import_worker_export_and_reexport(
    tmp_path: Path, cloud_database_url: str
) -> None:
    sqlite_db, snaps_dir, expected_spec = _create_hybrid_batch2_sqlite_fixture(tmp_path)
    pkg, exp_meta = export_sqlite_to_package(sqlite_path=sqlite_db, snapshots_dir=snaps_dir, include_samples=True)
    assert exp_meta["sourceSchemaRevision"] == "0014_snapshot_retention"
    search_entry = next(s for s in pkg.samples if s.stage == "search")
    assert search_entry.sampleFormat == "json"

    app = create_cloud_app(
        CloudConfig(
            database_url=cloud_database_url,
            storage_dir=tmp_path / "cloud-storage",
            signing_secret="cloud-06-secret-key-for-batch2",
            worker_lease_seconds=20,
        )
    )
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://cloud.local") as client:
            reg = await client.post(
                "/api/v1/auth/register",
                json={"username": "b2_cloud_user", "password": "StrongPassword!123"},
            )
            assert reg.status_code in (200, 201), reg.text
            login = await client.post(
                "/api/v1/auth/login",
                json={"username": "b2_cloud_user", "password": "StrongPassword!123"},
            )
            assert login.status_code == 200, login.text
            headers = {"Authorization": f"Bearer {login.json()['token']}"}

            # 1. Preview & Confirm import of hybrid Batch 2 project package
            pkg_dict = pkg.model_dump(mode="json")
            up = await client.post("/api/v1/import/uploads", headers=headers, json={"package": pkg_dict})
            assert up.status_code == 201, up.text
            upload_id = up.json()["uploadId"]

            prev = await client.post(
                "/api/v1/import/package/preview",
                headers=headers,
                json={"uploadId": upload_id},
            )
            assert prev.status_code == 200, prev.text
            assert prev.json()["previewToken"]
            assert prev.json()["alreadyImported"] is False

            conf = await client.post(
                "/api/v1/import/package/confirm",
                headers=headers,
                json={
                    "uploadId": upload_id,
                    "previewToken": prev.json()["previewToken"],
                },
            )
            assert conf.status_code == 201, conf.text
            proj_detail = conf.json()["project"]
            proj_id = proj_detail["project"]["projectId"]
            sid = proj_detail["project"]["sourceId"]
            v1_id = proj_detail["project"]["currentVersionId"]
            assert v1_id is not None

            with app.state.session_factory() as session:
                snaps = (
                    session.execute(select(CloudPageSnapshot).where(CloudPageSnapshot.project_id == proj_id))
                    .scalars()
                    .all()
                )
                by_stage = {s.stage: s.sample_format for s in snaps}
                assert by_stage["search"] == "json"
                assert by_stage["detail"] == "html"

            # 2. Enqueue & run Cloud Worker replay on v1
            worker = CloudWorker(
                session_factory=app.state.session_factory,
                storage=app.state.storage,
                worker_id="cloud-06-worker",
            )
            job_resp = await client.post(
                "/api/v1/tests/jobs",
                headers=headers,
                json={"sourceId": sid, "ruleSetId": v1_id, "keyword": "星海", "idempotencyKey": "b2-cloud-chain-1"},
            )
            assert job_resp.status_code == 202, job_resp.text
            job_id = job_resp.json()["jobId"]

            assert worker.run_once() == "SUCCEEDED"
            job_done = (await client.get(f"/api/v1/jobs/{job_id}", headers=headers)).json()
            assert job_done["status"] == "SUCCEEDED", job_done
            run_dto = (
                await client.get(f"/api/v1/tests/runs/{job_done['result']['testRunId']}", headers=headers)
            ).json()
            assert run_dto["ok"] is True
            assert run_dto["stages"]["search"]["sampleSummary"]["sampleFormat"] == "json"
            assert run_dto["stages"]["search"]["extracted"][0]["title"] == "星海归途"
            assert run_dto["stages"]["detail"]["extracted"]["title"] == "星海归途"
            assert run_dto["stages"]["toc"]["extracted"][0]["title"] == "第1章 启航"
            assert "遥远星系静静旋转" in run_dto["stages"]["content"]["extracted"]["body"]

            # 3. Cloud adapter gates & export
            leg_chk = await client.post(
                "/api/v1/adapters/legado-3/check",
                headers=headers,
                json={"spec": expected_spec, "targetVersion": "3.26101819", "ruleSetId": v1_id},
            )
            assert leg_chk.status_code == 200 and leg_chk.json()["ok"] is True, leg_chk.text

            leg_exp = await client.post(
                f"/api/v1/sources/{sid}/export",
                headers=headers,
                json={"ruleSetId": v1_id, "adapterId": "legado-3", "targetVersion": "3.26101819"},
            )
            assert leg_exp.status_code == 200, leg_exp.text
            leg_items = json.loads(leg_exp.json()["content"])
            assert leg_items[0]["ruleSearch"]["bookList"] == "@Json:$.data.books[*]"

            cnr_chk = await client.post(
                "/api/v1/adapters/code-novel-reader/check",
                headers=headers,
                json={"spec": expected_spec, "targetVersion": "0.7.4", "ruleSetId": v1_id},
            )
            assert cnr_chk.status_code == 200 and cnr_chk.json()["ok"] is False
            assert any(d["code"] == "ADAPTER_CNR_JSONPATH_UNSUPPORTED" for d in cnr_chk.json()["diagnostics"])

            cnr_exp = await client.post(
                f"/api/v1/sources/{sid}/export",
                headers=headers,
                json={"ruleSetId": v1_id, "adapterId": "code-novel-reader", "targetVersion": "0.7.4"},
            )
            assert cnr_exp.status_code == 422
            assert cnr_exp.json()["error"]["code"] == "ADAPTER_CNR_JSONPATH_UNSUPPORTED"

            # 4. Cloud /package/export preserves sampleFormat & ruleType & regex
            re_exp = await client.post(
                f"/api/v1/projects/{proj_id}/package/export",
                headers=headers,
                json={"includeSamples": True},
            )
            assert re_exp.status_code == 200, re_exp.text
            re_pkg = re_exp.json()
            re_search_sample = next(s for s in re_pkg["samples"] if s["stage"] == "search")
            assert re_search_sample["sampleFormat"] == "json"
            assert re_pkg["versions"][0]["spec"]["search"]["listRuleType"] == "jsonpath"
            assert re_pkg["versions"][0]["spec"]["detail"]["title"]["ruleType"] == "xpath"
            assert re_pkg["versions"][0]["spec"]["content"]["body"]["regex"]["group"] == 1

            # 5. Legacy ProjectPackageV1 omitting sampleFormat / ruleType / regex still imports, replays & exports cleanly
            legacy_spec = json.loads(
                (FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json").read_text(encoding="utf-8")
            )
            assert validate_source(legacy_spec).valid
            sp_dir = FIXTURES_DIR / "novel_site_same_page"
            legacy_samples = []
            legacy_refs = {}
            for st, url, fname in (
                ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
                ("detail", "https://fixture.example.test/book/2001.html", "book_and_toc.html"),
                ("toc", "https://fixture.example.test/book/2001.html", "book_and_toc.html"),
                ("content", "https://fixture.example.test/book/2001/ch-1.html", "chapter1.html"),
            ):
                raw_b = (sp_dir / fname).read_bytes()
                sn_id = f"leg-snap-{st}"
                legacy_refs[st] = sn_id
                legacy_samples.append(
                    {
                        "sourceSnapshotId": sn_id,
                        "stage": st,
                        "pageUrl": url,
                        "inputKind": "fixture",
                        "encoding": "utf-8",
                        "sha256": hashlib.sha256(raw_b).hexdigest(),
                        "byteSize": len(raw_b),
                        "capturedAt": "2026-12-03T00:00:00+00:00",
                        "htmlBase64": base64.b64encode(raw_b).decode("ascii"),
                    }
                )
            legacy_pkg_dict = {
                "packageVersion": 1,
                "kind": "novel",
                "exportedAt": "2026-12-03T00:00:00+00:00",
                "sourceProjectId": "leg-proj-1",
                "projectName": "Legacy Omitted Formats Project",
                "baseUrl": "https://fixture.example.test",
                "fetchStrategy": "http",
                "currentVersionNumber": 1,
                "draftSpec": legacy_spec,
                "versions": [
                    {
                        "sourceRuleSetId": "leg-rs-1",
                        "version": 1,
                        "schemaVersion": 1,
                        "spec": legacy_spec,
                        "specSha256": canonical_spec_sha256(legacy_spec),
                        "origin": "manual",
                        "createdAt": "2026-12-03T00:00:00+00:00",
                        "stageSnapshotRefs": legacy_refs,
                        "replayScope": "SINGLE_PAGE_REPLAYABLE",
                    }
                ],
                "samplesIncluded": True,
                "samples": legacy_samples,
            }
            up_leg = await client.post("/api/v1/import/uploads", headers=headers, json={"package": legacy_pkg_dict})
            assert up_leg.status_code == 201, up_leg.text
            leg_up_id = up_leg.json()["uploadId"]
            prev_leg = await client.post(
                "/api/v1/import/package/preview",
                headers=headers,
                json={"uploadId": leg_up_id},
            )
            assert prev_leg.status_code == 200 and prev_leg.json()["previewToken"], prev_leg.text
            conf_leg = await client.post(
                "/api/v1/import/package/confirm",
                headers=headers,
                json={
                    "uploadId": leg_up_id,
                    "previewToken": prev_leg.json()["previewToken"],
                },
            )
            assert conf_leg.status_code == 201, conf_leg.text
            leg_proj_detail = conf_leg.json()["project"]
            leg_sid = leg_proj_detail["project"]["sourceId"]
            leg_v1 = leg_proj_detail["project"]["currentVersionId"]

            leg_job = await client.post(
                "/api/v1/tests/jobs",
                headers=headers,
                json={"sourceId": leg_sid, "ruleSetId": leg_v1, "keyword": "星海", "idempotencyKey": "leg-cloud-1"},
            )
            assert leg_job.status_code == 202, leg_job.text
            assert worker.run_once() == "SUCCEEDED"
            leg_done = (await client.get(f"/api/v1/jobs/{leg_job.json()['jobId']}", headers=headers)).json()
            assert leg_done["status"] == "SUCCEEDED"
            leg_run = (
                await client.get(f"/api/v1/tests/runs/{leg_done['result']['testRunId']}", headers=headers)
            ).json()
            assert leg_run["ok"] is True
            assert (
                await client.post(
                    f"/api/v1/sources/{leg_sid}/export",
                    headers=headers,
                    json={"ruleSetId": leg_v1, "adapterId": "code-novel-reader", "targetVersion": "0.7.4"},
                )
            ).status_code == 200
    finally:
        app.state.engine.dispose()
