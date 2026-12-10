"""Deterministic CLI builder for BookSource Studio static community catalog and exports."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.community import build_community_catalog, validate_community_directory


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build BookSource Studio static community index, rules, and exports.")
    parser.add_argument(
        "--community-dir",
        type=Path,
        default=ROOT / "community",
        help="Source community directory containing submissions/ and optional takedowns.json.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Destination directory for built index.json, sources/, and downloads/ (defaults to --community-dir).",
    )
    parser.add_argument(
        "--baseline-state",
        type=Path,
        default=None,
        help="Trusted baseline community/state.json for monotonic revision, delisted-revision immutability, and takedown checks.",
    )
    parser.add_argument(
        "--candidate-state",
        type=Path,
        default=None,
        help="Candidate community/state.json to verify against exact derived next state before building.",
    )
    parser.add_argument(
        "--baseline-index",
        type=Path,
        default=None,
        help="Legacy baseline index.json (migration fallback when state.json does not exist yet).",
    )
    parser.add_argument(
        "--allow-empty-baseline",
        action="store_true",
        help="Explicitly allow building without a baseline (only for initial catalog bootstrap).",
    )
    parser.add_argument(
        "--verification-samples",
        type=Path,
        default=None,
        help="Optional external private verification samples JSON map (never stored inside community/submissions/).",
    )
    parser.add_argument(
        "--write-state",
        type=Path,
        default=None,
        help="Write derived trusted state ledger JSON to this path after successful validation/build.",
    )
    parser.add_argument(
        "--sync-web-public",
        action="store_true",
        help="Mirror built index.json, sources/, downloads/, and packages/ into apps/web/public/community/.",
    )
    parser.add_argument(
        "--verify-determinism",
        action="store_true",
        help="Build twice into isolated temp directories and assert identical file paths and SHA-256 digests.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON build report.",
    )
    args = parser.parse_args(argv)

    validation = validate_community_directory(
        args.community_dir,
        baseline_state_path=args.baseline_state,
        candidate_state_path=args.candidate_state,
        baseline_index_path=args.baseline_index,
        allow_empty_baseline=args.allow_empty_baseline,
        verification_samples_path=args.verification_samples,
    )
    if not validation.ok:
        if args.json:
            print(json.dumps(validation.model_dump(mode="json"), ensure_ascii=False, indent=2))
        else:
            print("Community validation failed before build:", file=sys.stderr)
            for diag in validation.diagnostics:
                print(
                    f"  - [{diag.code}] {diag.filePath} ({diag.fieldPath}): {diag.message}",
                    file=sys.stderr,
                )
        return 1

    if args.verify_determinism:
        with tempfile.TemporaryDirectory(prefix="community-det-a-") as dir_a, tempfile.TemporaryDirectory(
            prefix="community-det-b-"
        ) as dir_b:
            res_a = build_community_catalog(
                args.community_dir,
                output_dir=Path(dir_a),
                baseline_state_path=args.baseline_state,
                candidate_state_path=args.candidate_state,
                baseline_index_path=args.baseline_index,
                allow_empty_baseline=args.allow_empty_baseline,
                verification_samples_path=args.verification_samples,
            )
            res_b = build_community_catalog(
                args.community_dir,
                output_dir=Path(dir_b),
                baseline_state_path=args.baseline_state,
                candidate_state_path=args.candidate_state,
                baseline_index_path=args.baseline_index,
                allow_empty_baseline=args.allow_empty_baseline,
                verification_samples_path=args.verification_samples,
            )
            files_a = [(f.path, f.sha256, f.byteSize) for f in res_a.files]
            files_b = [(f.path, f.sha256, f.byteSize) for f in res_b.files]
            if files_a != files_b or res_a.indexSha256 != res_b.indexSha256:
                print("ERROR: Community build is NOT deterministic across repeated runs.", file=sys.stderr)
                return 2

    sync_dir = (ROOT / "apps" / "web" / "public" / "community") if args.sync_web_public else None
    result = build_community_catalog(
        args.community_dir,
        output_dir=args.output_dir,
        baseline_state_path=args.baseline_state,
        candidate_state_path=args.candidate_state,
        baseline_index_path=args.baseline_index,
        allow_empty_baseline=args.allow_empty_baseline,
        verification_samples_path=args.verification_samples,
        write_state_path=args.write_state,
        sync_web_public_dir=sync_dir,
    )

    if args.json:
        print(json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2))
    else:
        print(
            f"Built community catalog: {result.entryCount} entries, {result.takedownCount} takedowns, "
            f"indexSha256={result.indexSha256[:12]}... ({len(result.files)} files)"
        )
        if sync_dir is not None:
            print(f"Synced built catalog to {sync_dir.relative_to(ROOT)}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
