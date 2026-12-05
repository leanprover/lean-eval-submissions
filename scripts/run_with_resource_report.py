#!/usr/bin/env python3
"""Run evaluation, streaming its output and detecting resource failures.

The report contains no submitted source. OOM counters cover descendants even
when Lake turns a killed compiler into an ordinary nonzero proof verdict.
Runner/job deaths are handled separately by the trusted retry-decision job.

A cgroup OOM kill ends the evaluation immediately. Lake comparator runs every
configured kernel even after one has failed, so without this a NanoDa OOM kill
is followed by hours of Lean kernel checking whose verdict cannot change the
already failed outcome.

On a shared host (`--shared-host`, the BAIF slots) the job's own cgroup carries
the attempt's memory limit. Reaching that limit raises the cgroup's `oom`
counter as well as `oom_kill`, which is the submission's own `out_of_memory`.
A kill while `oom` stays unchanged came from outside the attempt (the shared
slice limit or host-wide OOM under load) and is reported as
`host_memory_pressure`, an infrastructure failure that is retried rather than
escalated or charged to the submission.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import signal
import subprocess
import sys
import threading
import time

RESOURCE_FAILURE = 75
# How often to sample the cgroup OOM counter, and how long the evaluation has
# to exit after SIGTERM before it is killed.
DEFAULT_OOM_POLL_SECONDS = 15.0
OOM_STOP_GRACE_SECONDS = 10.0
# Match diagnostics, not incidental mentions of memory in Lean source paths.
RESOURCE_ERROR = re.compile(
    r"out of memory|cannot allocate memory|std::bad_alloc|"
    r"(?:exited|exit(?:ed)? with(?: code)?|exit code)[: ]+(?:137|143|-9|-15)\b|"
    r"terminated by signal (?:9|15)\b|\bSIGKILL\b",
    re.IGNORECASE,
)


def own_cgroup_events() -> pathlib.Path | None:
    try:
        for line in pathlib.Path('/proc/self/cgroup').read_text().splitlines():
            if line.startswith('0::'):
                return pathlib.Path('/sys/fs/cgroup') / line[3:].lstrip('/') / 'memory.events'
    except OSError:
        pass
    return None


def _event(path: pathlib.Path, name: str) -> int:
    try:
        values = dict(line.split() for line in path.read_text().splitlines())
        return int(values.get(name, '0'))
    except (OSError, ValueError):
        return 0


def oom_count() -> int:
    """Read the process's cgroup and the namespace root, if available."""
    paths = {pathlib.Path('/sys/fs/cgroup/memory.events')}
    own = own_cgroup_events()
    if own is not None:
        paths.add(own)
    return max(_event(path, 'oom_kill') for path in paths)


def limit_oom_count() -> int:
    """How often the job's own cgroup (or a descendant) reached its memory limit."""
    own = own_cgroup_events()
    return 0 if own is None else _event(own, 'oom')


def all_attempts_passed(summary: pathlib.Path | None) -> bool:
    if summary is None:
        return False
    try:
        evaluation = json.loads(summary.read_text())['run_eval']
        return evaluation['attempted_problems'] == evaluation['succeeded_problems']
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _stop_on_oom(child: subprocess.Popen, before: int, poll_seconds: float,
                 finished: threading.Event, stopped: threading.Event) -> None:
    """Terminate the evaluation as soon as the cgroup records a new OOM kill."""
    while not finished.wait(poll_seconds):
        if oom_count() <= before:
            continue
        stopped.set()
        print('run_with_resource_report: cgroup OOM kill detected; stopping evaluation',
              file=sys.stderr, flush=True)
        # The direct child is GNU timeout, which forwards SIGTERM to the whole
        # evaluation process group and sends SIGKILL after --kill-after.
        child.send_signal(signal.SIGTERM)
        if not finished.wait(OOM_STOP_GRACE_SECONDS + 5):
            child.kill()
        return


def run(command: list[str], report: pathlib.Path, timeout_seconds: int | None = None,
        summary: pathlib.Path | None = None, oom_poll_seconds: float | None = None,
        shared_host: bool = False) -> int:
    before = oom_count()
    limit_before = limit_oom_count()
    resource_diagnostic = False
    if timeout_seconds is not None or oom_poll_seconds is not None:
        # GNU timeout terminates the process group, including descendants that
        # might otherwise keep the output pipe open after the parent exits.
        # A zero duration disables the deadline but keeps the group forwarding.
        seconds = 0 if timeout_seconds is None else max(1, timeout_seconds)
        command = ['timeout', f'--kill-after={int(OOM_STOP_GRACE_SECONDS)}s', str(seconds),
                   *command]
    child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    assert child.stdout is not None
    finished = threading.Event()
    stopped = threading.Event()
    watchdog = None
    if oom_poll_seconds is not None:
        watchdog = threading.Thread(
            target=_stop_on_oom, args=(child, before, oom_poll_seconds, finished, stopped),
            daemon=True)
        watchdog.start()
    try:
        # Fixed-size reads avoid buffering a submission's arbitrarily long line.
        tail = b''
        while chunk := child.stdout.read1(4096):
            sys.stdout.buffer.write(chunk)
            sys.stdout.buffer.flush()
            sample = tail + chunk
            resource_diagnostic |= RESOURCE_ERROR.search(sample.decode(errors='replace')) is not None
            tail = sample[-256:]
        child.stdout.close()
        code = child.wait()
    finally:
        finished.set()
        if watchdog is not None:
            watchdog.join()
    killed = code in {-9, -15, 137, 143}
    oom = stopped.is_set() or oom_count() > before
    timed_out = timeout_seconds is not None and code == 124 and not stopped.is_set()
    if oom and shared_host and limit_oom_count() <= limit_before:
        oom_reason = 'host_memory_pressure'
    else:
        oom_reason = 'out_of_memory'
    reason = ('evaluation_timeout' if timed_out else oom_reason if oom
              else 'process_killed' if killed else 'resource_diagnostic' if resource_diagnostic else None)
    # Submitted code can print resource-looking text. A completed, fully
    # successful evaluation takes precedence over those heuristic signals.
    if code == 0 and all_attempts_passed(summary) and not stopped.is_set():
        reason = None
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps({'exit_code': code, 'resource_reason': reason}) + '\n')
    return RESOURCE_FAILURE if reason else (code if code >= 0 else 128 - code)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', type=pathlib.Path, required=True)
    parser.add_argument('--deadline', type=int, help='evaluation deadline as Unix seconds')
    parser.add_argument('--summary', type=pathlib.Path, help='trusted evaluation summary')
    parser.add_argument('--oom-poll-seconds', type=float, default=DEFAULT_OOM_POLL_SECONDS,
                        help='stop at the first new cgroup OOM kill; 0 disables')
    parser.add_argument('--shared-host', action='store_true',
                        help='the job cgroup holds the attempt memory limit on a shared host')
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    if not command:
        parser.error('a command is required')
    seconds = None if args.deadline is None else args.deadline - int(time.time())
    poll = args.oom_poll_seconds if args.oom_poll_seconds > 0 else None
    return run(command, args.report, seconds, args.summary, poll, args.shared_host)


if __name__ == '__main__':
    raise SystemExit(main())
