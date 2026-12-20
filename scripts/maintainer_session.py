#!/usr/bin/env python3
"""Mint a short-lived maintainer session from a secret-gist proof, headlessly.

The operator's `gh` CLI (with `gist` scope) proves control of the configured
maintainer GitHub account; no browser is involved:

1. request a signed challenge bound to the login and to the SHA-256 digest of
   a fresh client-held verifier;
2. publish the challenge verbatim as the only file of a new secret gist;
3. exchange the challenge, gist ID, and verifier for a ten-minute session; and
4. delete the gist, whether or not the exchange succeeded.

Only the session token is written to stdout, so it can be captured directly:

    session="$(python3 scripts/maintainer_session.py)"
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any

PRODUCTION_ORIGIN = "https://lean-eval-submission-server.lean-eval.workers.dev"
GIST_FILE = "lean-eval-maintainer-session.txt"
LOGIN = re.compile(r"[a-z\d](?:[a-z\d-]{0,37}[a-z\d])?\Z")
GIST_URL = re.compile(r"https://gist\.github\.com/(?:[A-Za-z\d-]+/)?([0-9a-f]{5,64})\Z")
REQUEST_TIMEOUT_SECONDS = 20
MAX_RESPONSE_BYTES = 16 * 1024
EXCHANGE_ATTEMPTS = 3


class SessionError(RuntimeError):
    """The headless maintainer session could not be minted."""


def verifier_digest(verifier: str) -> str:
    return hashlib.sha256(verifier.encode("ascii")).hexdigest()


def gist_id_from_url(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    match = GIST_URL.fullmatch(lines[-1]) if lines else None
    if match is None:
        raise SessionError("gh gist create did not print a gist URL")
    return match.group(1)


def gh(*arguments: str) -> str:
    try:
        result = subprocess.run(
            ["gh", *arguments], check=True, capture_output=True, text=True
        )
    except (OSError, subprocess.CalledProcessError) as error:
        stderr = getattr(error, "stderr", "") or ""
        raise SessionError(f"gh {arguments[0]} failed: {stderr.strip()[:300]}") from error
    return result.stdout


def post_json(origin: str, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    request = urllib.request.Request(
        f"{origin}{path}",
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={
            "content-type": "application/json",
            "user-agent": "lean-eval-maintainer-session",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            status, raw = response.status, response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.URLError as error:
        raise SessionError(f"{path} is unreachable: {error.reason}") from error
    if len(raw) > MAX_RESPONSE_BYTES:
        raise SessionError(f"{path} response is oversized")
    try:
        decoded = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise SessionError(f"{path} returned HTTP {status} without JSON") from error
    if not isinstance(decoded, dict):
        raise SessionError(f"{path} returned HTTP {status} with a non-object body")
    return status, decoded


def mint_session(origin: str, login: str) -> str:
    verifier = secrets.token_urlsafe(32)
    status, issued = post_json(
        origin,
        "/api/v1/agent/session-challenges",
        {"login": login, "verifier_digest": verifier_digest(verifier)},
    )
    challenge = issued.get("challenge")
    if status != 201 or not isinstance(challenge, str) or issued.get("gist_file") != GIST_FILE:
        raise SessionError(f"challenge request failed with HTTP {status}: {issued.get('error')}")
    with tempfile.TemporaryDirectory() as directory:
        proof = pathlib.Path(directory) / GIST_FILE
        proof.write_text(challenge, encoding="ascii")
        gist_id = gist_id_from_url(
            gh("gist", "create", "--desc", "lean-eval maintainer session proof", str(proof))
        )
    try:
        for attempt in range(EXCHANGE_ATTEMPTS):
            status, exchanged = post_json(
                origin,
                "/api/v1/agent/sessions",
                {"challenge": challenge, "gist_id": gist_id, "verifier": verifier},
            )
            token = exchanged.get("session_token")
            if status == 201 and isinstance(token, str):
                return token
            # A freshly created gist can briefly be invisible to the API.
            if status not in (401, 503) or attempt + 1 == EXCHANGE_ATTEMPTS:
                raise SessionError(
                    f"session exchange failed with HTTP {status}: {exchanged.get('error')}"
                )
            time.sleep(2 * (attempt + 1))
        raise SessionError("session exchange did not complete")
    finally:
        try:
            gh("gist", "delete", gist_id, "--yes")
        except SessionError as error:
            print(
                f"maintainer-session: warning: could not delete gist {gist_id}: {error}",
                file=sys.stderr,
            )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--origin", default=PRODUCTION_ORIGIN)
    parser.add_argument(
        "--login", help="maintainer login (default: the authenticated gh user)"
    )
    args = parser.parse_args()
    try:
        login = (args.login or gh("api", "user", "--jq", ".login").strip()).lower()
        if LOGIN.fullmatch(login) is None:
            raise SessionError("GitHub login is not canonical")
        print(mint_session(args.origin.rstrip("/"), login))
    except SessionError as error:
        print(f"maintainer-session: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
