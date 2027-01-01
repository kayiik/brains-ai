"""Deterministic runtime-balanced pytest sharding for fast parallel CI (M1 / #15).

Files are packed by *measured* runtime from ``scripts/pytest_durations.json``
rather than by source size. Source size is a poor proxy: a small module that
boots a server, opens SQLite or replays migrations costs far more than a large
module of pure unit tests (#21). Files missing from the table fall back to a
size-anchored estimate derived from the measured table, so a brand-new test file
still lands somewhere sensible.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXCLUDED_DIRS = frozenset({"e2e", "uat", "__pycache__"})
DURATION_TABLE_PATH = ROOT / "scripts" / "pytest_durations.json"
TABLE_SCHEMA_VERSION = 1


def discover_test_files(tests_dir: Path = ROOT / "tests") -> list[Path]:
    files: list[Path] = []
    for path in sorted(tests_dir.rglob("test_*.py")):
        rel_parts = set(path.relative_to(tests_dir).parts[:-1])
        if rel_parts & EXCLUDED_DIRS:
            continue
        files.append(path)
    return files


def load_duration_table(path: Path = DURATION_TABLE_PATH) -> dict[str, object]:
    """Load the checked-in measured-duration table, or an empty one if absent."""
    if not path.exists():
        return {"schema_version": TABLE_SCHEMA_VERSION, "files": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    files = data.get("files", {})
    if not isinstance(files, dict):
        raise ValueError(f"{path}: 'files' must be an object of path -> seconds")
    return data


def _measured_seconds(table: dict[str, object]) -> dict[str, float]:
    raw = table.get("files", {})
    assert isinstance(raw, dict)
    return {str(k): float(v) for k, v in raw.items() if float(v) > 0}


def file_weights(
    files: list[Path],
    *,
    table: dict[str, object] | None = None,
    root: Path = ROOT,
) -> dict[Path, float]:
    """Return a deterministic runtime weight in seconds for every file.

    Measured entries win. Unknown files are estimated from their byte size at the
    table's measured throughput (seconds per byte), never below the median
    measured file. Both fallbacks depend only on the table and the file bytes, so
    the mapping stays reproducible for a given commit.
    """
    table = load_duration_table() if table is None else table
    measured = _measured_seconds(table)

    total_seconds = sum(measured.values())
    total_bytes = sum((root / rel).stat().st_size for rel in measured if (root / rel).is_file())
    secs_per_byte = (total_seconds / total_bytes) if total_bytes else 0.0
    floor_seconds = statistics.median(measured.values()) if measured else 1.0

    weights: dict[Path, float] = {}
    for path in files:
        rel = path.relative_to(root).as_posix()
        if rel in measured:
            weights[path] = measured[rel]
            continue
        estimate = path.stat().st_size * secs_per_byte
        weights[path] = max(estimate, floor_seconds)
    return weights


def _pack(files: list[Path], weights: dict[Path, float], shard_total: int) -> list[list[Path]]:
    if shard_total < 1:
        raise ValueError("shard_total must be >= 1")

    # Longest-processing-time first; the path tie-break keeps it deterministic.
    ordered = sorted(files, key=lambda p: (-weights[p], p.as_posix()))
    buckets: list[tuple[float, list[Path]]] = [(0.0, []) for _ in range(shard_total)]
    for path in ordered:
        idx = min(range(shard_total), key=lambda i: (buckets[i][0], i))
        weight, members = buckets[idx]
        members.append(path)
        buckets[idx] = (weight + weights[path], members)
    return [members for _, members in buckets]


def partition_files(
    files: list[Path],
    *,
    shard_index: int,
    shard_total: int,
    weights: dict[Path, float] | None = None,
) -> list[Path]:
    """Greedy LPT bin packing by measured runtime so parallel shards finish together."""
    if shard_total < 1:
        raise ValueError("shard_total must be >= 1")
    if shard_index < 1 or shard_index > shard_total:
        raise ValueError(f"shard_index must be in 1..{shard_total}")

    weights = file_weights(files) if weights is None else weights
    buckets = _pack(files, weights, shard_total)
    return sorted(buckets[shard_index - 1], key=lambda p: p.as_posix())


def shard_totals(
    files: list[Path],
    *,
    shard_total: int,
    weights: dict[Path, float] | None = None,
) -> list[float]:
    """Predicted runtime in seconds for each shard, useful for balance checks."""
    weights = file_weights(files) if weights is None else weights
    return [sum(weights[p] for p in bucket) for bucket in _pack(files, weights, shard_total)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one deterministic pytest shard.")
    parser.add_argument("--shard-index", type=int, required=True)
    parser.add_argument("--shard-total", type=int, required=True)
    parser.add_argument(
        "--print-files",
        action="store_true",
        help="Print selected test file paths one per line instead of running pytest.",
    )
    parser.add_argument(
        "--explain",
        action="store_true",
        help="Print the predicted seconds per shard from the duration table, then exit.",
    )
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)

    extra = list(args.pytest_args)
    if extra and extra[0] == "--":
        extra = extra[1:]

    files = discover_test_files()
    weights = file_weights(files)

    if args.explain:
        totals = shard_totals(files, shard_total=args.shard_total, weights=weights)
        for index, seconds in enumerate(totals, start=1):
            print(f"shard {index}/{args.shard_total}: {seconds:.1f}s predicted")
        if totals and min(totals) > 0:
            print(f"imbalance: {max(totals) / min(totals):.2f}x slowest/fastest")
        return 0

    selected = partition_files(
        files, shard_index=args.shard_index, shard_total=args.shard_total, weights=weights
    )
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

    predicted = sum(weights[p] for p in selected)
    print(
        f"pytest-shard {args.shard_index}/{args.shard_total}: "
        f"{len(rel_paths)}/{len(files)} test files, ~{predicted:.0f}s predicted"
    )
    cmd = [sys.executable, "-m", "pytest", *extra, *rel_paths]
    return subprocess.run(cmd, cwd=str(ROOT), check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
