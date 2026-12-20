"""Decisions and GitHub calls of the evaluation runner-pool watchdog."""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import evaluation_runner_watchdog as watchdog  # noqa: E402
from evaluation_runner_watchdog import Action, Run, plan  # noqa: E402

NOW = dt.datetime(2026, 12, 5, 12, 0, tzinfo=dt.timezone.utc)
REPOSITORY = "leanprover/lean-eval-submissions"


def stamp(minutes_ago: float) -> str:
    return (NOW - dt.timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def queued_run(run_id: int, tier: str, minutes: float, attempt: int = 1) -> Run:
    return Run(id=run_id, attempt=attempt, status="in_progress", conclusion=None,
               created_at=NOW - dt.timedelta(minutes=minutes + 5), url="",
               jobs=[{"id": run_id * 10, "name": f"evaluate_{tier} / runner_pool",
                      "status": "completed", "conclusion": "success", "labels": ["ubuntu-26.04"]},
                     {"id": run_id * 10 + 1, "name": f"evaluate_{tier} / evaluate",
                      "status": "queued", "conclusion": None, "created_at": stamp(minutes),
                      "labels": ["self-hosted", f"lean-eval-baif-{tier}"]}])


def running_run(run_id: int, minutes: float) -> Run:
    """A standard evaluation that started on BAIF `minutes` ago."""
    run = queued_run(run_id, "standard", minutes + 1)
    run.jobs[-1].update(status="in_progress", started_at=stamp(minutes))
    return run


def held_run(run_id: int, tier: str = "standard", attempt: int = 1, days: float = 0.1) -> Run:
    large = "success" if tier == "large" else "skipped"
    return Run(id=run_id, attempt=attempt, status="completed", conclusion="failure",
               created_at=NOW - dt.timedelta(days=days), url="",
               jobs=[{"id": run_id * 10, "name": "evaluate_standard / runner_pool", "conclusion": "success"},
                     {"id": run_id * 10 + 2, "name": "evaluate_large / runner_pool", "conclusion": large},
                     {"id": run_id * 10 + 3, "name": "evaluate", "conclusion": "failure",
                      "steps": [{"name": "Classify the final attempt's infrastructure", "conclusion": "success"},
                                {"name": watchdog.HOLD_STEP, "conclusion": "failure"},
                                {"name": "Require a completed final evaluation", "conclusion": "skipped"}]}])


def runner(label: str, status: str = "online", busy: bool = False) -> dict:
    return {"name": f"r-{label}", "status": status, "busy": busy,
            "labels": [{"name": "self-hosted"}, {"name": label}]}


IDLE = [runner("lean-eval-baif-standard"), runner("lean-eval-baif-standard"),
        runner("lean-eval-baif-large")]
LONG_AGO = NOW - dt.timedelta(hours=1)


def ids(actions: list[Action]) -> list[tuple[int, int, str]]:
    return [(item.run_id, item.attempt, item.tier) for item in actions]


class PlanTests(unittest.TestCase):
    def test_healthy_baif_takes_no_action(self) -> None:
        result = plan(NOW, "baif", [queued_run(1, "standard", 5)], IDLE, True)
        self.assertIsNone(result.set_pool)
        self.assertEqual((result.cancel, result.reroute, result.rerun, result.operator), ([], [], [], []))
        self.assertEqual(result.queued, [(1, "standard", 5)])
        self.assertEqual(result.health, "healthy")

    def test_standard_queued_too_long_beside_an_idle_runner_falls_back_and_reroutes(self) -> None:
        one_idle = [runner("lean-eval-baif-standard", busy=True), runner("lean-eval-baif-standard"),
                    runner("lean-eval-baif-large", busy=True)]
        self.assertIsNone(plan(NOW, "baif", [queued_run(1, "standard", 14)], one_idle, True).set_pool)
        result = plan(NOW, "baif", [queued_run(1, "standard", 16)], one_idle, True)
        self.assertEqual(result.set_pool, "baif-degraded")
        self.assertEqual(result.reroute, [Action(1, 1, "standard", 10, 11)])
        self.assertIn("unhealthy", result.health)
        self.assertIn("idle", result.health)

    def test_busy_runners_with_a_long_queue_are_saturated_not_unhealthy(self) -> None:
        busy = [runner("lean-eval-baif-standard", busy=True)] * 2 + [runner("lean-eval-baif-large", busy=True)]
        runs = [queued_run(1, "standard", 180), queued_run(2, "standard", 20), queued_run(3, "large", 60)]
        result = plan(NOW, "baif", runs, busy, True)
        self.assertIsNone(result.set_pool)
        self.assertIsNone(result.flip_needed)
        self.assertEqual((result.cancel, result.reroute), ([], []))
        self.assertTrue(result.health.startswith("saturated: "), result.health)
        self.assertNotIn("unhealthy", result.health)
        self.assertIn("all 2 standard BAIF runners are busy", result.health)
        self.assertIn("180 minutes", result.health)
        self.assertIn("Saturation is not an outage", watchdog.summary(REPOSITORY, "baif", result, []))
        degraded = plan(NOW, "baif-degraded", runs, busy, True)
        self.assertTrue(degraded.health.startswith("saturated: "))
        self.assertNotIn("Saturation is not an outage", watchdog.summary(REPOSITORY, "baif-degraded", degraded, []))
        # A short queue behind busy runners is simply healthy.
        self.assertEqual(plan(NOW, "baif", [queued_run(1, "standard", 5)], busy, True).health, "healthy")

    def test_a_long_backlog_behind_fresh_evaluations_stays_saturated(self) -> None:
        busy = [runner("lean-eval-baif-standard", busy=True)] * 2
        # A deep queue legitimately waits past one standard time limit.
        result = plan(NOW, "baif", [running_run(8, 300), running_run(9, 10),
                                    queued_run(1, "standard", 600)], busy, True)
        self.assertIsNone(result.set_pool)
        self.assertTrue(result.health.startswith("saturated: "), result.health)

    def test_a_busy_slot_past_the_standard_time_limit_is_unhealthy(self) -> None:
        busy = [runner("lean-eval-baif-standard", busy=True)] * 2
        overdue = [running_run(8, 391), running_run(9, 10)]
        self.assertIsNone(plan(NOW, "baif", [*overdue, queued_run(1, "standard", 389)], busy, True).set_pool)
        result = plan(NOW, "baif", [*overdue, queued_run(1, "standard", 391)], busy, True)
        self.assertEqual(result.set_pool, "baif-degraded")
        self.assertEqual(ids(result.reroute), [(1, 1, "standard")])
        self.assertIn("no evaluation started within the standard time limit", result.health)
        # Busy runners whose jobs are not visible at all are not accounted for either.
        self.assertEqual(plan(NOW, "baif", [queued_run(1, "standard", 391)], busy, True).set_pool,
                         "baif-degraded")

    def test_no_online_standard_runner_falls_back_without_waiting(self) -> None:
        offline = [runner("lean-eval-baif-standard", status="offline")] * 2 + [runner("lean-eval-baif-large")]
        result = plan(NOW, "baif", [queued_run(1, "standard", 1)], offline, True)
        self.assertEqual(result.set_pool, "baif-degraded")
        self.assertEqual(ids(result.reroute), [(1, 1, "standard")])
        self.assertIn("no standard BAIF runner is online", result.health)
        # Also with nothing queued.
        self.assertEqual(plan(NOW, "baif", [], [], True).set_pool, "baif-degraded")

    def test_without_admin_token_asks_an_operator_instead_of_flipping(self) -> None:
        result = plan(NOW, "baif", [queued_run(1, "standard", 30)], None, False)
        self.assertIsNone(result.set_pool)
        self.assertIn("15 minutes", result.flip_needed)
        # Re-running would only queue on BAIF again.
        self.assertEqual(result.reroute, [])

    def test_human_values_are_never_changed(self) -> None:
        for pool in ("github", "namespace", "off", ""):
            result = plan(NOW, pool, [], [], True)
            self.assertIsNone(result.set_pool, pool)
            self.assertIsNone(result.flip_needed, pool)

    def test_degraded_recovers_only_when_healthy_idle_and_settled(self) -> None:
        busy = [runner("lean-eval-baif-standard", busy=True)]
        self.assertIsNone(plan(NOW, "baif-degraded", [], busy, True, LONG_AGO).set_pool)
        self.assertIsNone(plan(NOW, "baif-degraded", [], None, True, LONG_AGO).set_pool)
        self.assertEqual(plan(NOW, "baif-degraded", [], IDLE, True, LONG_AGO).set_pool, "baif")
        # Cooldown after the last change, and no recovery while still unhealthy.
        recent = NOW - dt.timedelta(minutes=10)
        self.assertIsNone(plan(NOW, "baif-degraded", [], IDLE, True, recent).set_pool)
        self.assertIsNone(plan(NOW, "baif-degraded", [], IDLE, True, None).set_pool)
        overdue = plan(NOW, "baif-degraded", [queued_run(1, "standard", 30)], IDLE, True, LONG_AGO)
        self.assertIsNone(overdue.set_pool)
        self.assertEqual(ids(overdue.reroute), [(1, 1, "standard")])

    def test_pool_values_compare_case_insensitively_like_github(self) -> None:
        result = plan(NOW, "BAIF", [queued_run(1, "standard", 1), queued_run(2, "large", 1)], IDLE, True)
        self.assertEqual((result.cancel, result.reroute, result.set_pool), ([], [], None))
        self.assertEqual(plan(NOW, "Off", [queued_run(1, "standard", 1)], None, False).cancel[0].run_id, 1)

    def test_large_waits_only_behind_a_busy_large_slot_until_the_hard_limit(self) -> None:
        busy_large = [runner("lean-eval-baif-standard"), runner("lean-eval-baif-large", busy=True)]
        self.assertEqual(plan(NOW, "baif", [queued_run(1, "large", 300)], busy_large, True).cancel, [])
        self.assertEqual(ids(plan(NOW, "baif", [queued_run(1, "large", 20 * 60 + 1)], busy_large, True).cancel),
                         [(1, 1, "large")])
        # An idle large runner that has not taken the job in 2 hours is broken.
        for runners in ([runner("lean-eval-baif-standard")], IDLE):
            self.assertEqual(plan(NOW, "baif", [queued_run(1, "large", 60)], runners, True).cancel, [])
            self.assertEqual(ids(plan(NOW, "baif", [queued_run(1, "large", 121)], runners, True).cancel),
                             [(1, 1, "large")])
        # Without runner data the slot may be busy: only the hard limit applies.
        self.assertEqual(plan(NOW, "baif", [queued_run(1, "large", 121)], None, False).cancel, [])
        self.assertEqual(ids(plan(NOW, "baif", [queued_run(1, "large", 20 * 60 + 1)], None, False).cancel),
                         [(1, 1, "large")])
        # Degraded mode keeps large attempts queued for BAIF.
        self.assertEqual(plan(NOW, "baif-degraded", [queued_run(1, "large", 30)], None, False).cancel, [])

    def test_off_cancels_everything_queued_on_baif(self) -> None:
        result = plan(NOW, "off", [queued_run(1, "standard", 1), queued_run(2, "large", 1)], None, False)
        self.assertEqual(ids(result.cancel), [(1, 1, "standard"), (2, 1, "large")])
        self.assertEqual(result.reroute, [])

    def test_namespace_reroutes_both_tiers(self) -> None:
        result = plan(NOW, "namespace", [queued_run(1, "standard", 1), queued_run(2, "large", 1)], None, False)
        self.assertEqual(ids(result.reroute), [(1, 1, "standard"), (2, 1, "large")])

    def test_held_runs_are_rerun_when_the_pool_serves_them(self) -> None:
        runs = [held_run(1), held_run(2, "large")]
        result = plan(NOW, "baif", runs, IDLE, True)
        # The planned job is the held attempt's runner_pool job.
        self.assertEqual(result.rerun, [Action(1, 1, "standard", 10), Action(2, 1, "large", 22)])
        degraded = plan(NOW, "github", runs, None, False)
        self.assertEqual(ids(degraded.rerun), [(1, 1, "standard")])
        self.assertEqual([(item[0], item[2]) for item in degraded.operator], [(2, "large")])

    def test_infrastructure_retries_are_bounded(self) -> None:
        result = plan(NOW, "baif", [held_run(1, attempt=2), held_run(2, attempt=3)], IDLE, True)
        self.assertEqual(ids(result.rerun), [(1, 2, "standard")])
        self.assertEqual(result.operator, [(2, 3, "standard", "infrastructure retries exhausted")])
        self.assertEqual(ids(plan(NOW, "baif", [queued_run(3, "standard", 1, attempt=3)],
                                  [], True).cancel), [(3, 3, "standard")])

    def test_held_runs_past_the_artifact_window_need_a_fresh_dispatch(self) -> None:
        result = plan(NOW, "baif", [held_run(1, days=6.5)], IDLE, True)
        self.assertEqual(result.rerun, [])
        self.assertIn("fresh dispatch", result.operator[0][3])

    def test_genuine_failures_and_human_cancels_are_left_alone(self) -> None:
        failed = held_run(1)
        failed.jobs[-1]["steps"][1]["conclusion"] = "skipped"
        cancelled = queued_run(2, "standard", 1)
        cancelled.status, cancelled.conclusion = "completed", "cancelled"
        cancelled.jobs[-1].update(status="completed", conclusion="cancelled")
        result = plan(NOW, "baif", [failed, cancelled], IDLE, True)
        self.assertEqual((result.rerun, result.operator), ([], []))
        cancelled.cancelled_by_watchdog = True
        self.assertEqual(ids(plan(NOW, "baif", [cancelled], IDLE, True).rerun), [(2, 1, "standard")])
        # A large attempt the watchdog gave up on waits for an operator.
        large = queued_run(3, "large", 1)
        large.status, large.conclusion, large.cancelled_by_watchdog = "completed", "cancelled", True
        large.jobs[-1].update(status="completed", conclusion="cancelled")
        self.assertEqual([item[0] for item in plan(NOW, "baif", [large], IDLE, True).operator], [3])


class FakeGh:
    """Records gh invocations and answers the read-only ones."""

    def __init__(self, responses: dict[str, object], refused_tokens: tuple[str, ...] = ()):
        self.responses = responses
        self.refused_tokens = refused_tokens
        self.calls: list[list[str]] = []
        self.tokens: list[str | None] = []

    def __call__(self, args, check, capture_output, text, env):
        self.calls.append(args[1:])
        self.tokens.append(env.get("GH_TOKEN"))
        if env.get("GH_TOKEN") in self.refused_tokens and "variables" not in " ".join(args):
            raise subprocess.CalledProcessError(1, args)
        key = " ".join(args[1:])
        for prefix, value in self.responses.items():
            if key.startswith(prefix):
                if hasattr(value, "__next__"):
                    value = next(value)
                return subprocess.CompletedProcess(args, 0, json.dumps(value), "")
        return subprocess.CompletedProcess(args, 0, "", "")


class ExecuteTests(unittest.TestCase):
    def github(self, responses: dict[str, object],
               refused_tokens: tuple[str, ...] = ()) -> tuple[watchdog.GitHub, FakeGh]:
        fake = FakeGh(responses, refused_tokens)
        return watchdog.GitHub(REPOSITORY, "admin-token", runner=fake), fake

    def test_reroute_cancels_waits_and_reruns_the_runner_pool_job(self) -> None:
        states = iter([{"status": "in_progress", "run_attempt": 1},
                       {"status": "completed", "run_attempt": 1}])
        github, fake = self.github({
            f"api repos/{REPOSITORY}/actions/variables/": {"value": "baif", "updated_at": stamp(60)},
            f"api repos/{REPOSITORY}/actions/jobs/71": {"status": "queued"},
            f"api repos/{REPOSITORY}/actions/runs/7": states,
            f"api --paginate --slurp repos/{REPOSITORY}/issues": [[]],
        })
        result = watchdog.Plan(pool="baif-degraded", set_pool="baif-degraded",
                               reroute=[Action(7, 1, "standard", 70, 71)])
        outcomes = watchdog.execute(github, result, "baif", "@kim-em", sleep=lambda _: None)
        writes = [call for call in fake.calls if "-X" in call]
        self.assertEqual(writes[0], ["api", "-X", "PATCH",
                                     f"repos/{REPOSITORY}/actions/variables/EVALUATE_RUNNER_POOL",
                                     "-f", "name=EVALUATE_RUNNER_POOL", "-f", "value=baif-degraded"])
        self.assertEqual(writes[1], ["api", "-X", "POST", f"repos/{REPOSITORY}/actions/runs/7/cancel"])
        self.assertEqual(writes[2], ["api", "-X", "POST", f"repos/{REPOSITORY}/actions/jobs/70/rerun"])
        # Writes use GITHUB_TOKEN (its cancel annotation identifies the
        # watchdog), except the variable, which only the App can write.
        for call, token in zip(fake.calls, fake.tokens):
            if "-X" in call or call[0] == "issue":
                self.assertEqual(token == "admin-token", "PATCH" in call, call)
        self.assertIn("rerouted standard attempt of 7", outcomes)
        create = next(call for call in fake.calls if call[:2] == ["issue", "create"])
        self.assertIn(watchdog.ISSUE_MARKER, create[-1])
        self.assertIn("to `baif-degraded`", create[-1])

    def test_stale_plans_never_mutate_a_newer_attempt(self) -> None:
        # The run moved on to attempt 2 (re-run, cancelled or failed by someone
        # else) after the plan saw attempt 1: no cancel and no re-run.
        github, fake = self.github({
            f"api repos/{REPOSITORY}/actions/runs/7": {"status": "completed", "run_attempt": 2},
            f"api repos/{REPOSITORY}/actions/runs/8": {"status": "in_progress", "run_attempt": 2},
            f"api --paginate --slurp repos/{REPOSITORY}/issues": [[]],
        })
        result = watchdog.Plan(pool="github", reroute=[Action(8, 1, "standard", 80, 81)],
                               cancel=[Action(8, 1, "large", 82, 83)],
                               rerun=[Action(7, 1, "standard", 70)])
        watchdog.execute(github, result, "github", "@kim-em", sleep=lambda _: None)
        self.assertEqual([call for call in fake.calls if "-X" in call], [])

    def test_a_job_that_started_meanwhile_is_not_cancelled(self) -> None:
        github, fake = self.github({
            f"api repos/{REPOSITORY}/actions/runs/8": {"status": "in_progress", "run_attempt": 1},
            f"api repos/{REPOSITORY}/actions/jobs/81": {"status": "in_progress"},
            f"api --paginate --slurp repos/{REPOSITORY}/issues": [[]],
        })
        result = watchdog.Plan(pool="github", reroute=[Action(8, 1, "standard", 80, 81)])
        watchdog.execute(github, result, "github", "@kim-em", sleep=lambda _: None)
        self.assertEqual([call for call in fake.calls if "-X" in call], [])

    def test_a_concurrent_human_pool_change_wins(self) -> None:
        github, fake = self.github({
            f"api repos/{REPOSITORY}/actions/variables/": {"value": "off", "updated_at": stamp(1)},
        })
        result = watchdog.Plan(pool="baif", set_pool="baif", reroute=[Action(8, 1, "standard", 80, 81)])
        outcomes = watchdog.execute(github, result, "baif-degraded", "@kim-em", sleep=lambda _: None)
        self.assertEqual([call for call in fake.calls if "-X" in call], [])
        self.assertIn("no action taken", outcomes[0])

    def test_a_partial_scan_never_closes_the_incident(self) -> None:
        issue = {"number": 5, "title": watchdog.ISSUE_TITLE, "body": watchdog.ISSUE_MARKER,
                 "user": {"login": watchdog.BOT_LOGIN}}
        github, fake = self.github({f"api --paginate --slurp repos/{REPOSITORY}/issues?": [[issue]]})
        partial = watchdog.Plan(pool="baif", complete=False)
        self.assertEqual(watchdog.reconcile_incident(github, partial, "baif", "@kim-em"), "unchanged")
        self.assertFalse(any(call[:2] == ["issue", "close"] for call in fake.calls))

    def test_incident_records_each_entry_once_and_closes_when_healthy(self) -> None:
        issue = {"number": 5, "title": watchdog.ISSUE_TITLE, "created_at": stamp(60),
                 "body": f"{watchdog.ISSUE_MARKER}\n<!-- operator:9:3 -->\n- old",
                 "user": {"login": watchdog.BOT_LOGIN}}
        github, fake = self.github({
            f"api --paginate --slurp repos/{REPOSITORY}/issues?": [[issue]],
            f"api --paginate --slurp repos/{REPOSITORY}/issues/5/comments": [[]],
        })
        result = watchdog.Plan(pool="baif", operator=[
            (9, 3, "standard", "infrastructure retries exhausted"),
            (10, 1, "large", "large attempt cancelled after waiting for a BAIF runner")])
        self.assertEqual(watchdog.reconcile_incident(github, result, "baif", "@kim-em"), "recorded_1")
        comment = next(call for call in fake.calls if call[:2] == ["issue", "comment"])
        self.assertIn("<!-- operator:10:1 -->", comment[-1])
        fake.calls.clear()
        self.assertEqual(watchdog.reconcile_incident(github, watchdog.Plan(pool="baif"), "baif", "@kim-em"),
                         "closed")
        self.assertEqual(fake.calls[-1][:3], ["issue", "close", "5"])

    def test_a_new_incident_reopens_the_last_one_and_mentions_at_most_twice_a_day(self) -> None:
        closed = {"number": 5, "title": watchdog.ISSUE_TITLE, "created_at": stamp(24 * 60),
                  "body": f"{watchdog.ISSUE_MARKER}\n@kim-em evaluation runner pool needs attention.\n"
                          "<!-- operator:9:3 -->\n- old",
                  "user": {"login": watchdog.BOT_LOGIN}}
        result = watchdog.Plan(pool="baif", operator=[(9, 3, "standard", "infrastructure retries exhausted"),
                                                      (10, 1, "standard", "infrastructure retries exhausted")])
        for comments, mentioned in (([], True),
                                    ([{"user": {"login": watchdog.BOT_LOGIN}, "created_at": stamp(60),
                                       "body": "@kim-em The evaluation runner pool needs attention again."}],
                                     False)):
            github, fake = self.github({
                f"api --paginate --slurp repos/{REPOSITORY}/issues?state=open": [[]],
                f"api --paginate --slurp repos/{REPOSITORY}/issues?state=closed": [[], [closed]],
                f"api --paginate --slurp repos/{REPOSITORY}/issues/5/comments": [comments],
            })
            self.assertEqual(watchdog.reconcile_incident(github, result, "baif", "@kim-em", NOW), "recorded_1")
            self.assertFalse(any(call[:2] == ["issue", "create"] for call in fake.calls))
            reopen = next(call for call in fake.calls if call[:2] == ["issue", "reopen"])
            self.assertEqual(reopen[2], "5")
            self.assertEqual("@kim-em" in reopen[-1], mentioned)
            comment = next(call for call in fake.calls if call[:2] == ["issue", "comment"])
            self.assertIn("<!-- operator:10:1 -->", comment[-1])

    def test_actions_reads_prefer_the_app_and_fall_back_once(self) -> None:
        github, fake = self.github({f"api repos/{REPOSITORY}/actions/runs/7": {"run_attempt": 1}})
        github.api(f"repos/{REPOSITORY}/actions/runs/7")
        self.assertEqual(fake.tokens, ["admin-token"])
        github, fake = self.github({f"api repos/{REPOSITORY}/actions/runs/7": {"run_attempt": 1}},
                                   refused_tokens=("admin-token",))
        github.api(f"repos/{REPOSITORY}/actions/runs/7")
        github.api(f"repos/{REPOSITORY}/actions/runs/7")
        # Refused once (no Actions: read), then GITHUB_TOKEN only.
        self.assertEqual(fake.tokens, ["admin-token", None, None])
        # The variable still uses the App.
        self.assertEqual(github.admin_token, "admin-token")

    def test_full_scans_follow_the_last_full_scan_artifact(self) -> None:
        key = f"api repos/{REPOSITORY}/actions/artifacts?name={watchdog.FULL_SCAN_ARTIFACT}"
        for artifacts, due in (([], True), ([{"created_at": stamp(10)}, {"created_at": stamp(90)}], False),
                               ([{"created_at": stamp(31)}], True)):
            github, _ = self.github({key: {"artifacts": artifacts}})
            self.assertEqual(github.full_scan_due(NOW), due, artifacts)
        github, _ = self.github({}, refused_tokens=("admin-token", None))
        self.assertTrue(github.full_scan_due(NOW))

    def test_unfinished_runs_that_cannot_be_on_baif_cost_no_jobs_call(self) -> None:
        def item(run_id: int, status: str, started: float, conclusion: str | None = None) -> dict:
            return {"id": run_id, "status": status, "conclusion": conclusion, "run_attempt": 1,
                    "created_at": stamp(started), "run_started_at": stamp(started),
                    "updated_at": stamp(1), "html_url": ""}
        runs = [item(1, "in_progress", 10), item(2, "in_progress", 120), item(3, "completed", 10, "failure")]
        listing = f"api repos/{REPOSITORY}/actions/workflows/submission.yml/runs?event=workflow_dispatch"
        github, fake = self.github({listing: {"workflow_runs": runs},
                                    f"api repos/{REPOSITORY}/actions/runs/": {"jobs": []}})
        cutoff = NOW - dt.timedelta(minutes=60)
        seen = github.runs(NOW - watchdog.REPORT_WINDOW, NOW, False, cutoff)
        self.assertEqual(sorted(run.id for run in seen), [2, 3])
        jobs = [call[-1] for call in fake.calls if "/jobs" in call[-1]]
        self.assertEqual(sorted(jobs), [f"repos/{REPOSITORY}/actions/runs/2/jobs?per_page=100",
                                        f"repos/{REPOSITORY}/actions/runs/3/jobs?per_page=100"])
        # Under `baif` (no cutoff) every unfinished run is read.
        github, fake = self.github({listing: {"workflow_runs": runs},
                                    f"api repos/{REPOSITORY}/actions/runs/": {"jobs": []}})
        self.assertEqual(len(github.runs(NOW - watchdog.REPORT_WINDOW, NOW, False, None)), 3)

    def test_annotations_stay_on_github_token_and_keep_app_reads(self) -> None:
        github, fake = self.github({f"api repos/{REPOSITORY}/check-runs/5/annotations": [{"message": "x"}],
                                    f"api repos/{REPOSITORY}/actions/runs/7": {"run_attempt": 1}})
        self.assertEqual(github.annotations(5), ["x"])
        github.api(f"repos/{REPOSITORY}/actions/runs/7")
        self.assertEqual(fake.tokens, [None, "admin-token"])

    def test_the_full_scan_marker_directory_is_created(self) -> None:
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as directory:
            marker = pathlib.Path(directory) / "watchdog-full-scan" / "completed-at"
            fake = FakeGh({f"api repos/{REPOSITORY}/actions/workflows/": {"workflow_runs": []},
                           f"api --paginate --slurp repos/{REPOSITORY}/issues": [[]]})
            real = watchdog.GitHub
            with mock.patch.object(watchdog, "GitHub", lambda repo, token: real(repo, token, runner=fake)), \
                    mock.patch.dict(watchdog.os.environ, {"RUNNER_ADMIN_TOKEN": ""}), \
                    mock.patch("builtins.print"):
                code = watchdog.main(["--repository", REPOSITORY, "--full", "--full-scan-marker", str(marker)])
            self.assertEqual(code, 0)
            self.assertTrue(marker.is_file())

    def second_look(self, runners: list[list[dict]], job_status: str = "queued",
                    pools: tuple[str, ...] = ("baif", "baif")) -> tuple[list[float], object, object]:
        """Run main with one standard attempt queued for 20 minutes on BAIF."""
        from unittest import mock
        now = dt.datetime.now(dt.timezone.utc)
        run = queued_run(1, "standard", 0)
        run.jobs[-1]["created_at"] = (now - dt.timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
        slept: list[float] = []
        states = [(pool, now - dt.timedelta(hours=1)) for pool in pools]
        with mock.patch.object(watchdog.GitHub, "full_scan_due", return_value=False), \
                mock.patch.object(watchdog.GitHub, "pool_state", side_effect=states), \
                mock.patch.object(watchdog.GitHub, "runs", return_value=[run]) as runs, \
                mock.patch.object(watchdog.GitHub, "runners", side_effect=runners), \
                mock.patch.object(watchdog.GitHub, "api", return_value={"status": job_status}) as api, \
                mock.patch.object(watchdog, "execute", return_value=[]) as execute, \
                mock.patch("builtins.print"):
            self.assertEqual(watchdog.main(["--repository", REPOSITORY], sleep=slept.append), 0)
        self.assertEqual(runs.call_count, 1)
        return slept, api, execute

    def test_degrading_needs_a_second_look_to_agree(self) -> None:
        one_idle = [runner("lean-eval-baif-standard"), runner("lean-eval-baif-standard", busy=True)]
        busy = [runner("lean-eval-baif-standard", busy=True)] * 2
        # Healthy at first look: no second look.
        slept, api, execute = self.second_look([busy])
        self.assertEqual(slept, [])
        self.assertIsNone(execute.call_args.args[1].set_pool)
        # The idle slot took a job meanwhile: saturated, no degradation.
        slept, api, execute = self.second_look([one_idle, busy])
        self.assertEqual(slept, [watchdog.CONFIRM_SECONDS])
        self.assertIsNone(execute.call_args.args[1].set_pool)
        self.assertTrue(execute.call_args.args[1].health.startswith("saturated"))
        api.assert_called_once_with(f"repos/{REPOSITORY}/actions/jobs/11")
        # The queued attempt itself started meanwhile.
        slept, api, execute = self.second_look([one_idle, one_idle], job_status="in_progress")
        self.assertIsNone(execute.call_args.args[1].set_pool)
        # Still idle and still queued: degrade.
        slept, api, execute = self.second_look([one_idle, one_idle])
        self.assertEqual(execute.call_args.args[1].set_pool, "baif-degraded")
        # A human changed the variable during the wait: nothing is done.
        slept, api, execute = self.second_look([one_idle], pools=("baif", "off"))
        execute.assert_not_called()

    def test_missing_admin_token_never_lists_runners(self) -> None:
        github = watchdog.GitHub(REPOSITORY, None, runner=FakeGh({}))
        self.assertIsNone(github.runners())

    def test_summary_reports_runner_availability_and_queue_age(self) -> None:
        result = plan(NOW, "baif", [queued_run(1, "standard", 5)], IDLE, True)
        text = watchdog.summary(REPOSITORY, "baif", result, [])
        self.assertIn("`lean-eval-baif-standard`: 2 online, 0 busy", text)
        self.assertIn(f"https://github.com/{REPOSITORY}/actions/runs/1 standard, 5 min", text)


if __name__ == "__main__":
    unittest.main()
