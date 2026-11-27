"""PostgreSQL engine, session factory, and Alembic helpers for Cloud API."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker


def _cloud_alembic_config(database_url: str) -> Config:
    db_dir = Path(__file__).resolve().parent
    cloud_api_root = db_dir.parent.parent
    cfg = Config(str(cloud_api_root / "alembic.ini"))
    cfg.set_main_option("script_location", str(db_dir / "migrations"))
    cfg.set_main_option("sqlalchemy.url", database_url)
    return cfg


def create_pg_engine(database_url: str) -> Engine:
    return create_engine(database_url, pool_pre_ping=True, future=True)


def create_cloud_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


def run_cloud_migrations(database_url: str, revision: str = "head") -> None:
    command.upgrade(_cloud_alembic_config(database_url), revision)


def downgrade_cloud_migrations(database_url: str, revision: str = "base") -> None:
    command.downgrade(_cloud_alembic_config(database_url), revision)
