#!/usr/bin/env python3
"""Build a server result receipt only when the Results row records this submission.

`build_result_receipt.build_receipt` checks the deterministic identity (owner,
model, problem, statement revision). That identity deliberately ignores intake
and source, so a server run whose recorder found an existing row would
otherwise bind a receipt to a row written by a different intake. This wrapper
additionally requires the row's provenance to match the run being receipted:

- `intake` is `{"kind": "server", "submission_id": <this submission>}`;
- `benchmark_commit` is the benchmark commit this run evaluated;
- the receipted Results file bytes are the blob at `result_commit`.

When the identity matches but the provenance does not, no receipt is emitted.
Instead a source-free non-binding disposition names the submission, result ID
and mismatch reason codes, and nothing from the existing row is presented as
this submission's provenance.

`build_result_receipt.py` itself is pinned by the historical baseline State
promotion binding, so the server-only checks live here.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys

from build_result_receipt import COMMIT, ReceiptError, build_receipt
from results_schema import read_results_file, result_id

DISPOSITION = "existing_result_not_bound"
EXIT_NOT_BOUND = 3


class ProvenanceMismatch(ReceiptError):
    """The identity matches an existing row that does not record this submission."""

    def __init__(self, reasons: list[str]) -> None:
        super().__init__(
            "existing Results row does not record this submission: "
            + ", ".join(reasons)
        )
        self.reasons = reasons


def _blob_at_commit(root: pathlib.Path, commit: str, path: str) -> bytes:
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "cat-file", "blob", f"{commit}:{path}"],
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError) as error:
        raise ReceiptError("result-commit does not contain the result path") from error
    return completed.stdout


def provenance_mismatches(
    record: dict[str, object], *, submission_id: str, benchmark_commit: str
) -> list[str]:
    reasons = []
    intake = record["intake"]
    assert isinstance(intake, dict)
    if intake.get("kind") != "server":
        reasons.append("intake_kind_mismatch")
    elif intake.get("submission_id") != submission_id:
        reasons.append("submission_id_mismatch")
    if record["benchmark_commit"] != benchmark_commit:
        reasons.append("benchmark_commit_mismatch")
    return reasons


def build_server_receipt(
    *,
    results_file: pathlib.Path,
    results_root: pathlib.Path,
    submission_id: str,
    user: str,
    declared_model: str,
    problem_id: str,
    statement_revision: int,
    benchmark_commit: str,
    result_branch: str,
    result_commit: str,
    occurred_at: str,
) -> dict[str, object]:
    if not COMMIT.fullmatch(benchmark_commit):
        raise ReceiptError("benchmark-commit must be a lowercase commit SHA")
    receipt = build_receipt(
        results_file=results_file,
        results_root=results_root,
        submission_id=submission_id,
        user=user,
        declared_model=declared_model,
        problem_id=problem_id,
        statement_revision=statement_revision,
        result_branch=result_branch,
        result_commit=result_commit,
        occurred_at=occurred_at,
    )
    document, _ = read_results_file(results_file)
    (record,) = [
        record for record in document["results"]
        if record["result_id"] == receipt["result_id"]
    ]
    reasons = provenance_mismatches(
        record, submission_id=submission_id, benchmark_commit=benchmark_commit
    )
    if reasons:
        raise ProvenanceMismatch(reasons)
    result_path = receipt["result_path"]
    assert isinstance(result_path, str)
    if _blob_at_commit(results_root, result_commit, result_path) != results_file.read_bytes():
        raise ReceiptError("result file bytes differ from the blob at result-commit")
    return receipt


def non_binding_disposition(
    *, submission_id: str, result_id: str, reasons: list[str]
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "disposition": DISPOSITION,
        "submission_id": submission_id,
        "result_id": result_id,
        "reasons": reasons,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--results-file", required=True, type=pathlib.Path)
    parser.add_argument("--results-root", required=True, type=pathlib.Path)
    parser.add_argument("--submission-id", required=True)
    parser.add_argument("--user", required=True)
    parser.add_argument("--declared-model", required=True)
    parser.add_argument("--problem-id", required=True)
    parser.add_argument("--statement-revision", required=True, type=int)
    parser.add_argument("--benchmark-commit", required=True)
    parser.add_argument("--result-branch", required=True)
    parser.add_argument("--result-commit", required=True)
    parser.add_argument("--occurred-at", required=True)
    parser.add_argument("--output", required=True, type=pathlib.Path)
    parser.add_argument("--disposition-output", required=True, type=pathlib.Path)
    return parser.parse_args(argv)


def _write(path: pathlib.Path, value: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        receipt = build_server_receipt(
            results_file=args.results_file,
            results_root=args.results_root,
            submission_id=args.submission_id,
            user=args.user,
            declared_model=args.declared_model,
            problem_id=args.problem_id,
            statement_revision=args.statement_revision,
            benchmark_commit=args.benchmark_commit,
            result_branch=args.result_branch,
            result_commit=args.result_commit,
            occurred_at=args.occurred_at,
        )
    except ProvenanceMismatch as mismatch:
        _write(args.disposition_output, non_binding_disposition(
            submission_id=args.submission_id,
            result_id=result_id(
                args.user, args.declared_model, args.problem_id, args.statement_revision
            ),
            reasons=mismatch.reasons,
        ))
        print(str(mismatch), file=sys.stderr)
        return EXIT_NOT_BOUND
    except ReceiptError as error:
        print(str(error), file=sys.stderr)
        return 1
    _write(args.output, receipt)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
