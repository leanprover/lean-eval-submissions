"""Runner-pool selection for evaluation attempts.

`scripts/evaluate_runner_pool.py` is the only definition of which runners
serve which tier. These tests pin that table and assert that the workflows
use exactly the expressions it renders.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import evaluate_runner_pool as pool  # noqa: E402
import evaluation_runner_watchdog as watchdog  # noqa: E402

ATTEMPT = (ROOT / ".github/workflows/evaluate-attempt.yml").read_text(encoding="utf-8")
SUBMISSION = (ROOT / ".github/workflows/submission.yml").read_text(encoding="utf-8")
WATCHDOG = (ROOT / ".github/workflows/evaluation-runner-watchdog.yml").read_text(encoding="utf-8")


def job(text: str, name: str) -> str:
    body = text.split(f"\n  {name}:\n", 1)[1]
    return re.split(r"(?m)^  [a-z_]+:$", body, maxsplit=1)[0]


def step_script(text: str, name: str) -> str:
    """The `run: |` body of a workflow step, dedented."""
    step = text.split(f"      - name: {name}\n", 1)[1]
    lines = step.split("        run: |\n", 1)[1].splitlines()
    body = []
    for line in lines:
        if line.strip() and not line.startswith(" " * 10):
            break
        body.append(line[10:])
    return "\n".join(body) + "\n"


def run_step(name: str, env: dict[str, str]) -> tuple[int, dict[str, str], str]:
    with tempfile.TemporaryDirectory() as directory:
        output = pathlib.Path(directory) / "output"
        output.touch()
        result = subprocess.run(
            ["bash", "-e", "-c", step_script(ATTEMPT, name)], capture_output=True, text=True,
            env={"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(output),
                 "GITHUB_RUN_ATTEMPT": "1", **env})
        values = dict(line.split("=", 1) for line in output.read_text().splitlines() if "=" in line)
        return result.returncode, values, result.stdout + result.stderr


class RecordAttemptOutcomeTests(unittest.TestCase):
    """The Record step classifies BAIF failures before any evaluation verdict."""

    def record(self, events: tuple[int, int] | None = None, **env: str) -> dict[str, str]:
        with tempfile.TemporaryDirectory() as directory:
            memory = pathlib.Path(directory) / "memory.events"
            if events is not None:
                memory.write_text(f"low 0\nhigh 0\nmax 0\noom {events[0]}\noom_kill {events[1]}\n")
            base = {"STATUS": "failure", "RUNNER_OUTCOME": "success", "RUNNER_POOL": "baif",
                    "MEMORY_EVENTS": str(memory), "OOM_BEFORE": "0", "OOM_KILL_BEFORE": "0",
                    "SANDBOX_OUTCOMES": "success success success", "EVALUATION_OUTCOME": "skipped",
                    "REPORT": str(pathlib.Path(directory) / "resource-report.json")}
            code, values, log = run_step("Record attempt outcome", {**base, **env})
            self.assertEqual(code, 0, log)
            return values

    def test_a_host_memory_kill_during_setup_is_infrastructure(self) -> None:
        # build_benchmark_root.py or a cache unpack killed by slice pressure:
        # the evaluation step never ran and wrote no report.
        self.assertEqual(self.record((0, 1))["infrastructure_failure"], "true")

    def test_the_slots_own_limit_and_ordinary_setup_failures_are_not(self) -> None:
        self.assertEqual(self.record((1, 1))["infrastructure_failure"], "false")
        self.assertEqual(self.record((0, 0))["infrastructure_failure"], "false")
        # The wrapper killed at the job's own limit is a genuine OOM, report or not.
        self.assertEqual(self.record((1, 1), EVALUATION_OUTCOME="failure")["infrastructure_failure"], "false")

    def test_kills_beyond_the_own_limit_events_are_infrastructure(self) -> None:
        # An earlier own-limit OOM does not hide a later host kill.
        self.assertEqual(self.record((1, 2))["infrastructure_failure"], "true")
        # Without readable counters a host kill cannot be ruled out.
        self.assertEqual(self.record(None)["infrastructure_failure"], "true")
        self.assertEqual(self.record((0, 0), OOM_BEFORE="")["infrastructure_failure"], "true")

    def test_a_successful_job_is_never_infrastructure(self) -> None:
        values = self.record((0, 1), STATUS="success", EVALUATION_OUTCOME="success")
        self.assertEqual((values["succeeded"], values["infrastructure_failure"]), ("true", "false"))

    def test_failed_sandbox_setup_on_baif_is_infrastructure(self) -> None:
        for outcomes in ("failure skipped skipped", "success failure skipped", "success success failure"):
            self.assertEqual(self.record((0, 0), SANDBOX_OUTCOMES=outcomes)["infrastructure_failure"], "true")
        # Elsewhere the sandbox steps keep their previous meaning.
        values = self.record((0, 0), RUNNER_POOL="github", SANDBOX_OUTCOMES="success failure skipped")
        self.assertEqual(values["infrastructure_failure"], "false")

    def test_a_disk_short_before_the_evaluation_is_infrastructure_on_every_pool(self) -> None:
        for pool in ("baif", "github", "namespace"):
            for reason, expected in (("host_disk_pressure", "true"), ("disk_limit_exceeded", "false")):
                with tempfile.TemporaryDirectory() as directory:
                    report = pathlib.Path(directory) / "resource-report.json"
                    report.write_text(json.dumps({"exit_code": -15, "resource_reason": reason}))
                    values = self.record((0, 0), RUNNER_POOL=pool, EVALUATION_OUTCOME="failure",
                                         REPORT=str(report))
                self.assertEqual(values["infrastructure_failure"], expected, (pool, reason))
                self.assertEqual(values["succeeded"], "false")

    def test_an_unidentified_runner_is_infrastructure(self) -> None:
        values = self.record(None, RUNNER_OUTCOME="failure", RUNNER_POOL="")
        self.assertEqual(values["infrastructure_failure"], "true")

    def test_a_missing_report_after_the_evaluation_ran_is_infrastructure_on_baif_only(self) -> None:
        self.assertEqual(self.record((0, 0), EVALUATION_OUTCOME="failure")["infrastructure_failure"], "true")
        self.assertEqual(self.record((0, 0), RUNNER_POOL="namespace",
                                     EVALUATION_OUTCOME="failure")["infrastructure_failure"], "false")


class IdentifyRunnerPoolTests(unittest.TestCase):
    def identify(self, **env: str) -> tuple[int, dict[str, str], str]:
        return run_step("Identify runner pool", {"RUNNER_TIER": "standard", **env})

    def test_github_hosted_and_requested_namespace_are_identified(self) -> None:
        code, values, log = self.identify(RUNNER_ENVIRONMENT="github-hosted", REQUESTED_POOL="baif-degraded")
        self.assertEqual((code, values["pool"]), (0, "github"), log)
        code, values, log = self.identify(RUNNER_ENVIRONMENT="self-hosted", REQUESTED_POOL="Namespace")
        self.assertEqual((code, values["pool"]), (0, "namespace"), log)

    def test_a_self_hosted_runner_without_baif_variables_is_refused(self) -> None:
        for requested in ("baif", "github", ""):
            code, values, log = self.identify(RUNNER_ENVIRONMENT="self-hosted", REQUESTED_POOL=requested)
            self.assertNotEqual(code, 0, requested)
            self.assertNotIn("pool", values)
            self.assertIn("without LEAN_EVAL_BAIF_SLOT", log)

    def test_a_baif_slot_without_a_valid_memory_limit_is_refused(self) -> None:
        code, values, log = self.identify(LEAN_EVAL_BAIF_SLOT="s1", LEAN_EVAL_BAIF_MEMORY_MAX="lots")
        self.assertNotEqual(code, 0)
        self.assertNotIn("pool", values)


class RunnerPoolTableTests(unittest.TestCase):
    def test_unset_off_and_unknown_values_hold_every_attempt(self) -> None:
        # Until an operator sets the variable, nothing is evaluated anywhere.
        for value in ("", "off", "OFF", "baif ", "nscloud", "true"):
            for tier in pool.TIERS:
                self.assertFalse(pool.serves(value, tier), (value, tier))

    def test_baif_serves_both_tiers_on_the_contract_labels(self) -> None:
        self.assertEqual(pool.labels("baif", "standard"), ["self-hosted", "lean-eval-baif-standard"])
        self.assertEqual(pool.labels("baif", "large"), ["self-hosted", "lean-eval-baif-large"])

    def test_fallbacks_serve_standard_on_pinned_github_hosted_runners_only(self) -> None:
        for value in ("baif-degraded", "github"):
            self.assertEqual(pool.labels(value, "standard"), ["ubuntu-24.04"])
            # GitHub-hosted runners stop jobs at six hours: no large tier.
            self.assertIsNone(pool.labels(value, "large"))

    def test_namespace_is_an_explicit_opt_in_with_the_historical_labels(self) -> None:
        self.assertEqual(pool.labels("namespace", "standard"), [
            "nscloud-ubuntu-24.04-amd64-16x32-with-features",
            "namespace-features:container.privileged=true"])
        self.assertEqual(pool.labels("namespace", "large"), [
            "nscloud-ubuntu-24.04-amd64-32x64-with-features",
            "namespace-features:container.privileged=true"])

    def test_every_label_is_known_to_actionlint(self) -> None:
        config = (ROOT / ".github/actionlint.yaml").read_text(encoding="utf-8")
        for tiers in pool.POOLS.values():
            for labels in tiers.values():
                for label in labels:
                    if label not in {"self-hosted", "ubuntu-24.04"}:
                        self.assertIn(f"    - {label}\n", config)


class AttemptWorkflowTests(unittest.TestCase):
    def test_runs_on_and_admission_use_the_rendered_table(self) -> None:
        admission = f"${{{{ {pool.admission_expression()} }}}}"
        runner_pool = job(ATTEMPT, "runner_pool")
        evaluate = job(ATTEMPT, "evaluate")
        self.assertIn(f"          SERVED: {admission}\n", runner_pool)
        self.assertIn('if [ "$SERVED" != true ]; then', runner_pool)
        self.assertIn("    needs: runner_pool\n", evaluate)
        self.assertIn(f"    if: {admission}\n", evaluate)
        self.assertIn(f"    runs-on: ${{{{ {pool.runs_on_expression()} }}}}\n", evaluate)
        self.assertNotIn("nscloud", evaluate.split("    runs-on:", 1)[1].split("\n", 1)[0].replace(
            pool.runs_on_expression(), ""))

    def test_runner_pool_job_is_cheap_and_unprivileged(self) -> None:
        runner_pool = job(ATTEMPT, "runner_pool")
        self.assertIn("    runs-on: ubuntu-26.04\n", runner_pool)
        self.assertIn("    permissions: {}\n", runner_pool)
        self.assertNotIn("secrets.", runner_pool)
        self.assertNotIn("uses:", runner_pool)

    def test_baif_hook_contract_job_id_is_evaluate(self) -> None:
        # The BAIF job-started hook admits only GITHUB_JOB == evaluate.
        self.assertIn("\njobs:\n", ATTEMPT)
        self.assertEqual(
            [line.strip() for line in ATTEMPT.split("\njobs:\n", 1)[1].splitlines()
             if line.startswith("  ") and not line.startswith("   ") and line.strip().endswith(":")],
            ["runner_pool:", "evaluate:"])

    def test_root_steps_are_skipped_on_baif(self) -> None:
        free = ATTEMPT.split("      - name: Free disk space for Mathlib cache\n", 1)[1].split("\n      - ", 1)[0]
        self.assertIn("if: steps.runner.outputs.pool != 'baif'", free)
        bwrap = ATTEMPT.split("      - name: Install bubblewrap for Lake comparator\n", 1)[1].split("\n      - ", 1)[0]
        self.assertIn('if [ "$RUNNER_POOL" != baif ]; then\n            sudo apt-get update', bwrap)
        identify = ATTEMPT.split("      - name: Identify runner pool\n", 1)[1].split("\n      - ", 1)[0]
        # Decided from the runner, not from a variable that can change while
        # queued; the variable only confirms that a bare self-hosted runner
        # was meant to be Namespace.
        self.assertLess(identify.index('if [ -n "${LEAN_EVAL_BAIF_SLOT:-}" ]; then'),
                        identify.index("REQUESTED_POOL,,"))
        self.assertEqual(identify.count("vars."), 1)

    def test_disk_watch_is_wired_for_every_pool(self) -> None:
        run = ATTEMPT.split("      - name: Run evaluate_submission.py\n", 1)[1].split("\n      - ", 1)[0]
        # The workspaces live under lean-eval/, on the runner's work disk.
        self.assertIn("DISK_ARGS=(--disk-path lean-eval)\n", run)
        self.assertIn('if [ "$RUNNER_POOL" = baif ]; then\n            DISK_ARGS+=(--disk-min-budget-gb 100)', run)
        self.assertIn('"${SHARED_HOST_ARGS[@]}" "${DISK_ARGS[@]}" -- \\', run)
        outcome = ATTEMPT.split("      - name: Record attempt outcome\n", 1)[1]
        self.assertIn('"host_disk_pressure"', outcome)

    def test_bwrap_profile_never_touches_another_tenant(self) -> None:
        script = (ROOT / "scripts/install_bwrap.sh").read_text(encoding="utf-8")
        self.assertNotIn("palomar-bwrap", script)
        self.assertIn('profile="/etc/apparmor.d/lean-eval-bwrap"', script)
        # A working user namespace (BAIF's per-slot profile) loads nothing.
        check = script.index('if ! userns_works; then')
        self.assertLess(check, script.index("sudo tee"))
        self.assertIn('"$PREFIX/bwrap" --unshare-user --ro-bind / / true', script)

    def test_shared_host_memory_classification_is_wired(self) -> None:
        run = ATTEMPT.split("      - name: Run evaluate_submission.py\n", 1)[1].split("\n      - ", 1)[0]
        self.assertIn("SHARED_HOST_ARGS+=(--shared-host)", run)
        self.assertIn('"${SHARED_HOST_ARGS[@]}" "${DISK_ARGS[@]}" -- \\', run)
        outcome = ATTEMPT.split("      - name: Record attempt outcome\n", 1)[1]
        self.assertIn("if: always()", outcome)
        self.assertIn('"host_memory_pressure"', outcome)
        self.assertIn("infrastructure_failure: ${{ steps.outcome.outputs.infrastructure_failure }}", ATTEMPT)
        self.assertIn("value: ${{ jobs.evaluate.outputs.infrastructure_failure }}", ATTEMPT)


class SubmissionWorkflowTests(unittest.TestCase):
    def test_infrastructure_failures_record_nothing_in_state(self) -> None:
        evaluation_state = job(SUBMISSION, "evaluation_state")
        self.assertIn("&& needs.evaluate.outputs.infrastructure_failure == 'false'\n", evaluation_state)
        normalize = job(SUBMISSION, "evaluate")
        self.assertIn("infrastructure_failure: ${{ steps.infrastructure.outputs.failure }}", normalize)
        # The watchdog finds held runs by this exact step name.
        self.assertIn(f"      - name: {watchdog.HOLD_STEP}\n", normalize)
        self.assertLess(normalize.index(watchdog.HOLD_STEP),
                        normalize.index("Require a completed final evaluation"))

    def test_evaluation_state_passes_the_final_attempts_resource_report(self) -> None:
        state = job(SUBMISSION, "evaluation_state")
        self.assertIn("--resource-report /tmp/evaluation-results/resource-report.json", state)
        self.assertLess(state.index("evaluation evidence comes from another run attempt"),
                        state.index("--resource-report"))

    def test_escalation_receives_the_standard_attempt_outputs(self) -> None:
        escalation = job(SUBMISSION, "escalation")
        self.assertIn("STANDARD_SUCCEEDED: ${{ needs.evaluate_standard.outputs.succeeded }}", escalation)
        self.assertIn('--standard-succeeded "$STANDARD_SUCCEEDED"', escalation)
        self.assertIn('--standard-infrastructure-failure "$STANDARD_INFRASTRUCTURE_FAILURE"', escalation)

    def test_evidence_is_bound_to_the_attempt_that_produced_it(self) -> None:
        escalation = job(SUBMISSION, "escalation")
        self.assertIn('--expected-run-attempt "$STANDARD_RUN_ATTEMPT"', escalation)
        self.assertIn("--receipt /tmp/standard-results/evaluation-terminal.json", escalation)
        state = job(SUBMISSION, "evaluation_state")
        self.assertIn("needs.evaluate.outputs.infrastructure_failure == 'false'", state)
        self.assertIn("EVALUATION_RUN_ATTEMPT: ${{ needs.evaluate.outputs.evaluation_run_attempt }}", state)
        self.assertLess(state.index("evaluation evidence comes from another run attempt"),
                        state.index("scripts/build_evaluation_completion.py"))
        self.assertIn('echo "run_attempt=$GITHUB_RUN_ATTEMPT"', ATTEMPT)
        self.assertIn('--workflow-run-attempt "$GITHUB_RUN_ATTEMPT"', ATTEMPT)

    def test_record_reads_the_snapshot_and_sandbox_steps_it_classifies(self) -> None:
        record = ATTEMPT.split("      - name: Record attempt outcome\n", 1)[1]
        for expression in ("steps.runner.outcome", "steps.runner.outputs.memory_events",
                           "steps.runner.outputs.oom_kill", "steps.bwrap.outcome",
                           "steps.probe_sandbox.outcome", "steps.probe_env.outcome",
                           "steps.evaluation.outcome"):
            self.assertIn(expression, record)
        for step_id in ("probe_sandbox", "probe_env", "bwrap", "evaluation", "runner"):
            self.assertIn(f"\n        id: {step_id}\n", ATTEMPT)

    def test_pool_lookup_is_case_insensitive_like_github(self) -> None:
        self.assertEqual(pool.labels("BAIF", "large"), pool.labels("baif", "large"))
        self.assertTrue(pool.serves("Namespace", "standard"))
        self.assertFalse(pool.serves("Off", "standard"))

    def test_attempt_job_names_match_the_watchdog(self) -> None:
        for tier in pool.TIERS:
            self.assertIn(f"\n  evaluate_{tier}:\n", SUBMISSION)
            self.assertIn("uses: ./.github/workflows/evaluate-attempt.yml",
                          job(SUBMISSION, f"evaluate_{tier}"))


class WatchdogWorkflowTests(unittest.TestCase):
    def test_runs_only_on_protected_main_with_minimal_permissions(self) -> None:
        self.assertIn("if: github.ref == 'refs/heads/main' && github.repository == "
                      "'leanprover/lean-eval-submissions'", WATCHDOG)
        self.assertIn("\npermissions: {}\n", WATCHDOG)
        permissions = WATCHDOG.split("    permissions:\n", 1)[1].split("    steps:", 1)[0]
        granted = sorted(line.strip() for line in permissions.splitlines()
                         if line.strip() and not line.strip().startswith("#"))
        self.assertEqual(granted, ["actions: write", "checks: read", "contents: read", "issues: write"])
        self.assertIn("cancel-in-progress: false", WATCHDOG)

    def test_manual_dispatch_scans_every_recent_run(self) -> None:
        self.assertIn('if [ "$EVENT_NAME" = workflow_dispatch ]; then full=(--full); fi', WATCHDOG)

    def test_full_scans_leave_a_short_lived_artifact_for_the_next_tick(self) -> None:
        self.assertIn('--full-scan-marker "$RUNNER_TEMP/watchdog-full-scan/completed-at"', WATCHDOG)
        upload = WATCHDOG.split("      - name: Record the full scan\n", 1)[1]
        self.assertIn(f"name: {watchdog.FULL_SCAN_ARTIFACT}", upload)
        self.assertIn("if-no-files-found: ignore", upload)
        self.assertIn("retention-days: 1", upload)

    def test_admin_app_is_optional_and_repository_scoped(self) -> None:
        mint = WATCHDOG.split("      - name: Mint lean-eval-runner-watchdog installation token\n", 1)[1]
        self.assertIn("if: vars.RUNNER_WATCHDOG_APP_ENABLED == 'true'", mint)
        self.assertIn("repositories: lean-eval-submissions", mint)
        self.assertIn("RUNNER_ADMIN_TOKEN: ${{ steps.admin_token.outputs.token }}", WATCHDOG)


if __name__ == "__main__":
    unittest.main()
