"""Resolve or revalidate one exact, successful main-push CI artifact.

Never fall back to an older green run/attempt when the newest candidate run fails.
This reads GitHub metadata only; it cannot dispatch, rerun, or publish anything.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

WORKFLOW_PATH = ".github/workflows/ci.yml"
SCHEMA = "brains-qualified-ci/v1"
SHA_RE = re.compile(r"[0-9a-f]{40}")
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
Api = Callable[[str], dict[str, Any]]


class QualificationError(RuntimeError):
    """The selected candidate is not qualified for promotion."""


def api_json(endpoint: str) -> dict[str, Any]:
    result = subprocess.run(
        ["gh", "api", endpoint], check=True, capture_output=True, text=True, timeout=60
    )
    value = json.loads(result.stdout)
    if not isinstance(value, dict):
        raise QualificationError("GitHub returned an unexpected metadata shape")
    return value


def all_items(api: Api, endpoint: str, key: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        separator = "&" if "?" in endpoint else "?"
        value = api(f"{endpoint}{separator}per_page=100&page={page}")
        batch = value.get(key)
        if not isinstance(batch, list):
            raise QualificationError(f"missing GitHub {key} inventory")
        items.extend(batch)
        if len(items) >= value.get("total_count", len(items)):
            return items
        if not batch:
            raise QualificationError(f"incomplete GitHub {key} inventory")
        page += 1


def validate_run(run: dict[str, Any], repository: str, candidate: str, workflow_id: int) -> None:
    if (
        run.get("head_sha") != candidate
        or run.get("workflow_id") != workflow_id
        or run.get("path") != WORKFLOW_PATH
        or run.get("event") != "push"
        or run.get("head_branch") != "main"
        or run.get("head_repository", {}).get("full_name") != repository
        or run.get("repository", {}).get("full_name") != repository
    ):
        raise QualificationError("CI run is not the exact repository/main-push candidate")


def validate_success(run: dict[str, Any], jobs: list[dict[str, Any]]) -> None:
    if run.get("status") != "completed" or run.get("conclusion") != "success":
        raise QualificationError("selected CI run has not completed successfully")
    gates = [job for job in jobs if job.get("name") == "quality gate"]
    if len(gates) != 1 or any(
        job.get("status") != "completed"
        or job.get("conclusion") != "success"
        or job.get("run_id") != run["id"]
        or job.get("run_attempt") != run["run_attempt"]
        for job in gates
    ):
        raise QualificationError("the selected CI attempt lacks one successful quality gate")


def select_artifact(run: dict[str, Any], artifacts: list[dict[str, Any]]) -> dict[str, Any]:
    name = f"qualified-dist-{run['run_attempt']}"
    matches = [item for item in artifacts if item.get("name") == name]
    if len(matches) != 1:
        raise QualificationError("qualified artifact is missing or ambiguous for this CI attempt")
    artifact = matches[0]
    origin = artifact.get("workflow_run", {})
    if (
        artifact.get("expired") is not False
        or origin.get("id") != run["id"]
        or origin.get("head_sha") != run["head_sha"]
        or origin.get("repository_id") != run.get("repository", {}).get("id")
        or not DIGEST_RE.fullmatch(str(artifact.get("digest", "")))
    ):
        raise QualificationError("qualified artifact origin, digest, or availability is invalid")
    return artifact


def binding_for_run(
    api: Api, repository: str, candidate: str, workflow_id: int, run: dict[str, Any]
) -> dict[str, Any]:
    validate_run(run, repository, candidate, workflow_id)
    run_id, attempt = run["id"], run["run_attempt"]
    jobs = all_items(
        api, f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs"
    )
    validate_success(run, jobs)
    artifact = select_artifact(
        run,
        all_items(api, f"repos/{repository}/actions/runs/{run_id}/artifacts", "artifacts"),
    )
    # A rerun that starts during lookup invalidates this snapshot.
    current = api(f"repos/{repository}/actions/runs/{run_id}")
    validate_run(current, repository, candidate, workflow_id)
    if (
        current.get("run_attempt") != attempt
        or current.get("status") != "completed"
        or current.get("conclusion") != "success"
    ):
        raise QualificationError("CI changed attempts or status during qualification")
    return {
        "schema": SCHEMA,
        "repository": repository,
        "candidate": candidate,
        "workflow_id": workflow_id,
        "run_id": run_id,
        "run_attempt": attempt,
        "artifact_id": artifact["id"],
        "artifact_name": artifact["name"],
        "artifact_digest": artifact["digest"],
    }


def resolve(api: Api, repository: str, candidate: str, workflow_id: int) -> dict[str, Any] | None:
    payload = api(
        f"repos/{repository}/actions/workflows/{workflow_id}/runs"
        f"?head_sha={candidate}&event=push&branch=main&per_page=100"
    )
    runs = payload.get("workflow_runs")
    if not isinstance(runs, list):
        raise QualificationError("missing workflow run inventory")
    if not runs:
        return None
    # Pick the newest candidate run first. A red run must not expose an older green artifact.
    run = max(runs, key=lambda item: (item["created_at"], item["id"]))
    validate_run(run, repository, candidate, workflow_id)
    if run.get("status") != "completed":
        return None
    if run.get("conclusion") != "success":
        raise QualificationError("newest candidate CI run failed or was cancelled; no fallback")
    return binding_for_run(api, repository, candidate, workflow_id, run)


def verify_binding(
    api: Api,
    repository: str,
    candidate: str,
    workflow_id: int,
    saved: dict[str, Any],
) -> dict[str, Any]:
    if saved.get("schema") != SCHEMA or not isinstance(saved.get("run_id"), int):
        raise QualificationError("invalid qualified CI binding")
    # A newer same-commit run invalidates an older native qualification, including
    # when the new run is still pending or fails before it produces an artifact.
    current = resolve(api, repository, candidate, workflow_id)
    if current is None or saved != current:
        raise QualificationError("qualified CI origin changed after native validation")
    return current


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--verify-binding", type=Path)
    parser.add_argument("--wait-seconds", type=int, default=1200)
    args = parser.parse_args()
    if not args.repository or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repository):
        parser.error("a valid repository owner/name is required")
    if not SHA_RE.fullmatch(args.candidate) or args.wait_seconds < 0:
        parser.error("candidate must be a full SHA and wait-seconds nonnegative")
    if bool(args.output) == bool(args.verify_binding):
        parser.error("choose exactly one of --output or --verify-binding")
    try:
        workflow = api_json(f"repos/{args.repository}/actions/workflows/ci.yml")
        if workflow.get("path") != WORKFLOW_PATH or not isinstance(workflow.get("id"), int):
            raise QualificationError("unexpected CI workflow identity")
        workflow_id = workflow["id"]
        if args.verify_binding:
            saved = json.loads(args.verify_binding.read_text(encoding="utf-8"))
            binding = verify_binding(api_json, args.repository, args.candidate, workflow_id, saved)
        else:
            deadline = time.monotonic() + args.wait_seconds
            while True:
                binding = resolve(api_json, args.repository, args.candidate, workflow_id)
                if binding is not None:
                    break
                if time.monotonic() >= deadline:
                    raise QualificationError(
                        "timed out waiting for the exact main-push CI candidate"
                    )
                time.sleep(min(15, max(0, deadline - time.monotonic())))
            args.output.write_text(
                json.dumps(binding, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            if output := os.environ.get("GITHUB_OUTPUT"):
                with Path(output).open("a", encoding="utf-8") as stream:
                    for key in (
                        "run_id",
                        "run_attempt",
                        "artifact_id",
                        "artifact_digest",
                    ):
                        stream.write(f"{key.replace('_', '-')}={binding[key]}\n")
        print("ok: exact CI run, attempt, quality gate, and artifact origin verified")
        return 0
    except (
        QualificationError,
        subprocess.SubprocessError,
        OSError,
        ValueError,
        KeyError,
    ) as exc:
        print(f"::error::CI qualification failed: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
