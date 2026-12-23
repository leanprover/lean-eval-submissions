#!/usr/bin/env python3
"""Validate a commit-coherent Cloudflare rollback before and after mutation."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import math
import pathlib
import re
import sys
from typing import Any

FULL_COMMIT = re.compile(r"[0-9a-f]{40}\Z")
VERSION_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z"
)
SECRET_BINDINGS = {
    "intake": {
        "AUTH_TOKEN_SECRET",
        "GITHUB_OAUTH_CLIENT_ID",
        "GITHUB_OAUTH_CLIENT_SECRET",
        "LIFECYCLE_CALLBACK_TOKEN",
        "READINESS_TOKEN",
        "STATE_APP_ID",
        "STATE_APP_PRIVATE_KEY",
    },
    "broker": {
        "DISPATCH_APP_ID",
        "DISPATCH_APP_PRIVATE_KEY",
        "LEGACY_SOURCE_APP_ID",
        "LEGACY_SOURCE_APP_PRIVATE_KEY",
        "SOURCE_APP_ID",
        "SOURCE_APP_PRIVATE_KEY",
    },
    "replay": set(),
}
QUALIFICATION_FIXED = {
    "replay_durable_object_migration_tags": ["v1", "v2"],
    "scheduled_reconciliation_when_intake_disabled": "no_op",
    "schema_version": 1,
    "state_event_schema_version": 1,
    "state_repository": "leanprover/lean-eval-state",
    "state_event_schema_path": "schema/state-event-v1.schema.json",
    "wrangler_version": "4.131.0",
}
QUALIFICATION_FIELDS = set(QUALIFICATION_FIXED) | {
    "state_main_commit",
    "state_event_schema_sha256",
    "lifecycle_callback_contract_files",
    "lifecycle_callback_contract_sha256",
}
REVIEWED_STATE_SOURCE_CONTRACTS = {
    "351b1c409290516bfa379fc857908908e1d08932": {
        "event_schema_sha256": "2b16ce492d30e80cd219f0432f93b4b0177d0560911d771f423c91d8724468a6",
        "root_entries": {
            "README.md": {
                "mode": "100644",
                "sha": "98dceb606e0f8e2c779fa54cd2a810cfb7c591ef",
                "type": "blob"
            },
            "docs": {
                "mode": "040000",
                "sha": "7eff701f6cb2716092f2f13980354c3aec880373",
                "type": "tree"
            },
            "schema": {
                "mode": "040000",
                "sha": "f7efe29098882c33bba25b5dbbeba34bd981205d",
                "type": "tree"
            },
            "scripts": {
                "mode": "040000",
                "sha": "1f0173a9cf24d00e139c0c346500a2deef5c2453",
                "type": "tree"
            }
        }
    },
    "e2dd6314f04df175966ff105709b855053949d97": {
        "event_schema_sha256": "c7993f8038a4937659ea2bd40fce8b97100c6f63bb1565605d841b67091f8a9e",
        "root_entries": {
            "README.md": {
                "mode": "100644",
                "sha": "1dd08b8569c1a3a8eadec72af96276f520d4afec",
                "type": "blob"
            },
            "docs": {
                "mode": "040000",
                "sha": "27ab87708f95a4d919a63ae535b5b2ad6a21f88b",
                "type": "tree"
            },
            "schema": {
                "mode": "040000",
                "sha": "2e83ec14e70ca6dd4bba1518c8a2ca28ee76be94",
                "type": "tree"
            },
            "scripts": {
                "mode": "040000",
                "sha": "cf03bcfa56de6381f2d66a00b2547d4d9b46b0df",
                "type": "tree"
            }
        }
    }
}

CALLBACK_CONTRACT_FILES = [
    "schemas/acceptance-measurement-v1.schema.json",
    "server/src/acceptance-measurement.ts",
    "server/src/api-contract.ts",
    "server/src/app.ts",
    "server/src/auth.ts",
    "server/src/github-broker-client.ts",
    "server/src/github-broker.ts",
    "server/src/github-provider.ts",
    "server/src/github-state.ts",
    "server/src/maintainer.ts",
    "server/src/model-identity.ts",
    "server/src/release-policy.ts",
    "server/src/result-amendment.ts",
    "server/src/result-owner.ts",
    "server/src/scheduled-subrequest-budget.ts",
    "server/src/state-app-token.ts",
    "server/src/state-event.ts",
    "server/src/submission-view.ts",
]
CANARY_CALLBACK_CONTRACT_FILES = sorted(
    [*CALLBACK_CONTRACT_FILES, "server/src/staging-amendment-canary.ts"]
)
COMMIT = re.compile(r"[0-9a-f]{40}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
MAX_CONTRACT_FILE_BYTES = 2 * 1024 * 1024
MAX_JSON_BYTES = 4 * 1024 * 1024
CONVERGENCE_RETRY_EXIT = 75
# A disabled v1-only receiver still strands callbacks already dispatched by a
# v2 producer. Admit only the independently reviewed receiver implementation;
# later callback implementations need their own explicit compatibility review.
# Receivers that read State with a personal token are retired: that secret no
# longer exists, so none of them can serve a callback.
EVALUATION_V2_CALLBACK_DIGESTS = frozenset({
    "3d90e1264a5c0f4071a0414f3d32c99c3ce7e773b1eda7d60a762859dc898e7d",
    "adfdf095e29028fa24e04c93cbf666308a1766d52f7448814dcb534c34fb804c",
    "32ef6c90593d26b61c0e5fed719098aff23697352a4ba053ada425738ca3e797",
    "98826a79d06851f1442b48d4149a4d46727012a5fda39964c71025e6bb8a2905",
    "7bb069692fe5445e2e69d733f86208f286a5dd6bbdd60f38534812dccd8b5b2b",
    "f30b8ce832d69162c940c073dfc6ebc0e826f43f0deef4378fb3bc0d2c241742",
    "028be5609254bc92ca305c34c39700a19834b2e0f16694d92b008995f9a062fd",
})
STATE_CONTRACT_ROOT_KINDS = {
    "README.md": ("100644", "blob"),
    "docs": ("040000", "tree"),
    "schema": ("040000", "tree"),
    "scripts": ("040000", "tree"),
}
PRODUCTION_STATE_READINESS_FIELDS = {
    "environment",
    "intake_configured_enabled",
    "intake_effective_enabled",
    "intake_enabled",
    "intake_enablement_mode",
    "intake_lease_expires_at",
    "state_branch_protected",
    "state_commit",
    "state_contract_commit",
    "state_contract_verified",
    "state_event_schema_sha256",
    "status",
}
PRODUCTION_HEALTH_FIELDS = {
    "status",
    "service",
    "deployed_commit",
    "environment",
    "intake_configured_enabled",
    "intake_effective_enabled",
    "intake_enabled",
    "intake_enablement_mode",
    "intake_lease_expires_at",
    "legacy_result_owner_api_enabled",
    "result_amendment_owner_api_enabled",
    "result_amendment_maintainer_api_enabled",
    "model_identity_owner_api_enabled",
    "model_identity_maintainer_api_enabled",
    "model_identity_consolidation_api_enabled",
    "model_identity_write_max_subrequests",
    "model_identity_consolidation_api",
    "release_opt_in_api_enabled",
    "release_opt_out_api_enabled",
    "promotion_canary_configured_enabled",
    "promotion_canary_enabled",
}
INTAKE_LEASE_BINDINGS = {
    "INTAKE_ENABLED",
    "INTAKE_ENABLEMENT_MODE",
    "INTAKE_LEASE_CONTROLLER_COMMIT",
    "INTAKE_LEASE_CONTROLLER_RUN_ATTEMPT",
    "INTAKE_LEASE_CONTROLLER_RUN_ID",
    "INTAKE_LEASE_EVENT_ID",
    "INTAKE_LEASE_EXPIRES_AT",
    "INTAKE_LEASE_ISSUED_AT",
    "INTAKE_LEASE_NONCE_DIGEST",
    "INTAKE_LEASE_STATE_COMMIT",
    "INTAKE_LEASE_TARGET_COMMIT",
}
DISABLED_LAUNCH_GATE_BINDINGS = {
    "LEGACY_RESULT_OWNER_API_ENABLED": "false",
    "RESULT_AMENDMENT_OWNER_API_ENABLED": "false",
    "RESULT_AMENDMENT_MAINTAINER_API_ENABLED": "false",
    "RESULT_AMENDMENT_MAINTAINERS": "[]",
    "MODEL_IDENTITY_OWNER_API_ENABLED": "false",
    "MODEL_IDENTITY_MAINTAINER_API_ENABLED": "false",
    "MODEL_IDENTITY_MAINTAINERS": "[]",
    "MODEL_IDENTITY_CONSOLIDATION_API_ENABLED": "false",
    "RELEASE_OPT_IN_API_ENABLED": "false",
    "RELEASE_OPT_OUT_API_ENABLED": "false",
    "PROMOTION_CANARY_ENABLED": "false",
}
MAINTAINER_LOGIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?\Z")
MAX_MAINTAINERS = 16
MAX_MAINTAINER_CONFIGURATION_BYTES = 2048
MAX_JAVASCRIPT_SAFE_INTEGER = 2**53 - 1


class RollbackValidationError(ValueError):
    """The proposed rollback unit is not exact or commit-coherent."""


def _validate_maintainer_identities(value: str) -> None:
    try:
        encoded = value.encode("utf-8")
        identities = json.loads(value)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise RollbackValidationError(
            "RESULT_AMENDMENT_MAINTAINERS is not valid JSON"
        ) from error
    if (
        not encoded
        or len(encoded) > MAX_MAINTAINER_CONFIGURATION_BYTES
        or not isinstance(identities, list)
        or len(identities) > MAX_MAINTAINERS
    ):
        raise RollbackValidationError(
            "RESULT_AMENDMENT_MAINTAINERS is not one bounded array"
        )
    github_ids: set[int] = set()
    logins: set[str] = set()
    for identity in identities:
        if not isinstance(identity, dict) or set(identity) != {"github_id", "login"}:
            raise RollbackValidationError(
                "RESULT_AMENDMENT_MAINTAINERS contains a non-closed identity"
            )
        github_id = identity["github_id"]
        login = identity["login"]
        if (
            type(github_id) is not int
            or not 1 <= github_id <= MAX_JAVASCRIPT_SAFE_INTEGER
            or not isinstance(login, str)
            or MAINTAINER_LOGIN.fullmatch(login) is None
            or github_id in github_ids
            or login in logins
        ):
            raise RollbackValidationError(
                "RESULT_AMENDMENT_MAINTAINERS contains an invalid or duplicate identity"
            )
        github_ids.add(github_id)
        logins.add(login)


def _object(path: pathlib.Path) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
        if not raw or len(raw) > MAX_JSON_BYTES:
            raise RollbackValidationError(f"JSON object {path} is empty or oversized")
        value = json.loads(raw.decode("utf-8"))
    except RollbackValidationError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise RollbackValidationError(f"cannot read JSON object {path}: {error}") from error
    if not isinstance(value, dict):
        raise RollbackValidationError(f"{path} is not a JSON object")
    return value


def _callback_contract_digest(
    root: pathlib.Path,
    files: list[str] | None = None,
) -> str:
    digest = hashlib.sha256(b"lean-eval-lifecycle-callback-contract-v1\0")
    for relative in CALLBACK_CONTRACT_FILES if files is None else files:
        path = root / relative
        try:
            raw = path.read_bytes()
        except OSError as error:
            raise RollbackValidationError(
                f"cannot read qualified callback contract file {relative}"
            ) from error
        if not raw or len(raw) > MAX_CONTRACT_FILE_BYTES:
            raise RollbackValidationError(
                f"qualified callback contract file {relative} is empty or oversized"
            )
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(len(raw)).encode("ascii"))
        digest.update(b"\0")
        digest.update(raw)
        digest.update(b"\0")
    return digest.hexdigest()


def _validate_qualification_header(
    qualification: dict[str, Any],
    target_root: pathlib.Path,
) -> str:
    fields = set(qualification)
    if fields not in (QUALIFICATION_FIELDS, QUALIFICATION_FIELDS | {"supported_state_contracts"}):
        raise RollbackValidationError(
            "target commit does not carry a closed rollback qualification"
        )
    if "supported_state_contracts" in qualification:
        if qualification["supported_state_contracts"] != REVIEWED_STATE_SOURCE_CONTRACTS:
            raise RollbackValidationError("target State source compatibility map is not the closed reviewed pair")
        legacy = "e2dd6314f04df175966ff105709b855053949d97"
        if (qualification["state_main_commit"] != legacy
                or qualification["state_event_schema_sha256"] != REVIEWED_STATE_SOURCE_CONTRACTS[legacy]["event_schema_sha256"]):
            raise RollbackValidationError("target State capability floor changed")
    for name, expected in QUALIFICATION_FIXED.items():
        if qualification.get(name) != expected:
            raise RollbackValidationError(
                f"target rollback qualification has wrong {name}"
            )
    qualified_files = qualification["lifecycle_callback_contract_files"]
    canary_contract = target_root / "server/src/staging-amendment-canary.ts"
    expected_files = (
        CANARY_CALLBACK_CONTRACT_FILES
        if canary_contract.exists()
        else CALLBACK_CONTRACT_FILES
    )
    if qualified_files != expected_files:
        raise RollbackValidationError(
            "target rollback qualification does not cover its exact callback contract files"
        )
    callback_digest = _callback_contract_digest(target_root, qualified_files)
    if qualification["lifecycle_callback_contract_sha256"] != callback_digest:
        raise RollbackValidationError(
            "target callback implementation differs from its reviewed qualification"
        )
    package = _object(target_root / "server" / "package.json")
    lock = _object(target_root / "server" / "package-lock.json")
    wanted_wrangler = qualification["wrangler_version"]
    if (
        package.get("devDependencies", {}).get("wrangler") != wanted_wrangler
        or lock.get("packages", {}).get("node_modules/wrangler", {}).get("version")
        != wanted_wrangler
    ):
        raise RollbackValidationError(
            "target deployment toolchain differs from its reviewed qualification"
        )
    return callback_digest


def validate_evaluation_callback_floor(
    qualification: dict[str, Any], target_root: pathlib.Path,
) -> str:
    digest = _validate_qualification_header(qualification, target_root)
    if digest not in EVALUATION_V2_CALLBACK_DIGESTS:
        raise RollbackValidationError(
            "rollback receiver is not qualified for in-flight v2 evaluation callbacks"
        )
    return digest


def _qualification_state_contracts(qualification: dict[str, Any]) -> dict[str, Any]:
    """Old targets retain their single contract; new targets declare the exact pair."""
    declared = qualification.get("supported_state_contracts")
    if declared is not None:
        if declared != REVIEWED_STATE_SOURCE_CONTRACTS:
            raise RollbackValidationError("target State source compatibility map is not reviewed")
        return declared
    anchor = qualification.get("state_main_commit")
    digest = qualification.get("state_event_schema_sha256")
    if (not isinstance(anchor, str) or COMMIT.fullmatch(anchor) is None
            or not isinstance(digest, str) or DIGEST.fullmatch(digest) is None):
        raise RollbackValidationError("target State contract identity is invalid")
    return {anchor: {"event_schema_sha256": digest}}


def select_declared_state_contract(
    qualification: dict[str, Any], target_root: pathlib.Path,
    state_main: dict[str, Any], live_commit: dict[str, Any], live_tree: dict[str, Any],
) -> str:
    _validate_qualification_header(qualification, target_root)
    live = state_main.get("commit")
    if (set(state_main) != {"commit", "protected"} or state_main.get("protected") is not True
            or not isinstance(live, str) or COMMIT.fullmatch(live) is None):
        raise RollbackValidationError("live State main is not an exact protected commit")
    tree = _commit_tree(live_commit, live, "live")
    actual = _root_entries(live_tree, tree, "live")
    contracts = _qualification_state_contracts(qualification)
    if "supported_state_contracts" not in qualification:
        # The existing single-contract proof below remains authoritative; no
        # new compatibility is inherited by an older rollback target.
        return qualification["state_main_commit"]
    matches = [anchor for anchor, entry in contracts.items()
               if actual == {path: (value["mode"], value["type"], value["sha"])
                             for path, value in entry["root_entries"].items()}]
    if len(matches) != 1:
        raise RollbackValidationError("live State roots do not match one target-supported contract")
    return matches[0]


def _validate_qualification(
    qualification: dict[str, Any],
    target_root: pathlib.Path,
    state_main: dict[str, Any],
    state_schema_path: pathlib.Path,
) -> dict[str, Any]:
    callback_digest = _validate_qualification_header(qualification, target_root)
    if set(state_main) != {"commit", "protected"}:
        raise RollbackValidationError("live State main proof is not closed")
    state_commit = state_main.get("commit")
    if state_main.get("protected") is not True or not isinstance(
        state_commit, str
    ) or COMMIT.fullmatch(state_commit) is None:
        raise RollbackValidationError("live State main is not an exact protected commit")
    selected = _qualification_state_contracts(qualification).get(state_commit)
    if selected is None:
        raise RollbackValidationError(
            "target qualification is not bound to current protected State main"
        )
    try:
        state_schema = state_schema_path.read_bytes()
    except OSError as error:
        raise RollbackValidationError("cannot read exact State event schema") from error
    if not state_schema or len(state_schema) > MAX_CONTRACT_FILE_BYTES:
        raise RollbackValidationError("exact State event schema is empty or oversized")
    state_digest = hashlib.sha256(state_schema).hexdigest()
    if selected["event_schema_sha256"] != state_digest:
        raise RollbackValidationError(
            "target qualification does not match exact protected State schema"
        )
    return {
        "repository": qualification["state_repository"],
        "contract_commit": state_commit,
        "live_commit": state_commit,
        "path": qualification["state_event_schema_path"],
        "sha256": state_digest,
        "callback_contract_sha256": callback_digest,
    }


def _commit_tree(value: dict[str, Any], expected_commit: str, label: str) -> str:
    if set(value) != {"commit", "tree"}:
        raise RollbackValidationError(f"{label} State commit proof is not closed")
    tree = value.get("tree")
    if value.get("commit") != expected_commit or not isinstance(
        tree, str
    ) or COMMIT.fullmatch(tree) is None:
        raise RollbackValidationError(f"{label} State commit/tree binding is invalid")
    return tree


def _root_entries(
    value: dict[str, Any], expected_tree: str, label: str
) -> dict[str, tuple[str, str, str]]:
    if set(value) != {"sha", "tree", "truncated"}:
        raise RollbackValidationError(f"{label} State root tree proof is not closed")
    entries = value.get("tree")
    if (
        value.get("sha") != expected_tree
        or value.get("truncated") is not False
        or not isinstance(entries, list)
    ):
        raise RollbackValidationError(f"{label} State root tree proof is incomplete")
    result: dict[str, tuple[str, str, str]] = {}
    for path, expected_kind in STATE_CONTRACT_ROOT_KINDS.items():
        matches = [
            entry
            for entry in entries
            if isinstance(entry, dict) and entry.get("path") == path
        ]
        if len(matches) != 1 or set(matches[0]) != {"mode", "path", "sha", "type"}:
            raise RollbackValidationError(
                f"{label} State contract root entry {path} is not unique and closed"
            )
        entry = matches[0]
        mode = entry.get("mode")
        kind = entry.get("type")
        sha = entry.get("sha")
        if (
            not isinstance(mode, str)
            or re.fullmatch(r"[0-7]{6}", mode) is None
            or kind not in {"blob", "tree"}
            or (mode, kind) != expected_kind
            or not isinstance(sha, str)
            or COMMIT.fullmatch(sha) is None
        ):
            raise RollbackValidationError(
                f"{label} State contract root entry {path} is invalid"
            )
        result[path] = (mode, kind, sha)
    return result


def _github_file_contents(
    value: dict[str, Any], repository: str, path: str, commit: str
) -> bytes:
    expected_fields = {"content", "encoding", "path", "sha", "type", "url"}
    expected_url = (
        f"https://api.github.com/repos/{repository}/contents/{path}?ref={commit}"
    )
    content = value.get("content")
    sha = value.get("sha")
    if (
        set(value) != expected_fields
        or value.get("encoding") != "base64"
        or value.get("path") != path
        or value.get("type") != "file"
        or value.get("url") != expected_url
        or not isinstance(content, str)
        or not isinstance(sha, str)
        or COMMIT.fullmatch(sha) is None
    ):
        raise RollbackValidationError("live State schema source proof is not closed")
    try:
        raw = base64.b64decode("".join(content.splitlines()), validate=True)
    except (ValueError, binascii.Error) as error:
        raise RollbackValidationError(
            "live State schema source is not canonical base64"
        ) from error
    if not raw or len(raw) > MAX_CONTRACT_FILE_BYTES:
        raise RollbackValidationError("live State event schema is empty or oversized")
    git_blob = hashlib.sha1(
        b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw,
        usedforsecurity=False,
    ).hexdigest()
    if sha != git_blob:
        raise RollbackValidationError(
            "live State schema source does not match its Git blob identity"
        )
    return raw


def _validate_descendant_qualification(
    qualification: dict[str, Any],
    target_root: pathlib.Path,
    state_main: dict[str, Any],
    comparison: dict[str, Any],
    contract_commit: dict[str, Any],
    live_commit: dict[str, Any],
    contract_tree: dict[str, Any],
    live_tree: dict[str, Any],
    state_schema: dict[str, Any],
) -> dict[str, Any]:
    callback_digest = _validate_qualification_header(qualification, target_root)
    if set(state_main) != {"commit", "protected"}:
        raise RollbackValidationError("live State main proof is not closed")
    live_sha = state_main.get("commit")
    if (
        state_main.get("protected") is not True
        or not isinstance(live_sha, str)
        or COMMIT.fullmatch(live_sha) is None
    ):
        raise RollbackValidationError(
            "live State main is not an exact protected commit"
        )
    contract_sha = contract_commit.get("commit")
    if not isinstance(contract_sha, str) or COMMIT.fullmatch(contract_sha) is None:
        raise RollbackValidationError("State contract commit identity is invalid")
    selected = _qualification_state_contracts(qualification).get(contract_sha)
    if selected is None:
        raise RollbackValidationError("target does not support this State contract")
    if set(comparison) != {"base_commit", "merge_base_commit", "status", "url"}:
        raise RollbackValidationError("State ancestry proof is not closed")
    expected_url = (
        "https://api.github.com/repos/"
        f"{qualification['state_repository']}/compare/{contract_sha}...{live_sha}"
    )
    expected_status = "identical" if live_sha == contract_sha else "ahead"
    if (
        comparison.get("status") != expected_status
        or comparison.get("base_commit") != contract_sha
        or comparison.get("merge_base_commit") != contract_sha
        or comparison.get("url") != expected_url
    ):
        raise RollbackValidationError(
            "protected State main is not an exact descendant of the reviewed contract"
        )
    contract_tree_sha = _commit_tree(
        contract_commit, contract_sha, "contract"
    )
    live_tree_sha = _commit_tree(live_commit, live_sha, "live")
    expected_roots = _root_entries(contract_tree, contract_tree_sha, "contract")
    current_roots = _root_entries(live_tree, live_tree_sha, "live")
    if "root_entries" in selected:
        reviewed = {path: (entry["mode"], entry["type"], entry["sha"])
                    for path, entry in selected["root_entries"].items()}
        if expected_roots != reviewed:
            raise RollbackValidationError("State contract roots differ from the target's reviewed map")
    if current_roots != expected_roots:
        raise RollbackValidationError(
            "protected State descendant changed a reviewed contract root entry"
        )
    state_schema_bytes = _github_file_contents(
        state_schema,
        qualification["state_repository"],
        qualification["state_event_schema_path"],
        live_sha,
    )
    state_digest = hashlib.sha256(state_schema_bytes).hexdigest()
    if selected["event_schema_sha256"] != state_digest:
        raise RollbackValidationError(
            "protected State descendant does not match the reviewed event schema"
        )
    return {
        "repository": qualification["state_repository"],
        "contract_commit": contract_sha,
        "live_commit": live_sha,
        "path": qualification["state_event_schema_path"],
        "sha256": state_digest,
        "callback_contract_sha256": callback_digest,
    }


def _environment(config: dict[str, Any], name: str, label: str) -> dict[str, Any]:
    selected = config.get("env", {}).get(name)
    if not isinstance(selected, dict):
        raise RollbackValidationError(f"{label} has no {name!r} environment")
    return selected


def _plain_bindings(version: dict[str, Any], label: str) -> dict[str, str]:
    bindings = version.get("resources", {}).get("bindings")
    if not isinstance(bindings, list):
        raise RollbackValidationError(f"{label} version has no bindings list")
    result: dict[str, str] = {}
    for binding in bindings:
        if not isinstance(binding, dict) or binding.get("type") != "plain_text":
            continue
        name = binding.get("name")
        value = binding.get("text")
        if not isinstance(name, str) or not isinstance(value, str):
            raise RollbackValidationError(f"{label} has a malformed plain-text binding")
        if name in result:
            raise RollbackValidationError(f"{label} has duplicate binding {name}")
        result[name] = value
    return result


def _expected_vars(
    selected: dict[str, Any], expected_commit: str, label: str
) -> dict[str, str]:
    variables = selected.get("vars")
    if not isinstance(variables, dict) or not all(
        isinstance(key, str) and isinstance(value, str)
        for key, value in variables.items()
    ):
        raise RollbackValidationError(f"{label} vars are not a string map")
    result = dict(variables)
    if result.get("DEPLOYED_COMMIT") != "development":
        raise RollbackValidationError(
            f"{label} tracked DEPLOYED_COMMIT must be the deployment placeholder"
        )
    result["DEPLOYED_COMMIT"] = expected_commit
    return result


def _lease_bindings(path: pathlib.Path) -> dict[str, str]:
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise RollbackValidationError("cannot read intake lease bindings") from error
    if not raw or len(raw.encode("utf-8")) > 8192 or not raw.endswith("\n"):
        raise RollbackValidationError("intake lease bindings are empty or oversized")
    result: dict[str, str] = {}
    for line in raw.splitlines():
        name, separator, value = line.partition("=")
        if not separator or name in result:
            raise RollbackValidationError("intake lease bindings are malformed")
        result[name] = value
    if set(result) != INTAKE_LEASE_BINDINGS:
        raise RollbackValidationError("intake lease bindings are not closed")
    if result["INTAKE_ENABLED"] != "true" or result["INTAKE_ENABLEMENT_MODE"] != "leased":
        raise RollbackValidationError("intake lease does not request leased enablement")
    for name in (
        "INTAKE_LEASE_CONTROLLER_COMMIT", "INTAKE_LEASE_STATE_COMMIT",
        "INTAKE_LEASE_TARGET_COMMIT",
    ):
        if COMMIT.fullmatch(result[name]) is None:
            raise RollbackValidationError(f"{name} is not canonical")
    if result["INTAKE_LEASE_CONTROLLER_COMMIT"] != result["INTAKE_LEASE_TARGET_COMMIT"]:
        raise RollbackValidationError("intake lease target/controller commits differ")
    for name in ("INTAKE_LEASE_CONTROLLER_RUN_ATTEMPT", "INTAKE_LEASE_CONTROLLER_RUN_ID"):
        if re.fullmatch(r"[1-9][0-9]*", result[name]) is None:
            raise RollbackValidationError(f"{name} is not canonical")
    issued = result["INTAKE_LEASE_ISSUED_AT"]
    expires = result["INTAKE_LEASE_EXPIRES_AT"]
    if re.fullmatch(r"[1-8][0-9]{9}", issued) is None or re.fullmatch(r"[1-8][0-9]{9}", expires) is None:
        raise RollbackValidationError("intake lease times are not canonical")
    if not 0 < int(expires) - int(issued) <= 900:
        raise RollbackValidationError("intake lease duration is invalid")
    if DIGEST.fullmatch(result["INTAKE_LEASE_NONCE_DIGEST"]) is None:
        raise RollbackValidationError("intake lease nonce digest is invalid")
    event_id = result["INTAKE_LEASE_EVENT_ID"]
    if (
        VERSION_ID.fullmatch(event_id) is None
        or event_id[14] != "7"
        or event_id[19] not in "89ab"
    ):
        raise RollbackValidationError("intake lease event ID is not UUIDv7")
    return result


def _validate_version(
    *,
    label: str,
    version: dict[str, Any],
    version_id: str,
    expected_bindings: dict[str, str],
) -> None:
    if not VERSION_ID.fullmatch(version_id):
        raise RollbackValidationError(f"{label} version ID is not a canonical UUID")
    if version.get("id") != version_id:
        raise RollbackValidationError(f"{label} version payload ID does not match its input")
    actual = _plain_bindings(version, label)
    if actual != expected_bindings:
        missing = sorted(set(expected_bindings) - set(actual))
        extra = sorted(set(actual) - set(expected_bindings))
        wrong = sorted(
            name
            for name in set(actual) & set(expected_bindings)
            if actual[name] != expected_bindings[name]
        )
        raise RollbackValidationError(
            f"{label} plain-text bindings differ (missing={missing}, extra={extra}, wrong={wrong})"
        )


def validate_lease_bindings(path: pathlib.Path, expected_commit: str) -> None:
    if FULL_COMMIT.fullmatch(expected_commit) is None:
        raise RollbackValidationError("expected commit must be a full lowercase Git SHA")
    lease = _lease_bindings(path)
    if lease["INTAKE_LEASE_TARGET_COMMIT"] != expected_commit:
        raise RollbackValidationError(
            "intake lease does not bind the exact deployed commit"
        )


def _capability_descriptors(
    version: dict[str, Any], label: str
) -> list[tuple[Any, ...]]:
    bindings = version.get("resources", {}).get("bindings")
    if not isinstance(bindings, list):
        raise RollbackValidationError(f"{label} version has no bindings list")
    result: list[tuple[Any, ...]] = []
    for binding in bindings:
        if not isinstance(binding, dict):
            raise RollbackValidationError(f"{label} has a malformed binding")
        binding_type = binding.get("type")
        name = binding.get("name")
        if not isinstance(binding_type, str) or not isinstance(name, str):
            raise RollbackValidationError(f"{label} has an unidentified binding")
        if binding_type == "plain_text":
            continue
        if binding_type == "secret_text":
            result.append((binding_type, name))
        elif binding_type == "service":
            result.append(
                (
                    binding_type,
                    name,
                    binding.get("service"),
                    binding.get("environment"),
                )
            )
        elif binding_type == "ratelimit":
            simple = binding.get("simple")
            result.append(
                (
                    binding_type,
                    name,
                    binding.get("namespace_id"),
                    json.dumps(simple, sort_keys=True, separators=(",", ":")),
                )
            )
        elif binding_type == "durable_object_namespace":
            namespace = binding.get("namespace_id")
            if not isinstance(namespace, str) or re.fullmatch(
                r"[0-9a-f]{32}", namespace
            ) is None:
                raise RollbackValidationError(
                    f"{label} has an invalid Durable Object namespace"
                )
            result.append(
                (binding_type, name, binding.get("class_name"), namespace)
            )
        else:
            raise RollbackValidationError(
                f"{label} has unsupported capability binding type {binding_type!r}"
            )
    if len(result) != len(set(result)):
        raise RollbackValidationError(f"{label} has duplicate capability bindings")
    return sorted(result)


def _expected_capabilities(
    component: str, config: dict[str, Any], environment: str
) -> list[tuple[Any, ...]]:
    selected = _environment(config, environment, f"{component} config")
    required_secrets = selected.get("secrets", {}).get("required", [])
    expected_secret_names = sorted(SECRET_BINDINGS[component])
    if required_secrets != expected_secret_names:
        raise RollbackValidationError(
            f"{component} config does not declare the exact required secret contract"
        )
    expected: list[tuple[Any, ...]] = [
        ("secret_text", name) for name in expected_secret_names
    ]
    if component == "intake":
        for service in selected.get("services", []):
            expected.append(
                (
                    "service",
                    service.get("binding"),
                    service.get("service"),
                    service.get("environment", environment),
                )
            )
        for rate in selected.get("ratelimits", []):
            expected.append(
                (
                    "ratelimit",
                    rate.get("name"),
                    rate.get("namespace_id"),
                    json.dumps(
                        rate.get("simple"), sort_keys=True, separators=(",", ":")
                    ),
                )
            )
    elif component == "replay":
        for binding in selected.get("durable_objects", {}).get("bindings", []):
            expected.append(
                (
                    "durable_object_namespace",
                    binding.get("name"),
                    binding.get("class_name"),
                    None,
                )
            )
    return sorted(expected)


def _validate_capabilities(
    component: str,
    config: dict[str, Any],
    version: dict[str, Any],
    environment: str,
) -> None:
    actual = _capability_descriptors(version, component)
    expected = _expected_capabilities(component, config, environment)
    if component == "replay":
        actual_without_namespace = [item[:-1] + (None,) for item in actual]
        if len({item[-1] for item in actual}) != len(actual):
            raise RollbackValidationError("replay Durable Object namespaces are not unique")
        actual = actual_without_namespace
    if actual != expected:
        raise RollbackValidationError(
            f"{component} capability bindings differ from the reviewed contract"
        )


def _validate_intake_service(
    config: dict[str, Any], version: dict[str, Any], environment: str
) -> None:
    selected = _environment(config, environment, "intake config")
    configured = selected.get("services")
    if not isinstance(configured, list):
        raise RollbackValidationError("intake config has no service bindings")
    expected = sorted(
        (
            item.get("binding"),
            item.get("service"),
            item.get("environment", environment),
        )
        for item in configured
        if isinstance(item, dict)
    )
    bindings = version.get("resources", {}).get("bindings", [])
    actual = sorted(
        (item.get("name"), item.get("service"), item.get("environment"))
        for item in bindings
        if isinstance(item, dict) and item.get("type") == "service"
    )
    if actual != expected:
        raise RollbackValidationError(
            f"intake service bindings differ (actual={actual}, expected={expected})"
        )


def _validate_replay_container(
    config: dict[str, Any], version: dict[str, Any], environment: str
) -> None:
    selected = _environment(config, environment, "replay config")
    worker_name = selected.get("name", config.get("name"))
    containers = selected.get("containers")
    if not isinstance(worker_name, str) or not isinstance(containers, list):
        raise RollbackValidationError("replay config has no exact Worker/container unit")
    expected = sorted(
        (
            item.get("class_name"),
            f"{worker_name}-{str(item.get('class_name', '')).lower()}-{environment}",
        )
        for item in containers
        if isinstance(item, dict)
    )
    runtime = version.get("resources", {}).get("script_runtime", {})
    actual_containers = runtime.get("containers") if isinstance(runtime, dict) else None
    if not isinstance(actual_containers, list):
        raise RollbackValidationError("replay version has no container runtime")
    actual = sorted(
        (item.get("class_name"), item.get("name"))
        for item in actual_containers
        if isinstance(item, dict)
    )
    if actual != expected:
        raise RollbackValidationError(
            f"replay container unit differs (actual={actual}, expected={expected})"
        )
    migrations = selected.get("migrations")
    if not isinstance(migrations, list) or not migrations:
        raise RollbackValidationError("replay config has no Durable Object lifecycle")
    final_tag = migrations[-1].get("tag") if isinstance(migrations[-1], dict) else None
    if runtime.get("migration_tag") != final_tag:
        raise RollbackValidationError(
            "replay version migration tag differs from the target lifecycle"
        )


def build_plan(args: argparse.Namespace) -> dict[str, Any]:
    if not FULL_COMMIT.fullmatch(args.expected_commit):
        raise RollbackValidationError("expected commit must be a full lowercase Git SHA")
    disable_launch_gates = getattr(args, "require_launch_gates_disabled", False)
    if disable_launch_gates and not (
        args.require_intake_disabled and args.require_replay_disabled
    ):
        raise RollbackValidationError(
            "all-false rollback requires disabled intake and replay"
        )
    intake_config = _object(args.intake_config)
    broker_config = _object(args.broker_config)
    replay_config = _object(args.replay_config)
    qualification = _object(args.qualification)
    state_main = getattr(args, "state_main", None)
    state_schema = getattr(args, "state_schema", None)
    descendant_inputs = [
        getattr(args, name, None)
        for name in (
            "state_comparison",
            "state_contract_commit",
            "state_live_commit",
            "state_contract_tree",
            "state_live_tree",
        )
    ]
    if state_main is not None and state_schema is not None and all(descendant_inputs):
        state_contract = _validate_descendant_qualification(
            qualification,
            args.target_root,
            _object(state_main),
            _object(args.state_comparison),
            _object(args.state_contract_commit),
            _object(args.state_live_commit),
            _object(args.state_contract_tree),
            _object(args.state_live_tree),
            _object(state_schema),
        )
    elif (
        state_main is not None
        and state_schema is not None
        and not any(descendant_inputs)
    ):
        state_contract = _validate_qualification(
            qualification,
            args.target_root,
            _object(state_main),
            state_schema,
        )
    else:
        raise RollbackValidationError(
            "rollback plan requires one complete State qualification proof"
        )
    intake_selected = _environment(intake_config, args.environment, "intake config")
    broker_selected = _environment(broker_config, args.environment, "broker config")
    replay_selected = _environment(replay_config, args.environment, "replay config")

    intake_expected = _expected_vars(
        intake_selected, args.expected_commit, "intake config"
    )
    intake_expected["DISPATCH_WORKFLOW_REF"] = (
        f"lean-eval-dispatch/{args.expected_commit}"
    )
    if disable_launch_gates:
        disabled = dict(
            INTAKE_ENABLED="false",
            INTAKE_ENABLEMENT_MODE="disabled",
            **DISABLED_LAUNCH_GATE_BINDINGS,
        )
        missing = sorted(set(disabled) - set(intake_expected))
        if missing:
            raise RollbackValidationError(
                f"all-false rollback target lacks tracked launch gates: {missing}"
            )
        intake_expected.update(disabled)
    broker_expected = _expected_vars(
        broker_selected, args.expected_commit, "broker config"
    )
    replay_expected = _expected_vars(
        replay_selected, args.expected_commit, "replay config"
    )

    intake_version = _object(args.intake_version)
    broker_version = _object(args.broker_version)
    replay_version = _object(args.replay_version)
    _validate_version(
        label="intake",
        version=intake_version,
        version_id=args.intake_version_id,
        expected_bindings=intake_expected,
    )
    _validate_version(
        label="broker",
        version=broker_version,
        version_id=args.broker_version_id,
        expected_bindings=broker_expected,
    )
    _validate_version(
        label="replay",
        version=replay_version,
        version_id=args.replay_version_id,
        expected_bindings=replay_expected,
    )
    _validate_intake_service(intake_config, intake_version, args.environment)
    _validate_replay_container(replay_config, replay_version, args.environment)
    _validate_capabilities(
        "intake", intake_config, intake_version, args.environment
    )
    _validate_capabilities(
        "broker", broker_config, broker_version, args.environment
    )
    _validate_capabilities(
        "replay", replay_config, replay_version, args.environment
    )

    current_replay_config = _object(args.current_replay_config)
    target_migrations = replay_selected.get("migrations")
    current_migrations = _environment(
        current_replay_config, args.environment, "current replay config"
    ).get("migrations")
    if target_migrations != current_migrations:
        raise RollbackValidationError(
            "target replay Durable Object lifecycle differs from the current contract"
        )
    migration_tags = [
        item.get("tag") for item in target_migrations if isinstance(item, dict)
    ] if isinstance(target_migrations, list) else []
    if migration_tags != QUALIFICATION_FIXED["replay_durable_object_migration_tags"]:
        raise RollbackValidationError(
            "target replay migrations do not match its qualified schema epoch"
        )

    def enabled(variables: dict[str, str], name: str) -> bool:
        value = variables.get(name)
        if value not in {"true", "false"}:
            raise RollbackValidationError(f"{name} is not an explicit JSON boolean string")
        return value == "true"

    def positive_decimal(variables: dict[str, str], name: str) -> int:
        value = variables.get(name)
        if not isinstance(value, str) or re.fullmatch(r"[1-9][0-9]*", value) is None:
            raise RollbackValidationError(f"{name} is not a positive decimal integer")
        return int(value)

    for name in (
        "REVIEWED_EXECUTION_PROFILE_DIGEST",
        "REVIEWED_MEASUREMENT_CONFIG_DIGEST",
    ):
        if re.fullmatch(r"[0-9a-f]{64}", replay_expected.get(name, "")) is None:
            raise RollbackValidationError(f"{name} is not a canonical SHA-256 digest")
    if re.fullmatch(
        r"sha256:[0-9a-f]{64}", replay_expected.get("REVIEWED_VM_IMAGE_DIGEST", "")
    ) is None:
        raise RollbackValidationError(
            "REVIEWED_VM_IMAGE_DIGEST is not a canonical registry digest"
        )

    promotion_canary_supported = "PROMOTION_CANARY_ENABLED" in intake_expected
    intake_enablement_supported = "INTAKE_ENABLEMENT_MODE" in intake_expected
    intake_enabled = enabled(intake_expected, "INTAKE_ENABLED")
    intake_mode = intake_expected.get("INTAKE_ENABLEMENT_MODE")
    if not intake_enablement_supported:
        if intake_enabled:
            raise RollbackValidationError(
                "a legacy intake target cannot be tracked enabled"
            )
        intake_mode = "disabled"

    plan = {
        "schema_version": 1,
        "environment": args.environment,
        "expected_commit": args.expected_commit,
        "version_ids": {
            "broker": args.broker_version_id,
            "replay": args.replay_version_id,
            "intake": args.intake_version_id,
        },
        "intake_enabled": intake_enabled,
        "intake_enablement_contract_supported": intake_enablement_supported,
        # Rollback targets predating the canary binding had no canary route and
        # are therefore safely equivalent to explicit false. A present value
        # remains strict and malformed values still fail closed.
        "promotion_canary_enabled": False
        if not promotion_canary_supported
        else enabled(intake_expected, "PROMOTION_CANARY_ENABLED"),
        "promotion_canary_contract_supported": promotion_canary_supported,
        "intake_enablement_mode": intake_mode,
        "replay_enabled": enabled(replay_expected, "REPLAY_ENABLED"),
        "staging_acceptance_enabled": enabled(
            replay_expected, "STAGING_ACCEPTANCE_ENABLED"
        ),
        "staging_memory_limit_bytes": positive_decimal(
            replay_expected, "STAGING_MEMORY_LIMIT_BYTES"
        ),
        "production_memory_gate_bytes": positive_decimal(
            replay_expected, "PRODUCTION_MEMORY_GATE_BYTES"
        ),
        "reviewed_execution_profile_digest": replay_expected[
            "REVIEWED_EXECUTION_PROFILE_DIGEST"
        ],
        "reviewed_measurement_config_digest": replay_expected[
            "REVIEWED_MEASUREMENT_CONFIG_DIGEST"
        ],
        "reviewed_vm_image_digest": replay_expected["REVIEWED_VM_IMAGE_DIGEST"],
        "state_contract": state_contract,
    }
    expected_mode = "durable" if plan["intake_enabled"] else "disabled"
    if plan["intake_enablement_mode"] != expected_mode or any(
        name in intake_expected for name in INTAKE_LEASE_BINDINGS - {"INTAKE_ENABLED", "INTAKE_ENABLEMENT_MODE"}
    ):
        raise RollbackValidationError("tracked intake enablement state is not closed")
    legacy_owner_gate_fields = {
        "LEGACY_RESULT_OWNER_API_ENABLED",
        "RESULT_OWNER_STATE_CONTRACT_COMMIT",
    }
    amendment_owner_gate_fields = {
        "RESULT_AMENDMENT_OWNER_API_ENABLED",
        "RESULT_OWNER_STATE_CONTRACT_COMMIT",
    }
    amendment_maintainer_gate_fields = {
        "RESULT_AMENDMENT_MAINTAINER_API_ENABLED",
        "RESULT_AMENDMENT_MAINTAINERS",
        "RESULT_OWNER_STATE_CONTRACT_COMMIT",
    }
    model_owner_gate_fields = {
        "MODEL_IDENTITY_OWNER_API_ENABLED",
        "MODEL_IDENTITY_STATE_CONTRACT_COMMIT",
    }
    model_maintainer_gate_fields = {
        "MODEL_IDENTITY_MAINTAINER_API_ENABLED",
        "MODEL_IDENTITY_MAINTAINERS",
        "MODEL_IDENTITY_STATE_CONTRACT_COMMIT",
    }
    model_consolidation_gate_fields = {
        "MODEL_IDENTITY_CONSOLIDATION_API_ENABLED",
        "MODEL_IDENTITY_OWNER_API_ENABLED",
        "MODEL_IDENTITY_STATE_CONTRACT_COMMIT",
    }
    amendment_maintainer_specific_fields = (
        amendment_maintainer_gate_fields - {"RESULT_OWNER_STATE_CONTRACT_COMMIT"}
    )
    present_legacy_owner_fields = legacy_owner_gate_fields & set(intake_expected)
    present_amendment_owner_fields = amendment_owner_gate_fields & set(intake_expected)
    present_amendment_maintainer_fields = (
        amendment_maintainer_gate_fields & set(intake_expected)
    )
    present_model_owner_fields = model_owner_gate_fields & set(intake_expected)
    present_model_maintainer_fields = model_maintainer_gate_fields & set(intake_expected)
    present_model_consolidation_fields = (
        model_consolidation_gate_fields & set(intake_expected)
    )
    if (
        "LEGACY_RESULT_OWNER_API_ENABLED" in present_legacy_owner_fields
        and present_legacy_owner_fields != legacy_owner_gate_fields
    ):
        raise RollbackValidationError(
            "legacy result owner API gate and State contract pin must appear together"
        )
    if (
        "RESULT_AMENDMENT_OWNER_API_ENABLED" in present_amendment_owner_fields
        and present_amendment_owner_fields != amendment_owner_gate_fields
    ):
        raise RollbackValidationError(
            "result amendment owner API gate and State contract pin must appear together"
        )
    if (
        amendment_maintainer_specific_fields & present_amendment_maintainer_fields
        and present_amendment_maintainer_fields != amendment_maintainer_gate_fields
    ):
        raise RollbackValidationError(
            "result amendment maintainer API gate, identities, and State contract pin "
            "must appear together"
        )
    if (
        "MODEL_IDENTITY_OWNER_API_ENABLED" in present_model_owner_fields
        and present_model_owner_fields != model_owner_gate_fields
    ):
        raise RollbackValidationError(
            "model identity owner API gate and State contract pin must appear together"
        )
    model_maintainer_specific_fields = model_maintainer_gate_fields - {
        "MODEL_IDENTITY_STATE_CONTRACT_COMMIT"
    }
    if (
        model_maintainer_specific_fields & present_model_maintainer_fields
        and present_model_maintainer_fields != model_maintainer_gate_fields
    ):
        raise RollbackValidationError(
            "model identity maintainer API gate, identities, and State contract pin "
            "must appear together"
        )
    if (
        "MODEL_IDENTITY_CONSOLIDATION_API_ENABLED"
        in present_model_consolidation_fields
        and present_model_consolidation_fields != model_consolidation_gate_fields
    ):
        raise RollbackValidationError(
            "model identity consolidation API gate, owner gate, and State contract pin "
            "must appear together"
        )
    legacy_owner_supported = "LEGACY_RESULT_OWNER_API_ENABLED" in present_legacy_owner_fields
    amendment_owner_supported = "RESULT_AMENDMENT_OWNER_API_ENABLED" in present_amendment_owner_fields
    amendment_maintainer_supported = (
        present_amendment_maintainer_fields == amendment_maintainer_gate_fields
    )
    model_owner_supported = present_model_owner_fields == model_owner_gate_fields
    model_maintainer_supported = present_model_maintainer_fields == model_maintainer_gate_fields
    model_consolidation_supported = (
        present_model_consolidation_fields == model_consolidation_gate_fields
    )
    release_opt_in_supported = "RELEASE_OPT_IN_API_ENABLED" in intake_expected
    release_opt_out_supported = "RELEASE_OPT_OUT_API_ENABLED" in intake_expected
    intake_limits = intake_selected.get("limits")
    if (
        model_owner_supported
        or model_maintainer_supported
        or model_consolidation_supported
    ):
        if intake_limits != {"subrequests": 400}:
            raise RollbackValidationError(
                "model identity API contract requires the exact 400-subrequest Worker limit"
            )
    plan["legacy_result_owner_api_contract_supported"] = legacy_owner_supported
    plan["legacy_result_owner_api_enabled"] = (
        enabled(intake_expected, "LEGACY_RESULT_OWNER_API_ENABLED")
        if legacy_owner_supported
        else False
    )
    plan["result_amendment_owner_api_contract_supported"] = amendment_owner_supported
    plan["result_amendment_owner_api_enabled"] = (
        enabled(intake_expected, "RESULT_AMENDMENT_OWNER_API_ENABLED")
        if amendment_owner_supported
        else False
    )
    plan["result_amendment_maintainer_api_contract_supported"] = (
        amendment_maintainer_supported
    )
    plan["result_amendment_maintainer_api_enabled"] = (
        enabled(intake_expected, "RESULT_AMENDMENT_MAINTAINER_API_ENABLED")
        if amendment_maintainer_supported
        else False
    )
    if amendment_maintainer_supported:
        _validate_maintainer_identities(intake_expected["RESULT_AMENDMENT_MAINTAINERS"])
    plan["model_identity_owner_api_contract_supported"] = model_owner_supported
    plan["model_identity_owner_api_enabled"] = (
        enabled(intake_expected, "MODEL_IDENTITY_OWNER_API_ENABLED")
        if model_owner_supported
        else False
    )
    plan["model_identity_maintainer_api_contract_supported"] = model_maintainer_supported
    plan["model_identity_maintainer_api_enabled"] = (
        enabled(intake_expected, "MODEL_IDENTITY_MAINTAINER_API_ENABLED")
        if model_maintainer_supported
        else False
    )
    if model_maintainer_supported:
        _validate_maintainer_identities(intake_expected["MODEL_IDENTITY_MAINTAINERS"])
    plan["model_identity_consolidation_api_contract_supported"] = (
        model_consolidation_supported
    )
    plan["model_identity_consolidation_api_enabled"] = (
        enabled(intake_expected, "MODEL_IDENTITY_CONSOLIDATION_API_ENABLED")
        and plan["model_identity_owner_api_enabled"]
        if model_consolidation_supported
        else False
    )
    plan["release_opt_in_api_contract_supported"] = release_opt_in_supported
    plan["release_opt_in_api_enabled"] = (
        enabled(intake_expected, "RELEASE_OPT_IN_API_ENABLED")
        if release_opt_in_supported
        else False
    )
    plan["release_opt_out_api_contract_supported"] = release_opt_out_supported
    plan["release_opt_out_api_enabled"] = (
        enabled(intake_expected, "RELEASE_OPT_OUT_API_ENABLED")
        if release_opt_out_supported
        else False
    )
    owner_state_commit = (
        intake_expected["RESULT_OWNER_STATE_CONTRACT_COMMIT"]
        if (
            legacy_owner_supported
            or amendment_owner_supported
            or amendment_maintainer_supported
        )
        else None
    )
    if owner_state_commit is not None and COMMIT.fullmatch(owner_state_commit) is None:
        raise RollbackValidationError(
            "RESULT_OWNER_STATE_CONTRACT_COMMIT is not a full lowercase commit"
        )
    if (
        owner_state_commit is not None
        and owner_state_commit != qualification["state_main_commit"]
    ):
        raise RollbackValidationError(
            "result owner API contract is not bound to current protected State"
        )
    plan["result_owner_state_contract_commit"] = owner_state_commit
    model_state_commit = (
        intake_expected["MODEL_IDENTITY_STATE_CONTRACT_COMMIT"]
        if (
            model_owner_supported
            or model_maintainer_supported
            or model_consolidation_supported
        )
        else None
    )
    if model_state_commit is not None and COMMIT.fullmatch(model_state_commit) is None:
        raise RollbackValidationError(
            "MODEL_IDENTITY_STATE_CONTRACT_COMMIT is not a full lowercase commit"
        )
    if (
        model_state_commit is not None
        and model_state_commit != qualification["state_main_commit"]
    ):
        raise RollbackValidationError(
            "model identity API contract is not bound to current protected State"
        )
    plan["model_identity_state_contract_commit"] = model_state_commit
    if args.require_replay_disabled and any(
        plan[name]
        for name in (
            "legacy_result_owner_api_enabled",
            "result_amendment_owner_api_enabled",
            "result_amendment_maintainer_api_enabled",
            "model_identity_owner_api_enabled",
            "model_identity_maintainer_api_enabled",
            "model_identity_consolidation_api_enabled",
            "release_opt_in_api_enabled",
            "release_opt_out_api_enabled",
            "promotion_canary_enabled",
            "replay_enabled",
            "staging_acceptance_enabled",
        )
    ):
        raise RollbackValidationError(
            "an emergency production rollback target must disable result owner APIs, "
            "promotion canary, replay, model identity APIs, and release choice APIs"
        )
    if getattr(args, "require_intake_disabled", False) and plan["intake_enabled"]:
        raise RollbackValidationError(
            "an emergency production rollback target must disable intake"
        )
    return plan


def validate_component(args: argparse.Namespace) -> None:
    if not FULL_COMMIT.fullmatch(args.expected_commit):
        raise RollbackValidationError("expected commit must be a full lowercase Git SHA")
    config = _object(args.config)
    selected = _environment(config, args.environment, f"{args.component} config")
    expected = _expected_vars(
        selected, args.expected_commit, f"{args.component} config"
    )
    if args.component == "intake":
        expected["DISPATCH_WORKFLOW_REF"] = (
            f"lean-eval-dispatch/{args.expected_commit}"
        )
        if args.require_intake_disabled:
            expected["INTAKE_ENABLED"] = "false"
            expected["INTAKE_ENABLEMENT_MODE"] = "disabled"
        if getattr(args, "require_launch_gates_disabled", False):
            if not args.require_intake_disabled:
                raise RollbackValidationError(
                    "all-false launch recovery must also require disabled intake"
                )
            expected.update(DISABLED_LAUNCH_GATE_BINDINGS)
        intake_lease_bindings = getattr(args, "intake_lease_bindings", None)
        if intake_lease_bindings is not None:
            if args.require_intake_disabled:
                raise RollbackValidationError("leased intake cannot also require disabled intake")
            lease = _lease_bindings(intake_lease_bindings)
            if lease["INTAKE_LEASE_TARGET_COMMIT"] != args.expected_commit:
                raise RollbackValidationError(
                    "intake lease does not bind the exact deployed commit"
                )
            expected.update(lease)
    elif args.require_intake_disabled:
        raise RollbackValidationError(
            "only the intake component can require a disabled binding"
        )
    version = _object(args.version)
    _validate_version(
        label=args.component,
        version=version,
        version_id=args.version_id,
        expected_bindings=expected,
    )
    if args.component == "intake":
        _validate_intake_service(config, version, args.environment)
    elif args.component == "replay":
        _validate_replay_container(config, version, args.environment)
    _validate_capabilities(args.component, config, version, args.environment)


def validate_compatible_capabilities(
    component: str, target: dict[str, Any], current: dict[str, Any]
) -> None:
    if _capability_descriptors(target, f"target {component}") != _capability_descriptors(
        current, f"current {component}"
    ):
        raise RollbackValidationError(
            f"target and current {component} capability bindings differ"
        )
    if set(_plain_bindings(target, f"target {component}")) != set(
        _plain_bindings(current, f"current {component}")
    ):
        raise RollbackValidationError(
            f"target and current {component} plain binding names differ"
        )
    if component == "replay":
        target_runtime = target.get("resources", {}).get("script_runtime")
        current_runtime = current.get("resources", {}).get("script_runtime")
        if not isinstance(target_runtime, dict) or not isinstance(current_runtime, dict):
            raise RollbackValidationError(
                "target and current replay versions lack exact runtime metadata"
            )
        target_tag = target_runtime.get("migration_tag")
        current_tag = current_runtime.get("migration_tag")
        if not isinstance(target_tag, str) or current_tag != target_tag:
            raise RollbackValidationError(
                "target and active replay migration tags differ"
            )


def container_id(value: Any, application: str) -> str:
    if not isinstance(value, list):
        raise RollbackValidationError("container application list is invalid")
    matches = [
        item.get("id")
        for item in value
        if isinstance(item, dict) and item.get("name") == application
    ]
    if len(matches) != 1 or not isinstance(matches[0], str) or not VERSION_ID.fullmatch(
        matches[0]
    ):
        raise RollbackValidationError("container application is not uniquely identified")
    return matches[0]


def validate_status(status: dict[str, Any], target_version: str) -> None:
    if not VERSION_ID.fullmatch(target_version):
        raise RollbackValidationError("target version ID is not a canonical UUID")
    expected = [{"version_id": target_version, "percentage": 100}]
    if status.get("versions") != expected:
        raise RollbackValidationError(
            f"deployment is not 100% on {target_version}: {status.get('versions')!r}"
        )


def active_version(status: dict[str, Any]) -> str:
    versions = status.get("versions")
    if not isinstance(versions, list) or len(versions) != 1:
        raise RollbackValidationError("deployment does not contain one active version")
    selected = versions[0]
    if not isinstance(selected, dict) or selected.get("percentage") != 100:
        raise RollbackValidationError("deployment is not at 100 percent")
    version_id = selected.get("version_id")
    if not isinstance(version_id, str) or not VERSION_ID.fullmatch(version_id):
        raise RollbackValidationError("deployment version ID is not a canonical UUID")
    return version_id


def launch_recovery_source(
    status: dict[str, Any],
    version: dict[str, Any],
    *,
    config: dict[str, Any] | None = None,
    expected_commit: str | None = None,
) -> dict[str, Any]:
    """Resolve one exact active intake version without depending on public health."""
    version_id = active_version(status)
    if version.get("id") != version_id:
        raise RollbackValidationError(
            "active intake deployment and version payload differ"
        )
    bindings = _plain_bindings(version, "intake")
    commit = bindings.get("DEPLOYED_COMMIT")
    if not isinstance(commit, str) or FULL_COMMIT.fullmatch(commit) is None:
        raise RollbackValidationError(
            "active intake version has no exact DEPLOYED_COMMIT"
        )
    if bindings.get("DEPLOYMENT_ENVIRONMENT") != "production":
        raise RollbackValidationError(
            "active intake version is not bound to production"
        )
    if bindings.get("DISPATCH_WORKFLOW_REF") != f"lean-eval-dispatch/{commit}":
        raise RollbackValidationError(
            "active intake version has no exact dispatch ref"
        )
    if expected_commit is not None:
        if FULL_COMMIT.fullmatch(expected_commit) is None or commit != expected_commit:
            raise RollbackValidationError(
                "active intake version differs from the expected live commit"
            )
        if config is None:
            raise RollbackValidationError(
                "expected live commit requires its exact intake config"
            )
    if config is not None:
        if expected_commit is None:
            raise RollbackValidationError(
                "intake config validation requires the expected live commit"
            )
        _validate_intake_service(config, version, "production")
        _validate_capabilities("intake", config, version, "production")

    all_false = {
        "INTAKE_ENABLED": "false",
        "INTAKE_ENABLEMENT_MODE": "disabled",
        **DISABLED_LAUNCH_GATE_BINDINGS,
    }
    needed = any(bindings.get(name) != value for name, value in all_false.items())
    if any(name.startswith("INTAKE_LEASE_") for name in bindings):
        needed = True
    return {
        "schema_version": 1,
        "version_id": version_id,
        "deployed_commit": commit,
        "needed": needed,
    }


def validate_health(
    plan: dict[str, Any],
    component: str,
    health: dict[str, Any],
    *,
    require_intake_disabled: bool = False,
) -> None:
    forbidden_maintainer_fields = {
        "RESULT_AMENDMENT_MAINTAINERS",
        "result_amendment_maintainers",
        "result_amendment_maintainer_identities",
        "MODEL_IDENTITY_MAINTAINERS",
        "model_identity_maintainers",
        "model_identity_maintainer_identities",
    }
    if forbidden_maintainer_fields & set(health):
        raise RollbackValidationError(
            "health exposes the private maintainer identity configuration"
        )
    common = {
        "status": "ok",
        "environment": plan["environment"],
        "deployed_commit": plan["expected_commit"],
    }
    expected = dict(common)
    if component == "intake":
        intake_enabled = False if require_intake_disabled else plan["intake_enabled"]
        expected.update({"intake_enabled": intake_enabled})
        if plan["intake_enablement_contract_supported"]:
            expected.update(
                {
                    "intake_configured_enabled": intake_enabled,
                    "intake_effective_enabled": intake_enabled,
                    "intake_enablement_mode": (
                        "disabled"
                        if not intake_enabled
                        else plan["intake_enablement_mode"]
                    ),
                    "intake_lease_expires_at": None,
                }
            )
        if plan["legacy_result_owner_api_contract_supported"]:
            expected["legacy_result_owner_api_enabled"] = plan[
                "legacy_result_owner_api_enabled"
            ]
        if plan["result_amendment_owner_api_contract_supported"]:
            expected["result_amendment_owner_api_enabled"] = plan[
                "result_amendment_owner_api_enabled"
            ]
        if plan["result_amendment_maintainer_api_contract_supported"]:
            expected["result_amendment_maintainer_api_enabled"] = plan[
                "result_amendment_maintainer_api_enabled"
            ]
        if plan["model_identity_owner_api_contract_supported"]:
            expected.update(
                {
                    "model_identity_owner_api_enabled": plan[
                        "model_identity_owner_api_enabled"
                    ],
                    "model_identity_write_max_subrequests": 400,
                    "model_identity_consolidation_api": "atomic_reverse_impact_v1",
                }
            )
        if plan["model_identity_maintainer_api_contract_supported"]:
            expected["model_identity_maintainer_api_enabled"] = plan[
                "model_identity_maintainer_api_enabled"
            ]
        if plan["model_identity_consolidation_api_contract_supported"]:
            expected["model_identity_consolidation_api_enabled"] = plan[
                "model_identity_consolidation_api_enabled"
            ]
        if plan["release_opt_in_api_contract_supported"]:
            expected["release_opt_in_api_enabled"] = plan[
                "release_opt_in_api_enabled"
            ]
        if plan["release_opt_out_api_contract_supported"]:
            expected["release_opt_out_api_enabled"] = plan[
                "release_opt_out_api_enabled"
            ]
        if plan["promotion_canary_contract_supported"]:
            expected.update(
                {
                    "promotion_canary_configured_enabled": plan[
                        "promotion_canary_enabled"
                    ],
                    "promotion_canary_enabled": (
                        plan["environment"] == "staging"
                        and plan["promotion_canary_enabled"]
                    ),
                }
            )
    elif require_intake_disabled:
        raise RollbackValidationError(
            "only intake health can require a disabled state"
        )
    elif component == "replay":
        expected.update(
            {
                "service": "lean-eval-replay-executor",
                "replay_enabled": plan["replay_enabled"],
                "staging_acceptance_enabled": plan["staging_acceptance_enabled"],
                "staging_memory_limit_bytes": plan["staging_memory_limit_bytes"],
                "production_memory_gate_bytes": plan[
                    "production_memory_gate_bytes"
                ],
                "reviewed_execution_profile_digest": plan[
                    "reviewed_execution_profile_digest"
                ],
                "reviewed_measurement_config_digest": plan[
                    "reviewed_measurement_config_digest"
                ],
                "reviewed_vm_image_digest": plan["reviewed_vm_image_digest"],
            }
        )
    else:
        raise RollbackValidationError(f"unsupported health component {component!r}")
    wrong = {
        key: (health.get(key), value)
        for key, value in expected.items()
        if health.get(key) != value
    }
    if wrong:
        raise RollbackValidationError(f"{component} health differs: {wrong}")


def _prior_enabled_intake(response: dict[str, Any]) -> bool:
    """Recognize the closed durable or leased intake fields of a prior version."""
    configured = response.get("intake_configured_enabled")
    effective = response.get("intake_effective_enabled")
    expiry = response.get("intake_lease_expires_at")
    if configured is not True or type(effective) is not bool:
        return False
    if response.get("intake_enabled") is not effective:
        return False
    mode = response.get("intake_enablement_mode")
    if mode == "durable":
        return effective is True and expiry is None
    return mode == "leased" and type(expiry) is int and expiry > 0


def classify_production_state_readiness(
    response: dict[str, Any],
    http_status: int,
    expected_contract: str,
    expected_schema: str,
) -> str | None:
    """Return the qualified State commit, or ``None`` for one safe retry."""
    if COMMIT.fullmatch(expected_contract) is None or DIGEST.fullmatch(
        expected_schema
    ) is None:
        raise RollbackValidationError(
            "production State readiness expectations are invalid"
        )
    if http_status == 503:
        if set(response) != {"status", "reason"} or response.get(
            "status"
        ) != "not_ready":
            raise RollbackValidationError(
                "production State readiness 503 is not a closed response"
            )
        reason = response.get("reason")
        if reason == "state_unavailable":
            return None
        if reason == "state_credential_missing":
            raise RollbackValidationError(
                "production State readiness reported state_credential_missing"
            )
        raise RollbackValidationError(
            "production State readiness 503 has an unsupported reason"
        )
    if http_status == 404:
        raise RollbackValidationError(
            "production State readiness authorization was rejected"
        )
    if http_status != 200:
        raise RollbackValidationError(
            "production State readiness returned an unexpected HTTP status"
        )
    if set(response) != PRODUCTION_STATE_READINESS_FIELDS:
        raise RollbackValidationError(
            "production State readiness proof is not a closed document"
        )
    state_commit = response.get("state_commit")
    disabled = (
        response.get("intake_configured_enabled") is False
        and response.get("intake_effective_enabled") is False
        and response.get("intake_enabled") is False
        and response.get("intake_enablement_mode") == "disabled"
        and response.get("intake_lease_expires_at") is None
    )
    exact_state = (
        response.get("status") == "state_writer_ready"
        and response.get("environment") == "production"
        and response.get("state_branch_protected") is True
        and response.get("state_contract_verified") is True
        and response.get("state_contract_commit") == expected_contract
        and response.get("state_event_schema_sha256") == expected_schema
        and isinstance(state_commit, str)
        and COMMIT.fullmatch(state_commit) is not None
    )
    if not exact_state:
        raise RollbackValidationError(
            "production State readiness proof differs from the reviewed contract"
        )
    if not disabled and _prior_enabled_intake(response):
        # An otherwise exact proof from an edge still serving the version
        # before the disabled deploy; its State commit is not accepted.
        return None
    if not disabled:
        raise RollbackValidationError(
            "production State readiness proof differs from the reviewed contract"
        )
    return state_commit


def classify_all_false_production_health(
    response: dict[str, Any],
    http_status: int,
    expected_commit: str,
) -> bool:
    """Return readiness, distinguishing one valid stale rollout from corruption."""
    if COMMIT.fullmatch(expected_commit) is None:
        raise RollbackValidationError(
            "all-false health expected commit is invalid"
        )
    if http_status != 200:
        raise RollbackValidationError(
            "all-false production health returned an unexpected HTTP status"
        )
    if set(response) != PRODUCTION_HEALTH_FIELDS:
        raise RollbackValidationError(
            "all-false production health is not a closed document"
        )
    boolean_fields = {
        "intake_configured_enabled",
        "intake_effective_enabled",
        "intake_enabled",
        "legacy_result_owner_api_enabled",
        "result_amendment_owner_api_enabled",
        "result_amendment_maintainer_api_enabled",
        "model_identity_owner_api_enabled",
        "model_identity_maintainer_api_enabled",
        "model_identity_consolidation_api_enabled",
        "release_opt_in_api_enabled",
        "release_opt_out_api_enabled",
        "promotion_canary_configured_enabled",
        "promotion_canary_enabled",
    }
    deployed_commit = response.get("deployed_commit")
    lease_expiry = response.get("intake_lease_expires_at")
    intake_configured = response.get("intake_configured_enabled")
    intake_effective = response.get("intake_effective_enabled")
    intake_mode = response.get("intake_enablement_mode")
    intake_semantics_valid = (
        (
            intake_mode == "disabled"
            and intake_configured is False
            and intake_effective is False
            and lease_expiry is None
        )
        or (
            intake_mode == "durable"
            and intake_configured is True
            and intake_effective is True
            and lease_expiry is None
        )
        or (
            intake_mode == "leased"
            and intake_configured is True
            and type(intake_effective) is bool
            and type(lease_expiry) is int
            and lease_expiry > 0
        )
    )
    if (
        response.get("status") != "ok"
        or response.get("service") != "lean-eval-submission"
        or response.get("environment") != "production"
        or not isinstance(deployed_commit, str)
        or COMMIT.fullmatch(deployed_commit) is None
        or any(type(response.get(field)) is not bool for field in boolean_fields)
        or response.get("intake_enabled") is not intake_effective
        or not intake_semantics_valid
        or response.get("model_identity_write_max_subrequests") != 400
        or response.get("model_identity_consolidation_api")
        != "atomic_reverse_impact_v1"
    ):
        raise RollbackValidationError(
            "all-false production health is malformed"
        )
    expected = {
        "deployed_commit": expected_commit,
        "intake_configured_enabled": False,
        "intake_effective_enabled": False,
        "intake_enabled": False,
        "intake_enablement_mode": "disabled",
        "intake_lease_expires_at": None,
        "legacy_result_owner_api_enabled": False,
        "result_amendment_owner_api_enabled": False,
        "result_amendment_maintainer_api_enabled": False,
        "model_identity_owner_api_enabled": False,
        "model_identity_maintainer_api_enabled": False,
        "model_identity_consolidation_api_enabled": False,
        "release_opt_in_api_enabled": False,
        "release_opt_out_api_enabled": False,
        "promotion_canary_configured_enabled": False,
        "promotion_canary_enabled": False,
    }
    return all(response.get(name) == value for name, value in expected.items())


def _descriptor_digest(version: dict[str, Any], component: str) -> str:
    raw = json.dumps(
        _capability_descriptors(version, component),
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(b"lean-eval-cloudflare-capabilities-v1\0" + raw).hexdigest()


def build_prestate(args: argparse.Namespace) -> dict[str, Any]:
    plan = _object(args.plan)
    if set(plan) != {
        "schema_version", "environment", "expected_commit", "version_ids",
        "intake_enabled", "intake_enablement_contract_supported",
        "intake_enablement_mode", "promotion_canary_enabled",
        "promotion_canary_contract_supported",
        "legacy_result_owner_api_contract_supported",
        "legacy_result_owner_api_enabled", "result_owner_state_contract_commit",
        "result_amendment_owner_api_contract_supported",
        "result_amendment_owner_api_enabled",
        "result_amendment_maintainer_api_contract_supported",
        "result_amendment_maintainer_api_enabled",
        "model_identity_owner_api_contract_supported",
        "model_identity_owner_api_enabled",
        "model_identity_maintainer_api_contract_supported",
        "model_identity_maintainer_api_enabled",
        "model_identity_consolidation_api_contract_supported",
        "model_identity_consolidation_api_enabled",
        "release_opt_in_api_contract_supported",
        "release_opt_in_api_enabled",
        "release_opt_out_api_contract_supported",
        "release_opt_out_api_enabled",
        "model_identity_state_contract_commit",
        "replay_enabled", "staging_acceptance_enabled",
        "staging_memory_limit_bytes", "production_memory_gate_bytes",
        "reviewed_execution_profile_digest",
        "reviewed_measurement_config_digest", "reviewed_vm_image_digest",
        "state_contract",
    }:
        raise RollbackValidationError("rollback plan is not a closed document")
    versions: dict[str, dict[str, Any]] = {}
    active_ids: dict[str, str] = {}
    capability_digests: dict[str, str] = {}
    for component in ("intake", "broker", "replay"):
        status = _object(getattr(args, f"{component}_status"))
        version = _object(getattr(args, f"{component}_version"))
        active = active_version(status)
        if version.get("id") != active:
            raise RollbackValidationError(
                f"original {component} version does not match active deployment"
            )
        active_ids[component] = active
        capability_digests[component] = _descriptor_digest(version, component)
        versions[component] = version

    replay_runtime = versions["replay"].get("resources", {}).get("script_runtime")
    if not isinstance(replay_runtime, dict) or not isinstance(
        replay_runtime.get("migration_tag"), str
    ):
        raise RollbackValidationError("original replay runtime has no migration tag")

    container = _object(args.container_info)
    configuration = container.get("configuration")
    disk = configuration.get("disk") if isinstance(configuration, dict) else None
    network = configuration.get("network") if isinstance(configuration, dict) else None
    ssh = configuration.get("wrangler_ssh") if isinstance(configuration, dict) else None
    vcpu = configuration.get("vcpu") if isinstance(configuration, dict) else None
    if (
        not isinstance(container.get("id"), str)
        or VERSION_ID.fullmatch(container["id"]) is None
        or not isinstance(container.get("name"), str)
        or re.fullmatch(r"[a-z0-9-]{1,128}", container["name"]) is None
        or type(container.get("version")) is not int
        or container["version"] < 1
        or type(container.get("max_instances")) is not int
        or container["max_instances"] < 1
        or not isinstance(configuration, dict)
        or not isinstance(configuration.get("image"), str)
        or re.fullmatch(
            r"registry\.cloudflare\.com/[0-9a-f]{32}/[a-z0-9-]+:[0-9a-f]{40}",
            configuration["image"],
        ) is None
        or type(vcpu) not in {int, float}
        or not math.isfinite(float(vcpu))
        or vcpu <= 0
        or type(configuration.get("memory_mib")) is not int
        or configuration["memory_mib"] < 1
        or not isinstance(disk, dict)
        or type(disk.get("size_mb")) is not int
        or disk["size_mb"] < 1
        or not isinstance(network, dict)
        or network.get("mode") != "private"
        or network.get("assign_ipv4") != "none"
        or network.get("assign_ipv6") != "none"
        or not isinstance(ssh, dict)
        or set(ssh) != {"enabled"}
        or not isinstance(ssh["enabled"], bool)
    ):
        raise RollbackValidationError("original container recovery state is malformed")
    return {
        "schema_version": 1,
        "kind": "cloudflare_rollback_prestate",
        "environment": plan["environment"],
        "rollback_expected_commit": plan["expected_commit"],
        "rollback_feature_gates": {
            "intake_enabled": plan["intake_enabled"],
            "intake_enablement_contract_supported": plan[
                "intake_enablement_contract_supported"
            ],
            "intake_enablement_mode": plan["intake_enablement_mode"],
            "legacy_result_owner_api_contract_supported": plan[
                "legacy_result_owner_api_contract_supported"
            ],
            "legacy_result_owner_api_enabled": plan[
                "legacy_result_owner_api_enabled"
            ],
            "result_amendment_owner_api_contract_supported": plan[
                "result_amendment_owner_api_contract_supported"
            ],
            "result_amendment_owner_api_enabled": plan[
                "result_amendment_owner_api_enabled"
            ],
            "result_amendment_maintainer_api_contract_supported": plan[
                "result_amendment_maintainer_api_contract_supported"
            ],
            "result_amendment_maintainer_api_enabled": plan[
                "result_amendment_maintainer_api_enabled"
            ],
            "model_identity_owner_api_contract_supported": plan[
                "model_identity_owner_api_contract_supported"
            ],
            "model_identity_owner_api_enabled": plan[
                "model_identity_owner_api_enabled"
            ],
            "model_identity_maintainer_api_contract_supported": plan[
                "model_identity_maintainer_api_contract_supported"
            ],
            "model_identity_maintainer_api_enabled": plan[
                "model_identity_maintainer_api_enabled"
            ],
            "model_identity_consolidation_api_contract_supported": plan[
                "model_identity_consolidation_api_contract_supported"
            ],
            "model_identity_consolidation_api_enabled": plan[
                "model_identity_consolidation_api_enabled"
            ],
            "release_opt_in_api_contract_supported": plan[
                "release_opt_in_api_contract_supported"
            ],
            "release_opt_in_api_enabled": plan["release_opt_in_api_enabled"],
            "release_opt_out_api_contract_supported": plan[
                "release_opt_out_api_contract_supported"
            ],
            "release_opt_out_api_enabled": plan["release_opt_out_api_enabled"],
            "promotion_canary_enabled": plan["promotion_canary_enabled"],
            "promotion_canary_contract_supported": plan[
                "promotion_canary_contract_supported"
            ],
            "replay_enabled": plan["replay_enabled"],
            "staging_acceptance_enabled": plan["staging_acceptance_enabled"],
            "result_owner_state_contract_commit": plan[
                "result_owner_state_contract_commit"
            ],
            "model_identity_state_contract_commit": plan[
                "model_identity_state_contract_commit"
            ],
        },
        "original_version_ids": active_ids,
        "original_capability_contract_sha256": capability_digests,
        "original_replay_migration_tag": replay_runtime["migration_tag"],
        "original_container": {
            "id": container["id"],
            "name": container["name"],
            "version": container["version"],
            "image": configuration["image"],
            "max_instances": container["max_instances"],
            "vcpu": vcpu,
            "memory_mib": configuration["memory_mib"],
            "disk_size_mb": disk["size_mb"],
            "network": {
                key: network.get(key)
                for key in ("mode", "assign_ipv4", "assign_ipv6")
            },
            "ssh_enabled": ssh["enabled"],
        },
        "contains_secret_values": False,
        "contains_worker_source": False,
    }


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser()
    commands = result.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan")
    plan.add_argument("--expected-commit", required=True)
    plan.add_argument("--environment", choices=("staging", "production"), required=True)
    for component in ("intake", "broker", "replay"):
        plan.add_argument(f"--{component}-config", type=pathlib.Path, required=True)
        plan.add_argument(f"--{component}-version", type=pathlib.Path, required=True)
        plan.add_argument(f"--{component}-version-id", required=True)
    plan.add_argument("--output", type=pathlib.Path, required=True)
    plan.add_argument("--require-replay-disabled", action="store_true")
    plan.add_argument("--require-intake-disabled", action="store_true")
    plan.add_argument("--require-launch-gates-disabled", action="store_true")
    plan.add_argument("--current-replay-config", type=pathlib.Path, required=True)
    plan.add_argument("--qualification", type=pathlib.Path, required=True)
    plan.add_argument("--target-root", type=pathlib.Path, required=True)
    plan.add_argument("--state-main", type=pathlib.Path)
    plan.add_argument("--state-schema", type=pathlib.Path)
    plan.add_argument("--state-comparison", type=pathlib.Path)
    plan.add_argument("--state-contract-commit", type=pathlib.Path)
    plan.add_argument("--state-live-commit", type=pathlib.Path)
    plan.add_argument("--state-contract-tree", type=pathlib.Path)
    plan.add_argument("--state-live-tree", type=pathlib.Path)

    component = commands.add_parser("component")
    component.add_argument(
        "--component", choices=("intake", "broker", "replay"), required=True
    )
    component.add_argument("--expected-commit", required=True)
    component.add_argument(
        "--environment", choices=("staging", "production"), required=True
    )
    component.add_argument("--config", type=pathlib.Path, required=True)
    component.add_argument("--version", type=pathlib.Path, required=True)
    component.add_argument("--version-id", required=True)
    component.add_argument("--require-intake-disabled", action="store_true")
    component.add_argument("--require-launch-gates-disabled", action="store_true")
    component.add_argument("--intake-lease-bindings", type=pathlib.Path)

    lease = commands.add_parser("lease-bindings")
    lease.add_argument("--bindings", type=pathlib.Path, required=True)
    lease.add_argument("--expected-commit", required=True)

    status = commands.add_parser("status")
    status.add_argument("--status", type=pathlib.Path, required=True)
    status.add_argument("--target-version", required=True)

    active = commands.add_parser("active-version")
    active.add_argument("--status", type=pathlib.Path, required=True)

    recovery_source = commands.add_parser("launch-recovery-source")
    recovery_source.add_argument("--status", type=pathlib.Path, required=True)
    recovery_source.add_argument("--version", type=pathlib.Path, required=True)
    recovery_source.add_argument("--config", type=pathlib.Path)
    recovery_source.add_argument("--expected-commit")
    recovery_source.add_argument("--output", type=pathlib.Path, required=True)

    compatible = commands.add_parser("compatible-capabilities")
    compatible.add_argument(
        "--component", choices=("intake", "broker", "replay"), required=True
    )
    compatible.add_argument("--target-version", type=pathlib.Path, required=True)
    compatible.add_argument("--current-version", type=pathlib.Path, required=True)

    container = commands.add_parser("container-id")
    container.add_argument("--list", type=pathlib.Path, required=True)
    container.add_argument("--application", required=True)

    health = commands.add_parser("health")
    health.add_argument("--plan", type=pathlib.Path, required=True)
    health.add_argument("--component", choices=("intake", "replay"), required=True)
    health.add_argument("--health", type=pathlib.Path, required=True)
    health.add_argument("--require-intake-disabled", action="store_true")

    state_readiness = commands.add_parser("production-state-readiness")
    state_readiness.add_argument("--response", type=pathlib.Path, required=True)
    state_readiness.add_argument("--http-status", type=int, required=True)
    state_readiness.add_argument("--expected-contract")
    state_readiness.add_argument("--expected-schema")
    state_readiness.add_argument("--qualification", type=pathlib.Path)
    state_readiness.add_argument("--target-root", type=pathlib.Path)

    source_contract = commands.add_parser("select-state-contract")
    source_contract.add_argument("--qualification", type=pathlib.Path, required=True)
    source_contract.add_argument("--target-root", type=pathlib.Path, required=True)
    source_contract.add_argument("--state-main", type=pathlib.Path, required=True)
    source_contract.add_argument("--state-live-commit", type=pathlib.Path, required=True)
    source_contract.add_argument("--state-live-tree", type=pathlib.Path, required=True)

    callback_floor = commands.add_parser("evaluation-callback-floor")
    callback_floor.add_argument("--qualification", type=pathlib.Path, required=True)
    callback_floor.add_argument("--target-root", type=pathlib.Path, required=True)

    all_false_health = commands.add_parser("all-false-production-health")
    all_false_health.add_argument("--response", type=pathlib.Path, required=True)
    all_false_health.add_argument("--http-status", type=int, required=True)
    all_false_health.add_argument("--expected-commit", required=True)

    prestate = commands.add_parser("prestate")
    prestate.add_argument("--plan", type=pathlib.Path, required=True)
    for component_name in ("intake", "broker", "replay"):
        prestate.add_argument(
            f"--{component_name}-status", type=pathlib.Path, required=True
        )
        prestate.add_argument(
            f"--{component_name}-version", type=pathlib.Path, required=True
        )
    prestate.add_argument("--container-info", type=pathlib.Path, required=True)
    prestate.add_argument("--output", type=pathlib.Path, required=True)
    return result


def main() -> int:
    args = parser().parse_args()
    try:
        if args.command == "plan":
            plan = build_plan(args)
            args.output.write_text(
                json.dumps(plan, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
        elif args.command == "component":
            validate_component(args)
        elif args.command == "lease-bindings":
            validate_lease_bindings(args.bindings, args.expected_commit)
        elif args.command == "status":
            validate_status(_object(args.status), args.target_version)
        elif args.command == "active-version":
            print(active_version(_object(args.status)))
        elif args.command == "launch-recovery-source":
            source = launch_recovery_source(
                _object(args.status),
                _object(args.version),
                config=_object(args.config) if args.config is not None else None,
                expected_commit=args.expected_commit,
            )
            args.output.write_text(
                json.dumps(source, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        elif args.command == "compatible-capabilities":
            validate_compatible_capabilities(
                args.component,
                _object(args.target_version),
                _object(args.current_version),
            )
        elif args.command == "container-id":
            value = json.loads(args.list.read_text(encoding="utf-8"))
            print(container_id(value, args.application))
        elif args.command == "production-state-readiness":
            response = _object(args.response)
            expected_contract, expected_schema = args.expected_contract, args.expected_schema
            if args.qualification is not None:
                if args.target_root is None or expected_contract is not None or expected_schema is not None:
                    raise RollbackValidationError("State readiness needs either target qualification or one exact pair")
                qualification = _object(args.qualification)
                _validate_qualification_header(qualification, args.target_root)
                supported = _qualification_state_contracts(qualification)
                selected = response.get("state_contract_commit") if args.http_status == 200 else qualification["state_main_commit"]
                if not isinstance(selected, str) or selected not in supported:
                    raise RollbackValidationError("State readiness names an unsupported target contract")
                expected_contract = selected
                expected_schema = supported[selected]["event_schema_sha256"]
            elif args.target_root is not None or expected_contract is None or expected_schema is None:
                raise RollbackValidationError("State readiness needs one complete expectation")
            state_commit = classify_production_state_readiness(
                response,
                args.http_status,
                expected_contract,
                expected_schema,
            )
            if state_commit is None:
                print(
                    "production State readiness retryable: state_unavailable",
                    file=sys.stderr,
                )
                return CONVERGENCE_RETRY_EXIT
            print(state_commit)
        elif args.command == "evaluation-callback-floor":
            print(validate_evaluation_callback_floor(
                _object(args.qualification), args.target_root,
            ))
        elif args.command == "select-state-contract":
            print(select_declared_state_contract(
                _object(args.qualification), args.target_root,
                _object(args.state_main), _object(args.state_live_commit),
                _object(args.state_live_tree),
            ))
        elif args.command == "all-false-production-health":
            if not classify_all_false_production_health(
                _object(args.response),
                args.http_status,
                args.expected_commit,
            ):
                print(
                    "all-false production health retryable: stale",
                    file=sys.stderr,
                )
                return CONVERGENCE_RETRY_EXIT
        elif args.command == "prestate":
            args.output.write_text(
                json.dumps(build_prestate(args), indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        else:
            validate_health(
                _object(args.plan),
                args.component,
                _object(args.health),
                require_intake_disabled=args.require_intake_disabled,
            )
    except RollbackValidationError as error:
        print(f"rollback validation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
