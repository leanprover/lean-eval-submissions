from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'scripts'))
from large_runner_retry import allowlisted, decide, infrastructure_failure, receipt_from  # noqa: E402
import run_with_resource_report  # noqa: E402

GB = run_with_resource_report.GB


def job(conclusion: str = 'success', step: str = 'success') -> dict:
    return {'name': 'evaluate_standard / evaluate', 'conclusion': conclusion,
            'steps': [{'name': 'Run evaluate_submission.py', 'conclusion': step}]}


class RetryTests(unittest.TestCase):
    def test_committed_allowlist_is_valid(self) -> None:
        entries = json.loads((ROOT / 'configuration/large-runner-allowlist.json').read_text())
        allowlisted('test-user', entries)

    def test_cgroup_oom_is_detected_when_child_returns_no_diagnostic(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            report = pathlib.Path(directory) / 'report.json'
            with patch.object(run_with_resource_report, 'oom_count', side_effect=[0, 1]):
                result = run_with_resource_report.run([sys.executable, '-c', 'pass'], report)
            self.assertEqual(result, 75)
            self.assertEqual(json.loads(report.read_text())['resource_reason'], 'out_of_memory')

    def test_empty_policy_blocks_escalation_with_actionable_message(self) -> None:
        result = decide('alice', [], job('failure', 'failure'),
                        {'resource_reason': 'out_of_memory'})
        self.assertFalse(result['retry'])
        self.assertTrue(result['allowlist_required'])
        self.assertIn('Kim Morrison', result['message'])
        self.assertIn('GitHub username', result['message'])

    def test_membership_uses_the_full_case_insensitive_login(self) -> None:
        self.assertTrue(allowlisted('Alice', ['aLiCe']))
        self.assertFalse(allowlisted('alice-other', ['alice']))
        with self.assertRaises(ValueError):
            allowlisted('alice', 'alice')

    def test_ordinary_bad_proof_never_retries_or_requests_access(self) -> None:
        for entries in ([], ['alice']):
            result = decide('alice', entries, job())
            self.assertFalse(result['retry'])
            self.assertFalse(result['allowlist_required'])

    def test_success_does_not_depend_on_policy_or_unrelated_logs(self) -> None:
        self.assertFalse(decide('app[bot]', 'malformed policy', job())['retry'])

    def test_nested_resource_report_retries_a_failed_attempt(self) -> None:
        self.assertTrue(decide('alice', ['alice'], job('failure', 'failure'),
                               {'resource_reason': 'out_of_memory'})['retry'])

    def test_dead_runner_needs_no_artifact(self) -> None:
        result = decide('alice', ['alice'], job('failure', 'cancelled'))
        self.assertTrue(result['retry'])

    def test_timeout_and_unexpected_job_interruption_retry(self) -> None:
        self.assertTrue(decide('alice', ['alice'], job('timed_out', 'failure'))['retry'])
        self.assertTrue(decide('alice', ['alice'], job('cancelled', 'cancelled'))['retry'])
        workflow = (ROOT / '.github/workflows/submission.yml').read_text()
        escalation = workflow.split('\n  escalation:', 1)[1].split('\n  evaluate_large:', 1)[0]
        self.assertIn('!cancelled()', escalation)

    def test_deadline_returns_a_resource_report_instead_of_cancelling_the_job(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            report = pathlib.Path(directory) / 'timeout.json'
            code = run_with_resource_report.run(
                [sys.executable, '-c', 'import time; time.sleep(60)'], report, timeout_seconds=1,
            )
            self.assertEqual(code, 75)
            self.assertEqual(json.loads(report.read_text())['resource_reason'], 'evaluation_timeout')

    def test_oom_kill_stops_the_whole_evaluation_instead_of_waiting(self) -> None:
        # Lake comparator keeps running the Lean kernel after NanoDa is
        # OOM-killed. The first new cgroup OOM kill must end the attempt,
        # including descendants that hold the output pipe open.
        counts = iter([0])

        def oom_count() -> int:
            return next(counts, 1)

        child = ('import subprocess, sys, time; '
                 'subprocess.Popen(["sleep", "120"]); print("started", flush=True); '
                 'time.sleep(120)')
        with tempfile.TemporaryDirectory() as directory:
            report = pathlib.Path(directory) / 'oom.json'
            started = time.monotonic()
            with patch.object(run_with_resource_report, 'oom_count', side_effect=oom_count):
                code = run_with_resource_report.run(
                    [sys.executable, '-c', child], report, timeout_seconds=600,
                    oom_poll_seconds=0.1,
                )
            self.assertLess(time.monotonic() - started, 30)
            self.assertEqual(code, 75)
            self.assertEqual(json.loads(report.read_text())['resource_reason'], 'out_of_memory')

    def test_oom_watchdog_without_deadline_and_quiet_cgroup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            report = pathlib.Path(directory) / 'ok.json'
            with patch.object(run_with_resource_report, 'oom_count', return_value=0):
                code = run_with_resource_report.run(
                    [sys.executable, '-c', 'pass'], report, oom_poll_seconds=0.05)
            self.assertEqual(code, 0)
            self.assertIsNone(json.loads(report.read_text())['resource_reason'])

    def test_preflight_and_heartbeat_failures_do_not_buy_more_ram(self) -> None:
        preflight = {'conclusion': 'failure', 'steps': [
            {'name': 'Run evaluate_submission.py', 'conclusion': 'skipped'}]}
        for details, log in ((preflight, 'exit code 137'),
                             (job(), 'maximum number of heartbeats has been reached')):
            self.assertFalse(decide('alice', ['alice'], details)['retry'])

    def test_real_child_signal_and_nested_allocation_diagnostic(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            report = pathlib.Path(directory) / 'resource.json'
            for code in (
                'import os, signal; os.kill(os.getpid(), signal.SIGKILL)',
                'print("error: cannot allocate memory"); raise SystemExit(0)',
            ):
                result = subprocess.run([
                    sys.executable, str(ROOT / 'scripts/run_with_resource_report.py'),
                    '--report', str(report), '--', sys.executable, '-c', code,
                ], capture_output=True, check=False)
                self.assertEqual(result.returncode, 75)
                self.assertTrue(decide('alice', ['alice'], job('failure', 'failure'),
                                       json.loads(report.read_text()))['retry'])

    def test_passing_proofs_override_resource_text_and_oom_counters(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            summary = root / 'summary.json'
            report = root / 'report.json'
            summary.write_text(json.dumps({'run_eval': {
                'attempted_problems': 2, 'succeeded_problems': 2}}))
            with patch.object(run_with_resource_report, 'oom_count', side_effect=[0, 1]):
                code = run_with_resource_report.run(
                    [sys.executable, '-c', 'print("out of memory SIGKILL exit code 137")'],
                    report, summary=summary,
                )
            self.assertEqual(code, 0)
            self.assertIsNone(json.loads(report.read_text())['resource_reason'])
            summary.write_text(json.dumps({'run_eval': {
                'attempted_problems': 2, 'succeeded_problems': 1}}))
            code = run_with_resource_report.run(
                [sys.executable, '-c', 'print("error: exited with code -9")'],
                report, summary=summary,
            )
            self.assertEqual(code, 75)

    def test_infrastructure_failure_never_escalates_or_requests_access(self) -> None:
        # A held attempt or a lost runner leaves `succeeded` empty; shared-host
        # memory pressure sets the infrastructure flag. Neither is the
        # submission's fault, so neither buys a larger runner nor asks for the
        # allowlist, whatever the step conclusions or resource report say.
        for succeeded, flag in (('', ''), ('', 'false'), ('false', 'true')):
            self.assertTrue(infrastructure_failure(succeeded, flag))
            for entries in ([], ['alice']):
                result = decide('alice', entries, job('failure', 'cancelled'),
                                {'resource_reason': 'out_of_memory'},
                                infrastructure_failure(succeeded, flag))
                self.assertFalse(result['retry'])
                self.assertFalse(result['allowlist_required'])
                self.assertTrue(result['infrastructure_failure'])
        for succeeded in ('true', 'false'):
            self.assertFalse(infrastructure_failure(succeeded, 'false'))
        # Older callers that pass no attempt output keep the old behaviour.
        self.assertFalse(infrastructure_failure(None, ''))

    def test_cli_reports_infrastructure_without_reading_the_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / 'jobs.json').write_text(json.dumps({'jobs': [job('failure', 'cancelled')]}))
            (root / 'allowlist.json').write_text('not json')
            result = subprocess.run([
                sys.executable, str(ROOT / 'scripts/large_runner_retry.py'),
                '--submitter', 'alice', '--allowlist', str(root / 'allowlist.json'),
                '--jobs', str(root / 'jobs.json'), '--output', str(root / 'decision.json'),
                '--standard-succeeded', '', '--standard-infrastructure-failure', '',
            ], capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.split(), [
                'retry=false', 'allowlist_required=false', 'infrastructure_failure=true'])

    def test_cli_ignores_another_attempts_report_and_the_runner_pool_job(self) -> None:
        report = {'resource_exhausted': True, 'resource_reason': 'out_of_memory'}
        for attempt, expected in (('2', 'retry=true'), ('3', 'retry=false')):
            with tempfile.TemporaryDirectory() as directory:
                root = pathlib.Path(directory)
                # The runner_pool job sorts first and failed; only the
                # evaluate job's conclusion counts.
                pool = {'name': 'evaluate_standard / runner_pool', 'conclusion': 'success', 'steps': []}
                (root / 'jobs.json').write_text(json.dumps({'jobs': [pool, job('failure', 'failure')]}))
                (root / 'allowlist.json').write_text(json.dumps(['alice']))
                (root / 'report.json').write_text(json.dumps(report))
                (root / 'receipt.json').write_text(json.dumps({'workflow_run_attempt': 2}))
                result = subprocess.run([
                    sys.executable, str(ROOT / 'scripts/large_runner_retry.py'),
                    '--submitter', 'alice', '--allowlist', str(root / 'allowlist.json'),
                    '--jobs', str(root / 'jobs.json'), '--report', str(root / 'report.json'),
                    '--output', str(root / 'decision.json'),
                    '--standard-succeeded', 'false', '--standard-infrastructure-failure', 'false',
                    '--receipt', str(root / 'receipt.json'), '--expected-run-attempt', attempt,
                ], capture_output=True, text=True, check=True)
                self.assertEqual(result.stdout.split()[0], expected, attempt)

    def test_receipt_binding(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            receipt = pathlib.Path(directory) / 'receipt.json'
            self.assertFalse(receipt_from(receipt, '1'))
            self.assertFalse(receipt_from(None, '1'))
            receipt.write_text('{')
            self.assertFalse(receipt_from(receipt, '1'))
            receipt.write_text(json.dumps({'workflow_run_attempt': 1}))
            self.assertTrue(receipt_from(receipt, '1'))
            self.assertFalse(receipt_from(receipt, '2'))

    def test_shared_host_tells_own_limit_from_external_memory_pressure(self) -> None:
        # BAIF: the job cgroup holds the attempt's limit. Its `oom` counter
        # grows only when the attempt reaches that limit itself.
        cases = (
            # A kill without a limit hit came from the slice or the host.
            (True, [0, 0], 'host_memory_pressure'),
            # The attempt reached its own limit.
            (True, [0, 1], 'out_of_memory'),
            # Elsewhere the whole machine is the attempt's limit.
            (False, [0, 0], 'out_of_memory'),
        )
        for shared_host, limit, expected in cases:
            limit_counts = iter(limit)
            with tempfile.TemporaryDirectory() as directory:
                report = pathlib.Path(directory) / 'report.json'
                with patch.object(run_with_resource_report, 'oom_count', side_effect=[0, 1]), \
                        patch.object(run_with_resource_report, 'limit_oom_count',
                                     side_effect=lambda: next(limit_counts, limit[-1])):
                    code = run_with_resource_report.run(
                        [sys.executable, '-c', 'pass'], report, shared_host=shared_host)
                self.assertEqual(code, 75)
                self.assertEqual(json.loads(report.read_text())['resource_reason'], expected)

    def test_limit_counter_reads_the_job_cgroup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            events = pathlib.Path(directory) / 'memory.events'
            events.write_text('low 0\nhigh 3\nmax 2\noom 2\noom_kill 5\noom_group_kill 0\n')
            with patch.object(run_with_resource_report, 'own_cgroup_events', return_value=events):
                self.assertEqual(run_with_resource_report.limit_oom_count(), 2)
            with patch.object(run_with_resource_report, 'own_cgroup_events', return_value=None):
                self.assertEqual(run_with_resource_report.limit_oom_count(), 0)

    def run_with_disk(self, available_at_start: int, available_later: int,
                      child: str = 'import time; time.sleep(120)',
                      min_budget: int = 20 * GB) -> tuple[int, dict, float]:
        # One 250 GB disk with the default 8 GB reserve.
        disk = run_with_resource_report.WatchedDisk('/watched', 250 * GB, 8 * GB, available_at_start)
        with tempfile.TemporaryDirectory() as directory:
            report = pathlib.Path(directory) / 'disk.json'
            started = time.monotonic()
            with patch.object(run_with_resource_report, 'oom_count', return_value=0), \
                    patch.object(run_with_resource_report, 'disk_usage',
                                 return_value=(250 * GB, available_later)):
                code = run_with_resource_report.run(
                    [sys.executable, '-c', child], report, timeout_seconds=600,
                    oom_poll_seconds=0.1, disks=[disk], disk_poll_seconds=0.1,
                    disk_min_budget=min_budget)
            return code, json.loads(report.read_text()), time.monotonic() - started

    def test_a_build_filling_the_disk_is_stopped_as_its_own_resource_failure(self) -> None:
        # The evaluation started with 240 GB free and then used all but the
        # reserve: stop it before the runner process runs out of disk.
        code, report, elapsed = self.run_with_disk(240 * GB, 7 * GB)
        self.assertLess(elapsed, 30)
        self.assertEqual(code, 75)
        self.assertEqual(report['resource_reason'], 'disk_limit_exceeded')
        self.assertEqual(report['disk'], {'limit_bytes': 232 * GB, 'reserve_bytes': 8 * GB,
                                          'available_at_start_bytes': 240 * GB,
                                          'total_bytes': 250 * GB})
        result = decide('alice', ['alice'], job('failure', 'failure'), report)
        self.assertEqual((result['retry'], result['allowlist_required'],
                          result['infrastructure_failure']), (False, False, False))
        self.assertEqual(result['resource_reason'], 'disk_limit_exceeded')
        self.assertIn('exceeded the evaluation disk limit (about 232 GB)', result['message'])

    def test_a_disk_already_short_at_the_start_is_infrastructure(self) -> None:
        # Only 18 GB above the reserve when the evaluation started: the runner
        # did not offer the evaluation its disk, whatever filled the rest.
        code, report, _ = self.run_with_disk(26 * GB, 1 * GB)
        self.assertEqual(code, 75)
        self.assertEqual(report['resource_reason'], 'host_disk_pressure')
        self.assertEqual(report['disk']['limit_bytes'], 18 * GB)
        for entries in ([], ['alice']):
            result = decide('alice', entries, job('failure', 'failure'), report)
            self.assertEqual((result['retry'], result['allowlist_required'],
                              result['infrastructure_failure']), (False, False, True))
        # The minimum budget is the caller's (BAIF asks for 60 GB, so with the
        # 8 GB reserve an evaluation needs 68 GB available at the start).
        _, report, _ = self.run_with_disk(68 * GB - 1, 1 * GB, min_budget=60 * GB)
        self.assertEqual(report['resource_reason'], 'host_disk_pressure')
        _, report, _ = self.run_with_disk(68 * GB, 1 * GB, min_budget=60 * GB)
        self.assertEqual(report['resource_reason'], 'disk_limit_exceeded')

    def test_disk_watch_leaves_ordinary_evaluations_alone(self) -> None:
        for child, expected_code in (('pass', 0), ('raise SystemExit(1)', 1)):
            code, report, _ = self.run_with_disk(240 * GB, 100 * GB, child=child)
            self.assertEqual(code, expected_code)
            self.assertIsNone(report['resource_reason'])
            self.assertNotIn('disk', report)

    def test_a_full_disk_outranks_a_concurrent_oom_and_never_escalates(self) -> None:
        # The large tier has more memory but less disk: an OOM counted while
        # the disk was full must not buy a larger runner.
        disk = run_with_resource_report.WatchedDisk('/watched', 250 * GB, 8 * GB, 240 * GB)
        with tempfile.TemporaryDirectory() as directory:
            report = pathlib.Path(directory) / 'both.json'
            with patch.object(run_with_resource_report, 'oom_count', side_effect=[0, 1]), \
                    patch.object(run_with_resource_report, 'disk_usage', return_value=(250 * GB, 0)):
                run_with_resource_report.run(
                    [sys.executable, '-c', 'import time; time.sleep(120)'], report,
                    timeout_seconds=600, disks=[disk], disk_poll_seconds=0.1)
            document = json.loads(report.read_text())
        self.assertEqual(document['resource_reason'], 'disk_limit_exceeded')
        self.assertFalse(decide('alice', ['alice'], job('failure', 'failure'), document)['retry'])

    def test_a_disk_short_before_launch_is_infrastructure_without_running(self) -> None:
        disk = run_with_resource_report.WatchedDisk('/watched', 250 * GB, 8 * GB, 1 * GB)
        with tempfile.TemporaryDirectory() as directory:
            report = pathlib.Path(directory) / 'short.json'
            marker = pathlib.Path(directory) / 'ran'
            code = run_with_resource_report.run(
                [sys.executable, '-c', f'open({str(marker)!r}, "w")'], report, disks=[disk])
            self.assertFalse(marker.exists())
            self.assertEqual(code, 75)
            self.assertEqual(json.loads(report.read_text())['resource_reason'], 'host_disk_pressure')

    def test_a_disk_filled_between_polls_is_caught_when_the_build_fails(self) -> None:
        # The build dies at once with ENOSPC, before the next poll.
        disk = run_with_resource_report.WatchedDisk('/watched', 250 * GB, 8 * GB, 240 * GB)
        readings = iter([(250 * GB, 200 * GB)])
        with tempfile.TemporaryDirectory() as directory:
            report = pathlib.Path(directory) / 'enospc.json'
            with patch.object(run_with_resource_report, 'oom_count', return_value=0), \
                    patch.object(run_with_resource_report, 'disk_usage',
                                 side_effect=lambda path: next(readings, (250 * GB, 1 * GB))):
                code = run_with_resource_report.run(
                    [sys.executable, '-c', 'print("No space left on device"); raise SystemExit(1)'],
                    report, disks=[disk], disk_poll_seconds=60)
            self.assertEqual(code, 75)
            self.assertEqual(json.loads(report.read_text())['resource_reason'], 'disk_limit_exceeded')

    def test_a_disk_stop_kills_descendants_that_ignore_sigterm(self) -> None:
        disk = run_with_resource_report.WatchedDisk('/watched', 250 * GB, 8 * GB, 240 * GB)
        child = ('import signal, subprocess, sys, time; '
                 'subprocess.Popen([sys.executable, "-c", "import signal, time; '
                 'signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)"]); '
                 'signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)')
        with tempfile.TemporaryDirectory() as directory:
            report = pathlib.Path(directory) / 'stubborn.json'
            started = time.monotonic()
            with patch.object(run_with_resource_report, 'oom_count', return_value=0), \
                    patch.object(run_with_resource_report, 'disk_usage',
                                 side_effect=[(250 * GB, 100 * GB)] + [(250 * GB, 0)] * 100):
                code = run_with_resource_report.run(
                    [sys.executable, '-c', child], report, timeout_seconds=600,
                    disks=[disk], disk_poll_seconds=0.5)
            self.assertLess(time.monotonic() - started, 10)
            self.assertEqual(code, 75)

    def test_watched_disks_reserve_space_for_the_runner(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            nested = pathlib.Path(directory) / 'nested'
            nested.mkdir()
            sizes = {directory: (400 * GB, 300 * GB)}
            with patch.object(run_with_resource_report, 'disk_usage',
                              side_effect=lambda path: sizes.get(path, (100 * GB, 50 * GB))):
                # The same filesystem is watched once; a missing path is skipped.
                disks = run_with_resource_report.watch_disks(
                    [directory, str(nested), str(nested / 'missing')], 8)
            self.assertEqual(disks, [run_with_resource_report.WatchedDisk(
                directory, 400 * GB, 8 * GB, 300 * GB)])
            # 2% of a large disk exceeds the 8 GB floor.
            with patch.object(run_with_resource_report, 'disk_usage',
                              return_value=(1000 * GB, 900 * GB)):
                disk, = run_with_resource_report.watch_disks([directory], 8)
            self.assertEqual((disk.reserve, disk.budget), (20 * GB, 880 * GB))

    def test_disk_watch_cli_reports_a_real_full_disk(self) -> None:
        # A reserve larger than any real disk: the first poll finds it full.
        with tempfile.TemporaryDirectory() as directory:
            report = pathlib.Path(directory) / 'report.json'
            result = subprocess.run([
                sys.executable, str(ROOT / 'scripts/run_with_resource_report.py'),
                '--report', str(report), '--disk-path', directory,
                '--disk-reserve-gb', '1000000', '--disk-poll-seconds', '0.1', '--',
                sys.executable, '-c', 'import time; time.sleep(120)',
            ], capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual(result.returncode, 75)
            self.assertEqual(json.loads(report.read_text())['resource_reason'], 'host_disk_pressure')
            self.assertIn('::error::', result.stdout)

    def test_cli_does_not_read_the_allowlist_for_a_disk_limit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / 'jobs.json').write_text(json.dumps({'jobs': [job('failure', 'failure')]}))
            (root / 'allowlist.json').write_text('not json')
            (root / 'report.json').write_text(json.dumps({
                'exit_code': -15, 'resource_reason': 'disk_limit_exceeded',
                'disk': {'limit_bytes': 300 * GB}}))
            result = subprocess.run([
                sys.executable, str(ROOT / 'scripts/large_runner_retry.py'),
                '--submitter', 'alice', '--allowlist', str(root / 'allowlist.json'),
                '--jobs', str(root / 'jobs.json'), '--report', str(root / 'report.json'),
                '--output', str(root / 'decision.json'),
                '--standard-succeeded', 'false', '--standard-infrastructure-failure', 'false',
            ], capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.split(), [
                'retry=false', 'allowlist_required=false', 'infrastructure_failure=false'])
            message = json.loads((root / 'decision.json').read_text())['message']
            self.assertIn('about 300 GB', message)

    def test_normalizer_selects_only_the_final_attempt(self) -> None:
        text = (ROOT / '.github/workflows/submission.yml').read_text()
        normalize = text.split('\n  evaluate:', 1)[1].split('\n  archive_server:', 1)[0]

        def step(name: str) -> str:
            body = normalize.split(f'      - name: {name}\n', 1)[1].split('\n      - name:', 1)[0]
            lines = []
            for line in body.split('        run: |\n', 1)[1].splitlines():
                if line.strip() and not line.startswith(' ' * 10):
                    break
                lines.append(line[10:])
            return '\n'.join(lines)

        classify = step("Classify the final attempt's infrastructure")
        require = step('Require a completed final evaluation')
        self.assertIn("if: steps.infrastructure.outputs.failure == 'true'",
                      normalize.split('      - name: Hold for infrastructure retry\n', 1)[1])
        cases = [
            # Standard success, large skipped.
            ('true', '', 'false', 'false', '', '', 'false', 0),
            # Failed standard then successful large: one successful outcome.
            ('false', 'true', 'true', 'false', '', '', 'false', 0),
            # Neither failed attempt nor blocked escalation publishes a verdict.
            ('false', 'false', 'true', 'false', '', '', 'false', 1),
            ('true', '', 'false', 'true', '', '', 'false', 1),
            ('true', '', '', '', '', '', 'false', 0),
            # Held or lost standard runner: infrastructure, never a verdict.
            ('', '', 'false', 'false', '', '', 'true', 1),
            # Shared-host memory pressure on the standard attempt.
            ('false', '', 'false', 'false', 'true', '', 'true', 1),
            # Held or lost large runner after escalation.
            ('false', '', 'true', 'false', '', '', 'true', 1),
            ('false', 'false', 'true', 'false', '', 'true', 'true', 1),
            # A standard pressure flag is irrelevant once the large attempt decided.
            ('false', 'true', 'true', 'false', 'true', 'false', 'false', 0),
        ]
        for (standard, large, retry, blocked, standard_infra, large_infra,
             expected_infra, expected) in cases:
            with tempfile.TemporaryDirectory() as directory:
                output = pathlib.Path(directory) / 'output'
                env = {**os.environ, 'STANDARD_SUCCEEDED': standard, 'LARGE_SUCCEEDED': large,
                       'RETRY': retry, 'ALLOWLIST_REQUIRED': blocked,
                       'STANDARD_INFRASTRUCTURE_FAILURE': standard_infra,
                       'LARGE_INFRASTRUCTURE_FAILURE': large_infra,
                       'GITHUB_OUTPUT': str(output)}
                subprocess.run(['bash', '-e', '-c', classify], env=env, check=True)
                infra = output.read_text().strip().removeprefix('failure=')
                self.assertEqual(infra, expected_infra, (standard, large, retry))
                code = 1 if infra == 'true' else subprocess.run(
                    ['bash', '-e', '-c', require], env=env).returncode
                self.assertEqual(code, expected, (standard, large, retry, blocked))
        large = text.split('\n  evaluate_large:', 1)[1].split('\n  evaluate:', 1)[0]
        self.assertIn("needs.escalation.outputs.retry == 'true'", large)
        self.assertNotIn('evaluate_large', large.split('uses:', 1)[0])
        self.assertIn('needs.archive.outputs.benchmark_commit', large)
        self.assertIn('needs.archive.outputs.source_metadata_sha256', large)


if __name__ == '__main__':
    unittest.main()
