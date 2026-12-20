from __future__ import annotations

import hashlib
import unittest

from scripts import maintainer_session, model_identity_decision


class MaintainerSessionScriptTests(unittest.TestCase):
    def test_verifier_digest_is_plain_sha256_hex(self) -> None:
        verifier = "v" * 43
        self.assertEqual(
            maintainer_session.verifier_digest(verifier),
            hashlib.sha256(verifier.encode("ascii")).hexdigest(),
        )

    def test_reads_the_gist_id_from_gh_output(self) -> None:
        for output in (
            "https://gist.github.com/kim-em/0123456789abcdef\n",
            "- Creating gist lean-eval-maintainer-session.txt\n"
            "https://gist.github.com/0123456789abcdef\n",
        ):
            with self.subTest(output=output):
                self.assertEqual(
                    maintainer_session.gist_id_from_url(output), "0123456789abcdef"
                )
        for output in ("", "https://example.com/0123456789abcdef", "https://gist.github.com/x/../ab"):
            with self.subTest(output=output):
                with self.assertRaises(maintainer_session.SessionError):
                    maintainer_session.gist_id_from_url(output)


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
