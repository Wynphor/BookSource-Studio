"""P4-03: Legacy SQLite migrations to 0006, transactional import/retry, and community v1->v2 conflict preservation."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select, text

from core.community import build_community_catalog
from local_engine.config import EngineConfig
from local_engine.db.models import Project, ProjectCommunityOrigin, RuleSet, SourceModel, Website
from local_engine.db.session import create_session_factory, create_sqlite_engine
from local_engine.main import create_app
from local_engine.schemas import CommunityImportConfirmRequest
from tests.helpers import FIXTURES_DIR, REPO_ROOT, find_free_port, run_uvicorn_server


def _alembic_cfg(db_path: Path) -> Config:
    cfg = Config(str(REPO_ROOT / "apps" / "local-engine" / "alembic.ini"))
    cfg.set_main_option(
        "script_location",
        str(REPO_ROOT / "apps" / "local-engine" / "local_engine" / "db" / "migrations"),
    )
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    return cfg


@pytest.mark.asyncio
async def test_p4_03_legacy_migrations_to_0006(tmp_path: Path) -> None:
    # 1. Upgrade legacy_v0001_sample.db -> head (0006)
    legacy_dir = tmp_path / "legacy-v1-0006"
    db_dir = legacy_dir / "db"
    db_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(FIXTURES_DIR / "db" / "legacy_v0001_sample.db", db_dir / "studio.db")

    port1 = find_free_port()
    app1 = create_app(EngineConfig(host="127.0.0.1", port=port1, data_dir=legacy_dir))
    base1 = f"http://127.0.0.1:{port1}"
    with run_uvicorn_server(app1, host="127.0.0.1", port=port1):
        inspector = inspect(app1.state.db_engine)
        assert "project_community_origins" in set(inspector.get_table_names())
        indexes = {idx["name"] for idx in inspector.get_indexes("project_community_origins")}
        assert "ix_project_community_origins_entry_id" in indexes

        async with httpx.AsyncClient(base_url=base1) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base1})
            headers = {"Origin": base1, "Authorization": f"Bearer {sess.json()['token']}"}
            detail = await client.get("/api/v1/projects/proj-legacy-1", headers=headers)
            assert detail.status_code == 200
            assert detail.json()["project"]["communityOrigin"] is None

    # 2. Upgrade P3 (0005) DB -> head (0006) preserving existing project & provenance trigger
    p3_dir = tmp_path / "p3-0005-0006"
    p3_db = p3_dir / "db" / "studio.db"
    p3_db.parent.mkdir(parents=True, exist_ok=True)
    command.upgrade(_alembic_cfg(p3_db), "0005_p3_repairs_and_version_audit")

    p3_engine = create_sqlite_engine(p3_db)
    P3Session = create_session_factory(p3_engine)
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    with P3Session() as s:
        s.add(Project(id="proj-p3-mig", name="P3 Migrated", kind="novel", revision=1))
        s.flush()
        s.execute(
            text(
                "INSERT INTO websites (id, project_id, base_url, fetch_strategy, created_at) "
                "VALUES (:id, :project_id, :base_url, :fetch_strategy, CURRENT_TIMESTAMP)"
            ),
            {
                "id": "site-p3-mig",
                "project_id": "proj-p3-mig",
                "base_url": "https://fixture.example.test",
                "fetch_strategy": "http",
            },
        )
        s.add(
            SourceModel(
                id="src-p3-mig",
                project_id="proj-p3-mig",
                website_id="site-p3-mig",
                current_version_id="rs-p3-1",
                draft_spec_json=json.dumps(valid_spec, ensure_ascii=False),
                draft_samples_json="{}",
            )
        )
        s.add(
            RuleSet(
                id="rs-p3-1",
                source_id="src-p3-mig",
                version=1,
                schema_version=1,
                spec_json=json.dumps(valid_spec, ensure_ascii=False),
                origin="manual",
            )
        )
        s.commit()
    p3_engine.dispose()

    port2 = find_free_port()
    app2 = create_app(EngineConfig(host="127.0.0.1", port=port2, data_dir=p3_dir))
    base2 = f"http://127.0.0.1:{port2}"
    with run_uvicorn_server(app2, host="127.0.0.1", port=port2):
        async with httpx.AsyncClient(base_url=base2) as client2:
            sess2 = await client2.post("/api/v1/system/local-session", headers={"Origin": base2})
            headers2 = {"Origin": base2, "Authorization": f"Bearer {sess2.json()['token']}"}
            detail2 = await client2.get("/api/v1/projects/proj-p3-mig", headers=headers2)
            assert detail2.status_code == 200
            assert detail2.json()["project"]["name"] == "P3 Migrated"
            assert detail2.json()["project"]["communityOrigin"] is None

        # Verify P3 provenance table trigger still exists and aborts tampering
        with sqlite3.connect(p3_db) as conn:
            triggers = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
            }
            assert "trg_rule_set_provenance_immutable" in triggers


@pytest.mark.asyncio
async def test_p4_03_transactional_import_rollback_retry_and_v1_v2_conflict(tmp_path: Path) -> None:
    r1_dir = REPO_ROOT / "community" / "submissions" / "fixture-novel-same-page" / "r1"
    r2_dir = FIXTURES_DIR / "community" / "fixture-novel-same-page-r2"
    sp_fixtures = FIXTURES_DIR / "novel_site_same_page"

    r1_manifest = json.loads((r1_dir / "manifest.json").read_text(encoding="utf-8"))
    r1_spec = json.loads((r1_dir / "source.json").read_text(encoding="utf-8"))
    r2_manifest = json.loads((r2_dir / "manifest.json").read_text(encoding="utf-8"))
    r2_spec = json.loads((r2_dir / "source.json").read_text(encoding="utf-8"))

    data_dir = tmp_path / "p4-03-data"
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=data_dir))
    base_url = f"http://127.0.0.1:{port}"

    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        # 1. Simulate mid-transaction failure during import -> rollback leaves ZERO partial rows
        def _boom(_session) -> None:
            raise RuntimeError("simulated sqlite crash before commit")

        import_req = CommunityImportConfirmRequest(
            entryId=r1_manifest["id"],
            revision=r1_manifest["revision"],
            name=r1_manifest["name"],
            contributor=r1_manifest["contributor"],
            license=r1_manifest["license"],
            specSha256=r1_manifest["specSha256"],
            spec=r1_spec,
            changeSummary=r1_manifest["changeSummary"],
            projectName="失败回滚测试项目",
            userConfirmedImport=True,
        )
        with pytest.raises(RuntimeError, match="simulated sqlite crash"):
            app.state.workbench_service.import_community_source(import_req, pre_commit_hook=_boom)

        with app.state.session_factory() as db_sess:
            assert db_sess.execute(select(Project)).scalars().all() == []
            assert db_sess.execute(select(Website)).scalars().all() == []
            assert db_sess.execute(select(SourceModel)).scalars().all() == []
            assert db_sess.execute(select(ProjectCommunityOrigin)).scalars().all() == []

        async with httpx.AsyncClient(base_url=base_url) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base_url})
            headers = {"Origin": base_url, "Authorization": f"Bearer {sess.json()['token']}"}

            # 2. Preview & confirm retry import of r1 via HTTP API -> succeeds cleanly with UNTESTED local status
            prev_r1 = await client.post(
                "/api/v1/community/import/preview",
                headers=headers,
                json={
                    "entryId": r1_manifest["id"],
                    "revision": r1_manifest["revision"],
                    "name": r1_manifest["name"],
                    "contributor": r1_manifest["contributor"],
                    "license": r1_manifest["license"],
                    "specSha256": r1_manifest["specSha256"],
                    "spec": r1_spec,
                    "changeSummary": r1_manifest["changeSummary"],
                },
            )
            assert prev_r1.status_code == 200
            assert "UNTESTED" in prev_r1.json()["localVerificationNote"]

            # Reject unconfirmed import
            unconf = await client.post(
                "/api/v1/community/import",
                headers=headers,
                json={
                    "entryId": r1_manifest["id"],
                    "revision": r1_manifest["revision"],
                    "name": r1_manifest["name"],
                    "contributor": r1_manifest["contributor"],
                    "license": r1_manifest["license"],
                    "specSha256": r1_manifest["specSha256"],
                    "spec": r1_spec,
                    "userConfirmedImport": False,
                },
            )
            assert unconf.status_code == 422
            assert unconf.json()["error"]["code"] == "IMPORT_CONFIRMATION_REQUIRED"

            imp_r1 = await client.post(
                "/api/v1/community/import",
                headers=headers,
                json={
                    "entryId": r1_manifest["id"],
                    "revision": r1_manifest["revision"],
                    "name": r1_manifest["name"],
                    "contributor": r1_manifest["contributor"],
                    "license": r1_manifest["license"],
                    "specSha256": r1_manifest["specSha256"],
                    "spec": r1_spec,
                    "changeSummary": r1_manifest["changeSummary"],
                    "projectName": "本地导入 v1 项目",
                    "userConfirmedImport": True,
                },
            )
            assert imp_r1.status_code == 201, imp_r1.text
            p1_detail = imp_r1.json()
            p1_id = p1_detail["project"]["projectId"]
            p1_wid = p1_detail["project"]["websiteId"]
            p1_sid = p1_detail["project"]["sourceId"]
            p1_rev = p1_detail["project"]["revision"]
            assert p1_detail["project"]["verificationStatus"] == "UNTESTED"
            assert p1_detail["project"]["communityOrigin"]["entryId"] == "fixture-novel-same-page"
            assert p1_detail["project"]["communityOrigin"]["revision"] == 1
            assert p1_detail["project"]["communityOrigin"]["specSha256"] == r1_manifest["specSha256"]

            # 3. Capture 4 local samples, save formal v1, run test history, then apply local draft edit
            for stage, url, fname in (
                ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
                ("detail", "https://fixture.example.test/book/2001.html", "book_and_toc.html"),
                ("toc", "https://fixture.example.test/book/2001.html", "book_and_toc.html"),
                ("content", "https://fixture.example.test/book/2001/ch-1.html", "chapter1.html"),
            ):
                cap = await client.post(
                    f"/api/v1/websites/{p1_wid}/capture",
                    headers=headers,
                    json={
                        "stage": stage,
                        "mode": "manual",
                        "pageUrl": url,
                        "html": (sp_fixtures / fname).read_text(encoding="utf-8"),
                        "expectedRevision": p1_rev,
                    },
                )
                assert cap.status_code == 200
                p1_rev = cap.json()["projectRevision"]

            ver_resp = await client.post(
                f"/api/v1/sources/{p1_sid}/versions",
                headers=headers,
                json={"expectedRevision": p1_rev, "origin": "manual", "changeSummary": "本地正式版本 v1"},
            )
            assert ver_resp.status_code == 201
            v1_id = ver_resp.json()["versionId"]
            p1_rev = (await client.get(f"/api/v1/projects/{p1_id}", headers=headers)).json()["project"]["revision"]

            run_resp = await client.post(
                "/api/v1/tests/runs",
                headers=headers,
                json={"projectId": p1_id, "ruleSetId": v1_id, "keyword": "星海"},
            )
            assert run_resp.status_code == 200 and run_resp.json()["ok"] is True

            # Edit local draft after saving formal v1
            edited_draft = json.loads(json.dumps(p1_detail["draftSpec"]))
            edited_draft["name"] = "本地魔改草稿名称"
            edited_draft["detail"]["author"]["selector"] = "#book-detail .detail-author"
            patch_resp = await client.patch(
                f"/api/v1/projects/{p1_id}",
                headers=headers,
                json={"expectedRevision": p1_rev, "draftSpec": edited_draft},
            )
            assert patch_resp.status_code == 200

            # Capture exact baseline snapshot of P1 before comparing and importing v2
            p1_before = (await client.get(f"/api/v1/projects/{p1_id}", headers=headers)).json()

            # 4. Compare P1 against community r2 -> detects update, local edits, and diffs
            cmp_resp = await client.post(
                f"/api/v1/projects/{p1_id}/community-update/compare",
                headers=headers,
                json={
                    "entryId": r2_manifest["id"],
                    "communityRevision": r2_manifest["revision"],
                    "communitySpecSha256": r2_manifest["specSha256"],
                    "communitySpec": r2_spec,
                    "communityName": r2_manifest["name"],
                    "communityContributor": r2_manifest["contributor"],
                    "communityLicense": r2_manifest["license"],
                },
            )
            assert cmp_resp.status_code == 200, cmp_resp.text
            cmp_data = cmp_resp.json()
            assert cmp_data["hasUpdate"] is True
            assert cmp_data["hasLocalEdits"] is True
            assert cmp_data["importedRevision"] == 1
            assert cmp_data["communityRevision"] == 2
            assert cmp_data["recommendedAction"] == "save_as_new_project"
            assert any(d["fieldPath"] == "toc.listSelector" for d in cmp_data["importedToCommunityDiff"])
            assert any(d["fieldPath"] == "detail.author.selector" for d in cmp_data["localDraftToCommunityDiff"])

            # 5. Save community r2 as a separate new project -> P1 draft, versions, samples & test history remain untouched!
            imp_r2 = await client.post(
                "/api/v1/community/import",
                headers=headers,
                json={
                    "entryId": r2_manifest["id"],
                    "revision": r2_manifest["revision"],
                    "name": r2_manifest["name"],
                    "contributor": r2_manifest["contributor"],
                    "license": r2_manifest["license"],
                    "specSha256": r2_manifest["specSha256"],
                    "spec": r2_spec,
                    "changeSummary": r2_manifest["changeSummary"],
                    "projectName": "本地另存 v2 新项目",
                    "userConfirmedImport": True,
                },
            )
            assert imp_r2.status_code == 201
            p2_detail = imp_r2.json()
            assert p2_detail["project"]["projectId"] != p1_id
            assert p2_detail["project"]["communityOrigin"]["revision"] == 2
            assert p2_detail["project"]["verificationStatus"] == "UNTESTED"

            p1_after = (await client.get(f"/api/v1/projects/{p1_id}", headers=headers)).json()
            assert p1_after["draftSpec"] == p1_before["draftSpec"]
            assert p1_after["versions"] == p1_before["versions"]
            assert p1_after["stageSnapshots"] == p1_before["stageSnapshots"]
            assert p1_after["testRuns"] == p1_before["testRuns"]
            assert p1_after["project"] == p1_before["project"]

            # 6. Portable `.community-import.json` file preview & transactional import (valid & rejected cases)
            built_bundle_root = tmp_path / "portable-built"
            build_community_catalog(
                REPO_ROOT / "community",
                output_dir=built_bundle_root,
                allow_empty_baseline=True,
            )
            r1_bundle_text = (
                built_bundle_root
                / "packages"
                / "fixture-novel-same-page"
                / "r1"
                / "fixture-novel-same-page-r1.community-import.json"
            ).read_text(encoding="utf-8")

            bad_json_prev = await client.post(
                "/api/v1/community/import-file/preview",
                headers=headers,
                json={"filename": "bad.json", "bundleContent": "{corrupted"},
            )
            assert bad_json_prev.status_code == 422
            assert bad_json_prev.json()["error"]["code"] == "INVALID_IMPORT_BUNDLE"

            tampered_bundle = json.loads(r1_bundle_text)
            tampered_bundle["manifest"]["name"] = "被篡改的名字"
            tampered_prev = await client.post(
                "/api/v1/community/import-file/preview",
                headers=headers,
                json={"filename": "tampered.community-import.json", "bundleContent": json.dumps(tampered_bundle)},
            )
            assert tampered_prev.status_code == 422
            assert tampered_prev.json()["error"]["code"] == "IMPORT_BUNDLE_DIGEST_MISMATCH"

            oversized_prev = await client.post(
                "/api/v1/community/import-file/preview",
                headers=headers,
                json={"filename": "huge.community-import.json", "bundleContent": " " * (260 * 1024)},
            )
            assert oversized_prev.status_code == 422
            assert oversized_prev.json()["error"]["code"] == "IMPORT_BUNDLE_TOO_LARGE"

            file_prev = await client.post(
                "/api/v1/community/import-file/preview",
                headers=headers,
                json={"filename": "r1.community-import.json", "bundleContent": r1_bundle_text},
            )
            assert file_prev.status_code == 200
            assert file_prev.json()["entryId"] == "fixture-novel-same-page"
            assert file_prev.json()["revision"] == 1
            assert "UNTESTED" in file_prev.json()["localVerificationNote"]

            unconf_file = await client.post(
                "/api/v1/community/import-file",
                headers=headers,
                json={
                    "filename": "r1.community-import.json",
                    "bundleContent": r1_bundle_text,
                    "userConfirmedImport": False,
                },
            )
            assert unconf_file.status_code == 422
            assert unconf_file.json()["error"]["code"] == "IMPORT_CONFIRMATION_REQUIRED"

            # Verify rejected attempts did not create extra projects
            assert len((await client.get("/api/v1/projects", headers=headers)).json()) == 2

            file_imp = await client.post(
                "/api/v1/community/import-file",
                headers=headers,
                json={
                    "filename": "r1.community-import.json",
                    "bundleContent": r1_bundle_text,
                    "projectName": "文件导入项目 r1",
                    "userConfirmedImport": True,
                },
            )
            assert file_imp.status_code == 201
            p3_detail = file_imp.json()
            assert p3_detail["project"]["verificationStatus"] == "UNTESTED"
            assert p3_detail["project"]["communityOrigin"]["entryId"] == "fixture-novel-same-page"
            assert p3_detail["project"]["communityOrigin"]["revision"] == 1
            assert p3_detail["project"]["communityOrigin"]["specSha256"] == r1_manifest["specSha256"]
