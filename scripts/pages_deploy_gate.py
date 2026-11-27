"""GitHub Pages anti-rollback & commit-binding release gate helpers."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

SHA1_HEX_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _canonical_json_bytes(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fail(code: str, message: str, *, json_mode: bool = False, extra: dict[str, Any] | None = None) -> int:
    payload: dict[str, Any] = {"ok": False, "code": code, "message": message}
    if extra:
        payload.update(extra)
    if json_mode:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"BLOCKED [{code}]: {message}", file=sys.stderr)
    return 1


def _resolve_remote_branch_sha(
    *,
    remote_url: str,
    protected_branch: str,
    github_token_env: str | None = None,
) -> tuple[str | None, str | None]:
    ref_name = f"refs/heads/{protected_branch}"
    cmd = ["git"]
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    if github_token_env:
        token = os.environ.get(github_token_env, "").strip()
        if token and remote_url.startswith("https://github.com/"):
            basic = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
            cmd.extend(["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}"])
    cmd.extend(["ls-remote", "--heads", remote_url, ref_name])
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip() or f"git ls-remote exited with {proc.returncode}"
        return None, err
    for line in proc.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] == ref_name:
            return parts[0].strip().lower(), None
    return None, f"Branch ref '{ref_name}' not found on remote '{remote_url}'."


def _compute_artifact_tree_sha256(dist_dir: Path, *, exclude_rel_paths: set[str] | None = None) -> tuple[str, int]:
    root = dist_dir.resolve()
    excludes = exclude_rel_paths or set()
    manifest: list[dict[str, Any]] = []
    for path in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel in excludes:
            continue
        raw = path.read_bytes()
        manifest.append(
            {
                "path": rel,
                "byteSize": len(raw),
                "sha256": _sha256_bytes(raw),
            }
        )
    return _sha256_bytes(_canonical_json_bytes({"files": manifest})), len(manifest)


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _norm_sha1(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return normalized if SHA1_HEX_RE.fullmatch(normalized) else None


def _norm_sha256(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return normalized if SHA256_HEX_RE.fullmatch(normalized) else None


def _verify_checked_out_head(repo_dir: Path, expected_sha: str) -> bool:
    head_proc = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return head_proc.returncode == 0 and head_proc.stdout.strip().lower() == expected_sha


def _load_trusted_state_sha256(state_file: Path, *, json_mode: bool) -> str | None:
    if not state_file.is_file():
        _fail("MISSING_STATE_FILE", f"State file '{state_file}' does not exist.", json_mode=json_mode)
        return None
    try:
        state_obj = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        _fail("INVALID_STATE_FILE", f"Malformed state file '{state_file}': {exc}", json_mode=json_mode)
        return None
    if not isinstance(state_obj, dict):
        _fail("INVALID_STATE_FILE", f"State file '{state_file}' must contain a JSON object.", json_mode=json_mode)
        return None
    state_sha = _norm_sha256(state_obj.get("stateSha256"))
    if state_sha is None:
        _fail("INVALID_STATE_FILE", f"State file '{state_file}' has missing or invalid stateSha256.", json_mode=json_mode)
        return None
    return state_sha


def _load_index_digests(index_file: Path, *, json_mode: bool) -> tuple[str, str] | None:
    if not index_file.is_file():
        _fail("MISSING_INDEX_FILE", f"Built index '{index_file}' does not exist.", json_mode=json_mode)
        return None
    index_bytes = index_file.read_bytes()
    actual_index_sha = _sha256_bytes(index_bytes)
    try:
        index_obj = json.loads(index_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        _fail("INVALID_INDEX_FILE", f"Malformed index JSON '{index_file}': {exc}", json_mode=json_mode)
        return None
    if not isinstance(index_obj, dict):
        _fail("INVALID_INDEX_FILE", f"Built index '{index_file}' must contain a JSON object.", json_mode=json_mode)
        return None
    actual_catalog_sha = _norm_sha256(index_obj.get("catalogSha256"))
    if actual_catalog_sha is None:
        _fail(
            "INVALID_INDEX_FILE",
            f"Built index '{index_file}' has missing or invalid catalogSha256.",
            json_mode=json_mode,
        )
        return None
    return actual_index_sha, actual_catalog_sha


def cmd_check_ref(args: argparse.Namespace) -> int:
    expected_ref = f"refs/heads/{args.protected_branch}"
    if args.ref.strip() != expected_ref:
        return _fail(
            "NON_MAIN_REF_FORBIDDEN",
            (
                f"Pages deployment only accepts protected branch ref '{expected_ref}' "
                f"(got '{args.ref}' under event '{args.event_name}')."
            ),
            json_mode=args.json,
            extra={"eventName": args.event_name, "ref": args.ref, "expectedRef": expected_ref},
        )

    build_sha = _norm_sha1(args.build_sha)
    if build_sha is None:
        return _fail(
            "INVALID_COMMIT_SHA",
            f"Expected a 40-character hexadecimal build commit SHA, got '{args.build_sha}'.",
            json_mode=args.json,
        )

    if args.repo_dir is not None and not _verify_checked_out_head(args.repo_dir, build_sha):
        return _fail(
            "BUILD_SHA_MISMATCH",
            f"Checked out HEAD does not match expected build commit '{build_sha}'.",
            json_mode=args.json,
        )

    remote_url = args.remote_url or str(args.repo_dir)
    live_sha, err = _resolve_remote_branch_sha(
        remote_url=remote_url,
        protected_branch=args.protected_branch,
        github_token_env=args.github_token_env,
    )
    if live_sha is None:
        return _fail(
            "REMOTE_MAIN_UNRESOLVED",
            f"Unable to verify current remote '{expected_ref}': {err}",
            json_mode=args.json,
        )

    if build_sha != live_sha:
        return _fail(
            "STALE_COMMIT_BLOCKED",
            (
                f"Build commit '{build_sha}' is stale; remote '{expected_ref}' is currently at '{live_sha}'. "
                "Aborting superseded or stale rerun before publishing."
            ),
            json_mode=args.json,
            extra={"buildSha": build_sha, "remoteMainSha": live_sha},
        )

    out = {
        "ok": True,
        "status": "CURRENT_MAIN_VERIFIED",
        "eventName": args.event_name,
        "ref": args.ref,
        "buildSha": build_sha,
        "remoteMainSha": live_sha,
    }
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"OK [CURRENT_MAIN_VERIFIED]: {expected_ref} matches commit {build_sha[:12]}.")
    return 0


def cmd_bind_artifact(args: argparse.Namespace) -> int:
    dist_dir = args.dist_dir.resolve()
    binding_file = (args.binding_file or (dist_dir / "pages-build-binding.json")).resolve()
    state_file = args.state_file.resolve()
    index_file = dist_dir / "community" / "index.json"

    build_sha = _norm_sha1(args.build_sha)
    if build_sha is None:
        return _fail(
            "INVALID_COMMIT_SHA",
            f"Expected a 40-character hexadecimal build commit SHA, got '{args.build_sha}'.",
            json_mode=args.json,
        )

    state_sha = _load_trusted_state_sha256(state_file, json_mode=args.json)
    if state_sha is None:
        return 1

    index_digests = _load_index_digests(index_file, json_mode=args.json)
    if index_digests is None:
        return 1
    actual_index_sha, catalog_sha = index_digests

    exclude_rel: set[str] = set()
    try:
        exclude_rel.add(binding_file.relative_to(dist_dir).as_posix())
    except ValueError:
        pass
    tree_sha, file_count = _compute_artifact_tree_sha256(dist_dir, exclude_rel_paths=exclude_rel)

    binding_obj = {
        "bindingVersion": 1,
        "protectedBranch": args.protected_branch.strip(),
        "commitSha": build_sha,
        "stateSha256": state_sha,
        "indexSha256": actual_index_sha,
        "catalogSha256": catalog_sha,
        "artifactTreeSha256": tree_sha,
        "fileCount": file_count,
    }
    binding_file.parent.mkdir(parents=True, exist_ok=True)
    binding_file.write_bytes(_canonical_json_bytes(binding_obj))

    if args.json:
        print(json.dumps({"ok": True, **binding_obj, "bindingFile": str(binding_file)}, ensure_ascii=False, indent=2))
    else:
        print(
            f"Bound Pages artifact tree ({file_count} files, treeSha256={tree_sha[:12]}...) "
            f"to commit {binding_obj['commitSha'][:12]}."
        )
    return 0


def cmd_verify_before_deploy(args: argparse.Namespace) -> int:
    dist_dir = args.dist_dir.resolve()
    binding_file = args.binding_file.resolve()
    expected_branch = args.protected_branch.strip()
    if not expected_branch:
        return _fail("INVALID_PROTECTED_BRANCH", "Protected branch name must not be empty.", json_mode=args.json)

    expected_commit_sha = _norm_sha1(args.expected_commit_sha)
    if expected_commit_sha is None:
        return _fail(
            "INVALID_COMMIT_SHA",
            f"Expected a 40-character hexadecimal expected commit SHA, got '{args.expected_commit_sha}'.",
            json_mode=args.json,
        )

    if args.repo_dir is not None and not _verify_checked_out_head(args.repo_dir, expected_commit_sha):
        return _fail(
            "BUILD_SHA_MISMATCH",
            f"Checked out HEAD does not match expected commit '{expected_commit_sha}'.",
            json_mode=args.json,
        )

    if not binding_file.is_file():
        return _fail(
            "MISSING_ARTIFACT_BINDING",
            f"Artifact binding file '{binding_file}' does not exist.",
            json_mode=args.json,
        )

    try:
        binding = json.loads(binding_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _fail("INVALID_ARTIFACT_BINDING", f"Malformed binding JSON: {exc}", json_mode=args.json)
    if not isinstance(binding, dict):
        return _fail("INVALID_ARTIFACT_BINDING", "Artifact binding must be a JSON object.", json_mode=args.json)

    raw_version = binding.get("bindingVersion")
    if not _is_strict_int(raw_version):
        return _fail(
            "INVALID_ARTIFACT_BINDING",
            "Binding field 'bindingVersion' is missing or malformed.",
            json_mode=args.json,
        )
    if raw_version != 1:
        return _fail(
            "BINDING_VERSION_MISMATCH",
            f"Unsupported bindingVersion '{raw_version}'; expected 1.",
            json_mode=args.json,
        )

    raw_branch = binding.get("protectedBranch")
    if not isinstance(raw_branch, str) or not raw_branch.strip():
        return _fail(
            "INVALID_ARTIFACT_BINDING",
            "Binding field 'protectedBranch' is missing or malformed.",
            json_mode=args.json,
        )
    bound_branch = raw_branch.strip()
    if bound_branch != expected_branch:
        return _fail(
            "BINDING_BRANCH_MISMATCH",
            f"Binding protectedBranch '{bound_branch}' does not match trusted branch '{expected_branch}'.",
            json_mode=args.json,
        )

    bound_commit_sha = _norm_sha1(binding.get("commitSha"))
    if bound_commit_sha is None:
        return _fail(
            "INVALID_ARTIFACT_BINDING",
            "Binding field 'commitSha' is missing or not a valid 40-char SHA-1.",
            json_mode=args.json,
        )
    if bound_commit_sha != expected_commit_sha:
        return _fail(
            "BINDING_COMMIT_MISMATCH",
            f"Binding commitSha '{bound_commit_sha}' does not match expected commit '{expected_commit_sha}'.",
            json_mode=args.json,
        )

    bound_state_sha = _norm_sha256(binding.get("stateSha256"))
    bound_index_sha = _norm_sha256(binding.get("indexSha256"))
    bound_catalog_sha = _norm_sha256(binding.get("catalogSha256"))
    bound_tree_sha = _norm_sha256(binding.get("artifactTreeSha256"))
    bound_file_count = binding.get("fileCount")
    if (
        bound_state_sha is None
        or bound_index_sha is None
        or bound_catalog_sha is None
        or bound_tree_sha is None
        or not _is_strict_int(bound_file_count)
        or bound_file_count < 0
    ):
        return _fail(
            "INVALID_ARTIFACT_BINDING",
            "Binding digest or fileCount fields are missing or malformed.",
            json_mode=args.json,
        )

    trusted_state_sha = _load_trusted_state_sha256(args.state_file.resolve(), json_mode=args.json)
    if trusted_state_sha is None:
        return 1
    if bound_state_sha != trusted_state_sha:
        return _fail(
            "BINDING_STATE_MISMATCH",
            (
                f"Binding stateSha256 '{bound_state_sha}' does not match trusted state "
                f"'{trusted_state_sha}'."
            ),
            json_mode=args.json,
        )

    index_file = dist_dir / "community" / "index.json"
    index_digests = _load_index_digests(index_file, json_mode=args.json)
    if index_digests is None:
        return 1
    actual_index_sha, actual_catalog_sha = index_digests

    if bound_catalog_sha != actual_catalog_sha:
        return _fail(
            "BINDING_CATALOG_MISMATCH",
            (
                f"Binding catalogSha256 '{bound_catalog_sha}' does not match built index "
                f"catalogSha256 '{actual_catalog_sha}'."
            ),
            json_mode=args.json,
        )

    exclude_rel: set[str] = set()
    try:
        exclude_rel.add(binding_file.relative_to(dist_dir).as_posix())
    except ValueError:
        pass
    actual_tree_sha, actual_count = _compute_artifact_tree_sha256(dist_dir, exclude_rel_paths=exclude_rel)

    if (
        actual_index_sha != bound_index_sha
        or actual_tree_sha != bound_tree_sha
        or actual_count != bound_file_count
    ):
        return _fail(
            "ARTIFACT_BINDING_MISMATCH",
            "Built Pages artifact directory does not match its commit binding digest.",
            json_mode=args.json,
        )

    live_sha, err = _resolve_remote_branch_sha(
        remote_url=args.remote_url,
        protected_branch=expected_branch,
        github_token_env=args.github_token_env,
    )
    if live_sha is None:
        return _fail(
            "REMOTE_MAIN_UNRESOLVED",
            f"Unable to query current remote 'refs/heads/{expected_branch}' before deploy: {err}",
            json_mode=args.json,
        )

    if expected_commit_sha != live_sha:
        return _fail(
            "STALE_COMMIT_BLOCKED",
            (
                f"Refusing to upload/deploy bound artifact for commit '{expected_commit_sha}': "
                f"remote 'refs/heads/{expected_branch}' has advanced to '{live_sha}'."
            ),
            json_mode=args.json,
            extra={"boundCommitSha": expected_commit_sha, "remoteMainSha": live_sha},
        )

    out = {
        "ok": True,
        "status": "DEPLOY_ALLOWED",
        "protectedBranch": expected_branch,
        "commitSha": expected_commit_sha,
        "remoteMainSha": live_sha,
        "stateSha256": trusted_state_sha,
        "catalogSha256": actual_catalog_sha,
        "indexSha256": actual_index_sha,
        "artifactTreeSha256": actual_tree_sha,
    }
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(
            f"OK [DEPLOY_ALLOWED]: bound artifact matches remote 'refs/heads/{expected_branch}' "
            f"commit {expected_commit_sha[:12]}."
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Enforce non-rollback Pages commit binding and freshness gates.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check-ref", help="Verify protected main ref and commit freshness before build.")
    p_check.add_argument("--event-name", required=True)
    p_check.add_argument("--ref", required=True)
    p_check.add_argument("--build-sha", required=True)
    p_check.add_argument("--remote-url", required=True)
    p_check.add_argument("--repo-dir", type=Path, default=None)
    p_check.add_argument("--protected-branch", default="main")
    p_check.add_argument("--github-token-env", default=None)
    p_check.add_argument("--json", action="store_true")
    p_check.set_defaults(func=cmd_check_ref)

    p_bind = sub.add_parser("bind-artifact", help="Bind commit SHA, stateSha256, and artifact tree digest.")
    p_bind.add_argument("--build-sha", required=True)
    p_bind.add_argument("--state-file", type=Path, required=True)
    p_bind.add_argument("--dist-dir", type=Path, required=True)
    p_bind.add_argument("--binding-file", type=Path, default=None)
    p_bind.add_argument("--protected-branch", default="main")
    p_bind.add_argument("--json", action="store_true")
    p_bind.set_defaults(func=cmd_bind_artifact)

    p_verify = sub.add_parser("verify-before-deploy", help="Re-check binding integrity & remote main before upload/deploy.")
    p_verify.add_argument("--binding-file", type=Path, required=True)
    p_verify.add_argument("--dist-dir", type=Path, required=True)
    p_verify.add_argument("--remote-url", required=True)
    p_verify.add_argument("--expected-commit-sha", required=True)
    p_verify.add_argument("--state-file", type=Path, required=True)
    p_verify.add_argument("--repo-dir", type=Path, default=None)
    p_verify.add_argument("--protected-branch", default="main")
    p_verify.add_argument("--github-token-env", default=None)
    p_verify.add_argument("--json", action="store_true")
    p_verify.set_defaults(func=cmd_verify_before_deploy)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
