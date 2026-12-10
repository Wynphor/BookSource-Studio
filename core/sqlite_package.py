"""WAL-consistent SQLite exporter shared by the local workbench and the CLI."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.runner import PageSample, normalize_observed_redirects
from core.source_spec import canonical_spec_sha256, validate_source

from .project_package import (
    EXCLUDED_LOCAL_ONLY_CATEGORIES,
    PackageCommunityOrigin,
    PackageRuleVersionEntry,
    PackageSampleEntry,
    ProjectPackageError,
    ProjectPackageV1,
    build_page_sample_from_bytes,
    resolve_version_export_bindings,
)


def _iso_or_now(value: str | None) -> str:
    if value:
        return value
    return datetime.now(timezone.utc).isoformat()


def _normalize_base_url(base_url: str) -> str:
    clean = base_url.strip().rstrip("/")
    if not (clean.startswith("https://") or clean.startswith("http://")):
        raise ProjectPackageError(422, "INVALID_BASE_URL", f"Unsupported website baseUrl '{base_url}'.")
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
        raise ProjectPackageError(422, "INVALID_SNAPSHOT_PATH", f"Unsafe snapshot path '{rel_path}'.")
    target = (root / clean_rel).resolve()
    if root not in target.parents or target.is_symlink() or not target.is_file():
        raise ProjectPackageError(
            404,
            "SQLITE_SNAPSHOT_FILE_MISSING",
            f"Snapshot HTML file '{rel_path}' not found under '{root}'.",
            field_path="snapshotsDir",
        )
    data = target.read_bytes()
    if len(data) != expected_size:
        raise ProjectPackageError(
            422,
            "SNAPSHOT_SIZE_MISMATCH",
            f"Snapshot '{rel_path}' byteSize {len(data)} != SQLite metadata {expected_size}.",
        )
    actual_sha = hashlib.sha256(data).hexdigest()
    if actual_sha != expected_sha256.lower():
        raise ProjectPackageError(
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
    with read_project_database(sqlite_path) as conn:
        db_sha_before = hashlib.sha256(sqlite_path.resolve().read_bytes()).hexdigest()
        package, meta = read_sqlite_project_package(
            conn,
            snapshots_dir=snapshots_dir,
            source_project_id=source_project_id,
            include_samples=include_samples,
            snapshot_ids=snapshot_ids,
        )
    return package, {"sourceDbSha256": db_sha_before, **meta}


@contextmanager
def read_project_database(sqlite_path: Path) -> Iterator[sqlite3.Connection]:
    resolved = sqlite_path.resolve()
    if not resolved.is_file():
        raise ProjectPackageError(
            404,
            "SQLITE_FILE_NOT_FOUND",
            f"SQLite file '{resolved}' does not exist.",
            field_path="sqlitePath",
        )
    conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        # Hold a single read transaction so WAL frames + main DB pages form one consistent snapshot
        conn.execute("BEGIN DEFERRED")
        yield conn
    finally:
        conn.close()


def read_sqlite_project_package(
    conn: sqlite3.Connection,
    *,
    snapshots_dir: Path | None = None,
    source_project_id: str | None = None,
    include_samples: bool = False,
    snapshot_ids: list[str] | None = None,
    max_sample_total_bytes: int | None = None,
) -> tuple[ProjectPackageV1, dict[str, Any]]:
    """Build a project package from a single read transaction."""
    if include_samples and snapshots_dir is None:
        raise ProjectPackageError(
            422, "SNAPSHOTS_DIR_REQUIRED",
            "includeSamples=true requires snapshotsDir to read local snapshot files.",
            field_path="snapshotsDir",
        )
    for req_tbl in ("projects", "websites", "source_models", "rule_sets", "page_snapshots", "rule_set_samples"):
        if not _table_exists(conn, req_tbl):
            raise ProjectPackageError(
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
        raise ProjectPackageError(422, "NO_SQLITE_PROJECTS", "SQLite database contains no projects.")
    proj_row = None
    if source_project_id:
        for p in projects:
            if str(p["id"]) == source_project_id:
                proj_row = p
                break
        if proj_row is None:
            raise ProjectPackageError(
                404,
                "SQLITE_PROJECT_NOT_FOUND",
                f"Project '{source_project_id}' was not found in SQLite database.",
                field_path="sourceProjectId",
            )
    else:
        if len(projects) > 1:
            raise ProjectPackageError(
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
        raise ProjectPackageError(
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
    content_pages_by_rs: dict[str, list[str]] = {}
    aliases_by_snap: dict[str, str] = {}
    if rs_rows:
        rs_ids = [str(r["id"]) for r in rs_rows]
        placeholders = ",".join("?" for _ in rs_ids)
        for ln in conn.execute(
            f"SELECT * FROM rule_set_samples WHERE rule_set_id IN ({placeholders})",
            rs_ids,
        ).fetchall():
            links_by_rs.setdefault(str(ln["rule_set_id"]), {})[str(ln["stage"])] = str(ln["snapshot_id"])
        if _table_exists(conn, "rule_set_content_pages"):
            for cp in conn.execute(
                f"SELECT * FROM rule_set_content_pages WHERE rule_set_id IN ({placeholders}) ORDER BY page_index ASC",
                rs_ids,
            ).fetchall():
                content_pages_by_rs.setdefault(str(cp["rule_set_id"]), []).append(str(cp["snapshot_id"]))
    if include_samples and _table_exists(conn, "content_page_aliases"):
        for al in conn.execute(
            """
            SELECT a.snapshot_id, a.requested_url FROM content_page_aliases a
            JOIN page_snapshots s ON s.id = a.snapshot_id WHERE s.website_id = ?
            """,
            (web_row["id"],),
        ):
            aliases_by_snap[str(al["snapshot_id"])] = str(al["requested_url"])

    evidence_by_snap: dict[str, tuple[str | None, str | None, list[dict[str, Any]] | None]] = {}
    if include_samples and _table_exists(conn, "snapshot_request_evidence"):
        for ev in conn.execute(
            """
            SELECT e.snapshot_id, e.request_method, e.request_body_sha256, e.observed_redirects_json
            FROM snapshot_request_evidence e
            JOIN page_snapshots s ON s.id = e.snapshot_id WHERE s.website_id = ?
            """,
            (web_row["id"],),
        ):
            ev_method = str(ev["request_method"]) if ev["request_method"] in ("GET", "POST") else None
            ev_body_sha = (
                str(ev["request_body_sha256"]).strip().lower()
                if ev["request_body_sha256"]
                else None
            )
            ev_redirects = (
                normalize_observed_redirects(json.loads(str(ev["observed_redirects_json"])))
                if ev["observed_redirects_json"] is not None
                else None
            )
            evidence_by_snap[str(ev["snapshot_id"])] = (ev_method, ev_body_sha, ev_redirects)

    snap_cols = _table_columns(conn, "page_snapshots")
    snap_rows = conn.execute(
        "SELECT * FROM page_snapshots WHERE website_id = ? ORDER BY captured_at ASC",
        (str(web_row["id"]),),
    ).fetchall()

    samples_out: list[PackageSampleEntry] = []
    included_sample_ids: set[str] = set()
    exported_samples_by_id: dict[str, PageSample] = {}
    if include_samples:
        assert snapshots_dir is not None
        if snapshot_ids is not None and len(snapshot_ids) == 0:
            raise ProjectPackageError(
                422,
                "EMPTY_SNAPSHOT_SELECTION",
                "When include_samples is true and snapshot_ids is specified, select at least one snapshot or set include_samples=false.",
                field_path="snapshotIds",
            )
        wanted = set(snapshot_ids) if snapshot_ids is not None else None
        if max_sample_total_bytes is not None:
            total = sum(int(row["byte_size"]) for row in snap_rows if wanted is None or row["id"] in wanted)
            if total > max_sample_total_bytes:
                raise ProjectPackageError(413, "BACKUP_TOO_LARGE", "Selected samples exceed the backup size limit.")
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
            page_url = str(sn["page_url"]) if "page_url" in snap_cols and sn["page_url"] else str(web_row["base_url"])
            req_alias = aliases_by_snap.get(sn_id)
            ev_method, ev_body_sha, ev_redirects = evidence_by_snap.get(sn_id, (None, None, None))
            in_kind = str(sn["input_kind"]) if "input_kind" in snap_cols and sn["input_kind"] else "fixture"
            enc = str(sn["encoding"]) if "encoding" in snap_cols and sn["encoding"] else "utf-8"
            s_fmt = (
                str(sn["sample_format"])
                if "sample_format" in snap_cols and sn["sample_format"] in ("html", "json")
                else None
            )
            sha_hex = str(sn["sha256"]).lower()
            b_size = int(sn["byte_size"])
            samples_out.append(
                PackageSampleEntry(
                    sourceSnapshotId=sn_id,
                    stage=str(sn["stage"]),  # type: ignore[arg-type]
                    pageUrl=page_url,
                    requestedUrl=req_alias,
                    requestMethod=ev_method,  # type: ignore[arg-type]
                    requestBodySha256=ev_body_sha,
                    observedRedirects=ev_redirects,
                    inputKind=in_kind,
                    encoding=enc,
                    sampleFormat=s_fmt,  # type: ignore[arg-type]
                    sha256=sha_hex,
                    byteSize=b_size,
                    capturedAt=_iso_or_now(str(sn["captured_at"])),
                    htmlBase64=base64.b64encode(raw).decode("ascii"),
                )
            )
            included_sample_ids.add(sn_id)
            exported_samples_by_id[sn_id] = build_page_sample_from_bytes(
                raw=raw,
                page_url=page_url,
                requested_url=req_alias,
                stage=str(sn["stage"]),  # type: ignore[arg-type]
                input_kind=in_kind,
                encoding=enc,
                sample_format=s_fmt,  # type: ignore[arg-type]
                expected_sha256=sha_hex,
                expected_byte_size=b_size,
                request_method=ev_method,  # type: ignore[arg-type]
                request_body_sha256=ev_body_sha,
                observed_redirects=ev_redirects,
            )
        if wanted is not None:
            missing_ids = sorted(wanted - seen_ids)
            if missing_ids:
                raise ProjectPackageError(
                    404,
                    "SNAPSHOT_NOT_FOUND",
                    f"Selected snapshot IDs not found in SQLite project '{pid}': {', '.join(missing_ids)}.",
                )

    current_ver_id = str(src_row["current_version_id"]) if src_row["current_version_id"] else None
    current_ver_num: int | None = None
    version_entries: list[PackageRuleVersionEntry] = []
    export_diagnostics: list[str] = []
    for rs in rs_rows:
        spec_dict = json.loads(str(rs["spec_json"]))
        val = validate_source(spec_dict)
        if not val.valid or val.spec is None:
            raise ProjectPackageError(
                422,
                "INVALID_IMPORT_SOURCE_SPEC",
                f"SQLite ruleSet v{rs['version']} failed SourceSpec validation: {val.diagnostics[0].message}",
            )
        rs_id = str(rs["id"])
        ver_num = int(rs["version"])
        if rs_id == current_ver_id:
            current_ver_num = ver_num
        prov_info = provenance_by_rs.get(rs_id, {})
        canonical_spec = val.spec.model_dump(mode="json", exclude_none=True)
        stage_refs, cp_refs, omitted_stages, omitted_cp, replay_scope, ver_diags = resolve_version_export_bindings(
            version=ver_num,
            spec_dict=canonical_spec,
            raw_stage_refs=links_by_rs.get(rs_id, {}),
            raw_cp_refs=content_pages_by_rs.get(rs_id, []),
            include_samples=include_samples,
            included_sample_ids=included_sample_ids,
            exported_samples_by_id=exported_samples_by_id,
        )
        export_diagnostics.extend(ver_diags)
        version_entries.append(
            PackageRuleVersionEntry(
                sourceRuleSetId=rs_id,
                version=ver_num,
                schemaVersion=int(rs["schema_version"]),
                spec=canonical_spec,
                specSha256=canonical_spec_sha256(canonical_spec),
                parentSourceRuleSetId=str(rs["parent_version_id"]) if rs["parent_version_id"] else None,
                origin=str(rs["origin"]),
                stageSnapshotRefs=stage_refs,
                contentPageSnapshotRefs=cp_refs,
                omittedStageBindings=omitted_stages,
                omittedContentPageCount=omitted_cp,
                replayScope=replay_scope,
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
        exportDiagnostics=export_diagnostics,
    )
    meta = {
        "sourceSchemaRevision": alembic_ver,
        "sourceProjectId": pid,
        "versionCount": len(version_entries),
        "sampleCount": len(samples_out),
        "localOnlyTablesExcluded": local_only_present,
        "exportDiagnostics": export_diagnostics,
        "versionReplayScopes": {str(v.version): v.replayScope for v in version_entries},
    }
    return pkg, meta
