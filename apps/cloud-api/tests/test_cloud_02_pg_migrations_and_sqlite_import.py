"""Cloud-02: PostgreSQL migrations, triggers/constraints, local SQLite exporter, owner-checked uploads & preview binding."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from cloud_api.config import CloudAppError, CloudConfig
from cloud_api.db.models import (
    CloudPageSnapshot,
    CloudProject,
    CloudProjectCommunityOrigin,
    CloudRuleSet,
    CloudRuleSetContentPage,
    CloudRuleSetProvenance,
    CloudRuleSetSample,
    CloudSourceModel,
    CloudWebsite,
)
from cloud_api.db.session import (
    create_cloud_session_factory,
    create_pg_engine,
    downgrade_cloud_migrations,
    run_cloud_migrations,
)
from cloud_api.sqlite_exporter import export_sqlite_to_package
from local_engine.db.models import (
    AiProvider,
    ModelCall,
    PageSnapshot,
    Project,
    ProjectCommunityOrigin,
    RuleSet,
    RuleSetProvenance,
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
from tests.helpers import FIXTURES_DIR, REPO_ROOT

MIGRATION_IMPORT_ARTIFACT = REPO_ROOT / "tests" / "artifacts" / "p4_cloud_migration_import_report.json"


@pytest.mark.asyncio
async def test_cloud_02_pg_migrations_constraints_and_local_sqlite_package_import(
    tmp_path: Path, cloud_database_url: str
) -> None:
    # 1. Verify upgrade head -> downgrade base -> upgrade head on real ephemeral PostgreSQL
    downgrade_cloud_migrations(cloud_database_url, "base")
    engine = create_pg_engine(cloud_database_url)
    try:
        assert set(inspect(engine).get_table_names()) <= {"alembic_version", "_bss_cloud_verify_marker"}
    finally:
        engine.dispose()
        run_cloud_migrations(cloud_database_url, "head")

    engine = create_pg_engine(cloud_database_url)
    tables = set(inspect(engine).get_table_names())
    expected_tables = {
        "cloud_users",
        "cloud_sessions",
        "cloud_import_uploads",
        "projects",
        "websites",
        "source_models",
        "rule_sets",
        "rule_set_provenance",
        "project_community_origins",
        "page_snapshots",
        "rule_set_samples",
        "rule_set_content_pages",
        "jobs",
        "job_events",
        "test_runs",
        "test_results",
        "test_run_pagination",
        "exports",
    }
    assert expected_tables.issubset(tables)
    engine.dispose()

    app = None
    from cloud_api.main import create_cloud_app

    app = create_cloud_app(
        CloudConfig(
            database_url=cloud_database_url,
            storage_dir=tmp_path / "cloud-storage",
            signing_secret="cloud-02-test-secret",
        )
    )
    try:
        pg_engine = app.state.engine
        session_factory = app.state.session_factory
        storage = app.state.storage
        alice_row = app.state.auth_service.register_user(username="pg_mig_alice", password="StrongPassword!1")
        bob_row = app.state.auth_service.register_user(username="pg_mig_bob", password="StrongPassword!2")

        spec_v1 = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
        now = datetime.now(timezone.utc)

        # 2. Verify PostgreSQL triggers (immutability), unique constraints, and FK constraints
        pid, wid, sid, rs1_id, snap_id = (str(uuid.uuid4()) for _ in range(5))
        with session_factory() as session:
            session.add(CloudProject(id=pid, owner_id=alice_row.id, name="Constraint Test", kind="novel", revision=1, created_at=now, updated_at=now))
            session.add(CloudWebsite(id=wid, owner_id=alice_row.id, project_id=pid, base_url="https://fixture.example.test", fetch_strategy="http", created_at=now))
            session.add(CloudSourceModel(id=sid, owner_id=alice_row.id, project_id=pid, website_id=wid, created_at=now))
            session.flush()
            session.add(
                CloudRuleSet(
                    id=rs1_id,
                    owner_id=alice_row.id,
                    source_id=sid,
                    version=1,
                    schema_version=1,
                    spec_json=json.dumps(spec_v1),
                    spec_sha256="a" * 64,
                    parent_version_id=None,
                    origin="manual",
                    created_at=now,
                )
            )
            session.flush()
            session.add(
                CloudRuleSetProvenance(
                    rule_set_id=rs1_id,
                    owner_id=alice_row.id,
                    change_summary="initial",
                    created_at=now,
                )
            )
            session.add(
                CloudPageSnapshot(
                    id=snap_id,
                    owner_id=alice_row.id,
                    project_id=pid,
                    website_id=wid,
                    stage="search",
                    status="captured",
                    storage_key=storage.build_key(alice_row.id, pid, "snapshots", f"{snap_id}.html"),
                    sha256="b" * 64,
                    byte_size=10,
                    encoding="utf-8",
                    page_url="https://fixture.example.test/search?q=x",
                    input_kind="fixture",
                    captured_at=now,
                )
            )
            session.flush()
            session.add(CloudRuleSetSample(rule_set_id=rs1_id, stage="search", snapshot_id=snap_id))
            session.add(
                CloudRuleSetContentPage(
                    rule_set_id=rs1_id,
                    page_index=2,
                    snapshot_id=snap_id,
                    requested_url="https://fixture.example.test/search?q=x-alias",
                )
            )
            session.commit()

        with pytest.raises(DBAPIError, match="immutable rule_sets rows cannot be updated"):
            with pg_engine.begin() as conn:
                conn.execute(text("UPDATE rule_sets SET spec_json = '{}' WHERE id = :id"), {"id": rs1_id})

        with pytest.raises(DBAPIError, match="immutable rule_set_provenance rows cannot be updated"):
            with pg_engine.begin() as conn:
                conn.execute(
                    text("UPDATE rule_set_provenance SET change_summary = 'tampered' WHERE rule_set_id = :id"),
                    {"id": rs1_id},
                )

        with pytest.raises(DBAPIError, match="immutable rule_set_content_pages rows cannot be updated"):
            with pg_engine.begin() as conn:
                conn.execute(
                    text(
                        "UPDATE rule_set_content_pages SET requested_url = 'https://evil.test' "
                        "WHERE rule_set_id = :id AND page_index = 2"
                    ),
                    {"id": rs1_id},
                )

        with pytest.raises(IntegrityError):
            with pg_engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO rule_sets (id, owner_id, source_id, version, schema_version, spec_json, spec_sha256, origin, created_at) "
                        "VALUES (:id, :oid, :sid, 1, 1, '{}', :sha, 'manual', :ca)"
                    ),
                    {"id": str(uuid.uuid4()), "oid": alice_row.id, "sid": sid, "sha": "c" * 64, "ca": now},
                )

        with pytest.raises(IntegrityError):
            with pg_engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO projects (id, owner_id, name, kind, revision, created_at, updated_at) "
                        "VALUES (:id, 'missing-owner', 'Bad', 'novel', 1, :ca, :ca)"
                    ),
                    {"id": str(uuid.uuid4()), "ca": now},
                )

        with pytest.raises(IntegrityError):
            with pg_engine.begin() as conn:
                conn.execute(text("DELETE FROM page_snapshots WHERE id = :id"), {"id": snap_id})

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://cloud.test") as client:
            alice_tok = (
                await client.post("/api/v1/auth/login", json={"username": "pg_mig_alice", "password": "StrongPassword!1"})
            ).json()["token"]
            bob_tok = (
                await client.post("/api/v1/auth/login", json={"username": "pg_mig_bob", "password": "StrongPassword!2"})
            ).json()["token"]
            alice_h = {"Authorization": f"Bearer {alice_tok}"}
            bob_h = {"Authorization": f"Bearer {bob_tok}"}

            # 3. Verify server-side SQLite path HTTP routes are removed (404)
            removed_prev = await client.post("/api/v1/import/sqlite/preview", headers=alice_h, json={"sqlitePath": "x"})
            removed_conf = await client.post(
                "/api/v1/import/sqlite/confirm", headers=alice_h, json={"sqlitePath": "x", "previewToken": "t"}
            )
            assert removed_prev.status_code == 404 and removed_conf.status_code == 404

            # 4. Local CLI exports legacy_v0001_sample.db -> ProjectPackageV1 -> upload -> preview -> confirm
            legacy_db = REPO_ROOT / "tests" / "fixtures" / "db" / "legacy_v0001_sample.db"
            legacy_sha_before = hashlib.sha256(legacy_db.read_bytes()).hexdigest()
            legacy_pkg_file = tmp_path / "legacy-package.json"
            cli_proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "export_sqlite_to_package.py"),
                    "--sqlite-path",
                    str(legacy_db),
                    "--output",
                    str(legacy_pkg_file),
                    "--json",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            assert cli_proc.returncode == 0, cli_proc.stderr
            assert hashlib.sha256(legacy_db.read_bytes()).hexdigest() == legacy_sha_before
            legacy_pkg = json.loads(legacy_pkg_file.read_text(encoding="utf-8"))
            assert legacy_pkg["samplesIncluded"] is False

            leg_up = await client.post("/api/v1/import/uploads", headers=alice_h, json={"package": legacy_pkg})
            assert leg_up.status_code == 201, leg_up.text
            leg_upload_id = leg_up.json()["uploadId"]

            leg_prev = (
                await client.post(
                    "/api/v1/import/package/preview",
                    headers=alice_h,
                    json={"uploadId": leg_upload_id},
                )
            ).json()
            assert leg_prev["scope"]["ruleVersionCount"] == 1
            assert leg_prev["scope"]["uploadId"] == leg_upload_id

            # Bob cannot preview or confirm Alice's uploadId or use Alice's previewToken!
            bob_steal_up = await client.post(
                "/api/v1/import/package/preview", headers=bob_h, json={"uploadId": leg_upload_id}
            )
            assert bob_steal_up.status_code == 403 and bob_steal_up.json()["error"]["code"] == "FORBIDDEN"

            bob_steal_tok = await client.post(
                "/api/v1/import/package/confirm",
                headers=bob_h,
                json={"package": legacy_pkg, "previewToken": leg_prev["previewToken"]},
            )
            assert bob_steal_tok.status_code == 403 and bob_steal_tok.json()["error"]["code"] == "PREVIEW_OWNER_MISMATCH"

            leg_conf = await client.post(
                "/api/v1/import/package/confirm",
                headers=alice_h,
                json={"uploadId": leg_upload_id, "previewToken": leg_prev["previewToken"]},
            )
            assert leg_conf.status_code == 201, leg_conf.text
            leg_pid = leg_conf.json()["project"]["project"]["projectId"]
            assert leg_conf.json()["rewrittenIds"]["projectId"]["from"] == "proj-legacy-1"
            assert leg_pid != "proj-legacy-1"

            # 5. Rich 0006 SQLite DB with LIVE WAL updates + snapshot mutation checks
            rich_data_dir = tmp_path / "rich-sqlite-data"
            rich_db_path = rich_data_dir / "db" / "studio.db"
            rich_snaps_dir = rich_data_dir / "snapshots"
            run_sqlite_migrations(rich_db_path)
            sq_engine = create_sqlite_engine(rich_db_path)
            sq_sf = create_sqlite_session_factory(sq_engine)

            novel_dir = FIXTURES_DIR / "novel_site"
            sp_pid, sp_wid, sp_sid = "proj-rich-source-1", "site-rich-source-1", "src-rich-source-1"
            sp_rs1, sp_rs2, sp_rs3, sp_rs4 = "rs-rich-v1", "rs-rich-v2", "rs-rich-v3", "rs-rich-v4"
            snap_meta: dict[str, str] = {}
            with sq_sf() as sqs:
                sqs.add(Project(id=sp_pid, name="Rich V0006 Novel", kind="novel", revision=3, created_at=now, updated_at=now))
                sqs.add(Website(id=sp_wid, project_id=sp_pid, base_url="https://fixture.example.test", fetch_strategy="http", created_at=now))
                sqs.add(
                    SourceModel(
                        id=sp_sid,
                        project_id=sp_pid,
                        website_id=sp_wid,
                        current_version_id=sp_rs3,
                        draft_spec_json=json.dumps(spec_v1),
                        draft_samples_json="{}",
                        draft_updated_at=now,
                        created_at=now,
                    )
                )
                sqs.flush()
                sqs.add(
                    ProjectCommunityOrigin(
                        project_id=sp_pid,
                        community_entry_id="fixture-novel-site",
                        community_revision=1,
                        community_spec_sha256="d" * 64,
                        community_name="受控小说夹具站",
                        community_contributor="fixture-author",
                        community_license="MIT",
                        imported_spec_json=json.dumps(spec_v1),
                        imported_at=now,
                    )
                )
                for st, fname, purl in (
                    ("search", "search.html", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7"),
                    ("detail", "detail.html", "https://fixture.example.test/book/1001.html"),
                    ("toc", "toc.html", "https://fixture.example.test/book/1001/toc.html"),
                    ("content", "chapter1.html", "https://fixture.example.test/book/1001/chapter-1.html"),
                ):
                    rel = f"{sp_pid}/{st}.html"
                    _, sha, bsz = write_snapshot_atomic(rich_snaps_dir, rel, (novel_dir / fname).read_bytes())
                    snid = f"snap-rich-{st}"
                    snap_meta[st] = snid
                    sqs.add(
                        PageSnapshot(
                            id=snid,
                            website_id=sp_wid,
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
                spec_v2 = dict(spec_v1)
                spec_v2["name"] = "Rich V0006 Novel v2"
                sqs.add_all(
                    [
                        RuleSet(id=sp_rs1, source_id=sp_sid, version=1, schema_version=1, spec_json=json.dumps(spec_v1), parent_version_id=None, origin="manual", created_at=now),
                        RuleSet(id=sp_rs2, source_id=sp_sid, version=2, schema_version=1, spec_json=json.dumps(spec_v2), parent_version_id=sp_rs1, origin="manual", created_at=now),
                        RuleSet(id=sp_rs3, source_id=sp_sid, version=3, schema_version=1, spec_json=json.dumps(spec_v1), parent_version_id=sp_rs2, origin="rollback", created_at=now),
                    ]
                )
                sqs.flush()
                sqs.add(RuleSetProvenance(rule_set_id=sp_rs3, restored_from_version_id=sp_rs1, change_summary="回滚至 v1", created_at=now))
                for st, snid in snap_meta.items():
                    sqs.add(RuleSetSample(rule_set_id=sp_rs3, stage=st, snapshot_id=snid))
                sqs.add(AiProvider(id="local-p1", name="Local OpenAI", kind="openai_compatible", endpoint="http://127.0.0.1:9/v1", default_model="m1", credential_ref="keyring://secret", timeout_seconds=10.0, enabled=True, created_at=now, updated_at=now))
                sqs.add(ModelCall(id="mc-1", project_id=sp_pid, provider_id="local-p1", task="repair", model="m1", stage="toc", status="SUCCEEDED", created_at=now))
                sqs.commit()

            # Export P1 (v1..v3 + 4 verified snapshots) BEFORE live WAL update
            pkg_p1, meta_p1 = export_sqlite_to_package(
                sqlite_path=rich_db_path,
                snapshots_dir=rich_snaps_dir,
                include_samples=True,
            )
            p1_dict = pkg_p1.model_dump(mode="json")
            assert meta_p1["versionCount"] == 3 and meta_p1["sampleCount"] == 4

            p1_up = (await client.post("/api/v1/import/uploads", headers=alice_h, json={"package": p1_dict})).json()
            p1_prev = (
                await client.post(
                    "/api/v1/import/package/preview",
                    headers=alice_h,
                    json={"uploadId": p1_up["uploadId"], "importKey": "wal-p1"},
                )
            ).json()

            # Write v4 inside LIVE WAL mode (without closing/checkpointing) AND temporarily tamper sample file on disk!
            wal_conn = sqlite3.connect(str(rich_db_path))
            wal_conn.execute("PRAGMA wal_autocheckpoint = 0")
            spec_v4 = dict(spec_v1)
            spec_v4["name"] = "Rich V0006 WAL v4"
            with wal_conn:
                wal_conn.execute(
                    "INSERT INTO rule_sets (id, source_id, version, schema_version, spec_json, parent_version_id, origin, created_at) "
                    "VALUES (?, ?, 4, 1, ?, ?, 'manual', ?)",
                    (sp_rs4, sp_sid, json.dumps(spec_v4), sp_rs3, now.isoformat()),
                )
                wal_conn.execute("UPDATE source_models SET current_version_id = ? WHERE id = ?", (sp_rs4, sp_sid))
            assert (rich_data_dir / "db" / "studio.db-wal").is_file()

            # Mutating sample on disk causes read-only exporter to reject digest/size mismatch immediately
            search_snap_file = rich_snaps_dir / sp_pid / "search.html"
            orig_search_bytes = search_snap_file.read_bytes()
            search_snap_file.write_bytes(b"<html>mutated sample bytes!</html>")
            with pytest.raises(CloudAppError) as snap_err:
                export_sqlite_to_package(sqlite_path=rich_db_path, snapshots_dir=rich_snaps_dir, include_samples=True)
            assert snap_err.value.code in ("SNAPSHOT_SIZE_MISMATCH", "SNAPSHOT_DIGEST_MISMATCH")
            # Restore original snapshot bytes
            search_snap_file.write_bytes(orig_search_bytes)

            # Re-exporting from live WAL DB sees v4 without altering source DB/WAL
            pkg_p4, meta_p4 = export_sqlite_to_package(
                sqlite_path=rich_db_path,
                snapshots_dir=rich_snaps_dir,
                include_samples=True,
            )
            p4_dict = pkg_p4.model_dump(mode="json")
            assert meta_p4["versionCount"] == 4
            assert [v["version"] for v in p4_dict["versions"]] == [1, 2, 3, 4]

            # Trying to confirm the WAL-updated P4 package with P1's previewToken fails with 409 PREVIEW_MISMATCH!
            drift_conf = await client.post(
                "/api/v1/import/package/confirm",
                headers=alice_h,
                json={"package": p4_dict, "previewToken": p1_prev["previewToken"], "importKey": "wal-p1"},
            )
            assert drift_conf.status_code == 409 and drift_conf.json()["error"]["code"] == "PREVIEW_MISMATCH"

            # Confirming P1 upload writes EXACT previewed [1, 2, 3] versions into PostgreSQL!
            p1_conf = await client.post(
                "/api/v1/import/package/confirm",
                headers=alice_h,
                json={"uploadId": p1_up["uploadId"], "previewToken": p1_prev["previewToken"], "importKey": "wal-p1"},
            )
            assert p1_conf.status_code == 201, p1_conf.text
            p1_proj = p1_conf.json()["project"]
            assert [v["version"] for v in p1_proj["versions"]] == [3, 2, 1]
            assert p1_proj["project"]["communityOrigin"]["communityEntryId"] == "fixture-novel-site"

            # 6. Failure rollback on P4 import cleans PostgreSQL rows & leaves zero orphaned storage files, then retry succeeds
            p4_up = (await client.post("/api/v1/import/uploads", headers=alice_h, json={"package": p4_dict})).json()
            p4_prev = (
                await client.post(
                    "/api/v1/import/package/preview",
                    headers=alice_h,
                    json={"uploadId": p4_up["uploadId"], "importKey": "wal-v4"},
                )
            ).json()

            storage_html_before = len(list((tmp_path / "cloud-storage").rglob("*.html")))

            def _inject_failure() -> None:
                raise RuntimeError("Simulated PostgreSQL commit failure")

            with pytest.raises(RuntimeError, match="Simulated PostgreSQL commit failure"):
                app.state.cloud_service.importer.confirm_package_import(
                    owner_id=alice_row.id,
                    upload_id=p4_up["uploadId"],
                    preview_token=p4_prev["previewToken"],
                    import_key="wal-v4",
                    _fail_before_commit_hook=_inject_failure,
                )
            assert len(list((tmp_path / "cloud-storage").rglob("*.html"))) == storage_html_before

            # Retry confirm via HTTP succeeds with all 4 versions + parent/provenance links rewritten
            p4_conf = await client.post(
                "/api/v1/import/package/confirm",
                headers=alice_h,
                json={"uploadId": p4_up["uploadId"], "previewToken": p4_prev["previewToken"], "importKey": "wal-v4"},
            )
            assert p4_conf.status_code == 201, p4_conf.text
            assert p4_conf.json()["importedVersionCount"] == 4
            assert p4_conf.json()["importedSnapshotCount"] == 4
            p4_rewritten = p4_conf.json()["rewrittenIds"]

            with session_factory() as session:
                v4_row = session.get(CloudRuleSet, p4_rewritten["ruleSetIds"][sp_rs4])
                v3_row = session.get(CloudRuleSet, p4_rewritten["ruleSetIds"][sp_rs3])
                assert v4_row is not None and v4_row.parent_version_id == p4_rewritten["ruleSetIds"][sp_rs3]
                assert v3_row is not None and v3_row.parent_version_id == p4_rewritten["ruleSetIds"][sp_rs2]
                prov_v3 = session.get(CloudRuleSetProvenance, p4_rewritten["ruleSetIds"][sp_rs3])
                assert prov_v3 is not None and prov_v3.restored_from_version_id == p4_rewritten["ruleSetIds"][sp_rs1]

            # 7. Duplicate import is rejected with 409 DUPLICATE_IMPORT
            dup_conf = await client.post(
                "/api/v1/import/package/confirm",
                headers=alice_h,
                json={"uploadId": p4_up["uploadId"], "previewToken": p4_prev["previewToken"], "importKey": "wal-v4"},
            )
            assert dup_conf.status_code == 409 and dup_conf.json()["error"]["code"] == "DUPLICATE_IMPORT"

            wal_conn.close()
            sq_engine.dispose()

            MIGRATION_IMPORT_ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
            MIGRATION_IMPORT_ARTIFACT.write_text(
                json.dumps(
                    {
                        "migrationCycle": "upgrade_head -> downgrade_base -> upgrade_head",
                        "tableCount": len(expected_tables),
                        "serverSqliteHttpEndpointsRemovedStatus": [removed_prev.status_code, removed_conf.status_code],
                        "triggerChecks": [
                            "trg_cloud_rule_sets_immutable",
                            "trg_cloud_rule_set_provenance_immutable",
                            "trg_cloud_rule_set_content_pages_immutable",
                        ],
                        "legacyV0001ViaLocalExporter": {
                            "sourceProjectId": "proj-legacy-1",
                            "targetProjectId": leg_pid,
                            "sourceSha256Unchanged": True,
                        },
                        "walAndSampleBindingChecks": {
                            "p1VersionsConfirmed": [3, 2, 1],
                            "walDriftWithOldPreviewTokenCode": drift_conf.json()["error"]["code"],
                            "sampleDiskMutationCode": snap_err.value.code,
                            "unauthorizedUploadCode": bob_steal_up.json()["error"]["code"],
                            "unauthorizedPreviewTokenCode": bob_steal_tok.json()["error"]["code"],
                            "p4RollbackCleanedStorage": True,
                            "p4RetryVersionCount": 4,
                            "duplicateBlockedCode": dup_conf.json()["error"]["code"],
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
    finally:
        if app is not None:
            app.state.engine.dispose()


UPGRADE_0002_ARTIFACT = REPO_ROOT / "tests" / "artifacts" / "p4_cloud_upgrade_0002_report.json"


async def _run_upload_preview_confirm_roundtrip(
    *,
    app,
    sqlite_path: Path,
    owner_username: str,
    owner_password: str,
    import_key: str,
) -> dict:
    pkg_obj, _meta = export_sqlite_to_package(
        sqlite_path=sqlite_path,
        snapshots_dir=None,
        include_samples=False,
    )
    pkg_dict = pkg_obj.model_dump(mode="json")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://cloud.test") as client:
        login = await client.post(
            "/api/v1/auth/login",
            json={"username": owner_username, "password": owner_password},
        )
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['token']}"}

        up = await client.post(
            "/api/v1/import/uploads",
            headers=headers,
            json={"package": pkg_dict},
        )
        assert up.status_code == 201
        upload_id = up.json()["uploadId"]

        prev = await client.post(
            "/api/v1/import/package/preview",
            headers=headers,
            json={"uploadId": upload_id, "importKey": import_key},
        )
        assert prev.status_code == 200
        preview_token = prev.json()["previewToken"]

        conf = await client.post(
            "/api/v1/import/package/confirm",
            headers=headers,
            json={"uploadId": upload_id, "previewToken": preview_token, "importKey": import_key},
        )
        assert conf.status_code == 201
        return {"uploadId": upload_id, "targetProjectId": conf.json()["project"]["project"]["projectId"]}


def _build_minimal_sqlite_fixture(sqlite_path: Path, project_id: str, title: str) -> None:
    run_sqlite_migrations(sqlite_path)
    sq_engine = create_sqlite_engine(sqlite_path)
    sq_sf = create_sqlite_session_factory(sq_engine)
    spec_v1 = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    now = datetime.now(timezone.utc)
    wid, sid, rsid = (str(uuid.uuid4()) for _ in range(3))
    with sq_sf() as s:
        s.add(Project(id=project_id, name=title, kind="novel", revision=1, created_at=now, updated_at=now))
        s.add(Website(id=wid, project_id=project_id, base_url="https://fixture.example.test", fetch_strategy="http", created_at=now))
        s.add(SourceModel(id=sid, project_id=project_id, website_id=wid, created_at=now))
        s.flush()
        s.add(
            RuleSet(
                id=rsid,
                source_id=sid,
                version=1,
                schema_version=1,
                spec_json=json.dumps(spec_v1),
                parent_version_id=None,
                origin="manual",
                created_at=now,
            )
        )
        s.flush()
        s.add(RuleSetProvenance(rule_set_id=rsid, change_summary="upgrade fixture v1", created_at=now))
        s.commit()
    sq_engine.dispose()


def _seed_existing_0001_domain_data(
    session_factory,
    auth_service,
    *,
    username: str,
    password: str,
    project_name: str,
) -> dict[str, str]:
    user = auth_service.register_user(username=username, password=password)
    spec_v1 = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    now = datetime.now(timezone.utc)
    pid, wid, sid, rsid = (str(uuid.uuid4()) for _ in range(4))
    with session_factory() as session:
        session.execute(
            text(
                "INSERT INTO projects (id, owner_id, name, kind, revision, created_at, updated_at) "
                "VALUES (:id, :oid, :name, 'novel', 1, :ca, :ua)"
            ),
            {"id": pid, "oid": user.id, "name": project_name, "ca": now, "ua": now},
        )
        session.execute(
            text(
                "INSERT INTO websites (id, owner_id, project_id, base_url, fetch_strategy, created_at) "
                "VALUES (:id, :oid, :pid, 'https://fixture.example.test', 'http', :ca)"
            ),
            {"id": wid, "oid": user.id, "pid": pid, "ca": now},
        )
        session.execute(
            text(
                "INSERT INTO source_models (id, owner_id, project_id, website_id, created_at) "
                "VALUES (:id, :oid, :pid, :wid, :ca)"
            ),
            {"id": sid, "oid": user.id, "pid": pid, "wid": wid, "ca": now},
        )
        session.execute(
            text(
                "INSERT INTO rule_sets (id, owner_id, source_id, version, schema_version, spec_json, spec_sha256, parent_version_id, origin, created_at) "
                "VALUES (:id, :oid, :sid, 1, 1, :spec, :sha, NULL, 'manual', :ca)"
            ),
            {
                "id": rsid,
                "oid": user.id,
                "sid": sid,
                "spec": json.dumps(spec_v1),
                "sha": "e" * 64,
                "ca": now,
            },
        )
        session.execute(
            text(
                "INSERT INTO rule_set_provenance (rule_set_id, owner_id, change_summary, created_at) "
                "VALUES (:rsid, :oid, 'seeded before 0002', :ca)"
            ),
            {"rsid": rsid, "oid": user.id, "ca": now},
        )
        session.commit()
    return {"userId": user.id, "projectId": pid, "ruleSetId": rsid}


@pytest.mark.asyncio
async def test_cloud_02b_forward_migration_legacy_0001_variants_upgrade_and_upload_flow(
    tmp_path: Path, cloud_database_url: str
) -> None:
    from cloud_api.auth import AuthService
    from cloud_api.main import create_cloud_app

    # 1. Empty DB upgrade base -> 0001 -> 0002 (head) + idempotent repeat
    downgrade_cloud_migrations(cloud_database_url, "base")
    run_cloud_migrations(cloud_database_url, "0001_p4_cloud_initial")
    eng = create_pg_engine(cloud_database_url)
    try:
        tables_at_0001 = set(inspect(eng).get_table_names())
        assert "cloud_import_uploads" not in tables_at_0001
        assert {"cloud_users", "projects", "rule_sets", "exports"}.issubset(tables_at_0001)
    finally:
        eng.dispose()

    run_cloud_migrations(cloud_database_url, "head")
    run_cloud_migrations(cloud_database_url, "head")
    eng = create_pg_engine(cloud_database_url)
    try:
        insp = inspect(eng)
        assert "cloud_import_uploads" in set(insp.get_table_names())
        assert any(i["name"] == "ix_cloud_import_uploads_owner" for i in insp.get_indexes("cloud_import_uploads"))
    finally:
        eng.dispose()

    # 2. Variant A: Legacy 0001 DB missing cloud_import_uploads, containing live domain records -> upgrade head twice
    downgrade_cloud_migrations(cloud_database_url, "base")
    run_cloud_migrations(cloud_database_url, "0001_p4_cloud_initial")
    eng = create_pg_engine(cloud_database_url)
    sf = create_cloud_session_factory(eng)
    seeded_a = _seed_existing_0001_domain_data(
        sf,
        AuthService(sf),
        username="var_a_user",
        password="VarAPassword!1",
        project_name="Legacy 0001 Missing Uploads",
    )
    eng.dispose()

    run_cloud_migrations(cloud_database_url, "head")
    run_cloud_migrations(cloud_database_url, "head")

    sq_a = tmp_path / "var_a.sqlite"
    _build_minimal_sqlite_fixture(sq_a, "sq-var-a", "SQLite Var A")
    app_a = create_cloud_app(
        CloudConfig(database_url=cloud_database_url, storage_dir=tmp_path / "storage-a", signing_secret="sec-a")
    )
    try:
        with app_a.state.session_factory() as session:
            assert session.get(CloudProject, seeded_a["projectId"]) is not None
            assert session.get(CloudRuleSet, seeded_a["ruleSetId"]) is not None
            rev = session.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            assert rev == "0008_storage_cleanup_tasks"
        res_a = await _run_upload_preview_confirm_roundtrip(
            app=app_a,
            sqlite_path=sq_a,
            owner_username="var_a_user",
            owner_password="VarAPassword!1",
            import_key="up-var-a",
        )
    finally:
        app_a.state.engine.dispose()

    # 3. Variant B: 0001-stamped DB that ALREADY has cloud_import_uploads + upload rows (no index yet) -> upgrade head twice
    downgrade_cloud_migrations(cloud_database_url, "base")
    run_cloud_migrations(cloud_database_url, "0001_p4_cloud_initial")
    eng = create_pg_engine(cloud_database_url)
    with eng.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE cloud_import_uploads (
                    id VARCHAR(36) PRIMARY KEY,
                    owner_id VARCHAR(36) NOT NULL,
                    storage_key VARCHAR(512) NOT NULL,
                    sha256 VARCHAR(64) NOT NULL,
                    byte_size INTEGER NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL
                )
                """
            )
        )
    sf = create_cloud_session_factory(eng)
    seeded_b = _seed_existing_0001_domain_data(
        sf,
        AuthService(sf),
        username="var_b_user",
        password="VarBPassword!2",
        project_name="Post-Fix 0001 Pre-Existing Uploads",
    )
    existing_up_id = "existing-upload-before-0002"
    existing_up_key = f"owners/{seeded_b['userId']}/uploads/{existing_up_id}.json"
    with eng.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO cloud_import_uploads (id, owner_id, storage_key, sha256, byte_size, created_at) "
                "VALUES (:id, :oid, :sk, :sha, 256, :ca)"
            ),
            {
                "id": existing_up_id,
                "oid": seeded_b["userId"],
                "sk": existing_up_key,
                "sha": "f" * 64,
                "ca": datetime.now(timezone.utc),
            },
        )
    eng.dispose()

    run_cloud_migrations(cloud_database_url, "head")
    run_cloud_migrations(cloud_database_url, "head")

    sq_b = tmp_path / "var_b.sqlite"
    _build_minimal_sqlite_fixture(sq_b, "sq-var-b", "SQLite Var B")
    app_b = create_cloud_app(
        CloudConfig(database_url=cloud_database_url, storage_dir=tmp_path / "storage-b", signing_secret="sec-b")
    )
    try:
        insp = inspect(app_b.state.engine)
        assert any(i["name"] == "ix_cloud_import_uploads_owner" for i in insp.get_indexes("cloud_import_uploads"))
        assert any(uq["column_names"] == ["storage_key"] for uq in insp.get_unique_constraints("cloud_import_uploads"))
        assert any(fk["referred_table"] == "cloud_users" for fk in insp.get_foreign_keys("cloud_import_uploads"))

        with app_b.state.session_factory() as session:
            assert session.get(CloudProject, seeded_b["projectId"]) is not None
            assert session.get(CloudRuleSet, seeded_b["ruleSetId"]) is not None
            kept_up = session.execute(
                text("SELECT storage_key, byte_size FROM cloud_import_uploads WHERE id = :id"),
                {"id": existing_up_id},
            ).fetchone()
            assert kept_up == (existing_up_key, 256)

        res_b = await _run_upload_preview_confirm_roundtrip(
            app=app_b,
            sqlite_path=sq_b,
            owner_username="var_b_user",
            owner_password="VarBPassword!2",
            import_key="up-var-b",
        )
    finally:
        app_b.state.engine.dispose()

    # 4. Variant B1: 0001-stamped DB with exact pre-split full schema (table + FK + unique + index) + existing upload record
    downgrade_cloud_migrations(cloud_database_url, "base")
    run_cloud_migrations(cloud_database_url, "0001_p4_cloud_initial")
    eng = create_pg_engine(cloud_database_url)
    with eng.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE cloud_import_uploads (
                    id VARCHAR(36) PRIMARY KEY,
                    owner_id VARCHAR(36) NOT NULL REFERENCES cloud_users(id) ON DELETE CASCADE,
                    storage_key VARCHAR(512) NOT NULL UNIQUE,
                    sha256 VARCHAR(64) NOT NULL,
                    byte_size INTEGER NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL
                )
                """
            )
        )
        conn.execute(text("CREATE INDEX ix_cloud_import_uploads_owner ON cloud_import_uploads (owner_id, created_at)"))
    sf = create_cloud_session_factory(eng)
    seeded_b1 = _seed_existing_0001_domain_data(
        sf,
        AuthService(sf),
        username="var_b1_user",
        password="VarB1Password!3",
        project_name="Pre-Split Exact 0001 Schema",
    )
    b1_up_id = "existing-upload-presplit-0001"
    b1_up_key = f"owners/{seeded_b1['userId']}/uploads/{b1_up_id}.json"
    with eng.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO cloud_import_uploads (id, owner_id, storage_key, sha256, byte_size, created_at) "
                "VALUES (:id, :oid, :sk, :sha, 512, :ca)"
            ),
            {
                "id": b1_up_id,
                "oid": seeded_b1["userId"],
                "sk": b1_up_key,
                "sha": "9" * 64,
                "ca": datetime.now(timezone.utc),
            },
        )
    eng.dispose()

    run_cloud_migrations(cloud_database_url, "head")
    run_cloud_migrations(cloud_database_url, "head")

    sq_b1 = tmp_path / "var_b1.sqlite"
    _build_minimal_sqlite_fixture(sq_b1, "sq-var-b1", "SQLite Var B1")
    app_b1 = create_cloud_app(
        CloudConfig(database_url=cloud_database_url, storage_dir=tmp_path / "storage-b1", signing_secret="sec-b1")
    )
    try:
        with app_b1.state.session_factory() as session:
            assert session.get(CloudProject, seeded_b1["projectId"]) is not None
            assert session.get(CloudRuleSet, seeded_b1["ruleSetId"]) is not None
            kept_b1 = session.execute(
                text("SELECT storage_key, byte_size FROM cloud_import_uploads WHERE id = :id"),
                {"id": b1_up_id},
            ).fetchone()
            assert kept_b1 == (b1_up_key, 512)

        res_b1 = await _run_upload_preview_confirm_roundtrip(
            app=app_b1,
            sqlite_path=sq_b1,
            owner_username="var_b1_user",
            owner_password="VarB1Password!3",
            import_key="up-var-b1",
        )
    finally:
        app_b1.state.engine.dispose()

    UPGRADE_0002_ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    UPGRADE_0002_ARTIFACT.write_text(
        json.dumps(
            {
                "revisions": [
                    "0001_p4_cloud_initial",
                    "0002_p4_cloud_import_uploads",
                    "0003_p4_cloud_content_pagination",
                    "0004_cloud_snap_requested_url",
                    "0005_cloud_snap_req_evidence",
                    "0006_cloud_snap_sample_format",
                    "0007_project_package_sync",
                    "0008_storage_cleanup_tasks",
                ],
                "emptyDbUpgradeIdempotent": True,
                "variantAMissingTable": {
                    "preservedProjectId": seeded_a["projectId"],
                    "preservedRuleSetId": seeded_a["ruleSetId"],
                    "postUpgradeImportProjectId": res_a["targetProjectId"],
                },
                "variantBPartialPreExistingTable": {
                    "preservedUploadId": existing_up_id,
                    "preservedProjectId": seeded_b["projectId"],
                    "preservedRuleSetId": seeded_b["ruleSetId"],
                    "postUpgradeImportProjectId": res_b["targetProjectId"],
                },
                "variantB1FullPreSplit0001Table": {
                    "preservedUploadId": b1_up_id,
                    "preservedProjectId": seeded_b1["projectId"],
                    "preservedRuleSetId": seeded_b1["ruleSetId"],
                    "postUpgradeImportProjectId": res_b1["targetProjectId"],
                },
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
