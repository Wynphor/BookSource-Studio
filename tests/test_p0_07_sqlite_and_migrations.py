"""P0-07: SQLite schema creation, legacy v0001 migration, concurrency, transactions, and snapshot index."""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError

from local_engine.db.models import PageSnapshot, Project, RuleSet, RuleSetSample, SourceModel, Website
from local_engine.db.session import (
    RevisionConflictError,
    create_session_factory,
    create_sqlite_engine,
    find_and_clean_orphan_snapshots,
    update_project_name,
    write_snapshot_atomic,
)
from tests.helpers import FIXTURES_DIR, REPO_ROOT


def _alembic_cfg(db_path: Path) -> Config:
    cfg = Config(str(REPO_ROOT / "apps" / "local-engine" / "alembic.ini"))
    cfg.set_main_option(
        "script_location",
        str(REPO_ROOT / "apps" / "local-engine" / "local_engine" / "db" / "migrations"),
    )
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    return cfg


def test_p0_07_legacy_migration_and_new_db(tmp_path: Path) -> None:
    # 1. Fresh DB upgrade to head
    fresh_db = tmp_path / "fresh.db"
    command.upgrade(_alembic_cfg(fresh_db), "head")
    fresh_engine = create_sqlite_engine(fresh_db)
    inspector = inspect(fresh_engine)
    assert set(inspector.get_table_names()) >= {
        "projects",
        "websites",
        "source_models",
        "rule_sets",
        "page_snapshots",
        "rule_set_samples",
    }
    fresh_engine.dispose()

    # 2. Upgrade copy of legacy v0001 fixture DB -> head (0002), preserving rows & adding encoding + index
    legacy_copy = tmp_path / "legacy_copy.db"
    shutil.copy2(FIXTURES_DIR / "db" / "legacy_v0001_sample.db", legacy_copy)
    command.upgrade(_alembic_cfg(legacy_copy), "head")

    engine = create_sqlite_engine(legacy_copy)
    SessionLocal = create_session_factory(engine)
    with SessionLocal() as session:
        proj = session.get(Project, "proj-legacy-1")
        assert proj is not None and proj.name == "Legacy Novel Project"
        snap = session.get(PageSnapshot, "snap-legacy-1")
        assert snap is not None and snap.encoding == "utf-8"
        rs = session.get(RuleSet, "rs-legacy-1")
        assert rs is not None and rs.version == 1

    indexes = {idx["name"] for idx in inspect(engine).get_indexes("page_snapshots")}
    assert "ix_page_snapshots_sha256" in indexes
    engine.dispose()


def test_p0_07_concurrency_transactions_and_snapshot_consistency(tmp_path: Path) -> None:
    db_path = tmp_path / "studio.db"
    snapshots_dir = tmp_path / "snapshots"
    command.upgrade(_alembic_cfg(db_path), "head")

    engine = create_sqlite_engine(db_path)
    SessionLocal = create_session_factory(engine)

    proj_id = str(uuid.uuid4())
    site_id = str(uuid.uuid4())
    src_id = str(uuid.uuid4())
    rs1_id = str(uuid.uuid4())
    snap_id = str(uuid.uuid4())

    snap_bytes = (FIXTURES_DIR / "novel_site" / "search.html").read_bytes()
    _, digest, byte_size = write_snapshot_atomic(snapshots_dir, "site1/search.html", snap_bytes)

    with SessionLocal() as session:
        session.add(Project(id=proj_id, name="P0 Project", kind="novel", revision=1))
        session.add(Website(id=site_id, project_id=proj_id, base_url="https://fixture.example.test"))
        session.add(SourceModel(id=src_id, project_id=proj_id, website_id=site_id, current_version_id=rs1_id))
        session.add(RuleSet(id=rs1_id, source_id=src_id, version=1, schema_version=1, spec_json="{}"))
        session.add(
            PageSnapshot(
                id=snap_id,
                website_id=site_id,
                stage="search",
                status="captured",
                rel_path="site1/search.html",
                sha256=digest,
                byte_size=byte_size,
            )
        )
        session.add(RuleSetSample(rule_set_id=rs1_id, stage="search", snapshot_id=snap_id))
        session.commit()

    # Optimistic concurrency conflict check (two sessions racing on revision=1)
    with SessionLocal() as s1, SessionLocal() as s2:
        new_rev = update_project_name(s1, project_id=proj_id, new_name="Renamed Once", expected_revision=1)
        s1.commit()
        assert new_rev == 2

        with pytest.raises(RevisionConflictError):
            update_project_name(s2, project_id=proj_id, new_name="Stale Write", expected_revision=1)
        s2.rollback()

    # Unique (source_id, version) constraint check
    with SessionLocal() as session:
        session.add(RuleSet(id=str(uuid.uuid4()), source_id=src_id, version=1, schema_version=1, spec_json="{}"))
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()

    # Multi-step transaction rollback atomicity (failed FK must roll back earlier RuleSet v2 insert)
    rs2_id = str(uuid.uuid4())
    with SessionLocal() as session:
        try:
            session.add(RuleSet(id=rs2_id, source_id=src_id, version=2, schema_version=1, spec_json="{}"))
            session.flush()
            session.add(RuleSetSample(rule_set_id=rs2_id, stage="search", snapshot_id="nonexistent-snapshot"))
            session.flush()
            session.commit()
        except IntegrityError:
            session.rollback()

    with SessionLocal() as session:
        assert session.get(RuleSet, rs2_id) is None

    # Orphan snapshot file detection & cleanup
    write_snapshot_atomic(snapshots_dir, "site1/orphan.html", b"<html>orphan</html>")
    with SessionLocal() as session:
        orphans = find_and_clean_orphan_snapshots(session, snapshots_dir, dry_run=False)
        assert orphans == ["site1/orphan.html"]
        assert not (snapshots_dir / "site1" / "orphan.html").exists()
        assert (snapshots_dir / "site1" / "search.html").exists()

    engine.dispose()
