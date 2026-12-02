from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
DEPENDABOT_PATH = ROOT / ".github" / "dependabot.yml"
PINNED_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _iter_uses(workflow: dict) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for job_name, job in (workflow.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        job_uses = job.get("uses")
        if isinstance(job_uses, str):
            found.append((f"jobs.{job_name}.uses", job_uses))
        for idx, step in enumerate(job.get("steps") or []):
            if isinstance(step, dict) and isinstance(step.get("uses"), str):
                found.append((f"jobs.{job_name}.steps[{idx}].uses", step["uses"]))
    return found


def test_all_external_github_actions_are_pinned_to_commit_sha() -> None:
    workflows = sorted(WORKFLOWS_DIR.glob("*.yml"))
    assert workflows, "expected at least one workflow file"
    unpinned: list[str] = []
    checked = 0
    for wf in workflows:
        data = yaml.safe_load(wf.read_text(encoding="utf-8"))
        for location, uses in _iter_uses(data):
            if uses.startswith("./"):
                continue
            checked += 1
            _, sep, ref = uses.partition("@")
            if sep != "@" or not PINNED_SHA_RE.fullmatch(ref):
                unpinned.append(f"{wf.name}:{location} -> {uses}")
    assert checked > 0
    assert not unpinned, "Unpinned GitHub Actions found:\n" + "\n".join(unpinned)


def test_dependabot_keeps_github_actions_pins_updated() -> None:
    assert DEPENDABOT_PATH.is_file(), ".github/dependabot.yml is required for SHA-pinned actions"
    config = yaml.safe_load(DEPENDABOT_PATH.read_text(encoding="utf-8"))
    assert config.get("version") == 2
    updates = config.get("updates") or []
    ga_entries = [
        entry
        for entry in updates
        if isinstance(entry, dict)
        and entry.get("package-ecosystem") == "github-actions"
        and entry.get("directory") == "/"
    ]
    assert ga_entries, "expected a github-actions Dependabot entry for directory '/'"
