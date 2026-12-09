"""Assert that one or more JUnit XML reports executed at least one test and passed."""

from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def summarize_junit(paths: list[Path]) -> tuple[int, int, int, int]:
    """Return ``(total, skipped, failures, errors)`` across JUnit XML files."""
    total = 0
    skipped = 0
    failures = 0
    errors = 0
    for path in paths:
        if not path.is_file():
            raise FileNotFoundError(f"JUnit XML report not found: {path}")
        root = ET.parse(path).getroot()
        suites = [root] if root.tag == "testsuite" else list(root.findall(".//testsuite"))
        if not suites:
            raise ValueError(f"JUnit XML report has no <testsuite> elements: {path}")
        for suite in suites:
            total += int(suite.attrib.get("tests", "0"))
            skipped += int(suite.attrib.get("skipped", "0"))
            failures += int(suite.attrib.get("failures", "0"))
            errors += int(suite.attrib.get("errors", "0"))
    return total, skipped, failures, errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", nargs="+", type=Path, help="JUnit XML report files.")
    parser.add_argument(
        "--min-executed",
        type=int,
        default=1,
        help="Minimum non-skipped executed tests required (default: 1).",
    )
    args = parser.parse_args(argv)
    if args.min_executed < 1:
        parser.error("--min-executed must be at least 1")

    try:
        total, skipped, failures, errors = summarize_junit(args.reports)
    except (OSError, ValueError, ET.ParseError) as exc:
        print(f"junit-proof: FAIL ({exc})", file=sys.stderr)
        return 1

    executed = total - skipped
    print(
        f"junit-proof: total={total} executed={executed} skipped={skipped} "
        f"failures={failures} errors={errors} min={args.min_executed}"
    )
    if failures > 0 or errors > 0:
        print("junit-proof: FAIL — failing or errored tests recorded", file=sys.stderr)
        return 1
    if executed < args.min_executed:
        print(
            f"junit-proof: FAIL — expected at least {args.min_executed} executed test(s), "
            f"observed {executed}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
