"""Generate the legacy v0001 SQLite fixture database for P0-07 migration tests."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import text

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "local-engine"))

from local_engine.db.session import create_sqlite_engine


def main() -> None:
    out_db = ROOT / "tests" / "fixtures" / "db" / "legacy_v0001_sample.db"
    out_db.parent.mkdir(parents=True, exist_ok=True)
    if out_db.exists():
        out_db.unlink()

    alembic_cfg = Config(str(ROOT / "apps" / "local-engine" / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(ROOT / "apps" / "local-engine" / "local_engine" / "db" / "migrations"))
    alembic_cfg.set_main_option("sqlalchemy.url", f"sqlite:///{out_db.as_posix()}")

    command.upgrade(alembic_cfg, "0001_initial_p0")

    engine = create_sqlite_engine(out_db)
    now = datetime(2026, 11, 1, 12, 0, 0, tzinfo=timezone.utc).isoformat()
    spec_text = (ROOT / "tests" / "fixtures" / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8")
    snap_bytes = (ROOT / "tests" / "fixtures" / "novel_site" / "search.html").read_bytes()
    snap_sha = hashlib.sha256(snap_bytes).hexdigest()

    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO projects (id, name, kind, revision, created_at, updated_at) VALUES (:id, :name, :kind, :rev, :ca, :ua)"),
            {"id": "proj-legacy-1", "name": "Legacy Novel Project", "kind": "novel", "rev": 1, "ca": now, "ua": now},
        )
        conn.execute(
            text("INSERT INTO websites (id, project_id, base_url, fetch_strategy, created_at) VALUES (:id, :pid, :url, :fs, :ca)"),
            {"id": "site-legacy-1", "pid": "proj-legacy-1", "url": "https://fixture.example.test", "fs": "http", "ca": now},
        )
        conn.execute(
            text("INSERT INTO source_models (id, project_id, website_id, current_version_id, created_at) VALUES (:id, :pid, :wid, :cvid, :ca)"),
            {"id": "src-legacy-1", "pid": "proj-legacy-1", "wid": "site-legacy-1", "cvid": "rs-legacy-1", "ca": now},
        )
        conn.execute(
            text("INSERT INTO rule_sets (id, source_id, version, schema_version, spec_json, parent_version_id, origin, created_at) VALUES (:id, :sid, :ver, :sv, :sj, :pvid, :orig, :ca)"),
            {"id": "rs-legacy-1", "sid": "src-legacy-1", "ver": 1, "sv": 1, "sj": spec_text, "pvid": None, "orig": "manual", "ca": now},
        )
        conn.execute(
            text("INSERT INTO page_snapshots (id, website_id, stage, status, rel_path, sha256, byte_size, captured_at) VALUES (:id, :wid, :st, :status, :rp, :sha, :sz, :ca)"),
            {"id": "snap-legacy-1", "wid": "site-legacy-1", "st": "search", "status": "captured", "rp": "legacy/search.html", "sha": snap_sha, "sz": len(snap_bytes), "ca": now},
        )
        conn.execute(
            text("INSERT INTO rule_set_samples (rule_set_id, stage, snapshot_id) VALUES (:rsid, :st, :sid)"),
            {"rsid": "rs-legacy-1", "st": "search", "sid": "snap-legacy-1"},
        )
        # Switch out of WAL before committing fixture file so single .db file is self-contained
        conn.execute(text("PRAGMA journal_mode=DELETE"))
    engine.dispose()
    print(f"Wrote legacy v0001 fixture DB: {out_db.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
