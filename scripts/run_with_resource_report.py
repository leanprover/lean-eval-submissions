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

With `--disk-path`, the filesystem holding the build workspaces is watched as
well. A submission whose own build output fills the job's disk would otherwise
take the runner process down with it ("No space left on device"), which GitHub
reports as a lost runner: an infrastructure failure that records nothing and
is retried on the same tier. Instead the evaluation is stopped while a reserve
(`--disk-reserve-gb`, or 2% of the filesystem if larger) is still free, so the
runner can still write its logs, upload the report and record the result.

The stop is the submission's own `disk_limit_exceeded` only if the evaluation
started with at least `--disk-min-budget-gb` free above the reserve. Each job
owns its disk (a per-slot disk image on BAIF, the whole VM elsewhere), so with
that budget available at the start, the space that ran out was consumed while
the evaluation ran. A disk that was already nearly full when the evaluation
started points at the runner instead, and is reported as `host_disk_pressure`,
an infrastructure failure like `host_memory_pressure`.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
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
# Disk watch defaults. Bytes are decimal GB, as disk sizes are quoted. A disk
# stop kills the evaluation's process group at once, so the reserve must only
# absorb what is written during one poll interval: filling 8 GB in 2 seconds
# would take a sustained 4 GB/s, far beyond the build output observed filling
# slot disks (tens of MB/s) and beyond what the slot disks can write.
GB = 1_000_000_000
DEFAULT_DISK_POLL_SECONDS = 2.0
DEFAULT_DISK_RESERVE_GB = 8.0
DISK_RESERVE_FRACTION = 0.02
DEFAULT_DISK_MIN_BUDGET_GB = 20.0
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


@dataclasses.dataclass(frozen=True)
class WatchedDisk:
    """A filesystem the evaluation writes to, measured when it starts."""
    path: str
    total: int
    reserve: int
    available_at_start: int

    @property
    def budget(self) -> int:
        """Space the evaluation may use before it is stopped."""
        return max(0, self.available_at_start - self.reserve)


def disk_usage(path: str) -> tuple[int, int]:
    """Total size and space available to the (unprivileged) runner user."""
    stat = os.statvfs(path)
    return stat.f_blocks * stat.f_frsize, stat.f_bavail * stat.f_frsize


def watch_disks(paths: list[str], reserve_gb: float) -> list[WatchedDisk]:
    disks: list[WatchedDisk] = []
    devices: set[int] = set()
    for path in paths:
        try:
            device = os.stat(path).st_dev
            total, available = disk_usage(path)
        except OSError as error:
            print(f'run_with_resource_report: cannot watch disk at {path}: {error}',
                  file=sys.stderr, flush=True)
            continue
        if device in devices:
            continue
        devices.add(device)
        reserve = max(int(reserve_gb * GB), int(total * DISK_RESERVE_FRACTION))
        disks.append(WatchedDisk(path, total, reserve, available))
    return disks


def gigabytes(value: int) -> int:
    return round(value / GB)


def disk_limit_message(limit_bytes: object) -> str:
    """The user-facing explanation of a `disk_limit_exceeded` result."""
    size = (f' (about {gigabytes(limit_bytes)} GB)'
            if isinstance(limit_bytes, int) and not isinstance(limit_bytes, bool) else '')
    return (f'The build exceeded the evaluation disk limit{size}, so the evaluation '
            'was stopped. The submission could not be evaluated as submitted; reduce '
            'the size of its build output and resubmit.')


def all_attempts_passed(summary: pathlib.Path | None) -> bool:
    if summary is None:
        return False
    try:
        evaluation = json.loads(summary.read_text())['run_eval']
        return evaluation['attempted_problems'] == evaluation['succeeded_problems']
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _kill_group(child: subprocess.Popen) -> None:
    """SIGKILL the evaluation's process group, led by the wrapped child.

    Safe while the child is unreaped: its PID, and so the group ID, cannot be
    reused until `wait` collects it.
    """
    try:
        if child.returncode is None:
            os.killpg(child.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _stop(child: subprocess.Popen, finished: threading.Event, immediate: bool = False) -> None:
    if immediate:
        _kill_group(child)
        return
    # The direct child is GNU timeout, which forwards SIGTERM to the whole
    # evaluation process group and sends SIGKILL after --kill-after. If it
    # exits early, descendants left in its group are killed directly.
    child.send_signal(signal.SIGTERM)
    if not finished.wait(OOM_STOP_GRACE_SECONDS + 5):
        _kill_group(child)


def _stop_on_oom(child: subprocess.Popen, before: int, poll_seconds: float,
                 finished: threading.Event, stopped: threading.Event) -> None:
    """Terminate the evaluation as soon as the cgroup records a new OOM kill."""
    while not finished.wait(poll_seconds):
        if oom_count() <= before:
            continue
        stopped.set()
        print('run_with_resource_report: cgroup OOM kill detected; stopping evaluation',
              file=sys.stderr, flush=True)
        _stop(child, finished)
        return


def _stop_on_full_disk(child: subprocess.Popen, disks: list[WatchedDisk], poll_seconds: float,
                       finished: threading.Event, stopped: threading.Event,
                       full: list[WatchedDisk]) -> None:
    """Kill the evaluation before a watched disk runs into its reserve.

    Nothing in a half-written build is worth saving, and every second of
    grace is more data written into the runner's reserve.
    """
    while True:
        disk = _full_disk(disks)
        if disk is not None:
            full.append(disk)
            stopped.set()
            print(f'run_with_resource_report: free space on the disk at {disk.path} fell '
                  f'below the {disk.reserve}-byte reserve; stopping evaluation',
                  file=sys.stderr, flush=True)
            _stop(child, finished, immediate=True)
            return
        if finished.wait(poll_seconds):
            return


def _full_disk(disks: list[WatchedDisk]) -> WatchedDisk | None:
    for disk in disks:
        try:
            available = disk_usage(disk.path)[1]
        except OSError:
            continue
        if available < disk.reserve:
            return disk
    return None


def _disk_document(disk: WatchedDisk) -> dict[str, int]:
    return {'limit_bytes': disk.budget, 'reserve_bytes': disk.reserve,
            'available_at_start_bytes': disk.available_at_start, 'total_bytes': disk.total}


def _host_disk_error(disk: WatchedDisk, disk_min_budget: int) -> None:
    print('::error::The evaluation disk had only about '
          f'{gigabytes(disk.budget)} GB free for the build when evaluation started '
          f'(at least {gigabytes(disk_min_budget)} GB expected). This is an '
          'infrastructure failure, not a verdict on the submission.', flush=True)


def run(command: list[str], report: pathlib.Path, timeout_seconds: int | None = None,
        summary: pathlib.Path | None = None, oom_poll_seconds: float | None = None,
        shared_host: bool = False, disks: list[WatchedDisk] | None = None,
        disk_poll_seconds: float = DEFAULT_DISK_POLL_SECONDS,
        disk_min_budget: int = int(DEFAULT_DISK_MIN_BUDGET_GB * GB)) -> int:
    exhausted = next((disk for disk in disks or [] if disk.available_at_start < disk.reserve), None)
    if exhausted is not None:
        # Starting the build would only fill the rest of the runner's disk.
        _host_disk_error(exhausted, disk_min_budget)
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(json.dumps({'exit_code': None, 'resource_reason': 'host_disk_pressure',
                                      'disk': _disk_document(exhausted)}) + '\n')
        return RESOURCE_FAILURE
    before = oom_count()
    limit_before = limit_oom_count()
    resource_diagnostic = False
    if timeout_seconds is not None or oom_poll_seconds is not None or disks:
        # GNU timeout terminates the process group, including descendants that
        # might otherwise keep the output pipe open after the parent exits.
        # A zero duration disables the deadline but keeps the group forwarding.
        seconds = 0 if timeout_seconds is None else max(1, timeout_seconds)
        command = ['timeout', f'--kill-after={int(OOM_STOP_GRACE_SECONDS)}s', str(seconds),
                   *command]
    wrapped = timeout_seconds is not None or oom_poll_seconds is not None or bool(disks)
    # A wrapped evaluation leads its own process group from the moment it is
    # spawned (GNU timeout's own setpgid is then a no-op), so a stop can kill
    # the whole group even before timeout has started.
    child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             **({'process_group': 0} if wrapped else {}))
    assert child.stdout is not None
    finished = threading.Event()
    stopped = threading.Event()
    disk_stopped = threading.Event()
    full: list[WatchedDisk] = []
    watchdogs = []
    if oom_poll_seconds is not None:
        watchdogs.append(threading.Thread(
            target=_stop_on_oom, args=(child, before, oom_poll_seconds, finished, stopped),
            daemon=True))
    if disks:
        watchdogs.append(threading.Thread(
            target=_stop_on_full_disk,
            args=(child, disks, disk_poll_seconds, finished, disk_stopped, full), daemon=True))
    for watchdog in watchdogs:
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
        if stopped.is_set() or disk_stopped.is_set():
            # Descendants of a stopped evaluation must not outlive it, even
            # if GNU timeout itself has already exited.
            _kill_group(child)
        code = child.wait()
    finally:
        finished.set()
        for watchdog in watchdogs:
            watchdog.join()
    killed = code in {-9, -15, 137, 143}
    oom = stopped.is_set() or oom_count() > before
    passed = code == 0 and all_attempts_passed(summary)
    if disks and not disk_stopped.is_set() and not passed:
        # The disk may have filled between the last poll and a failing exit,
        # for example a build that died at once with "No space left on device".
        disk = _full_disk(disks)
        if disk is not None:
            full.append(disk)
            disk_stopped.set()
    disk_full = disk_stopped.is_set()
    timed_out = (timeout_seconds is not None and code == 124 and not stopped.is_set()
                 and not disk_full)
    if oom and shared_host and limit_oom_count() <= limit_before:
        oom_reason = 'host_memory_pressure'
    else:
        oom_reason = 'out_of_memory'
    # The job owns its disk, so a full disk after the evaluation started with
    # its whole budget available was filled by the evaluation itself.
    disk_reason = ('disk_limit_exceeded' if full and full[0].budget >= disk_min_budget
                   else 'host_disk_pressure')
    # A full disk outranks memory: the large tier has more memory but less
    # disk, so a disk limit must never buy an escalation.
    reason = ('evaluation_timeout' if timed_out else disk_reason if disk_full
              else oom_reason if oom
              else 'process_killed' if killed else 'resource_diagnostic' if resource_diagnostic else None)
    # Submitted code can print resource-looking text. A completed, fully
    # successful evaluation takes precedence over those heuristic signals.
    if passed and not stopped.is_set() and not disk_full:
        reason = None
    document: dict[str, object] = {'exit_code': code, 'resource_reason': reason}
    if reason in {'disk_limit_exceeded', 'host_disk_pressure'} and full:
        disk = full[0]
        document['disk'] = _disk_document(disk)
        if reason == 'disk_limit_exceeded':
            print(f'::error::{disk_limit_message(disk.budget)}', flush=True)
        else:
            _host_disk_error(disk, disk_min_budget)
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(document) + '\n')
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
    parser.add_argument('--disk-path', action='append', default=[],
                        help='stop before the filesystem holding this path fills up; repeatable')
    parser.add_argument('--disk-reserve-gb', type=float, default=DEFAULT_DISK_RESERVE_GB,
                        help='free space kept for the runner (or 2%% of the disk, if larger)')
    parser.add_argument('--disk-min-budget-gb', type=float, default=DEFAULT_DISK_MIN_BUDGET_GB,
                        help='a full disk is the submission\'s own only if the evaluation '
                             'started with this much free above the reserve')
    parser.add_argument('--disk-poll-seconds', type=float, default=DEFAULT_DISK_POLL_SECONDS)
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    if not command:
        parser.error('a command is required')
    seconds = None if args.deadline is None else args.deadline - int(time.time())
    poll = args.oom_poll_seconds if args.oom_poll_seconds > 0 else None
    disks = watch_disks(args.disk_path, args.disk_reserve_gb)
    return run(command, args.report, seconds, args.summary, poll, args.shared_host,
               disks, args.disk_poll_seconds, int(args.disk_min_budget_gb * GB))


if __name__ == '__main__':
    raise SystemExit(main())
