#!/usr/bin/env python3
"""Keep one incident issue in step with the server-dispatched evaluation lane.

Between 2026-09-30 and 2026-10-07 every server-dispatched evaluation failed
in `evaluation_state` and nobody was paged, because green runs from the
since-removed GitHub Issue lane masked the failures. The listener workflow
runs after each completed Submission run that GitHub reports as
`workflow_dispatch`, but GitHub's concurrency queue can drop events, so each
run reconciles against the authoritative recent history instead of trusting
the single triggering event:

- the newest completed server-dispatched run decides whether the lane is
  failing;
- a failing lane keeps exactly one bot-owned, marker-tagged incident issue
  open, listing every failed run newer than the last success, each once;
- a healthy lane closes any open incident with the recovering run;
- runs held for an infrastructure retry (their `evaluate` job failed at
  "Hold for infrastructure retry") are neither failures nor successes here:
  they recorded nothing, and the runner-pool watchdog re-runs them or
  reports them in its own incident.

The same reconciliation keeps a second incident for the scheduled
`Toolchain selector drift` workflow (`--lane toolchain-drift`). Intake refuses
toolchain requests with a mirror of lean-eval's selector, so a failing drift
run means intake may wrongly refuse submissions until the mirror is updated or
`SOURCE_TOOLCHAIN_CHECK_MODE` is set to `log_only`. Only its scheduled and
manually dispatched runs on `main` count; pull request runs test a proposed
change and never alert.

Only `gh` is used, with the workflow's own token, and no submission content
is read: the issue carries run URLs, failed job and step names, and the owner
mention.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import re
import subprocess
import sys

ISSUE_TITLE = "[monitor] LeanEval dispatch-lane evaluation failure"
ISSUE_MARKER = "<!-- lean-eval-dispatch-lane-alert -->"
BOT_LOGIN = "github-actions[bot]"
WORKFLOW = "submission.yml"
RECENT_RUNS = 30
HOLD_STEP = "Hold for infrastructure retry"
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")


@dataclass(frozen=True)
class Lane:
    """One monitored workflow and the incident issue that tracks it."""

    workflow: str
    title: str
    marker: str
    run_tag: str
    query: str
    failing: str
    recovered: str
    closes: str
    events: frozenset[str] | None = None
    branch: str | None = None
    hold_step: str | None = None


DISPATCH = Lane(
    workflow=WORKFLOW,
    title=ISSUE_TITLE,
    marker=ISSUE_MARKER,
    run_tag="dispatch-lane-run",
    query="event=workflow_dispatch",
    failing="server-dispatched evaluations are failing.",
    recovered="A server-dispatched evaluation succeeded again",
    closes="This issue closes itself when a server-dispatched run succeeds.",
    hold_step=HOLD_STEP,
)
TOOLCHAIN_DRIFT = Lane(
    workflow="toolchain-selector-drift.yml",
    title="[monitor] LeanEval toolchain selector drift",
    marker="<!-- lean-eval-toolchain-selector-drift-alert -->",
    run_tag="toolchain-drift-run",
    query="branch=main",
    failing=("the shared toolchain request vectors no longer match the selector on "
             "lean-eval `main`, so intake may refuse submissions that evaluation would "
             "accept. Set `SOURCE_TOOLCHAIN_CHECK_MODE` to `log_only` until the mirror "
             "and its vectors are updated (see README.md)."),
    recovered="The toolchain selector drift check passed again",
    closes="This issue closes itself when a scheduled or manually dispatched drift run on `main` succeeds.",
    events=frozenset({"schedule", "workflow_dispatch"}),
    branch="main",
)
LANES = {"dispatch": DISPATCH, "toolchain-drift": TOOLCHAIN_DRIFT}


def gh(args: list[str]) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def run_marker(run_id: int, attempt: int, lane: Lane = DISPATCH) -> str:
    return f"<!-- {lane.run_tag}:{run_id}:{attempt} -->"


def run_url(repository: str, run_id: int, attempt: int) -> str:
    return f"https://github.com/{repository}/actions/runs/{run_id}/attempts/{attempt}"


def recent_dispatch_runs(repository: str, lane: Lane = DISPATCH) -> list[dict]:
    """Completed runs of the lane, newest first, as its authoritative history."""
    document = json.loads(gh([
        "api", f"repos/{repository}/actions/workflows/{lane.workflow}/runs"
        f"?{lane.query}&status=completed&per_page={RECENT_RUNS}",
    ]))
    runs = [
        {"id": int(run["id"]), "attempt": int(run.get("run_attempt") or 1),
         "conclusion": run.get("conclusion"), "started": run.get("run_started_at") or ""}
        for run in document.get("workflow_runs", [])
        if (lane.events is None or run.get("event") in lane.events)
        and (lane.branch is None or run.get("head_branch") == lane.branch)
    ]
    runs.sort(key=lambda run: (run["started"], run["id"]), reverse=True)
    return runs


def attempt_jobs(repository: str, run_id: int, attempt: int) -> list[dict] | None:
    try:
        return json.loads(gh([
            "api", f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100",
        ])).get("jobs", [])
    except (subprocess.CalledProcessError, ValueError, AttributeError):
        return None


def held(jobs: list[dict] | None, lane: Lane = DISPATCH) -> bool:
    """The attempt stopped at the infrastructure hold; unknown jobs count as a failure."""
    if lane.hold_step is None:
        return False
    return any(
        job.get("name") == "evaluate" and any(
            step.get("name") == lane.hold_step and step.get("conclusion") == "failure"
            for step in job.get("steps") or [])
        for job in jobs or [])


def failed_steps(repository: str, run_id: int, attempt: int, jobs: list[dict] | None = None) -> str:
    """Best-effort job and step names for the issue text; never blocks the alert."""
    if jobs is None:
        jobs = attempt_jobs(repository, run_id, attempt)
    if jobs is None:
        return "job details unavailable"
    lines: list[str] = []
    for job in jobs:
        if job.get("conclusion") not in {"failure", "timed_out"}:
            continue
        steps = [str(step["name"]) for step in job.get("steps", [])
                 if step.get("conclusion") in {"failure", "timed_out"}]
        detail = ", ".join(f"`{s}`" for s in steps) or job.get("conclusion", "failed")
        lines.append(f"`{job['name']}`: {detail}")
    return "; ".join(lines) or "no failed job recorded"


def open_incidents(repository: str, lane: Lane = DISPATCH) -> list[dict]:
    """Open issues this script owns: bot-authored, exact title, body marker, not a PR."""
    issues = json.loads(gh([
        "api", "--paginate", "--slurp", f"repos/{repository}/issues?state=open&creator={BOT_LOGIN}&per_page=100",
    ]))
    owned = [
        issue for page in issues for issue in page
        if "pull_request" not in issue
        and issue.get("title") == lane.title
        and lane.marker in (issue.get("body") or "")
        and (issue.get("user") or {}).get("login") == BOT_LOGIN
    ]
    owned.sort(key=lambda issue: int(issue["number"]))
    return owned


def recorded_markers(repository: str, issue: dict, lane: Lane = DISPATCH) -> set[str]:
    comments = json.loads(gh([
        "api", "--paginate", "--slurp", f"repos/{repository}/issues/{issue['number']}/comments?per_page=100",
    ]))
    text = [issue.get("body") or ""]
    text.extend(
        comment.get("body") or "" for page in comments for comment in page
        if (comment.get("user") or {}).get("login") == BOT_LOGIN
    )
    pattern = rf"<!-- {re.escape(lane.run_tag)}:[0-9]+:[0-9]+ -->"
    return set(re.findall(pattern, "\n".join(text)))


def failure_line(repository: str, run: dict, lane: Lane = DISPATCH) -> str:
    detail = failed_steps(repository, run["id"], run["attempt"], run.get("jobs"))
    return (f"{run_marker(run['id'], run['attempt'], lane)}\n"
            f"- {run_url(repository, run['id'], run['attempt'])} ({detail})")


def reconcile(repository: str, owner: str, lane: Lane = DISPATCH) -> str:
    runs = []
    for run in recent_dispatch_runs(repository, lane):
        if run["conclusion"] in {"failure", "timed_out"}:
            run["jobs"] = attempt_jobs(repository, run["id"], run["attempt"])
            if held(run["jobs"], lane):
                continue
        runs.append(run)
        if run["conclusion"] == "success":
            break
    if not runs:
        return "no_dispatch_runs"
    latest = runs[0]
    incidents = open_incidents(repository, lane)
    if latest["conclusion"] == "success":
        for issue in incidents:
            gh(["issue", "close", str(issue["number"]), "--repo", repository,
                "--comment", f"{run_marker(latest['id'], latest['attempt'], lane)}\n{lane.recovered}: "
                             f"{run_url(repository, latest['id'], latest['attempt'])}"])
        return "closed" if incidents else "healthy"
    failing: list[dict] = []
    for run in runs:
        if run["conclusion"] == "success":
            break
        if run["conclusion"] in {"failure", "timed_out"}:
            failing.append(run)
    if not failing:
        return f"latest_{latest['conclusion']}"
    if not incidents:
        body = "\n".join([
            lane.marker,
            f"{owner} {lane.failing}",
            lane.closes,
            "",
            "Failed runs:",
            *(failure_line(repository, run, lane) for run in failing),
        ])
        gh(["issue", "create", "--repo", repository, "--title", lane.title, "--body", body])
        return "opened"
    canonical, *duplicates = incidents
    for issue in duplicates:
        gh(["issue", "close", str(issue["number"]), "--repo", repository,
            "--comment", f"Duplicate of #{canonical['number']}."])
    recorded = recorded_markers(repository, canonical, lane)
    added = 0
    for run in failing:
        if run_marker(run["id"], run["attempt"], lane) in recorded:
            continue
        gh(["issue", "comment", str(canonical["number"]), "--repo", repository,
            "--body", failure_line(repository, run, lane)])
        added += 1
    return f"recorded_{added}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--owner", default="@kim-em")
    parser.add_argument("--lane", choices=sorted(LANES), default="dispatch")
    args = parser.parse_args(argv)
    if REPOSITORY.fullmatch(args.repository) is None:
        print("repository is not canonical", file=sys.stderr)
        return 2
    print(reconcile(args.repository, args.owner, LANES[args.lane]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
