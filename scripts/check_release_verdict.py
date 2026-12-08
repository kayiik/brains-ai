"""Gate a release tag on an independent non-author verdict file (M5 / #19)."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ALLOWED_VERDICTS = frozenset({"ships", "ships-with-caveats"})


def _parse_frontmatter(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r"^\s*(?:-\s*)?([a-z_]+):\s*(.+?)\s*$", line)
        if m:
            fields[m.group(1).strip()] = m.group(2).strip().strip('"').strip("'")
    return fields


def validate_verdict(tag: str, *, root: Path = ROOT) -> list[str]:
    clean_tag = tag.strip()
    if not clean_tag.startswith("v"):
        clean_tag = f"v{clean_tag}"
    verdict_path = root / "docs" / "releases" / f"{clean_tag}-verdict.md"
    if not verdict_path.is_file():
        return [f"missing release verdict file: {verdict_path.relative_to(root).as_posix()}"]

    fields = _parse_frontmatter(verdict_path.read_text(encoding="utf-8"))
    errors: list[str] = []

    if fields.get("release_tag") != clean_tag:
        errors.append(f"release_tag must equal {clean_tag!r}, got {fields.get('release_tag')!r}")

    verdict = fields.get("verdict", "").lower()
    if verdict not in ALLOWED_VERDICTS:
        errors.append(
            f"verdict must be one of {sorted(ALLOWED_VERDICTS)}, got {verdict!r}"
        )

    author = (fields.get("release_author") or "").strip().lower()
    reviewer = (fields.get("independent_reviewer") or "").strip().lower()
    if not reviewer:
        errors.append("independent_reviewer must be non-empty")
    elif author and reviewer == author:
        errors.append(
            f"independent_reviewer ({reviewer!r}) must not equal release_author ({author!r})"
        )

    return errors


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if len(args) != 1:
        print("usage: check_release_verdict.py <tag>", file=sys.stderr)
        return 2
    errors = validate_verdict(args[0])
    if errors:
        for err in errors:
            print(f"error: {err}", file=sys.stderr)
        return 1
    print(f"ok: release verdict verified for {args[0]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
