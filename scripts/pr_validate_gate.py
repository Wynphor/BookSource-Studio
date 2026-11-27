"""Trusted PR gate runner handling both docs-only PRs and untrusted community data PRs."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any


def _git_head_sha(repo_dir: Path) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip().lower()


def _git_tree_entries(repo_dir: Path) -> dict[str, tuple[str, str]]:
    """Read `{path: (mode, object_id)}` directly from committed Git tree at HEAD without executing PR files."""
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "ls-tree", "-r", "--full-tree", "-z", "HEAD"],
        capture_output=True,
        check=True,
    )
    entries: dict[str, tuple[str, str]] = {}
    for raw_rec in proc.stdout.split(b"\x00"):
        if not raw_rec:
            continue
        meta_bytes, _, path_bytes = raw_rec.partition(b"\t")
        if not path_bytes:
            continue
        meta_parts = meta_bytes.decode("utf-8").split()
        if len(meta_parts) >= 3:
            mode, _obj_type, oid = meta_parts[0], meta_parts[1], meta_parts[2]
            entries[path_bytes.decode("utf-8", errors="surrogateescape")] = (mode, oid)
    return entries


def is_community_data_path(path: str) -> bool:
    return (
        path == "community/state.json"
        or path == "community/takedowns.json"
        or path.startswith("community/submissions/")
    )


def run_pr_validate_gate(
    *,
    base_repo: Path,
    base_sha: str,
    pr_repo: Path,
    head_sha: str,
    work_dir: Path,
    python_exe: str = sys.executable,
) -> tuple[int, dict[str, Any]]:
    base_root = base_repo.resolve()
    pr_root = pr_repo.resolve()
    work_root = work_dir.resolve()
    work_root.mkdir(parents=True, exist_ok=True)

    actual_base = _git_head_sha(base_root)
    actual_head = _git_head_sha(pr_root)
    if actual_base != base_sha.strip().lower():
        return 1, {
            "ok": False,
            "code": "BASE_SHA_MISMATCH",
            "message": f"Base checkout HEAD '{actual_base}' does not match pinned base SHA '{base_sha}'.",
        }
    if actual_head != head_sha.strip().lower():
        return 1, {
            "ok": False,
            "code": "HEAD_SHA_MISMATCH",
            "message": f"PR checkout HEAD '{actual_head}' does not match pinned head SHA '{head_sha}'.",
        }

    base_tree = _git_tree_entries(base_root)
    pr_tree = _git_tree_entries(pr_root)
    all_paths = set(base_tree.keys()) | set(pr_tree.keys())
    changed_paths = sorted(p for p in all_paths if base_tree.get(p) != pr_tree.get(p))
    community_changed = [p for p in changed_paths if is_community_data_path(p)]

    if not community_changed:
        return 0, {
            "ok": True,
            "mode": "NO_COMMUNITY_DATA_CHANGES",
            "baseSha": actual_base,
            "headSha": actual_head,
            "changedPaths": changed_paths,
            "communityChangedPaths": [],
            "message": "No community submission, takedown, or state files modified; required gate check passed.",
        }

    base_state = base_root / "community" / "state.json"
    if not base_state.is_file():
        return 1, {
            "ok": False,
            "mode": "COMMUNITY_DATA_VALIDATED",
            "code": "MISSING_BASELINE_STATE",
            "message": f"Protected base commit '{actual_base}' is missing community/state.json.",
            "changedPaths": changed_paths,
            "communityChangedPaths": community_changed,
        }

    extracted_dir = work_root / "pr-community"
    ext_proc = subprocess.run(
        [
            python_exe,
            str(base_root / "scripts" / "extract_pr_community_data.py"),
            "--pr-community-dir",
            str(pr_root / "community"),
            "--output-dir",
            str(extracted_dir),
        ],
        cwd=str(base_root),
        capture_output=True,
        text=True,
        check=False,
    )
    if ext_proc.returncode != 0:
        return ext_proc.returncode, {
            "ok": False,
            "mode": "COMMUNITY_DATA_VALIDATED",
            "step": "extract_pr_community_data",
            "changedPaths": changed_paths,
            "communityChangedPaths": community_changed,
            "stderr": ext_proc.stderr.strip(),
        }

    cand_state = extracted_dir / "state.json"
    val_proc = subprocess.run(
        [
            python_exe,
            str(base_root / "scripts" / "validate_community.py"),
            "--community-dir",
            str(extracted_dir),
            "--baseline-state",
            str(base_state),
            "--candidate-state",
            str(cand_state),
            "--json",
        ],
        cwd=str(base_root),
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        val_payload = json.loads(val_proc.stdout)
    except json.JSONDecodeError:
        val_payload = {"ok": False, "stdout": val_proc.stdout, "stderr": val_proc.stderr}
    if val_proc.returncode != 0:
        return val_proc.returncode, {
            "ok": False,
            "mode": "COMMUNITY_DATA_VALIDATED",
            "step": "validate_community",
            "baseSha": actual_base,
            "headSha": actual_head,
            "changedPaths": changed_paths,
            "communityChangedPaths": community_changed,
            "validation": val_payload,
            "diagnostics": val_payload.get("diagnostics", []),
        }

    built_dir = work_root / "pr-built"
    bld_proc = subprocess.run(
        [
            python_exe,
            str(base_root / "scripts" / "build_community.py"),
            "--community-dir",
            str(extracted_dir),
            "--baseline-state",
            str(base_state),
            "--candidate-state",
            str(cand_state),
            "--output-dir",
            str(built_dir),
            "--verify-determinism",
            "--json",
        ],
        cwd=str(base_root),
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        bld_payload = json.loads(bld_proc.stdout)
    except json.JSONDecodeError:
        bld_payload = {"ok": False, "stdout": bld_proc.stdout, "stderr": bld_proc.stderr}
    if bld_proc.returncode != 0:
        return bld_proc.returncode, {
            "ok": False,
            "mode": "COMMUNITY_DATA_VALIDATED",
            "step": "build_community",
            "baseSha": actual_base,
            "headSha": actual_head,
            "changedPaths": changed_paths,
            "communityChangedPaths": community_changed,
            "build": bld_payload,
        }

    return 0, {
        "ok": True,
        "mode": "COMMUNITY_DATA_VALIDATED",
        "baseSha": actual_base,
        "headSha": actual_head,
        "changedPaths": changed_paths,
        "communityChangedPaths": community_changed,
        "entryCount": bld_payload.get("entryCount"),
        "takedownCount": bld_payload.get("takedownCount"),
        "indexSha256": bld_payload.get("indexSha256"),
        "catalogSha256": bld_payload.get("catalogSha256"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Unified required PR status check gate for BookSource Studio.")
    parser.add_argument("--base-repo", type=Path, required=True)
    parser.add_argument("--base-sha", required=True)
    parser.add_argument("--pr-repo", type=Path, required=True)
    parser.add_argument("--head-sha", required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    code, payload = run_pr_validate_gate(
        base_repo=args.base_repo,
        base_sha=args.base_sha,
        pr_repo=args.pr_repo,
        head_sha=args.head_sha,
        work_dir=args.work_dir,
    )
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        mode = payload.get("mode", "ERROR")
        if code == 0:
            print(f"OK [{mode}]: {payload.get('message', 'Community data validated and built cleanly.')}")
        else:
            print(f"FAILED [{mode}]: {json.dumps(payload, ensure_ascii=False)}", file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
