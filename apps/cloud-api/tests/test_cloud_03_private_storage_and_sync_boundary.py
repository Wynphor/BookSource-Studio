"""Cloud-03: Private object storage isolation/integrity and sync/community boundary checks."""

from __future__ import annotations

import json
import zipfile
from io import BytesIO
from pathlib import Path

import pytest

from cloud_api.auth import AuthService
from cloud_api.config import CloudAppError, CloudConfig
from cloud_api.db.session import create_cloud_session_factory, create_pg_engine
from cloud_api.schemas import (
    CreateCloudProjectRequest,
    CreateCloudSnapshotRequest,
    CreateCloudVersionRequest,
    ProjectPackageExportRequest,
    ProjectPackageImportConfirmRequest,
    ProjectPackageImportPreviewRequest,
)
from cloud_api.service import CloudService
from cloud_api.storage import PrivateObjectStorage
from core.community import build_deterministic_submission_zip
from tests.helpers import FIXTURES_DIR, REPO_ROOT

STORAGE_BOUNDARY_ARTIFACT = REPO_ROOT / "tests" / "artifacts" / "p4_cloud_storage_boundary_report.json"


def test_cloud_03_private_storage_and_sync_boundaries(tmp_path: Path, cloud_database_url: str) -> None:
    storage_dir = tmp_path / "private-store"
    storage = PrivateObjectStorage(storage_dir, max_object_bytes=1024 * 1024)

    # 1. Storage path isolation, traversal rejection, size limit & tamper integrity detection
    stored = storage.put_bytes(
        owner_id="owner-a",
        project_id="proj-1",
        kind="snapshots",
        object_name="snap-1.html",
        data=b"<html>hello</html>",
    )
    assert stored.storage_key == "owners/owner-a/projects/proj-1/snapshots/snap-1.html"

    # Cross-owner or cross-project key read is rejected
    with pytest.raises(CloudAppError) as exc_owner:
        storage.get_bytes(
            stored.storage_key,
            expected_owner_id="owner-b",
            expected_project_id="proj-1",
            expected_sha256=stored.sha256,
            expected_byte_size=stored.byte_size,
        )
    assert exc_owner.value.code == "STORAGE_SCOPE_VIOLATION"

    # Cross-owner upload bucket isolation check
    up_obj = storage.put_bytes(
        owner_id="owner-a",
        project_id="imports",
        kind="uploads",
        object_name="pkg-1.json",
        data=b"{}",
    )
    with pytest.raises(CloudAppError) as exc_upload_scope:
        storage.get_bytes(
            up_obj.storage_key,
            expected_owner_id="owner-b",
            expected_project_id="imports",
            expected_sha256=up_obj.sha256,
            expected_byte_size=up_obj.byte_size,
        )
    assert exc_upload_scope.value.code == "STORAGE_SCOPE_VIOLATION"

    # Traversal path rejected
    with pytest.raises(CloudAppError) as exc_trav:
        storage.put_bytes(
            owner_id="../evil",
            project_id="proj-1",
            kind="snapshots",
            object_name="x.html",
            data=b"x",
        )
    assert exc_trav.value.code == "INVALID_STORAGE_PATH"

    # Oversized payload rejected with 413
    with pytest.raises(CloudAppError) as exc_big:
        storage.put_bytes(
            owner_id="owner-a",
            project_id="proj-1",
            kind="snapshots",
            object_name="big.html",
            data=b"x" * 2048,
            max_bytes=1024,
        )
    assert exc_big.value.status_code == 413

    # Tampered file on disk caught on read via SHA-256 / byteSize verification
    disk_file = storage.root_dir / stored.storage_key
    disk_file.write_bytes(b"<html>tampered!</html>")
    with pytest.raises(CloudAppError) as exc_tamper:
        storage.get_bytes(
            stored.storage_key,
            expected_owner_id="owner-a",
            expected_project_id="proj-1",
            expected_sha256=stored.sha256,
            expected_byte_size=stored.byte_size,
        )
    assert exc_tamper.value.code == "STORAGE_INTEGRITY_MISMATCH"

    # 2. Explicit Sync Package v1: default excludes samples; opt-in transfers selected snapshots
    engine = create_pg_engine(cloud_database_url)
    try:
        sf = create_cloud_session_factory(engine)
        cfg = CloudConfig(database_url=cloud_database_url, storage_dir=storage_dir, signing_secret="sync-secret")
        auth = AuthService(sf)
        svc = CloudService(session_factory=sf, storage=storage, config=cfg)

        alice = auth.register_user(username="sync_alice", password="StrongPassword!1")
        bob = auth.register_user(username="sync_bob", password="StrongPassword!2")

        spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json").read_text(encoding="utf-8"))
        sp_dir = FIXTURES_DIR / "novel_site_same_page"
        proj = svc.create_project(
            alice.id,
            CreateCloudProjectRequest(name="Sync Boundary Source", baseUrl="https://fixture.example.test", initialSpec=spec),
        )
        wid = proj.project.websiteId
        sid = proj.project.sourceId
        stage_snaps = {}
        for st, url, fname in (
            ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
            ("detail", "https://fixture.example.test/book/2001.html", "book_and_toc.html"),
            ("toc", "https://fixture.example.test/book/2001.html", "book_and_toc.html"),
            ("content", "https://fixture.example.test/book/2001/ch-1.html", "chapter1.html"),
        ):
            sn = svc.create_snapshot(
                alice.id,
                wid,
                CreateCloudSnapshotRequest(stage=st, pageUrl=url, html=(sp_dir / fname).read_text(encoding="utf-8")),
            )
            stage_snaps[st] = sn.snapshotId
        svc.create_rule_version(
            alice.id,
            sid,
            CreateCloudVersionRequest(spec=spec, stageSnapshotIds=stage_snaps, changeSummary="v1 verified"),
        )

        # Default export: NO HTML samples, only rules & metadata
        default_pkg = svc.export_project_package(
            alice.id,
            proj.project.projectId,
            ProjectPackageExportRequest(includeSamples=False),
        ).model_dump(mode="json")
        assert default_pkg["samplesIncluded"] is False
        assert default_pkg["samples"] == []
        serialized_default = json.dumps(default_pkg, ensure_ascii=False)
        assert "章节正文" not in serialized_default and "secret" not in serialized_default.lower()

        # Import default package into Bob -> succeeds with 0 snapshots & rewritten IDs
        bob_prev_def = svc.preview_package_import(
            bob.id, ProjectPackageImportPreviewRequest(package=default_pkg, importKey="def-pkg-1")
        )
        assert bob_prev_def.scope.samplesIncluded is False
        assert bob_prev_def.scope.sampleFilesCount == 0
        bob_imp_def = svc.confirm_package_import(
            bob.id,
            ProjectPackageImportConfirmRequest(
                package=default_pkg,
                previewToken=bob_prev_def.previewToken,
                importKey="def-pkg-1",
            ),
        )
        assert bob_imp_def.importedVersionCount == 1
        assert bob_imp_def.importedSnapshotCount == 0

        # Opt-in export selecting only 2 snapshots
        selected_ids = [stage_snaps["search"], stage_snaps["content"]]
        opt_pkg = svc.export_project_package(
            alice.id,
            proj.project.projectId,
            ProjectPackageExportRequest(includeSamples=True, snapshotIds=selected_ids),
        ).model_dump(mode="json")
        assert opt_pkg["samplesIncluded"] is True
        assert len(opt_pkg["samples"]) == 2

        bob_prev_opt = svc.preview_package_import(
            bob.id, ProjectPackageImportPreviewRequest(package=opt_pkg, importKey="opt-pkg-1")
        )
        bob_imp_opt = svc.confirm_package_import(
            bob.id,
            ProjectPackageImportConfirmRequest(
                package=opt_pkg,
                previewToken=bob_prev_opt.previewToken,
                importKey="opt-pkg-1",
            ),
        )
        assert bob_imp_opt.importedSnapshotCount == 2
        for snap_dto in bob_imp_opt.project.stageSnapshots.values():
            assert snap_dto.storageKey.startswith(f"owners/{bob.id}/projects/{bob_imp_opt.project.project.projectId}/")

        # 3. Forbidden local-only keys rejected on import
        forbidden_codes = {}
        for bad_key in ("cookies", "browserProfiles", "apiKey", "aiRequestHistory"):
            bad_pkg = dict(default_pkg)
            bad_pkg[bad_key] = {"leak": "sensitive"}
            with pytest.raises(CloudAppError) as bad_exc:
                svc.preview_package_import(bob.id, ProjectPackageImportPreviewRequest(package=bad_pkg))
            assert bad_exc.value.code == "FORBIDDEN_SYNC_FIELD"
            forbidden_codes[bad_key] = bad_exc.value.code

        # 4. Community submission packages continue using public-only whitelist (manifest.json + source.json only)
        comm_man_text = (
            REPO_ROOT / "community" / "submissions" / "fixture-novel-same-page" / "r1" / "manifest.json"
        ).read_text(encoding="utf-8")
        comm_spec_text = (
            REPO_ROOT / "community" / "submissions" / "fixture-novel-same-page" / "r1" / "source.json"
        ).read_text(encoding="utf-8")
        zip_bytes = build_deterministic_submission_zip(
            entry_id="fixture-novel-same-page",
            revision=1,
            manifest_json=comm_man_text,
            source_json=comm_spec_text,
        )
        with zipfile.ZipFile(BytesIO(zip_bytes), "r") as zf:
            names = sorted(zf.namelist())
            assert names == [
                "community/submissions/fixture-novel-same-page/r1/manifest.json",
                "community/submissions/fixture-novel-same-page/r1/source.json",
            ]

        STORAGE_BOUNDARY_ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
        STORAGE_BOUNDARY_ARTIFACT.write_text(
            json.dumps(
                {
                    "tamperDetectionCode": exc_tamper.value.code,
                    "scopeViolationCode": exc_owner.value.code,
                    "defaultPackageSamplesIncluded": default_pkg["samplesIncluded"],
                    "defaultPackageSnapshotCount": len(default_pkg["samples"]),
                    "optInSelectedSnapshotCount": len(opt_pkg["samples"]),
                    "forbiddenSyncFieldRejections": forbidden_codes,
                    "communityArchiveEntries": names,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    finally:
        engine.dispose()
