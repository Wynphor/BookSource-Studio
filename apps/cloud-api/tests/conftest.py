"""Shared pytest fixtures for P4 Cloud tests enforcing strict ephemeral database isolation."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from sqlalchemy import text

CLOUD_TESTS_DIR = Path(__file__).resolve().parent
CLOUD_API_ROOT = CLOUD_TESTS_DIR.parent
REPO_ROOT = CLOUD_API_ROOT.parent.parent

for p in (REPO_ROOT, CLOUD_API_ROOT, REPO_ROOT / "apps" / "local-engine"):
    s = str(p)
    if s not in sys.path:
        sys.path.insert(0, s)

from cloud_api.config import DEFAULT_CLOUD_DATABASE_URL  # noqa: E402
from cloud_api.db.safety import (  # noqa: E402
    UnsafeTestDatabaseError,
    assert_isolated_verification_database,
    verify_test_env_or_raise,
)
from cloud_api.db.session import create_pg_engine, run_cloud_migrations  # noqa: E402

CLOUD_TEST_TABLES_TRUNCATE = """
TRUNCATE TABLE
    cloud_storage_cleanup_tasks,
    cloud_import_uploads,
    exports,
    test_results,
    test_runs,
    job_events,
    jobs,
    rule_set_samples,
    page_snapshots,
    project_community_origins,
    rule_set_provenance,
    rule_sets,
    source_models,
    websites,
    projects,
    cloud_sessions,
    cloud_users
RESTART IDENTITY CASCADE;
"""


def _forbidden_runtime_urls() -> list[str]:
    return [
        DEFAULT_CLOUD_DATABASE_URL,
        os.environ.get("BSS_CLOUD_DATABASE_URL", ""),
        os.environ.get("BSS_CLOUD_SIM_RUNTIME_URL", ""),
        os.environ.get("BSS_CLOUD_REAL_RUNTIME_URL", ""),
    ]


def get_verified_cloud_test_database_url() -> str:
    """Return isolated verification DB URL or fail immediately before any destructive SQL runs."""
    return verify_test_env_or_raise(forbidden_urls=_forbidden_runtime_urls())


def pytest_sessionstart(session: pytest.Session) -> None:
    try:
        get_verified_cloud_test_database_url()
    except UnsafeTestDatabaseError as exc:
        pytest.exit(str(exc), returncode=4)


@pytest.fixture(scope="session")
def cloud_database_url() -> str:
    url = get_verified_cloud_test_database_url()
    run_cloud_migrations(url, "head")
    return url


@pytest.fixture(autouse=True)
def clean_cloud_pg(cloud_database_url: str):
    # Re-verify isolation guard on EVERY test setup & teardown before running TRUNCATE
    verified_url = get_verified_cloud_test_database_url()
    if verified_url != cloud_database_url:
        raise UnsafeTestDatabaseError(
            "UNSAFE_TEST_DATABASE: BSS_CLOUD_TEST_DATABASE_URL changed mid-session; refusing TRUNCATE."
        )
    run_cloud_migrations(cloud_database_url, "head")
    engine = create_pg_engine(cloud_database_url)
    with engine.begin() as conn:
        conn.execute(text(CLOUD_TEST_TABLES_TRUNCATE))
    engine.dispose()
    yield
    if get_verified_cloud_test_database_url() != cloud_database_url:
        raise UnsafeTestDatabaseError(
            "UNSAFE_TEST_DATABASE: BSS_CLOUD_TEST_DATABASE_URL changed mid-session; refusing TRUNCATE."
        )
    engine = create_pg_engine(cloud_database_url)
    with engine.begin() as conn:
        conn.execute(text(CLOUD_TEST_TABLES_TRUNCATE))
    engine.dispose()
