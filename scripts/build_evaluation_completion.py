#!/usr/bin/env python3
"""Build the strict trusted evaluation-completion callback document."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import re

try:
    from .build_evaluation_receipt import timestamp, validate as validate_receipt
except ImportError:
    from build_evaluation_receipt import timestamp, validate as validate_receipt

UUID7 = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)
COMMIT = re.compile(r"[0-9a-f]{40}")
PROBLEM = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
TOOLCHAIN = re.compile(
    r"leanprover/lean4:v[0-9]+\.[0-9]+\.[0-9]+(?:-(?:rc|beta)[0-9]+)?"
)


def _object(path: pathlib.Path, label: str) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{label} is unreadable: {error}") from error
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return value


# Resource reasons from the final attempt's report with their own reason code.
RESOURCE_REASON_CODES = {"disk_limit_exceeded": "evaluation_disk_limit_exceeded"}


def resource_reason(path: pathlib.Path | None) -> str | None:
    """The final attempt's `resource_reason`, if its report is readable."""
    if path is None:
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    reason = value.get("resource_reason") if isinstance(value, dict) else None
    return reason if isinstance(reason, str) else None


def build(
    *,
    archive_completion: pathlib.Path,
    results: pathlib.Path | None,
    evaluate_result: str,
    problem_id: str,
    benchmark_commit: str,
    toolchain: str,
    evaluator_version: str,
    terminal_receipt: pathlib.Path,
    receipt_context: dict[str, object],
    current_run_attempt: int,
    allowlist_required: bool = False,
    evaluation_attempt: int = 1,
    resource_report: pathlib.Path | None = None,
) -> dict[str, object]:
    if not 1 <= evaluation_attempt <= 32:
        raise ValueError("evaluation attempt is out of range")
    if evaluate_result not in {"success", "failure"}:
        raise ValueError("evaluate_result must be success or failure")
    if PROBLEM.fullmatch(problem_id) is None:
        raise ValueError("problem_id is not canonical")
    if COMMIT.fullmatch(benchmark_commit) is None or COMMIT.fullmatch(evaluator_version) is None:
        raise ValueError("benchmark and evaluator versions must be exact commits")
    if TOOLCHAIN.fullmatch(toolchain) is None:
        raise ValueError("toolchain is not canonical")
    archive = _object(archive_completion, "archive completion")
    if set(archive) != {"schema_version", "occurred_at", "locator"} or archive["schema_version"] != 1:
        raise ValueError("archive completion fields or version are invalid")
    locator = archive["locator"]
    if not isinstance(locator, dict) or set(locator) != {
        "schema_version", "submission_id", "archive_repository", "archive_commit",
        "archive_path", "archive_ciphertext_sha256", "encrypted",
    }:
        raise ValueError("archive locator fields are invalid")
    submission_id = locator.get("submission_id")
    if not isinstance(submission_id, str) or UUID7.fullmatch(submission_id) is None:
        raise ValueError("archive locator submission_id is invalid")
    occurred_at = archive["occurred_at"]
    if not isinstance(occurred_at, str) or occurred_at.startswith("0000-"):
        raise ValueError("archive completion timestamp is invalid")
    try:
        archive_time = dt.datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("archive completion timestamp is invalid") from error
    if archive_time.tzinfo != dt.timezone.utc or archive_time.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z" != occurred_at:
        raise ValueError("archive completion timestamp is not canonical UTC milliseconds")
    expected_identity = {"submission_id": submission_id, "problem_id": problem_id,
                         "benchmark_commit": benchmark_commit, "toolchain": toolchain,
                         "workflow_commit": evaluator_version}
    if any(receipt_context.get(key) != value for key, value in expected_identity.items()):
        raise ValueError("evaluation receipt context disagrees with callback identity")
    receipt = validate_receipt(_object(terminal_receipt, "evaluation terminal receipt"),
                               context=receipt_context, current_run_attempt=current_run_attempt,
                               evaluate_result=evaluate_result, results=results)
    if timestamp(receipt["started_at"], "started_at") <= archive_time:
        raise ValueError("evaluation start must follow archive completion")
    if evaluate_result == "failure":
        # A build that filled the evaluation disk stays retryable: nothing
        # retries it automatically, but an operator re-run on a runner with
        # more disk may still record a verdict.
        outcome: dict[str, object] = {
            "status": "failed",
            "reason_code": (
                "large_runner_allowlist_required" if allowlist_required
                else RESOURCE_REASON_CODES.get(resource_reason(resource_report) or "",
                                               "evaluation_pipeline_failed")
            ),
            "retryable": not allowlist_required,
        }
    else:
        if results is None:
            raise ValueError("successful evaluation requires results.json")
        result_document = _object(results, "evaluation results")
        passed = result_document.get("passed")
        if not isinstance(passed, list) or any(not isinstance(item, str) for item in passed):
            raise ValueError("evaluation results passed field is invalid")
        rejection_reason = result_document.get("rejection_reason", "proof_rejected")
        if rejection_reason not in {"proof_rejected", "unsupported_toolchain_request"}:
            raise ValueError("unrecognized evaluation rejection reason")
        if rejection_reason != "proof_rejected" and passed:
            raise ValueError("a toolchain rejection cannot contain accepted problems")
        outcome = (
            {"status": "accepted", "evaluator_version": evaluator_version}
            if problem_id in passed
            else {"status": "rejected", "reason_code": rejection_reason}
        )
    return {
        "schema_version": 2,
        "submission_id": submission_id,
        "attempt": evaluation_attempt,
        "occurred_at": receipt["started_at"],
        "completed_at": receipt["completed_at"],
        "benchmark_repository": "leanprover/lean-eval",
        "benchmark_commit": benchmark_commit,
        "toolchain": toolchain,
        "outcome": outcome,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-completion", type=pathlib.Path, required=True)
    parser.add_argument("--results", type=pathlib.Path)
    parser.add_argument("--evaluate-result", choices=("success", "failure"), required=True)
    parser.add_argument("--problem-id", required=True)
    parser.add_argument("--benchmark-commit", required=True)
    parser.add_argument("--toolchain", required=True)
    parser.add_argument("--evaluator-version", required=True)
    parser.add_argument("--allowlist-required", default="false", choices=("true", "false", ""))
    parser.add_argument("--submission-id", required=True)
    parser.add_argument("--terminal-receipt", type=pathlib.Path, required=True)
    parser.add_argument("--workflow-run-id", required=True)
    parser.add_argument("--current-run-attempt", type=int, required=True)
    parser.add_argument("--source-repository", required=True)
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--source-metadata-sha256", required=True)
    parser.add_argument("--statement-revision", type=int, required=True)
    parser.add_argument("--runner-tier", choices=("standard", "large"), required=True)
    parser.add_argument("--evaluation-attempt", type=int, default=1)
    parser.add_argument("--resource-report", type=pathlib.Path,
                        help="the final attempt's resource-report.json")
    parser.add_argument("--output", type=pathlib.Path, required=True)
    args = parser.parse_args()
    try:
        completion = build(
            archive_completion=args.archive_completion,
            results=args.results,
            evaluate_result=args.evaluate_result,
            problem_id=args.problem_id,
            benchmark_commit=args.benchmark_commit,
            toolchain=args.toolchain,
            evaluator_version=args.evaluator_version,
            terminal_receipt=args.terminal_receipt,
            current_run_attempt=args.current_run_attempt,
            receipt_context={
                "submission_id": args.submission_id,
                "workflow_commit": args.evaluator_version, "workflow_run_id": args.workflow_run_id,
                "source_repository": args.source_repository, "source_commit": args.source_commit,
                "source_metadata_sha256": args.source_metadata_sha256,
                "problem_id": args.problem_id, "statement_revision": args.statement_revision,
                "benchmark_commit": args.benchmark_commit, "toolchain": args.toolchain,
                "runner_tier": args.runner_tier,
            },
            allowlist_required=args.allowlist_required == "true",
            evaluation_attempt=args.evaluation_attempt,
            resource_report=args.resource_report,
        )
    except ValueError as error:
        parser.error(str(error))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(completion, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
