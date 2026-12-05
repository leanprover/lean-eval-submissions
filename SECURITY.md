# Security model: the lean-eval submission pipeline

The planned encrypted-source recovery path has a separate, currently disabled
security contract in [`docs/replay.md`](docs/replay.md). It must not weaken the
same-job, no-plaintext-artifact invariants documented below.

The Wave 2 public-source planner, credential-free historical smoke, and
disposable-VM handoff are specified in
[`docs/replay-orchestrator.md`](docs/replay-orchestrator.md). The smoke has only
contents-read permission, restores public inputs at exact commits, removes all
credential-bearing checkout/component Git metadata, and uploads only
source-free JSON after the sandbox probes. The
authoritative execution request admits no credentials or ambient environment
and disables network access before untrusted Lean runs; structural tests guard
those properties. Private replay remains nonterminally blocked pending D6; it
stays queued and does not emit `replay.unavailable`.

This document explains why we believe the lean-eval submission pipeline
is resistant to adversarial submissions, what assumptions it depends on,
and where a future red-teamer should look first.

It covers the **submission pipeline** — Worker-dispatched intake, fetching submission
source, the evaluation workflow, and recording results. The
**Lake comparator / bubblewrap sandbox** that actually bounds untrusted Lean —
the Challenge/Submission/Solution architecture, where untrusted code
runs, the trust model for the comparator, the pinned-dependency policy,
and the sandbox probes — lives in the benchmark repository and is
documented there:

> **[`leanprover/lean-eval` → `SECURITY.md`](https://github.com/leanprover/lean-eval/blob/main/SECURITY.md)**

Read both. This pipeline checks out `leanprover/lean-eval` at evaluation
time and runs that repo's probe scripts; the guarantees here are only as
strong as the sandbox guarantees there.

## 1. Threat model

The attacker controls:

- One submission they make through the LeanEval submission service: an
  exact commit of a GitHub repository containing `Submission.lean` and any
  number of files under `Submission/**/*.lean`. Nothing else from the
  submission source is consumed.
- The freeform declared model and production metadata fields of that
  submission.

The attacker does not control:

- `Challenge.lean`, `Solution.lean`, `lakefile.toml`, `lean-toolchain`,
  `config.json`, `WorkspaceTest.lean` in the generated workspace. These
  are taken from a pristine `generated/<id>/` checkout of
  `leanprover/lean-eval` each run.
- Any pinned toolchain, bubblewrap release, mathematics dependency, or
  GitHub Action. Pin policy and the bump procedure are documented in
  `leanprover/lean-eval`'s `SECURITY.md`.
- Which `leanprover/lean-eval` commit is evaluated against: the
  `evaluate` job resolves `leanprover/lean-eval@main` HEAD and records
  the resolved SHA as `benchmark_commit`.

The goal we resist: **a submitter receiving credit on the leaderboard
for a theorem they have not actually proved.**

`submission.yml` runs only on `workflow_dispatch` from the Worker; GitHub
issues never start it. The security boundary remains the pristine benchmark
overlay and comparator's bubblewrap sandbox, not intake validation.

## 2. Submission confidentiality

**Submission confidentiality is best-effort, not a guarantee.** Private
submissions (those filed against a private GitHub repo readable only via
the `lean-eval-bot` App) are evaluated without uploading their source as
a workflow artifact, so the source is not exposed to anyone authenticated
against the GitHub Actions API. Confidentiality of the source — and of
the App installation token used to clone it — depends on several
properties of `submission.yml`'s structure that we do not actively probe:

- **fetch and evaluate share one job**, and private source must never be
  uploaded as an artifact or cross a runner boundary. Do not split these jobs.
  (`tests/test_submission_workflow.py` asserts they stay merged.)
- Larger-runner retries independently refetch the same frozen source on the
  new runner and verify the archive's metadata digest again. Only source-free
  result/diagnostic artifacts cross attempts. A trusted job checks the
  Worker-verified submitter against the allowlist on protected main;
  the runner executing submitted Lean cannot authorize its own escalation.
- `APP_INSTALLATION_TOKEN` is scoped to the env of the single
  `Fetch submission` step.
- `fetch_submission.py` strips `.git/` from the cloned source before
  tarring, because `clone_url_for` embeds the installation token in the
  `origin` remote URL and `git remote add` persists that URL into
  `.git/config` (regression test: `FetchSubmissionTarballHygieneTests`).
- Both checkouts (`lean-eval-submissions` and `leanprover/lean-eval`)
  use `persist-credentials: false`, and `.git` is stripped from both
  before any untrusted Lean runs. Lake comparator masks home and temporary
  directories but binds the remaining host filesystem read-only. Anything
  left visible there can be read by submitted code.

`tests/test_submission_workflow.py` is the structural guard for the
co-located fetch/evaluation, token scope, tarball hygiene, and checkout bullets — a workflow refactor that regresses
them fails CI.

The pinned `actions/create-github-app-token` v3.2.0 writes the token to
`$RUNNER_TEMP/_runner_file_commands/{set_output,save_state}_<uuid>`
during the mint step, but actions/runner's `FileCommandManager` deletes
the previous step's files at the start of every step, so by the time
untrusted Lean runs in `evaluate_submission.py` those files have been
deleted many steps earlier. Deeper shared-host paths that apply to any
secret on a GitHub-hosted runner (e.g. reading
`/proc/<runner-worker-pid>/environ` or attaching ptrace to the worker)
are partially mitigated by Ubuntu's `kernel.yama.ptrace_scope=1` but are
not something we actively probe. Submitters who require confidentiality
should audit the workflow themselves before relying on this.

**Audit retention.** Every successfully fetched submission has its
compressed source tarball (≤ 1 GB by default, or ≤ 10 GB for CFSG) `age`-encrypted
and pushed to the private `leanprover/lean-eval-audit` repo for indefinite
retention. Archives from the retired GitHub Issue lane were encrypted to the
recipient list in `.audit/recipients.txt` and are decryptable only by holders
of the matching SSH/age private keys; service archives use the per-submission
key envelope described below. The unencrypted sidecar JSON records the submission
identity, submitter, repo+ref, model, provenance, and integrity digests. Older sidecars may also
carry the evaluator verdict; current archives are durably committed before an
evaluation verdict exists. This is disclosed to
submitters in the intake terms they accept and in the "Audit archive"
section of the README. See
[`docs/audit-archive.md`](docs/audit-archive.md) for the threat model
and key custody story. The `record` job is gated on the `archive` job
succeeding, so a recorded leaderboard entry always implies a durable
encrypted archive of the source.

Server intake uses the same encryption boundary but keys the
archive by its canonical UUIDv7 under `archives/<prefix>/<uuid>.tar.age`.
Before State may receive `archive.completed`, the archiver emits an immutable
repository/commit/path/ciphertext-digest locator and verifies the encrypted
bytes at that exact commit. New ciphertexts above 30,000,000 bytes use a manifest and 30 MB encrypted
parts, all committed before the
sidecar. Verification binds every part to the same immutable commit and checks
the reassembled ciphertext digest before emitting the locator. Archives from
the retired GitHub Issue lane remain readable under their original
`audit/YYYY/MM/` paths.

The trusted archive job now independently fetches the exact source commit and
persists the encrypted archive before evaluation starts. The evaluation job
then performs its own exact-commit fetch and verifies the archive job's frozen
metadata digest before keeping fetch and evaluation co-located. No plaintext
or ciphertext transport artifact crosses jobs. When per-submission KMS
wrapping is enabled, only the archive job may gain the Encrypt-only OIDC role;
the evaluation job must never gain `id-token: write`, AWS credentials, a
wrapped identity, or KMS/DynamoDB/Lambda authority.

## 3. The two-checkout evaluation workflow

`evaluate-attempt.yml`'s `evaluate` job is the only place untrusted submitter
Lean is elaborated, and it is elaborated only inside comparator's bubblewrap
sandbox (see `leanprover/lean-eval`'s `SECURITY.md` for the full
"where untrusted code runs" table). The job:

1. Checks out this repo (the pipeline scripts) and `leanprover/lean-eval`
   at the exact commit frozen by the preceding archive job, both with
   `persist-credentials: false`.
2. Verifies `benchmark_commit` against the archive outputs.
3. Independently fetches the submission with a step-scoped `lean-eval-bot`
   token, verifies its metadata digest, and resolves its toolchain request
   against the frozen benchmark's approved configurations. Selection reads the
   archive without extracting or executing source. Unsupported requests are
   retained by the archive lane and become terminal rejections here; one archive
   may not mix toolchains. Regenerate selected pristine workspaces with the
   approved configuration before the solver overlay.
4. Strips `.git` from both checkouts before untrusted Lean runs.
5. Builds the trusted benchmark and CLI, and installs pinned bubblewrap.
   The benchmark toolchain supplies comparator, exporter, Lean checker, and NanoDa.
6. Fetches Mathlib's independent cache, but does not restore from or save
   to the repository's GitHub Actions cache. The evaluate job deliberately
   omits `actions: write`, so artifacts from a runner that executes
   untrusted submitter code never enter a shared mutable cache scope.
7. Runs the sandbox-engaged and environment-isolation probes **from the
   `leanprover/lean-eval` checkout** (`lean-eval/scripts/...`). Those
   probes live in the benchmark repo because they guard against sandbox
   regressions introduced by *benchmark-repo* changes; this pipeline
   re-runs them as a per-submission pre-flight gate.
8. Runs `evaluate_submission.py`, which overlays the submission onto a
   pristine `generated/<id>/` workspace. When the trusted benchmark provides
   a dependency cache helper, setup parses the overlaid import headers and
   restores registered, pinned library modules with cache-only builds before
   invoking comparator. It never elaborates solver targets during preparation.
   Cache settings remain outside comparator's environment.

The evaluation steps live in `evaluate-attempt.yml`, shared by the standard
and optional larger attempt. The `evaluate` job in `submission.yml` selects
the final attempt before State completion and recording. Each attempt has
contents-read permission only, no lifecycle or recording credentials, and
never receives plaintext source from the preceding attempt. See
[`docs/larger-runners.md`](docs/larger-runners.md) for escalation policy.

When Lean Pool is present, workspace setup shares its pinned source through
read-only symlinks and creates a private `.lake` directory under the
workspace's `.lake/packages/lean-pool/`. Comparator builds only imported
modules there, inside bubblewrap. Other dependency packages stay shared and
read-only. Lean Pool's build outputs are neither reused between submissions
nor written back to the benchmark checkout. Replay path overrides also
point Lean Pool at this private package directory.
Compilation of the imported Lean Pool modules counts toward that submission's
evaluation time and replay build measurements.

The `record` job then writes the result. It uses **two checkouts of this
repo**: a read-only `code/` checkout (pinned to the workflow SHA, supplies
`update_leaderboard.py`) and a writable `results-store/` checkout. The
push-retry loop resets `results-store/` to the selected protected Results
branch (`main` for production, `staging-results` for staging) between attempts;
keeping the script in a separate checkout means the loop cannot reset the
running script out from under itself.

For Worker-originated submissions, archival completion crosses a separate
credential boundary. The archive job uploads only a strict locator/completion
artifact after verifying the ciphertext bytes at the recorded immutable audit
commit. The source-free `archive_state` job alone receives the matching
environment's `LIFECYCLE_CALLBACK_TOKEN`; it sends the completion to the Worker,
which appends the causally linked `archive.completed` event with a
domain-separated SHA-256-derived UUIDv7. Retries therefore target the same
immutable event path even after credential rotation.
The callback token and State credential are absent from the fetch/evaluate and
archive jobs, and the callback endpoint remains available for in-flight jobs
when public intake is disabled.

### The BAIF runner

With `EVALUATE_RUNNER_POOL=baif` the `evaluate` job runs on self-hosted slots
of the BAIF machine, a shared host that also serves other projects' CI. There
is no hypervisor boundary: isolation is a per-slot user, a hardened transient
systemd unit, cgroups and bubblewrap's user namespaces. A kernel exploit from
submitted Lean would therefore reach the other tenants; this risk was accepted
when choosing BAIF. The host side (outside this repository) is responsible for:

- **Ephemeral, repository-scoped runners.** One just-in-time runner registered
  on this repository per job, labels `self-hosted` plus
  `lean-eval-baif-standard` or `lean-eval-baif-large`, a fresh home and disk
  image per job, every process of the slot user killed afterwards, and no
  long-lived GitHub credential on the host.
- **A job-started hook that admits only this job.** Repository
  `leanprover/lean-eval-submissions`, event `workflow_dispatch`, ref
  `refs/tags/lean-eval-dispatch/<GITHUB_SHA>`, workflow `submission.yml` at that
  ref, job `evaluate`. Anything else kills the runner before any step, rather
  than failing the hook (a failed hook would still run `if: always()` steps).
- **Confinement of the job unit**: no sudo, no new privileges, other tenants'
  paths, spools and credentials inaccessible, cloud metadata and private
  networks unreachable, a memory limit per slot (64/128 GB) inside a 192 GB
  slice, lowest CPU and IO weight, and the highest OOM score so that BAIF jobs
  die first under memory pressure. The comparator sandbox exposes the visible
  host filesystem read-only, so the unit's view of the host is also what
  submitted Lean can read.
- **A per-slot AppArmor profile** that grants only `userns`, and only to
  `$RUNNER_TEMP/lean-eval-bwrap/bwrap`. `scripts/install_bwrap.sh` tests user
  namespaces first and loads its own `lean-eval-bwrap` profile only on runners
  where that test fails and sudo exists, so it never writes another tenant's
  profile.

On BAIF the workflow skips its root-only steps (freeing disk space and
installing build packages). The `LEAN_EVAL_BOT_PRIVATE_KEY` secret reaches the
job on BAIF as it does on any other runner; the fetch token stays step-scoped
(§2). Losing the host, or losing jobs to load, is an infrastructure failure
that records nothing and is retried (see
[`docs/larger-runners.md`](docs/larger-runners.md)); the variable switches all
evaluation away from BAIF without a code change. A failed sandbox probe on
BAIF still stops the job before the submission source is unpacked; it is
classified as an infrastructure failure of the slot rather than a verdict, so
the run is retried at most twice and then reported for an operator, and a
slot whose sandbox is broken never evaluates anything. A self-hosted runner
that lacks the BAIF slot variables is refused unless the pool is `namespace`.

## 4. Recording validations

- **Schema validation.** `update_leaderboard.py` validates
  `submission-ref` and `benchmark-commit` as 40-char hex SHAs,
  `submission-repo` as `owner/name`, `submission-kind` as `github_repo`
  or `gist`, `--user` as a GitHub login regex, and the statement revision
  frozen into the uncredentialed evaluator's artifact. It accepts results
  schema versions 1 and 2 but validates the complete schema version 2 envelope
  and identifier before writing.
- **Sticky no-op writes.** A result for an already-recorded
  `(user, verbatim model, problem, statement revision)` tuple is a no-op;
  base records only grow. See the README's record-schema section.
- **Push identity.** The `record` job's results push is authored by the
  `lean-eval-recorder` GitHub App, which is the explicit branch-protection
  bypass actor for this repo's `main` (see `docs/ci-secrets.md`). Only
  this workflow holds that App's credentials.
- **Migration serialization.** The results schema version 2 migration uses
  that same App and first
  commits a durable `results-store-writer` lock. Record jobs keep evaluating
  and archiving, then fetch and wait at the credentialed write boundary. The
  lock is removed atomically with the migration commit. See
  `docs/results-schema-v2.md`; do not replace it with a static record-job
  Actions concurrency group, which cancels older pending jobs rather than
  queueing all of them.
- **Leaderboard redeploy.** After a successful results push the job fires
  a `results-advanced` `repository_dispatch` at
  `leanprover/lean-eval-leaderboard`. Dispatch failure after a successful
  push is surfaced as a workflow warning, not a job
  failure — the data advanced even if the site did not.

## 5. Soft spots — where to look first

Submission-pipeline soft spots. Comparator/sandbox soft spots are in
`leanprover/lean-eval`'s `SECURITY.md` §7.

1. **HTML escaping of freeform fields on the leaderboard.** The `model`
   and `production_description` fields are freeform text from
   the submission, propagated into the results store and rendered by the
   leaderboard site. The renderer should escape, but this has not been
   explicitly probed.
2. **Freeform `model` length.** `update_leaderboard.py` validates
   `production_description` length but not `model`. A pathological
   `model` value cannot grant credit, but can pollute the results JSON.
3. **Public intake can consume CI capacity.** Anyone who passes the
   service's source verification can trigger evaluation. The Worker's
   per-owner active-submission limit, repository Actions limits, and
   operator moderation remain the resource-abuse controls.
4. **Cross-repo benchmark drift.** The pipeline scores against
   `leanprover/lean-eval@main` HEAD while the leaderboard site renders a
   catalog pinned by its own `benchmark-snapshot/`. A result can be
   recorded against a benchmark commit slightly newer than the snapshot;
   the leaderboard's `generate_site_data.py` tolerates result entries
   whose problem id is not yet in the snapshot.
5. **Workflow-structure drift.** The confidentiality argument in §2
   depends on `submission.yml`'s shape. `tests/test_submission_workflow.py`
   guards the load-bearing invariants, but it is a text-level check — a
   refactor that preserves the matched strings while changing behaviour
   could still regress. Review `submission.yml` changes against §2 and §3.

## References

- [`docs/public-replay-resolution.md`](docs/public-replay-resolution.md) — the
  historical issue/run/comment resolver and its contents/issues/Actions
  read-only token boundary.
- [`leanprover/lean-eval` SECURITY.md](https://github.com/leanprover/lean-eval/blob/main/SECURITY.md)
  — the comparator/sandbox security model this pipeline depends on.
- [`leanprover/comparator`](https://github.com/leanprover/comparator) — the verifier.
- `scripts/fetch_submission.py`, `scripts/evaluate_submission.py`,
  `scripts/update_leaderboard.py` — the pipeline scripts.
- `.github/workflows/submission.yml`, `.github/workflows/evaluate-attempt.yml`,
  `.github/workflows/server-archive.yml` — the pipeline workflows.
- `docs/ci-secrets.md` — the credentials and branch protection this pipeline depends on.
