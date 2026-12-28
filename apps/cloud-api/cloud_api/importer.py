"""Cloud ProjectPackageV1 preview + atomic PostgreSQL importer with owner-checked upload objects."""

from __future__ import annotations

import base64
import json
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from core.project_package import PackageReplayScope, PackageRuleVersionEntry, PackageSampleEntry
from core.runner import PageSample, normalize_observed_redirects
from core.source_spec import SourceSpec, canonical_spec_sha256, validate_source

from .config import CloudAppError
from .db.models import (
    CloudImportUpload,
    CloudPackageSyncReceipt,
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
from .package_sync import (
    ProjectState,
    SyncBaseline,
    cloud_sample_state,
    compare_package,
    package_draft,
    package_sample_bytes,
    package_sample_state,
    read_cloud_state,
    read_package_state,
)
from .schemas import ImportPreviewResponse, ImportScopeSummary, PackageSyncConfirmResponse, PackageSyncPreviewResponse
from .storage import ObjectStorageBackend, cleanup_uncommitted_keys
from .sync_package import (
    EXCLUDED_LOCAL_ONLY_CATEGORIES,
    build_page_sample_from_bytes,
    canonical_sha256,
    issue_import_preview_token,
    parse_and_validate_package,
    resolve_version_export_bindings,
    verify_import_preview_token,
)

UPLOAD_STORAGE_PROJECT_BUCKET = "imports"
SYNC_PREVIEW_KIND = "package-sync"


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
        storage: ObjectStorageBackend,
        signing_secret: str,
        max_snapshot_bytes: int,
        max_package_bytes: int = 16 * 1024 * 1024,
        fallback_cleanup_keys: set[str] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._storage = storage
        self._signing_secret = signing_secret
        self._max_snapshot_bytes = max_snapshot_bytes
        self._max_package_bytes = max_package_bytes
        self._fallback_cleanup_keys: set[str] = fallback_cleanup_keys if fallback_cleanup_keys is not None else set()

    def _write_snapshot(
        self,
        sample: PackageSampleEntry,
        *,
        owner_id: str,
        project_id: str,
        website_id: str,
        written_storage_keys: list[str],
        snapshot_id: str | None = None,
    ) -> CloudPageSnapshot:
        sample_id = snapshot_id or str(uuid.uuid4())
        stored = self._storage.put_bytes(
            owner_id=owner_id, project_id=project_id, kind="snapshots", object_name=f"{sample_id}.html",
            data=package_sample_bytes(sample), max_bytes=self._max_snapshot_bytes,
        )
        written_storage_keys.append(stored.storage_key)
        redirects = normalize_observed_redirects(sample.observedRedirects) if sample.observedRedirects is not None else None
        return CloudPageSnapshot(
            id=sample_id, owner_id=owner_id, project_id=project_id, website_id=website_id,
            stage=sample.stage, status="captured", storage_key=stored.storage_key, sha256=stored.sha256,
            byte_size=stored.byte_size, encoding="utf-8", sample_format=sample.sampleFormat,
            page_url=sample.pageUrl, requested_url=sample.requestedUrl, request_method=sample.requestMethod,
            request_body_sha256=sample.requestBodySha256.strip().lower() if sample.requestBodySha256 else None,
            observed_redirects_json=json.dumps(redirects, ensure_ascii=False) if redirects is not None else None,
            input_kind=sample.inputKind, captured_at=_parse_iso_dt(sample.capturedAt),
        )

    @staticmethod
    def _insert_versions(
        session: Session,
        *,
        owner_id: str,
        source_id: str,
        versions: list[PackageRuleVersionEntry],
        version_ids: dict[str, str],
        snapshots: dict[str, CloudPageSnapshot],
    ) -> None:
        for version in versions:
            validation = validate_source(version.spec)
            if not validation.valid or validation.spec is None:
                raise CloudAppError(422, "INVALID_IMPORT_SOURCE_SPEC", f"Package ruleSet v{version.version} failed SourceSpec validation.")
            session.add(CloudRuleSet(
                id=version_ids[version.sourceRuleSetId], owner_id=owner_id, source_id=source_id,
                version=version.version, schema_version=version.schemaVersion,
                spec_json=json.dumps(version.spec, ensure_ascii=False),
                spec_sha256=canonical_spec_sha256(validation.spec.model_dump(mode="json")),
                parent_version_id=version_ids.get(version.parentSourceRuleSetId) if version.parentSourceRuleSetId else None,
                origin=version.origin, created_at=_parse_iso_dt(version.createdAt),
            ))
        session.flush()
        for version in versions:
            rule_set_id = version_ids[version.sourceRuleSetId]
            if version.restoredFromSourceRuleSetId or version.changeSummary:
                session.add(CloudRuleSetProvenance(
                    rule_set_id=rule_set_id, owner_id=owner_id, source_repair_id=None,
                    restored_from_version_id=version_ids.get(version.restoredFromSourceRuleSetId)
                    if version.restoredFromSourceRuleSetId else None,
                    change_summary=version.changeSummary, created_at=_parse_iso_dt(version.createdAt),
                ))
            for stage, identifier in version.stageSnapshotRefs.items():
                if snapshot := snapshots.get(identifier):
                    session.add(CloudRuleSetSample(rule_set_id=rule_set_id, stage=stage, snapshot_id=snapshot.id))
            for index, identifier in enumerate(version.contentPageSnapshotRefs, start=2):
                if snapshot := snapshots.get(identifier):
                    session.add(CloudRuleSetContentPage(
                        rule_set_id=rule_set_id, page_index=index, snapshot_id=snapshot.id, requested_url=snapshot.requested_url,
                    ))

    @staticmethod
    def _record_baseline(
        session: Session, project: CloudProject, website: CloudWebsite, source: CloudSourceModel,
        package: ProjectPackageV1,
    ) -> None:
        session.flush()
        project.package_sync_baseline_json = SyncBaseline(
            sourceProjectId=package.sourceProjectId,
            synchronizedAt=_utc_now().isoformat(),
            state=read_cloud_state(session, project, website, source),
        ).model_dump_json()

    @staticmethod
    def _sync_target(
        session: Session, owner_id: str, project_id: str, *, read_only: bool = False,
    ) -> tuple[CloudProject, CloudWebsite, CloudSourceModel]:
        project = session.get(CloudProject, project_id, with_for_update={"read": read_only})
        if project is None:
            raise CloudAppError(404, "NOT_FOUND", "云端项目不存在。")
        if project.owner_id != owner_id:
            raise CloudAppError(403, "FORBIDDEN", "无权访问该云端项目。")
        website = session.scalars(select(CloudWebsite).where(CloudWebsite.project_id == project.id)).one()
        source = session.scalars(select(CloudSourceModel).where(CloudSourceModel.project_id == project.id)).one()
        return project, website, source

    def _sync_package(
        self, session: Session, owner_id: str, upload_id: str,
    ) -> tuple[ProjectPackageV1, str, str, ProjectState]:
        raw_package, _ = self._resolve_package_source(
            owner_id=owner_id, raw_package=None, upload_id=upload_id, session=session,
        )
        package, payload_sha = parse_and_validate_package(raw_package, max_snapshot_bytes=self._max_snapshot_bytes)
        base_url = _normalize_import_base_url(package.baseUrl)
        incoming = read_package_state(package, base_url)
        try:
            for entry in [*package.versions, *package.samples]:
                _parse_iso_dt(entry.createdAt if isinstance(entry, PackageRuleVersionEntry) else entry.capturedAt)
        except ValueError as exc:
            raise CloudAppError(422, "INVALID_SYNC_PACKAGE", "正式版本或样本的时间戳无效。") from exc
        return package, payload_sha, base_url, incoming

    @staticmethod
    def _sync_scope(project_id: str, upload_id: str, payload_sha: str, target_sha: str) -> str:
        return canonical_sha256([project_id, upload_id, payload_sha, target_sha])

    def preview_package_sync(self, owner_id: str, project_id: str, upload_id: str) -> PackageSyncPreviewResponse:
        with self._session_factory() as session:
            project, website, source = self._sync_target(session, owner_id, project_id, read_only=True)
            package, payload_sha, _, incoming = self._sync_package(session, owner_id, upload_id)
            current = read_cloud_state(session, project, website, source)
            preview = compare_package(project, package, incoming, current)
            if preview.status == "PACKAGE_CHANGED" and not preview.conflicts:
                preview.previewToken = issue_import_preview_token(
                    signing_secret=self._signing_secret, owner_id=owner_id, import_kind=SYNC_PREVIEW_KIND,
                    scope_digest=self._sync_scope(project_id, upload_id, payload_sha, preview.targetStateSha256),
                )
            return preview

    def _sync_snapshots(
        self, session: Session, project: CloudProject, website: CloudWebsite,
        package: ProjectPackageV1, versions: list[PackageRuleVersionEntry], operation_sha: str,
        written_storage_keys: list[str],
    ) -> dict[str, CloudPageSnapshot]:
        wanted = {
            identifier for version in versions
            for identifier in [*version.stageSnapshotRefs.values(), *version.contentPageSnapshotRefs]
        }
        if not wanted:
            return {}
        historical_samples = select(CloudRuleSetSample.snapshot_id).union(
            select(CloudRuleSetContentPage.snapshot_id),
        )
        available = {
            cloud_sample_state(row): row
            for row in session.scalars(select(CloudPageSnapshot).where(
                CloudPageSnapshot.owner_id == project.owner_id,
                CloudPageSnapshot.project_id == project.id,
                CloudPageSnapshot.website_id == website.id,
                CloudPageSnapshot.id.in_(historical_samples),
            ).order_by(CloudPageSnapshot.id))
        }
        snapshots = {}
        for sample in package.samples:
            if sample.sourceSnapshotId not in wanted:
                continue
            signature = package_sample_state(sample)
            snapshot = available.get(signature)
            if snapshot is None:
                snapshot_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{project.id}:{operation_sha}:{signature}"))
                snapshot = self._write_snapshot(
                    sample, owner_id=project.owner_id, project_id=project.id,
                    website_id=website.id, written_storage_keys=written_storage_keys, snapshot_id=snapshot_id,
                )
                session.add(snapshot)
                available[signature] = snapshot
            else:
                self._storage.get_bytes(
                    snapshot.storage_key, expected_owner_id=project.owner_id, expected_project_id=project.id,
                    expected_sha256=snapshot.sha256, expected_byte_size=snapshot.byte_size,
                )
            snapshots[sample.sourceSnapshotId] = snapshot
        session.flush()
        return snapshots

    @staticmethod
    def _receipt_response(receipt: CloudPackageSyncReceipt, *, already_applied: bool) -> PackageSyncConfirmResponse:
        return PackageSyncConfirmResponse(
            projectId=receipt.project_id, revision=receipt.revision, appendedVersionCount=receipt.appended_version_count,
            addedSnapshotCount=receipt.added_snapshot_count, alreadyApplied=already_applied,
        )

    def confirm_package_sync(
        self, owner_id: str, project_id: str, *, upload_id: str, preview_token: str, target_state_sha256: str,
        _fail_before_commit_hook: Callable[[], None] | None = None,
    ) -> PackageSyncConfirmResponse:
        written_storage_keys: list[str] = []
        commit_attempted = False
        operation_sha = ""
        try:
            with self._session_factory() as session:
                project, website, source = self._sync_target(session, owner_id, project_id)
                package, payload_sha, base_url, incoming = self._sync_package(session, owner_id, upload_id)
                scope = self._sync_scope(project_id, upload_id, payload_sha, target_state_sha256)
                verify_import_preview_token(
                    token=preview_token, signing_secret=self._signing_secret, expected_owner_id=owner_id,
                    expected_import_kind=SYNC_PREVIEW_KIND, expected_scope_digest=scope,
                )
                operation_sha = canonical_sha256([payload_sha, target_state_sha256])
                if receipt := session.get(CloudPackageSyncReceipt, (project_id, operation_sha)):
                    return self._receipt_response(receipt, already_applied=True)
                current = read_cloud_state(session, project, website, source)
                preview = compare_package(project, package, incoming, current)
                if preview.targetStateSha256 != target_state_sha256:
                    raise CloudAppError(409, "SYNC_TARGET_CHANGED", "云端项目在预览后发生变化，请重新预览。")
                if preview.status != "PACKAGE_CHANGED" or preview.conflicts:
                    raise CloudAppError(409, "SYNC_CONFLICT", "此项目包无法安全追加，请查看同步差异。")

                existing_ids = dict(session.execute(
                    select(CloudRuleSet.version, CloudRuleSet.id).where(CloudRuleSet.source_id == source.id)
                ).all())
                added = sorted(
                    (v for v in package.versions if v.version not in existing_ids), key=lambda item: item.version,
                )
                version_ids = {
                    v.sourceRuleSetId: existing_ids.get(v.version) or str(uuid.uuid4()) for v in package.versions
                }
                snapshots = self._sync_snapshots(session, project, website, package, added, operation_sha, written_storage_keys)
                self._insert_versions(
                    session, owner_id=owner_id, source_id=source.id, versions=added,
                    version_ids=version_ids, snapshots=snapshots,
                )
                current_number = incoming.fields["currentVersionNumber"]
                if current_version := next((v for v in package.versions if v.version == current_number), None):
                    source.current_version_id = version_ids[current_version.sourceRuleSetId]
                if preview.packageChanges.draftFields:
                    draft = package_draft(package)
                    source.draft_spec_json = json.dumps(draft, ensure_ascii=False) if draft else None
                    source.draft_updated_at = _utc_now()
                project.name = package.projectName
                website.base_url = base_url
                website.fetch_strategy = package.fetchStrategy
                project.revision += 1
                project.updated_at = _utc_now()
                self._record_baseline(session, project, website, source, package)
                receipt = CloudPackageSyncReceipt(
                    project_id=project_id, confirmation_sha256=operation_sha, revision=project.revision,
                    appended_version_count=len(added), added_snapshot_count=len(written_storage_keys),
                )
                session.add(receipt)
                session.flush()
                if _fail_before_commit_hook is not None:
                    _fail_before_commit_hook()
                commit_attempted = True
                session.commit()
                return self._receipt_response(receipt, already_applied=False)
        except Exception:
            if commit_attempted or written_storage_keys:
                # Serialize cleanup with retries of the same operation, whose object names are stable.
                with self._session_factory() as recovery:
                    recovery.get(CloudProject, project_id, with_for_update=True)
                    if receipt := recovery.get(CloudPackageSyncReceipt, (project_id, operation_sha)):
                        return self._receipt_response(receipt, already_applied=True)
                    cleanup_uncommitted_keys(
                        self._storage,
                        self._session_factory,
                        written_storage_keys,
                        fallback_queue=self._fallback_cleanup_keys,
                    )
            raise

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
                cleanup_uncommitted_keys(
                    self._storage,
                    self._session_factory,
                    [stored.storage_key],
                    fallback_queue=self._fallback_cleanup_keys,
                )
                raise
            session.refresh(row)
        return row

    def _resolve_package_source(
        self,
        *,
        owner_id: str,
        raw_package: dict[str, Any] | None,
        upload_id: str | None,
        session: Session | None = None,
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
        with (nullcontext(session) if session is not None else self._session_factory()) as reader:
            upload_row = reader.get(CloudImportUpload, upload_id)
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

    @staticmethod
    def _validate_package_sample_refs(pkg: ProjectPackageV1) -> None:
        if not pkg.samplesIncluded:
            return
        pkg_sample_ids = {s.sourceSnapshotId for s in pkg.samples}
        for v in sorted(pkg.versions, key=lambda item: item.version):
            for st_name, st_snap_id in v.stageSnapshotRefs.items():
                if st_snap_id not in pkg_sample_ids:
                    raise CloudAppError(
                        422,
                        "MISSING_STAGE_SNAPSHOT",
                        f"Package version v{v.version} references stage '{st_name}' snapshot '{st_snap_id}' missing from package samples.",
                        field_path=f"package.versions[{v.version}].stageSnapshotRefs.{st_name}",
                    )
            for idx, cp_id in enumerate(v.contentPageSnapshotRefs, start=2):
                if cp_id not in pkg_sample_ids:
                    raise CloudAppError(
                        422,
                        "MISSING_CONTINUATION_SNAPSHOT",
                        f"Package version v{v.version} references continuation snapshot '{cp_id}' (page {idx}) missing from package samples.",
                        field_path=f"package.versions[{v.version}].contentPageSnapshotRefs",
                    )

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
        self._validate_package_sample_refs(pkg)
        sample_refs_count = sum(len(v.stageSnapshotRefs) + len(v.contentPageSnapshotRefs) for v in pkg.versions)
        diagnostics: list[str] = list(pkg.exportDiagnostics)
        version_replay_scopes: dict[int, PackageReplayScope] = {}
        if not pkg.samplesIncluded:
            version_replay_scopes = dict.fromkeys((v.version for v in pkg.versions), "NO_SAMPLES")
            diagnostics.append("未携带样本数据（samplesIncluded=false），仅同步规则版本与元数据。")
        else:
            imported_samples_by_id: dict[str, PageSample] = {}
            for s in pkg.samples:
                raw_bytes = base64.b64decode(s.htmlBase64.encode("ascii"), validate=True)
                imported_samples_by_id[s.sourceSnapshotId] = build_page_sample_from_bytes(
                    raw=raw_bytes,
                    page_url=s.pageUrl,
                    requested_url=s.requestedUrl,
                    stage=s.stage,
                    input_kind=s.inputKind,
                    encoding=s.encoding,
                    sample_format=s.sampleFormat,
                    expected_sha256=s.sha256,
                    expected_byte_size=s.byteSize,
                    request_method=s.requestMethod,
                    request_body_sha256=s.requestBodySha256,
                    observed_redirects=s.observedRedirects,
                )
            included_ids = set(imported_samples_by_id.keys())
            for v in sorted(pkg.versions, key=lambda item: item.version):
                if v.omittedStageBindings or v.omittedContentPageCount > 0:
                    calc_scope = (
                        "PARTIAL_SAMPLES_ONLY" if v.stageSnapshotRefs or v.contentPageSnapshotRefs else "NO_SAMPLES"
                    )
                    version_replay_scopes[v.version] = calc_scope
                    if not pkg.exportDiagnostics:
                        msg = (
                            f"版本 v{v.version} 缺少绑定样本（omittedStages={','.join(v.omittedStageBindings) or '-'}, "
                            f"omittedContentPages={v.omittedContentPageCount}, replayScope={calc_scope}）。"
                        )
                        if msg not in diagnostics:
                            diagnostics.append(msg)
                    if calc_scope != v.replayScope:
                        mismatch_msg = (
                            f"版本 v{v.version} 导入实测可重放范围为 {calc_scope}（包声明={v.replayScope}）。"
                        )
                        if mismatch_msg not in diagnostics:
                            diagnostics.append(mismatch_msg)
                    continue

                _, _, _, _, calc_scope, calc_diags = resolve_version_export_bindings(
                    version=v.version,
                    spec_dict=v.spec,
                    raw_stage_refs=v.stageSnapshotRefs,
                    raw_cp_refs=v.contentPageSnapshotRefs,
                    include_samples=True,
                    included_sample_ids=included_ids,
                    exported_samples_by_id=imported_samples_by_id,
                )
                version_replay_scopes[v.version] = calc_scope
                for msg in calc_diags:
                    if msg not in diagnostics:
                        diagnostics.append(msg)
                if calc_scope != v.replayScope:
                    mismatch_msg = (
                        f"版本 v{v.version} 导入实测可重放范围为 {calc_scope}（包声明={v.replayScope}）。"
                    )
                    if mismatch_msg not in diagnostics:
                        diagnostics.append(mismatch_msg)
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
            versionReplayScopes=version_replay_scopes,
            diagnostics=diagnostics,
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
        self._validate_package_sample_refs(pkg)
        rs_id_map: dict[str, str] = {v.sourceRuleSetId: str(uuid.uuid4()) for v in sorted_versions}
        written_storage_keys: list[str] = []

        try:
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
                draft_payload = package_draft(pkg)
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

                stored_snapshots = [
                    (sample.sourceSnapshotId, self._write_snapshot(
                        sample, owner_id=owner_id, project_id=new_project_id,
                        website_id=new_website_id, written_storage_keys=written_storage_keys,
                    ))
                    for sample in pkg.samples
                ]
                snapshots = dict(stored_snapshots)
                session.add_all(snapshot for _, snapshot in stored_snapshots)
                session.flush()
                self._insert_versions(
                    session, owner_id=owner_id, source_id=new_source_id, versions=sorted_versions,
                    version_ids=rs_id_map, snapshots=snapshots,
                )
                current = next(
                    (version for version in sorted_versions if version.version == pkg.currentVersionNumber),
                    sorted_versions[-1] if sorted_versions else None,
                )
                if current is not None:
                    src.current_version_id = rs_id_map[current.sourceRuleSetId]
                self._record_baseline(session, proj, site, src, pkg)

                if _fail_before_commit_hook is not None:
                    _fail_before_commit_hook()

                session.commit()
        except IntegrityError as exc:
            cleanup_uncommitted_keys(
                self._storage,
                self._session_factory,
                written_storage_keys,
                fallback_queue=self._fallback_cleanup_keys,
            )
            raise CloudAppError(
                409,
                "DUPLICATE_IMPORT",
                f"Package '{pkg.sourceProjectId}' was already imported under fingerprint '{import_fp}'.",
            ) from exc
        except Exception:
            cleanup_uncommitted_keys(
                self._storage,
                self._session_factory,
                written_storage_keys,
                fallback_queue=self._fallback_cleanup_keys,
            )
            raise

        rewritten = {
            "projectId": {"from": pkg.sourceProjectId, "to": new_project_id},
            "websiteId": new_website_id,
            "sourceId": new_source_id,
            "ruleSetIds": rs_id_map,
            "snapshotIds": {identifier: snapshot.id for identifier, snapshot in snapshots.items()},
        }
        return new_project_id, len(sorted_versions), len(snapshots), rewritten, import_fp
