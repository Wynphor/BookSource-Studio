"""Read-only project backup and transactional restore into a new local project."""

from __future__ import annotations

import base64
import json
import math
import re
import secrets
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from core.project_package import (
    PackageReplayScope,
    PackageRuleVersionEntry,
    ProjectPackageError,
    build_page_sample_from_bytes,
    canonical_sha256,
    issue_import_preview_token,
    parse_and_validate_package,
    resolve_version_export_bindings,
    scan_forbidden_sync_keys,
    verify_import_preview_token,
)
from core.runner import MAX_SAMPLE_BYTES, PageSample, normalize_observed_redirects
from core.source_spec import canonical_spec_sha256, parse_http_url_origin, validate_source
from core.sqlite_package import read_project_database, read_sqlite_project_package

from ..ai import ManagedCredentialStore, ProviderRouter
from ..backup_schemas import (
    BackupBindings,
    BackupReplaySummary,
    BackupSampleOption,
    LocalProjectBackupV1,
    ProjectBackupResponse,
    ProjectBackupScope,
    ProjectRestorePreviewResponse,
    ProjectRestoreResponse,
)
from ..db.models import (
    AiProvider,
    ContentPageAlias,
    PageSnapshot,
    Project,
    ProjectCommunityOrigin,
    RuleSet,
    RuleSetContentPage,
    RuleSetProvenance,
    RuleSetSample,
    SnapshotRequestEvidence,
    SourceModel,
    Website,
)
from ..db.session import write_snapshot_atomic
from ..security import EngineAppError
from .workbench import BOOK_URL_STAGES, STAGES, WorkbenchService, _default_draft_spec, _validate_https_base_url

MAX_BACKUP_BYTES = 16 * 1024 * 1024
RESTORE_PREVIEW_PATH = "/api/v1/projects/restore/preview"
RESTORE_CONFIRM_PATH = "/api/v1/projects/restore/confirm"

_LOCAL_PATH = re.compile(
    r"""file://|(?:^|[\s"'=(>])(?:[a-z]:[\\/]|\\\\[^\\\s]+\\|/(?:Users|home|tmp|private|var|etc)/)""",
    re.IGNORECASE,
)
_LOCAL_ONLY_FIELDS = {
    "log", "logs", "diagnostics", "snapshotpath", "relpath", "absolutepath",
    "systemcredentials", "password", "authorization", "setcookie",
}


def _iso_datetime(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _invalid(message: str, field_path: str = "package") -> EngineAppError:
    return EngineAppError(422, "INVALID_LOCAL_BACKUP", message, field_path=field_path)


def _validate_privacy(value: Any, ai_provider: ProviderRouter) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if key.lower().replace("_", "") in _LOCAL_ONLY_FIELDS:
                raise _invalid("备份包含本机专用字段。")
            _validate_privacy(key, ai_provider)
            _validate_privacy(child, ai_provider)
    elif isinstance(value, list):
        for child in value:
            _validate_privacy(child, ai_provider)
    elif isinstance(value, str):
        if _LOCAL_PATH.search(value) or ai_provider.redact(value) != value:
            raise _invalid("规则、元数据或所选样本包含本机路径或已知 AI 密钥。")
    elif isinstance(value, float) and not math.isfinite(value):
        raise _invalid("备份必须包含有效的 JSON 数值。")


def _replay_summary(
    version: int | None, spec: dict[str, Any] | None, bindings: BackupBindings, samples: dict[str, PageSample],
) -> BackupReplaySummary:
    included_stages = [stage for stage in STAGES if stage in bindings.stageSnapshotRefs]
    page_count = len(bindings.contentPageSnapshotRefs)
    diagnostics: list[str] = []
    replay: PackageReplayScope = "NO_SAMPLES"
    if included_stages or page_count:
        replay = "PARTIAL_SAMPLES_ONLY"
        if spec is not None and validate_source(spec).valid and not bindings.omittedContentPageCount:
            # A bound detail/TOC/content set can replay a chapter through the book URL entry.
            _, _, _, _, replay, diagnostics = resolve_version_export_bindings(
                version=version or 0,
                spec_dict=spec,
                raw_stage_refs=bindings.stageSnapshotRefs,
                raw_cp_refs=bindings.contentPageSnapshotRefs,
                include_samples=True,
                included_sample_ids=set(samples),
                exported_samples_by_id=samples,
                required_stages=BOOK_URL_STAGES,
            )
            if version is None:
                diagnostics = [diagnostic.replace("版本 v0", "草稿", 1) for diagnostic in diagnostics]
    return BackupReplaySummary(
        version=version,
        includedStages=included_stages,
        missingStages=[stage for stage in STAGES if stage not in included_stages],
        includedContentPages=page_count,
        omittedContentPages=bindings.omittedContentPageCount,
        replayScope=replay,
        diagnostics=diagnostics,
    )


class ProjectBackupService:
    def __init__(
        self,
        db_path: Path,
        snapshots_dir: Path,
        session_factory: sessionmaker[Session],
        credential_store: ManagedCredentialStore,
        ai_provider: ProviderRouter,
    ) -> None:
        self._db_path = db_path
        self._snapshots_dir = snapshots_dir
        self._session_factory = session_factory
        self._credential_store = credential_store
        self._ai_provider = ai_provider
        self._signing_secret = secrets.token_urlsafe(32)

    @staticmethod
    def _read_draft_bindings(conn: sqlite3.Connection, project_id: str) -> tuple[dict[str, str], list[str], str | None, str]:
        row = conn.execute(
            """
            SELECT s.id, s.draft_samples_json, p.content_pages_json, w.entry_book_url
            FROM source_models s
            JOIN websites w ON w.id = s.website_id
            LEFT JOIN source_draft_content_pages p ON p.source_id = s.id
            WHERE s.project_id = ?
            """,
            (project_id,),
        ).fetchone()
        if row is None:
            raise EngineAppError(404, "PROJECT_NOT_FOUND", "找不到本地项目。")
        return (
            json.loads(row["draft_samples_json"] or "{}"),
            json.loads(row["content_pages_json"] or "[]"),
            row["entry_book_url"],
            row["id"],
        )

    def list_samples(self, project_id: str) -> list[BackupSampleOption]:
        with read_project_database(self._db_path) as conn:
            stages, pages, _, source_id = self._read_draft_bindings(conn, project_id)
            usage = {snapshot_id: ["草稿阶段样本"] for snapshot_id in stages.values()}
            for index, snapshot_id in enumerate(pages, start=2):
                usage.setdefault(snapshot_id, []).append(f"草稿续页 {index}")
            for row in conn.execute(
                """
                SELECT r.version, s.snapshot_id, NULL AS page_index
                FROM rule_sets r JOIN rule_set_samples s ON s.rule_set_id = r.id WHERE r.source_id = ?
                UNION ALL
                SELECT r.version, p.snapshot_id, p.page_index
                FROM rule_sets r JOIN rule_set_content_pages p ON p.rule_set_id = r.id WHERE r.source_id = ?
                ORDER BY version, page_index
                """,
                (source_id, source_id),
            ):
                role = f"v{row['version']} 续页 {row['page_index']}" if row["page_index"] else f"v{row['version']} 阶段样本"
                usage.setdefault(row["snapshot_id"], []).append(role)
            return [
                BackupSampleOption(
                    snapshotId=row["id"], stage=row["stage"], pageUrl=row["page_url"],
                    capturedAt=_iso_datetime(row["captured_at"]).isoformat(), byteSize=row["byte_size"],
                    usage=usage.get(row["id"], []),
                )
                for row in conn.execute(
                    """
                    SELECT s.id, s.stage, s.page_url, s.captured_at, s.byte_size
                    FROM page_snapshots s JOIN websites w ON s.website_id = w.id
                    WHERE w.project_id = ? ORDER BY s.captured_at DESC, s.id
                    """,
                    (project_id,),
                )
            ]

    def export(self, project_id: str, snapshot_ids: list[str]) -> ProjectBackupResponse:
        try:
            with read_project_database(self._db_path) as conn:
                stages, pages, book_url, source_id = self._read_draft_bindings(conn, project_id)
                package, _ = read_sqlite_project_package(
                    conn,
                    snapshots_dir=self._snapshots_dir,
                    source_project_id=project_id,
                    include_samples=bool(snapshot_ids),
                    snapshot_ids=snapshot_ids,
                    max_sample_total_bytes=MAX_BACKUP_BYTES * 3 // 4,
                )
            current = next((v for v in package.versions if v.version == package.currentVersionNumber), None)
            if package.draftSpec is None:
                package.draftSpec = (
                    current.spec if current else _default_draft_spec(source_id, package.projectName, package.baseUrl)
                )
            included_ids = {sample.sourceSnapshotId for sample in package.samples}
            backup = LocalProjectBackupV1(
                backupVersion=1, projectPackage=package, entryBookUrl=book_url,
                draftBindings=BackupBindings(
                    stageSnapshotRefs={stage: sid for stage, sid in stages.items() if sid in included_ids},
                    contentPageSnapshotRefs=[sid for sid in pages if sid in included_ids],
                    omittedStageBindings=[stage for stage in STAGES if stage in stages and stages[stage] not in included_ids],
                    omittedContentPageCount=sum(sid not in included_ids for sid in pages),
                ),
            )
            if len(backup.model_dump_json().encode("utf-8")) + 4096 > MAX_BACKUP_BYTES:
                raise EngineAppError(413, "BACKUP_TOO_LARGE", "备份超出大小限制，请减少所选样本。")
            _, samples = self._validate(backup.model_dump(mode="json"))
            return ProjectBackupResponse(backup=backup, scope=self._scope(backup, samples))
        except ProjectPackageError as exc:
            # The CLI may report filesystem paths for local troubleshooting.
            message = "所选样本无法读取或完整性校验失败。" if "SNAPSHOT" in exc.code else "无法生成项目备份。"
            raise EngineAppError(exc.status_code, exc.code, message, exc.field_path) from exc
        except (OSError, ValueError) as exc:
            raise _invalid("本地项目或所选样本无法导出。") from exc

    def _validate(self, raw: dict[str, Any]) -> tuple[LocalProjectBackupV1, dict[str, PageSample]]:
        try:
            scan_forbidden_sync_keys(raw)
            if "backupVersion" in raw:
                backup = LocalProjectBackupV1.model_validate(raw)
                raw_package = raw["projectPackage"]
            else:
                raw_package = raw
                backup = LocalProjectBackupV1(backupVersion=1, projectPackage=raw)
            package, _ = parse_and_validate_package(raw_package, max_snapshot_bytes=MAX_SAMPLE_BYTES)
        except ProjectPackageError as exc:
            raise EngineAppError(exc.status_code, exc.code, "备份结构或样本摘要校验失败。", exc.field_path) from exc
        except (ValidationError, ValueError, OverflowError, RecursionError) as exc:
            raise _invalid("备份结构校验失败。") from exc

        with self._session_factory() as session:
            refs = list(session.scalars(select(AiProvider.credential_ref)))
        self._credential_store.prime_redaction_secrets(refs)
        _validate_privacy(raw, self._ai_provider)
        _validate_https_base_url(package.baseUrl)
        if backup.entryBookUrl is not None:
            WorkbenchService._validate_https_book_url(backup.entryBookUrl, expected_base_url=package.baseUrl)
        if not package.projectName.strip() or len(package.projectName) > 120:
            raise _invalid("项目名称必须为 1 至 120 个字符。", "package.projectName")

        versions = {version.sourceRuleSetId: version.version for version in package.versions}
        numbers = set(versions.values())
        if len(versions) != len(package.versions) or len(numbers) != len(versions):
            raise _invalid("正式版本 ID 或版本号重复。", "package.versions")
        if package.currentVersionNumber is not None and package.currentVersionNumber not in numbers:
            raise _invalid("当前版本引用不存在。", "package.currentVersionNumber")
        for version in package.versions:
            if (
                not 1 <= version.version < 2**63 - 1 or version.schemaVersion != 1
                or not validate_source(version.spec).valid
                or canonical_spec_sha256(version.spec) != version.specSha256.lower()
            ):
                raise _invalid(f"正式版本 v{version.version} 的规则或摘要无效。", "package.versions")
            for reference in (version.parentSourceRuleSetId, version.restoredFromSourceRuleSetId):
                if reference is not None and versions.get(reference, version.version) >= version.version:
                    raise _invalid(f"正式版本 v{version.version} 的历史引用无效。", "package.versions")

        if package.communityOrigin is not None:
            origin = package.communityOrigin
            if (
                not validate_source(origin.importedSpec).valid
                or canonical_spec_sha256(origin.importedSpec) != origin.communitySpecSha256.lower()
            ):
                raise _invalid("社区来源的规则或摘要无效。", "package.communityOrigin")

        samples: dict[str, PageSample] = {}
        try:
            _iso_datetime(package.exportedAt)
            for version in package.versions:
                _iso_datetime(version.createdAt)
            if package.communityOrigin is not None:
                _iso_datetime(package.communityOrigin.importedAt)
            for sample in package.samples:
                if not sample.sourceSnapshotId or sample.sourceSnapshotId in samples:
                    raise _invalid("样本 ID 缺失或重复。", "package.samples")
                if any(parse_http_url_origin(url)[0] is None for url in (sample.pageUrl, sample.requestedUrl) if url is not None):
                    raise _invalid("样本 URL 必须是 HTTP(S) 地址。", "package.samples")
                page = build_page_sample_from_bytes(
                    raw=base64.b64decode(sample.htmlBase64, validate=True), page_url=sample.pageUrl,
                    requested_url=sample.requestedUrl, stage=sample.stage, input_kind=sample.inputKind,
                    encoding=sample.encoding, sample_format=sample.sampleFormat,
                    expected_sha256=sample.sha256, expected_byte_size=sample.byteSize,
                    captured_at=_iso_datetime(sample.capturedAt), request_method=sample.requestMethod,
                    request_body_sha256=sample.requestBodySha256,
                    observed_redirects=normalize_observed_redirects(sample.observedRedirects, strict_origin_only=True),
                )
                _validate_privacy(page.html, self._ai_provider)
                samples[sample.sourceSnapshotId] = page
        except (ValueError, LookupError, OverflowError) as exc:
            raise _invalid("样本编码、采集证据或时间无效。", "package.samples") from exc

        self._validate_bindings(backup.draftBindings, samples, "draftBindings")
        for version in package.versions:
            self._validate_bindings(self._version_bindings(version), samples, f"package.versions.v{version.version}")
        return backup, samples

    @staticmethod
    def _version_bindings(version: PackageRuleVersionEntry) -> BackupBindings:
        try:
            return BackupBindings.model_validate(version.model_dump(include=set(BackupBindings.model_fields)))
        except ValidationError as exc:
            raise _invalid(f"正式版本 v{version.version} 的样本绑定格式无效。", "package.versions") from exc

    @staticmethod
    def _validate_bindings(bindings: BackupBindings, samples: dict[str, PageSample], path: str) -> None:
        stages = bindings.stageSnapshotRefs
        pages = bindings.contentPageSnapshotRefs
        omitted = bindings.omittedStageBindings
        if len(set(omitted)) != len(omitted) or set(omitted).intersection(stages):
            raise _invalid("实际包含的阶段与省略的阶段冲突。", path)
        if len(set(pages)) != len(pages) or stages.get("content") in pages:
            raise _invalid("正文首样本与续页必须使用不同的样本，续页不能重复。", path)
        for stage, sid in [*stages.items(), *(("content", sid) for sid in pages)]:
            if sid not in samples or samples[sid].stage != stage:
                raise _invalid("样本引用缺失或与绑定的阶段不符。", path)

    def _scope(self, backup: LocalProjectBackupV1, samples: dict[str, PageSample]) -> ProjectBackupScope:
        pkg = backup.projectPackage
        validation = validate_source(pkg.draftSpec) if pkg.draftSpec is not None else None
        draft_status = "MISSING" if validation is None else "VALID" if validation.valid else "INVALID"
        return ProjectBackupScope(
            projectName=pkg.projectName, baseUrl=pkg.baseUrl, entryBookUrl=backup.entryBookUrl,
            currentVersionNumber=pkg.currentVersionNumber, draftStatus=draft_status,
            draftDiagnostics=[
                f"{d.fieldPath or '草稿'} · {d.code}" for d in validation.diagnostics
            ] if validation else [],
            sampleCount=len(samples), draft=_replay_summary(None, pkg.draftSpec, backup.draftBindings, samples),
            versions=[
                _replay_summary(v.version, v.spec, self._version_bindings(v), samples) for v in pkg.versions
            ],
        )

    def preview(self, raw: dict[str, Any], session_token: str) -> ProjectRestorePreviewResponse:
        backup, samples = self._validate(raw)
        project_id = uuid.uuid4()
        token = issue_import_preview_token(
            signing_secret=self._signing_secret, owner_id=canonical_sha256(session_token),
            import_kind="local_restore", scope_digest=self._preview_digest(raw, project_id),
        )
        return ProjectRestorePreviewResponse(
            targetProjectId=project_id, previewToken=token, scope=self._scope(backup, samples),
        )

    @staticmethod
    def _preview_digest(raw: dict[str, Any], project_id: uuid.UUID) -> str:
        try:
            return canonical_sha256({"targetProjectId": str(project_id), "package": raw})
        except (ValueError, RecursionError) as exc:
            raise _invalid("备份包含无效的 JSON 内容。") from exc

    def confirm(
        self, raw: dict[str, Any], project_id: uuid.UUID, token: str, session_token: str,
    ) -> ProjectRestoreResponse:
        try:
            verify_import_preview_token(
                token=token, signing_secret=self._signing_secret, expected_owner_id=canonical_sha256(session_token),
                expected_import_kind="local_restore", expected_scope_digest=self._preview_digest(raw, project_id),
            )
        except ProjectPackageError as exc:
            raise EngineAppError(exc.status_code, exc.code, "请重新预览当前备份后再确认。", exc.field_path) from exc
        backup, samples = self._validate(raw)
        self._persist(str(project_id), backup, samples)
        return ProjectRestoreResponse(projectId=str(project_id))

    def _persist(self, project_id: str, backup: LocalProjectBackupV1, samples: dict[str, PageSample]) -> None:
        website_id, source_id = str(uuid.uuid4()), str(uuid.uuid4())
        directory = self._snapshots_dir / website_id
        sample_files: list[Path] = []
        directory_created = False
        with self._session_factory() as session:
            try:
                # Serialize the existence check, writing files and committing the new project.
                session.execute(text("BEGIN IMMEDIATE"))
                if session.get(Project, project_id) is not None:
                    return
                if samples:
                    directory.mkdir()
                    directory_created = True
                self._insert_rows(session, project_id, website_id, source_id, backup, samples, sample_files)
                try:
                    session.commit()
                except Exception:
                    session.rollback()
                    # A failure reported after SQLite committed must leave the matching files intact.
                    if session.get(Project, project_id) is not None:
                        return
                    raise
            except Exception as exc:
                session.rollback()
                try:
                    for path in sample_files:
                        path.unlink(missing_ok=True)
                    if directory_created:
                        directory.rmdir()
                except OSError as cleanup_exc:
                    raise EngineAppError(500, "RESTORE_CLEANUP_FAILED", "恢复失败，无法清理本次写入的样本。") from cleanup_exc
                raise EngineAppError(500, "RESTORE_WRITE_FAILED", "恢复失败，本次写入已回滚，可以重试。") from exc

    def _insert_rows(
        self, session: Session, project_id: str, website_id: str, source_id: str, backup: LocalProjectBackupV1,
        samples: dict[str, PageSample], sample_files: list[Path],
    ) -> None:
        pkg = backup.projectPackage
        version_ids = {v.sourceRuleSetId: str(uuid.uuid4()) for v in pkg.versions}
        snapshot_ids = {sid: str(uuid.uuid4()) for sid in samples}
        current = next((v for v in pkg.versions if v.version == pkg.currentVersionNumber), None)
        draft = pkg.draftSpec
        if draft is None:
            draft = current.spec if current else _default_draft_spec(source_id, pkg.projectName, pkg.baseUrl)
        now = datetime.now(timezone.utc)
        project = Project(id=project_id, name=pkg.projectName, kind=pkg.kind)
        website = Website(
            id=website_id, project=project, base_url=pkg.baseUrl, entry_book_url=backup.entryBookUrl,
            fetch_strategy=pkg.fetchStrategy,
        )
        source = SourceModel(
            id=source_id, project=project, website=website,
            current_version_id=version_ids[current.sourceRuleSetId] if current else None,
            draft_spec_json=json.dumps({**draft, "id": source_id}, ensure_ascii=False),
            draft_samples_json=json.dumps({stage: snapshot_ids[sid] for stage, sid in backup.draftBindings.stageSnapshotRefs.items()}),
            draft_updated_at=now,
        )
        session.add(project)
        for v in pkg.versions:
            session.add(RuleSet(
                id=version_ids[v.sourceRuleSetId], source=source, version=v.version, schema_version=v.schemaVersion,
                spec_json=json.dumps({**v.spec, "id": source_id}, ensure_ascii=False),
                parent_version_id=version_ids.get(v.parentSourceRuleSetId), origin=v.origin,
                created_at=_iso_datetime(v.createdAt),
            ))
        for entry in pkg.samples:
            sample = samples[entry.sourceSnapshotId]
            sid = snapshot_ids[entry.sourceSnapshotId]
            rel_path = f"{website_id}/{sample.stage}-{sid}.html"
            sample_files.append(self._snapshots_dir / rel_path)
            _, digest, size = write_snapshot_atomic(self._snapshots_dir, rel_path, sample.html.encode("utf-8"))
            session.add(PageSnapshot(
                id=sid, website=website, stage=sample.stage, rel_path=rel_path, sha256=digest, byte_size=size,
                encoding="utf-8", sample_format=sample.sampleFormat, page_url=sample.pageUrl,
                input_kind=entry.inputKind, captured_at=sample.capturedAt,
            ))
        session.flush()

        for old_sid, sample in samples.items():
            sid = snapshot_ids[old_sid]
            if sample.requestedUrl is not None:
                session.add(ContentPageAlias(snapshot_id=sid, requested_url=sample.requestedUrl))
            if sample.requestMethod is not None or sample.requestBodySha256 is not None or sample.observedRedirects is not None:
                session.add(SnapshotRequestEvidence(
                    snapshot_id=sid, request_method=sample.requestMethod, request_body_sha256=sample.requestBodySha256,
                    observed_redirects_json=json.dumps(sample.observedRedirects) if sample.observedRedirects is not None else None,
                ))
        if backup.draftBindings.contentPageSnapshotRefs:
            WorkbenchService._set_draft_content_page_ids(
                session, source_id, [snapshot_ids[sid] for sid in backup.draftBindings.contentPageSnapshotRefs], now,
            )
        for v in pkg.versions:
            vid = version_ids[v.sourceRuleSetId]
            for stage, sid in v.stageSnapshotRefs.items():
                session.add(RuleSetSample(rule_set_id=vid, stage=stage, snapshot_id=snapshot_ids[sid]))
            for index, sid in enumerate(v.contentPageSnapshotRefs, start=2):
                session.add(RuleSetContentPage(rule_set_id=vid, page_index=index, snapshot_id=snapshot_ids[sid]))
            if v.restoredFromSourceRuleSetId is not None or v.changeSummary is not None:
                session.add(RuleSetProvenance(
                    rule_set_id=vid, restored_from_version_id=version_ids.get(v.restoredFromSourceRuleSetId),
                    change_summary=v.changeSummary, created_at=_iso_datetime(v.createdAt),
                ))
        if pkg.communityOrigin is not None:
            origin = pkg.communityOrigin
            session.add(ProjectCommunityOrigin(
                project_id=project_id, community_entry_id=origin.communityEntryId,
                community_revision=origin.communityRevision, community_spec_sha256=origin.communitySpecSha256,
                community_name=origin.communityName, community_contributor=origin.communityContributor,
                community_license=origin.communityLicense, imported_spec_json=json.dumps(origin.importedSpec, ensure_ascii=False),
                imported_at=_iso_datetime(origin.importedAt),
            ))
