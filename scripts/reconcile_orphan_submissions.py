#!/usr/bin/env python3
"""Close `submission`-labeled issues that the Submission workflow never
responded to. See .github/workflows/submission-reconciler.yml."""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys

ORPHAN_THRESHOLD = dt.timedelta(hours=7)
# `gh issue list --json comments` reports GraphQL logins, which omit the
# `[bot]` suffix that the REST API shows; accept both spellings.
BOT_LOGINS = {"github-actions", "lean-eval-bot"}
SUBMISSION_WORKFLOW = "submission.yml"
# Issue runs start seconds after the issue exists; allow for clock skew.
RUN_CREATION_SLACK = dt.timedelta(minutes=5)


def gh(args: list[str]) -> str:
    return subprocess.run(
        ["gh", *args], check=True, capture_output=True, text=True
    ).stdout


def gh_json(args: list[str]):
    return json.loads(gh(args))


def gh_json_lines(args: list[str]) -> list:
    return [json.loads(line) for line in gh(args).splitlines() if line.strip()]


def parse_iso(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def is_bot(login: str) -> bool:
    return login.removesuffix("[bot]") in BOT_LOGINS


def issue_run_candidates(repo: str, title: str, created: dt.datetime) -> list[dict]:
    """Every `issues`-event Submission run that could belong to this issue.

    The REST run object does not name its issue, and submission issues often
    share a title (the bare `[submission]` issue-form default), so a title can
    match several issues' runs. Callers must treat the result as a set of
    candidates, never as the issue's own run, unless exactly one matches.
    Filtering on event and creation time on the server keeps a burst of
    newer server-dispatched runs from pushing the issue's run out of view.
    """
    since = (created - RUN_CREATION_SLACK).strftime("%Y-%m-%dT%H:%M:%SZ")
    runs = gh_json_lines(
        [
            "api",
            "-X",
            "GET",
            f"repos/{repo}/actions/workflows/{SUBMISSION_WORKFLOW}/runs",
            "-f",
            "event=issues",
            "-f",
            f"created=>={since}",
            "-f",
            "per_page=100",
            "--paginate",
            "--jq",
            ".workflow_runs[] | {id, display_title, html_url, status}",
        ]
    )
    return [run for run in runs if run.get("display_title") == title]


# Run statuses that mean evaluation may still be alive, so the issue is not
# orphaned even past the threshold (e.g. a long run that queued before starting).
LIVE_RUN_STATUSES = {"queued", "in_progress", "requested", "waiting", "pending"}


def main() -> int:
    repo = os.environ["REPO"]
    server_url = os.environ["SERVER_URL"]
    now = dt.datetime.now(dt.timezone.utc)

    issues = gh_json(
        [
            "issue",
            "list",
            "--repo",
            repo,
            "--state",
            "open",
            "--label",
            "submission",
            "--limit",
            "200",
            "--json",
            "number,title,createdAt,comments",
        ]
    )

    for issue in issues:
        number = issue["number"]
        created = parse_iso(issue["createdAt"])
        if now - created < ORPHAN_THRESHOLD:
            continue
        has_bot_comment = any(
            is_bot(c["author"]["login"]) for c in issue["comments"]
        )
        if has_bot_comment:
            continue

        runs = issue_run_candidates(repo, issue["title"], created)
        live = [run for run in runs if run.get("status") in LIVE_RUN_STATUSES]
        if live:
            # A run that may be this issue's is still queued or running (for
            # example a 24h larger-runner retry). Ambiguity keeps the issue
            # open: closing live work is worse than closing an orphan late.
            print(
                f"skipping #{number}: {len(live)} candidate run(s) still live",
                file=sys.stderr,
            )
            continue
        workflow_url = (
            f"{server_url}/{repo}/actions/workflows/{SUBMISSION_WORKFLOW}"
        )
        if len(runs) == 1:
            run_line = f"Workflow run: {runs[0]['html_url']}."
        elif runs:
            run_line = (
                f"{len(runs)} finished workflow runs share this issue's title; "
                f"see {workflow_url}."
            )
        else:
            run_line = (
                f"No matching workflow run was found ({workflow_url})."
            )

        body = (
            "⚠️ The submission pipeline did not post a result for this "
            f"issue within {int(ORPHAN_THRESHOLD.total_seconds() // 3600)}h. "
            f"{run_line} Closing as orphaned — please re-submit if you'd "
            "like to try again."
        )
        print(f"reconciling #{number}: {issue['title']!r}", file=sys.stderr)
        gh(["issue", "comment", str(number), "--repo", repo, "--body", body])
        gh(
            [
                "issue",
                "close",
                str(number),
                "--repo",
                repo,
                "--reason",
                "not planned",
            ]
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
