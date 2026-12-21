# Runner pools and automatic larger-runner retries

Every submission starts with a standard attempt. A resource failure during
evaluation can trigger **one** fresh large attempt. Both attempts use the same
archived source identity, benchmark
commit, toolchain, and sandbox. The standard attempt has a six-hour job budget;
the larger attempt has a 24-hour job budget. The final attempt alone
supplies the State completion and leaderboard result. Both attempts retain
their source-free diagnostics for seven days.

Issue submissions using branch URLs or unpinned gists are refetched at the
archived commit, so a later push cannot change or invalidate the larger attempt.
Completed standard evaluations bypass escalation and do not depend on policy
lookups or notification delivery.

Evaluation has a controlled deadline two minutes before the standard attempt's
hard job timeout, or 30 minutes before the larger attempt's timeout. These
budgets include setup time. This leaves time to upload the resource report and
turns an elapsed time limit into a normal retryable failure instead of a workflow
cancellation.

The reserve also keeps result uploads before GitHub's 24-hour `GITHUB_TOKEN`
expiry.

## Runner pools

The repository variable `EVALUATE_RUNNER_POOL` selects the runners. The table
lives in [`scripts/evaluate_runner_pool.py`](../scripts/evaluate_runner_pool.py),
which also renders the `runs-on` and admission expressions of
`evaluate-attempt.yml`.

| Value | Standard attempt | Large attempt |
| --- | --- | --- |
| `baif` | BAIF slot, 16 CPUs / 64 GB (`self-hosted`, `lean-eval-baif-standard`) | BAIF slot, 16 CPUs / 128 GB (`self-hosted`, `lean-eval-baif-large`) |
| `baif-degraded` | GitHub-hosted `ubuntu-24.04`, 4 CPUs / 16 GB | held |
| `github` | GitHub-hosted `ubuntu-24.04`, 4 CPUs / 16 GB | held |
| `namespace` | Namespace 16 CPUs / 32 GB | Namespace 32 CPUs / 64 GB |
| `off`, unset, anything else | held | held |

Unset means off: nothing is evaluated until an operator chooses a pool.
`namespace` uses the shared leanprover Namespace workspace and is an explicit
opt-in only. `baif-degraded` is written by the watchdog below; `github` is the
same routing chosen by a human, which the watchdog never changes.

A **held** attempt fails the attempt's `runner_pool` job before any runner is
requested. The run then fails at "Hold for infrastructure retry" and records
nothing in State, so the submission stays pending rather than failed.

## Infrastructure failures

An attempt is an infrastructure failure, never a verdict on the submission,
when:

- it was held;
- its runner disappeared mid-job (BAIF reboot, the slot killed for load, network
  loss). GitHub then fails the job ("The self-hosted runner lost communication
  with the server", or "The runner has received a shutdown signal") without
  running its `always()` steps, so the attempt's `succeeded` output stays empty;
- on a BAIF slot, an evaluation process was OOM-killed while the job cgroup's
  own `oom` counter did not grow: the shared slice limit or host-wide memory
  pressure, not the attempt's own 64/128 GB limit
  (`resource_reason: host_memory_pressure`). Reaching its own limit raises
  `oom` and stays a genuine `out_of_memory`, which escalates as before;
- on a BAIF slot, the evaluation step ended without its resource report (the
  reporting wrapper itself was killed) and the job never reached its own
  limit; a wrapper killed at its own limit is a genuine `out_of_memory`;
- on a BAIF slot, any step (setup such as `build_benchmark_root.py` or the
  cache unpack included) failed while the job cgroup's `oom_kill` counter grew
  by more than its `oom` counter, compared with a snapshot taken when the job
  started: each own-limit event kills one process, so any further kill came
  from slice or host pressure. Counters that cannot be read at the end of a
  failed BAIF job also count as infrastructure;
- the evaluation started on a disk that was already nearly full: less than
  100 GB (BAIF) or 20 GB (elsewhere) free above the runner's reserve
  (`resource_reason: host_disk_pressure`, see "Evaluation disk limit" below);
- on a BAIF slot, installing bwrap or one of the sandbox probes failed. These
  run before the submission source is unpacked, so they test the slot;
- the runner could not be identified: a self-hosted runner without the BAIF
  slot variables while the pool is not `namespace`.

Later jobs accept evidence only from the run attempt that produced the final
outcome, so a re-run attempt that uploaded nothing never borrows an older
attempt's same-named artifact.

Infrastructure failures never escalate to the large tier, never ask for the
allowlist, and never reach `evaluation_state`, so State records no outcome.

## Evaluation disk limit

A submission's own `lake build` output can fill the job's disk (on BAIF, the
slot's fixed-size home disk, which also holds the runner and its logs). If the
disk fills completely the runner process itself dies, GitHub reports a lost
runner, and the attempt would be retried as an infrastructure failure only to
fill the disk again. `run_with_resource_report.py --disk-path lean-eval`
therefore watches the filesystem holding the build workspaces every two
seconds and kills the evaluation's process group at once when the free space
falls below a reserve of 8 GB, or 2% of the disk if larger. The reserve leaves
room for the runner to write its logs, upload the resource report and record
the outcome; overrunning it within one poll would take a sustained write rate
of several GB/s. A disk already below the reserve when the evaluation would
start does not start it, and a build that fails between two polls is checked
once more after it exits.

The stop is the submission's own resource failure
(`resource_reason: disk_limit_exceeded`) when the evaluation started with at
least 100 GB (BAIF) or 20 GB (elsewhere) free above the reserve. Each job owns
its disk, so the space that ran out was then used by the evaluation itself.
The attempt fails normally, State records `evaluation_disk_limit_exceeded`
(retryable, so an operator re-run on a larger disk can still record a verdict,
but nothing re-runs it automatically), and the submission status API explains:

> The build exceeded the evaluation disk limit, so the evaluation was stopped.
> The submission could not be evaluated as submitted; reduce the size of its
> build output and resubmit.

The run's annotations and the escalation summary add the limit in GB. A disk
limit does not escalate to the large tier: larger runners have more memory and
time, not more disk (BAIF large slots have smaller disks than standard ones),
so a large attempt would fill its disk again. A full disk also takes
precedence over an out-of-memory signal seen at the same time, so it never
buys an escalation. A disk with less than the
minimum free when the evaluation started is `host_disk_pressure`, an
infrastructure failure retried like a lost runner.

## Runner-pool watchdog

`.github/workflows/evaluation-runner-watchdog.yml` runs every five minutes on
`main` ([`scripts/evaluation_runner_watchdog.py`](../scripts/evaluation_runner_watchdog.py)):

- It reports the BAIF runners online and busy per label, and every evaluation
  job queued on a BAIF label with its age, in the run summary.
- BAIF is unhealthy when no standard BAIF runner is online, when a standard
  attempt has waited 15 minutes while a standard BAIF runner is online and
  idle (jobs are not being picked up), or when a standard attempt has waited
  6.5 hours and some busy standard runner is not running an evaluation that
  started within the last 6.5 hours (a slot is stuck past the standard time
  limit). When every standard BAIF runner is busy with evaluations, the
  summary reports BAIF as saturated, not unhealthy, and attempts keep waiting
  for BAIF however deep the queue: GitHub-hosted runners lack the memory
  larger evaluations need. Without a runner-admin token the watchdog cannot
  see busy runners and treats any 15-minute wait as unhealthy.
- Under `baif`, when BAIF is unhealthy and a second look a minute later
  agrees (re-reading only the variable, the runners and the long-queued jobs,
  and doing nothing that tick if the variable changed), it sets
  `baif-degraded`; under `baif-degraded` it sets `baif` again
  once BAIF is healthy, a standard BAIF runner is idle and the variable has
  been unchanged for 30 minutes. It re-reads the variable just before writing,
  so a concurrent human change wins. Each change is recorded in the incident
  issue `[monitor] LeanEval evaluation runner pool`.
- Standard attempts queued on BAIF that the pool no longer routes there are
  cancelled and their `runner_pool` job re-run, which re-reads the variable.
  Large attempts wait for BAIF; after 2 hours while the large runner is known
  not to be busy, or 20 hours in any case (GitHub drops jobs queued for 24 hours), they are
  cancelled and listed for an operator. `off` cancels everything queued on BAIF.
  Every cancel and re-run first re-checks that the run is still at the observed
  attempt and state, and targets the observed job.
- Runs held for infrastructure are re-run from the held attempt's
  `runner_pool` job once the pool serves that tier, up to run attempt 3 (two
  infrastructure retries). Re-running the same run keeps the submission and
  dispatch identity: State accepts only the first evaluation outcome, and
  Results are deduplicated by submission.
- The incident issue stays open while the pool is degraded or a run needs an
  operator: retries exhausted, a tier the pool does not serve, a cancelled large
  attempt, or a run past its 7-day artifact window, which needs a fresh
  dispatch instead. Held runs are reported for 14 days. It closes itself when
  neither holds, and a later incident reopens it rather than opening another.
  The owner is mentioned when it opens or reopens, at most once every 12
  hours. Held runs do not page the dispatch-lane alert
  ([`scripts/alert_dispatch_lane.py`](../scripts/alert_dispatch_lane.py)),
  which skips runs that stopped at "Hold for infrastructure retry".
- API budget (`GITHUB_TOKEN` allows about 1000 requests an hour, shared with
  every Submission run): Actions reads use the App token when the App has
  Actions: Read. The jobs of an unfinished run are read only if it could be
  queued on BAIF (the pool is `baif`, or the run's attempt started before the
  pool last changed). Completed runs are examined on every tick only for 20
  minutes after they change. A full scan of 14 days runs when the last one is
  30 minutes old, measured from the short-lived `watchdog-full-scan` artifact
  each full scan uploads, so late or skipped cron ticks cannot postpone it;
  manual dispatch always runs one. Only a full scan may close the incident.

Changing the variable and listing runners need the
`lean-eval-runner-watchdog` App ([CI secrets](ci-secrets.md)). **Configure it
before setting `baif`:** without it there is no automatic fallback. The
watchdog then only reports queue age, re-runs held attempts, and asks an
operator in the incident issue to set `github` when BAIF stops taking jobs.
To pin a pool regardless of BAIF health, set `github`, `namespace` or `off`,
or disable the watchdog workflow.

The larger attempt requires the authenticated submitter's GitHub username in
[`configuration/large-runner-allowlist.json`](../configuration/large-runner-allowlist.json).
Add a username as a JSON string in that array and
merge to protected `main`; the next retry decision reads that policy directly,
without requiring a Worker redeployment. Matching is case insensitive and uses
the issue author or the Worker-verified `submitted_by`, never the source repo
owner, issue labeler, or a field in submitted Lean code.

Users outside the list still receive normal evaluation. If more resources are
needed, an issue comment or the submission status API tells them:

> Your submission appears to need a larger runner. Please ask Kim Morrison
> (@kim-em) to add your GitHub username to the larger-runner allowlist, then
> resubmit. This is not a rejection of your proof.

That outcome is an evaluation failure (`large_runner_allowlist_required`),
not a rejected proof. It never advances the leaderboard. After approval the
submitter resubmits; adding a username does not resurrect completed runs.

The first new cgroup OOM kill ends an attempt at once instead of letting it
continue. Lake comparator runs every configured kernel even after one fails,
so a NanoDa OOM kill would otherwise be followed by a full Lean kernel check
that cannot change the failed verdict.

Retry signals include an increased cgroup OOM-kill count, allocation-failure
diagnostics, unexpected process kills, and an evaluation job timeout.
A separate trusted GitHub runner makes the decision, so losing the first
machine does not require an artifact to survive. It uses the resource report
and GitHub job-step status, without downloading or parsing job logs. A fully
passing evaluation takes precedence over resource-looking diagnostic text.
Ordinary Lean errors,
negative proof verdicts, heartbeat limits, user cancellation, and setup or
download failures do not trigger escalation. A signal exit is evidence for
trying more resources, not proof that memory was exhausted.

A build that exceeded the evaluation disk limit does not escalate (see
above). A failed larger attempt ends evaluation; there is no additional escalation
tier. Only infrastructure failures are retried, on the same tier.
