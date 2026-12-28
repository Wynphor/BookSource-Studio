"""Cloud project package API with cloud error translation."""

from functools import wraps

from core import project_package
from core.project_package import (
    EXCLUDED_LOCAL_ONLY_CATEGORIES as EXCLUDED_LOCAL_ONLY_CATEGORIES,
    FORBIDDEN_SYNC_KEYS_LOWER as FORBIDDEN_SYNC_KEYS_LOWER,
    PackageReplayScope as PackageReplayScope,
    build_page_sample_from_bytes as build_page_sample_from_bytes,
    canonical_sha256 as canonical_sha256,
    decode_snapshot_bytes as decode_snapshot_bytes,
    issue_import_preview_token as issue_import_preview_token,
    resolve_version_export_bindings as resolve_version_export_bindings,
)

from .config import CloudAppError


def with_cloud_package_errors(function):
    @wraps(function)
    def translated(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except project_package.ProjectPackageError as exc:
            raise CloudAppError(exc.status_code, exc.code, exc.message, exc.field_path) from exc

    return translated


scan_forbidden_sync_keys = with_cloud_package_errors(project_package.scan_forbidden_sync_keys)
parse_and_validate_package = with_cloud_package_errors(project_package.parse_and_validate_package)
verify_import_preview_token = with_cloud_package_errors(project_package.verify_import_preview_token)
