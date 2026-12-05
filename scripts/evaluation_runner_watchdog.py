#!/usr/bin/env python3
"""Keep submission evaluations moving when the BAIF runners fail or disappear.

Run every few minutes by `.github/workflows/evaluation-runner-watchdog.yml`.
It reads only GitHub Actions metadata (runs, jobs, annotations, runners); no
submission content. Each tick:

1. Reports BAIF runner availability (when a runner-admin token is configured)
   and the age of every evaluation job queued on a BAIF label.
2. Health: BAIF is unhealthy when a standard attempt has been queued on it
   for more than 15 minutes, or when no BAIF runner is online at all. Under
   `EVALUATE_RUNNER_POOL=baif` the watchdog then sets the variable to
   `baif-degraded` (standard attempts on GitHub-hosted runners, large attempts
   held). Under `baif-degraded` it sets `baif` again once a standard BAIF
   runner is online and idle, so saturation overflows to GitHub-hosted runners
   until a slot frees. Any other value is a human decision and is never
   changed.
3. Standard attempts queued on BAIF that the current pool no longer routes
   there are cancelled and re-run, which re-reads the variable. Large
   attempts queued for more than 2 hours with no large runner online, or for
   more than 20 hours (GitHub drops jobs queued for 24 hours), are cancelled
   and held for an operator.
4. A run whose final attempt was held or lost its runner records nothing in
   State and fails at "Hold for infrastructure retry". The watchdog re-runs
   that attempt's `runner_pool` job (and with it the attempt and every later
   job of the same run) once the pool serves the tier, at most until the run
   reaches attempt 3, and only while the run's 7-day archive artifacts last;
   older held runs are reported as needing a fresh dispatch.
   Re-running the same run keeps the submission identity, so State's
   first-evaluation-wins rule and Result deduplication apply unchanged.
5. Keeps one bot-owned incident issue open while the pool is degraded or a
   run needs an operator, records each flip and each held run in it once,
   and closes it when neither holds.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from typing import Any, Callable

try:
    from .evaluate_runner_pool import BAIF_LABELS, VARIABLE, serves
except ImportError:
    from evaluate_runner_pool import BAIF_LABELS, VARIABLE, serves

WORKFLOW = "submission.yml"
ISSUE_TITLE = "[monitor] LeanEval evaluation runner pool"
ISSUE_MARKER = "<!-- lean-eval-runner-pool-watchdog -->"
BOT_LOGIN = "github-actions[bot]"
BOT_CANCEL = "The run was canceled by @github-actions[bot]."
HOLD_STEP = "Hold for infrastructure retry"
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")

STANDARD_QUEUE_LIMIT = dt.timedelta(minutes=15)
LARGE_QUEUE_LIMIT = dt.timedelta(hours=2)
LARGE_QUEUE_HARD_LIMIT = dt.timedelta(hours=20)
# Original attempt plus two infrastructure retries.
MAX_RUN_ATTEMPTS = 3
# submission-archive-completion is kept for 7 days; a later re-run cannot record.
RERUN_WINDOW = dt.timedelta(days=6)
# Held runs stay visible a little past the re-run window.
REPORT_WINDOW = dt.timedelta(days=8)
CANCEL_WAIT_SECONDS = 150


def parse_time(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def attempt_job(jobs: list[dict], tier: str, job: str) -> dict | None:
    return next((item for item in jobs if item.get("name") == f"evaluate_{tier} / {job}"), None)


def baif_tier(job: dict) -> str | None:
    for label in job.get("labels") or []:
        if label in BAIF_LABELS:
            return BAIF_LABELS[label]
    return None


@dataclasses.dataclass
class Run:
    id: int
    attempt: int
    status: str
    conclusion: str | None
    created_at: dt.datetime
    url: str
    jobs: list[dict]
    cancelled_by_watchdog: bool = False


@dataclasses.dataclass
class Plan:
    pool: str
    set_pool: str | None = None
    flip_needed: str | None = None
    cancel: list[tuple[int, str]] = dataclasses.field(default_factory=list)
    reroute: list[tuple[int, int, str]] = dataclasses.field(default_factory=list)
    rerun: list[tuple[int, int, str]] = dataclasses.field(default_factory=list)
    operator: list[tuple[int, int, str, str]] = dataclasses.field(default_factory=list)
    queued: list[tuple[int, str, int]] = dataclasses.field(default_factory=list)
    runners: dict[str, dict[str, int]] | None = None
    health: str = "unknown"


def runner_counts(runners: list[dict] | None) -> dict[str, dict[str, int]] | None:
    if runners is None:
        return None
    counts = {label: {"online": 0, "busy": 0} for label in BAIF_LABELS}
    for runner in runners:
        names = {label.get("name") for label in runner.get("labels") or []}
        for label in BAIF_LABELS:
            if label in names and runner.get("status") == "online":
                counts[label]["online"] += 1
                counts[label]["busy"] += bool(runner.get("busy"))
    return counts


def held_tier(run: Run) -> str | None:
    """The tier whose attempt must be re-run, if this run is held for infrastructure."""
    if run.status != "completed":
        return None
    if run.conclusion == "failure":
        normalizer = next((job for job in run.jobs if job.get("name") == "evaluate"), None)
        steps = (normalizer or {}).get("steps") or []
        if not any(step.get("name") == HOLD_STEP and step.get("conclusion") == "failure"
                   for step in steps):
            return None
        large = attempt_job(run.jobs, "large", "runner_pool")
        return "large" if large and large.get("conclusion") not in {None, "skipped"} else "standard"
    if run.conclusion == "cancelled" and run.cancelled_by_watchdog:
        for job in run.jobs:
            tier = baif_tier(job)
            if tier and job.get("name") == f"evaluate_{tier} / evaluate" \
                    and job.get("conclusion") == "cancelled":
                return tier
    return None


def plan(now: dt.datetime, pool: str, runs: list[Run], runners: list[dict] | None,
         can_set_pool: bool) -> Plan:
    result = Plan(pool=pool, runners=runner_counts(runners))
    queued: list[tuple[Run, dict, str, dt.timedelta]] = []
    for run in runs:
        if run.status == "completed":
            continue
        for job in run.jobs:
            tier = baif_tier(job)
            if tier and job.get("status") == "queued" and job.get("name") == f"evaluate_{tier} / evaluate":
                age = now - parse_time(job["created_at"])
                queued.append((run, job, tier, age))
                result.queued.append((run.id, tier, int(age.total_seconds() // 60)))

    counts = result.runners
    online = None if counts is None else sum(value["online"] for value in counts.values())
    stuck = any(tier == "standard" and age > STANDARD_QUEUE_LIMIT for _, _, tier, age in queued)
    reasons = []
    if stuck:
        reasons.append("a standard attempt has waited more than 15 minutes for a BAIF runner")
    if online == 0:
        reasons.append("no BAIF runner is online")
    result.health = "unhealthy: " + "; ".join(reasons) if reasons else (
        "healthy" if online else "unknown (no runner-admin token)")

    effective = pool
    if pool == "baif" and reasons:
        if can_set_pool:
            result.set_pool = effective = "baif-degraded"
        else:
            result.flip_needed = "; ".join(reasons)
    elif pool == "baif-degraded" and counts is not None and \
            counts["lean-eval-baif-standard"]["online"] > counts["lean-eval-baif-standard"]["busy"]:
        if can_set_pool:
            result.set_pool = effective = "baif"
    result.pool = effective

    large_online = None if counts is None else counts["lean-eval-baif-large"]["online"]
    for run, _job, tier, age in queued:
        # Large attempts keep waiting for BAIF while the pool is only degraded.
        waits = {"baif"} if tier == "standard" else {"baif", "baif-degraded"}
        if effective not in waits:
            if serves(effective, tier) and run.attempt < MAX_RUN_ATTEMPTS:
                result.reroute.append((run.id, run.attempt, tier))
            else:
                result.cancel.append((run.id, tier))
        elif tier == "large" and (age > LARGE_QUEUE_HARD_LIMIT
                                  or (age > LARGE_QUEUE_LIMIT and not large_online)):
            result.cancel.append((run.id, tier))

    cancelled_now = {item[0] for item in [*result.cancel, *result.reroute]}
    for run in runs:
        if run.id in cancelled_now:
            continue
        tier = held_tier(run)
        if tier is None:
            continue
        if now - run.created_at > RERUN_WINDOW:
            reason = "its archive artifacts expire; it needs a fresh dispatch"
        elif run.conclusion == "cancelled" and tier == "large" and effective in {"baif", "baif-degraded"}:
            reason = "large attempt cancelled after waiting for a BAIF runner"
        elif not serves(effective, tier):
            reason = f"{VARIABLE}={effective or 'unset'} does not serve {tier} attempts"
        elif run.attempt >= MAX_RUN_ATTEMPTS:
            reason = "infrastructure retries exhausted"
        else:
            result.rerun.append((run.id, run.attempt, tier))
            continue
        result.operator.append((run.id, run.attempt, tier, reason))
    return result


class GitHub:
    def __init__(self, repository: str, admin_token: str | None,
                 runner: Callable[..., subprocess.CompletedProcess] = subprocess.run):
        self.repository = repository
        self.admin_token = admin_token or None
        self.runner = runner

    def gh(self, args: list[str], admin: bool = False) -> str:
        env = dict(os.environ)
        if admin:
            env["GH_TOKEN"] = self.admin_token or ""
        return self.runner(["gh", *args], check=True, capture_output=True, text=True, env=env).stdout

    def api(self, path: str, admin: bool = False) -> Any:
        return json.loads(self.gh(["api", path], admin=admin) or "null")

    def runs(self, since: dt.datetime) -> list[Run]:
        created = since.strftime("%Y-%m-%dT%H:%M:%SZ")
        seen: dict[int, dict] = {}
        for status in ("queued", "in_progress", "waiting", "failure", "cancelled"):
            page = 1
            while True:
                document = self.api(
                    f"repos/{self.repository}/actions/workflows/{WORKFLOW}/runs"
                    f"?event=workflow_dispatch&status={status}&created=%3E%3D{created}"
                    f"&per_page=100&page={page}")
                items = document.get("workflow_runs", [])
                for item in items:
                    seen[int(item["id"])] = item
                if len(items) < 100 or page >= 5:
                    break
                page += 1
        runs = []
        for item in seen.values():
            jobs = self.api(f"repos/{self.repository}/actions/runs/{item['id']}/jobs?per_page=100")
            run = Run(id=int(item["id"]), attempt=int(item.get("run_attempt") or 1),
                      status=item["status"], conclusion=item.get("conclusion"),
                      created_at=parse_time(item["created_at"]), url=item["html_url"],
                      jobs=jobs.get("jobs", []))
            if run.status == "completed" and run.conclusion == "cancelled":
                run.cancelled_by_watchdog = any(
                    BOT_CANCEL in self.annotations(job["id"]) for job in run.jobs
                    if baif_tier(job) and job.get("conclusion") == "cancelled")
            runs.append(run)
        return runs

    def annotations(self, job_id: int) -> list[str]:
        return [item.get("message", "") for item in
                self.api(f"repos/{self.repository}/check-runs/{job_id}/annotations") or []]

    def runners(self) -> list[dict] | None:
        if not self.admin_token:
            return None
        try:
            document = self.api(f"repos/{self.repository}/actions/runners?per_page=100", admin=True)
        except subprocess.CalledProcessError:
            return None
        return document.get("runners", [])

    def set_pool(self, value: str) -> None:
        self.gh(["api", "-X", "PATCH", f"repos/{self.repository}/actions/variables/{VARIABLE}",
                 "-f", f"name={VARIABLE}", "-f", f"value={value}"], admin=True)

    def cancel(self, run_id: int) -> None:
        self.gh(["api", "-X", "POST", f"repos/{self.repository}/actions/runs/{run_id}/cancel"])

    def wait_completed(self, run_id: int, sleep: Callable[[float], None] = time.sleep) -> dict | None:
        deadline = time.monotonic() + CANCEL_WAIT_SECONDS
        while time.monotonic() < deadline:
            run = self.api(f"repos/{self.repository}/actions/runs/{run_id}")
            if run.get("status") == "completed":
                return run
            sleep(10)
        return None

    def rerun_attempt(self, run_id: int, tier: str) -> bool:
        jobs = self.api(f"repos/{self.repository}/actions/runs/{run_id}/jobs?per_page=100")
        job = attempt_job(jobs.get("jobs", []), tier, "runner_pool")
        if job is None:
            return False
        self.gh(["api", "-X", "POST", f"repos/{self.repository}/actions/jobs/{job['id']}/rerun"])
        return True

    def incidents(self) -> list[dict]:
        pages = json.loads(self.gh([
            "api", "--paginate", "--slurp",
            f"repos/{self.repository}/issues?state=open&creator={BOT_LOGIN}&per_page=100"]))
        owned = [issue for page in pages for issue in page
                 if "pull_request" not in issue and issue.get("title") == ISSUE_TITLE
                 and ISSUE_MARKER in (issue.get("body") or "")]
        return sorted(owned, key=lambda issue: int(issue["number"]))

    def recorded(self, issue: dict) -> str:
        pages = json.loads(self.gh([
            "api", "--paginate", "--slurp",
            f"repos/{self.repository}/issues/{issue['number']}/comments?per_page=100"]))
        return "\n".join([issue.get("body") or "", *(
            comment.get("body") or "" for page in pages for comment in page
            if (comment.get("user") or {}).get("login") == BOT_LOGIN)])


def run_url(repository: str, run_id: int) -> str:
    return f"https://github.com/{repository}/actions/runs/{run_id}"


def events(repository: str, result: Plan, original_pool: str) -> list[tuple[str, str]]:
    """Incident entries as (marker, text); each marker is posted at most once per issue."""
    entries = []
    if result.set_pool:
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        entries.append((f"<!-- pool:{result.set_pool}:{stamp} -->",
                        f"Set `{VARIABLE}` from `{original_pool}` to `{result.set_pool}` "
                        f"({result.health})."))
    if result.flip_needed:
        entries.append(("<!-- pool:flip-needed -->",
                        f"BAIF is unhealthy ({result.flip_needed}), but no runner-admin token is "
                        f"configured, so `{VARIABLE}` stays `baif`. Set it to `github` to send "
                        "standard attempts to GitHub-hosted runners."))
    for run_id, attempt, tier, reason in result.operator:
        entries.append((f"<!-- operator:{run_id}:{attempt} -->",
                        f"Needs an operator: {run_url(repository, run_id)} ({tier}, attempt "
                        f"{attempt}): {reason}. Re-run its `evaluate_{tier} / runner_pool` job "
                        "when a runner pool can serve it."))
    return entries


def reconcile_incident(github: GitHub, result: Plan, original_pool: str, owner: str) -> str:
    entries = events(github.repository, result, original_pool)
    open_needed = result.pool == "baif-degraded" or bool(result.flip_needed) or bool(result.operator)
    incidents = github.incidents()
    if not open_needed:
        for issue in incidents:
            text = "BAIF runners are serving evaluations again and no run needs an operator."
            if result.set_pool:
                text = f"Set `{VARIABLE}` back to `{result.set_pool}`. " + text
            github.gh(["issue", "close", str(issue["number"]), "--repo", github.repository,
                       "--comment", text])
        return "closed" if incidents else "healthy"
    if not incidents:
        body = "\n".join([ISSUE_MARKER, f"{owner} evaluation runner pool needs attention.",
                          "This issue closes itself when the pool is healthy and no run is held.",
                          "", *(f"{marker}\n- {text}" for marker, text in entries)])
        github.gh(["issue", "create", "--repo", github.repository, "--title", ISSUE_TITLE,
                   "--body", body])
        return "opened"
    canonical, *duplicates = incidents
    for issue in duplicates:
        github.gh(["issue", "close", str(issue["number"]), "--repo", github.repository,
                   "--comment", f"Duplicate of #{canonical['number']}."])
    recorded = github.recorded(canonical)
    added = 0
    for marker, text in entries:
        if marker not in recorded:
            github.gh(["issue", "comment", str(canonical["number"]), "--repo",
                       github.repository, "--body", f"{marker}\n{text}"])
            added += 1
    return f"recorded_{added}"


def summary(repository: str, original_pool: str, result: Plan, outcomes: list[str]) -> str:
    lines = ["### Evaluation runner pool", "",
             f"`{VARIABLE}`: `{original_pool or 'unset'}`"
             + (f" -> `{result.set_pool}`" if result.set_pool else ""),
             f"BAIF health: {result.health}", ""]
    if result.runners is None:
        lines.append("BAIF runners: unknown (no runner-admin token configured)")
    else:
        for label, value in result.runners.items():
            lines.append(f"- `{label}`: {value['online']} online, {value['busy']} busy")
    lines += ["", "Queued on BAIF:" if result.queued else "Nothing queued on BAIF."]
    lines += [f"- {run_url(repository, run_id)} {tier}, {minutes} min" for run_id, tier, minutes in result.queued]
    if outcomes:
        lines += ["", "Actions:", *(f"- {item}" for item in outcomes)]
    return "\n".join(lines) + "\n"


def execute(github: GitHub, result: Plan, original_pool: str, owner: str,
            sleep: Callable[[float], None] = time.sleep) -> list[str]:
    outcomes = []
    if result.set_pool:
        github.set_pool(result.set_pool)
        outcomes.append(f"set {VARIABLE}={result.set_pool}")
    for run_id, attempt, tier in result.reroute:
        github.cancel(run_id)
        completed = github.wait_completed(run_id, sleep)
        if completed is None:
            outcomes.append(f"cancelled {run_id}; re-run on a later tick")
        elif int(completed.get("run_attempt") or attempt) != attempt:
            outcomes.append(f"cancelled {run_id}; it was re-run meanwhile")
        else:
            github.rerun_attempt(run_id, tier)
            outcomes.append(f"rerouted {tier} attempt of {run_id}")
    for run_id, tier in result.cancel:
        github.cancel(run_id)
        outcomes.append(f"cancelled queued {tier} attempt of {run_id}")
    for run_id, _attempt, tier in result.rerun:
        if github.rerun_attempt(run_id, tier):
            outcomes.append(f"re-ran {tier} attempt of {run_id}")
    outcomes.append("incident " + reconcile_incident(github, result, original_pool, owner))
    return outcomes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--pool", default="")
    parser.add_argument("--owner", default="@kim-em")
    parser.add_argument("--summary", help="append a Markdown report to this file")
    args = parser.parse_args(argv)
    if REPOSITORY.fullmatch(args.repository) is None:
        print("repository is not canonical", file=sys.stderr)
        return 2
    admin_token = os.environ.get("RUNNER_ADMIN_TOKEN") or None
    github = GitHub(args.repository, admin_token)
    now = dt.datetime.now(dt.timezone.utc)
    runs = github.runs(now - REPORT_WINDOW)
    result = plan(now, args.pool, runs, github.runners(), admin_token is not None)
    outcomes = execute(github, result, args.pool, args.owner)
    report = summary(args.repository, args.pool, result, outcomes)
    print(report)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as stream:
            stream.write(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
