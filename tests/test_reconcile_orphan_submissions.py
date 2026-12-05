from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import sys
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'scripts'))
import reconcile_orphan_submissions as reconciler  # noqa: E402

NOW = dt.datetime(2026, 11, 25, 9, 24, tzinfo=dt.timezone.utc)
CREATED = '2026-11-25T02:15:50Z'
REPO = 'leanprover/lean-eval-submissions'


def issue(number: int, comments: list[str] = (), title: str = '[submission]') -> dict:
    return {'number': number, 'title': title, 'createdAt': CREATED,
            'comments': [{'author': {'login': login}} for login in comments]}


def run(run_id: int, status: str, title: str = '[submission]') -> dict:
    return {'id': run_id, 'display_title': title, 'status': status,
            'html_url': f'https://github.com/{REPO}/actions/runs/{run_id}'}


class FakeGitHub:
    def __init__(self, issues: list[dict], runs: list[dict]) -> None:
        self.issues = issues
        self.runs = runs
        self.run_queries: list[list[str]] = []
        self.comments: dict[int, str] = {}
        self.closed: list[int] = []

    def gh(self, args: list[str]) -> str:
        if args[:2] == ['issue', 'list']:
            return json.dumps(self.issues)
        if args[0] == 'api':
            self.run_queries.append(args)
            return '\n'.join(json.dumps(value) for value in self.runs)
        if args[:2] == ['issue', 'comment']:
            self.comments[int(args[2])] = args[args.index('--body') + 1]
            return ''
        if args[:2] == ['issue', 'close']:
            self.closed.append(int(args[2]))
            return ''
        raise AssertionError(args)

    def reconcile(self) -> None:
        clock = type('Clock', (dt.datetime,), {'now': staticmethod(lambda tz=None: NOW)})
        env = {'REPO': REPO, 'SERVER_URL': 'https://github.com'}
        with patch.object(reconciler, 'gh', side_effect=self.gh), \
                patch.object(reconciler.dt, 'datetime', clock), \
                patch.dict(os.environ, env):
            reconciler.main()


class ReconcilerTests(unittest.TestCase):
    def test_identically_titled_issues_stay_open_while_any_candidate_run_is_live(self) -> None:
        # Regression: six `[submission]` issues filed seconds apart. The
        # newest run finished first; the reconciler used it for every issue
        # and closed the five whose larger-runner retries were still running.
        fake = FakeGitHub(
            [issue(number) for number in range(2242, 2248)],
            [run(45531695194, 'completed')]
            + [run(45531681696 + offset, 'in_progress') for offset in range(5)],
        )
        fake.reconcile()
        self.assertEqual(fake.closed, [])
        self.assertEqual(fake.comments, {})

    def test_graphql_bot_logins_count_as_a_response(self) -> None:
        fake = FakeGitHub([issue(1, ['github-actions']), issue(2, ['lean-eval-bot']),
                           issue(3, ['github-actions[bot]'])], [])
        fake.reconcile()
        self.assertEqual(fake.closed, [])
        self.assertEqual(fake.run_queries, [])

    def test_human_comment_does_not_hide_an_orphan(self) -> None:
        fake = FakeGitHub([issue(4, ['Vilin97'])], [])
        fake.reconcile()
        self.assertEqual(fake.closed, [4])
        self.assertIn('No matching workflow run was found', fake.comments[4])

    def test_run_query_is_scoped_to_issue_events_since_the_issue_was_created(self) -> None:
        fake = FakeGitHub([issue(5, title='[submission] unique')],
                          [run(7, 'completed', '[submission] unique'),
                           run(8, 'completed', '[submission] other')])
        fake.reconcile()
        query = fake.run_queries[0]
        self.assertIn('event=issues', query)
        self.assertIn('created=>=2026-11-25T02:10:50Z', query)
        self.assertIn('--paginate', query)
        self.assertEqual(fake.closed, [5])
        self.assertIn(f'https://github.com/{REPO}/actions/runs/7', fake.comments[5])

    def test_ambiguous_finished_runs_are_not_attributed_to_one_issue(self) -> None:
        fake = FakeGitHub([issue(6)], [run(10, 'completed'), run(11, 'completed')])
        fake.reconcile()
        self.assertEqual(fake.closed, [6])
        self.assertNotIn('/actions/runs/', fake.comments[6])
        self.assertIn('2 finished workflow runs share', fake.comments[6])

    def test_recent_issues_are_not_inspected(self) -> None:
        recent = issue(7)
        recent['createdAt'] = '2026-11-25T08:00:00Z'
        fake = FakeGitHub([recent], [])
        fake.reconcile()
        self.assertEqual((fake.closed, fake.run_queries), ([], []))


if __name__ == '__main__':
    unittest.main()
