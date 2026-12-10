"""Business state and three-way comparison for manual project package updates."""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from core.project_package import PackageSampleEntry, ProjectPackageV1, canonical_sha256, decode_snapshot_bytes
from core.runner import normalize_observed_redirects
from core.source_spec import canonical_spec_sha256, canonical_spec_without_id, validate_source

from .config import CloudAppError
from .db.models import (
    CloudPageSnapshot,
    CloudProject,
    CloudRuleSet,
    CloudRuleSetContentPage,
    CloudRuleSetProvenance,
    CloudRuleSetSample,
    CloudSourceModel,
    CloudWebsite,
)
from .schemas import PackageSyncChanges, PackageSyncConflict, PackageSyncPreviewResponse, PackageSyncSampleChange


class VersionState(BaseModel):
    rule: str
    stages: dict[str, str] = Field(default_factory=dict)
    pages: list[str] = Field(default_factory=list)
    omittedPages: int = 0


class ProjectState(BaseModel):
    fields: dict[str, str | int | None]
    draft: dict[str, str]
    versions: dict[int, VersionState]


class SyncBaseline(BaseModel):
    sourceProjectId: str
    synchronizedAt: str
    state: ProjectState


def package_draft(package: ProjectPackageV1) -> dict[str, Any] | None:
    if package.draftSpec:
        return package.draftSpec
    return max(package.versions, key=lambda version: version.version).spec if package.versions else None


def _business_spec(spec: dict[str, Any]) -> dict[str, Any]:
    validation = validate_source(spec)
    normalized = validation.spec.model_dump(mode="json") if validation.valid and validation.spec else spec
    return canonical_spec_without_id(normalized)


def _draft_state(draft: dict[str, Any] | None) -> dict[str, str]:
    return {key: canonical_sha256(value) for key, value in _business_spec(draft).items()} if draft else {}


def _rule_state(
    spec: dict[str, Any], schema_version: int, parent: int | None, restored_from: int | None,
    origin: str, summary: str | None,
) -> str:
    return canonical_sha256([_business_spec(spec), schema_version, parent, restored_from, origin, summary or None])


def package_sample_bytes(sample: PackageSampleEntry) -> bytes:
    raw = base64.b64decode(sample.htmlBase64.encode("ascii"), validate=True)
    return decode_snapshot_bytes(raw, sample.encoding).encode("utf-8")


def _sample_state(
    sha256: str, stage: str, page_url: str, requested_url: str | None, request_method: str | None,
    request_body_sha256: str | None, redirects: list[dict[str, Any]] | None, sample_format: str | None,
) -> str:
    return canonical_sha256([
        sha256, stage, page_url, requested_url or page_url, request_method,
        request_body_sha256.strip().lower() if request_body_sha256 else None, redirects or [], sample_format,
    ])


def cloud_sample_state(snapshot: CloudPageSnapshot, requested_url: str | None = None) -> str:
    return _sample_state(
        snapshot.sha256, snapshot.stage, snapshot.page_url, requested_url or snapshot.requested_url,
        snapshot.request_method, snapshot.request_body_sha256,
        json.loads(snapshot.observed_redirects_json) if snapshot.observed_redirects_json else None,
        snapshot.sample_format,
    )


def package_sample_state(sample: PackageSampleEntry) -> str:
    return _sample_state(
        hashlib.sha256(package_sample_bytes(sample)).hexdigest(), sample.stage, sample.pageUrl, sample.requestedUrl,
        sample.requestMethod, sample.requestBodySha256,
        normalize_observed_redirects(sample.observedRedirects) if sample.observedRedirects is not None else None,
        sample.sampleFormat,
    )


def _invalid_package(message: str) -> CloudAppError:
    return CloudAppError(422, "INVALID_SYNC_PACKAGE", message, field_path="package")


def read_package_state(package: ProjectPackageV1, base_url: str) -> ProjectState:
    numbers = {v.sourceRuleSetId: v.version for v in package.versions}
    sample_by_id = {sample.sourceSnapshotId: sample for sample in package.samples}
    if not package.projectName.strip() or len(package.projectName) > 120 or len(base_url) > 512:
        raise _invalid_package("项目名称或站点地址超出云端项目字段范围。")
    if len(numbers) != len(package.versions) or len(set(numbers.values())) != len(numbers):
        raise _invalid_package("正式版本 ID 或版本号重复。")
    if package.currentVersionNumber is not None and package.currentVersionNumber not in numbers.values():
        raise _invalid_package("当前版本引用不存在。")
    if len(sample_by_id) != len(package.samples):
        raise _invalid_package("样本 ID 重复。")
    try:
        samples = {identifier: package_sample_state(value) for identifier, value in sample_by_id.items()}
    except (LookupError, ValueError) as exc:
        raise _invalid_package("样本编码或请求证据无效。") from exc
    versions = {}
    for version in package.versions:
        number = version.version
        parent = numbers.get(version.parentSourceRuleSetId) if version.parentSourceRuleSetId else None
        restored = numbers.get(version.restoredFromSourceRuleSetId) if version.restoredFromSourceRuleSetId else None
        if (version.parentSourceRuleSetId and (parent is None or parent >= number)) or (
            version.restoredFromSourceRuleSetId and (restored is None or restored >= number)
        ):
            raise _invalid_package(f"正式版本 v{number} 的父版本或恢复来源引用无效。")
        if not 1 <= number <= 2147483647 or not 0 < len(version.origin) <= 32 or version.omittedContentPageCount < 0:
            raise _invalid_package(f"正式版本 v{number} 的版本元数据无效。")
        validation = validate_source(version.spec)
        if not validation.valid or validation.spec is None or validation.spec.schemaVersion != version.schemaVersion:
            raise _invalid_package(f"正式版本 v{number} 的规则或摘要校验失败。")
        digests = {canonical_spec_sha256(version.spec), canonical_spec_sha256(validation.spec.model_dump(mode="json"))}
        if version.specSha256.lower() not in digests:
            raise _invalid_package(f"正式版本 v{number} 的规则或摘要校验失败。")
        for stage, identifier in version.stageSnapshotRefs.items():
            if identifier not in samples or sample_by_id[identifier].stage != stage:
                raise _invalid_package(f"正式版本 v{number} 的 {stage} 样本引用无效。")
        for identifier in version.contentPageSnapshotRefs:
            if identifier not in samples or sample_by_id[identifier].stage != "content":
                raise _invalid_package(f"正式版本 v{number} 的续页样本引用无效。")
        versions[number] = VersionState(
            rule=_rule_state(version.spec, version.schemaVersion, parent, restored, version.origin, version.changeSummary),
            stages={stage: samples[identifier] for stage, identifier in version.stageSnapshotRefs.items()},
            pages=[samples[identifier] for identifier in version.contentPageSnapshotRefs],
            omittedPages=version.omittedContentPageCount,
        )
    return ProjectState(
        fields={"name": package.projectName, "baseUrl": base_url, "fetchStrategy": package.fetchStrategy,
                "currentVersionNumber": package.currentVersionNumber or max(versions, default=None)},
        draft=_draft_state(package_draft(package)),
        versions=versions,
    )


def read_cloud_state(
    session: Session, project: CloudProject, website: CloudWebsite, source: CloudSourceModel,
) -> ProjectState:
    rows = session.scalars(select(CloudRuleSet).where(CloudRuleSet.source_id == source.id)).all()
    numbers = {row.id: row.version for row in rows}
    provenance = {
        row.rule_set_id: row for row in session.scalars(
            select(CloudRuleSetProvenance).where(CloudRuleSetProvenance.rule_set_id.in_(numbers))
        )
    }
    versions = {}
    for row in rows:
        info = provenance.get(row.id)
        versions[row.version] = VersionState(
            rule=_rule_state(
                json.loads(row.spec_json), row.schema_version, numbers.get(row.parent_version_id),
                numbers.get(info.restored_from_version_id) if info else None, row.origin, info.change_summary if info else None,
            ),
        )
    for binding, snapshot in session.execute(
        select(CloudRuleSetSample, CloudPageSnapshot)
        .join(CloudPageSnapshot, CloudPageSnapshot.id == CloudRuleSetSample.snapshot_id)
        .where(CloudRuleSetSample.rule_set_id.in_(numbers))
    ):
        versions[numbers[binding.rule_set_id]].stages[binding.stage] = cloud_sample_state(snapshot)
    for binding, snapshot in session.execute(
        select(CloudRuleSetContentPage, CloudPageSnapshot)
        .join(CloudPageSnapshot, CloudPageSnapshot.id == CloudRuleSetContentPage.snapshot_id)
        .where(CloudRuleSetContentPage.rule_set_id.in_(numbers))
        .order_by(CloudRuleSetContentPage.page_index)
    ):
        versions[numbers[binding.rule_set_id]].pages.append(cloud_sample_state(snapshot, binding.requested_url))
    return ProjectState(
        fields={"name": project.name, "baseUrl": website.base_url, "fetchStrategy": website.fetch_strategy,
                "currentVersionNumber": numbers.get(source.current_version_id)},
        draft=_draft_state(json.loads(source.draft_spec_json) if source.draft_spec_json else None),
        versions=versions,
    )


def _contains_ordered(complete: list[str], selected: list[str]) -> bool:
    remaining = iter(complete)
    return all(signature in remaining for signature in selected)


def project_changes(base: ProjectState, changed: ProjectState, *, optional_samples: bool) -> PackageSyncChanges:
    differences = PackageSyncChanges(
        projectFields=sorted(key for key in base.fields.keys() | changed.fields.keys() if base.fields.get(key) != changed.fields.get(key)),
        draftFields=sorted(key for key in base.draft.keys() | changed.draft.keys() if base.draft.get(key) != changed.draft.get(key)),
        addedVersions=sorted(changed.versions.keys() - base.versions.keys()),
        missingVersions=sorted(base.versions.keys() - changed.versions.keys()),
    )
    for number in sorted(changed.versions):
        previous = base.versions.get(number, VersionState(rule=""))
        incoming = changed.versions[number]
        if number in base.versions and previous.rule != incoming.rule:
            differences.changedVersions.append(number)
        stages = incoming.stages.keys() if optional_samples else previous.stages.keys() | incoming.stages.keys()
        changed_stages = sorted(stage for stage in stages if previous.stages.get(stage) != incoming.stages.get(stage))
        if optional_samples and not incoming.pages:
            changed_pages = False
        elif optional_samples and incoming.omittedPages:
            changed_pages = not _contains_ordered(previous.pages, incoming.pages)
        else:
            changed_pages = previous.pages != incoming.pages
        if changed_stages or changed_pages:
            differences.sampleChanges.append(PackageSyncSampleChange(
                version=number, stages=changed_stages, continuationPages=changed_pages,
            ))
    return differences


def compare_package(
    project: CloudProject, package: ProjectPackageV1, incoming: ProjectState, current: ProjectState,
) -> PackageSyncPreviewResponse:
    try:
        baseline = SyncBaseline.model_validate_json(project.package_sync_baseline_json) if project.package_sync_baseline_json else None
    except ValidationError:
        baseline = None
    baseline_status = "MISSING" if baseline is None else (
        "MATCHED" if baseline.sourceProjectId == package.sourceProjectId else "DIFFERENT_SOURCE"
    )
    reference = baseline.state if baseline and baseline_status == "MATCHED" else current
    pkg_diff = project_changes(reference, incoming, optional_samples=True)
    cloud_diff = project_changes(reference, current, optional_samples=False) if baseline_status == "MATCHED" else None
    against_cloud = project_changes(current, incoming, optional_samples=True)
    conflicts = []
    if against_cloud.changedVersions:
        conflicts.append(PackageSyncConflict(code="VERSION_CONTENT_CONFLICT", versions=against_cloud.changedVersions))
    changed_bindings = [change.version for change in against_cloud.sampleChanges if change.version in current.versions]
    if changed_bindings:
        conflicts.append(PackageSyncConflict(code="VERSION_SAMPLE_CONFLICT", versions=changed_bindings))
    if against_cloud.missingVersions:
        conflicts.append(PackageSyncConflict(code="MISSING_EXISTING_VERSION", versions=against_cloud.missingVersions))
    next_version = max(current.versions, default=0) + 1
    out_of_sequence = [
        number for index, number in enumerate(against_cloud.addedVersions) if number != next_version + index
    ]
    if out_of_sequence:
        conflicts.append(PackageSyncConflict(code="NON_APPEND_VERSION", versions=out_of_sequence))
    if cloud_diff is None:
        status = "NO_BASELINE"
    elif pkg_diff == PackageSyncChanges():
        status = "UNCHANGED" if cloud_diff == PackageSyncChanges() else "CLOUD_CHANGED"
    else:
        status = "PACKAGE_CHANGED" if cloud_diff == PackageSyncChanges() else "BOTH_CHANGED"
    return PackageSyncPreviewResponse(
        status=status, baselineStatus=baseline_status, baselineAt=baseline.synchronizedAt if baseline else None,
        targetRevision=project.revision, packageChanges=pkg_diff, cloudChanges=cloud_diff,
        conflicts=conflicts, targetStateSha256=canonical_sha256([
            project.revision, project.package_sync_baseline_json, current.model_dump(mode="json"),
        ]),
    )
