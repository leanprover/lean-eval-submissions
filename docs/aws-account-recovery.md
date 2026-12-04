# AWS account recovery, December 2026

The replacement LeanEval AWS account is `191224341357`, contact
`kim+lean-eval-2026@lean-fro.org`, in organization `o-isiao3jcrd` under management
account `678349148211`. Use CLI profile `lean-eval-2026`; it assumes
`OrganizationAccountAccessRole` through `default`. The corresponding
`lean-eval-2026-process` profile exposes temporary credentials to SDKs through
the AWS CLI credential process. Do not copy credentials into repository files.

The previous account, `161072922960`, uses contact
`kim+lean-eval@lean-fro.org` and profile `lean-eval-bootstrap`. During recovery,
its production KMS key could encrypt and decrypt, but its Lambda read APIs
returned `AccessDeniedException`, including with the root login. No diagnosis
of that service restriction is assumed here. The old account and keys remain
intact.

## Replacement services

Both CloudFormation stacks are deployed in `us-east-1` from
`infrastructure/aws-key-adapter/template.yaml`:

| Resource | Staging | Production |
| --- | --- | --- |
| Stack | `lean-eval-key-adapter-staging` | `lean-eval-key-adapter-production` |
| KMS key ID | `3f8f7c90-4046-4d60-bff7-a75a0b6a88b9` | `94846470-932c-4bd8-bd27-067dba4b125f` |
| Rewrap registry | `lean-eval-archive-key-rewraps-staging` | `lean-eval-archive-key-rewraps-production` |
| Unwrap function | `lean-eval-archive-unwrap-staging:live` | `lean-eval-archive-unwrap-production:live` |

KMS keys and rewrap registries have both CloudFormation retention policies.
The function's role may read its registry, consume capabilities in its separate
one-use table, and decrypt only its environment's KMS key. It cannot write
rewrap records. Archive roles remain Encrypt-only; controller roles remain
Invoke-only. GitHub OIDC subjects remain exact repository/environment matches,
including the immutable-ID prefix for `lean-eval-releases`.

## Preserving existing archives

The pinned production audit inventory is commit
`79ad7ebf14d2c3ba9942b5a7d08edcc02c40b2c9`. It contains 782 AWS key envelopes:
343 version-1 identity envelopes and 439 version-2 file-key envelopes. Some
retained canaries use the old staging key; both old key ARNs are explicitly
allowlisted for recovery. Every key has been decrypted in process memory,
encrypted under the new production key with the identical authenticated
context, and decrypted again to verify identical key bytes. No archive payload
was read or decrypted by the migration.

Production State at `c7bd1b675c6a1bc27bc90103d8dd3da48556a53f` references
764 distinct archive locators. Comparing Git blob IDs at their original
immutable archive commits found no missing or changed sidecars relative to the
pinned audit inventory. The recovery also covers envelopes in that inventory
that do not have State locators.

The registry maps SHA-256 of each original wrapped blob to its verified new
wrapped blob, the authenticated-context digest, and exact destination KMS ARN.
The new Lambda validates and consumes the capability before consulting this
registry. It then decrypts with the new key and original context. A missing
entry uses the original blob directly, which supports newly created envelopes.
Consequently, old archive ciphertexts, sidecars, immutable commits, State
events, and Results need no rewriting. Legacy archives without AWS envelopes
continue to require their original retained age identity; this operation does
not retire that identity.

The encrypted recovery manifest is backed up with readback verification in
private versioned bucket `lean-eval-key-recovery-191224341357`, object
`production/79ad7ebf14d2c3ba9942b5a7d08edcc02c40b2c9/key-rewraps.json`.
The bucket blocks all public access. The manifest contains encrypted wrappers
and bindings, never plaintext keys or source. Operator receipts remain outside
the repository under `~/lean-eval-operator/aws-account-recovery-20261204/`.

Reproduce a new recovery manifest with `python -m scripts.rewrap_archive_keys`;
its required arguments bind the exact audit commit, expected count, source
profile and key, destination profile and key, and output. Use
`--additional-source-key` for an explicitly reviewed second source key. Resume
requires `--resume` and rechecks every existing replacement against its source.
Keep the manifest private. Read back every registry row after installation.

## Qualification and cutover

Live replacement-service checks passed for synthetic staging wrap/unwrap,
binding rejection, and capability reuse refusal. Original version-1 and
version-2 production envelopes were also unwrapped through the new production
Lambda; both returned identical key bytes and rejected reuse.

The infrastructure and registry are prepared independently of application
enablement. Changing GitHub role selectors requires the matching repository
pins from this change and its `lean-eval-releases` companion change. Keep
publication and production intake disabled through those preflights. Verify
fresh GitHub OIDC assumption, production Encrypt/decrypt-denial, and a
publication-disabled release reconstruction before enabling dependent flows.
The November 25 submission failure occurred in the archive-completion State
callback after successful archiving; AWS recovery alone does not resolve it.

Never delete the old keys or close the old account as part of cutover. Any
retirement requires a fresh inventory, complete reference coverage, durable
recovery manifests, and independent reconstruction evidence.
