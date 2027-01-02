"""Lightweight stdlib sqlite3 persistence (3 tables: projects, snapshots, settings)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from core.runner import PageSample

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    base_url TEXT NOT NULL,
    spec_json TEXT,
    last_keyword TEXT DEFAULT '',
    last_test_json TEXT,
    reader_test_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS snapshots (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    page_index INTEGER NOT NULL DEFAULT 0,
    page_url TEXT NOT NULL,
    final_url TEXT,
    request_method TEXT NOT NULL DEFAULT 'GET',
    request_body_sha256 TEXT,
    request_meta_json TEXT,
    charset TEXT NOT NULL DEFAULT 'utf-8',
    fetch_mode TEXT NOT NULL DEFAULT 'http',
    sample_format TEXT NOT NULL DEFAULT 'html',
    html_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    byte_size INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_snapshots_slot
    ON snapshots(project_id, stage, page_index);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);
"""

DEFAULT_AI_SETTINGS: dict[str, Any] = {
    "baseUrl": "",
    "apiKey": "",
    "model": "",
    "timeoutSeconds": 60,
}

DEFAULT_READER_SETTINGS: dict[str, Any] = {
    "baseUrl": "http://127.0.0.1:18080",
    "timeoutSeconds": 20,
}

DEFAULT_LEGADO_SETTINGS: dict[str, Any] = {
    "webUrl": "",
    "token": "",
    "timeoutSeconds": 10,
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _loads_opt(raw: str | None) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def _mask_secret(raw: str) -> str:
    if not raw:
        return ""
    return f"{raw[:4]}...{raw[-4:]}" if len(raw) >= 10 else "***"


class StudioDB:
    """Thread-safe SQLite store backed by stdlib sqlite3."""

    def __init__(self, db_path: Path, snapshots_dir: Path) -> None:
        self.db_path = db_path
        self.snapshots_dir = snapshots_dir
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(snapshots)").fetchall()}
            if "request_meta_json" not in cols:
                conn.execute("ALTER TABLE snapshots ADD COLUMN request_meta_json TEXT")

    # ── Settings ─────────────────────────────────────────────────────────────

    def get_settings(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT key, value_json FROM settings").fetchall()
        raw_map = {r["key"]: _loads_opt(r["value_json"]) for r in rows}

        ai = dict(DEFAULT_AI_SETTINGS)
        if isinstance(raw_map.get("ai"), dict):
            ai.update(raw_map["ai"])
        # Environment variable fallback when unset in DB
        if not ai.get("baseUrl"):
            ai["baseUrl"] = os.environ.get("OPENAI_BASE_URL", "").strip()
        if not ai.get("apiKey"):
            ai["apiKey"] = os.environ.get("OPENAI_API_KEY", "").strip()
        if not ai.get("model"):
            ai["model"] = os.environ.get("OPENAI_MODEL", "").strip()

        reader = dict(DEFAULT_READER_SETTINGS)
        if isinstance(raw_map.get("reader"), dict):
            reader.update(raw_map["reader"])

        legado = dict(DEFAULT_LEGADO_SETTINGS)
        if isinstance(raw_map.get("legado"), dict):
            legado.update(raw_map["legado"])

        return {"ai": ai, "reader": reader, "legado": legado}

    def get_public_settings(self) -> dict[str, Any]:
        s = self.get_settings()
        ai = dict(s["ai"])
        raw_key = str(ai.pop("apiKey", "") or "")
        ai["hasApiKey"] = bool(raw_key)
        ai["apiKeyPreview"] = _mask_secret(raw_key)

        legado = dict(s["legado"])
        raw_tok = str(legado.pop("token", "") or "")
        legado["hasToken"] = bool(raw_tok)
        legado["tokenPreview"] = _mask_secret(raw_tok)
        return {"ai": ai, "reader": s["reader"], "legado": legado}

    def update_settings(
        self,
        *,
        ai: dict[str, Any] | None = None,
        reader: dict[str, Any] | None = None,
        legado: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            if ai is not None:
                row = conn.execute("SELECT value_json FROM settings WHERE key='ai'").fetchone()
                current = dict(DEFAULT_AI_SETTINGS)
                if row and isinstance(_loads_opt(row["value_json"]), dict):
                    current.update(_loads_opt(row["value_json"]))
                for k in ("baseUrl", "model", "timeoutSeconds"):
                    if k in ai and ai[k] is not None:
                        current[k] = str(ai[k]).strip() if k != "timeoutSeconds" else float(ai[k])
                if "apiKey" in ai and ai["apiKey"] is not None and ai["apiKey"] != "__KEEP__":
                    current["apiKey"] = str(ai["apiKey"]).strip()
                conn.execute(
                    "INSERT INTO settings(key, value_json) VALUES('ai', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                    (json.dumps(current, ensure_ascii=False),),
                )
            if reader is not None:
                row = conn.execute("SELECT value_json FROM settings WHERE key='reader'").fetchone()
                current = dict(DEFAULT_READER_SETTINGS)
                if row and isinstance(_loads_opt(row["value_json"]), dict):
                    current.update(_loads_opt(row["value_json"]))
                if "baseUrl" in reader and reader["baseUrl"] is not None:
                    current["baseUrl"] = str(reader["baseUrl"]).strip().rstrip("/")
                if "timeoutSeconds" in reader and reader["timeoutSeconds"] is not None:
                    current["timeoutSeconds"] = float(reader["timeoutSeconds"])
                conn.execute(
                    "INSERT INTO settings(key, value_json) VALUES('reader', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                    (json.dumps(current, ensure_ascii=False),),
                )
            if legado is not None:
                row = conn.execute("SELECT value_json FROM settings WHERE key='legado'").fetchone()
                current = dict(DEFAULT_LEGADO_SETTINGS)
                if row and isinstance(_loads_opt(row["value_json"]), dict):
                    current.update(_loads_opt(row["value_json"]))
                if "webUrl" in legado and legado["webUrl"] is not None:
                    current["webUrl"] = str(legado["webUrl"]).strip().rstrip("/")
                if "timeoutSeconds" in legado and legado["timeoutSeconds"] is not None:
                    current["timeoutSeconds"] = float(legado["timeoutSeconds"])
                if "token" in legado and legado["token"] is not None and legado["token"] != "__KEEP__":
                    current["token"] = str(legado["token"]).strip()
                conn.execute(
                    "INSERT INTO settings(key, value_json) VALUES('legado', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                    (json.dumps(current, ensure_ascii=False),),
                )
        return self.get_public_settings()

    # ── Projects ─────────────────────────────────────────────────────────────

    def _project_summary_from_row(self, row: sqlite3.Row, stage_counts: dict[str, int] | None = None) -> dict[str, Any]:
        last_test = _loads_opt(row["last_test_json"])
        reader_test = _loads_opt(row["reader_test_json"])
        return {
            "id": row["id"],
            "name": row["name"],
            "baseUrl": row["base_url"],
            "hasSpec": bool(row["spec_json"]),
            "lastKeyword": row["last_keyword"] or "",
            "lastTestOk": bool(last_test.get("ok")) if isinstance(last_test, dict) else None,
            "readerTestOk": bool(reader_test.get("ok")) if isinstance(reader_test, dict) else None,
            "stageCounts": stage_counts or {},
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def list_projects(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM projects ORDER BY updated_at DESC").fetchall()
            counts_rows = conn.execute(
                "SELECT project_id, stage, COUNT(*) AS cnt FROM snapshots GROUP BY project_id, stage"
            ).fetchall()
        counts_map: dict[str, dict[str, int]] = {}
        for cr in counts_rows:
            counts_map.setdefault(cr["project_id"], {})[cr["stage"]] = int(cr["cnt"])
        return [self._project_summary_from_row(r, counts_map.get(r["id"], {})) for r in rows]

    def create_project(
        self,
        *,
        name: str,
        base_url: str,
        spec: dict[str, Any] | None = None,
        last_keyword: str = "",
    ) -> dict[str, Any]:
        pid = str(uuid4())
        now = utc_now_iso()
        spec_json = json.dumps(spec, ensure_ascii=False) if spec is not None else None
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO projects(id, name, base_url, spec_json, last_keyword, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (pid, name.strip() or base_url, base_url.strip().rstrip("/"), spec_json, last_keyword.strip(), now, now),
            )
        return self.get_project(pid)  # type: ignore[return-value]

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
            if row is None:
                return None
            snaps = conn.execute(
                "SELECT * FROM snapshots WHERE project_id=? ORDER BY stage, page_index",
                (project_id,),
            ).fetchall()
        snapshots_out = [
            {
                "id": s["id"],
                "stage": s["stage"],
                "pageIndex": int(s["page_index"]),
                "pageUrl": s["page_url"],
                "finalUrl": s["final_url"],
                "requestMethod": s["request_method"],
                "requestBodySha256": s["request_body_sha256"],
                "requestMeta": _loads_opt(s["request_meta_json"]),
                "charset": s["charset"],
                "fetchMode": s["fetch_mode"],
                "sampleFormat": s["sample_format"],
                "sha256": s["sha256"],
                "byteSize": int(s["byte_size"]),
                "createdAt": s["created_at"],
            }
            for s in snaps
        ]
        return {
            "id": row["id"],
            "name": row["name"],
            "baseUrl": row["base_url"],
            "spec": _loads_opt(row["spec_json"]),
            "lastKeyword": row["last_keyword"] or "",
            "lastTest": _loads_opt(row["last_test_json"]),
            "readerTest": _loads_opt(row["reader_test_json"]),
            "snapshots": snapshots_out,
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def update_project(
        self,
        project_id: str,
        *,
        name: str | None = None,
        base_url: str | None = None,
        spec: dict[str, Any] | None = None,
        clear_spec: bool = False,
        last_keyword: str | None = None,
        last_test: dict[str, Any] | None = None,
        reader_test: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        sets: list[str] = ["updated_at=?"]
        vals: list[Any] = [utc_now_iso()]
        if name is not None:
            sets.append("name=?")
            vals.append(name.strip())
        if base_url is not None:
            sets.append("base_url=?")
            vals.append(base_url.strip().rstrip("/"))
        if clear_spec:
            sets.append("spec_json=NULL")
        elif spec is not None:
            sets.append("spec_json=?")
            vals.append(json.dumps(spec, ensure_ascii=False))
        if last_keyword is not None:
            sets.append("last_keyword=?")
            vals.append(last_keyword.strip())
        if last_test is not None:
            sets.append("last_test_json=?")
            vals.append(json.dumps(last_test, ensure_ascii=False))
        if reader_test is not None:
            sets.append("reader_test_json=?")
            vals.append(json.dumps(reader_test, ensure_ascii=False))
        vals.append(project_id)
        with self._lock, self._connect() as conn:
            cur = conn.execute(f"UPDATE projects SET {', '.join(sets)} WHERE id=?", vals)
            if cur.rowcount == 0:
                return None
        return self.get_project(project_id)

    def delete_project(self, project_id: str) -> bool:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT html_path FROM snapshots WHERE project_id=?", (project_id,)).fetchall()
            cur = conn.execute("DELETE FROM projects WHERE id=?", (project_id,))
            deleted = cur.rowcount > 0
        if deleted:
            for r in rows:
                try:
                    Path(r["html_path"]).unlink(missing_ok=True)
                except OSError:
                    pass
            proj_dir = self.snapshots_dir / project_id
            if proj_dir.is_dir():
                try:
                    for p in proj_dir.iterdir():
                        p.unlink(missing_ok=True)
                    proj_dir.rmdir()
                except OSError:
                    pass
        return deleted

    # ── Snapshots ────────────────────────────────────────────────────────────

    def save_snapshot(
        self,
        project_id: str,
        *,
        stage: str,
        page_url: str,
        html: str,
        page_index: int = 0,
        final_url: str | None = None,
        request_method: str = "GET",
        request_body_sha256: str | None = None,
        request_meta: dict[str, Any] | None = None,
        charset: str = "utf-8",
        fetch_mode: str = "http",
        sample_format: str = "html",
        clear_extra_pages: bool = True,
    ) -> dict[str, Any]:
        raw = html.encode("utf-8")
        sha = hashlib.sha256(raw).hexdigest()
        byte_size = len(raw)
        request_meta_json = json.dumps(request_meta, ensure_ascii=False) if isinstance(request_meta, dict) else None
        proj_dir = self.snapshots_dir / project_id
        proj_dir.mkdir(parents=True, exist_ok=True)
        ext = "json" if sample_format == "json" else "html"
        file_path = proj_dir / f"{stage}-p{page_index}.{ext}"

        obsolete_paths: list[str] = []
        with self._lock, self._connect() as conn:
            if page_index == 0 and clear_extra_pages:
                extras = conn.execute(
                    "SELECT html_path FROM snapshots WHERE project_id=? AND stage=? AND page_index > 0",
                    (project_id, stage),
                ).fetchall()
                obsolete_paths = [r["html_path"] for r in extras]
                conn.execute(
                    "DELETE FROM snapshots WHERE project_id=? AND stage=? AND page_index > 0",
                    (project_id, stage),
                )
            existing = conn.execute(
                "SELECT id, html_path FROM snapshots WHERE project_id=? AND stage=? AND page_index=?",
                (project_id, stage, page_index),
            ).fetchone()
            file_path.write_bytes(raw)
            if existing and existing["html_path"] != str(file_path):
                obsolete_paths.append(existing["html_path"])
            sid = existing["id"] if existing else str(uuid4())
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO snapshots(
                    id, project_id, stage, page_index, page_url, final_url,
                    request_method, request_body_sha256, request_meta_json, charset, fetch_mode,
                    sample_format, html_path, sha256, byte_size, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, stage, page_index) DO UPDATE SET
                    page_url=excluded.page_url,
                    final_url=excluded.final_url,
                    request_method=excluded.request_method,
                    request_body_sha256=excluded.request_body_sha256,
                    request_meta_json=excluded.request_meta_json,
                    charset=excluded.charset,
                    fetch_mode=excluded.fetch_mode,
                    sample_format=excluded.sample_format,
                    html_path=excluded.html_path,
                    sha256=excluded.sha256,
                    byte_size=excluded.byte_size,
                    created_at=excluded.created_at
                """,
                (
                    sid,
                    project_id,
                    stage,
                    int(page_index),
                    page_url,
                    final_url or page_url,
                    request_method.upper(),
                    request_body_sha256,
                    request_meta_json,
                    charset,
                    fetch_mode,
                    sample_format,
                    str(file_path),
                    sha,
                    byte_size,
                    now,
                ),
            )
            conn.execute("UPDATE projects SET updated_at=? WHERE id=?", (now, project_id))

        for p in obsolete_paths:
            try:
                Path(p).unlink(missing_ok=True)
            except OSError:
                pass

        return {
            "id": sid,
            "stage": stage,
            "pageIndex": int(page_index),
            "pageUrl": page_url,
            "finalUrl": final_url or page_url,
            "requestMethod": request_method.upper(),
            "requestBodySha256": request_body_sha256,
            "requestMeta": request_meta,
            "charset": charset,
            "fetchMode": fetch_mode,
            "sampleFormat": sample_format,
            "sha256": sha,
            "byteSize": byte_size,
            "createdAt": now,
        }

    def load_search_request_meta(self, project_id: str) -> dict[str, Any] | None:
        """Return persisted search request metadata (method/urlTemplate/charset/formFields) for stage search[0]."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT request_meta_json FROM snapshots WHERE project_id=? AND stage='search' AND page_index=0",
                (project_id,),
            ).fetchone()
        if row is None:
            return None
        parsed = _loads_opt(row["request_meta_json"])
        return parsed if isinstance(parsed, dict) else None

    def load_stage_samples(self, project_id: str) -> dict[str, list[PageSample]]:
        """Load all persisted snapshots for a project grouped by stage, ordered by page_index."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM snapshots WHERE project_id=? ORDER BY stage, page_index",
                (project_id,),
            ).fetchall()
        out: dict[str, list[PageSample]] = {}
        for r in rows:
            path = Path(r["html_path"])
            if not path.is_file():
                continue
            html = path.read_bytes().decode("utf-8", errors="replace")
            sample = PageSample(
                pageUrl=r["final_url"] or r["page_url"],
                requestedUrl=r["page_url"],
                stage=r["stage"],
                html=html,
                inputKind="http" if r["fetch_mode"] == "http" else ("playwright" if r["fetch_mode"] == "browser" else "fixture"),
                sampleFormat=r["sample_format"] or "html",
                sha256=r["sha256"],
                byteSize=int(r["byte_size"]),
                requestMethod=r["request_method"] or "GET",
                requestBodySha256=r["request_body_sha256"],
            )
            out.setdefault(r["stage"], []).append(sample)
        return out
