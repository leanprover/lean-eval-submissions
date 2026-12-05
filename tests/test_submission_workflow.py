"""Structural guard for `.github/workflows/submission.yml`.

The submission workflow's security and correctness rest on a handful of
structural invariants that a well-meaning refactor can silently break.
Unit-testing the Python scripts does not cover the workflow YAML, so this
test asserts those invariants directly against the file text.

It deliberately uses plain text/line assertions rather than a YAML parser
so it needs no third-party dependency and so a reviewer can map each
assertion to a literal line of the workflow.

See SECURITY.md for why each invariant matters.
"""

from __future__ import annotations

import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "submission.yml"
ISSUE_FORM = REPO_ROOT / ".github" / "ISSUE_TEMPLATE" / "submit.yml"


class SubmissionWorkflowStructureTests(unittest.TestCase):
    def test_server_dispatch_is_strict_exact_ref_uuid_archive_lane(self) -> None:
        for field in (
            "workflow_commit:", "submission_id:", "submitted_by:", "source_repository:",
            "source_commit:", "source_visibility:", "problem_id:",
            "problem_group:", "statement_revision:", "declared_model:",
            "publication_choice:", "production_metadata_json:",
            "archive_locator_required:", "archive_sidecar_schema:",
            "archive_state_callback_required:", "callback_environment:",
        ):
            self.assertIn(field, self.text)
        self.assertIn("--server-dispatch", self.text)
        self.assertIn('--locator-output /tmp/archive-locator.json', self.text)
        self.assertIn('--completion-output /tmp/archive-completion.json', self.text)
        self.assertIn("name: submission-archive-locator", self.text)
        self.assertIn("name: submission-archive-completion", self.text)
        self.assertIn("/internal/v1/archive-completed", self.text)
        self.assertIn("LIFECYCLE_CALLBACK_TOKEN: ${{ secrets.LIFECYCLE_CALLBACK_TOKEN }}", self.text)
        self.assertIn('--submission-id "$SUBMISSION_ID"', self.text)
        self.assertIn('--expected-problem-id "$PROBLEM_ID"', self.text)
        self.assertIn('--problem-id "$PROBLEM_ID"', self.text)
        self.assertIn('--statement-revision "$STATEMENT_REVISION"', self.text)
        self.assertIn("github.event_name == 'workflow_dispatch'", self.text)
        self.assertIn('EXPECTED_WORKFLOW_COMMIT: ${{ inputs.workflow_commit }}', self.text)
        self.assertIn('if [ "$GITHUB_SHA" != "$EXPECTED_WORKFLOW_COMMIT" ]; then', self.text)
        self.assertIn(
            "group: submission-${{ github.event_name == 'workflow_dispatch' && inputs.submission_id || github.event.issue.number }}",
            self.text,
        )
        self.assertIn("cancel-in-progress: false", self.text)
        for field in (
            "workflow_commit", "submission_id", "submitted_by",
            "source_repository", "source_commit", "source_visibility",
            "problem_id", "problem_group", "statement_revision",
            "declared_model", "publication_choice",
            "production_metadata_json", "archive_locator_required",
            "archive_sidecar_schema", "archive_state_callback_required",
        ):
            self.assertRegex(
                self.text,
                rf"(?m)^      {field}: \{{description: .+, required: true, type: string\}}$",
            )
        self.assertRegex(self.text, r"(?m)^      callback_environment:$")

    @classmethod
    def setUpClass(cls) -> None:
        cls.text = WORKFLOW.read_text(encoding="utf-8")
        cls.lines = cls.text.splitlines()
        cls.attempt = (REPO_ROOT / ".github/workflows/evaluate-attempt.yml").read_text()
        cls.all_text = cls.text + "\n" + cls.attempt

    def test_evaluation_terminal_receipt_is_frozen_on_original_selected_runner(self) -> None:
        run = self.attempt.index("- name: Run evaluate_submission.py")
        freeze = self.attempt.index("- name: Freeze trusted evaluation terminal receipt")
        metrics = self.attempt.index("- name: Collect source-free acceptance measurements")
        upload = self.attempt.index("- name: Upload evaluate results artifact")
        self.assertLess(run, freeze)
        self.assertLess(freeze, metrics)
        self.assertLess(freeze, upload)
        self.assertIn("started_at=$(date -u +%Y-%m-%dT%H:%M:%S.%3NZ)", self.attempt)
        receipt_step = self.attempt[freeze:metrics]
        for fragment in ("EVALUATE_RESULT: ${{ job.status == 'success' && 'success' || 'failure' }}",
                         'python3 scripts/build_evaluation_receipt.py',
                         "if: always() && github.event_name == 'workflow_dispatch'",
                         '--workflow-run-id "$GITHUB_RUN_ID" --workflow-run-attempt "$GITHUB_RUN_ATTEMPT"',
                         '--source-metadata-sha256 "$SOURCE_METADATA_SHA256"',
                         '--output /tmp/evaluate-out/evaluation-terminal.json'):
            self.assertIn(fragment, receipt_step)
        callback = self.text.split("  evaluation_state:", 1)[1].split("  record:", 1)[0]
        self.assertIn('--terminal-receipt /tmp/evaluation-results/evaluation-terminal.json', callback)
        self.assertIn('--current-run-attempt "$GITHUB_RUN_ATTEMPT"', callback)
        self.assertIn('RUNNER_TIER: ${{ needs.evaluate.outputs.runner_tier }}', callback)
        self.assertNotIn('build_evaluation_receipt.py', callback)

    def test_terminal_failure_normalization_preserves_aggregate_cancellation_gates(self) -> None:
        aggregate = self.text.split("\n  evaluate:\n", 1)[1].split("\n  archive_issue:", 1)[0]
        self.assertIn("!cancelled() && needs.archive.result == 'success'", aggregate)
        self.assertIn("needs.evaluate_standard.result != 'skipped'", aggregate)
        self.assertIn('if [ "$ALLOWLIST_REQUIRED" = true ]; then\n            exit 1', aggregate)
        self.assertIn('test "$LARGE_SUCCEEDED" = true', aggregate)
        self.assertIn('test "$STANDARD_SUCCEEDED" = true', aggregate)
        callback = self.text.split("\n  evaluation_state:", 1)[1].split("\n  record:", 1)[0]
        self.assertIn('EVALUATE_RESULT: ${{ needs.evaluate.result }}', callback)
        self.assertNotIn("job.status", callback)

    def test_workflow_file_exists(self) -> None:
        self.assertTrue(WORKFLOW.is_file(), f"missing {WORKFLOW}")

    def test_archive_precedes_independent_evaluation_without_plaintext_transport(self) -> None:
        # Archive and evaluation deliberately fetch independently. The archive
        # must persist first; evaluation must refetch the frozen identity on
        # its own runner, never receive source through a workflow artifact.
        # One local metadata-only validation plus the two independent source
        # fetches. The validation mode performs no source-host request.
        self.assertEqual(self.all_text.count("python scripts/fetch_submission.py"), 3)
        self.assertEqual(self.text.count("--validate-issue-metadata-only"), 1)
        self.assertEqual(self.all_text.count("python scripts/evaluate_submission.py"), 1)
        # Job headers are the 2-space-indented keys after the top-level
        # `jobs:` line. Slice from there so `on:`/`concurrency:` sub-keys
        # (also 2-indented) are not mistaken for jobs.
        jobs_idx = self.lines.index("jobs:")
        job_headers = [
            ln
            for ln in self.lines[jobs_idx + 1 :]
            if re.match(r"^  \w[\w-]*:$", ln)
        ]
        self.assertEqual(
            job_headers,
            [
                "  intake:", "  evaluate_standard:", "  escalation:", "  evaluate_large:",
                "  evaluate:", "  archive_issue:",
                "  archive_server:", "  archive:",
                "  archive_failure_state:", "  archive_state:",
                "  evaluation_state:", "  record:", "  result_state:", "  notify:", "  measurement_state:",
            ],
            "expected exactly the reviewed submission jobs",
        )
        self.assertNotIn(
            "name: submission-source",
            self.text,
            "the submission source must never be uploaded as an artifact",
        )
        self.assertNotIn("name: submission-audit-ciphertext", self.text)
        evaluate = self.attempt.split("\n  evaluate:", 1)[1]
        archive = self.text.split("\n  archive_issue:", 1)[1].split(
            "\n  archive_server:", 1
        )[0]
        standard = self.text.split("\n  evaluate_standard:", 1)[1].split("\n  escalation:", 1)[0]
        self.assertIn("needs: [intake, archive, archive_state]", standard)
        self.assertIn("needs.archive.result == 'success'", standard)
        self.assertIn("needs.archive_state.result == 'success'", standard)
        self.assertIn("python scripts/fetch_submission.py", evaluate)
        self.assertIn("python scripts/evaluate_submission.py", evaluate)
        self.assertIn("EXPECTED_METADATA_SHA256", evaluate)
        self.assertIn("ref: ${{ inputs.benchmark_commit }}", evaluate)
        self.assertIn("needs: intake", archive)
        self.assertNotIn("needs: evaluate", archive)
        self.assertIn("python scripts/fetch_submission.py", archive)
        self.assertIn("python scripts/archive_submission.py encrypt", archive)
        self.assertIn("python scripts/archive_submission.py push", archive)
        self.assertNotIn("evaluate_submission.py", archive)
        server = self.text.split("\n  archive_server:", 1)[1].split(
            "\n  archive:", 1
        )[0]
        self.assertIn("uses: ./.github/workflows/server-archive.yml", server)
        self.assertIn("id-token: write", server)
        normalized = self.text.split("\n  archive:", 1)[1].split(
            "\n  archive_failure_state:", 1
        )[0]
        self.assertIn("needs: [intake, archive_issue, archive_server]", normalized)
        self.assertIn("Require selected archive lane success", normalized)

    def test_both_checkouts_disable_persisted_credentials(self) -> None:
        # The submissions checkout and the lean-eval checkout share the
        # runner with the untrusted build; neither may leave an
        # authenticated remote in .git/config.
        checkout_sha = "3d3c42e5aac5ba805825da76410c181273ba90b1"
        checkout_shas = set(
            re.findall(r"uses: actions/checkout@([0-9a-f]{40})", self.all_text)
        )
        self.assertEqual(checkout_shas, {checkout_sha})
        # 9: intake; escalation; two each in archive and attempt; one trusted
        # evaluation callback; and record's two.
        self.assertEqual(
            self.all_text.count("uses: actions/checkout@"), 9, "expected 9 checkout steps"
        )
        # The two evaluate-job checkouts must each set persist-credentials:false.
        self.assertGreaterEqual(
            self.all_text.count("persist-credentials: false"),
            2,
            "both evaluate-job checkouts must set persist-credentials: false",
        )
        self.assertIn(
            "persist-credentials: true",
            self.all_text,
            "results-store checkout must retain the App token for its push-retry loop",
        )

    def test_idempotent_lifecycle_callbacks_survive_bounded_state_throttling(self) -> None:
        callbacks = self.text.split("\n  measurement_state:", 1)[0]
        self.assertEqual(callbacks.count("curl --fail-with-body"), 4)
        for option in (
            "--connect-timeout 10",
            "--max-time 30",
            "--retry 15",
            "--retry-delay 60",
            "--retry-max-time 900",
            "--retry-connrefused",
        ):
            self.assertEqual(callbacks.count(option), 4)
        self.assertNotIn("--retry-all-errors", self.text)
        self.assertEqual(self.text.count('--output "$response_file"'), 4)
        self.assertNotIn('cat "$response_file"', self.text)
        for job, following_marker in (
            ("archive_failure_state", "archive_state:"),
            ("archive_state", "evaluation_state:"),
            ("evaluation_state", "record:"),
            ("result_state", "# Catches"),
        ):
            section = self.text.split(f"\n  {job}:", 1)[1].split(
                f"\n  {following_marker}", 1
            )[0]
            self.assertIn("timeout-minutes: 20", section)

    def test_optional_measurements_cannot_block_credit_or_trigger_large_runner_escalation(self) -> None:
        measurement = self.text.split("\n  measurement_state:", 1)[1]
        self.assertIn("continue-on-error: true", measurement)
        self.assertIn("needs: [record, result_state]", measurement)
        self.assertIn("timeout-minutes: 5", measurement)
        self.assertNotIn("--retry 15", measurement)
        collect = self.attempt.split("      - name: Collect source-free acceptance measurements", 1)[1].split("      - name: Copy frozen metadata", 1)[0]
        self.assertIn("continue-on-error: true", collect)
        self.assertIn("inputs.runner_tier", collect)
        self.assertIn("32x64", collect)

    def test_evaluate_disables_unwritable_github_cache(self) -> None:
        # lean-action still fetches Mathlib's independent cache, but must not
        # attempt a GitHub cache save in the untrusted-execution job.
        self.assertRegex(
            self.all_text,
            re.compile(
                r"^      - uses: leanprover/lean-action@[0-9a-f]{40}\n"
                r"        if: steps.configuration.outputs.rejected != 'true'\n"
                r"        with:\n"
                r"          lake-package-directory: lean-eval\n"
                r"          use-mathlib-cache: true\n"
                r"(?:          #.*\n)*"
                r"          use-github-cache: false$",
                re.MULTILINE,
            ),
        )

    def test_root_build_downloads_dependency_caches_before_untrusted_lean(self) -> None:
        # TauCeti must never be compiled during evaluation. lean-action must
        # not build the root before the dependency caches are configured,
        # and the trusted root build must restore every downloaded output
        # into the shared package tree before any untrusted Lean runs.
        evaluate = self.attempt.split("\n  evaluate:", 1)[1]
        lean_action = evaluate.index("uses: leanprover/lean-action@")
        build = evaluate.index(
            "name: Build the benchmark root with downloaded dependency caches"
        )
        action_block = evaluate[lean_action:build]
        for line in ("build: false", "test: false", "lint: false"):
            self.assertIn(f"          {line}\n", action_block)
        self.assertLess(build, evaluate.index("name: Probe sandbox is engaged"))
        self.assertLess(build, evaluate.index("name: Extract submission source"))
        self.assertLess(build, evaluate.index("python scripts/evaluate_submission.py"))
        step = evaluate[build:].split("\n      - ", 1)[0]
        self.assertIn("run: python scripts/build_benchmark_root.py lean-eval\n", step)
        # The Lake cache settings must stay inside that trusted step.
        self.assertNotIn("GITHUB_ENV", self.text)
        self.assertNotIn("fetch_dependency_caches.sh", self.text)

    def test_notify_does_not_assert_a_compile_error(self) -> None:
        # A submission whose proof does not compile exits 0 with
        # `succeeded: false` and is reported by `record`. So a failing
        # `evaluate` job is never that, and saying so sent submitters to
        # debug proofs that had built fine (issue #1078).
        self.assertNotIn("failed to compile", self.text)
        self.assertIn("large_runner_retry.py", self.text)

    def test_notify_leaves_infrastructure_failures_open(self) -> None:
        notify = self.text.split("\n  notify:", 1)[1]
        self.assertNotIn('gh issue close', notify)

    def test_notify_ignores_non_processing_opened_event(self) -> None:
        # Issue Forms can emit both `opened` and `labeled`. If the label is
        # already visible to the opened-event run, intake and all processing
        # jobs intentionally skip; that run must not report an infrastructure
        # failure while the labeled-event run performs the submission.
        notify = self.text.split("\n  notify:", 1)[1]
        self.assertIn("needs: [intake, evaluate, archive, record, escalation]", notify)
        self.assertIn("github.event.action == 'labeled'", notify)
        self.assertIn("github.event.label.name == 'submission'", notify)
        self.assertIn("github.event.action == 'opened'", notify)
        self.assertIn("needs.intake.outputs.evaluate == 'true'", notify)

    def test_invalid_metadata_is_reported_before_source_fetch(self) -> None:
        archive = self.text.split("\n  archive_issue:", 1)[1].split(
            "\n  archive_server:", 1
        )[0]
        self.assertLess(
            archive.index("Validate submitted metadata"),
            archive.index("Mint lean-eval-bot installation token for archival fetch"),
        )
        self.assertIn("--validate-issue-metadata-only", archive)
        self.assertIn("Comment on invalid submitted metadata", archive)
        self.assertIn("the submitted metadata is invalid", archive)
        notify = self.text.split("\n  notify:", 1)[1]
        self.assertIn(
            "needs.archive.outputs.submission_metadata_valid != 'false'", notify
        )

    def test_evaluate_job_permissions_stay_minimal(self) -> None:
        # An explicit permissions block sets every unlisted scope, including
        # Actions cache writes, to none. Keep the untrusted-execution job at
        # exactly the two scopes it needs.
        evaluate_block = self.attempt.split("\n  evaluate:", 1)[1]
        match = re.search(
            r"^    permissions:\n((?:^      [^\n]+\n?)+)",
            evaluate_block,
            re.MULTILINE,
        )
        self.assertIsNotNone(match)
        permissions = [
            line.strip() for line in match.group(1).splitlines()
        ]
        self.assertEqual(permissions, ["contents: read"])

    def test_api_intake_validates_then_labels_and_evaluates_same_run(self) -> None:
        self.assertIn("types: [opened, labeled]", self.text)
        intake_block = self.text.split("\n  intake:", 1)[1].split(
            "\n  evaluate:", 1
        )[0]
        self.assertIn("python scripts/validate_submission_intake.py", intake_block)
        self.assertIn("--add-label submission", intake_block)
        self.assertIn(
            "!contains(github.event.issue.labels.*.name, 'submission')",
            intake_block,
        )
        self.assertLess(
            intake_block.index("python scripts/validate_submission_intake.py"),
            intake_block.index("--add-label submission"),
        )
        self.assertIn("issues: write", intake_block)
        evaluate_header = self.text.split("\n  evaluate_standard:", 1)[1].split(
            "\n  escalation:", 1
        )[0]
        self.assertIn("needs: [intake, archive, archive_state]", evaluate_header)
        self.assertIn("needs.intake.outputs.evaluate == 'true'", evaluate_header)
        self.assertIn("github.event.label.name == 'submission'", evaluate_header)

    def test_git_state_stripped_from_both_checkouts(self) -> None:
        self.assertIn(
            "rm -rf .git lean-eval/.git",
            self.all_text,
            "must strip .git from BOTH the submissions and lean-eval checkouts",
        )

    def test_benchmark_commit_comes_from_lean_eval_head(self) -> None:
        self.assertIn(
            'echo "sha=$(git -C lean-eval rev-parse HEAD)" >> "$GITHUB_OUTPUT"',
            self.text,
            "benchmark_commit must be the resolved leanprover/lean-eval@main HEAD",
        )
        self.assertNotRegex(
            self.text,
            r"--benchmark-commit\s+.*github\.sha",
            "benchmark_commit must NOT be github.sha (that is the submissions repo)",
        )

    def test_lean_eval_checked_out_at_main(self) -> None:
        self.assertIn("repository: leanprover/lean-eval", self.text)
        self.assertIn("path: lean-eval", self.text)

    def test_probes_run_from_the_lean_eval_checkout(self) -> None:
        self.assertIn(
            "python lean-eval/scripts/sandbox_engaged_probe.py", self.all_text
        )
        self.assertIn(
            "python lean-eval/scripts/security_probes/env_dump_probe.py", self.all_text
        )

    def test_app_token_is_step_scoped(self) -> None:
        # Each independent fetch gets a token only in that fetch step's env,
        # never in a job-level env/secrets block.
        self.assertEqual(
            self.all_text.count("APP_INSTALLATION_TOKEN:"),
            2,
            "both app tokens must be confined to their fetch steps",
        )

    def test_record_uses_a_separate_results_store_checkout(self) -> None:
        # The push-retry loop resets origin/main; it must operate on a
        # checkout (`results-store/`) distinct from the one holding
        # update_leaderboard.py (`code/`), so the loop cannot reset the
        # running script out from under itself.
        self.assertIn("path: code", self.text)
        self.assertIn("path: results-store", self.text)
        self.assertIn(
            "python code/scripts/update_leaderboard.py", self.text
        )
        self.assertIn("--leaderboard-dir results-store", self.text)
        self.assertRegex(
            self.text,
            r'git -C results-store reset --hard "origin/\$RESULTS_BRANCH"',
            "the reset/push loop must target the results-store checkout",
        )

    def test_record_dispatches_leaderboard_redeploy(self) -> None:
        self.assertIn("event_type=results-advanced", self.text)
        self.assertIn(
            "repos/leanprover/lean-eval-leaderboard/dispatches", self.text
        )

    def test_archive_token_is_step_scoped(self) -> None:
        # Mirrors the APP_INSTALLATION_TOKEN invariant: the
        # lean-eval-archiver installation token (write access to
        # leanprover/lean-eval-audit) must appear in exactly one
        # step-scoped env block, never at job level.
        self.assertEqual(
            self.text.count("ARCHIVER_TOKEN:"),
            1,
            "the archiver token must be set in exactly one (step-scoped) env block",
        )

    def test_archive_state_callback_is_source_free_and_step_scoped(self) -> None:
        self.assertEqual(
            self.text.count("LIFECYCLE_CALLBACK_TOKEN: ${{ secrets.LIFECYCLE_CALLBACK_TOKEN }}"),
            5,
        )
        failure_callback = self.text.split("\n  archive_failure_state:", 1)[1].split("\n  archive_state:", 1)[0]
        self.assertIn("/internal/v1/archive-failed", failure_callback)
        self.assertNotIn("actions/checkout", failure_callback)
        self.assertNotIn("submission-audit-ciphertext", failure_callback)
        archive_callback = self.text.split("\n  archive_state:", 1)[1].split("\n  evaluation_state:", 1)[0]
        self.assertIn("needs: archive", archive_callback)
        self.assertIn("name: submission-archive-completion", archive_callback)
        self.assertNotIn("submission-audit-ciphertext", archive_callback)
        self.assertNotIn("submission-results", archive_callback)
        self.assertNotIn("actions/checkout", archive_callback)
        evaluation_callback = self.text.split("\n  evaluation_state:", 1)[1].split("\n  record:", 1)[0]
        self.assertIn("scripts/build_evaluation_completion.py", evaluation_callback)
        self.assertIn("/internal/v1/evaluation-completed", evaluation_callback)
        self.assertNotIn("submission-audit-ciphertext", evaluation_callback)
        evaluate = self.attempt.split("\n  evaluate:", 1)[1]
        self.assertNotIn("LIFECYCLE_CALLBACK_TOKEN", evaluate)
        result_callback = self.text.split("\n  result_state:", 1)[1].split("\n  # Catches", 1)[0]
        self.assertIn("/internal/v1/result-completed", result_callback)
        self.assertIn("name: submission-result-completion", result_callback)
        self.assertIn('"result_identity_conflicted"', result_callback)
        self.assertIn('"already_result_identity_conflicted"', result_callback)
        self.assertNotIn("submission-results", result_callback)
        self.assertNotIn("actions/checkout", result_callback)

    def test_staging_results_are_isolated_and_receipted(self) -> None:
        record = self.text.split("\n  record:", 1)[1].split("\n  result_state:", 1)[0]
        self.assertIn("'staging-results' || 'main'", record)
        self.assertIn('push origin "HEAD:$RESULTS_BRANCH"', record)
        self.assertIn("scripts/build_server_result_receipt.py", record)
        self.assertNotIn("scripts/build_result_receipt.py", record)
        self.assertIn("name: submission-result-completion", record)
        self.assertIn(
            "if: github.event_name == 'issues' || inputs.callback_environment == 'production'",
            record,
        )

    def test_result_receipt_requires_matching_provenance(self) -> None:
        record = self.text.split("\n  record:", 1)[1].split("\n  result_state:", 1)[0]
        start = record.index("- name: Build exact Results receipt")
        end = record.index("- name: Upload source-free Results receipt")
        receipt_steps = record[start:end]
        self.assertIn(
            "BENCHMARK_COMMIT: ${{ needs.evaluate.outputs.benchmark_commit }}",
            receipt_steps,
        )
        self.assertIn('--benchmark-commit "$BENCHMARK_COMMIT"', receipt_steps)
        self.assertIn("--disposition-output /tmp/result-disposition.json", receipt_steps)
        self.assertIn('if [ "$status" -eq 3 ]; then', receipt_steps)
        self.assertIn('test "$status" -eq 0', receipt_steps)
        self.assertIn("name: submission-result-disposition", receipt_steps)
        not_bound = "if: steps.result_receipt.outputs.disposition == 'existing_result_not_bound'"
        self.assertEqual(receipt_steps.count(not_bound), 2)
        self.assertLess(
            receipt_steps.index("name: submission-result-disposition"),
            receipt_steps.index("- name: Require operator reconciliation"),
        )
        # A non-binding disposition never marks a receipt ready for State.
        disposition_branch = receipt_steps.split('if [ "$status" -eq 3 ]; then', 1)[1]
        disposition_branch = disposition_branch.split("fi\n", 1)[0]
        self.assertNotIn("ready=true", disposition_branch)

    def test_record_waits_on_archive(self) -> None:
        # Policy: a recorded leaderboard entry implies a durable
        # archived copy of the source. The `record` job therefore has
        # to depend on `archive`, so that an archive failure suppresses
        # the leaderboard write.
        self.assertIn(
            "needs: [evaluate, archive, archive_state, evaluation_state]",
            self.text,
            "record must depend on evaluation, archive, and server State handoff",
        )

    def test_record_overrides_skipped_intake_without_weakening_gates(self) -> None:
        # Ordinary Issue Form submissions evaluate from the `labeled` event,
        # where `intake` is intentionally skipped. GitHub's implicit
        # `success()` otherwise propagates that skipped ancestor through
        # `evaluate` and `archive` and silently skips `record`. The explicit
        # condition must bypass only that implicit guard: both direct jobs
        # still have to succeed before any leaderboard write can run.
        record_header = self.text.split("\n  record:", 1)[1].split(
            "\n    runs-on:", 1
        )[0]
        self.assertIn("always()", record_header)
        self.assertIn("needs.evaluate.result == 'success'", record_header)
        self.assertIn("needs.archive.result == 'success'", record_header)
        self.assertIn("needs.evaluation_state.result == 'success'", record_header)

    def test_archive_uses_archiver_app_scoped_to_audit_repo(self) -> None:
        self.assertIn("LEAN_EVAL_ARCHIVER_CLIENT_ID", self.text)
        self.assertIn("LEAN_EVAL_ARCHIVER_PRIVATE_KEY", self.text)
        # The installation token must be scoped to the audit repo only,
        # not to the entire org. `actions/create-github-app-token`
        # honours `repositories:` to narrow the scope.
        self.assertRegex(
            self.text,
            r"repositories:\s*lean-eval-audit\b",
            "the archiver token must be scoped to lean-eval-audit only",
        )

    def test_app_tokens_use_client_ids(self) -> None:
        # create-github-app-token v3 deprecates app-id. Bind each Client
        # ID to the matching private key so a secret-name swap cannot
        # produce an invalid JWT in production.
        pairs = re.findall(
            r"^\s+client-id: \$\{\{ secrets\.(LEAN_EVAL_\w+)_CLIENT_ID \}\}\n"
            r"\s+private-key: \$\{\{ secrets\.(LEAN_EVAL_\w+)_PRIVATE_KEY \}\}$",
            self.all_text,
            re.MULTILINE,
        )
        self.assertEqual(
            pairs,
            [
                ("LEAN_EVAL_BOT", "LEAN_EVAL_BOT"),
                ("LEAN_EVAL_ARCHIVER", "LEAN_EVAL_ARCHIVER"),
                ("LEAN_EVAL_RECORDER", "LEAN_EVAL_RECORDER"),
                ("LEAN_EVAL_BOT", "LEAN_EVAL_BOT"),
            ],
        )
        self.assertNotRegex(
            self.all_text,
            re.compile(r"^\s+app-id:", re.MULTILINE),
        )

    def test_archive_lanes_share_problem_specific_size_policy(self) -> None:
        server = (REPO_ROOT / ".github/workflows/server-archive.yml").read_text()
        for workflow in (self.text, server):
            self.assertIn("python scripts/submission_limits.py", workflow)
            self.assertIn("--source-tar /tmp/archive-fetch/source.tar.gz", workflow)
            self.assertIn("--metadata /tmp/archive-fetch/metadata.json", workflow)
        self.assertNotIn("CAP_BYTES=$((100 * 1000 * 1000))", self.text)

    def test_evaluation_is_gated_on_durable_archive(self) -> None:
        # Encryption and persistence happen inside archive; only a successful
        # archive (plus server State acknowledgement) may unlock evaluation.
        self.assertIn(
            "audit_ciphertext_ready: ${{ steps.audit_status.outputs.ready }}",
            self.text,
            "archive must classify encryption failures for callbacks and notification",
        )
        self.assertIn(
            "needs.archive.result == 'success'",
            self.text,
            "evaluation must require successful durable archival",
        )
        self.assertIn(
            "needs.archive.outputs.audit_ciphertext_ready",
            self.text,
            "callbacks and notify must use archive's classified output",
        )
        self.assertNotIn("submission-audit-ciphertext", self.text)

    def test_pre_evaluation_archive_does_not_claim_an_evaluator_verdict(self) -> None:
        archive = self.text.split("\n  archive_issue:", 1)[1].split(
            "\n  archive_server:", 1
        )[0]
        self.assertNotIn("submission-results", archive)
        self.assertNotIn("--summary", archive)
        self.assertNotIn("--results", archive)


class SubmissionIssueFormTests(unittest.TestCase):
    def test_publication_tradeoff_and_snapshot_fields_are_present(self) -> None:
        text = ISSUE_FORM.read_text(encoding="utf-8")
        self.assertIn("LeanEval supports open science", text)
        self.assertIn("id: solution_publication_status", text)
        self.assertIn("id: publication_date", text)
        self.assertIn("id: intended_publication_date", text)
        self.assertIn("YYYY-MM-DD", text)
        self.assertIn("There is no required embargo", text)


if __name__ == "__main__":
    unittest.main()
