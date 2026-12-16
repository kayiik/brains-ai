"""Shard balance contracts for the runtime-weighted pytest packer (#21).

The blocking ``quality gate`` is only as fast as its slowest shard, so the packer
must balance *measured runtime*, must stay deterministic for a given commit, and
must keep partitioning 100% of test files disjointly.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.refresh_pytest_durations import build_table, parse_durations
from scripts.run_pytest_shard import (
    DURATION_TABLE_PATH,
    ROOT,
    discover_test_files,
    file_weights,
    load_duration_table,
    partition_files,
    shard_totals,
)

SHARD_TOTAL = 4
MAX_IMBALANCE = 1.20


def test_duration_table_is_well_formed() -> None:
    table = load_duration_table()
    assert table["schema_version"] == 1
    files = table["files"]
    assert isinstance(files, dict) and files, "duration table must not be empty"

    for rel, seconds in files.items():
        assert not Path(rel).is_absolute(), f"{rel} must be repo-relative"
        assert rel.startswith("tests/"), f"{rel} is not a test module"
        assert isinstance(seconds, (int, float)) and seconds > 0, f"{rel} has no usable duration"
        assert (ROOT / rel).is_file(), f"{rel} was deleted; refresh the duration table"


def test_every_discovered_file_is_measured_or_estimated() -> None:
    files = discover_test_files()
    weights = file_weights(files)
    assert set(weights) == set(files)
    assert all(seconds > 0 for seconds in weights.values())

    measured = load_duration_table()["files"]
    assert isinstance(measured, dict)
    unmeasured = [
        p.relative_to(ROOT).as_posix()
        for p in files
        if p.relative_to(ROOT).as_posix() not in measured
    ]
    # The table is refreshed weekly, so brand-new test modules are unmeasured until
    # then and get a size-anchored estimate. Keep that blind spot small.
    allowed = max(3, len(files) // 20)
    assert len(unmeasured) <= allowed, (
        f"refresh the duration table; {len(unmeasured)} unmeasured files: {unmeasured[:10]}"
    )


def test_shards_are_balanced_by_measured_runtime() -> None:
    files = discover_test_files()
    weights = file_weights(files)
    totals = shard_totals(files, shard_total=SHARD_TOTAL, weights=weights)
    assert len(totals) == SHARD_TOTAL
    assert min(totals) > 0

    total = sum(weights.values())
    ideal = total / SHARD_TOTAL
    heaviest = max(weights.values())
    imbalance = max(totals) / min(totals)

    if heaviest <= ideal:
        # Nothing outweighs a fair share, so the packer must level the shards.
        assert imbalance <= MAX_IMBALANCE, f"shards are {imbalance:.2f}x apart: {totals}"
    else:
        # A single module larger than one shard's fair share sets the wall clock no
        # matter how the rest is packed. That is a file-granularity floor (#21 option
        # 2: split the module), not a packing defect -- assert the packer is still
        # within the floor rather than wasting the other shards.
        assert max(totals) <= heaviest * 1.10, (
            f"packer wasted the floor: slowest shard {max(totals):.1f}s vs heaviest "
            f"file {heaviest:.1f}s"
        )
        assert imbalance <= heaviest * 1.10 / min(totals)


@pytest.mark.parametrize("shard_total", [SHARD_TOTAL, 6])
def test_partition_is_full_disjoint_and_deterministic(shard_total: int) -> None:
    files = discover_test_files()
    first = [
        partition_files(files, shard_index=i, shard_total=shard_total)
        for i in range(1, shard_total + 1)
    ]
    second = [
        partition_files(files, shard_index=i, shard_total=shard_total)
        for i in range(1, shard_total + 1)
    ]

    assert first == second, "the same commit must produce the same file-to-shard mapping"
    assert all(shard for shard in first)
    assert sorted(p for shard in first for p in shard) == sorted(files)


def test_unmeasured_file_falls_back_to_size_estimate(tmp_path: Path) -> None:
    table = {"schema_version": 1, "files": {"tests/a.py": 10.0, "tests/b.py": 2.0}}
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "a.py").write_text("x" * 1000, encoding="utf-8")
    (tmp_path / "tests" / "b.py").write_text("x" * 100, encoding="utf-8")
    small = tmp_path / "tests" / "new.py"
    small.write_text("x" * 500, encoding="utf-8")

    weights = file_weights([tmp_path / "tests" / "a.py", small], table=table, root=tmp_path)
    assert weights[tmp_path / "tests" / "a.py"] == 10.0
    # 500 bytes at the table's 12s/1100-byte throughput, floored at the median (6.0s).
    assert weights[small] == pytest.approx(max(500 * (12.0 / 1100), 6.0))

    # Same inputs, same weights: no clock or filesystem ordering leaks in.
    assert weights == file_weights([tmp_path / "tests" / "a.py", small], table=table, root=tmp_path)


def test_refresh_script_sums_phases_per_file(tmp_path: Path) -> None:
    log = (
        "0.50s setup    tests/test_alpha.py::test_one\n"
        "1.25s call     tests/test_alpha.py::test_one\n"
        "0.25s teardown tests/test_alpha.py::test_one\n"
        "2.00s call     tests/test_beta.py::TestGroup::test_two\n"
        "0.10s call     some_other_module.py::test_ignored\n"
    )
    per_file = parse_durations(log)
    assert per_file == {"tests/test_alpha.py": 2.0, "tests/test_beta.py": 2.0}

    table = build_table(per_file, python="3.12", source="pytest --durations=0")
    assert table["files"] == {"tests/test_alpha.py": 2.0, "tests/test_beta.py": 2.0}
    assert table["total_seconds"] == 4.0

    # The checked-in table must round-trip through the same schema the script writes.
    on_disk = json.loads(DURATION_TABLE_PATH.read_text(encoding="utf-8"))
    assert on_disk.keys() == table.keys()
