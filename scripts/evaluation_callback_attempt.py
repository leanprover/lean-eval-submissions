#!/usr/bin/env python3
"""Print the evaluation attempt this run's `evaluation_state` callback must send.

State accepts one evaluation completion per attempt, and after a retryable
failure only a completion at the next attempt. A run re-run after its
`evaluation_state` job recorded a retryable failure (an infrastructure failure
before the evaluator, say) must therefore send attempt 2, not 1, or the Worker
answers 409 idempotency_conflict.

Each earlier run attempt whose `evaluation_state` job succeeded recorded one
completion. GitHub copies jobs that were not re-run into later attempts with
the same job ID, so recorded completions are counted by distinct job ID.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys

JOB = "evaluation_state"
MAX_ATTEMPT = 32


def next_attempt(jobs_by_attempt: list[list[dict]]) -> int:
    """`jobs_by_attempt` holds the jobs of run attempts 1 .. current - 1."""
    recorded = {
        int(job["id"])
        for jobs in jobs_by_attempt
        for job in jobs
        if job.get("name") == JOB and job.get("conclusion") == "success"
    }
    attempt = len(recorded) + 1
    if attempt > MAX_ATTEMPT:
        raise ValueError("too many recorded evaluation attempts")
    return attempt


def attempt_jobs(repository: str, run_id: int, attempt: int) -> list[dict]:
    output = subprocess.run(
        ["gh", "api", "--paginate", "--jq", ".jobs[]",
         f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"],
        check=True, capture_output=True, text=True,
    ).stdout
    return [json.loads(line) for line in output.splitlines() if line.strip()]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--current-run-attempt", type=int, required=True)
    args = parser.parse_args()
    if args.current_run_attempt < 1:
        raise SystemExit("current run attempt must be positive")
    earlier = [attempt_jobs(args.repository, args.run_id, attempt)
               for attempt in range(1, args.current_run_attempt)]
    print(next_attempt(earlier))
    return 0


if __name__ == "__main__":
    sys.exit(main())
