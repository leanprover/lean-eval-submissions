from __future__ import annotations

import hashlib
import json
import unittest
import urllib.request

from scripts import maintainer_session, model_identity_decision


class MaintainerSessionScriptTests(unittest.TestCase):
    def test_verifier_digest_is_plain_sha256_hex(self) -> None:
        verifier = "v" * 43
        self.assertEqual(
            maintainer_session.verifier_digest(verifier),
            hashlib.sha256(verifier.encode("ascii")).hexdigest(),
        )

    def test_gist_payload_is_one_secret_file(self) -> None:
        self.assertEqual(
            json.loads(maintainer_session.secret_gist_payload("v1.abc.def")),
            {
                "description": "lean-eval maintainer session proof",
                "public": False,
                "files": {"lean-eval-maintainer-session.txt": {"content": "v1.abc.def"}},
            },
        )

    def test_origins_must_be_https_or_loopback(self) -> None:
        for module, error in (
            (maintainer_session, maintainer_session.SessionError),
            (model_identity_decision, ValueError),
        ):
            with self.subTest(module=module.__name__):
                self.assertEqual(
                    module.checked_origin("https://worker.example/"), "https://worker.example"
                )
                self.assertEqual(
                    module.checked_origin("http://127.0.0.1:8787"), "http://127.0.0.1:8787"
                )
                for origin in (
                    "http://worker.example",
                    "https://worker.example/api",
                    "https://user@worker.example",
                    "ftp://worker.example",
                ):
                    with self.assertRaises(error):
                        module.checked_origin(origin)

    def test_api_calls_do_not_follow_redirects(self) -> None:
        for module in (maintainer_session, model_identity_decision):
            with self.subTest(module=module.__name__):
                handlers = [
                    handler for handler in module.OPENER.handlers
                    if isinstance(handler, urllib.request.HTTPRedirectHandler)
                ]
                self.assertEqual(len(handlers), 1)
                self.assertIsNone(handlers[0].redirect_request())


class ModelIdentityDecisionScriptTests(unittest.TestCase):
    def test_idempotency_keys_are_canonical_uuid_v7(self) -> None:
        key = model_identity_decision.uuid_v7(1_777_777_777_000)
        self.assertRegex(key, model_identity_decision.UUID_V7)
        self.assertTrue(key.startswith("019debd0-1968-7"))
        self.assertNotEqual(model_identity_decision.uuid_v7(), model_identity_decision.uuid_v7())

    def test_decision_bodies_match_the_route_contract(self) -> None:
        self.assertEqual(
            model_identity_decision.decision_body("approve", None), {"decision": "approve"}
        )
        self.assertEqual(
            model_identity_decision.decision_body("reject", "duplicate_identity"),
            {"decision": "reject", "reason_code": "duplicate_identity"},
        )
        with self.assertRaises(ValueError):
            model_identity_decision.decision_body("approve", "duplicate_identity")
        with self.assertRaises(ValueError):
            model_identity_decision.decision_body("reject", None)


if __name__ == "__main__":
    unittest.main()
