"""Safety guards and ephemeral database lifecycle for P4 Cloud verification runs."""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Iterable
from datetime import datetime, timezone

import psycopg
from sqlalchemy.engine.url import make_url

RUN_ID_RE = re.compile(r"^[0-9a-f]{8,32}$")
VERIFICATION_DB_PREFIX = "bss_cloud_verify_"
VERIFICATION_DB_NAME_RE = re.compile(r"^bss_cloud_verify_[0-9a-f]{8,32}$")
SIMULATED_RUNTIME_DB_PREFIX = "bss_cloud_sim_runtime_"
SIMULATED_RUNTIME_DB_NAME_RE = re.compile(r"^bss_cloud_sim_runtime_[0-9a-f]{8,32}$")
VERIFICATION_MARKER_TABLE = "_bss_cloud_verify_marker"
FORBIDDEN_RUNTIME_DB_NAMES = frozenset({"bss_cloud", "postgres", "template0", "template1"})
_URL_CRED_RE = re.compile(r"(://[^:/@\s]+:)([^@/\s]+)(@)")


class UnsafeTestDatabaseError(RuntimeError):
    """Raised when destructive test setup targets a non-isolated or unverified database."""


def redact_database_url(database_url: str) -> str:
    """Return database URL with any password masked."""
    try:
        parsed = make_url(database_url.strip())
        return parsed.render_as_string(hide_password=True)
    except Exception:
        return _URL_CRED_RE.sub(r"\1***\3", database_url.strip())


def _scrub_secret_from_text(text: str, raw_url: str) -> str:
    cleaned = _URL_CRED_RE.sub(r"\1***\3", text)
    try:
        pw = make_url(raw_url).password
        if pw:
            cleaned = cleaned.replace(pw, "***")
    except Exception:
        pass
    return cleaned


def _to_psycopg_conninfo(database_url: str) -> str:
    parsed = make_url(database_url.strip())
    if parsed.get_backend_name() != "postgresql":
        raise UnsafeTestDatabaseError(
            f"UNSAFE_TEST_DATABASE: Expected a PostgreSQL URL, got '{redact_database_url(database_url)}'."
        )
    return parsed.set(drivername="postgresql").render_as_string(hide_password=False)


def _normalized_pg_identity(database_url: str) -> tuple[str, int, str]:
    parsed = make_url(database_url.strip())
    if parsed.get_backend_name() != "postgresql":
        raise UnsafeTestDatabaseError(
            f"UNSAFE_TEST_DATABASE: Non-PostgreSQL URL rejected: '{redact_database_url(database_url)}'."
        )
    host = (parsed.host or "127.0.0.1").strip().lower()
    if host == "localhost":
        host = "127.0.0.1"
    port = int(parsed.port or 5432)
    db_name = (parsed.database or "").strip()
    return host, port, db_name


def _validate_run_id(run_id: str | None) -> str:
    clean = (run_id or "").strip().lower()
    if not clean or not RUN_ID_RE.fullmatch(clean):
        raise UnsafeTestDatabaseError(
            "UNSAFE_TEST_DATABASE: Missing or invalid verification run_id; set BSS_CLOUD_VERIFY_RUN_ID "
            "to an 8-32 char lowercase hex run identifier matching the provisioned ephemeral DB."
        )
    return clean


def _verify_marker_in_db(
    database_url: str,
    *,
    expected_run_id: str,
    expected_purpose: str,
) -> None:
    redacted = redact_database_url(database_url)
    conninfo = _to_psycopg_conninfo(database_url)
    try:
        with psycopg.connect(conninfo, connect_timeout=5) as conn:
            exists = conn.execute(
                "SELECT to_regclass(%s)", (f"public.{VERIFICATION_MARKER_TABLE}",)
            ).fetchone()
            if not exists or exists[0] is None:
                raise UnsafeTestDatabaseError(
                    f"UNSAFE_TEST_DATABASE: Target '{redacted}' is missing marker table "
                    f"'{VERIFICATION_MARKER_TABLE}'; refusing destructive actions."
                )
            rows = conn.execute(
                f"SELECT run_id, purpose FROM {VERIFICATION_MARKER_TABLE}"
            ).fetchall()
    except UnsafeTestDatabaseError:
        raise
    except Exception as exc:
        safe_msg = _scrub_secret_from_text(str(exc), database_url)
        raise UnsafeTestDatabaseError(
            f"UNSAFE_TEST_DATABASE: Could not verify ephemeral database '{redacted}' "
            f"({type(exc).__name__}: {safe_msg})."
        ) from None

    valid_runs = [str(r[0]) for r in rows if len(r) >= 2 and r[1] == expected_purpose]
    if not valid_runs:
        raise UnsafeTestDatabaseError(
            f"UNSAFE_TEST_DATABASE: Target '{redacted}' has no valid '{expected_purpose}' marker row."
        )
    if expected_run_id not in valid_runs:
        raise UnsafeTestDatabaseError(
            f"UNSAFE_TEST_DATABASE: Target '{redacted}' marker run_id {valid_runs} does not match "
            f"expected run_id '{expected_run_id}'."
        )


def assert_isolated_verification_database(
    database_url: str | None,
    *,
    expected_run_id: str | None = None,
    require_run_id: bool = True,
    forbidden_urls: Iterable[str] = (),
) -> tuple[str, str]:
    """Verify target DB is an ephemeral verification database created for this run."""
    if not database_url or not database_url.strip():
        raise UnsafeTestDatabaseError(
            "UNSAFE_TEST_DATABASE: Verification database URL is empty. Set BSS_CLOUD_TEST_DATABASE_URL "
            "to an ephemeral 'bss_cloud_verify_<run_id>' database (never a runtime database)."
        )

    redacted = redact_database_url(database_url)
    clean_run_id = _validate_run_id(expected_run_id) if require_run_id else (expected_run_id or "").strip().lower()
    host, port, db_name = _normalized_pg_identity(database_url)

    if (
        db_name in FORBIDDEN_RUNTIME_DB_NAMES
        or SIMULATED_RUNTIME_DB_NAME_RE.fullmatch(db_name)
        or not VERIFICATION_DB_NAME_RE.fullmatch(db_name)
    ):
        raise UnsafeTestDatabaseError(
            f"UNSAFE_TEST_DATABASE: Refusing to run destructive test actions against '{redacted}'. "
            f"Database name '{db_name}' is not an isolated ephemeral '{VERIFICATION_DB_PREFIX}<run_id>' database."
        )

    if clean_run_id and db_name != f"{VERIFICATION_DB_PREFIX}{clean_run_id}":
        raise UnsafeTestDatabaseError(
            f"UNSAFE_TEST_DATABASE: Verification DB '{db_name}' does not match "
            f"BSS_CLOUD_VERIFY_RUN_ID '{clean_run_id}'."
        )

    forbidden_identities: set[tuple[str, int, str]] = set()
    candidates = list(forbidden_urls)
    for env_key in ("BSS_CLOUD_DATABASE_URL", "BSS_CLOUD_SIM_RUNTIME_URL"):
        env_val = os.environ.get(env_key)
        if env_val:
            candidates.append(env_val)
    for item in candidates:
        if not item or not item.strip():
            continue
        try:
            forbidden_identities.add(_normalized_pg_identity(item))
        except Exception:
            continue

    if (host, port, db_name) in forbidden_identities:
        raise UnsafeTestDatabaseError(
            f"UNSAFE_TEST_DATABASE: Target '{redacted}' matches a protected runtime/configured database."
        )

    resolved_run_id = clean_run_id or db_name.removeprefix(VERIFICATION_DB_PREFIX)
    _verify_marker_in_db(
        database_url,
        expected_run_id=resolved_run_id,
        expected_purpose="ephemeral_verification",
    )
    return db_name, resolved_run_id


def verify_test_env_or_raise(*, forbidden_urls: Iterable[str] = ()) -> str:
    """Validate BSS_CLOUD_TEST_DATABASE_URL and BSS_CLOUD_VERIFY_RUN_ID from env and return URL."""
    url = os.environ.get("BSS_CLOUD_TEST_DATABASE_URL", "").strip()
    expected_run_id = os.environ.get("BSS_CLOUD_VERIFY_RUN_ID", "").strip() or None
    assert_isolated_verification_database(
        url,
        expected_run_id=expected_run_id,
        require_run_id=True,
        forbidden_urls=forbidden_urls,
    )
    return url


def _create_marked_ephemeral_db(
    admin_database_url: str,
    *,
    prefix: str,
    name_re: re.Pattern[str],
    run_id: str | None,
    purpose: str,
) -> tuple[str, str, str]:
    clean_run_id = _validate_run_id(run_id or uuid.uuid4().hex[:16])
    db_name = f"{prefix}{clean_run_id}"
    if not name_re.fullmatch(db_name):
        raise ValueError(f"Invalid ephemeral database name '{db_name}'.")

    parsed = make_url(admin_database_url.strip())
    if parsed.get_backend_name() != "postgresql":
        raise UnsafeTestDatabaseError(
            f"Expected PostgreSQL admin URL, got '{redact_database_url(admin_database_url)}'."
        )
    maint_url = parsed.set(database="postgres")
    target_url = parsed.set(database=db_name)

    maint_raw = maint_url.render_as_string(hide_password=False)
    maint_conninfo = _to_psycopg_conninfo(maint_raw)
    try:
        with psycopg.connect(maint_conninfo, autocommit=True, connect_timeout=5) as conn:
            conn.execute(f'CREATE DATABASE "{db_name}"')
    except Exception as exc:
        safe_msg = _scrub_secret_from_text(str(exc), maint_raw)
        raise UnsafeTestDatabaseError(
            f"Failed creating ephemeral database '{db_name}' on "
            f"'{redact_database_url(maint_url.render_as_string(hide_password=True))}': "
            f"{type(exc).__name__}: {safe_msg}"
        ) from None

    target_url_full = target_url.render_as_string(hide_password=False)
    target_conninfo = _to_psycopg_conninfo(target_url_full)
    try:
        with psycopg.connect(target_conninfo, autocommit=True, connect_timeout=5) as conn:
            conn.execute(
                f"""
                CREATE TABLE {VERIFICATION_MARKER_TABLE} (
                    run_id TEXT PRIMARY KEY,
                    purpose TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            conn.execute(
                f"INSERT INTO {VERIFICATION_MARKER_TABLE} (run_id, purpose, created_at) VALUES (%s, %s, %s)",
                (clean_run_id, purpose, datetime.now(timezone.utc)),
            )
    except Exception as exc:
        safe_msg = _scrub_secret_from_text(str(exc), target_url_full)
        raise UnsafeTestDatabaseError(
            f"Failed initializing marker on ephemeral database '{redact_database_url(target_url_full)}': "
            f"{type(exc).__name__}: {safe_msg}"
        ) from None
    return target_url_full, db_name, clean_run_id


def create_ephemeral_verification_db(
    admin_database_url: str,
    *,
    run_id: str | None = None,
) -> tuple[str, str, str]:
    """Create an isolated PostgreSQL verification database with a sentinel marker table."""
    return _create_marked_ephemeral_db(
        admin_database_url,
        prefix=VERIFICATION_DB_PREFIX,
        name_re=VERIFICATION_DB_NAME_RE,
        run_id=run_id,
        purpose="ephemeral_verification",
    )


def create_ephemeral_simulated_runtime_db(
    admin_database_url: str,
    *,
    run_id: str,
) -> tuple[str, str, str]:
    """Create a dedicated ephemeral simulated-runtime DB for negative isolation probes."""
    return _create_marked_ephemeral_db(
        admin_database_url,
        prefix=SIMULATED_RUNTIME_DB_PREFIX,
        name_re=SIMULATED_RUNTIME_DB_NAME_RE,
        run_id=run_id,
        purpose="ephemeral_simulated_runtime",
    )


def _drop_marked_ephemeral_db(
    admin_database_url: str,
    db_name: str,
    *,
    prefix: str,
    name_re: re.Pattern[str],
    expected_run_id: str,
    expected_purpose: str,
) -> None:
    clean_run_id = _validate_run_id(expected_run_id)
    if not name_re.fullmatch(db_name) or db_name != f"{prefix}{clean_run_id}":
        raise UnsafeTestDatabaseError(
            f"Refusing to drop non-matching/non-ephemeral database '{db_name}' for run_id '{clean_run_id}'."
        )

    parsed = make_url(admin_database_url.strip())
    if parsed.get_backend_name() != "postgresql":
        raise UnsafeTestDatabaseError(
            f"Refusing drop on non-PostgreSQL admin URL '{redact_database_url(admin_database_url)}'."
        )
    target_url = parsed.set(database=db_name).render_as_string(hide_password=False)
    _verify_marker_in_db(
        target_url,
        expected_run_id=clean_run_id,
        expected_purpose=expected_purpose,
    )

    maint_raw = parsed.set(database="postgres").render_as_string(hide_password=False)
    maint_conninfo = _to_psycopg_conninfo(maint_raw)
    try:
        with psycopg.connect(maint_conninfo, autocommit=True, connect_timeout=5) as conn:
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (db_name,),
            )
            conn.execute(f'DROP DATABASE "{db_name}"')
            remaining = conn.execute(
                "SELECT datname FROM pg_database WHERE datname = %s",
                (db_name,),
            ).fetchall()
            if remaining:
                raise UnsafeTestDatabaseError(
                    f"Cleanup verification failed: database '{db_name}' still present after DROP DATABASE."
                )
    except UnsafeTestDatabaseError:
        raise
    except Exception as exc:
        safe_msg = _scrub_secret_from_text(str(exc), maint_raw)
        raise UnsafeTestDatabaseError(
            f"Failed dropping ephemeral database '{db_name}': {type(exc).__name__}: {safe_msg}"
        ) from None


def drop_ephemeral_verification_db(
    admin_database_url: str,
    db_name: str,
    *,
    expected_run_id: str | None = None,
) -> None:
    """Verify sentinel marker and strictly drop the ephemeral verification database."""
    _drop_marked_ephemeral_db(
        admin_database_url,
        db_name,
        prefix=VERIFICATION_DB_PREFIX,
        name_re=VERIFICATION_DB_NAME_RE,
        expected_run_id=expected_run_id or "",
        expected_purpose="ephemeral_verification",
    )


def drop_ephemeral_simulated_runtime_db(
    admin_database_url: str,
    db_name: str,
    *,
    expected_run_id: str,
) -> None:
    """Verify sentinel marker and strictly drop the ephemeral simulated-runtime database."""
    _drop_marked_ephemeral_db(
        admin_database_url,
        db_name,
        prefix=SIMULATED_RUNTIME_DB_PREFIX,
        name_re=SIMULATED_RUNTIME_DB_NAME_RE,
        expected_run_id=expected_run_id,
        expected_purpose="ephemeral_simulated_runtime",
    )


def list_ephemeral_dbs_for_run(admin_database_url: str, *, run_id: str) -> list[str]:
    """Return any verification or simulated-runtime databases still present for run_id."""
    clean_run_id = _validate_run_id(run_id)
    targets = (
        f"{VERIFICATION_DB_PREFIX}{clean_run_id}",
        f"{SIMULATED_RUNTIME_DB_PREFIX}{clean_run_id}",
    )
    parsed = make_url(admin_database_url.strip())
    maint_raw = parsed.set(database="postgres").render_as_string(hide_password=False)
    maint_conninfo = _to_psycopg_conninfo(maint_raw)
    try:
        with psycopg.connect(maint_conninfo, connect_timeout=5) as conn:
            rows = conn.execute(
                "SELECT datname FROM pg_database WHERE datname = ANY(%s) ORDER BY datname",
                (list(targets),),
            ).fetchall()
        return [str(r[0]) for r in rows]
    except Exception as exc:
        safe_msg = _scrub_secret_from_text(str(exc), maint_raw)
        raise UnsafeTestDatabaseError(
            f"Failed verifying cleanup state for run_id '{clean_run_id}': {type(exc).__name__}: {safe_msg}"
        ) from None
