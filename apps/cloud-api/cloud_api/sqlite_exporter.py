"""Compatibility entry point for the read-only SQLite export CLI."""

from core import sqlite_package

from .sync_package import with_cloud_package_errors


export_sqlite_to_package = with_cloud_package_errors(sqlite_package.export_sqlite_to_package)
