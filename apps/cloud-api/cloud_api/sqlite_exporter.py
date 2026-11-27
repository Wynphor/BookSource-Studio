"""User-run read-only local SQLite -> ProjectPackageV1 exporter (WAL-consistent, read-only)."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.source_spec import SourceSpec, canonical_spec_sha256, validate_source

from .config import CloudAppError
from .schemas import (
    PackageCommunityOrigin,
    PackageRuleVersionEntry,
    PackageSampleEntry,
    ProjectPackageV1,
)
from .sync_package import EXCLUDED_LOCAL_ONLY_CATEGORIES


def _iso_or_now(value: str | None) -> str:
    if value:
        return value
    return datetime.now(timezone.utc).isoformat()


def _normalize_base_url(base_url: str) -> str:
    clean = base_url.strip().rstrip("/")
    if not (clean.startswith("https://") or clean.startswith("http://")):
        raise CloudAppError(422, "INVALID_BASE_URL", f"Unsupported website baseUrl '{base_url}'.")
    return clean


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(r["name"]) for r in rows}


def _resolve_verified_snapshot_bytes(
    snapshots_dir: Path,
    rel_path: str,
    *,
    expected_sha256: str,
    expected_size: int,
) -> bytes:
    root = snapshots_dir.resolve()
    clean_rel = rel_path.replace("\\", "/").lstrip("/")
    if ".." in clean_rel.split("/"):
        raise CloudAppError(422, "INVALID_SNAPSHOT_PATH", f"Unsafe snapshot path '{rel_path}'.")
    target = (root / clean_rel).resolve()
    if root not in target.parents or target.is_symlink() or not target.is_file():
        raise CloudAppError(
            404,
            "SQLITE_SNAPSHOT_FILE_MISSING",
            f"Snapshot HTML file '{rel_path}' not found under '{root}'.",
            field_path="snapshotsDir",
        )
    data = target.read_bytes()
    if len(data) != expected_size:
        raise CloudAppError(
            422,
            "SNAPSHOT_SIZE_MISMATCH",
            f"Snapshot '{rel_path}' byteSize {len(data)} != SQLite metadata {expected_size}.",
        )
    actual_sha = hashlib.sha256(data).hexdigest()
    if actual_sha != expected_sha256.lower():
        raise CloudAppError(
            422,
            "SNAPSHOT_DIGEST_MISMATCH",
            f"Snapshot '{rel_path}' sha256 '{actual_sha}' != SQLite metadata '{expected_sha256}'.",
        )
    return data


def export_sqlite_to_package(
    *,
    sqlite_path: Path,
    snapshots_dir: Path | None = None,
    source_project_id: str | None = None,
    include_samples: bool = False,
    snapshot_ids: list[str] | None = None,
) -> tuple[ProjectPackageV1, dict[str, Any]]:
    """Read a local SQLite DB strictly read-only in a consistent snapshot transaction and build ProjectPackageV1."""
    resolved = sqlite_path.resolve()
    if not resolved.is_file():
        raise CloudAppError(
            404,
            "SQLITE_FILE_NOT_FOUND",
            f"SQLite file '{resolved}' does not exist.",
            field_path="sqlitePath",
        )
    if include_samples and snapshots_dir is None:
        raise CloudAppError(
            422,
            "SNAPSHOTS_DIR_REQUIRED",
            "includeSamples=true requires snapshotsDir to read local snapshot files.",
            field_path="snapshotsDir",
        )

    db_sha_before = hashlib.sha256(resolved.read_bytes()).hexdigest()
    conn = sqlite3.connect(f"file:{resolved.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    try:
        # Hold a single read transaction so WAL frames + main DB pages form one consistent snapshot
        conn.execute("BEGIN DEFERRED")
        for req_tbl in ("projects", "websites", "source_models", "rule_sets", "page_snapshots", "rule_set_samples"):
            if not _table_exists(conn, req_tbl):
                raise CloudAppError(
                    422,
                    "INVALID_SQLITE_SCHEMA",
                    f"SQLite database is missing required table '{req_tbl}'.",
                    field_path="sqlitePath",
                )

        alembic_ver: str | None = None
        if _table_exists(conn, "alembic_version"):
            av = conn.execute("SELECT version_num FROM alembic_version LIMIT 1").fetchone()
            if av is not None:
                alembic_ver = str(av["version_num"])

        projects = conn.execute("SELECT * FROM projects ORDER BY created_at ASC").fetchall()
        if not projects:
            raise CloudAppError(422, "NO_SQLITE_PROJECTS", "SQLite database contains no projects.")
        proj_row = None
        if source_project_id:
            for p in projects:
                if str(p["id"]) == source_project_id:
                    proj_row = p
                    break
            if proj_row is None:
                raise CloudAppError(
                    404,
                    "SQLITE_PROJECT_NOT_FOUND",
                    f"Project '{source_project_id}' was not found in SQLite database.",
                    field_path="sourceProjectId",
                )
        else:
            if len(projects) > 1:
                raise CloudAppError(
                    422,
                    "MULTIPLE_SQLITE_PROJECTS",
                    "SQLite database contains multiple projects; specify sourceProjectId.",
                    field_path="sourceProjectId",
                )
            proj_row = projects[0]

        pid = str(proj_row["id"])
        web_row = conn.execute("SELECT * FROM websites WHERE project_id = ? LIMIT 1", (pid,)).fetchone()
        src_row = conn.execute("SELECT * FROM source_models WHERE project_id = ? LIMIT 1", (pid,)).fetchone()
        if web_row is None or src_row is None:
            raise CloudAppError(
                422,
                "INCOMPLETE_SQLITE_PROJECT",
                f"SQLite project '{pid}' is missing website or source_model rows.",
            )

        src_cols = _table_columns(conn, "source_models")
        draft_spec = None
        if "draft_spec_json" in src_cols and src_row["draft_spec_json"]:
            draft_spec = json.loads(str(src_row["draft_spec_json"]))

        rs_rows = conn.execute(
            "SELECT * FROM rule_sets WHERE source_id = ? ORDER BY version ASC",
            (str(src_row["id"]),),
        ).fetchall()

        provenance_by_rs: dict[str, dict[str, Any]] = {}
        if _table_exists(conn, "rule_set_provenance") and rs_rows:
            rs_ids = [str(r["id"]) for r in rs_rows]
            placeholders = ",".join("?" for _ in rs_ids)
            for prov in conn.execute(
                f"SELECT * FROM rule_set_provenance WHERE rule_set_id IN ({placeholders})",
                rs_ids,
            ).fetchall():
                provenance_by_rs[str(prov["rule_set_id"])] = {
                    "restored_from_version_id": (
                        str(prov["restored_from_version_id"]) if prov["restored_from_version_id"] else None
                    ),
                    "change_summary": str(prov["change_summary"]) if prov["change_summary"] else None,
                }

        links_by_rs: dict[str, dict[str, str]] = {}
        if rs_rows:
            rs_ids = [str(r["id"]) for r in rs_rows]
            placeholders = ",".join("?" for _ in rs_ids)
            for ln in conn.execute(
                f"SELECT * FROM rule_set_samples WHERE rule_set_id IN ({placeholders})",
                rs_ids,
            ).fetchall():
                links_by_rs.setdefault(str(ln["rule_set_id"]), {})[str(ln["stage"])] = str(ln["snapshot_id"])

        current_ver_id = str(src_row["current_version_id"]) if src_row["current_version_id"] else None
        current_ver_num: int | None = None
        version_entries: list[PackageRuleVersionEntry] = []
        for rs in rs_rows:
            spec_dict = json.loads(str(rs["spec_json"]))
            val = validate_source(spec_dict)
            if not val.valid or val.spec is None:
                raise CloudAppError(
                    422,
                    "INVALID_IMPORT_SOURCE_SPEC",
                    f"SQLite ruleSet v{rs['version']} failed SourceSpec validation: {val.diagnostics[0].message}",
                )
            rs_id = str(rs["id"])
            ver_num = int(rs["version"])
            if rs_id == current_ver_id:
                current_ver_num = ver_num
            prov_info = provenance_by_rs.get(rs_id, {})
            stage_refs = links_by_rs.get(rs_id, {}) if include_samples else {}
            version_entries.append(
                PackageRuleVersionEntry(
                    sourceRuleSetId=rs_id,
                    version=ver_num,
                    schemaVersion=int(rs["schema_version"]),
                    spec=val.spec.model_dump(mode="json"),
                    specSha256=canonical_spec_sha256(val.spec.model_dump(mode="json")),
                    parentSourceRuleSetId=str(rs["parent_version_id"]) if rs["parent_version_id"] else None,
                    origin=str(rs["origin"]),
                    stageSnapshotRefs=stage_refs,
                    restoredFromSourceRuleSetId=prov_info.get("restored_from_version_id"),
                    changeSummary=prov_info.get("change_summary"),
                    createdAt=_iso_or_now(str(rs["created_at"])),
                )
            )

        comm_origin: PackageCommunityOrigin | None = None
        if _table_exists(conn, "project_community_origins"):
            co_row = conn.execute(
                "SELECT * FROM project_community_origins WHERE project_id = ?",
                (pid,),
            ).fetchone()
            if co_row is not None:
                comm_origin = PackageCommunityOrigin(
                    communityEntryId=str(co_row["community_entry_id"]),
                    communityRevision=int(co_row["community_revision"]),
                    communitySpecSha256=str(co_row["community_spec_sha256"]),
                    communityName=str(co_row["community_name"]),
                    communityContributor=str(co_row["community_contributor"]),
                    communityLicense=str(co_row["community_license"]),
                    importedSpec=json.loads(str(co_row["imported_spec_json"])),
                    importedAt=_iso_or_now(str(co_row["imported_at"])),
                )

        snap_cols = _table_columns(conn, "page_snapshots")
        snap_rows = conn.execute(
            "SELECT * FROM page_snapshots WHERE website_id = ? ORDER BY captured_at ASC",
            (str(web_row["id"]),),
        ).fetchall()

        samples_out: list[PackageSampleEntry] = []
        if include_samples:
            assert snapshots_dir is not None
            wanted = set(snapshot_ids) if snapshot_ids is not None else None
            seen_ids: set[str] = set()
            for sn in snap_rows:
                sn_id = str(sn["id"])
                if wanted is not None and sn_id not in wanted:
                    continue
                seen_ids.add(sn_id)
                raw = _resolve_verified_snapshot_bytes(
                    snapshots_dir,
                    str(sn["rel_path"]),
                    expected_sha256=str(sn["sha256"]).lower(),
                    expected_size=int(sn["byte_size"]),
                )
                samples_out.append(
                    PackageSampleEntry(
                        sourceSnapshotId=sn_id,
                        stage=str(sn["stage"]),  # type: ignore[arg-type]
                        pageUrl=str(sn["page_url"]) if "page_url" in snap_cols and sn["page_url"] else str(web_row["base_url"]),
                        inputKind=str(sn["input_kind"]) if "input_kind" in snap_cols and sn["input_kind"] else "fixture",
                        encoding=str(sn["encoding"]) if "encoding" in snap_cols and sn["encoding"] else "utf-8",
                        sha256=str(sn["sha256"]).lower(),
                        byteSize=int(sn["byte_size"]),
                        capturedAt=_iso_or_now(str(sn["captured_at"])),
                        htmlBase64=base64.b64encode(raw).decode("ascii"),
                    )
                )
            if wanted is not None:
                missing_ids = sorted(wanted - seen_ids)
                if missing_ids:
                    raise CloudAppError(
                        404,
                        "SNAPSHOT_NOT_FOUND",
                        f"Selected snapshot IDs not found in SQLite project '{pid}': {', '.join(missing_ids)}.",
                    )

        local_only_present: list[str] = []
        for tbl in ("browser_profiles", "browser_sessions", "ai_providers", "model_bindings", "model_calls"):
            if _table_exists(conn, tbl):
                cnt = conn.execute(f"SELECT COUNT(1) AS c FROM {tbl}").fetchone()["c"]
                if cnt:
                    local_only_present.append(tbl)

        pkg = ProjectPackageV1(
            packageVersion=1,
            exportedAt=_iso_or_now(None),
            sourceProjectId=pid,
            projectName=str(proj_row["name"]),
            kind="novel",
            baseUrl=_normalize_base_url(str(web_row["base_url"])),
            fetchStrategy=str(web_row["fetch_strategy"]),  # type: ignore[arg-type]
            currentVersionNumber=current_ver_num,
            draftSpec=draft_spec,
            versions=version_entries,
            communityOrigin=comm_origin,
            samplesIncluded=bool(include_samples),
            samples=samples_out,
            excludedLocalOnlyCategories=list(EXCLUDED_LOCAL_ONLY_CATEGORIES),
        )
        conn.commit()
    finally:
        conn.close()

    meta = {
        "sourceDbSha256": db_sha_before,
        "sourceSchemaRevision": alembic_ver,
        "sourceProjectId": pid,
        "versionCount": len(version_entries),
        "sampleCount": len(samples_out),
        "localOnlyTablesExcluded": local_only_present,
    }
    return pkg, meta
