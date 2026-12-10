"""Negative contracts for exact candidate promotion and grouped native coverage."""

from __future__ import annotations

import copy
import importlib.util
import itertools
import os
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "require_successful_ci", ROOT / "scripts" / "require_successful_ci.py"
)
assert SPEC and SPEC.loader
ci = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ci)

REPO = "example/brains"
CANDIDATE = "a" * 40
WORKFLOW_ID = 7


def good_run() -> dict:
    return {
        "id": 22,
        "run_attempt": 2,
        "workflow_id": WORKFLOW_ID,
        "path": ".github/workflows/ci.yml",
        "head_sha": CANDIDATE,
        "head_branch": "main",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "created_at": "2026-01-02T00:00:00Z",
        "repository": {"full_name": REPO, "id": 10},
        "head_repository": {"full_name": REPO, "id": 10},
    }


def good_gate() -> dict:
    return {
        "name": "quality gate",
        "run_id": 22,
        "run_attempt": 2,
        "status": "completed",
        "conclusion": "success",
    }


def good_artifact() -> dict:
    return {
        "id": 33,
        "name": "qualified-dist-2",
        "expired": False,
        "digest": "sha256:" + "b" * 64,
        "workflow_run": {"id": 22, "head_sha": CANDIDATE, "repository_id": 10},
    }


class FakeApi:
    def __init__(self) -> None:
        self.runs = [good_run()]
        self.current = good_run()
        self.jobs = [good_gate()]
        self.artifacts = [good_artifact()]

    def __call__(self, endpoint: str) -> dict:
        if "/workflows/" in endpoint:
            return {"workflow_runs": copy.deepcopy(self.runs)}
        if "/jobs?" in endpoint:
            return {"jobs": copy.deepcopy(self.jobs), "total_count": len(self.jobs)}
        if "/artifacts?" in endpoint:
            return {
                "artifacts": copy.deepcopy(self.artifacts),
                "total_count": len(self.artifacts),
            }
        return copy.deepcopy(self.current)


class ExactCiQualificationTests(unittest.TestCase):
    def test_success_binds_one_run_attempt_and_immutable_artifact(self) -> None:
        binding = ci.resolve(FakeApi(), REPO, CANDIDATE, WORKFLOW_ID)
        self.assertEqual(binding["run_id"], 22)
        self.assertEqual(binding["run_attempt"], 2)
        self.assertEqual(binding["artifact_id"], 33)
        self.assertEqual(binding["artifact_digest"], "sha256:" + "b" * 64)

    def test_newer_failed_or_cancelled_run_cannot_fall_back_to_green(self) -> None:
        for conclusion in ("failure", "cancelled", "skipped", "neutral", "timed_out"):
            with self.subTest(conclusion=conclusion):
                api = FakeApi()
                newer = good_run()
                newer.update(id=23, created_at="2026-01-03T00:00:00Z", conclusion=conclusion)
                api.runs.append(newer)
                with self.assertRaises(ci.QualificationError):
                    ci.resolve(api, REPO, CANDIDATE, WORKFLOW_ID)

    def test_pending_newest_run_waits_instead_of_reusing_old_success(self) -> None:
        api = FakeApi()
        newer = good_run()
        newer.update(
            id=23,
            created_at="2026-01-03T00:00:00Z",
            status="in_progress",
            conclusion=None,
        )
        api.runs.append(newer)
        self.assertIsNone(ci.resolve(api, REPO, CANDIDATE, WORKFLOW_ID))

    def test_no_run_is_pending_not_success(self) -> None:
        api = FakeApi()
        api.runs = []
        self.assertIsNone(ci.resolve(api, REPO, CANDIDATE, WORKFLOW_ID))

    def test_wrong_source_or_workflow_is_rejected(self) -> None:
        changes = (
            {"head_sha": "c" * 40},
            {"workflow_id": 8},
            {"event": "pull_request"},
            {"head_branch": "feature"},
            {"path": ".github/workflows/untrusted.yml"},
            {"head_repository": {"full_name": "fork/brains"}},
            {"repository": {"full_name": "fork/brains"}},
        )
        for change in changes:
            with self.subTest(change=change):
                api = FakeApi()
                api.runs[0].update(change)
                with self.assertRaises(ci.QualificationError):
                    ci.resolve(api, REPO, CANDIDATE, WORKFLOW_ID)

    def test_gate_must_be_unique_successful_and_from_the_selected_attempt(self) -> None:
        bad_cases = (
            [],
            [good_gate(), good_gate()],
            [dict(good_gate(), conclusion="skipped")],
            [dict(good_gate(), run_attempt=1)],
            [dict(good_gate(), run_id=21)],
        )
        for jobs in bad_cases:
            with self.subTest(jobs=jobs):
                api = FakeApi()
                api.jobs = jobs
                with self.assertRaises(ci.QualificationError):
                    ci.resolve(api, REPO, CANDIDATE, WORKFLOW_ID)

    def test_artifact_must_be_unique_current_and_bound_to_the_candidate(self) -> None:
        bad_cases = (
            [],
            [good_artifact(), good_artifact()],
            [dict(good_artifact(), expired=True)],
            [dict(good_artifact(), name="qualified-dist-1")],
            [dict(good_artifact(), digest=None)],
            [dict(good_artifact(), workflow_run={"id": 21})],
        )
        for artifacts in bad_cases:
            with self.subTest(artifacts=artifacts):
                api = FakeApi()
                api.artifacts = artifacts
                with self.assertRaises(ci.QualificationError):
                    ci.resolve(api, REPO, CANDIDATE, WORKFLOW_ID)

    def test_rerun_race_invalidates_the_selected_attempt(self) -> None:
        api = FakeApi()
        api.current.update(run_attempt=3, status="in_progress", conclusion=None)
        with self.assertRaises(ci.QualificationError):
            ci.resolve(api, REPO, CANDIDATE, WORKFLOW_ID)

    def test_saved_binding_revalidates_the_latest_run(self) -> None:
        api = FakeApi()
        saved = ci.resolve(api, REPO, CANDIDATE, WORKFLOW_ID)
        self.assertEqual(ci.verify_binding(api, REPO, CANDIDATE, WORKFLOW_ID, saved), saved)

    def test_newer_pending_or_failed_run_invalidates_saved_native_qualification(
        self,
    ) -> None:
        for status, conclusion in (
            ("queued", None),
            ("in_progress", None),
            ("completed", "failure"),
            ("completed", "cancelled"),
        ):
            with self.subTest(status=status, conclusion=conclusion):
                api = FakeApi()
                saved = ci.resolve(api, REPO, CANDIDATE, WORKFLOW_ID)
                newer = good_run()
                newer.update(
                    id=23,
                    created_at="2026-01-03T00:00:00Z",
                    status=status,
                    conclusion=conclusion,
                )
                api.runs.append(newer)
                with self.assertRaises(ci.QualificationError):
                    ci.verify_binding(api, REPO, CANDIDATE, WORKFLOW_ID, saved)

    def test_newer_successful_run_still_requires_new_native_qualification(self) -> None:
        api = FakeApi()
        saved = ci.resolve(api, REPO, CANDIDATE, WORKFLOW_ID)
        newer = good_run()
        newer.update(id=23, created_at="2026-01-03T00:00:00Z")
        api.runs.append(newer)
        api.current = newer
        api.jobs = [dict(good_gate(), run_id=23)]
        api.artifacts = [
            dict(
                good_artifact(),
                id=34,
                workflow_run={"id": 23, "head_sha": CANDIDATE, "repository_id": 10},
            )
        ]
        with self.assertRaises(ci.QualificationError):
            ci.verify_binding(api, REPO, CANDIDATE, WORKFLOW_ID, saved)


class NativeCoverageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = yaml.safe_load((ROOT / ".github/workflows/native-matrix.yml").read_text())
        cls.job = cls.workflow["jobs"]["native-installation-probe"]

    def test_all_24_native_cases_remain_with_four_independent_actions(self) -> None:
        matrix = self.job["strategy"]["matrix"]
        actions = [
            step
            for step in self.job["steps"]
            if step.get("uses") == "./.github/actions/native-adapter-probe"
        ]
        self.assertEqual(
            {step["with"]["adapter"] for step in actions},
            {"copilot-cli", "claude-code", "codex", "opencode"},
        )
        self.assertEqual(len(matrix["host"]) * len(matrix["python"]) * len(actions), 24)
        self.assertEqual(
            {item["os"] for item in matrix["host"]},
            {"windows-2022", "macos-14", "ubuntu-24.04"},
        )
        self.assertEqual(set(matrix["python"]), {"3.11", "3.12"})

    def test_real_aggregate_script_rejects_every_non_success_outcome(self) -> None:
        aggregate = self.job["steps"][-1]
        script = aggregate["run"]
        keys = ("COPILOT_RESULT", "CLAUDE_RESULT", "CODEX_RESULT", "OPENCODE_RESULT")
        for values in itertools.product(("success", "failure", "skipped"), repeat=4):
            result = subprocess.run(
                ["bash", "-c", script],
                env={**os.environ, **dict(zip(keys, values, strict=True))},
                capture_output=True,
                check=False,
            )
            self.assertEqual(result.returncode == 0, all(value == "success" for value in values))

    def test_release_has_a_direct_native_dependency_and_no_second_tag_matrix(
        self,
    ) -> None:
        release = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
        self.assertEqual(release["jobs"]["native"]["uses"], "./.github/workflows/native-matrix.yml")
        self.assertEqual(release["jobs"]["qualify"]["needs"], "native")
        self.assertIs(release["jobs"]["native"]["with"]["qualified-release"], True)
        triggers = yaml.load(
            (ROOT / ".github/workflows/native-matrix.yml").read_text(),
            Loader=yaml.BaseLoader,
        )["on"]
        self.assertIn("workflow_call", triggers)
        self.assertNotIn("tags", triggers["push"])


if __name__ == "__main__":
    unittest.main()
