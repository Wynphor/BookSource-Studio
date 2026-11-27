"""Cloud ProjectPackageV1 preview + atomic PostgreSQL importer with owner-checked upload objects."""

from __future__ import annotations

import base64
import json
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from core.source_spec import SourceSpec, canonical_spec_sha256, validate_source

from .config import CloudAppError
from .db.models import (
    CloudImportUpload,
    CloudPageSnapshot,
    CloudProject,
    CloudProjectCommunityOrigin,
    CloudRuleSet,
    CloudRuleSetProvenance,
    CloudRuleSetSample,
    CloudSourceModel,
    CloudWebsite,
)
from .schemas import ImportPreviewResponse, ImportScopeSummary
from .storage import PrivateObjectStorage
from .sync_package import (
    EXCLUDED_LOCAL_ONLY_CATEGORIES,
    canonical_sha256,
    issue_import_preview_token,
    parse_and_validate_package,
    verify_import_preview_token,
)

UPLOAD_STORAGE_PROJECT_BUCKET = "imports"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso_dt(value: str | None) -> datetime:
    if not value:
        return _utc_now()
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _normalize_import_base_url(base_url: str) -> str:
    clean = base_url.strip().rstrip("/")
    if not (clean.startswith("https://") or clean.startswith("http://")):
        raise CloudAppError(422, "INVALID_BASE_URL", f"Unsupported website baseUrl '{base_url}'.")
    return clean


def _build_import_fingerprint(kind: str, payload_sha: str, import_key: str | None) -> str:
    if import_key and import_key.strip():
        return f"{kind}:{import_key.strip()}"
    return f"{kind}:{payload_sha[:48]}"


class CloudImporter:
    """Handles owner-verified package uploads, strict preview binding, and atomic PostgreSQL commits."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        storage: PrivateObjectStorage,
        signing_secret: str,
        max_snapshot_bytes: int,
        max_package_bytes: int = 16 * 1024 * 1024,
    ) -> None:
        self._session_factory = session_factory
        self._storage = storage
        self._signing_secret = signing_secret
        self._max_snapshot_bytes = max_snapshot_bytes
        self._max_package_bytes = max_package_bytes

    def _find_existing_import(self, owner_id: str, import_fingerprint: str) -> CloudProject | None:
        with self._session_factory() as session:
            return session.execute(
                select(CloudProject).where(
                    CloudProject.owner_id == owner_id,
                    CloudProject.import_fingerprint == import_fingerprint,
                )
            ).scalar_one_or_none()

    def stage_package_upload(self, *, owner_id: str, raw_package: dict[str, Any]) -> CloudImportUpload:
        pkg, _ = parse_and_validate_package(raw_package, max_snapshot_bytes=self._max_snapshot_bytes)
        canonical_bytes = json.dumps(
            pkg.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        upload_id = str(uuid.uuid4())
        stored = self._storage.put_bytes(
            owner_id=owner_id,
            project_id=UPLOAD_STORAGE_PROJECT_BUCKET,
            kind="uploads",
            object_name=f"{upload_id}.json",
            data=canonical_bytes,
            max_bytes=self._max_package_bytes,
        )
        now = _utc_now()
        row = CloudImportUpload(
            id=upload_id,
            owner_id=owner_id,
            storage_key=stored.storage_key,
            sha256=stored.sha256,
            byte_size=stored.byte_size,
            created_at=now,
        )
        with self._session_factory() as session:
            session.add(row)
            try:
                session.commit()
            except Exception:
                session.rollback()
                self._storage.delete_key(stored.storage_key)
                raise
            session.refresh(row)
        return row

    def _resolve_package_source(
        self,
        *,
        owner_id: str,
        raw_package: dict[str, Any] | None,
        upload_id: str | None,
    ) -> tuple[dict[str, Any], str]:
        if (raw_package is None) == (upload_id is None):
            raise CloudAppError(
                422,
                "INVALID_IMPORT_SOURCE",
                "Specify exactly one of 'package' or 'uploadId'.",
            )
        if raw_package is not None:
            return raw_package, "inline"

        assert upload_id is not None
        with self._session_factory() as session:
            upload_row = session.get(CloudImportUpload, upload_id)
            if upload_row is None:
                raise CloudAppError(404, "NOT_FOUND", f"Import upload '{upload_id}' was not found.")
            if upload_row.owner_id != owner_id:
                raise CloudAppError(
                    403,
                    "FORBIDDEN",
                    f"Access denied to import upload '{upload_id}'.",
                )
            raw_bytes = self._storage.get_bytes(
                upload_row.storage_key,
                expected_owner_id=owner_id,
                expected_project_id=UPLOAD_STORAGE_PROJECT_BUCKET,
                expected_sha256=upload_row.sha256,
                expected_byte_size=upload_row.byte_size,
            )
        return json.loads(raw_bytes.decode("utf-8")), "upload"

    def preview_package_import(
        self,
        *,
        owner_id: str,
        raw_package: dict[str, Any] | None = None,
        upload_id: str | None = None,
        import_key: str | None = None,
    ) -> ImportPreviewResponse:
        resolved_pkg, source_kind = self._resolve_package_source(
            owner_id=owner_id,
            raw_package=raw_package,
            upload_id=upload_id,
        )
        pkg, payload_sha = parse_and_validate_package(
            resolved_pkg, max_snapshot_bytes=self._max_snapshot_bytes
        )
        base_url = _normalize_import_base_url(pkg.baseUrl)
        for v in sorted(pkg.versions, key=lambda item: item.version):
            val = validate_source(v.spec)
            if not val.valid:
                raise CloudAppError(
                    422,
                    "INVALID_IMPORT_SOURCE_SPEC",
                    f"Package ruleSet v{v.version} failed SourceSpec validation.",
                )

        import_fp = _build_import_fingerprint("package", payload_sha, import_key)
        existing = self._find_existing_import(owner_id, import_fp)
        scope_digest = canonical_sha256(
            {
                "fp": import_fp,
                "payload": payload_sha,
                "kind": "package",
                "sourceKind": source_kind,
                "uploadId": upload_id,
            }
        )
        token = issue_import_preview_token(
            signing_secret=self._signing_secret,
            owner_id=owner_id,
            import_kind="package",
            scope_digest=scope_digest,
        )
        parent_links = sum(1 for v in pkg.versions if v.parentSourceRuleSetId)
        prov_count = sum(1 for v in pkg.versions if v.restoredFromSourceRuleSetId or v.changeSummary)
        sample_refs_count = sum(len(v.stageSnapshotRefs) for v in pkg.versions)
        return ImportPreviewResponse(
            previewToken=token,
            alreadyImported=existing is not None,
            existingProjectId=existing.id if existing is not None else None,
            scope=ImportScopeSummary(
                importKind="package",
                sourceKind=source_kind,  # type: ignore[arg-type]
                uploadId=upload_id,
                sourceProjectId=pkg.sourceProjectId,
                projectName=pkg.projectName,
                baseUrl=base_url,
                sourceSchemaRevision=f"package_v{pkg.packageVersion}",
                payloadSha256=payload_sha,
                importFingerprint=import_fp,
                ruleVersionCount=len(pkg.versions),
                versionNumbers=[v.version for v in pkg.versions],
                parentLinksCount=parent_links,
                provenanceCount=prov_count,
                communityOriginPresent=pkg.communityOrigin is not None,
                samplesIncluded=pkg.samplesIncluded,
                sampleRefsCount=sample_refs_count,
                sampleFilesCount=len(pkg.samples),
                excludedLocalOnlyCategories=list(EXCLUDED_LOCAL_ONLY_CATEGORIES),
                targetIdRewritten=True,
            ),
            diagnostics=(
                []
                if pkg.samplesIncluded
                else ["未携带样本数据（samplesIncluded=false），仅同步规则版本与元数据。"]
            ),
        )

    def confirm_package_import(
        self,
        *,
        owner_id: str,
        preview_token: str,
        raw_package: dict[str, Any] | None = None,
        upload_id: str | None = None,
        import_key: str | None = None,
        _fail_before_commit_hook: Callable[[], None] | None = None,
    ) -> tuple[str, int, int, dict[str, Any], str]:
        resolved_pkg, source_kind = self._resolve_package_source(
            owner_id=owner_id,
            raw_package=raw_package,
            upload_id=upload_id,
        )
        pkg, payload_sha = parse_and_validate_package(
            resolved_pkg, max_snapshot_bytes=self._max_snapshot_bytes
        )
        base_url = _normalize_import_base_url(pkg.baseUrl)
        import_fp = _build_import_fingerprint("package", payload_sha, import_key)
        scope_digest = canonical_sha256(
            {
                "fp": import_fp,
                "payload": payload_sha,
                "kind": "package",
                "sourceKind": source_kind,
                "uploadId": upload_id,
            }
        )
        verify_import_preview_token(
            token=preview_token,
            signing_secret=self._signing_secret,
            expected_owner_id=owner_id,
            expected_import_kind="package",
            expected_scope_digest=scope_digest,
        )

        now = _utc_now()
        new_project_id = str(uuid.uuid4())
        new_website_id = str(uuid.uuid4())
        new_source_id = str(uuid.uuid4())
        sorted_versions = sorted(pkg.versions, key=lambda v: v.version)
        rs_id_map: dict[str, str] = {v.sourceRuleSetId: str(uuid.uuid4()) for v in sorted_versions}
        snap_id_map: dict[str, str] = {}
        written_storage_keys: list[str] = []

        try:
            stored_samples: list[tuple[str, Any, str]] = []
            for sample in pkg.samples:
                raw = base64.b64decode(sample.htmlBase64.encode("ascii"), validate=True)
                new_snap_id = str(uuid.uuid4())
                snap_id_map[sample.sourceSnapshotId] = new_snap_id
                stored = self._storage.put_bytes(
                    owner_id=owner_id,
                    project_id=new_project_id,
                    kind="snapshots",
                    object_name=f"{new_snap_id}.html",
                    data=raw,
                    expected_sha256=sample.sha256,
                    expected_byte_size=sample.byteSize,
                    max_bytes=self._max_snapshot_bytes,
                )
                written_storage_keys.append(stored.storage_key)
                stored_samples.append((new_snap_id, sample, stored.storage_key))

            with self._session_factory() as session:
                proj = CloudProject(
                    id=new_project_id,
                    owner_id=owner_id,
                    name=pkg.projectName,
                    kind=pkg.kind,
                    revision=1,
                    import_fingerprint=import_fp,
                    created_at=now,
                    updated_at=now,
                )
                site = CloudWebsite(
                    id=new_website_id,
                    owner_id=owner_id,
                    project_id=new_project_id,
                    base_url=base_url,
                    fetch_strategy=pkg.fetchStrategy,
                    created_at=now,
                )
                draft_payload = pkg.draftSpec or (sorted_versions[-1].spec if sorted_versions else None)
                src = CloudSourceModel(
                    id=new_source_id,
                    owner_id=owner_id,
                    project_id=new_project_id,
                    website_id=new_website_id,
                    current_version_id=None,
                    draft_spec_json=json.dumps(draft_payload, ensure_ascii=False) if draft_payload else None,
                    draft_samples_json="{}",
                    draft_updated_at=now,
                    created_at=now,
                )
                session.add_all([proj, site, src])
                session.flush()

                if pkg.communityOrigin is not None:
                    co = pkg.communityOrigin
                    session.add(
                        CloudProjectCommunityOrigin(
                            project_id=new_project_id,
                            owner_id=owner_id,
                            community_entry_id=co.communityEntryId,
                            community_revision=co.communityRevision,
                            community_spec_sha256=co.communitySpecSha256,
                            community_name=co.communityName,
                            community_contributor=co.communityContributor,
                            community_license=co.communityLicense,
                            imported_spec_json=json.dumps(co.importedSpec, ensure_ascii=False),
                            imported_at=_parse_iso_dt(co.importedAt),
                        )
                    )

                for new_snap_id, sample, storage_key in stored_samples:
                    session.add(
                        CloudPageSnapshot(
                            id=new_snap_id,
                            owner_id=owner_id,
                            project_id=new_project_id,
                            website_id=new_website_id,
                            stage=sample.stage,
                            status="captured",
                            storage_key=storage_key,
                            sha256=sample.sha256,
                            byte_size=sample.byteSize,
                            encoding=sample.encoding,
                            page_url=sample.pageUrl,
                            input_kind=sample.inputKind,
                            captured_at=_parse_iso_dt(sample.capturedAt),
                        )
                    )
                session.flush()

                current_target_id: str | None = None
                for v in sorted_versions:
                    val = validate_source(v.spec)
                    if not val.valid:
                        raise CloudAppError(
                            422,
                            "INVALID_IMPORT_SOURCE_SPEC",
                            f"Package ruleSet v{v.version} failed SourceSpec validation.",
                        )
                    new_rs_id = rs_id_map[v.sourceRuleSetId]
                    session.add(
                        CloudRuleSet(
                            id=new_rs_id,
                            owner_id=owner_id,
                            source_id=new_source_id,
                            version=v.version,
                            schema_version=v.schemaVersion,
                            spec_json=json.dumps(v.spec, ensure_ascii=False),
                            spec_sha256=canonical_spec_sha256(SourceSpec.model_validate(v.spec).model_dump(mode="json")),
                            parent_version_id=(
                                rs_id_map.get(v.parentSourceRuleSetId) if v.parentSourceRuleSetId else None
                            ),
                            origin=v.origin,
                            created_at=_parse_iso_dt(v.createdAt),
                        )
                    )
                    if pkg.currentVersionNumber == v.version:
                        current_target_id = new_rs_id
                session.flush()

                for v in sorted_versions:
                    new_rs_id = rs_id_map[v.sourceRuleSetId]
                    if v.restoredFromSourceRuleSetId or v.changeSummary:
                        session.add(
                            CloudRuleSetProvenance(
                                rule_set_id=new_rs_id,
                                owner_id=owner_id,
                                source_repair_id=None,
                                restored_from_version_id=(
                                    rs_id_map.get(v.restoredFromSourceRuleSetId)
                                    if v.restoredFromSourceRuleSetId
                                    else None
                                ),
                                change_summary=v.changeSummary,
                                created_at=_parse_iso_dt(v.createdAt),
                            )
                        )
                    for stage, old_snap_id in v.stageSnapshotRefs.items():
                        new_snap_id = snap_id_map.get(old_snap_id)
                        if new_snap_id:
                            session.add(
                                CloudRuleSetSample(
                                    rule_set_id=new_rs_id,
                                    stage=stage,
                                    snapshot_id=new_snap_id,
                                )
                            )

                if current_target_id is not None:
                    src.current_version_id = current_target_id
                elif sorted_versions:
                    src.current_version_id = rs_id_map[sorted_versions[-1].sourceRuleSetId]

                if _fail_before_commit_hook is not None:
                    _fail_before_commit_hook()

                session.commit()
        except IntegrityError as exc:
            for key in written_storage_keys:
                self._storage.delete_key(key)
            raise CloudAppError(
                409,
                "DUPLICATE_IMPORT",
                f"Package '{pkg.sourceProjectId}' was already imported under fingerprint '{import_fp}'.",
            ) from exc
        except Exception:
            for key in written_storage_keys:
                self._storage.delete_key(key)
            raise

        rewritten = {
            "projectId": {"from": pkg.sourceProjectId, "to": new_project_id},
            "websiteId": new_website_id,
            "sourceId": new_source_id,
            "ruleSetIds": rs_id_map,
            "snapshotIds": snap_id_map,
        }
        return new_project_id, len(sorted_versions), len(snap_id_map), rewritten, import_fp
