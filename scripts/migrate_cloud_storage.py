"""Copy and verify cloud objects from local directory storage into configured S3-compatible storage."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for path_item in (ROOT, ROOT / "apps" / "cloud-api", ROOT / "apps" / "local-engine"):
    s = str(path_item)
    if s not in sys.path:
        sys.path.insert(0, s)

from cloud_api.config import CloudConfig  # noqa: E402
from cloud_api.db.session import create_cloud_session_factory, create_pg_engine  # noqa: E402
from cloud_api.storage import PrivateObjectStorage, S3PrivateObjectStorage, create_private_storage, retry_pending_storage_cleanups  # noqa: E402
from cloud_api.storage_migration import migrate_local_to_s3  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Migrate and verify BookSource Studio cloud objects from local dir to S3.")
    parser.add_argument("--source-dir", type=Path, default=None, help="Local private object storage directory.")
    parser.add_argument("--database-url", default=None, help="Cloud PostgreSQL database URL (defaults to BSS_CLOUD_DATABASE_URL).")
    parser.add_argument("--verify-only", action="store_true", help="Only verify destination S3 objects against PostgreSQL metadata.")
    parser.add_argument("--retry-cleanups", action="store_true", help="Retry pending uncommitted rollback object deletions after migration.")
    parser.add_argument("--json", action="store_true", help="Output structured JSON report.")
    args = parser.parse_args(argv)

    cfg = CloudConfig(
        **(
            {"database_url": args.database_url}
            if args.database_url is not None
            else {}
        ),
        **(
            {"storage_dir": args.source_dir}
            if args.source_dir is not None
            else {}
        ),
    )
    if cfg.storage_backend != "s3":
        raise SystemExit("BSS_CLOUD_STORAGE_BACKEND must be set to 's3' (with BSS_CLOUD_S3_* configured) before migrating.")

    engine = create_pg_engine(cfg.database_url)
    session_factory = create_cloud_session_factory(engine)
    source = PrivateObjectStorage(cfg.storage_dir, max_object_bytes=max(cfg.max_export_bytes, cfg.max_package_bytes))
    destination = create_private_storage(cfg)
    assert isinstance(destination, S3PrivateObjectStorage)
    try:
        report = migrate_local_to_s3(
            session_factory=session_factory,
            source=source,
            destination=destination,
            verify_only=args.verify_only,
        )
        payload = report.to_dict()
        if args.retry_cleanups:
            payload["cleanupRetry"] = retry_pending_storage_cleanups(destination, session_factory)
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(
                f"Storage migration ok={report.ok} referenced={report.totalReferenced} "
                f"copied={report.copied} verified={report.verified} "
                f"missing={report.missing} mismatched={report.mismatched}"
            )
            if report.errors:
                for err in report.errors:
                    print(f"  ERROR [{err['code']}] {err['storageKey']}: {err['message']}", file=sys.stderr)
        return 0 if report.ok else 2
    finally:
        destination.close()
        source.close()
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
