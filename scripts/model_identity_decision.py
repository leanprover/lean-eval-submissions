#!/usr/bin/env python3
"""Record one maintainer decision on a requested model identity.

The session token is read from the `LEAN_EVAL_SESSION` environment variable
(for example from `scripts/maintainer_session.py`) so it never appears in
process arguments:

    LEAN_EVAL_SESSION="$(python3 scripts/maintainer_session.py)" \\
      python3 scripts/model_identity_decision.py mi1_<64 hex> approve

The UUIDv7 `Idempotency-Key` is printed to stderr. Retrying an uncertain
request with `--idempotency-key <key>` cannot record a second decision.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

PRODUCTION_ORIGIN = "https://lean-eval-submission-server.lean-eval.workers.dev"
MODEL_ID = re.compile(r"mi1_[0-9a-f]{64}\Z")
UUID_V7 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z")
REQUEST_TIMEOUT_SECONDS = 20
MAX_RESPONSE_BYTES = 16 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_arguments: Any, **_keywords: Any) -> None:
        return None


OPENER = urllib.request.build_opener(_NoRedirect)


def checked_origin(origin: str) -> str:
    """Require HTTPS, except plain HTTP to a loopback development Worker."""
    parsed = urllib.parse.urlsplit(origin)
    loopback = parsed.hostname in ("localhost", "127.0.0.1", "::1")
    if (
        parsed.scheme not in ("https", "http")
        or (parsed.scheme == "http" and not loopback)
        or not parsed.hostname
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
    ):
        raise ValueError("origin must be an HTTPS origin (or loopback HTTP)")
    return origin.rstrip("/")


def uuid_v7(milliseconds: int | None = None) -> str:
    timestamp = time.time_ns() // 1_000_000 if milliseconds is None else milliseconds
    if not 0 <= timestamp < 1 << 48:
        raise ValueError("UUIDv7 timestamp is out of range")
    value = bytearray(timestamp.to_bytes(6, "big") + secrets.token_bytes(10))
    value[6] = (value[6] & 0x0F) | 0x70
    value[8] = (value[8] & 0x3F) | 0x80
    text = value.hex()
    return f"{text[:8]}-{text[8:12]}-{text[12:16]}-{text[16:20]}-{text[20:]}"


def decision_body(decision: str, reason_code: str | None) -> dict[str, str]:
    if decision == "approve":
        if reason_code is not None:
            raise ValueError("approval does not take a reason code")
        return {"decision": "approve"}
    if reason_code is None:
        raise ValueError("rejection requires --reason-code")
    return {"decision": "reject", "reason_code": reason_code}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("model_id")
    parser.add_argument("decision", choices=("approve", "reject"))
    parser.add_argument("--reason-code")
    parser.add_argument("--idempotency-key")
    parser.add_argument("--origin", default=PRODUCTION_ORIGIN)
    args = parser.parse_args()
    session = os.environ.get("LEAN_EVAL_SESSION", "").strip()
    if not session:
        parser.error("LEAN_EVAL_SESSION must hold a session token")
    if MODEL_ID.fullmatch(args.model_id) is None:
        parser.error("model_id must be mi1_ followed by 64 lowercase hex digits")
    key = args.idempotency_key or uuid_v7()
    if UUID_V7.fullmatch(key) is None:
        parser.error("--idempotency-key must be a canonical lowercase UUIDv7")
    try:
        body = decision_body(args.decision, args.reason_code)
        origin = checked_origin(args.origin)
    except ValueError as error:
        parser.error(str(error))
    print(f"model-identity-decision: idempotency key {key}", file=sys.stderr)
    request = urllib.request.Request(
        f"{origin}/api/v1/model-identities/{args.model_id}/decisions",
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={
            "authorization": f"Bearer {session}",
            "content-type": "application/json",
            "idempotency-key": key,
            "user-agent": "lean-eval-model-identity-decision",
        },
    )
    try:
        with OPENER.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            status, raw = response.status, response.read(MAX_RESPONSE_BYTES)
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read(MAX_RESPONSE_BYTES)
    except urllib.error.URLError as error:
        print(f"model-identity-decision: unreachable: {error.reason}", file=sys.stderr)
        return 1
    print(raw.decode("utf-8", errors="replace"))
    return 0 if status in (200, 201) else 1


if __name__ == "__main__":
    raise SystemExit(main())
