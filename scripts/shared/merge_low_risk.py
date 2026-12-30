#!/usr/bin/env python3
"""Verify, refresh, revalidate, and merge an exact low-risk PR commit."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath
from typing import Callable, Mapping, Optional, Sequence
from urllib.parse import quote, urlencode, urlparse


SCRIPTS_ROOT = Path(__file__).resolve().parents[1]
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))


GhRunner = Callable[[Sequence[str]], str]
Sleeper = Callable[[float], None]
VALIDATION_POLL_INTERVAL = 30
VALIDATION_POLL_ATTEMPTS = 90


class AutoMergeError(RuntimeError):
    """Raised when a PR cannot be proven safe to merge."""


def run_gh(arguments: Sequence[str]) -> str:
    completed = subprocess.run(
        ["gh", *arguments], text=True, capture_output=True, check=False
    )
    if completed.returncode != 0:
        raise AutoMergeError(
            "GitHub command failed: {}".format(
                completed.stderr.strip() or completed.stdout.strip()
            )
        )
    return completed.stdout


def load_assessment(path: Path) -> Mapping[str, object]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise AutoMergeError("could not read assessment: {}".format(path)) from exc
    if not isinstance(payload, dict):
        raise AutoMergeError("assessment root must be an object")
    if payload.get("classification") != "low-risk":
        raise AutoMergeError("only low-risk assessments may be auto-merged")
    if payload.get("auto_merge_eligible") is not True:
        raise AutoMergeError("assessment is not eligible for auto-merge")
    if payload.get("reasons") != []:
        raise AutoMergeError("low-risk assessment must not contain review reasons")
    review = payload.get("automatic_review")
    if review is not None:
        if not isinstance(review, dict) or review.get("decision") != "verified":
            raise AutoMergeError("automatic review did not pass")
    elif payload.get("removed_count", 0) or payload.get("removed"):
        raise AutoMergeError("removals require a verified review")
    return payload


def verify_review_outputs(path: Path, review: Mapping[str, object], base: str) -> None:
    from shared.auto_review import OUTPUTS, list_path

    group = path.parent.name
    hashes = review.get("output_sha256")
    if not base or review.get("base_sha") != base:
        raise AutoMergeError("automatic review baseline changed")
    if group not in OUTPUTS or not isinstance(hashes, dict) or set(hashes) != set(OUTPUTS[group]):
        raise AutoMergeError("automatic review lacks output hashes")
    for name in OUTPUTS[group]:
        data = (path.resolve().parents[2] / list_path(name)).read_bytes()
        if hashlib.sha256(data).hexdigest() != hashes[name]:
            raise AutoMergeError("reviewed output changed: {}".format(name))


def parse_pr_url(pr_url: str, repository: str) -> int:
    parsed = urlparse(pr_url)
    parts = [part for part in parsed.path.split("/") if part]
    if (
        parsed.scheme != "https"
        or parsed.netloc.lower() != "github.com"
        or len(parts) != 4
        or parts[2] != "pull"
        or "{}/{}".format(parts[0], parts[1]).lower() != repository.lower()
    ):
        raise AutoMergeError("invalid pull request URL: {}".format(pr_url))
    try:
        return int(parts[3])
    except ValueError as exc:
        raise AutoMergeError("invalid pull request number") from exc


def pr_metadata(repository: str, pr_url: str, gh_runner: GhRunner) -> Mapping[str, object]:
    output = gh_runner(
        [
            "pr",
            "view",
            pr_url,
            "--repo",
            repository,
            "--json",
            "headRefName,headRefOid,baseRefName,state,isDraft",
        ]
    )
    try:
        payload = json.loads(output)
    except (ValueError, json.JSONDecodeError) as exc:
        raise AutoMergeError("could not parse pull request metadata") from exc
    if not isinstance(payload, dict):
        raise AutoMergeError("pull request metadata must be an object")
    if payload.get("state") != "OPEN" or payload.get("isDraft") is not False:
        raise AutoMergeError("pull request must be open and ready for review")
    if payload.get("baseRefName") != "main":
        raise AutoMergeError("automatic refresh pull requests must target main")
    for key in ("headRefName", "headRefOid"):
        if not isinstance(payload.get(key), str) or not payload[key]:
            raise AutoMergeError("pull request metadata is missing {}".format(key))
    return payload


def normalize_allowed_paths(paths: Sequence[str]) -> tuple[str, ...]:
    normalized = []
    for value in paths:
        candidate = value.strip("/")
        parts = PurePosixPath(candidate).parts
        if not candidate or candidate == "." or ".." in parts:
            raise AutoMergeError("invalid allowed path: {}".format(value))
        normalized.append(candidate)
    if not normalized:
        raise AutoMergeError("at least one allowed path is required")
    return tuple(sorted(set(normalized)))


def path_matches(filename: str, prefixes: Sequence[str]) -> bool:
    return any(
        filename == prefix or filename.startswith(prefix + "/")
        for prefix in prefixes
    )


def verify_changed_files(
    repository: str,
    pr_number: int,
    allowed_paths: Sequence[str],
    gh_runner: GhRunner,
) -> tuple[str, ...]:
    prefixes = normalize_allowed_paths(allowed_paths)
    output = gh_runner(
        [
            "api",
            "--paginate",
            "repos/{}/pulls/{}/files".format(repository, pr_number),
            "--jq",
            ".[].filename",
        ]
    )
    filenames = tuple(line.strip() for line in output.splitlines() if line.strip())
    if not filenames:
        raise AutoMergeError("pull request does not contain any changed files")
    unexpected = sorted(
        filename
        for filename in filenames
        if not path_matches(filename, prefixes)
    )
    if unexpected:
        raise AutoMergeError(
            "pull request changes files outside the allowed paths: {}".format(
                ", ".join(unexpected)
            )
        )
    return filenames


def default_branch_head(repository: str, gh_runner: GhRunner) -> str:
    head_sha = gh_runner(
        [
            "api",
            "repos/{}/git/ref/heads/main".format(repository),
            "--jq",
            ".object.sha",
        ]
    ).strip()
    if not head_sha:
        raise AutoMergeError("could not resolve the current main commit")
    return head_sha


def verify_base_change_scope(
    repository: str,
    old_base_sha: str,
    new_base_sha: str,
    allowed_paths: Sequence[str],
    gh_runner: GhRunner,
) -> tuple[str, ...]:
    if old_base_sha == new_base_sha:
        return ()
    prefixes = normalize_allowed_paths(allowed_paths)
    output = gh_runner(
        [
            "api",
            "--paginate",
            "repos/{}/compare/{}...{}".format(
                repository, old_base_sha, new_base_sha
            ),
            "--jq",
            ".files[].filename",
        ]
    )
    filenames = tuple(line.strip() for line in output.splitlines() if line.strip())
    overlapping = sorted(
        filename for filename in filenames if path_matches(filename, prefixes)
    )
    if overlapping:
        raise AutoMergeError(
            "main changed within protected product paths: {}".format(
                ", ".join(overlapping)
            )
        )
    return filenames


def update_pr_branch(
    repository: str,
    pr_number: int,
    head_sha: str,
    gh_runner: GhRunner,
) -> None:
    gh_runner(
        [
            "api",
            "--method",
            "PUT",
            "repos/{}/pulls/{}/update-branch".format(repository, pr_number),
            "-f",
            "expected_head_sha={}".format(head_sha),
        ]
    )


def wait_for_updated_head(
    repository: str,
    pr_url: str,
    old_head_sha: str,
    gh_runner: GhRunner,
    sleeper: Sleeper,
    attempts: int = 30,
) -> Mapping[str, object]:
    for _ in range(attempts):
        metadata = pr_metadata(repository, pr_url, gh_runner)
        if metadata.get("headRefOid") != old_head_sha:
            return metadata
        sleeper(2)
    raise AutoMergeError("pull request head did not update from {}".format(old_head_sha))


def update_commit_base(
    repository: str,
    old_head_sha: str,
    new_head_sha: str,
    gh_runner: GhRunner,
) -> str:
    output = gh_runner(
        [
            "api",
            "repos/{}/commits/{}".format(repository, new_head_sha),
            "--jq",
            ".parents[].sha",
        ]
    )
    parents = tuple(line.strip() for line in output.splitlines() if line.strip())
    if len(parents) != 2 or old_head_sha not in parents:
        raise AutoMergeError(
            "updated head is not GitHub's expected two-parent merge commit"
        )
    return next(parent for parent in parents if parent != old_head_sha)


def find_pr_validation_run(
    repository: str,
    workflow: str,
    branch: str,
    head_sha: str,
    gh_runner: GhRunner,
    sleeper: Sleeper,
    attempts: int = VALIDATION_POLL_ATTEMPTS,
) -> Mapping[str, object]:
    # Filter by commit in GitHub, and use one REST request per poll across sync jobs.
    query = urlencode(
        {"branch": branch, "event": "pull_request", "head_sha": head_sha}
    )
    endpoint = "repos/{}/actions/workflows/{}/runs?{}".format(
        repository, quote(workflow, safe=""), query
    )
    for poll in range(attempts + 1):
        if poll:
            sleeper(VALIDATION_POLL_INTERVAL)
        try:
            payload = json.loads(gh_runner(["api", endpoint]))
        except (ValueError, json.JSONDecodeError) as exc:
            raise AutoMergeError("could not parse validation runs") from exc
        runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
        if not isinstance(runs, list):
            raise AutoMergeError("validation response is missing workflow_runs")
        for run in runs:
            if isinstance(run, dict) and run.get("head_sha") == head_sha:
                return run
    raise AutoMergeError("pull request validation did not start for {}".format(head_sha))


def approve_and_wait_for_validation(
    repository: str,
    pr_url: str,
    workflow: str,
    branch: str,
    head_sha: str,
    gh_runner: GhRunner,
    sleeper: Sleeper,
) -> None:
    run = find_pr_validation_run(
        repository, workflow, branch, head_sha, gh_runner, sleeper
    )
    run_id = run.get("id")
    if not isinstance(run_id, int) or run_id <= 0:
        raise AutoMergeError("validation run is missing its database ID")
    endpoint = "repos/{}/actions/runs/{}".format(repository, run_id)
    approval_requested = False
    for poll in range(VALIDATION_POLL_ATTEMPTS + 1):
        if poll:
            sleeper(VALIDATION_POLL_INTERVAL)
            output = gh_runner(["api", endpoint])
            try:
                run = json.loads(output)
            except ValueError as exc:
                raise AutoMergeError("could not parse validation run status") from exc
            if not isinstance(run, dict):
                raise AutoMergeError("validation run status must be an object")

        conclusion = run.get("conclusion")
        if run.get("status") == "completed" and conclusion == "success":
            break
        if conclusion == "action_required":
            # GitHub can still report the previous attempt after accepting approval.
            if not approval_requested:
                gh_runner(["api", "--method", "POST", endpoint + "/approve"])
                approval_requested = True
        elif run.get("status") == "completed":
            raise AutoMergeError(
                "pull request validation concluded with {}".format(conclusion)
            )
    else:
        raise AutoMergeError(
            "timed out waiting for pull request validation run {}".format(run_id)
        )

    gh_runner(
        [
            "pr",
            "checks",
            pr_url,
            "--repo",
            repository,
            "--required",
            "--watch",
            "--fail-fast",
        ]
    )


def validate_and_merge(
    repository: str,
    pr_url: str,
    assessment_path: Path,
    workflow: str,
    allowed_paths: Sequence[str],
    expected_branch: str,
    expected_head_sha: str,
    expected_base_sha: str,
    gh_runner: GhRunner = run_gh,
    sleeper: Sleeper = time.sleep,
    max_base_refreshes: int = 8,
) -> str:
    review = load_assessment(assessment_path).get("automatic_review")
    protected = list(allowed_paths)
    if review is not None:
        verify_review_outputs(assessment_path, review, expected_base_sha)
        # A verified decision depends on other route tables and the audit logic.
        # These are base dependencies only, never extra PR write permissions.
        protected.extend(["rules", "patches", "references", "scripts", ".github/workflows"])
    pr_number = parse_pr_url(pr_url, repository)
    metadata = pr_metadata(repository, pr_url, gh_runner)
    branch = str(metadata["headRefName"])
    head_sha = str(metadata["headRefOid"])
    if branch != expected_branch:
        raise AutoMergeError(
            "pull request branch {} does not match {}".format(branch, expected_branch)
        )
    if head_sha != expected_head_sha:
        raise AutoMergeError(
            "pull request head {} does not match generated commit {}".format(
                head_sha, expected_head_sha
            )
        )
    if not expected_base_sha:
        raise AutoMergeError("expected base commit is required")
    verify_changed_files(repository, pr_number, allowed_paths, gh_runner)

    synced_base_sha = expected_base_sha
    refreshes = 0
    while True:
        current_base_sha = default_branch_head(repository, gh_runner)
        if current_base_sha != synced_base_sha:
            if refreshes >= max_base_refreshes:
                raise AutoMergeError(
                    "main advanced too many times while validating the pull request"
                )
            verify_base_change_scope(
                repository,
                synced_base_sha,
                current_base_sha,
                protected,
                gh_runner,
            )
            old_head_sha = head_sha
            update_pr_branch(repository, pr_number, old_head_sha, gh_runner)
            current = wait_for_updated_head(
                repository, pr_url, old_head_sha, gh_runner, sleeper
            )
            if current.get("headRefName") != expected_branch:
                raise AutoMergeError("pull request branch changed during base update")
            head_sha = str(current["headRefOid"])
            merged_base_sha = update_commit_base(
                repository, old_head_sha, head_sha, gh_runner
            )
            verify_base_change_scope(
                repository,
                synced_base_sha,
                merged_base_sha,
                protected,
                gh_runner,
            )
            synced_base_sha = merged_base_sha
            refreshes += 1
            verify_changed_files(repository, pr_number, allowed_paths, gh_runner)
            continue

        approve_and_wait_for_validation(
            repository, pr_url, workflow, branch, head_sha, gh_runner, sleeper
        )

        current = pr_metadata(repository, pr_url, gh_runner)
        if current.get("headRefOid") != head_sha:
            raise AutoMergeError("pull request head changed during validation")
        if default_branch_head(repository, gh_runner) != synced_base_sha:
            continue
        try:
            gh_runner(
                [
                    "pr",
                    "merge",
                    pr_url,
                    "--repo",
                    repository,
                    "--squash",
                    "--match-head-commit",
                    head_sha,
                ]
            )
        except AutoMergeError:
            if default_branch_head(repository, gh_runner) != synced_base_sha:
                continue
            raise
        return head_sha


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--pr-url", required=True)
    parser.add_argument("--assessment", type=Path, required=True)
    parser.add_argument("--workflow", default="validate-repository.yml")
    parser.add_argument("--allowed-path", action="append", required=True)
    parser.add_argument("--expected-branch", required=True)
    parser.add_argument("--expected-head-sha", required=True)
    parser.add_argument("--expected-base-sha", required=True)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = create_parser().parse_args(argv)
    head_sha = validate_and_merge(
        args.repository,
        args.pr_url,
        args.assessment,
        args.workflow,
        args.allowed_path,
        args.expected_branch,
        args.expected_head_sha,
        args.expected_base_sha,
    )
    print("Merged validated low-risk commit: {}".format(head_sha))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AutoMergeError as exc:
        print("error: {}".format(exc))
        raise SystemExit(2)
