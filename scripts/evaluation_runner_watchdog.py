#!/usr/bin/env python3
"""Keep submission evaluations moving when the BAIF runners fail or disappear.

Run every few minutes by `.github/workflows/evaluation-runner-watchdog.yml`.
It reads only GitHub Actions metadata (runs, jobs, annotations, runners); no
submission content. Each tick:

1. Reports BAIF runner availability (when a runner-admin token is configured)
   and the age of every evaluation job queued on a BAIF label.
2. Health: BAIF is unhealthy when no standard BAIF runner is online, when a
   standard attempt has been queued on it for more than 15 minutes while a
   standard BAIF runner is online and idle (jobs are not being picked up), or
   when a standard attempt has been queued for longer than a standard
   evaluation may run and some busy standard runner is not running an
   evaluation started within that time (a slot is stuck). Every standard
   runner busy with evaluations is saturation, not an outage: attempts keep
   waiting for BAIF, whose runners have the memory large evaluations need.
   Without runner data the watchdog cannot tell the two apart and treats a
   15-minute queue as unhealthy. Under `EVALUATE_RUNNER_POOL=baif` an
   unhealthy BAIF makes the watchdog set the variable to `baif-degraded`
   (standard attempts on GitHub-hosted runners, large attempts held) once a
   second look a minute later agrees, since a slot between two jobs briefly
   looks idle. The second look re-reads only the variable, the runners and
   the long-queued jobs, and stops the tick if the variable changed. Under
   `baif-degraded` it sets `baif` again once BAIF is healthy, a standard BAIF
   runner is idle, and the variable has not changed for 30 minutes.
   Values compare case-insensitively, as GitHub expressions do. Any value other
   than `baif` and `baif-degraded` is a human decision and is never changed,
   and the variable is re-read just before writing it so that a concurrent
   human change wins.
3. Attempts queued on BAIF that the current pool no longer routes there are
   cancelled and re-run, which re-reads the variable. Large attempts queued for
   more than 2 hours while the large runner is known not to be busy, or for
   more than 20 hours
   (GitHub drops jobs queued for 24 hours), are cancelled and held for an
   operator. Every cancel and re-run first re-checks that the run is still at
   the planned attempt and state, and targets the planned job.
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
   and closes it when neither holds. A later incident reopens the newest
   closed issue instead of opening another, and the owner is mentioned at
   most once every 12 hours.

API budget. `GITHUB_TOKEN` allows about 1000 requests an hour per repository,
shared with every Submission run. So:
- Actions reads use the App installation token when the App has
  Actions: read, falling back to `GITHUB_TOKEN`; writes always use
  `GITHUB_TOKEN`, whose cancel annotation identifies the watchdog.
- The jobs of an unfinished run are read only if the run could be queued on
  BAIF: when the pool is `baif`, or the run's attempt started before the pool
  last changed. Otherwise every evaluation the attempt queues saw the current
  non-BAIF value.
- Completed runs are examined every tick only while recently updated. A full
  scan of the last 14 days runs when the newest `watchdog-full-scan` artifact
  is at least 30 minutes old (and on manual dispatch); the workflow uploads
  that artifact after each full scan, so a late or skipped cron tick delays
  the next full scan by at most one tick. Only a full scan may close the
  incident.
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
# Standard evaluations stop after 360 minutes (BAIF slots enforce 370 from job
# start); a slot busy for longer than this without a fresh evaluation is stuck.
STANDARD_RUN_LIMIT = dt.timedelta(minutes=390)
# Delay before re-observing a planned degradation.
CONFIRM_SECONDS = 60
LARGE_QUEUE_LIMIT = dt.timedelta(hours=2)
LARGE_QUEUE_HARD_LIMIT = dt.timedelta(hours=20)
# Original attempt plus two infrastructure retries.
MAX_RUN_ATTEMPTS = 3
# submission-archive-completion is kept for 7 days; a later re-run cannot record.
RERUN_WINDOW = dt.timedelta(days=6)
# Held runs stay visible for a week past the re-run window.
REPORT_WINDOW = dt.timedelta(days=14)
# Completed runs updated this recently are examined on every tick.
RECENT = dt.timedelta(minutes=20)
RECOVERY_COOLDOWN = dt.timedelta(minutes=30)
FULL_SCAN_INTERVAL = dt.timedelta(minutes=30)
FULL_SCAN_ARTIFACT = "watchdog-full-scan"
MENTION_INTERVAL = dt.timedelta(hours=12)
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


@dataclasses.dataclass(frozen=True)
class Action:
    """A mutation planned against one run, valid only at the observed attempt."""
    run_id: int
    attempt: int
    tier: str
    # The `runner_pool` job to re-run, and the queued `evaluate` job if any.
    runner_pool_job: int | None
    evaluate_job: int | None = None


@dataclasses.dataclass
class Plan:
    pool: str
    set_pool: str | None = None
    flip_needed: str | None = None
    cancel: list[Action] = dataclasses.field(default_factory=list)
    reroute: list[Action] = dataclasses.field(default_factory=list)
    rerun: list[Action] = dataclasses.field(default_factory=list)
    operator: list[tuple[int, int, str, str]] = dataclasses.field(default_factory=list)
    queued: list[tuple[int, str, int]] = dataclasses.field(default_factory=list)
    runners: dict[str, dict[str, int]] | None = None
    health: str = "unknown"
    complete: bool = True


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


def action(run: Run, tier: str, evaluate_job: dict | None = None) -> Action:
    runner_pool = attempt_job(run.jobs, tier, "runner_pool")
    return Action(run.id, run.attempt, tier, runner_pool and int(runner_pool["id"]),
                  evaluate_job and int(evaluate_job["id"]))


def plan(now: dt.datetime, pool: str, runs: list[Run], runners: list[dict] | None,
         can_set_pool: bool, pool_updated_at: dt.datetime | None = None,
         complete: bool = True) -> Plan:
    # GitHub expressions compare strings case-insensitively.
    pool = pool.lower()
    result = Plan(pool=pool, runners=runner_counts(runners), complete=complete)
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
    standard = None if counts is None else counts["lean-eval-baif-standard"]
    wait = max((age for _, _, tier, age in queued if tier == "standard"), default=None)
    waiting = wait is not None and wait > STANDARD_QUEUE_LIMIT
    # Standard evaluations running on BAIF that started within their time
    # limit; each accounts for one busy slot. Under `baif` the jobs of every
    # unfinished run are read.
    fresh = sum(1 for run in runs if run.status != "completed" for job in run.jobs
                if baif_tier(job) == "standard" and job.get("status") == "in_progress"
                and job.get("name") == "evaluate_standard / evaluate" and job.get("started_at")
                and now - parse_time(job["started_at"]) <= STANDARD_RUN_LIMIT)
    reasons = []
    saturated = None
    if standard is None:
        if waiting:
            reasons.append("a standard attempt has waited more than 15 minutes for a BAIF runner")
    elif standard["online"] == 0:
        reasons.append("no standard BAIF runner is online")
    elif wait is not None and wait > STANDARD_RUN_LIMIT and fresh < standard["busy"]:
        reasons.append(f"a standard attempt has waited {int(wait.total_seconds() // 60)} minutes "
                       "and a busy standard BAIF runner has no evaluation started within the "
                       "standard time limit")
    elif waiting and standard["online"] > standard["busy"]:
        reasons.append("a standard attempt has waited more than 15 minutes while a standard "
                       "BAIF runner is idle")
    elif waiting:
        saturated = (f"all {standard['online']} standard BAIF runners are busy and a standard "
                     f"attempt has queued {int(wait.total_seconds() // 60)} minutes")
    if reasons:
        result.health = "unhealthy: " + "; ".join(reasons)
    elif saturated:
        result.health = "saturated: " + saturated
    else:
        result.health = "healthy" if standard is not None else "unknown (no runner-admin token)"

    effective = pool
    if pool == "baif" and reasons:
        if can_set_pool:
            result.set_pool = effective = "baif-degraded"
        else:
            result.flip_needed = "; ".join(reasons)
    elif (pool == "baif-degraded" and can_set_pool and not reasons and counts is not None
          and counts["lean-eval-baif-standard"]["online"] > counts["lean-eval-baif-standard"]["busy"]
          and pool_updated_at is not None and now - pool_updated_at >= RECOVERY_COOLDOWN):
        result.set_pool = effective = "baif"
    result.pool = effective

    # A busy large slot is a legitimate queue (jobs run up to 24 hours); an
    # idle or missing one that has not taken the job in 2 hours is not.
    # Without runner data only the hard limit applies.
    large_busy = counts is None or counts["lean-eval-baif-large"]["busy"] > 0
    for run, job, tier, age in queued:
        # Large attempts keep waiting for BAIF while the pool is only degraded.
        waits = {"baif"} if tier == "standard" else {"baif", "baif-degraded"}
        if effective not in waits:
            if serves(effective, tier) and run.attempt < MAX_RUN_ATTEMPTS:
                result.reroute.append(action(run, tier, job))
            else:
                result.cancel.append(action(run, tier, job))
        elif tier == "large" and (age > LARGE_QUEUE_HARD_LIMIT
                                  or (age > LARGE_QUEUE_LIMIT and not large_busy)):
            result.cancel.append(action(run, tier, job))

    cancelled_now = {item.run_id for item in [*result.cancel, *result.reroute]}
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
        elif attempt_job(run.jobs, tier, "runner_pool") is None:
            reason = "its runner_pool job was not found"
        else:
            result.rerun.append(action(run, tier))
            continue
        result.operator.append((run.id, run.attempt, tier, reason))
    return result


class GitHub:
    def __init__(self, repository: str, admin_token: str | None,
                 runner: Callable[..., subprocess.CompletedProcess] = subprocess.run):
        self.repository = repository
        self.admin_token = admin_token or None
        # Actions reads go to the App's own rate limit while it can serve them.
        self.read_token = self.admin_token
        self.runner = runner

    def gh(self, args: list[str], admin: bool = False, token: str | None = None) -> str:
        env = dict(os.environ)
        if admin:
            env["GH_TOKEN"] = self.admin_token or ""
        elif token:
            env["GH_TOKEN"] = token
        return self.runner(["gh", *args], check=True, capture_output=True, text=True, env=env).stdout

    def api(self, path: str, admin: bool = False) -> Any:
        """A read; Actions reads prefer the App token and fall back to GITHUB_TOKEN."""
        if not admin and self.read_token:
            try:
                return json.loads(self.gh(["api", path], token=self.read_token) or "null")
            except subprocess.CalledProcessError:
                # Most likely the App lacks Actions: read; stop trying it.
                self.read_token = None
        return json.loads(self.gh(["api", path], admin=admin) or "null")

    def full_scan_due(self, now: dt.datetime) -> bool:
        try:
            document = self.api(f"repos/{self.repository}/actions/artifacts"
                                f"?name={FULL_SCAN_ARTIFACT}&per_page=100")
        except subprocess.CalledProcessError:
            return True
        times = [parse_time(item["created_at"]) for item in document.get("artifacts", [])
                 if item.get("created_at")]
        return not times or now - max(times) >= FULL_SCAN_INTERVAL

    def runs(self, since: dt.datetime, now: dt.datetime, full: bool,
             baif_cutoff: dt.datetime | None = None) -> list[Run]:
        """Recent Submission runs with their jobs.

        `baif_cutoff`: when set, an unfinished run whose attempt started after
        it cannot be queued on BAIF, so its jobs are not read.
        """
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
            if item["status"] == "completed" and not full and \
                    now - parse_time(item.get("updated_at") or item["created_at"]) > RECENT:
                continue
            started = parse_time(item.get("run_started_at") or item["created_at"])
            if item["status"] != "completed" and baif_cutoff is not None and started > baif_cutoff:
                continue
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
        # A Checks endpoint: the App has no Checks permission, so this read
        # stays on GITHUB_TOKEN and cannot disable the App's Actions reads.
        return [item.get("message", "") for item in json.loads(self.gh(
            ["api", f"repos/{self.repository}/check-runs/{job_id}/annotations"]) or "[]") or []]

    def refresh_queued(self, runs: list[Run], now: dt.datetime) -> None:
        """Re-read the status of standard jobs queued on BAIF past the 15-minute limit."""
        for run in runs:
            for job in run.jobs:
                if baif_tier(job) == "standard" and job.get("status") == "queued" \
                        and job.get("name") == "evaluate_standard / evaluate" \
                        and now - parse_time(job["created_at"]) > STANDARD_QUEUE_LIMIT:
                    fresh = self.api(f"repos/{self.repository}/actions/jobs/{job['id']}")
                    job.update(status=fresh.get("status"), started_at=fresh.get("started_at"))

    def runners(self) -> list[dict] | None:
        if not self.admin_token:
            return None
        try:
            document = self.api(f"repos/{self.repository}/actions/runners?per_page=100", admin=True)
        except subprocess.CalledProcessError:
            return None
        return document.get("runners", [])

    def pool_state(self) -> tuple[str, dt.datetime | None] | None:
        """The variable's current value and last change, or None without the App."""
        if not self.admin_token:
            return None
        try:
            value = self.api(f"repos/{self.repository}/actions/variables/{VARIABLE}", admin=True)
        except subprocess.CalledProcessError:
            return None
        updated = value.get("updated_at")
        return str(value.get("value") or ""), parse_time(updated) if updated else None

    def set_pool(self, value: str, expected: str) -> bool:
        """Write the variable unless someone changed it since the plan was made."""
        current = self.pool_state()
        if current is None or current[0].lower() != expected.lower():
            return False
        self.gh(["api", "-X", "PATCH", f"repos/{self.repository}/actions/variables/{VARIABLE}",
                 "-f", f"name={VARIABLE}", "-f", f"value={value}"], admin=True)
        return True

    def still(self, item: Action, completed: bool) -> bool:
        """The run is still at the planned attempt and in the planned state."""
        run = self.api(f"repos/{self.repository}/actions/runs/{item.run_id}")
        if int(run.get("run_attempt") or 0) != item.attempt or \
                (run.get("status") == "completed") != completed:
            return False
        if item.evaluate_job is not None and not completed:
            job = self.api(f"repos/{self.repository}/actions/jobs/{item.evaluate_job}")
            return job.get("status") == "queued"
        return True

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

    def rerun(self, item: Action) -> bool:
        if item.runner_pool_job is None:
            return False
        self.gh(["api", "-X", "POST",
                 f"repos/{self.repository}/actions/jobs/{item.runner_pool_job}/rerun"])
        return True

    @staticmethod
    def _owned(issues: list[dict]) -> list[dict]:
        return [issue for issue in issues
                if "pull_request" not in issue and issue.get("title") == ISSUE_TITLE
                and ISSUE_MARKER in (issue.get("body") or "")
                and (issue.get("user") or {}).get("login") == BOT_LOGIN]

    def incidents(self) -> list[dict]:
        pages = json.loads(self.gh([
            "api", "--paginate", "--slurp",
            f"repos/{self.repository}/issues?state=open&creator={BOT_LOGIN}&per_page=100"]))
        owned = self._owned([issue for page in pages for issue in page])
        return sorted(owned, key=lambda issue: int(issue["number"]))

    def last_closed_incident(self) -> dict | None:
        # Issues stay on GITHUB_TOKEN: the App has no Issues permission. Only
        # needed when an incident starts, so every page is read.
        pages = json.loads(self.gh([
            "api", "--paginate", "--slurp",
            f"repos/{self.repository}/issues?state=closed&creator={BOT_LOGIN}&per_page=100"]) or "[]")
        owned = self._owned([issue for page in pages for issue in page])
        return max(owned, key=lambda issue: int(issue["number"])) if owned else None

    def bot_texts(self, issue: dict) -> list[tuple[dt.datetime, str]]:
        """The issue body and the bot's comments, with their times."""
        pages = json.loads(self.gh([
            "api", "--paginate", "--slurp",
            f"repos/{self.repository}/issues/{issue['number']}/comments?per_page=100"]))
        texts = [(parse_time(issue["created_at"]), issue.get("body") or "")]
        texts += [(parse_time(comment["created_at"]), comment.get("body") or "")
                  for page in pages for comment in page
                  if (comment.get("user") or {}).get("login") == BOT_LOGIN]
        return texts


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


def mention(owner: str, texts: list[tuple[dt.datetime, str]], now: dt.datetime) -> str:
    """The owner mention, unless the bot already mentioned them recently."""
    recent = any(owner in text and now - at < MENTION_INTERVAL for at, text in texts)
    return "" if recent else f"{owner} "


def reconcile_incident(github: GitHub, result: Plan, original_pool: str, owner: str,
                       now: dt.datetime | None = None) -> str:
    now = now or dt.datetime.now(dt.timezone.utc)
    entries = events(github.repository, result, original_pool)
    open_needed = result.pool == "baif-degraded" or bool(result.flip_needed) or bool(result.operator)
    incidents = github.incidents()
    if not open_needed and not result.complete:
        # A partial scan cannot tell that every held run has been resolved.
        return "unchanged"
    if not open_needed:
        for issue in incidents:
            text = "BAIF runners are serving evaluations again and no run needs an operator."
            if result.set_pool:
                text = f"Set `{VARIABLE}` back to `{result.set_pool}`. " + text
            github.gh(["issue", "close", str(issue["number"]), "--repo", github.repository,
                       "--comment", text])
        return "closed" if incidents else "healthy"
    if not incidents:
        closed = github.last_closed_incident()
        if closed is None:
            body = "\n".join([ISSUE_MARKER, f"{owner} evaluation runner pool needs attention.",
                              "This issue closes itself when the pool is healthy and no run is held.",
                              "", *(f"{marker}\n- {text}" for marker, text in entries)])
            github.gh(["issue", "create", "--repo", github.repository, "--title", ISSUE_TITLE,
                       "--body", body])
            return "opened"
        # Reuse the last incident; its earlier markers stay recorded, so only
        # new entries are added below.
        prefix = mention(owner, github.bot_texts(closed), now)
        github.gh(["issue", "reopen", str(closed["number"]), "--repo", github.repository,
                   "--comment", f"{prefix}The evaluation runner pool needs attention again."])
        incidents = [closed]
    canonical, *duplicates = incidents
    for issue in duplicates:
        github.gh(["issue", "close", str(issue["number"]), "--repo", github.repository,
                   "--comment", f"Duplicate of #{canonical['number']}."])
    recorded = "\n".join(text for _, text in github.bot_texts(canonical))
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
    if result.health.startswith("saturated") and result.pool == "baif":
        lines += ["Saturation is not an outage: standard attempts keep waiting for BAIF.", ""]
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
        if not github.set_pool(result.set_pool, original_pool):
            # Someone changed the variable after this plan was made: it is stale.
            return [f"{VARIABLE} changed during this tick; no action taken"]
        outcomes.append(f"set {VARIABLE}={result.set_pool}")
    for item in result.reroute:
        if not github.still(item, completed=False):
            outcomes.append(f"skipped {item.run_id}: it changed since it was observed")
            continue
        github.cancel(item.run_id)
        completed = github.wait_completed(item.run_id, sleep)
        if completed is None:
            outcomes.append(f"cancelled {item.run_id}; re-run on a later tick")
        elif int(completed.get("run_attempt") or 0) != item.attempt:
            outcomes.append(f"cancelled {item.run_id}; it was re-run meanwhile")
        else:
            github.rerun(item)
            outcomes.append(f"rerouted {item.tier} attempt of {item.run_id}")
    for item in result.cancel:
        if not github.still(item, completed=False):
            outcomes.append(f"skipped {item.run_id}: it changed since it was observed")
            continue
        github.cancel(item.run_id)
        outcomes.append(f"cancelled queued {item.tier} attempt of {item.run_id}")
    for item in result.rerun:
        if github.still(item, completed=True) and github.rerun(item):
            outcomes.append(f"re-ran {item.tier} attempt of {item.run_id}")
    outcomes.append("incident " + reconcile_incident(github, result, original_pool, owner))
    return outcomes


def main(argv: list[str] | None = None, sleep: Callable[[float], None] = time.sleep) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--pool", default="")
    parser.add_argument("--owner", default="@kim-em")
    parser.add_argument("--summary", help="append a Markdown report to this file")
    parser.add_argument("--full", action="store_true", help="examine every recent completed run")
    parser.add_argument("--full-scan-marker", help="write this file after a full scan")
    args = parser.parse_args(argv)
    if REPOSITORY.fullmatch(args.repository) is None:
        print("repository is not canonical", file=sys.stderr)
        return 2
    admin_token = os.environ.get("RUNNER_ADMIN_TOKEN") or None
    github = GitHub(args.repository, admin_token)
    now = dt.datetime.now(dt.timezone.utc)
    full = args.full or github.full_scan_due(now)
    state = github.pool_state()
    pool, updated = state if state is not None else (args.pool, None)
    # Only `baif` routes attempts to BAIF. While the variable has held another
    # value since before an attempt started, that attempt cannot be queued
    # there. Without the variable's history every unfinished run is read.
    cutoff = updated if state is not None and pool.lower() != "baif" and updated else None
    runs = github.runs(now - REPORT_WINDOW, now, full, cutoff)
    result = plan(now, pool, runs, github.runners(), state is not None, updated, full)
    outcomes = None
    if result.set_pool == "baif-degraded":
        # A slot between two jobs briefly looks idle, and a runner briefly
        # offline while it restarts: degrade only if a second look agrees.
        # It re-reads only the health evidence, not every run.
        sleep(CONFIRM_SECONDS)
        current = github.pool_state()
        if current is None or current[0].lower() != pool.lower():
            outcomes = [f"{VARIABLE} changed during this tick; no action taken"]
        else:
            later = dt.datetime.now(dt.timezone.utc)
            github.refresh_queued(runs, later)
            result = plan(later, pool, runs, github.runners(), True, current[1], full)
    if outcomes is None:
        outcomes = execute(github, result, pool, args.owner)
    report = summary(args.repository, pool, result, outcomes)
    print(report)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as stream:
            stream.write(report)
    if full and args.full_scan_marker:
        # Uploaded by the workflow as the `watchdog-full-scan` artifact.
        os.makedirs(os.path.dirname(os.path.abspath(args.full_scan_marker)), exist_ok=True)
        with open(args.full_scan_marker, "w", encoding="utf-8") as stream:
            stream.write(now.isoformat() + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
