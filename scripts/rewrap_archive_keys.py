#!/usr/bin/env python3
"""Copy archive keys to a replacement AWS account without changing archives.

The operator supplies both account profiles. Plaintext key material exists only
in process memory for equality verification; archive payloads are never read.
The output contains encrypted wrappers and bindings only and must stay private.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import pathlib
import subprocess
from typing import Any

from scripts.key_capability_contract import kms_encryption_context, validate_envelope


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def inventory(root: pathlib.Path, expected_commit: str) -> list[dict[str, Any]]:
    head = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    if head != expected_commit:
        raise ValueError("audit checkout does not match the pinned commit")
    subprocess.run(["git", "-C", str(root), "diff", "--quiet", "HEAD"], check=True)
    names = subprocess.check_output(
        ["git", "-C", str(root), "ls-tree", "-r", "--name-only", "HEAD"], text=True
    ).splitlines()
    entries = []
    for name in names:
        if not name.endswith(".json") or not name.startswith(("archives/", "audit/")):
            continue
        data = (root / name).read_bytes()
        sidecar = json.loads(data)
        if not isinstance(sidecar, dict) or "key_envelope" not in sidecar:
            continue
        envelope = validate_envelope(sidecar["key_envelope"])
        if envelope["adapter"] != "aws-kms-v1":
            raise ValueError("unsupported adapter in audit inventory")
        field = "wrapped_identity" if envelope["schema_version"] == 1 else "wrapped_key_material"
        ciphertext = base64.b64decode(envelope[field], validate=True)
        context = kms_encryption_context(envelope)
        entries.append({
            "path": name,
            "sidecar_sha256": hashlib.sha256(data).hexdigest(),
            "source_wrapped_sha256": hashlib.sha256(ciphertext).hexdigest(),
            "context_sha256": hashlib.sha256(canonical(context)).hexdigest(),
            "envelope": envelope,
            "context": context,
            "source_wrapped_base64": envelope[field],
        })
    if not entries:
        raise ValueError("audit inventory contains no wrapped archive keys")
    return entries


def rewrap_entry(entry, *, source_kms, destination_kms, source_key, destination_key,
                 additional_source_keys=(), previous_record=None):
    """Rewrap one key and verify identical key bytes before returning a record."""
    original = base64.b64decode(entry["source_wrapped_base64"], validate=True)
    context = entry["context"]
    source = source_kms.decrypt(
        CiphertextBlob=original,
        EncryptionContext=context, EncryptionAlgorithm="SYMMETRIC_DEFAULT",
    )
    material = source["Plaintext"]
    if source.get("KeyId") not in (source_key, *additional_source_keys) or not isinstance(material, bytes) or not material:
        raise ValueError("source KMS returned an unexpected key")
    if previous_record is not None:
        if (set(previous_record) != {"source_wrapped_sha256", "context_sha256",
                                     "destination_key_arn", "replacement_wrapped_base64"}
                or previous_record["source_wrapped_sha256"] != entry["source_wrapped_sha256"]
                or previous_record["context_sha256"] != entry["context_sha256"]
                or previous_record["destination_key_arn"] != destination_key):
            raise ValueError("checkpoint binding differs from the archive inventory")
        ciphertext = base64.b64decode(previous_record["replacement_wrapped_base64"], validate=True)
    else:
        destination = destination_kms.encrypt(
            KeyId=destination_key, Plaintext=material,
            EncryptionContext=context, EncryptionAlgorithm="SYMMETRIC_DEFAULT",
        )
        ciphertext = destination["CiphertextBlob"]
        if destination.get("KeyId") != destination_key or not isinstance(ciphertext, bytes):
            raise ValueError("destination KMS returned an unexpected key")
    verified = destination_kms.decrypt(
        KeyId=destination_key, CiphertextBlob=ciphertext,
        EncryptionContext=context, EncryptionAlgorithm="SYMMETRIC_DEFAULT",
    )
    if verified.get("KeyId") != destination_key or verified.get("Plaintext") != material:
        raise ValueError("replacement key material differs from the original")
    return {
        "source_wrapped_sha256": entry["source_wrapped_sha256"],
        "context_sha256": entry["context_sha256"],
        "destination_key_arn": destination_key,
        "replacement_wrapped_base64": base64.b64encode(ciphertext).decode(),
    }


def write_private(path: pathlib.Path, value: Any) -> None:
    temporary = path.with_suffix(".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as output:
        output.write(canonical(value) + b"\n")
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit-root", required=True, type=pathlib.Path)
    parser.add_argument("--audit-commit", required=True)
    parser.add_argument("--source-profile", required=True)
    parser.add_argument("--destination-profile", required=True)
    parser.add_argument("--source-key", required=True)
    parser.add_argument("--additional-source-key", action="append", default=[])
    parser.add_argument("--destination-key", required=True)
    parser.add_argument("--expected-count", type=int, required=True)
    parser.add_argument("--output", required=True, type=pathlib.Path)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    entries = inventory(args.audit_root, args.audit_commit)
    if len(entries) != args.expected_count:
        raise ValueError("archive inventory count differs from the reviewed count")
    if args.output.exists() and not args.resume:
        raise ValueError("refusing to overwrite an existing recovery manifest")
    for key in (args.source_key, args.destination_key, *args.additional_source_key):
        if not key.startswith("arn:aws:kms:us-east-1:") or ":key/" not in key:
            raise ValueError("expected an exact us-east-1 KMS key ARN")
    if args.source_key.split(":")[4] == args.destination_key.split(":")[4]:
        raise ValueError("source and destination must be different accounts")
    if any(k.split(":")[4] != args.source_key.split(":")[4] for k in args.additional_source_key):
        raise ValueError("all source keys must belong to the pinned source account")
    import boto3
    from botocore.config import Config
    config = Config(retries={"mode": "standard", "max_attempts": 6})
    source = boto3.Session(profile_name=args.source_profile, region_name="us-east-1")
    destination = boto3.Session(profile_name=args.destination_profile, region_name="us-east-1")
    for session, key in ((source, args.source_key), (destination, args.destination_key)):
        if session.client("sts").get_caller_identity()["Account"] != key.split(":")[4]:
            raise ValueError("AWS profile does not match its pinned KMS account")
    source_kms = source.client("kms", config=config)
    destination_kms = destination.client("kms", config=config)
    records = {}
    manifest = {
        "schema_version": 1, "audit_commit": args.audit_commit,
        "source_key_arn": args.source_key,
        "destination_key_arn": args.destination_key,
        "inventory_sha256": hashlib.sha256(canonical(entries)).hexdigest(),
        "expected_count": len(entries), "verified_count": 0,
        "records": records,
        "sidecars": [{k: e[k] for k in ("path", "sidecar_sha256", "source_wrapped_sha256")}
                     for e in entries],
    }
    if args.resume:
        previous = json.loads(args.output.read_bytes())
        for name in ("schema_version", "audit_commit", "source_key_arn", "destination_key_arn",
                     "inventory_sha256", "expected_count", "sidecars"):
            if previous.get(name) != manifest[name]:
                raise ValueError("checkpoint does not match the pinned migration")
        records.update(previous["records"])
        if not set(records) <= {e["source_wrapped_sha256"] for e in entries}:
            raise ValueError("checkpoint contains keys outside the reviewed inventory")
    manifest["allowed_source_key_arns"] = [args.source_key, *args.additional_source_key]
    args.output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    for index, entry in enumerate(entries, 1):
        digest = entry["source_wrapped_sha256"]
        records[digest] = rewrap_entry(
            entry, source_kms=source_kms, destination_kms=destination_kms,
            source_key=args.source_key, destination_key=args.destination_key,
            additional_source_keys=args.additional_source_key,
            previous_record=records.get(digest),
        )
        manifest["verified_count"] = index
        write_private(args.output, manifest)
        if index % 25 == 0 or index == len(entries):
            print(json.dumps({"verified": index, "total": len(entries)}), flush=True)
    print("ARCHIVE_KEY_REWRAP_VERIFIED", flush=True)


if __name__ == "__main__":
    main()
