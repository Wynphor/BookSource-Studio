"""User-run local CLI tool to export a read-only SQLite project into ProjectPackageV1 JSON for Cloud import."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for p in (ROOT, ROOT / "apps" / "cloud-api", ROOT / "apps" / "local-engine"):
    s = str(p)
    if s not in sys.path:
        sys.path.insert(0, s)

from cloud_api.sqlite_exporter import export_sqlite_to_package  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read local SQLite DB strictly read-only and emit a ProjectPackageV1 JSON file for Cloud import."
    )
    parser.add_argument("--sqlite-path", type=Path, required=True)
    parser.add_argument("--snapshots-dir", type=Path, default=None)
    parser.add_argument("--source-project-id", default=None)
    parser.add_argument("--include-samples", action="store_true")
    parser.add_argument("--snapshot-id", action="append", dest="snapshot_ids", default=None)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--json", action="store_true", help="Print export summary metadata to stdout.")
    args = parser.parse_args(argv)

    pkg, meta = export_sqlite_to_package(
        sqlite_path=args.sqlite_path,
        snapshots_dir=args.snapshots_dir,
        source_project_id=args.source_project_id,
        include_samples=args.include_samples,
        snapshot_ids=args.snapshot_ids,
    )
    payload_bytes = (json.dumps(pkg.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    payload_sha = hashlib.sha256(payload_bytes).hexdigest()

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_bytes(payload_bytes)
    else:
        sys.stdout.write(payload_bytes.decode("utf-8"))

    if args.json and args.output is not None:
        print(
            json.dumps(
                {
                    "ok": True,
                    "outputFile": str(args.output.resolve()),
                    "packageSha256": payload_sha,
                    **meta,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
