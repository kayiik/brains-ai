"""Regenerate ``scripts/pytest_durations.json`` from a pytest ``--durations=0`` log.

The shard packer (``scripts/run_pytest_shard.py``) balances CI shards by measured
runtime. That table is data, not a hand-maintained constant: run the full
collected file set with ``--durations=0`` and feed the log here.

    uv run python -m pytest -q --durations=0 --durations-min=0 $(...) \
        > durations.log
    uv run python scripts/refresh_pytest_durations.py durations.log --write

A scheduled workflow (``.github/workflows/refresh-pytest-durations.yml``) runs the
same two commands on a CI runner and proposes the refreshed table as a draft PR.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TABLE = ROOT / "scripts" / "pytest_durations.json"
TABLE_SCHEMA_VERSION = 1
# pytest reports very fast tests as "0.00s"; keep the file in the table anyway so
# coverage stays complete and the packer never has to guess about it.
MIN_FILE_SECONDS = 0.01

# "0.42s call     tests/test_x.py::test_y" / "12.30s setup    tests/test_x.py::Class::test_z"
DURATION_LINE = re.compile(
    r"^(?P<seconds>\d+\.\d+)s\s+(?P<phase>call|setup|teardown)\s+(?P<nodeid>\S+)"
)


def parse_durations(text: str) -> dict[str, float]:
    """Sum measured seconds per test file, including setup and teardown phases."""
    per_file: dict[str, float] = {}
    for line in text.splitlines():
        match = DURATION_LINE.match(line.strip())
        if match is None:
            continue
        nodeid = match.group("nodeid")
        if "::" not in nodeid:
            continue
        path = nodeid.split("::", 1)[0]
        if not path.startswith("tests/"):
            continue
        per_file[path] = per_file.get(path, 0.0) + float(match.group("seconds"))
    return per_file


def build_table(per_file: dict[str, float], *, python: str, source: str) -> dict[str, object]:
    files = {
        path: max(round(seconds, 3), MIN_FILE_SECONDS) for path, seconds in sorted(per_file.items())
    }
    return {
        "schema_version": TABLE_SCHEMA_VERSION,
        "generated_on": date.today().isoformat(),
        "python": python,
        "source": source,
        "total_seconds": round(sum(files.values()), 3),
        "files": files,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("log", type=Path, help="pytest output captured with --durations=0")
    parser.add_argument("--table", type=Path, default=DEFAULT_TABLE, help="table to write")
    parser.add_argument("--python", default=f"{sys.version_info.major}.{sys.version_info.minor}")
    parser.add_argument("--source", default="pytest --durations=0")
    parser.add_argument(
        "--write",
        action="store_true",
        help="Write the table in place; otherwise print it to stdout.",
    )
    args = parser.parse_args(argv)

    per_file = parse_durations(args.log.read_text(encoding="utf-8", errors="replace"))
    if not per_file:
        print(f"error: no duration lines found in {args.log}", file=sys.stderr)
        return 2

    table = build_table(per_file, python=args.python, source=args.source)
    payload = json.dumps(table, indent=2, sort_keys=False) + "\n"
    if args.write:
        args.table.write_text(payload, encoding="utf-8")
        files = table["files"]
        assert isinstance(files, dict)
        print(f"wrote {args.table}: {len(files)} files, {table['total_seconds']}s total")
    else:
        sys.stdout.write(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
