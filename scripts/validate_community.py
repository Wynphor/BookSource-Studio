"""Offline CLI validator for BookSource Studio community submissions."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.community import validate_community_directory, write_accepted_state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate BookSource Studio static community submissions offline.")
    parser.add_argument(
        "--community-dir",
        type=Path,
        default=ROOT / "community",
        help="Path to community directory containing submissions/ and optional takedowns.json.",
    )
    parser.add_argument(
        "--baseline-state",
        type=Path,
        default=None,
        help="Trusted baseline community/state.json storing persistent revision & takedown history.",
    )
    parser.add_argument(
        "--candidate-state",
        type=Path,
        default=None,
        help="Candidate community/state.json to verify against exact derived next state.",
    )
    parser.add_argument(
        "--baseline-index",
        type=Path,
        default=None,
        help="Legacy baseline community/index.json (migration fallback when state.json does not exist yet).",
    )
    parser.add_argument(
        "--allow-empty-baseline",
        action="store_true",
        help="Explicitly allow validating without a baseline (only for initial catalog bootstrap).",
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
        help="When validation succeeds, write derived trusted state JSON to this path.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON validation report.",
    )
    args = parser.parse_args(argv)

    report = validate_community_directory(
        args.community_dir,
        baseline_state_path=args.baseline_state,
        candidate_state_path=args.candidate_state,
        baseline_index_path=args.baseline_index,
        allow_empty_baseline=args.allow_empty_baseline,
        verification_samples_path=args.verification_samples,
    )

    if report.ok and args.write_state is not None and report.derivedState is not None:
        write_accepted_state(args.write_state, report.derivedState)

    if args.json:
        print(json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2))
    else:
        if report.ok:
            print(
                f"OK: validated {len(report.submissions)} submission revision(s), "
                f"{len(report.takedowns)} takedown record(s) in '{args.community_dir}'."
            )
        else:
            print(
                f"FAILED: {len(report.diagnostics)} validation error(s) in '{args.community_dir}':",
                file=sys.stderr,
            )
            for diag in report.diagnostics:
                print(
                    f"  - [{diag.code}] {diag.filePath} ({diag.fieldPath}): {diag.message}",
                    file=sys.stderr,
                )

    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
