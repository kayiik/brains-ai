"""Gate a release tag on an independent non-author verdict file (M5 / #19).

Manual check only: ``release.yml`` does not invoke this while the repository has a
single maintainer. Run ``python scripts/check_release_verdict.py <tag>`` to validate a
verdict file when a second author exists.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ALLOWED_VERDICTS = frozenset({"ships", "ships-with-caveats"})
PLACEHOLDER_REVIEWERS = frozenset(
    {
        "assistant",
        "bot",
        "copilot",
        "n/a",
        "none",
        "pending",
        "placeholder",
        "release-gate-reviewer",
        "reviewer",
        "self",
        "tbd",
        "todo",
        "unknown",
    }
)
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")


def _parse_frontmatter(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r"^\s*(?:-\s*)?([a-z_]+):\s*(.+?)\s*$", line)
        if m:
            fields[m.group(1).strip()] = m.group(2).strip().strip('"').strip("'")
    return fields


def _commit_identities(root: Path, rev: str) -> set[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "log", "-1", "--format=%an%n%ae%n%cn%n%ce", rev],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except OSError:
        return set()
    if proc.returncode != 0:
        return set()
    return {line.strip().lower() for line in proc.stdout.splitlines() if line.strip()}


def validate_verdict(tag: str, *, root: Path = ROOT, check_git_author: bool = True) -> list[str]:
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
        errors.append(f"verdict must be one of {sorted(ALLOWED_VERDICTS)}, got {verdict!r}")

    author = (fields.get("release_author") or "").strip().lower()
    reviewer = (fields.get("independent_reviewer") or "").strip().lower()
    if not reviewer:
        errors.append("independent_reviewer must be non-empty")
    elif reviewer in PLACEHOLDER_REVIEWERS:
        errors.append(
            f"independent_reviewer ({reviewer!r}) is a placeholder; a real non-author reviewer handle is required"
        )
    elif author and reviewer == author:
        errors.append(
            f"independent_reviewer ({reviewer!r}) must not equal release_author ({author!r})"
        )

    reviewed_commit = (fields.get("reviewed_commit") or "").strip().lower()
    if not SHA40_RE.match(reviewed_commit):
        errors.append(
            f"reviewed_commit must be a 40-character git commit SHA, got {reviewed_commit!r}"
        )

    review_ref = (fields.get("review_reference") or "").strip()
    if not review_ref.startswith("https://"):
        errors.append(f"review_reference must be an https:// review URL, got {review_ref!r}")

    if check_git_author and reviewer and reviewer not in PLACEHOLDER_REVIEWERS:
        identities = _commit_identities(root, "HEAD")
        if SHA40_RE.match(reviewed_commit):
            identities |= _commit_identities(root, reviewed_commit)
        if reviewer in identities:
            errors.append(
                f"independent_reviewer ({reviewer!r}) matches git commit author/committer identity"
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
