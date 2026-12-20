# Model identity producer API

The submission Worker provides authenticated model-identity owner and
maintainer routes backed by protected State. The launch candidate enables the
production routes for the reviewed maintainer identity while staging remains
dark. These routes are independently gated from submission intake.

## Launch routes and authority

The owner surface is:

- `POST /api/v1/model-identities` with `{ "display_name": ... }`;
- `POST /api/v1/model-identities/<mi1_...>/aliases` with
  `{ "alias": ... }`; and
- `PUT /api/v1/model-identities/<mi1_...>/name` with
  `{ "display_name": ... }`.

The maintainer surface is
`POST /api/v1/model-identities/<mi1_...>/decisions`. Approval accepts only
`{ "decision": "approve" }`; rejection additionally requires one registered
lowercase `reason_code`. All mutations require a canonical UUIDv7
`Idempotency-Key`.

No request body can select an owner or reviewer. Owner actors come from a
signed session after the existing OAuth or verified-agent authentication lane.
Maintainer authority requires the exact `(github_id, login)` pair from the
signed session to appear in the closed environment configuration. Numeric-ID
or login drift and non-owner access fail closed as not found. Cookie-authenticated
mutations remain same-origin.

The Worker derives model and alias identifiers with the same domain-separated
hashes as State. Immutable events and operational views are committed together
with non-forced compare-and-swap updates. Reusing an idempotency key for a
different operation, alias collisions, malformed State, and ownership mismatch
fail closed.

Production and staging writes require their exact reviewed
`MODEL_IDENTITY_STATE_CONTRACT_COMMIT`. The tracked Workers retain the current
400-subrequest ceiling. That ceiling is a configuration fact, not a requirement
for a maximal-contention or persistent qualification campaign.

## Independent gates

`MODEL_IDENTITY_OWNER_API_ENABLED` and
`MODEL_IDENTITY_MAINTAINER_API_ENABLED` are independent exact-`true` launch
gates. Both require the exact environment-specific State contract. The
maintainer gate also requires a nonempty, closed `MODEL_IDENTITY_MAINTAINERS`
list. Health reports their effective booleans without exposing configured
identities.

The implemented consolidation route has a third gate,
`MODEL_IDENTITY_CONSOLIDATION_API_ENABLED`, which is effective only when the
owner gate and exact State contract are also effective. All three flags remain
`false` in tracked staging. In production, the owner and maintainer flags are
`true` and the closed maintainer list contains exactly `kim-em` / GitHub user
`477956`; the consolidation flag remains `false`. Consolidation is not part of
this launch and must not be exercised as a launch test.

## Headless maintainer sessions

An unattended operator holding the maintainer's GitHub credentials can obtain
a maintainer session without a browser. The exchange reuses the secret-gist
proof of the agent submission lane, but its tokens are single-purpose: a
submission challenge is never accepted as a session challenge, and the
reverse also fails.

1. `POST /api/v1/agent/session-challenges` with
   `{ "login": ..., "verifier_digest": ... }`, where `verifier_digest` is the
   lowercase SHA-256 hex digest of a fresh, client-held 43 to 128 character
   base64url verifier. The login must be a configured maintainer; any other
   login is answered `404`. The response carries a signed
   `maintainer_session_challenge` bound to that maintainer's exact
   `(github_id, login)` pair and the verifier digest, valid for ten minutes,
   with `gist_file` `lean-eval-maintainer-session.txt` and the exact
   `gist_content`.
2. The operator creates a secret gist containing only that file with exactly
   that content.
3. `POST /api/v1/agent/sessions` with
   `{ "challenge": ..., "gist_id": ..., "verifier": ... }`. The Worker checks
   the challenge signature, kind and expiry, the verifier against its digest,
   and that the pair is still configured. It then reads the gist anonymously
   and requires `public: false`, an owner with the bound numeric ID and login,
   and an untruncated `lean-eval-maintainer-session.txt` equal to the
   challenge. A mismatch is `401 authentication_failed`; GitHub unavailability
   remains `503`. Success returns `201` with a signed `maintainer_session`
   (`session_token`, `expires_at`, `login`) valid for ten minutes.

The session token is a Bearer user session with the same `(github_id, login)`
pair as an OAuth session, so the decision route authorizes it through the
unchanged maintainer check. The verifier means that someone who reads the
unlisted gist cannot exchange it. A challenge is not single-use: within its ten
minutes, its holder can exchange it again while the gist exists. That only
yields another ten-minute session for the same maintainer.

`AGENT_SESSION_API_ENABLED` is an exact-`true` flag that takes effect only
while the maintainer API above is effective. Every all-false recovery posture
therefore turns these routes off as well. While off, both routes answer `404`.
They do not depend on or enable submission intake, and use the same per-route
API rate limit as other agent routes. Because anyone can request a challenge
for a configured login, each exchange also spends one unit of a per-maintainer
budget before the gist read, so caller-chosen headers cannot multiply the
Worker's anonymous GitHub reads; an exhausted budget is `429 rate_limited`. Tracked staging sets the flag `false`;
tracked production sets it `true`, so a reviewed production deployment of the
tracked configuration enables it.

`scripts/maintainer_session.py` performs the whole exchange with the `gh` CLI
(which needs the `gist` scope), deletes the gist afterwards, and prints only
the session token. `scripts/model_identity_decision.py` then records one
decision with a fresh UUIDv7 `Idempotency-Key`:

```bash
export LEAN_EVAL_SESSION="$(python3 scripts/maintainer_session.py)"
python3 scripts/model_identity_decision.py mi1_<64 hex digits> approve
```

## Bounded launch smoke

The completion-plan smoke for this surface is limited to:

1. verify health reports the owner, maintainer, and consolidation gates
   disabled;
2. enable only the selected staging owner gate and prove alias and rename
   success, alias-collision denial, and non-owner denial;
3. enable only the selected staging maintainer gate with the reviewed identity
   pair and prove one decision succeeds while a non-maintainer is denied; and
4. verify the independent gate and health states, then disable the enabled gate
   and confirm the corresponding routes are dark again.

Consolidation, later-chain consolidation, component-cap stress,
maximal-contention measurement, and rollback-qualification regeneration are
not launch gates.
