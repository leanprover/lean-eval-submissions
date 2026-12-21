#!/usr/bin/env python3
"""Decide one larger-runner retry using authenticated submitter identity.

Run on a trusted runner after standard evaluation. The resource report and
GitHub step status suffice; no submitted log text is parsed by this controller.

An infrastructure failure of the standard attempt (held because no runner pool
serves it, runner lost, or killed by a shared host under memory pressure) is
neither a resource failure of the submission nor a reason to escalate: the
attempt is retried on the same tier by the runner-pool watchdog instead.

A build that exceeded the evaluation disk limit (`disk_limit_exceeded`) is the
submission's own resource failure but does not escalate either: the large
tier offers more memory and time, not more disk (BAIF large slots have smaller
disks than standard ones), so a large attempt would fill its disk again. The
standard attempt's failure becomes the final evaluation result instead.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re

try:
    from .run_with_resource_report import disk_limit_message
except ImportError:
    from run_with_resource_report import disk_limit_message

LOGIN = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?')
ALLOWLIST_MESSAGE = (
    'Your submission appears to need a larger runner. Larger-runner retries '
    'are available to allowlisted submitters. Please ask Kim Morrison '
    '(@kim-em) to add your GitHub username to the larger-runner allowlist, '
    'then resubmit. This is not a rejection of your proof.'
)
# Resource failures that a larger runner would not fix.
NOT_ESCALATED = {'disk_limit_exceeded'}
# Reported by the attempt itself; the attempt's infrastructure_failure output
# normally carries these already.
INFRASTRUCTURE_REASONS = {'host_memory_pressure', 'host_disk_pressure'}


def allowlisted(login: str, entries: object) -> bool:
    if not isinstance(entries, list) or any(
        not isinstance(entry, str) or LOGIN.fullmatch(entry) is None for entry in entries
    ):
        raise ValueError('allowlist must be an array of GitHub usernames')
    return login.casefold() in {entry.casefold() for entry in entries}


def resource_failure(job: dict, report: dict | None) -> str | None:
    if report and report.get('resource_reason'):
        return str(report['resource_reason'])
    evaluation = next((step for step in job.get('steps', [])
                       if step.get('name') == 'Run evaluate_submission.py'), {})
    status = evaluation.get('conclusion')
    if status in {'cancelled', 'timed_out'}:
        # The workflow's !cancelled() gate excludes user cancellation.
        return 'runner_interrupted'
    if status == 'failure' and job.get('conclusion') == 'timed_out':
        return 'evaluation_timeout'
    return None


def infrastructure_failure(succeeded: str | None, infrastructure: str | None) -> bool:
    """The attempt's runner never recorded an outcome, or reported host pressure.

    `succeeded` is the attempt's reusable-workflow output, written by an
    `always()` step on the runner itself. It is empty exactly when the attempt
    was held or its runner disappeared before the job finished.
    """
    if succeeded is None:
        return False
    return succeeded not in {'true', 'false'} or infrastructure == 'true'


def receipt_from(receipt: pathlib.Path | None, run_attempt: str) -> bool:
    try:
        value = json.loads(receipt.read_text()) if receipt else None
    except (OSError, ValueError):
        return False
    return isinstance(value, dict) and str(value.get('workflow_run_attempt')) == run_attempt


def escalating_failure(job: dict, report: dict | None) -> str | None:
    """The resource failure that would buy a larger runner, if any."""
    reason = resource_failure(job, report)
    return None if reason in NOT_ESCALATED | INFRASTRUCTURE_REASONS else reason


def decide(login: str, entries: object, job: dict, report: dict | None = None,
           infrastructure: bool = False) -> dict:
    reason = resource_failure(job, report)
    if infrastructure or reason in INFRASTRUCTURE_REASONS:
        return {
            'retry': False,
            'resource_reason': None,
            'allowlist_required': False,
            'infrastructure_failure': True,
            'message': ('The evaluation runner failed or was unavailable. This is not a '
                        'verdict on the submission; it will be evaluated again '
                        'automatically.'),
        }
    if reason in NOT_ESCALATED:
        disk = report.get('disk') if report else None
        return {
            'retry': False,
            'resource_reason': reason,
            'allowlist_required': False,
            'infrastructure_failure': False,
            'message': disk_limit_message(disk.get('limit_bytes') if isinstance(disk, dict) else None),
        }
    allowed = reason is not None and allowlisted(login, entries)
    blocked = reason is not None and not allowed
    return {
        'retry': reason is not None and allowed,
        'resource_reason': reason,
        'allowlist_required': blocked,
        'infrastructure_failure': False,
        'message': ALLOWLIST_MESSAGE if blocked else (
            'Retrying once on a larger runner.'
            if reason else ''
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--submitter', required=True)
    parser.add_argument('--allowlist', type=pathlib.Path, required=True)
    parser.add_argument('--jobs', type=pathlib.Path, required=True)
    parser.add_argument('--report', type=pathlib.Path)
    parser.add_argument('--output', type=pathlib.Path, required=True)
    parser.add_argument('--standard-succeeded',
                        help="the standard attempt's `succeeded` output, possibly empty")
    parser.add_argument('--standard-infrastructure-failure', default='')
    parser.add_argument('--receipt', type=pathlib.Path,
                        help="the standard attempt's evaluation-terminal.json")
    parser.add_argument('--expected-run-attempt',
                        help='run attempt that produced the standard outcome')
    args = parser.parse_args()
    infrastructure = infrastructure_failure(args.standard_succeeded,
                                            args.standard_infrastructure_failure)
    jobs = json.loads(args.jobs.read_text())['jobs']
    job = next((job for job in jobs if job['name'] == 'evaluate_standard / evaluate'), {})
    report = (json.loads(args.report.read_text())
              if args.report and args.report.is_file() else None)
    if args.expected_run_attempt is not None and not receipt_from(args.receipt, args.expected_run_attempt):
        # An older attempt's same-named artifact says nothing about this one.
        report = None
    entries = (json.loads(args.allowlist.read_text())
               if not infrastructure and escalating_failure(job, report) else [])
    result = decide(args.submitter, entries, job, report, infrastructure)
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print('retry=' + str(result['retry']).lower())
    print('allowlist_required=' + str(result['allowlist_required']).lower())
    print('infrastructure_failure=' + str(result['infrastructure_failure']).lower())
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
