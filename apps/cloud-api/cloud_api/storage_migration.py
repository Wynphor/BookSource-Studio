"""Verified migration utility for copying and validating cloud objects from local directory to S3 storage."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from .db.models import CloudExportRecord, CloudImportUpload, CloudPageSnapshot
from .storage import ObjectKind, PrivateObjectStorage, S3PrivateObjectStorage, validate_storage_key


@dataclass(frozen=True, slots=True)
class _ReferencedObject:
    table: str
    record_id: str
    owner_id: str
    project_id: str
    kind: ObjectKind
    object_name: str
    storage_key: str
    expected_sha256: str
    expected_byte_size: int


@dataclass(slots=True)
class StorageMigrationReport:
    verify_only: bool
    totalReferenced: int = 0
    copied: int = 0
    verified: int = 0
    missing: int = 0
    mismatched: int = 0
    errors: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.missing == 0 and self.mismatched == 0 and len(self.errors) == 0

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["ok"] = self.ok
        return data


def _collect_referenced_objects(session: Session) -> list[_ReferencedObject]:
    items: list[_ReferencedObject] = []

    for sn in session.execute(select(CloudPageSnapshot).order_by(CloudPageSnapshot.captured_at.asc(), CloudPageSnapshot.id.asc())).scalars().all():
        _, _, kind, obj_name = validate_storage_key(sn.storage_key)
        items.append(
            _ReferencedObject(
                table="page_snapshots",
                record_id=sn.id,
                owner_id=sn.owner_id,
                project_id=sn.project_id,
                kind=kind,  # type: ignore[arg-type]
                object_name=obj_name,
                storage_key=sn.storage_key,
                expected_sha256=sn.sha256,
                expected_byte_size=sn.byte_size,
            )
        )

    for exp in session.execute(select(CloudExportRecord).order_by(CloudExportRecord.created_at.asc(), CloudExportRecord.id.asc())).scalars().all():
        _, _, kind, obj_name = validate_storage_key(exp.storage_key)
        items.append(
            _ReferencedObject(
                table="exports",
                record_id=exp.id,
                owner_id=exp.owner_id,
                project_id=exp.project_id,
                kind=kind,  # type: ignore[arg-type]
                object_name=obj_name,
                storage_key=exp.storage_key,
                expected_sha256=exp.sha256,
                expected_byte_size=exp.byte_size,
            )
        )

    for up in session.execute(select(CloudImportUpload).order_by(CloudImportUpload.created_at.asc(), CloudImportUpload.id.asc())).scalars().all():
        _, key_project, kind, obj_name = validate_storage_key(up.storage_key)
        items.append(
            _ReferencedObject(
                table="cloud_import_uploads",
                record_id=up.id,
                owner_id=up.owner_id,
                project_id=key_project,
                kind=kind,  # type: ignore[arg-type]
                object_name=obj_name,
                storage_key=up.storage_key,
                expected_sha256=up.sha256,
                expected_byte_size=up.byte_size,
            )
        )

    return items


def migrate_local_to_s3(
    *,
    session_factory: sessionmaker[Session],
    source: PrivateObjectStorage,
    destination: S3PrivateObjectStorage,
    verify_only: bool = False,
) -> StorageMigrationReport:
    """Copy all PostgreSQL-referenced objects from local directory storage to S3 and verify every byte/SHA-256."""
    report = StorageMigrationReport(verify_only=verify_only)
    with session_factory() as session:
        refs = _collect_referenced_objects(session)
    report.totalReferenced = len(refs)

    for ref in refs:
        try:
            if not verify_only:
                raw = source.get_bytes(
                    ref.storage_key,
                    expected_owner_id=ref.owner_id,
                    expected_project_id=ref.project_id,
                    expected_sha256=ref.expected_sha256,
                    expected_byte_size=ref.expected_byte_size,
                )
                destination.put_bytes(
                    owner_id=ref.owner_id,
                    project_id=ref.project_id,
                    kind=ref.kind,
                    object_name=ref.object_name,
                    data=raw,
                    expected_sha256=ref.expected_sha256,
                    expected_byte_size=ref.expected_byte_size,
                    max_bytes=max(ref.expected_byte_size, 1),
                )
                report.copied += 1

            destination.get_bytes(
                ref.storage_key,
                expected_owner_id=ref.owner_id,
                expected_project_id=ref.project_id,
                expected_sha256=ref.expected_sha256,
                expected_byte_size=ref.expected_byte_size,
            )
            report.verified += 1
        except Exception as exc:
            code = getattr(exc, "code", type(exc).__name__)
            if code == "STORAGE_OBJECT_MISSING":
                report.missing += 1
            elif code in ("STORAGE_INTEGRITY_MISMATCH", "OBJECT_DIGEST_MISMATCH", "OBJECT_SIZE_MISMATCH"):
                report.mismatched += 1
            report.errors.append(
                {
                    "table": ref.table,
                    "recordId": ref.record_id,
                    "storageKey": ref.storage_key,
                    "code": code,
                    "message": destination.redact_text(str(exc)),
                }
            )

    return report
