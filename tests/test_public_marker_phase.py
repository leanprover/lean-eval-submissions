from __future__ import annotations

import copy
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("finite_marker", ROOT / "runtime-guard-staging/marker.py")
marker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(marker)
SHA = "a" * 40
VERSION = "71d1eba9-a3eb-4361-ba60-e979fdc40999"
SECRET = "AGE-SECRET-KEY-secret-sentinel-never-for-output"


class FiniteMarkerPhaseTests(unittest.TestCase):
    def fixture(self, temp):
        root = pathlib.Path(temp)
        (root / "server").mkdir()
        profile_path = root / f"evidence/public-replay/profiles/{marker.campaign.FAMILIES['a'][0]}.json"
        profile_path.parent.mkdir(parents=True)
        profile_path.write_bytes((ROOT / profile_path.relative_to(root)).read_bytes())
        env = {"RUNNER_TEMP": temp, "GITHUB_SHA": SHA, "GITHUB_REPOSITORY": "leanprover/lean-eval-submissions",
               "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/tags/lean-eval-dispatch/" + SHA,
               "GITHUB_REF_PROTECTED": "true", "GITHUB_RUN_ID": "44690000000", "GITHUB_RUN_ATTEMPT": "1",
               "GITHUB_WORKFLOW_REF": "leanprover/lean-eval-submissions/" + marker.WORKFLOW + "@refs/tags/lean-eval-dispatch/" + SHA,
               "GITHUB_WORKFLOW_SHA": SHA}
        return root, env

    def prepared(self, root):
        directory = root / "finite-marker-phase"
        marker.prepare(directory)
        receipt = marker.campaign.load(directory / "receipt.json")
        receipt.update(created=True, worker_version=VERSION, namespaces={"REPLAY_SANDBOX": "1" * 32, "REPLAY_TERMINAL_RECEIPT": "2" * 32},
                       health={"status": "ok"}, application_id="00000000-0000-4000-8000-000000000000", application_version=1,
                       application_created_at="2026-11-20T07:00:00Z")
        marker.write(directory / "receipt.json", receipt)
        return directory

    def observation(self, directory):
        return {"schema_version": 1, "request_id": "0198c4ee-7d2d-7b35-8d20-cd5db8aa9a6f",
                "runner_nonce": marker.campaign.load(directory / "nonce.json")["runner_nonce"],
                "archive_ciphertext_sha256": "b" * 64, "marker_sha256": "c" * 64,
                "ciphertext_base64": "Zml4dHVyZQ==", "plaintext_identity_base64": SECRET}

    def journal(self, scope, expected, state="prepared", events=None):
        if state == "terminal" and events is None:
            events = []
            for operation in marker.OPERATIONS:
                events.extend([{"operation": operation, "state": "started"}, {"operation": operation, "state": "succeeded", "elapsed_ms": 0}])
        return {"schema_version": 1, "binding": expected, "start_before": scope["start_before"], "retain_until": scope["retain_until"],
                "state": state, "claimed": state != "prepared", "events": events or [],
                "operation_outcome": "succeeded" if state == "terminal" else "pending" if state == "active" else "not_attempted",
                "destruction_outcome": "succeeded" if state == "terminal" else "not_attempted"}

    @staticmethod
    def raw(post):
        # Exercise the real byte-level client path below the JSON parser.
        def call(path, body, credential, timeout=5, checkpoint=None):
            status, value = post(path, body, credential, timeout, checkpoint)
            return status, value if isinstance(value, bytes) else json.dumps(value).encode()
        return call

    @staticmethod
    def envelope(journal):
        return {"schema_version": 1, "journal": journal, "provider_boundary": "unknown", "configuration_awaited": False}

    def test_source_free_preparation_exact_config_and_tag_workflow_admission(self):
        with tempfile.TemporaryDirectory() as temp:
            root, env = self.fixture(temp)
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(marker, "ROOT", root), \
                 mock.patch.object(marker.campaign, "prepare", side_effect=AssertionError("Source prepare forbidden")), \
                 mock.patch.object(marker.campaign, "run_case", side_effect=AssertionError("Source run forbidden")):
                directory = self.prepared(root)
                config = marker.campaign.load(directory / "config.json")
                self.assertEqual(config["observability"], {"enabled": False})
                self.assertEqual(config["version_metadata"], {"binding": "CF_VERSION_METADATA"})
                self.assertEqual(config["vars"]["REPLAY_ENABLED"], "false")
                self.assertEqual(config["vars"]["HISTORICAL_PUBLIC_REPLAY_ENABLED"], "false")
                self.assertEqual(config["vars"]["SANDBOX_TRANSPORT"], "rpc")
                self.assertEqual(config["containers"][0]["max_instances"], 1)
                rendered = marker.campaign.load(root / "server/.public-guard-a-match.json")
                self.assertEqual(rendered["env"]["staging"]["observability"], {"enabled": False})
                self.assertEqual(set(p.name for p in directory.iterdir()), {"nonce.json", "config.json", "profile.json", "receipt.json"})
                raw_nonce = marker.campaign.load(directory / "nonce.json")["runner_nonce"]
                self.assertNotIn(raw_nonce, marker.report_path().read_text())
                self.assertEqual((directory / "nonce.json").stat().st_mode & 0o777, 0o600)
                for key, value in (("GITHUB_REF", "refs/heads/main"), ("GITHUB_WORKFLOW_SHA", "b" * 40),
                                   ("GITHUB_RUN_ATTEMPT", "2"), ("GITHUB_WORKFLOW_REF", "other"),
                                   ("GITHUB_REF_PROTECTED", "false"), ("GITHUB_REPOSITORY", "other")):
                    with mock.patch.dict(os.environ, {key: value}), self.assertRaises(ValueError):
                        marker.admission()

    def test_shared_canonical_nonce_vector_and_actual_truncated_name_commitment(self):
        self.assertEqual(marker.digest("lean-eval-marker-nonce-v1", "1" * 64),
                         "95952b662fc203ba46e3d5b6d12860af1be51d426d5da05d2134524de78d2042")
        self.assertEqual(marker.digest("lean-eval-marker-sandbox-v1", "r-" + ("1" * 64)[:61]),
                         marker.digest("lean-eval-marker-sandbox-v1", "r-" + ("1" * 61 + "222")[:61]))
        scope = {"schema_version": 1, "case": "a-match", "service": marker.SERVICE, "workflow": marker.WORKFLOW,
                 "commit": "a" * 40, "run_id": "44690000000", "run_attempt": "1", "start_before": 1787396100000,
                 "retain_until": 1787397000000, "nonce_sha256": marker.digest("lean-eval-marker-nonce-v1", "1" * 64),
                 "sandbox_name_sha256": marker.digest("lean-eval-marker-sandbox-v1", "r-" + "1" * 61),
                 "execution_profile_digest": "b" * 64, "measurement_config_digest": "c" * 64, "image_digest": "sha256:" + "d" * 64}
        observation = {"request_id": "0198c4ee-7d2d-7b35-8d20-cd5db8aa9a6f", "marker_sha256": "e" * 64,
                       "archive_ciphertext_sha256": hashlib.sha256(b"age-encryption.org/v1\nfixture").hexdigest()}
        self.assertEqual(marker.binding(scope, VERSION, observation), {"schema_version": 1,
            "scope_sha256": "1180d606eb8888de0f2a10fdec4b1eea827c19428fc3cbd05f9c153ba2c56942", "worker_version": VERSION,
            "marker_instance_id": "122ec2b7558bd169dab2bffe6771c090c5d612240aff4146b34bd15df686bb55",
            "request_commitment": "e569308e04b5ac5a33fafa1d1ce98c62f2016a5bebef22ac3095bd03efcdf64c"})

    def test_proof_readback_precedes_one_post_300_seconds_and_success_never_continues_to_source(self):
        with tempfile.TemporaryDirectory() as temp:
            root, env = self.fixture(temp)
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(marker, "ROOT", root):
                directory = self.prepared(root)
                observation = self.observation(directory)
                scope = marker.campaign.load(marker.report_path())["scope"]
                expected = marker.binding(scope, VERSION, observation)
                prepared = self.journal(scope, expected)
                terminal = self.journal(scope, expected, "terminal")
                profile = marker.campaign.load(directory / "profile.json")
                paths = []
                def post(path, body, token, timeout=5, checkpoint=None):
                    paths.append((path, timeout))
                    if path == "":
                        self.assertTrue(marker.campaign.load(marker.report_path())["phase_capture_proven"])
                        checkpoint({"stage": "endpoint_request", "state": "pending", "timeout_seconds": timeout})
                        checkpoint({"stage": "endpoint_request", "state": "responded", "timeout_seconds": timeout, "elapsed_ms": 123})
                        return 200, {"schema_version": 1, "marker_instance_id": expected["marker_instance_id"],
                                     **{key: profile[key] for key in ("architecture", "kernel_release", "cpu_model")},
                                     "network_policy": "disabled", "network_probe": "blocked", "destruction": "confirmed"}
                    return 200, self.envelope(terminal if len(paths) == 4 else prepared)
                with mock.patch.object(marker, "marker_body", return_value=observation), mock.patch.object(marker, "token", return_value=SECRET), \
                     mock.patch.object(marker, "post_raw", side_effect=self.raw(post)), mock.patch.object(marker.campaign, "endpoint_health"), \
                     mock.patch.object(marker.campaign, "run_case", side_effect=AssertionError("Source forbidden")):
                    marker.run(directory)
                self.assertEqual(paths, [("/phase-proof", 5), ("/phase-status", 5), ("", 300), ("/phase-status", 5)])
                report = marker.campaign.load(marker.report_path())
                self.assertEqual(report["marker_verdict"], "succeeded")
                self.assertTrue(report["profile_matched"])
                self.assertEqual(report["observed_runtime"], {key: profile[key] for key in ("architecture", "kernel_release", "cpu_model")})
                self.assertTrue(report["phase_capture_proven"])
                self.assertNotIn(SECRET, marker.report_path().read_text())
                self.assertNotIn(marker.campaign.load(directory / "nonce.json")["runner_nonce"], marker.report_path().read_text())

    def drift_fixture(self, root):
        directory = self.prepared(root)
        observation = self.observation(directory)
        scope = marker.campaign.load(marker.report_path())["scope"]
        expected = marker.binding(scope, VERSION, observation)
        profile = marker.campaign.load(directory / "profile.json")
        drifted = {"architecture": profile["architecture"], "kernel_release": "6.18.99-cloudflare-firecracker-2026.12.1",
                   "cpu_model": profile["cpu_model"]}
        active = self.journal(scope, expected, "active", [{"operation": "sandbox_handle", "state": "started"}])
        return directory, observation, expected, drifted, self.journal(scope, expected), active, self.journal(scope, expected, "terminal")

    def marker_response(self, expected, host):
        return {"schema_version": 1, "marker_instance_id": expected["marker_instance_id"], **host,
                "network_policy": "disabled", "network_probe": "blocked", "destruction": "confirmed"}

    def test_drifted_host_is_retained_and_each_status_read_uses_a_fresh_credential(self):
        with tempfile.TemporaryDirectory() as temp:
            root, env = self.fixture(temp)
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(marker, "ROOT", root):
                directory, observation, expected, drifted, prepared, active, terminal = self.drift_fixture(root)
                minted = []
                def token(timeout=30):
                    minted.append(timeout)
                    return f"credential-{len(minted)}"
                used = []
                def post(path, body, credential, timeout=5, checkpoint=None):
                    used.append((path, credential))
                    if path == "":
                        return 200, self.marker_response(expected, drifted)
                    statuses = [p for p, _ in used if p == "/phase-status"]
                    return 200, self.envelope(prepared if len(statuses) <= 1 else active if len(statuses) == 2 else terminal)
                with mock.patch.object(marker, "marker_body", return_value=observation), mock.patch.object(marker, "token", side_effect=token), \
                     mock.patch.object(marker, "post_raw", side_effect=self.raw(post)), mock.patch.object(marker.campaign, "endpoint_health"), \
                     mock.patch.object(marker.time, "sleep"), self.assertRaises(ValueError):
                    marker.run(directory)
                self.assertEqual(used, [("/phase-proof", "credential-1"), ("/phase-status", "credential-1"), ("", "credential-1"),
                                        ("/phase-status", "credential-2"), ("/phase-status", "credential-3")])
                self.assertEqual([p for p, _ in used].count(""), 1)
                self.assertTrue(all(0 < timeout <= 30 for timeout in minted))
                report = marker.campaign.load(marker.report_path())
                self.assertEqual(report["observed_runtime"], drifted)
                self.assertFalse(report["profile_matched"])
                self.assertEqual(report["marker_verdict"], "incomplete")
                self.assertEqual(report["journal"]["state"], "terminal")
                self.assertFalse(marker.campaign.load(directory / "receipt.json")["safe_to_delete"])
                self.assertNotIn("credential-", marker.report_path().read_text())

    def test_failed_or_late_mint_stops_polling_without_a_second_marker(self):
        failures = (marker.campaign.TransportError("mint"), marker.http.client.IncompleteRead(b""), ValueError("mint"))
        for failure in failures:
            with self.subTest(failure=type(failure).__name__), tempfile.TemporaryDirectory() as temp:
                root, env = self.fixture(temp)
                with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(marker, "ROOT", root):
                    directory, observation, expected, drifted, prepared, active, terminal = self.drift_fixture(root)
                    profile = marker.campaign.load(directory / "profile.json")
                    minted = []
                    def token(timeout=30):
                        minted.append(timeout)
                        if len(minted) > 1:
                            raise failure
                        return SECRET
                    paths = []
                    def post(path, body, credential, timeout=5, checkpoint=None):
                        paths.append(path)
                        if path == "":
                            return 200, self.marker_response(expected, {k: profile[k] for k in ("architecture", "kernel_release", "cpu_model")})
                        return 200, self.envelope(prepared)
                    with mock.patch.object(marker, "marker_body", return_value=observation), mock.patch.object(marker, "token", side_effect=token), \
                         mock.patch.object(marker, "post_raw", side_effect=self.raw(post)), mock.patch.object(marker.campaign, "endpoint_health"), \
                         self.assertRaises(ValueError):
                        marker.run(directory)
                    self.assertEqual(paths, ["/phase-proof", "/phase-status", ""])
                    report = marker.campaign.load(marker.report_path())
                    self.assertTrue(report["profile_matched"])
                    self.assertEqual(report["marker_verdict"], "incomplete")
                    self.assertFalse(marker.campaign.load(directory / "receipt.json")["safe_to_delete"])
                    self.assertNotIn(SECRET, marker.report_path().read_text())

    def test_status_mint_is_bounded_by_the_observation_deadline(self):
        with tempfile.TemporaryDirectory() as temp:
            root, env = self.fixture(temp)
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(marker, "ROOT", root):
                directory, observation, expected, drifted, prepared, active, terminal = self.drift_fixture(root)
                clock = [1000.0]
                marker_returned = []
                minted = []
                def token(timeout=30):
                    minted.append(timeout)
                    clock[0] += timeout
                    return SECRET
                def post(path, body, credential, timeout=5, checkpoint=None):
                    if path == "":
                        marker_returned.append(clock[0])
                        return 200, self.marker_response(expected, drifted)
                    clock[0] += timeout  # a slow status read uses its whole socket limit
                    return 200, self.envelope(prepared)
                def sleep(seconds):
                    clock[0] += seconds
                with mock.patch.object(marker, "marker_body", return_value=observation), mock.patch.object(marker, "token", side_effect=token), \
                     mock.patch.object(marker, "post_raw", side_effect=self.raw(post)), mock.patch.object(marker.campaign, "endpoint_health"), \
                     mock.patch.object(marker.time, "monotonic", side_effect=lambda: clock[0]), \
                     mock.patch.object(marker.time, "sleep", side_effect=sleep), self.assertRaises(ValueError):
                    marker.run(directory)
                self.assertTrue(all(0 < timeout <= 30 for timeout in minted))
                self.assertEqual(len(marker_returned), 1)
                self.assertLess(len(minted), 5)
                self.assertLessEqual(clock[0] - marker_returned[0], 90.0)

    def test_unbound_marker_response_never_records_host_values(self):
        for label, overrides in (("instance", {"marker_instance_id": "0" * 64}), ("schema_true", {"schema_version": True}),
                                 ("schema_float", {"schema_version": 1.0})):
            with self.subTest(label), tempfile.TemporaryDirectory() as temp:
                root, env = self.fixture(temp)
                with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(marker, "ROOT", root):
                    directory = self.prepared(root)
                    observation = self.observation(directory)
                    profile = marker.campaign.load(directory / "profile.json")
                    scope = marker.campaign.load(marker.report_path())["scope"]
                    expected = marker.binding(scope, VERSION, observation)
                    def post(path, body, credential, timeout=5, checkpoint=None):
                        if path == "":
                            response = self.marker_response(expected, {key: profile[key] for key in ("architecture", "kernel_release", "cpu_model")})
                            response.update(overrides)
                            return 200, response
                        return 200, self.envelope(self.journal(scope, expected))
                    with mock.patch.object(marker, "marker_body", return_value=observation), mock.patch.object(marker, "token", return_value=SECRET), \
                         mock.patch.object(marker, "post_raw", side_effect=self.raw(post)), mock.patch.object(marker.campaign, "endpoint_health"), \
                         mock.patch.object(marker.time, "sleep"), self.assertRaises(ValueError):
                        marker.run(directory)
                    report = marker.campaign.load(marker.report_path())
                    self.assertNotIn("observed_runtime", report)
                    self.assertFalse(report["profile_matched"])

    def run_pre_marker(self, respond, token=None):
        with tempfile.TemporaryDirectory() as temp:
            root, env = self.fixture(temp)
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(marker, "ROOT", root):
                directory = self.prepared(root)
                observation = self.observation(directory)
                scope = marker.campaign.load(marker.report_path())["scope"]
                expected = marker.binding(scope, VERSION, observation)
                paths = []
                def post(path, body, credential, timeout=5, checkpoint=None):
                    paths.append(path)
                    return respond(path, len(paths), self.envelope(self.journal(scope, expected)))
                with mock.patch.object(marker, "marker_body", return_value=observation), \
                     mock.patch.object(marker, "token", side_effect=token or (lambda timeout=30: SECRET)), \
                     mock.patch.object(marker, "post_raw", side_effect=self.raw(post)), mock.patch.object(marker.campaign, "endpoint_health"), \
                     self.assertRaises(ValueError):
                    marker.run(directory)
                text = marker.report_path().read_text()
                self.assertNotIn(SECRET, text)
                self.assertNotIn("", paths)
                report = marker.campaign.load(marker.report_path())
                self.assertEqual(report["marker_verdict"], "not_attempted")
                self.assertFalse(report["marker_post_attempted"])
                return report["pre_marker_failure"], text, paths

    def test_pre_marker_worker_exception_page_is_classified_without_its_text(self):
        page = b"<html>Error 1101 Worker threw exception " + SECRET.encode() + b"</html>"
        failure, text, paths = self.run_pre_marker(lambda path, n, journal: (500, page) if path == "/phase-proof" else (200, journal))
        self.assertEqual(failure, {"stage": "proof", "category": "http_status", "http_status": 500,
                                   "worker_body": "non_json", "body_bytes": len(page)})
        self.assertNotIn("1101", text)
        self.assertEqual(paths, ["/phase-proof"])

    def test_pre_marker_worker_error_keeps_only_closed_codes(self):
        body = {"error": "marker_failed", "reason": "evidence_incomplete"}
        failure, _, _ = self.run_pre_marker(lambda path, n, journal: (500, body) if path == "/phase-proof" else (200, journal))
        self.assertEqual(failure, {"stage": "proof", "category": "http_status", "http_status": 500, "worker_body": "worker_error",
                                   "worker_error": "marker_failed", "worker_reason": "evidence_incomplete",
                                   "body_bytes": len(json.dumps(body).encode())})
        failure, _, _ = self.run_pre_marker(lambda path, n, journal:
            (404, {"error": SECRET, "detail": SECRET}) if path == "/phase-status" else (200, journal))
        self.assertEqual((failure["stage"], failure["worker_body"]), ("status", "json_other"))
        nonce = "a" + "0123456789abcdef" * 3 + "0123456789abcde"
        for reason in (nonce, "Bad Reason With Spaces"):
            failure, text, _ = self.run_pre_marker(lambda path, n, journal:
                (500, {"error": "marker_failed", "reason": reason}) if path == "/phase-proof" else (200, journal))
            self.assertNotIn("worker_reason", failure)
            self.assertNotIn(reason, text)
        failure, _, _ = self.run_pre_marker(lambda path, n, journal:
            (401, {"error": "unauthorized", "reason": "evidence_incomplete"}) if path == "/phase-proof" else (200, journal))
        self.assertNotIn("worker_reason", failure)
        for odd in ({"error": ["marker_failed"]}, {"error": {"x": 1}}, b"[" * 8000 + b"]" * 8000):
            failure, _, _ = self.run_pre_marker(lambda path, n, journal: (500, odd) if path == "/phase-proof" else (200, journal))
            self.assertEqual((failure["stage"], failure["category"]), ("proof", "http_status"))
            self.assertIn(failure["worker_body"], {"json_other", "non_json"})

    def test_pre_marker_oversized_page_is_classified_through_the_real_client(self):
        page = b"<html>" + b"x" * 20000 + SECRET.encode() + b"</html>"
        with tempfile.TemporaryDirectory() as temp:
            root, env = self.fixture(temp)
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(marker, "ROOT", root):
                directory = self.prepared(root)
                observation = self.observation(directory)
                response = mock.Mock(status=500, body=page)
                with mock.patch.object(marker, "marker_body", return_value=observation), mock.patch.object(marker, "token", return_value=SECRET), \
                     mock.patch.object(marker.campaign, "diagnostic_request", return_value=response), \
                     mock.patch.object(marker.campaign, "endpoint_health"), self.assertRaises(ValueError):
                    marker.run(directory)
                report = marker.campaign.load(marker.report_path())
                self.assertEqual(report["pre_marker_failure"], {"stage": "proof", "category": "oversized", "http_status": 500, "body_bytes": len(page)})
                self.assertNotIn(SECRET, marker.report_path().read_text())
                with mock.patch.object(marker.campaign, "diagnostic_request", side_effect=marker.ReservationError(SECRET)):
                    with self.assertRaises(ValueError):
                        marker.phase_request("status", "/phase-status", {}, SECRET)
                self.assertEqual(marker.campaign.load(marker.report_path())["pre_marker_failure"], {"stage": "status", "category": "oversized"})

    def test_pre_marker_health_and_start_window_are_classified(self):
        with tempfile.TemporaryDirectory() as temp:
            root, env = self.fixture(temp)
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(marker, "ROOT", root):
                directory = self.prepared(root)
                for raised, category in ((marker.campaign.TransientRpcError("x"), "unavailable"),
                                         (marker.campaign.TransportError("x"), "transport"),
                                         (marker.ReservationError("x"), "oversized"),
                                         (AttributeError("x"), "refused")):
                    with mock.patch.object(marker.campaign, "endpoint_health", side_effect=raised), self.assertRaises(ValueError):
                        marker.run(directory)
                    self.assertEqual(marker.campaign.load(marker.report_path())["pre_marker_failure"], {"stage": "health", "category": category})
                scope = marker.campaign.load(marker.report_path())["scope"]
                with mock.patch.object(marker.campaign, "endpoint_health"), \
                     mock.patch.object(marker.time, "time", return_value=scope["start_before"] / 1000 + 1), \
                     mock.patch.object(marker, "marker_body", side_effect=AssertionError("no marker after expiry")), self.assertRaises(ValueError):
                    marker.run(directory)
                self.assertEqual(marker.campaign.load(marker.report_path())["pre_marker_failure"], {"stage": "start_window", "category": "expired"})

    def test_pre_marker_journal_failures_name_only_fixed_fields(self):
        def mismatch(path, n, journal):
            if path == "/phase-status":
                journal = copy.deepcopy(journal)
                journal["journal"]["state"] = "fenced"
            return 200, journal
        failure, _, paths = self.run_pre_marker(mismatch)
        self.assertEqual(paths, ["/phase-proof", "/phase-status"])
        self.assertEqual(failure, {"stage": "status", "category": "journal_mismatch", "differing_fields": ["state"]})
        def not_prepared(path, n, journal):
            journal = copy.deepcopy(journal)
            journal["journal"]["state"] = "fenced"
            return 200, journal
        failure, _, paths = self.run_pre_marker(not_prepared)
        self.assertEqual(paths, ["/phase-proof"])
        self.assertEqual(failure, {"stage": "proof", "category": "journal_not_prepared", "journal_state": "fenced"})
        def extra(path, n, journal):
            journal = copy.deepcopy(journal)
            journal["journal"][SECRET] = SECRET
            return 200, journal
        failure, _, _ = self.run_pre_marker(extra)
        self.assertEqual(failure["stage"], "proof")
        self.assertEqual(failure["category"], "journal_invalid")
        self.assertEqual(failure["unexpected_journal_fields"], 1)
        failure, _, _ = self.run_pre_marker(lambda path, n, journal: (200, b"not json"))
        self.assertEqual(failure, {"stage": "proof", "category": "malformed_json", "http_status": 200, "body_bytes": 8})

    def test_deeply_nested_oidc_response_is_a_classified_mint_refusal(self):
        nested = mock.Mock(status=200, body=b"[" * 8000 + b"]" * 8000)
        with mock.patch.dict(os.environ, {"ACTIONS_ID_TOKEN_REQUEST_URL": "https://example.invalid/?x=1",
                                          "ACTIONS_ID_TOKEN_REQUEST_TOKEN": SECRET}), \
             mock.patch.object(marker.campaign, "diagnostic_request", return_value=nested), self.assertRaises(ValueError):
            marker.token()

    def test_pre_marker_transport_and_mint_failures_are_classified(self):
        def transport(path, n, journal):
            raise marker.campaign.TransportError(SECRET)
        failure, _, _ = self.run_pre_marker(transport)
        self.assertEqual(failure, {"stage": "proof", "category": "transport"})
        def mint(timeout=30):
            raise marker.campaign.TransportError(SECRET)
        failure, _, paths = self.run_pre_marker(lambda path, n, journal: (200, journal), token=mint)
        self.assertEqual(failure, {"stage": "oidc_mint", "category": "transport"})
        self.assertEqual(paths, [])

    def test_failed_proof_never_sends_marker_and_pending_timeout_is_not_capacity_or_retry(self):
        for fail_proof in (False, True):
            with self.subTest(fail_proof=fail_proof), tempfile.TemporaryDirectory() as temp:
                root, env = self.fixture(temp)
                with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(marker, "ROOT", root):
                    directory = self.prepared(root)
                    observation = self.observation(directory)
                    scope = marker.campaign.load(marker.report_path())["scope"]
                    expected = marker.binding(scope, VERSION, observation)
                    paths = []
                    def post(path, body, token, timeout=5, checkpoint=None):
                        paths.append(path)
                        if path == "":
                            checkpoint({"stage": "endpoint_request", "state": "pending", "timeout_seconds": timeout})
                            raise marker.campaign.TransportError(SECRET)
                        if fail_proof:
                            return 403, {"error": SECRET}
                        state = "active" if "" in paths else "prepared"
                        return 200, self.envelope(self.journal(scope, expected, state,
                            [{"operation": "sandbox_handle", "state": "started"},
                             {"operation": "sandbox_handle", "state": "succeeded", "elapsed_ms": 0},
                             {"operation": "write_ciphertext", "state": "started"}] if state == "active" else []))
                    with mock.patch.object(marker, "marker_body", return_value=observation), mock.patch.object(marker, "token", return_value=SECRET), \
                         mock.patch.object(marker, "post_raw", side_effect=self.raw(post)), mock.patch.object(marker.campaign, "endpoint_health"), \
                         mock.patch.object(marker.time, "sleep"), self.assertRaises(ValueError):
                        marker.run(directory)
                    self.assertEqual(paths.count(""), 0 if fail_proof else 1)
                    self.assertLessEqual(paths.count("/phase-status"), 4)  # one proof read + at most three observations
                    if not fail_proof:
                        self.assertEqual(paths.count("/phase-status"), 4)
                    report = marker.campaign.load(marker.report_path())
                    self.assertEqual(report["provider_boundary"], "unknown")
                    self.assertEqual(report["marker_verdict"], "not_attempted" if fail_proof else "incomplete")
                    self.assertNotIn(SECRET, marker.report_path().read_text())

    def test_safe_journal_refuses_extra_fields_target_mismatch_and_secret_payloads(self):
        with tempfile.TemporaryDirectory() as temp:
            root, env = self.fixture(temp)
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(marker, "ROOT", root):
                directory = self.prepared(root)
                scope = marker.campaign.load(marker.report_path())["scope"]
                expected = marker.binding(scope, VERSION, self.observation(directory))
                original = self.envelope(self.journal(scope, expected))
                bad = []
                extra = copy.deepcopy(original)
                extra["journal"]["raw_message"] = SECRET
                bad.append(extra)
                target = copy.deepcopy(original)
                target["journal"]["binding"]["worker_version"] = SECRET
                bad.append(target)
                event = copy.deepcopy(original)
                event["journal"]["events"] = [{"operation": "exec_acceptance", "state": "failed", "elapsed_ms": 1, "code": SECRET}]
                bad.append(event)
                incomplete = copy.deepcopy(original)
                incomplete["journal"].update(state="terminal", claimed=True, operation_outcome="succeeded", destruction_outcome="succeeded")
                bad.append(incomplete)
                for value in bad:
                    with self.assertRaises(ValueError):
                        marker.safe_journal(value, expected)

    def test_shared_typescript_late_completion_survives_projection_and_fence_without_relaxing_grammar(self):
        # The Worker test runs this exact fixture through the actual TS
        # appendMarkerJournal transitions and fences the resulting journal.
        events = json.loads((ROOT / "tests/fixtures/marker-phase-late-completion.json").read_bytes())
        with tempfile.TemporaryDirectory() as temp:
            root, env = self.fixture(temp)
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(marker, "ROOT", root):
                directory = self.prepared(root)
                scope = marker.campaign.load(marker.report_path())["scope"]
                expected = marker.binding(scope, VERSION, self.observation(directory))
                journal = self.journal(scope, expected, "fenced", events)
                journal.update(operation_outcome="pending", destruction_outcome="succeeded")
                for state in ("active", "fenced"):
                    value = {**journal, "state": state}
                    self.assertEqual(marker.safe_journal(self.envelope(value), expected)["events"], events)
                marker.write(directory / "binding.json", expected)
                with mock.patch.object(marker, "token", return_value=SECRET), \
                     mock.patch.object(marker, "post", return_value=(200, self.envelope(journal))) as post:
                    marker.fence(directory)
                post.assert_called_once()
                self.assertEqual(post.call_args.args[0], "/phase-fence")
                report = marker.campaign.load(marker.report_path())
                self.assertTrue(report["journal_fenced"])
                self.assertEqual(report["journal"]["events"], events)
                self.assertEqual(report["journal"]["operation_outcome"], "pending")
                self.assertNotIn(SECRET, marker.report_path().read_text())

                malformed = [
                    events + [events[-1]],                         # duplicate application completion
                    events + [events[-2]],                         # duplicate cleanup completion
                    events + [{"operation": "write_identity", "state": "succeeded", "elapsed_ms": 1}],
                    events + [{"operation": "write_identity", "state": "started"}],  # new work after cleanup
                    events[:3] + [events[2]] + events[3:],          # repeated application start
                    events[:4] + [events[3]] + events[4:],          # repeated cleanup start
                    events[:3] + [{"operation": "write_identity", "state": "started"}] + events[3:],
                ]
                for index, bad in enumerate(malformed):
                    with self.subTest(malformed=index), self.assertRaises(ValueError):
                        marker.safe_journal(self.envelope({**journal, "events": bad}), expected)
                for key, value in (("operation_outcome", "succeeded"), ("destruction_outcome", "pending")):
                    with self.subTest(outcome=key), self.assertRaises(ValueError):
                        marker.safe_journal(self.envelope({**journal, key: value}), expected)

    def test_identity_creation_failure_and_retirement_failure_still_allow_safe_scratch_removal(self):
        with tempfile.TemporaryDirectory() as temp:
            root, env = self.fixture(temp)
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(marker, "ROOT", root):
                directory = self.prepared(root)
                def command(*args, **kwargs):
                    (directory / "marker-identity.age").write_text(SECRET)
                    raise ValueError(SECRET)
                with mock.patch.object(marker.campaign, "command", side_effect=command), self.assertRaises(ValueError):
                    marker.marker_body(directory)
                self.assertFalse((directory / "marker-identity.age").exists())
                def cleanup(case, path):
                    receipt = marker.campaign.load(path / "receipt.json")
                    receipt.update(retirement_phase="disabled", disabled_worker_version=VERSION)
                    marker.write(path / "receipt.json", receipt)
                    raise ValueError(SECRET)
                with mock.patch.object(marker.campaign, "cleanup", side_effect=cleanup), self.assertRaises(ValueError):
                    marker.owned_operation("cleanup", directory)
                report = marker.campaign.load(marker.report_path())
                self.assertEqual(report["control_plane_cleanup"], "unconfirmed")
                self.assertEqual(report["owned_target"]["disabled_worker_version"], VERSION)
                (root / "finite-marker-tools").mkdir()
                (root / "finite-marker-tools/age").write_text("tool fixture")
                (root / "finite-marker-age.tar.gz").write_bytes(b"tool fixture")
                marker.scrub(directory)
                self.assertFalse(directory.exists())
                self.assertFalse((root / "finite-marker-tools").exists())
                self.assertFalse((root / "finite-marker-age.tar.gz").exists())
                self.assertEqual(marker.campaign.load(marker.report_path())["scratch_cleanup"], "confirmed")
                self.assertNotIn(SECRET, marker.report_path().read_text())

    def test_main_errors_are_closed_and_execution_rejects_deployment_or_key_authority(self):
        for key in ("CLOUDFLARE_API_TOKEN", "STATE_WRITE_KEY", "LEGACY_ARCHIVE_IDENTITY", "AWS_ACCESS_KEY_ID"):
            with mock.patch.dict(os.environ, {key: SECRET}), self.assertRaises(ValueError):
                marker.execution_environment()
        output = io.StringIO()
        with mock.patch.object(marker, "admission", side_effect=ValueError(SECRET)), \
             mock.patch("sys.argv", ["marker.py", "run"]), redirect_stdout(output):
            self.assertEqual(marker.main(), 1)
        self.assertNotIn(SECRET, output.getvalue())

    def test_version_binding_is_explicit_and_does_not_allow_extra_binding_for_old_configs(self):
        binding = {"type": "version_metadata", "name": "CF_VERSION_METADATA"}
        parsed, _ = marker.campaign._binding_inventory([binding], "fixture")
        old = {"vars": {}, "durable_objects": {"bindings": []}}
        self.assertNotEqual(parsed, marker.campaign._expected_inventory(old))
        self.assertEqual(parsed, marker.campaign._expected_inventory({**old, "version_metadata": {"binding": "CF_VERSION_METADATA"}}))
        for value in ({**binding, "name": "other"}, {**binding, "secret": SECRET}):
            with self.assertRaises(ValueError):
                marker.campaign._binding_inventory([value], "fixture")

    def test_workflow_is_fixed_no_source_and_fences_retires_scrubs_after_failure(self):
        workflow = (ROOT / marker.WORKFLOW).read_text()
        self.assertNotIn("inputs:", workflow)
        self.assertNotIn("matrix:", workflow)
        self.assertNotIn("STATE_", workflow)
        self.assertNotIn("contents: write", workflow)
        self.assertNotIn("check.py run", workflow)
        self.assertNotIn("check.py prepare", workflow)
        self.assertEqual(workflow.count("secrets.CLOUDFLARE_API_TOKEN"), 2)
        for name in ("Fence the journal", "Retire only exact", "Remove private scratch", "Retain only"):
            section = workflow.split("      - name: " + name, 1)[1].split("      - name:", 1)[0]
            self.assertIn("if: always()", section)
        self.assertLess(workflow.index("marker.py fence"), workflow.index("marker.py cleanup"))
        self.assertLess(workflow.index("marker.py cleanup"), workflow.index("marker.py scrub"))
        self.assertIn("group: finite-public-runtime-guard-staging", workflow)
        self.assertIn("refs/tags/lean-eval-dispatch/{0}", workflow)
        self.assertIn("github.run_attempt == 1", workflow)


if __name__ == "__main__":
    unittest.main()
