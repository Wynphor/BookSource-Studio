"""Trusted extractor that copies only safe regular submission data files from an untrusted PR checkout."""

from __future__ import annotations

import argparse
import os
import shutil
import stat
import sys
from pathlib import Path

MAX_SINGLE_FILE_BYTES = 128 * 1024
MAX_STATE_FILE_BYTES = 1024 * 1024


def _assert_regular_or_dir_within_root(path: Path, root: Path) -> stat.os.stat_result:
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"SYMLINK_FORBIDDEN: '{path}' is a symbolic link.")
    if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
        raise ValueError(f"SPECIAL_FILE_FORBIDDEN: '{path}' is not a regular file or directory.")
    resolved = path.resolve()
    resolved_root = root.resolve()
    if resolved != resolved_root and resolved_root not in resolved.parents:
        raise ValueError(f"PATH_OUT_OF_BOUNDS: '{path}' resolves outside '{resolved_root}'.")
    return st


def extract_pr_community_data(pr_community_dir: Path, output_dir: Path) -> list[str]:
    """Copy strictly regular files under `submissions/**` and optional `takedowns.json` into an isolated directory."""
    src_root = pr_community_dir.resolve()
    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    copied: list[str] = []
    submissions_src = pr_community_dir / "submissions"
    if not submissions_src.exists():
        raise ValueError(f"MISSING_SUBMISSIONS_DIR: '{submissions_src}' does not exist.")
    sub_st = _assert_regular_or_dir_within_root(submissions_src, src_root)
    if not stat.S_ISDIR(sub_st.st_mode):
        raise ValueError(f"INVALID_SUBMISSION_PATH: '{submissions_src}' must be a directory.")

    submissions_dst = output_dir / "submissions"
    submissions_dst.mkdir(parents=True, exist_ok=True)

    for root_str, dirnames, filenames in os.walk(submissions_src, topdown=True, followlinks=False):
        current_dir = Path(root_str)
        _assert_regular_or_dir_within_root(current_dir, src_root)
        rel_dir = current_dir.relative_to(submissions_src)
        (submissions_dst / rel_dir).mkdir(parents=True, exist_ok=True)

        for dname in sorted(dirnames):
            child_dir = current_dir / dname
            st = _assert_regular_or_dir_within_root(child_dir, src_root)
            if not stat.S_ISDIR(st.st_mode):
                raise ValueError(f"INVALID_SUBMISSION_PATH: '{child_dir}' is not a directory.")

        for fname in sorted(filenames):
            src_file = current_dir / fname
            st = _assert_regular_or_dir_within_root(src_file, src_root)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"SPECIAL_FILE_FORBIDDEN: '{src_file}' is not a regular file.")
            if st.st_size > MAX_SINGLE_FILE_BYTES:
                raise ValueError(
                    f"FILE_TOO_LARGE: '{src_file}' ({st.st_size} bytes) exceeds limit {MAX_SINGLE_FILE_BYTES} bytes."
                )
            dst_file = submissions_dst / rel_dir / fname
            shutil.copyfile(src_file, dst_file)
            copied.append((Path("submissions") / rel_dir / fname).as_posix())

    takedowns_src = pr_community_dir / "takedowns.json"
    if takedowns_src.exists() or takedowns_src.is_symlink():
        st = _assert_regular_or_dir_within_root(takedowns_src, src_root)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("SPECIAL_FILE_FORBIDDEN: 'takedowns.json' must be a regular file.")
        if st.st_size > MAX_SINGLE_FILE_BYTES:
            raise ValueError(f"FILE_TOO_LARGE: 'takedowns.json' exceeds {MAX_SINGLE_FILE_BYTES} bytes.")
        shutil.copyfile(takedowns_src, output_dir / "takedowns.json")
        copied.append("takedowns.json")

    state_src = pr_community_dir / "state.json"
    if state_src.exists() or state_src.is_symlink():
        st = _assert_regular_or_dir_within_root(state_src, src_root)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("SPECIAL_FILE_FORBIDDEN: 'state.json' must be a regular file.")
        if st.st_size > MAX_STATE_FILE_BYTES:
            raise ValueError(f"FILE_TOO_LARGE: 'state.json' exceeds {MAX_STATE_FILE_BYTES} bytes.")
        shutil.copyfile(state_src, output_dir / "state.json")
        copied.append("state.json")

    return copied


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Safely extract untrusted PR regular data files from community/submissions and community/takedowns.json."
    )
    parser.add_argument("--pr-community-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)

    try:
        copied = extract_pr_community_data(args.pr_community_dir, args.output_dir)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"Safely extracted {len(copied)} regular community data file(s) to '{args.output_dir}'.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
