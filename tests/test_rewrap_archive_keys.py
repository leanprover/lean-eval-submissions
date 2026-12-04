from __future__ import annotations

import base64
import unittest

from scripts.rewrap_archive_keys import rewrap_entry


class Kms:
    def __init__(self, key, plaintext=b"key-material"):
        self.key = key
        self.plaintext = plaintext
        self.calls = []

    def decrypt(self, **kwargs):
        self.calls.append(("decrypt", kwargs))
        return {"KeyId": self.key, "Plaintext": self.plaintext}

    def encrypt(self, **kwargs):
        self.calls.append(("encrypt", kwargs))
        return {"KeyId": self.key, "CiphertextBlob": b"new-ciphertext"}


class RewrapArchiveKeysTests(unittest.TestCase):
    def entry(self):
        return {
            "source_wrapped_base64": base64.b64encode(b"old-ciphertext").decode(),
            "source_wrapped_sha256": "a" * 64,
            "context_sha256": "b" * 64,
            "context": {"contract": "original-context"},
        }

    def test_verifies_original_and_replacement_bytes_without_returning_plaintext(self):
        source, destination = Kms("old"), Kms("new")
        entry = self.entry()
        result = rewrap_entry(entry, source_kms=source, destination_kms=destination,
                              source_key="old", destination_key="new")
        self.assertEqual(set(result), {
            "source_wrapped_sha256", "context_sha256", "destination_key_arn",
            "replacement_wrapped_base64",
        })
        self.assertEqual(base64.b64decode(result["replacement_wrapped_base64"]), b"new-ciphertext")
        self.assertEqual(source.calls[0][1]["CiphertextBlob"], b"old-ciphertext")
        self.assertEqual([op for op, _ in destination.calls], ["encrypt", "decrypt"])
        for _, kwargs in source.calls + destination.calls:
            self.assertEqual(kwargs["EncryptionContext"], entry["context"])
        self.assertNotIn(b"key-material", str(result).encode())

    def test_wrong_source_key_stops_before_destination_encryption(self):
        destination = Kms("new")
        with self.assertRaises(ValueError):
            rewrap_entry(self.entry(), source_kms=Kms("wrong"), destination_kms=destination,
                         source_key="old", destination_key="new")
        self.assertEqual(destination.calls, [])

    def test_wrong_replacement_bytes_or_key_are_rejected(self):
        for destination in (Kms("new", b"changed-key-material"), Kms("wrong")):
            with self.subTest(key=destination.key):
                with self.assertRaises(ValueError):
                    rewrap_entry(self.entry(), source_kms=Kms("old"), destination_kms=destination,
                                 source_key="old", destination_key="new")

    def test_resume_verifies_existing_replacement_without_encrypting_again(self):
        entry = self.entry()
        record = {
            "source_wrapped_sha256": entry["source_wrapped_sha256"],
            "context_sha256": entry["context_sha256"],
            "destination_key_arn": "new",
            "replacement_wrapped_base64": base64.b64encode(b"existing-ciphertext").decode(),
        }
        destination = Kms("new")
        result = rewrap_entry(entry, source_kms=Kms("old-staging"), destination_kms=destination,
                              source_key="old", additional_source_keys=["old-staging"],
                              destination_key="new", previous_record=record)
        self.assertEqual(result, record)
        self.assertEqual([op for op, _ in destination.calls], ["decrypt"])
        self.assertEqual(destination.calls[0][1]["CiphertextBlob"], b"existing-ciphertext")
