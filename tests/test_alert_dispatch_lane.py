import json
import pathlib
import subprocess
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import alert_dispatch_lane as alert  # noqa: E402

REPO = "leanprover/lean-eval-submissions"
BOT = {"login": alert.BOT_LOGIN}


def run(run_id: int, conclusion: str, started: str, attempt: int = 1, **extra: str) -> dict:
    return {"id": run_id, "run_attempt": attempt, "conclusion": conclusion, "run_started_at": started, **extra}


def drift_run(run_id: int, conclusion: str, started: str, event: str = "schedule", branch: str = "main") -> dict:
    return run(run_id, conclusion, started, event=event, head_branch=branch)


def issue(number: int, body: str, login: str = alert.BOT_LOGIN, title: str = alert.ISSUE_TITLE) -> dict:
    return {"number": number, "title": title, "body": body, "user": {"login": login}}


class FakeGh:
    def __init__(self, runs: list[dict], issues: list[dict] | None = None, comments=None, jobs_fail=False,
                 held=()) -> None:
        self.runs, self.issues, self.comments, self.jobs_fail = runs, issues or [], comments or {}, jobs_fail
        self.held = set(held)
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> str:
        self.calls.append(args)
        target = args[-1]
        if args[0] == "api" and "/actions/workflows/" in target:
            return json.dumps({"workflow_runs": self.runs})
        if args[0] == "api" and "/attempts/" in target:
            if self.jobs_fail:
                raise subprocess.CalledProcessError(1, args)
            if int(target.split("/runs/")[1].split("/")[0]) in self.held:
                return json.dumps({"jobs": [
                    {"name": "evaluate", "conclusion": "failure", "steps": [
                        {"name": "Classify the final attempt's infrastructure", "conclusion": "success"},
                        {"name": alert.HOLD_STEP, "conclusion": "failure"}]},
                    {"name": "evaluation_state", "conclusion": "skipped", "steps": []},
                ]})
            return json.dumps({"jobs": [
                {"name": "evaluate", "conclusion": "success", "steps": []},
                {"name": "evaluation_state", "conclusion": "failure",
                 "steps": [{"name": "Build trusted evaluation completion", "conclusion": "failure"}]},
            ]})
        if args[0] == "api" and target.startswith(f"repos/{REPO}/issues?"):
            return json.dumps([self.issues])
        if args[0] == "api" and "/comments" in target:
            number = int(target.split("/issues/")[1].split("/")[0])
            return json.dumps([self.comments.get(number, [])])
        return ""

    def created_body(self) -> str:
        create = next(c for c in self.calls if c[:2] == ["issue", "create"])
        return create[create.index("--body") + 1]


class AlertDispatchLaneTests(unittest.TestCase):
    def test_runs_held_for_infrastructure_neither_alert_nor_recover(self) -> None:
        # Held runs recorded nothing; the runner-pool watchdog owns them.
        fake = FakeGh([run(3, "failure", "2026-10-07T03:00:00Z"), run(2, "success", "2026-10-07T02:00:00Z")],
                      held={3})
        with mock.patch.object(alert, "gh", fake):
            self.assertEqual(alert.reconcile(REPO, "@kim-em"), "healthy")
        # A real failure behind a held run still alerts, and lists only itself.
        fake = FakeGh([run(4, "failure", "2026-10-07T04:00:00Z"), run(3, "failure", "2026-10-07T03:00:00Z"),
                       run(2, "success", "2026-10-07T02:00:00Z")], held={4})
        with mock.patch.object(alert, "gh", fake):
            self.assertEqual(alert.reconcile(REPO, "@kim-em"), "opened")
        body = fake.created_body()
        self.assertIn("actions/runs/3/attempts/1", body)
        self.assertNotIn("actions/runs/4/", body)
        # An open incident is not closed by a newer held run.
        fake = FakeGh([run(5, "failure", "2026-10-07T05:00:00Z"), run(4, "failure", "2026-10-07T04:00:00Z")],
                      issues=[issue(9, alert.ISSUE_MARKER)], held={5})
        with mock.patch.object(alert, "gh", fake):
            alert.reconcile(REPO, "@kim-em")
        self.assertFalse(any(call[:2] == ["issue", "close"] for call in fake.calls))

    def test_latest_failure_opens_a_marked_issue_listing_runs_since_last_success(self) -> None:
        fake = FakeGh([run(3, "failure", "2026-10-07T03:00:00Z"), run(2, "failure", "2026-10-07T02:00:00Z"),
                       run(1, "success", "2026-10-07T01:00:00Z"), run(0, "failure", "2026-10-07T00:00:00Z")])
        with mock.patch.object(alert, "gh", fake):
            self.assertEqual(alert.reconcile(REPO, "@kim-em"), "opened")
        body = fake.created_body()
        self.assertTrue(body.startswith(alert.ISSUE_MARKER))
        self.assertIn("@kim-em", body)
        self.assertIn(alert.run_marker(3, 1), body)
        self.assertIn(alert.run_marker(2, 1), body)
        self.assertNotIn(alert.run_marker(0, 1), body)
        self.assertIn("`evaluation_state`: `Build trusted evaluation completion`", body)
        self.assertIn(f"https://github.com/{REPO}/actions/runs/3/attempts/1", body)

    def test_missing_job_details_do_not_block_the_alert(self) -> None:
        fake = FakeGh([run(3, "timed_out", "2026-10-07T03:00:00Z")], jobs_fail=True)
        with mock.patch.object(alert, "gh", fake):
            self.assertEqual(alert.reconcile(REPO, "@kim-em"), "opened")
        self.assertIn("job details unavailable", fake.created_body())

    def test_reconcile_is_idempotent_and_records_new_failures_once(self) -> None:
        existing = issue(7, f"{alert.ISSUE_MARKER}\nFailed runs:\n{alert.run_marker(2, 1)}\n- x")
        runs = [run(3, "failure", "2026-10-07T03:00:00Z"), run(2, "failure", "2026-10-07T02:00:00Z")]
        fake = FakeGh(runs, [existing])
        with mock.patch.object(alert, "gh", fake):
            self.assertEqual(alert.reconcile(REPO, "@kim-em"), "recorded_1")
        comment = next(c for c in fake.calls if c[:2] == ["issue", "comment"])
        self.assertIn(alert.run_marker(3, 1), comment[comment.index("--body") + 1])
        fake = FakeGh(runs, [existing], comments={7: [{"user": BOT, "body": alert.run_marker(3, 1)}]})
        with mock.patch.object(alert, "gh", fake):
            self.assertEqual(alert.reconcile(REPO, "@kim-em"), "recorded_0")
        self.assertFalse([c for c in fake.calls if c[:2] in (["issue", "comment"], ["issue", "create"])])

    def test_success_closes_only_owned_incidents_and_duplicates_collapse(self) -> None:
        human = issue(5, "I typed this title myself", login="alice")
        unmarked_bot = issue(6, "no marker")
        owned = [issue(8, alert.ISSUE_MARKER), issue(7, alert.ISSUE_MARKER)]
        fake = FakeGh([run(4, "success", "2026-10-07T04:00:00Z")], [human, unmarked_bot, *owned])
        with mock.patch.object(alert, "gh", fake):
            self.assertEqual(alert.reconcile(REPO, "@kim-em"), "closed")
        closed = sorted(c[2] for c in fake.calls if c[:2] == ["issue", "close"])
        self.assertEqual(closed, ["7", "8"])
        fake = FakeGh([run(4, "failure", "2026-10-07T04:00:00Z")], [human, *owned])
        with mock.patch.object(alert, "gh", fake):
            self.assertEqual(alert.reconcile(REPO, "@kim-em"), "recorded_1")
        closed = [c for c in fake.calls if c[:2] == ["issue", "close"]]
        self.assertEqual([c[2] for c in closed], ["8"])
        self.assertIn("Duplicate of #7", closed[0][closed[0].index("--comment") + 1])

    def test_healthy_lane_and_cancellations_change_nothing(self) -> None:
        fake = FakeGh([run(4, "success", "2026-10-07T04:00:00Z")])
        with mock.patch.object(alert, "gh", fake):
            self.assertEqual(alert.reconcile(REPO, "@kim-em"), "healthy")
        fake = FakeGh([run(5, "cancelled", "2026-10-07T05:00:00Z"), run(4, "success", "2026-10-07T04:00:00Z")])
        with mock.patch.object(alert, "gh", fake):
            self.assertEqual(alert.reconcile(REPO, "@kim-em"), "latest_cancelled")
        self.assertFalse([c for c in fake.calls if c[0] == "issue"])

    def test_toolchain_drift_lane_opens_its_own_incident_from_main_runs_only(self) -> None:
        lane = alert.TOOLCHAIN_DRIFT
        # A failing pull request run, or a run on another branch, is not a drift signal.
        fake = FakeGh([drift_run(5, "failure", "2026-12-18T05:00:00Z", event="pull_request"),
                       drift_run(4, "failure", "2026-12-18T04:00:00Z", event="workflow_dispatch", branch="topic"),
                       drift_run(3, "success", "2026-12-18T03:00:00Z")],
                      issues=[issue(9, alert.ISSUE_MARKER)])
        with mock.patch.object(alert, "gh", fake):
            self.assertEqual(alert.reconcile(REPO, "@kim-em", lane), "healthy")
        listing = next(c for c in fake.calls if "/actions/workflows/" in c[-1])[-1]
        self.assertIn("/workflows/toolchain-selector-drift.yml/runs?branch=main&", listing)
        # The dispatch-lane incident is not this lane's to close.
        self.assertFalse([c for c in fake.calls if c[0] == "issue"])

        fake = FakeGh([drift_run(7, "failure", "2026-12-18T07:00:00Z", event="workflow_dispatch"),
                       drift_run(6, "failure", "2026-12-18T06:00:00Z"),
                       drift_run(3, "success", "2026-12-18T03:00:00Z")],
                      issues=[issue(9, alert.ISSUE_MARKER)])
        with mock.patch.object(alert, "gh", fake):
            self.assertEqual(alert.reconcile(REPO, "@kim-em", lane), "opened")
        create = next(c for c in fake.calls if c[:2] == ["issue", "create"])
        self.assertEqual(create[create.index("--title") + 1], lane.title)
        body = fake.created_body()
        self.assertTrue(body.startswith(lane.marker))
        self.assertIn("SOURCE_TOOLCHAIN_CHECK_MODE", body)
        self.assertIn(alert.run_marker(7, 1, lane), body)
        self.assertIn(alert.run_marker(6, 1, lane), body)
        self.assertNotIn("dispatch-lane-run", body)

    def test_toolchain_drift_lane_records_and_recovers_with_its_own_markers(self) -> None:
        lane = alert.TOOLCHAIN_DRIFT
        existing = issue(11, f"{lane.marker}\nFailed runs:\n{alert.run_marker(6, 1, lane)}\n- x", title=lane.title)
        # A dispatch-lane marker with the same run id does not count as recorded here.
        fake = FakeGh([drift_run(7, "failure", "2026-12-18T07:00:00Z"), drift_run(6, "failure", "2026-12-18T06:00:00Z")],
                      [existing], comments={11: [{"user": BOT, "body": alert.run_marker(7, 1)}]})
        with mock.patch.object(alert, "gh", fake):
            self.assertEqual(alert.reconcile(REPO, "@kim-em", lane), "recorded_1")
        fake = FakeGh([drift_run(8, "success", "2026-12-18T08:00:00Z")], [existing])
        with mock.patch.object(alert, "gh", fake):
            self.assertEqual(alert.reconcile(REPO, "@kim-em", lane), "closed")
        close = next(c for c in fake.calls if c[:2] == ["issue", "close"])
        self.assertEqual(close[2], "11")
        self.assertIn(alert.run_marker(8, 1, lane), close[close.index("--comment") + 1])

    def test_main_validates_the_repository(self) -> None:
        self.assertEqual(alert.main(["--repository", "not a repo"]), 2)
        with mock.patch.object(alert, "gh", FakeGh([])):
            self.assertEqual(alert.main(["--repository", REPO]), 0)
        with mock.patch.object(alert, "gh", FakeGh([])):
            self.assertEqual(alert.main(["--repository", REPO, "--lane", "toolchain-drift"]), 0)


if __name__ == "__main__":
    unittest.main()
