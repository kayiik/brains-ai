"""Deterministic file-balanced pytest sharding for fast parallel CI (M1 / #15)."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXCLUDED_DIRS = frozenset({"e2e", "uat", "__pycache__"})


def discover_test_files(tests_dir: Path = ROOT / "tests") -> list[Path]:
    files: list[Path] = []
    for path in sorted(tests_dir.rglob("test_*.py")):
        rel_parts = set(path.relative_to(tests_dir).parts[:-1])
        if rel_parts & EXCLUDED_DIRS:
            continue
        files.append(path)
    return files


def partition_files(files: list[Path], *, shard_index: int, shard_total: int) -> list[Path]:
    """Greedy LPT bin packing by file size so parallel CI shards finish together."""
    if shard_total < 1:
        raise ValueError("shard_total must be >= 1")
    if shard_index < 1 or shard_index > shard_total:
        raise ValueError(f"shard_index must be in 1..{shard_total}")

    weighted = sorted(
        files,
        key=lambda p: (-p.stat().st_size, p.as_posix()),
    )
    buckets: list[tuple[int, list[Path]]] = [(0, []) for _ in range(shard_total)]
    for path in weighted:
        size = path.stat().st_size
        idx = min(range(shard_total), key=lambda i: (buckets[i][0], i))
        cur_weight, cur_list = buckets[idx]
        cur_list.append(path)
        buckets[idx] = (cur_weight + size, cur_list)

    return sorted(buckets[shard_index - 1][1], key=lambda p: p.as_posix())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one deterministic pytest shard.")
    parser.add_argument("--shard-index", type=int, required=True)
    parser.add_argument("--shard-total", type=int, required=True)
    parser.add_argument(
        "--print-files",
        action="store_true",
        help="Print selected test file paths one per line instead of running pytest.",
    )
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)

    extra = list(args.pytest_args)
    if extra and extra[0] == "--":
        extra = extra[1:]

    files = discover_test_files()
    selected = partition_files(files, shard_index=args.shard_index, shard_total=args.shard_total)
    if not selected:
        print(
            f"error: shard {args.shard_index}/{args.shard_total} selected 0 test files",
            file=sys.stderr,
        )
        return 2

    rel_paths = [p.relative_to(ROOT).as_posix() for p in selected]
    if args.print_files:
        for rel in rel_paths:
            print(rel)
        return 0

    print(
        f"pytest-shard {args.shard_index}/{args.shard_total}: "
        f"{len(rel_paths)}/{len(files)} test files"
    )
    cmd = [sys.executable, "-m", "pytest", *extra, *rel_paths]
    return subprocess.run(cmd, cwd=str(ROOT), check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
