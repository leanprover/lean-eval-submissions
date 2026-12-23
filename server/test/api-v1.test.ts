import { beforeEach, describe, expect, it, vi } from "vitest";
import terminalVector from "../../tests/fixtures/evaluation-terminal-v2-vector.json";

import {
  ApiDecodeError,
  assertSourcePolicy,
  decodeArchiveCompletion,
  decodeBrowserSubmission,
  decodeChallengeSubmission,
  decodeEmptyObject,
  decodeEvaluationCompletion,
  decodeIntakeSubmissionInput,
  decodeProblemRepairDecision,
  decodeResultRetractionDecision,
  decodeResultRetractionOverride,
  decodeResultCompletion,
  decodeSubmissionInput,
  readJson,
} from "../src/api-contract";
import {
  lifecycleEventId,
  makeAgentChallenge,
  makeSubmissionGrant,
  nonceDigest,
  signToken,
  verifyToken,
  type BrowserSession,
  type SubmissionGrant,
} from "../src/auth";
import { handleRequest, handleScheduled, type RuntimeEnv, type StateAccess } from "../src/app";
import { stateAppEnv, stateAppTokenReplies } from "./state-app";
import {
  buildDispatchRequest,
  buildPromotionCanaryDispatchRequest,
  clearBenchmarkFileCache,
  GitHubProvider,
} from "../src/github-provider";
import {
  GitHubStateError,
  ResultIdentityCollisionError,
  ResultOwnerStateError,
  StateEventConflictError,
  StateLineageError,
  StateUpdateOutcomeUnknownError,
  type GitHubFetch,
  type LegacyResultBackfillRequest,
  type LegacyResultClaimRequest,
  type ModelAliasAssignmentRequest,
  type ModelIdentityDecisionRequest,
  type ModelIdentityConsolidationRequest,
  type ModelIdentityRenameRequest,
  type ModelIdentityRequest,
  type ResultProblemRepairRequest,
  type ResultProblemRepairDecisionRequest,
  type ResultRetractionDecisionRequest,
  type ResultRetractionFinalizationRequest,
  type ResultRetractionOverrideRequest,
  type ResultRetractionRequest,
} from "../src/github-state";
import {
  ScheduledSubrequestBudget,
  ScheduledSubrequestBudgetError,
} from "../src/scheduled-subrequest-budget";
import {
  initialResultAmendmentView,
  requestedProblemRepairView,
  type ComparatorEvidence,
  type ResultAmendmentView,
} from "../src/result-amendment";
import {
  validateStateEvent,
  type SubmissionResultIdentityConflictedEvent,
  type WritableResultLifecycleEvent,
  type WritableStateEvent,
  type WritableSubmissionLifecycleEvent,
} from "../src/state-event";
import {
  decodeDispatchOutbox,
  decodeSubmissionView,
  latestLifecycleEventId,
  type DispatchOutbox,
  type SubmissionView,
} from "../src/submission-view";
import {
  ACTIVE_SUBMISSION_LIMIT,
  submissionIsActive,
  type IntakeClaim,
} from "../src/intake-index";

const SECRET = "test-secret-with-at-least-thirty-two-bytes";
const NOW_MS = 1_777_777_777_000;
const ENV = {
  API_RATE_LIMITER: { limit: () => Promise.resolve({ success: true }) },
  AUTH_TOKEN_SECRET: SECRET,
  DEPLOYED_COMMIT: "test-commit",
  DEPLOYMENT_ENVIRONMENT: "staging",
  DISPATCH_REPOSITORY: "leanprover/lean-eval-submissions",
  DISPATCH_WORKFLOW: "submission.yml",
  DISPATCH_WORKFLOW_REF: `lean-eval-dispatch/${"b".repeat(40)}`,
  INTAKE_ENABLED: "true",
  INTAKE_ENABLEMENT_MODE: "durable",
  LIFECYCLE_CALLBACK_TOKEN: "callback-token-with-at-least-thirty-two-bytes",
  STATE_REPOSITORY: "leanprover/state-staging",
} satisfies RuntimeEnv;
const LIFECYCLE = { waitUntil: () => undefined };
const SUBMISSION = {
  problem_id: "two_plus_two",
  problem_group: "formalization-evaluation",
  statement_revision: 2,
  declared_model: "Example Model",
  source_repository: "alice/proofs",
  source_commit: "a".repeat(40),
  source_visibility: "private",
  publication_choice: "scheduled",
  production_metadata: { web_access: false, input_tokens: 123 },
} as const;
const INTAKE_SUBMISSION = {
  schema_version: 2,
  problem_id: SUBMISSION.problem_id,
  declared_model: SUBMISSION.declared_model,
  source_repository: SUBMISSION.source_repository,
  source_commit: SUBMISSION.source_commit,
  publication_choice: SUBMISSION.publication_choice,
  production_metadata: SUBMISSION.production_metadata,
  terms_version: "lean-eval-intake-terms-v1",
  terms_accepted: true,
} as const;

const intakeBenchmarkFetch = vi.fn<typeof fetch>((input) => {
  const url = input instanceof Request ? input.url : input.toString();
  if (url.endsWith("/repos/leanprover/lean-eval/branches/main")) {
    return Promise.resolve(Response.json({
      name: "main",
      protected: true,
      commit: { sha: "b".repeat(40) },
    }));
  }
  if (url.includes("/contents/manifests/problems/two_plus_two.toml?")) {
    const manifest = [
      'id = "two_plus_two"',
      'group = "formalization-evaluation"',
      'status = "active"',
      "visible = true",
      "statement_revision = 2",
      "",
    ].join("\n");
    return Promise.resolve(Response.json({
      type: "file",
      path: "manifests/problems/two_plus_two.toml",
      encoding: "base64",
      content: btoa(manifest),
      size: new TextEncoder().encode(manifest).byteLength,
    }));
  }
  return Promise.reject(new Error(`unexpected benchmark request: ${url}`));
});

function reachableLegacyResultFetch(contents: typeof fetch): typeof fetch {
  return (input, init) => {
    const url = input instanceof Request ? input.url : input.toString();
    const expected = new Headers(init?.headers).get("x-lean-eval-expected-commit");
    if (url.endsWith("/branches/staging-results")) {
      return Promise.resolve(Response.json({
        name: "staging-results",
        protected: true,
        commit: { sha: "f".repeat(40) },
      }));
    }
    if (url.endsWith(`/compare/${expected ?? ""}...staging-results`)) {
      return Promise.resolve(Response.json({
        status: "ahead",
        base_commit: { sha: expected },
        merge_base_commit: { sha: expected },
        ahead_by: 1,
        behind_by: 0,
        total_commits: 1,
        commits: [{ sha: "f".repeat(40) }],
      }));
    }
    return contents(input, init);
  };
}

class MemoryState implements StateAccess {
  readonly events: WritableStateEvent[] = [];
  readonly views = new Map<string, SubmissionView>();
  readonly outbox = new Map<string, DispatchOutbox>();
  readonly scheduledReleases = new Set<string>();
  readonly intakeClaims = new Map<string, IntakeClaim>();
  created = true;
  head = "d".repeat(40);
  /** Commits the current head fast-forwards from, in addition to itself. */
  readonly headAncestors = new Set<string>();
  readonly legacyClaims: LegacyResultClaimRequest[] = [];
  readonly legacyBackfills: LegacyResultBackfillRequest[] = [];
  readonly problemRepairRequests: ResultProblemRepairRequest[] = [];
  readonly problemRepairDecisions: ResultProblemRepairDecisionRequest[] = [];
  readonly retractionRequests: ResultRetractionRequest[] = [];
  readonly retractionDecisions: ResultRetractionDecisionRequest[] = [];
  readonly retractionOverrides: ResultRetractionOverrideRequest[] = [];
  readonly retractionFinalizations: ResultRetractionFinalizationRequest[] = [];
  readonly modelIdentityRequests: ModelIdentityRequest[] = [];
  readonly modelIdentityDecisions: ModelIdentityDecisionRequest[] = [];
  readonly modelAliasAssignments: ModelAliasAssignmentRequest[] = [];
  readonly modelIdentityRenames: ModelIdentityRenameRequest[] = [];
  readonly modelIdentityConsolidations: ModelIdentityConsolidationRequest[] = [];
  maintainerAmendment: ResultAmendmentView | null = null;
  contractAssertions = 0;

  assertResultOwnerContract(): Promise<string> {
    this.contractAssertions += 1;
    return Promise.resolve("f".repeat(40));
  }

  readResultAmendmentForMaintainer(): Promise<ResultAmendmentView> {
    if (this.maintainerAmendment === null) {
      return Promise.reject(new ResultOwnerStateError(404, "result amendment was not found"));
    }
    return Promise.resolve(this.maintainerAmendment);
  }

  appendEvent(event: WritableStateEvent): Promise<{ created: boolean }> {
    this.events.push(event);
    return Promise.resolve({ created: this.created });
  }

  appendEventDescendingFrom(
    event: WritableStateEvent,
    boundCommit: string,
  ): Promise<{ commit: string; created: boolean }> {
    const existing = this.events.find((candidate) => candidate.event_id === event.event_id);
    if (existing !== undefined) {
      if (JSON.stringify(existing) !== JSON.stringify(event)) {
        throw new StateEventConflictError(event.event_id);
      }
      return Promise.resolve({ commit: this.head, created: false });
    }
    if (boundCommit !== this.head && !this.headAncestors.has(boundCommit)) {
      throw new StateLineageError();
    }
    validateStateEvent(event);
    this.events.push(event);
    this.headAncestors.add(this.head);
    this.head = "e".repeat(40);
    return Promise.resolve({ commit: this.head, created: true });
  }

  appendSubmissionLifecycle(
    events: readonly WritableSubmissionLifecycleEvent[],
    expectedLifecycleEventId: string,
    nextView: SubmissionView,
  ): Promise<{ created: boolean; view: SubmissionView }> {
    events.forEach((event) => validateStateEvent(event));
    const current = this.views.get(nextView.submission_id);
    if (!current || latestLifecycleEventId(current) !== expectedLifecycleEventId) {
      throw new Error("lifecycle conflict");
    }
    const decoded = decodeSubmissionView(nextView);
    this.events.push(...events);
    this.views.set(decoded.submission_id, decoded);
    return Promise.resolve({ created: true, view: decoded });
  }

  recordAcceptedResult(
    events: readonly WritableResultLifecycleEvent[],
    expectedLifecycleEventId: string,
    nextView: SubmissionView,
  ): Promise<{ created: boolean; view: SubmissionView }> {
    events.forEach((event) => validateStateEvent(event));
    const current = this.views.get(nextView.submission_id);
    if (!current || latestLifecycleEventId(current) !== expectedLifecycleEventId) {
      throw new Error("result lifecycle conflict");
    }
    const decoded = decodeSubmissionView(nextView);
    this.events.push(...events);
    this.views.set(decoded.submission_id, decoded);
    return Promise.resolve({ created: true, view: decoded });
  }

  recordResultIdentityConflict(
    event: SubmissionResultIdentityConflictedEvent,
    expectedLifecycleEventId: string,
    nextView: SubmissionView,
  ): Promise<{ created: boolean; view: SubmissionView }> {
    validateStateEvent(event);
    const current = this.views.get(nextView.submission_id);
    if (
      current?.schema_version === 3 &&
      current.result_disposition.event_id === event.event_id
    ) {
      if (JSON.stringify(current) !== JSON.stringify(nextView)) {
        throw new StateEventConflictError(event.event_id);
      }
      return Promise.resolve({ created: false, view: current });
    }
    if (!current || latestLifecycleEventId(current) !== expectedLifecycleEventId) {
      throw new Error("result identity conflict lifecycle conflict");
    }
    const decoded = decodeSubmissionView(nextView);
    this.events.push(event);
    this.views.set(decoded.submission_id, decoded);
    return Promise.resolve({ created: true, view: decoded });
  }

  acceptSubmission(
    events: readonly WritableStateEvent[],
    view: SubmissionView,
    outbox: DispatchOutbox,
    claim?: IntakeClaim,
  ): Promise<
    | { created: true; status: "accepted"; view: SubmissionView }
    | { created: false; status: "duplicate"; view: SubmissionView }
    | { created: false; status: "limited"; activeSubmissionIds: readonly string[] }
  > {
    events.forEach((event) => validateStateEvent(event));
    const decodedView = decodeSubmissionView(view);
    const decodedOutbox = decodeDispatchOutbox(outbox);
    if (decodedView.submission_id !== decodedOutbox.submission_id) {
      throw new TypeError("submission acceptance identities disagree");
    }
    if (claim !== undefined) {
      const priorClaim = this.intakeClaims.get(claim.claim_id);
      if (priorClaim !== undefined) {
        const prior = this.views.get(priorClaim.submission_id);
        if (prior === undefined) throw new Error("intake claim has no submission view");
        return Promise.resolve({ created: false, status: "duplicate", view: prior });
      }
      const nowMilliseconds = Date.parse(decodedView.accepted_at);
      const activeSubmissionIds = [...this.intakeClaims.values()]
        .filter((candidate) => candidate.owner_login === claim.owner_login)
        .map((candidate) => this.views.get(candidate.submission_id))
        .filter((candidate): candidate is SubmissionView =>
          candidate !== undefined && submissionIsActive(candidate, nowMilliseconds))
        .map((candidate) => candidate.submission_id)
        .sort();
      if (activeSubmissionIds.length >= ACTIVE_SUBMISSION_LIMIT) {
        return Promise.resolve({
          created: false,
          status: "limited",
          activeSubmissionIds,
        });
      }
      this.intakeClaims.set(claim.claim_id, claim);
    }
    const existing = this.views.get(view.submission_id);
    if (existing !== undefined) return Promise.resolve({ created: false, status: "duplicate", view: existing });
    this.events.push(...events);
    this.views.set(decodedView.submission_id, decodedView);
    this.outbox.set(decodedOutbox.submission_id, decodedOutbox);
    return this.created
      ? Promise.resolve({ created: true, status: "accepted", view: decodedView })
      : Promise.resolve({ created: false, status: "duplicate", view: decodedView });
  }

  readSubmission(submissionId: string): Promise<SubmissionView | null> {
    return Promise.resolve(this.views.get(submissionId) ?? null);
  }

  appendSubmissionMutation(
    event: WritableStateEvent,
    expectedMutationEventId: string,
    nextView: SubmissionView,
  ): Promise<{ created: boolean; view: SubmissionView }> {
    const current = this.views.get(nextView.submission_id);
    if (current?.mutation_event_id !== expectedMutationEventId) throw new Error("mutation conflict");
    this.events.push(event);
    this.views.set(nextView.submission_id, nextView);
    return Promise.resolve({ created: true, view: nextView });
  }

  appendPublicationOptIn(
    event: WritableStateEvent,
    releaseIdentity: Readonly<{ eventId: string; occurredAt: string }>,
    ownerLogin: string,
  ): Promise<{
    created: boolean;
    releaseScheduled: boolean;
    view: SubmissionView;
  }> {
    validateStateEvent(event);
    const current = this.views.get(event.subject_id);
    if (current?.owner_login !== ownerLogin) throw new Error("publication opt-in conflict");
    if (current.publication_choice === "scheduled") {
      if (
        current.result_id !== null &&
        current.submission.problem_group !== "open-conjectures" &&
        !this.scheduledReleases.has(current.result_id)
      ) {
        throw new StateEventConflictError(current.result_id);
      }
      return Promise.resolve({
        created: false,
        releaseScheduled: current.result_id !== null &&
          current.submission.problem_group !== "open-conjectures",
        view: current,
      });
    }
    const nextView = decodeSubmissionView({
      ...current,
      mutation_event_id: event.event_id,
      publication_event_id: event.event_id,
      submission: { ...current.submission, publication_choice: "scheduled" },
      publication_choice: "scheduled",
    });
    this.events.push(event);
    let releaseScheduled = false;
    if (
      current.schema_version === 2 &&
      current.result_id !== null &&
      current.evaluation.status === "accepted" &&
      current.submission.problem_group !== "open-conjectures"
    ) {
      const release: WritableStateEvent = {
        schema_version: 1,
        event_id: releaseIdentity.eventId,
        event_type: "release.scheduled",
        occurred_at: releaseIdentity.occurredAt,
        subject_id: current.result_id,
        causation_event_id: event.event_id,
        actor: { kind: "system" },
        payload: {
          result_id: current.result_id,
          release_at: "2026-03-31T12:34:56.789Z",
        },
      };
      validateStateEvent(release);
      this.events.push(release);
      this.scheduledReleases.add(current.result_id);
      releaseScheduled = true;
    }
    this.views.set(event.subject_id, nextView);
    return Promise.resolve({ created: true, releaseScheduled, view: nextView });
  }

  updateDispatch(
    nextView: SubmissionView,
    expectedAttempts: number,
    nextOutbox: DispatchOutbox | null,
  ): Promise<{ view: SubmissionView }> {
    const current = this.views.get(nextView.submission_id);
    if (current?.dispatch.attempts !== expectedAttempts) throw new Error("dispatch conflict");
    this.views.set(nextView.submission_id, nextView);
    if (nextOutbox === null) this.outbox.delete(nextView.submission_id);
    else this.outbox.set(nextOutbox.submission_id, nextOutbox);
    return Promise.resolve({ view: nextView });
  }

  listDispatchOutbox(shard: string, scanOffset: number, scanLimit: number): Promise<readonly DispatchOutbox[]> {
    const entries = [...this.outbox.values()]
      .filter((entry) => entry.submission_id.replaceAll("-", "").endsWith(shard))
      .sort((left, right) => left.submission_id.localeCompare(right.submission_id));
    const start = entries.length === 0 ? 0 : scanOffset % entries.length;
    return Promise.resolve(entries.length <= scanLimit
      ? entries
      : [...entries.slice(start, start + scanLimit), ...entries.slice(0, Math.max(0, start + scanLimit - entries.length))]);
  }

  provePromotionCanaryContention(event: WritableStateEvent): Promise<{
    proofRecorded: boolean;
    idempotent: boolean;
    created: boolean;
  }> {
    validateStateEvent(event);
    const existing = this.events.find((candidate) => candidate.event_id === event.event_id);
    if (existing === undefined) this.events.push(event);
    return Promise.resolve({
      proofRecorded: true,
      idempotent: existing !== undefined,
      created: existing === undefined,
    });
  }

  claimLegacyResult(request: LegacyResultClaimRequest): Promise<{
    created: boolean;
    resultId: string;
    authorityEventId: string;
  }> {
    this.legacyClaims.push(request);
    return Promise.resolve({
      created: this.created,
      resultId: request.verified.resultId,
      authorityEventId: request.eventId,
    });
  }

  backfillLegacyResultMetadata(request: LegacyResultBackfillRequest): Promise<{
    created: boolean;
    resultId: string;
    mutationEventId: string;
  }> {
    this.legacyBackfills.push(request);
    return Promise.resolve({
      created: this.created,
      resultId: request.resultId,
      mutationEventId: request.eventId,
    });
  }

  requestResultRetraction(request: ResultRetractionRequest): Promise<{
    created: boolean;
    resultId: string;
    mutationEventId: string;
    retractionRevision: number;
  }> {
    this.retractionRequests.push(request);
    return Promise.resolve({
      created: this.created,
      resultId: request.resultId,
      mutationEventId: request.eventId,
      retractionRevision: 1,
    });
  }

  requestResultProblemRepair(request: ResultProblemRepairRequest): Promise<{
    created: boolean;
    resultId: string;
    mutationEventId: string;
    repairRevision: number;
  }> {
    this.problemRepairRequests.push(request);
    return Promise.resolve({
      created: this.created,
      resultId: request.resultId,
      mutationEventId: request.eventId,
      repairRevision: 1,
    });
  }

  decideResultProblemRepair(request: ResultProblemRepairDecisionRequest): Promise<{
    created: boolean;
    resultId: string;
    mutationEventId: string;
    repairRevision: number;
  }> {
    this.problemRepairDecisions.push(request);
    return Promise.resolve({
      created: this.created,
      resultId: request.resultId,
      mutationEventId: request.eventId,
      repairRevision: 1,
    });
  }

  decideResultRetraction(request: ResultRetractionDecisionRequest): Promise<{
    created: boolean;
    resultId: string;
    mutationEventId: string;
    retractionRevision: number;
  }> {
    this.retractionDecisions.push(request);
    return Promise.resolve({
      created: this.created,
      resultId: request.resultId,
      mutationEventId: request.eventId,
      retractionRevision: 1,
    });
  }

  overrideResultRetraction(request: ResultRetractionOverrideRequest): Promise<{
    created: boolean;
    resultId: string;
    mutationEventId: string;
    retractionRevision: number;
  }> {
    this.retractionOverrides.push(request);
    return Promise.resolve({
      created: this.created,
      resultId: request.resultId,
      mutationEventId: request.eventId,
      retractionRevision: 1,
    });
  }

  finalizeResultRetraction(request: ResultRetractionFinalizationRequest): Promise<{
    created: boolean;
    resultId: string;
    mutationEventId: string;
    releaseDisposition: "not_published";
  }> {
    this.retractionFinalizations.push(request);
    return Promise.resolve({
      created: this.created,
      resultId: request.resultId,
      mutationEventId: request.eventId,
      releaseDisposition: "not_published",
    });
  }

  requestModelIdentity(request: ModelIdentityRequest): Promise<{ created: boolean; modelId: string }> {
    this.modelIdentityRequests.push(request);
    return Promise.resolve({ created: this.created, modelId: `mi1_${"a".repeat(64)}` });
  }

  decideModelIdentity(request: ModelIdentityDecisionRequest): Promise<{
    created: boolean; modelId: string; status: "approved" | "rejected";
  }> {
    this.modelIdentityDecisions.push(request);
    return Promise.resolve({ created: this.created, modelId: request.modelId, status: request.decision === "approve" ? "approved" : "rejected" });
  }

  assignModelAlias(request: ModelAliasAssignmentRequest): Promise<{
    created: boolean; modelId: string; aliasKey: string;
  }> {
    this.modelAliasAssignments.push(request);
    return Promise.resolve({ created: this.created, modelId: request.modelId, aliasKey: `ma1_${"b".repeat(64)}` });
  }

  renameModelIdentity(request: ModelIdentityRenameRequest): Promise<{ created: boolean; modelId: string }> {
    this.modelIdentityRenames.push(request);
    return Promise.resolve({ created: this.created, modelId: request.modelId });
  }

  consolidateModelIdentity(request: ModelIdentityConsolidationRequest): Promise<{
    created: boolean; modelId: string; targetModelId: string;
  }> {
    this.modelIdentityConsolidations.push(request);
    return Promise.resolve({
      created: this.created,
      modelId: request.modelId,
      targetModelId: request.targetModelId,
    });
  }

}

function jsonRequest(path: string, body: unknown): Request {
  return new Request(`https://submit.test${path}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
}

function pendingView(
  submissionId: string,
  acceptedAt: string,
  attempts = 0,
  status: "failed" | "pending" | "succeeded" = "pending",
): SubmissionView {
  const metadataEventId = "019debcf-cb48-7000-8000-000000000002";
  return {
    schema_version: 1,
    submission_id: submissionId,
    owner_login: "alice",
    received_event_id: submissionId,
    mutation_event_id: metadataEventId,
    metadata_event_id: metadataEventId,
    publication_event_id: null,
    accepted_at: acceptedAt,
    submission: SUBMISSION,
    production_metadata: SUBMISSION.production_metadata,
    publication_choice: "scheduled",
    archive: { status: "pending" },
    evaluation: { status: "pending" },
    result_id: null,
    dispatch: {
      status,
      attempts,
      requested_at: acceptedAt,
      updated_at: acceptedAt,
      workflow_ref: `lean-eval-dispatch/${"b".repeat(40)}`,
      last_error_code: status === "failed" ? "dispatch_provider_unavailable" : null,
    },
  };
}

function acceptedView(submissionId: string): SubmissionView {
  const base = pendingView(submissionId, "2026-01-30T00:00:00.000Z", 1, "succeeded");
  return {
    ...base,
    schema_version: 2,
    archive: {
      status: "completed",
      event_id: "019c0a80-1000-7000-8000-000000000001",
      occurred_at: "2026-01-30T01:00:00.000Z",
      archive_repository: "leanprover/lean-eval-audit",
      archive_commit: "d".repeat(40),
      archive_path: `archives/${submissionId.replaceAll("-", "").slice(0, 2)}/${submissionId}.tar.age`,
      archive_ciphertext_sha256: "e".repeat(64),
      encrypted: true,
    },
    evaluation: {
      status: "accepted",
      event_id: "019c0da3-6b80-7000-8000-000000000002",
      occurred_at: "2026-01-31T12:34:56.789Z",
      attempt: 1,
      benchmark_repository: "leanprover/lean-eval",
      benchmark_commit: "c".repeat(40),
      toolchain: "leanprover/lean4:v4.32.0",
      evaluator_version: "b".repeat(40),
    },
    result_id: null,
    result_event_id: null,
  };
}

async function digest(value: string): Promise<string> {
  const bytes = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value)));
  return [...bytes].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

describe("strict API contract", () => {
  it("rejects extra fields, policy mismatches, and oversized bodies", async () => {
    expect(() => decodeSubmissionInput({ ...SUBMISSION, surprise: true })).toThrow(ApiDecodeError);
    expect(() => decodeSubmissionInput({ ...SUBMISSION, declared_model: "é".repeat(129) })).toThrow(/UTF-8 bytes/);
    expect(() => decodeSubmissionInput({ ...SUBMISSION, declared_model: "x".repeat(256) })).not.toThrow();
    const historicalOpenConjecture = {
      ...SUBMISSION,
      problem_group: "open-conjectures",
      source_visibility: "public",
    };
    expect(() => decodeSubmissionInput(historicalOpenConjecture)).not.toThrow();
    expect(() => decodeIntakeSubmissionInput(historicalOpenConjecture)).toThrow(/fields/u);
    expect(() => decodeBrowserSubmission({
      grant: "signed-grant",
      submission: historicalOpenConjecture,
    })).toThrow(/fields/u);
    expect(() => decodeChallengeSubmission({
      challenge: "signed-challenge",
      submission: historicalOpenConjecture,
    })).toThrow(/fields/u);
    const intake = {
      schema_version: 2,
      problem_id: SUBMISSION.problem_id,
      declared_model: SUBMISSION.declared_model,
      source_repository: SUBMISSION.source_repository,
      source_commit: SUBMISSION.source_commit,
      publication_choice: SUBMISSION.publication_choice,
      production_metadata: SUBMISSION.production_metadata,
      terms_version: "lean-eval-intake-terms-v1",
      terms_accepted: true,
    };
    expect(() => decodeIntakeSubmissionInput(intake)).not.toThrow();
    expect(() => decodeIntakeSubmissionInput({ ...intake, terms_accepted: false })).toThrow(/terms/u);
    expect(() => assertSourcePolicy("withheld", false)).toThrow(/public_source_cannot_be_withheld/u);
    expect(() => assertSourcePolicy("scheduled", false)).not.toThrow();
    expect(() => assertSourcePolicy("withheld", true)).not.toThrow();
    const request = new Request("https://submit.test/api/v1/test", {
      method: "POST",
      headers: { "content-type": "application/json", "content-length": "999999" },
      body: "{}",
    });
    await expect(readJson(request)).rejects.toThrow(/too large/);
  });

  it("resolves only server-authoritative catalog entries open for intake", async () => {
    const resolve = async (group: string, status: string, visible: boolean) => {
      const fetcher = vi.fn<typeof fetch>((input, init) => {
        const url = input instanceof Request ? input.url : input.toString();
        if (url.endsWith("/repos/leanprover/lean-eval/branches/main")) {
          return Promise.resolve(Response.json({
            name: "main",
            protected: true,
            commit: { sha: "b".repeat(40) },
          }));
        }
        expect(new Headers(init?.headers).get("x-lean-eval-expected-commit")).toBe("b".repeat(40));
        const manifest = [
          'id = "two_plus_two"',
          `group = "${group}"`,
          `status = "${status}"`,
          `visible = ${String(visible)}`,
          "statement_revision = 2",
          "",
          "[[status_history]]",
          'status = "archived"',
          'effective_date = "2026-01-01"',
          'reason = "regression fixture: nested status is not the current root status"',
          "",
        ].join("\n");
        return Promise.resolve(Response.json({
          type: "file",
          path: "manifests/problems/two_plus_two.toml",
          encoding: "base64",
          content: btoa(manifest),
          size: new TextEncoder().encode(manifest).byteLength,
        }));
      });
      const provider = new GitHubProvider(
        undefined, undefined, undefined, undefined, undefined, undefined, fetcher,
      );
      return provider.resolveIntakeProblem("two_plus_two");
    };

    for (const group of ["formalization-evaluation", "software-verification"] as const) {
      for (const status of ["draft", "active"] as const) {
        await expect(resolve(group, status, true)).resolves.toEqual({
          problemId: "two_plus_two",
          problemGroup: group,
          statementRevision: 2,
          benchmarkCommit: "b".repeat(40),
        });
      }
    }
    for (const [group, status, visible] of [
      ["formalization-evaluation", "archived", true],
      ["software-verification", "archived", true],
      ["formalization-evaluation", "draft", false],
      ["software-verification", "draft", false],
      ["formalization-evaluation", "active", false],
      ["software-verification", "active", false],
      ["formalization-evaluation", "disabled", true],
      ["software-verification", "disabled", true],
      ["open-conjectures", "draft", true],
      ["open-conjectures", "active", true],
      ["open-problems", "draft", true],
      ["unknown", "draft", true],
    ] as const) {
      await expect(resolve(group, status, visible)).rejects.toMatchObject({
        status: 409,
        message: "GitHub provider 409: problem_not_open_for_submission",
      });
    }
  });

  it("strictly separates maintainer decision shapes and rejects smuggled fields", () => {
    expect(() => decodeProblemRepairDecision({
      decision: "apply",
      results_commit: "a".repeat(40),
      reason_code: "smuggled",
    })).toThrow(ApiDecodeError);
    expect(() => decodeProblemRepairDecision({
      decision: "reject",
      reason_code: "insufficient_comparator_evidence",
      results_commit: "a".repeat(40),
    })).toThrow(ApiDecodeError);
    expect(() => decodeProblemRepairDecision({
      decision: "apply",
      results_commit: "A".repeat(40),
    })).toThrow(ApiDecodeError);
    expect(() => decodeResultRetractionDecision({
      decision: "approve",
      reason_code: "owner_request_verified",
      reviewer_login: "forged",
    })).toThrow(ApiDecodeError);
    expect(() => decodeResultRetractionOverride({
      reason_code: "owner_account_unavailable",
      owner_login: "forged",
    })).toThrow(ApiDecodeError);
    expect(() => decodeEmptyObject({ event_id: "forged" }, "terminal retraction request")).toThrow(
      ApiDecodeError,
    );
  });

  it("signs purpose-bound expiring tokens and rejects tampering", async () => {
    const grant = makeSubmissionGrant("alice", Math.floor(NOW_MS / 1000));
    const token = await signToken(SECRET, grant);
    await expect(
      verifyToken<SubmissionGrant>(SECRET, token, "submission_grant", Math.floor(NOW_MS / 1000)),
    ).resolves.toEqual(grant);
    await expect(
      verifyToken<SubmissionGrant>(SECRET, token.replace("v1.", "v1.A"), "submission_grant", Math.floor(NOW_MS / 1000)),
    ).rejects.toThrow(/signature/);
    await expect(
      verifyToken<SubmissionGrant>(SECRET, token, "submission_grant", grant.expires_at),
    ).rejects.toThrow(/expired/);
    const malformedIdentity: BrowserSession = {
      kind: "browser_session",
      login: "Alice",
      github_id: 0,
      issued_at: Math.floor(NOW_MS / 1000),
      expires_at: Math.floor(NOW_MS / 1000) + 60,
    };
    await expect(
      verifyToken<BrowserSession>(
        SECRET,
        await signToken(SECRET, malformedIdentity),
        "browser_session",
        Math.floor(NOW_MS / 1000),
      ),
    ).rejects.toThrow(/login|identity/);
  });

  it("builds an exact-ref dispatch carrying the UUID archive contract", async () => {
    const request = buildDispatchRequest(
      "leanprover/lean-eval-submissions",
      "submission.yml",
      `lean-eval-dispatch/${"b".repeat(40)}`,
      "019debcf-cb48-7000-8000-000000000001",
      "alice",
      "staging",
      SUBMISSION,
    );
    const body = await request.json<{ ref: string; inputs: Record<string, string> }>();
    expect(body.ref).toBe(`lean-eval-dispatch/${"b".repeat(40)}`);
    expect(body.inputs).toMatchObject({
      submission_id: "019debcf-cb48-7000-8000-000000000001",
      source_commit: "a".repeat(40),
      archive_locator_required: "true",
      archive_sidecar_schema: "3",
      archive_state_callback_required: "true",
      callback_environment: "staging",
      workflow_commit: "b".repeat(40),
    });
    expect(() => buildDispatchRequest("leanprover/x", "submission.yml", "main", body.inputs.submission_id ?? "", "alice", "staging", SUBMISSION)).toThrow(/immutable/);
  });

  it("strictly decodes the verified archive completion contract", () => {
    const submissionId = "019debcf-cb48-7000-8000-000000000001";
    const completion = {
      schema_version: 1,
      occurred_at: "2026-05-02T03:04:05.000Z",
      locator: {
        schema_version: 1,
        submission_id: submissionId,
        archive_repository: "leanprover/lean-eval-audit",
        archive_commit: "a".repeat(40),
        archive_path: `archives/01/${submissionId}.tar.age`,
        archive_ciphertext_sha256: "b".repeat(64),
        encrypted: true,
      },
    };
    expect(decodeArchiveCompletion(completion)).toEqual(completion);
    expect(() => decodeArchiveCompletion({ ...completion, surprise: true })).toThrow(/unknown/);
    expect(() => decodeArchiveCompletion({
      ...completion,
      locator: { ...completion.locator, archive_path: `archives/ff/${submissionId}.tar.age` },
    })).toThrow(/path/);
  });

  it("requires an explicit ordered terminal time only for v2 evaluation callbacks", () => {
    const value = terminalVector.completion;
    expect(decodeEvaluationCompletion(value)).toEqual(value);
    for (const completed_at of [value.occurred_at, "bad", "2026-01-29T00:00:00.000Z"]) {
      expect(() => decodeEvaluationCompletion({ ...value, completed_at })).toThrow(/terminal/);
    }
    const legacy = Object.fromEntries(Object.entries(value).filter(([key]) => key !== "completed_at"));
    expect(() => decodeEvaluationCompletion({ ...legacy, schema_version: 2 })).toThrow(/missing/);
    expect(() => decodeEvaluationCompletion({ ...value, schema_version: 1 })).toThrow(/unknown/);
    expect(decodeEvaluationCompletion({ ...legacy, schema_version: 1 }).schema_version).toBe(1);
  });

  it("strictly decodes a result receipt", () => {
    const completion = {
      schema_version: 1,
      submission_id: "019debcf-cb48-7000-8000-000000000001",
      occurred_at: "2026-02-01T00:00:00.000Z",
      result_id: `r2_${"a".repeat(64)}`,
      problem_id: "two_plus_two",
      statement_revision: 2,
      result_repository: "leanprover/lean-eval-submissions",
      result_branch: "staging-results",
      result_commit: "b".repeat(40),
      result_path: "results/alice.json",
      result_tree_digest: "c".repeat(64),
    } as const;
    expect(decodeResultCompletion(completion)).toEqual(completion);
    expect(() => decodeResultCompletion({ ...completion, result_path: "results/../alice.json" }))
      .toThrow(/path/);
    expect(() => decodeResultCompletion({ ...completion, result_branch: "main-copy" }))
      .toThrow(/pins/);
  });

  it("records authenticated archive completion while public intake is disabled", async () => {
    const state = new MemoryState();
    const submissionId = "019debcf-cb48-7000-8000-000000000001";
    state.views.set(submissionId, pendingView(
      submissionId,
      "2026-05-01T00:00:00.000Z",
      1,
      "succeeded",
    ));
    const completion = {
      schema_version: 1,
      occurred_at: "2026-05-02T03:04:05.000Z",
      locator: {
        schema_version: 1,
        submission_id: submissionId,
        archive_repository: "leanprover/lean-eval-audit",
        archive_commit: "a".repeat(40),
        archive_path: `archives/01/${submissionId}.tar.age`,
        archive_ciphertext_sha256: "b".repeat(64),
        encrypted: true,
      },
    };
    const request = jsonRequest("/internal/v1/archive-completed", completion);
    request.headers.set("authorization", `Bearer ${ENV.LIFECYCLE_CALLBACK_TOKEN}`);
    const response = await handleRequest(
      request,
      { ...ENV, INTAKE_ENABLED: "false" },
      LIFECYCLE,
      { state },
    );
    expect(response.status).toBe(201);
    const event = state.events.at(-1);
    expect(event).toMatchObject({
      event_type: "archive.completed",
      subject_id: submissionId,
      causation_event_id: submissionId,
      actor: { kind: "system" },
      payload: {
        archive_repository: completion.locator.archive_repository,
        archive_commit: completion.locator.archive_commit,
        archive_path: completion.locator.archive_path,
        archive_ciphertext_sha256: completion.locator.archive_ciphertext_sha256,
        encrypted: true,
      },
    });
    expect(event?.event_id).toBe(await lifecycleEventId(
      "archive.completed",
      submissionId,
      completion.occurred_at,
    ));
    expect(state.views.get(submissionId)).toMatchObject({
      schema_version: 2,
      archive: {
        status: "completed",
        event_id: event?.event_id,
        occurred_at: completion.occurred_at,
        archive_commit: completion.locator.archive_commit,
      },
      evaluation: { status: "pending" },
    });
    const retryRequest = jsonRequest("/internal/v1/archive-completed", completion);
    retryRequest.headers.set("authorization", `Bearer ${ENV.LIFECYCLE_CALLBACK_TOKEN}`);
    const retry = await handleRequest(
      retryRequest,
      { ...ENV, INTAKE_ENABLED: "false" },
      LIFECYCLE,
      { state },
    );
    expect(retry.status).toBe(200);
    expect(state.events).toHaveLength(1);
    const evaluationCompletion = {
      schema_version: 1,
      submission_id: submissionId,
      attempt: 1,
      occurred_at: "2026-05-02T03:04:05.001Z",
      benchmark_repository: "leanprover/lean-eval",
      benchmark_commit: "c".repeat(40),
      toolchain: "leanprover/lean4:v4.32.0",
      outcome: { status: "rejected", reason_code: "proof_rejected" },
    };
    const evaluationRequest = jsonRequest("/internal/v1/evaluation-completed", evaluationCompletion);
    evaluationRequest.headers.set("authorization", `Bearer ${ENV.LIFECYCLE_CALLBACK_TOKEN}`);
    const evaluationResponse = await handleRequest(
      evaluationRequest,
      { ...ENV, INTAKE_ENABLED: "false" },
      LIFECYCLE,
      { state },
    );
    expect(evaluationResponse.status).toBe(201);
    expect(state.events.slice(-2).map((item) => item.event_type)).toEqual([
      "evaluation.started", "evaluation.rejected",
    ]);
    // Frozen pre-v2 lifecycle identity, independently derived from the legacy contract.
    expect(state.events.at(-1)?.event_id).toBe("019de6a4-ac8a-7449-9795-4d5cfe8c7a9e");
    expect(state.views.get(submissionId)).toMatchObject({
      schema_version: 2,
      evaluation: {
        status: "rejected",
        attempt: 1,
        reason_code: "proof_rejected",
        benchmark_commit: evaluationCompletion.benchmark_commit,
      },
    });
    const unauthorized = await handleRequest(
      jsonRequest("/internal/v1/archive-completed", completion),
      { ...ENV, INTAKE_ENABLED: "false" },
      LIFECYCLE,
      { state },
    );
    expect(unauthorized.status).toBe(401);
  });

  it("keeps lifecycle callback CAS exhaustion retryable", async () => {
    const state = new MemoryState();
    const submissionId = "019debcf-cb48-7000-8000-000000000001";
    state.views.set(submissionId, pendingView(
      submissionId,
      "2026-05-01T00:00:00.000Z",
      1,
      "succeeded",
    ));
    vi.spyOn(state, "appendSubmissionLifecycle").mockRejectedValue(
      new GitHubStateError(409, "State branch kept changing during lifecycle update"),
    );
    const request = jsonRequest("/internal/v1/archive-completed", {
      schema_version: 1,
      occurred_at: "2026-05-02T03:04:05.000Z",
      locator: {
        schema_version: 1,
        submission_id: submissionId,
        archive_repository: "leanprover/lean-eval-audit",
        archive_commit: "a".repeat(40),
        archive_path: `archives/01/${submissionId}.tar.age`,
        archive_ciphertext_sha256: "b".repeat(64),
        encrypted: true,
      },
    });
    request.headers.set("authorization", `Bearer ${ENV.LIFECYCLE_CALLBACK_TOKEN}`);
    const response = await handleRequest(
      request,
      { ...ENV, INTAKE_ENABLED: "false" },
      LIFECYCLE,
      { state },
    );
    expect(response.status).toBe(503);
    expect(await response.json()).toEqual({ error: "state_unavailable" });
  });

  for (const [label, attempts, status] of [
    ["pending", 0, "pending"],
    ["failed", 1, "failed"],
  ] as const) {
    it(`accepts archive completion when the dispatch record is still ${label}`, async () => {
      // Regression: the workflow was dispatched but its dispatch record was lost,
      // so the archive callback returned 409 and stranded evaluation.
      const state = new MemoryState();
      const submissionId = "019debcf-cb48-7000-8000-000000000001";
      const view = pendingView(submissionId, "2026-05-01T00:00:00.000Z", attempts, status);
      state.views.set(submissionId, view);
      state.outbox.set(submissionId, {
        schema_version: 1,
        submission_id: submissionId,
        owner_login: view.owner_login,
        submission: view.submission,
        attempts,
        next_attempt_at: view.accepted_at,
        workflow_ref: view.dispatch.workflow_ref,
      });
      const completion = {
        schema_version: 1,
        occurred_at: "2026-05-01T00:03:00.000Z",
        locator: {
          schema_version: 1,
          submission_id: submissionId,
          archive_repository: "leanprover/lean-eval-audit",
          archive_commit: "a".repeat(40),
          archive_path: `archives/01/${submissionId}.tar.age`,
          archive_ciphertext_sha256: "b".repeat(64),
          encrypted: true,
        },
      };
      const send = async () => {
        const request = jsonRequest("/internal/v1/archive-completed", completion);
        request.headers.set("authorization", `Bearer ${ENV.LIFECYCLE_CALLBACK_TOKEN}`);
        return handleRequest(
          request,
          { ...ENV, INTAKE_ENABLED: "false" },
          LIFECYCLE,
          { state, now: () => Date.parse("2026-05-01T00:03:30.000Z") },
        );
      };
      const response = await send();
      expect(response.status).toBe(201);
      expect(state.outbox.has(submissionId)).toBe(false);
      expect(state.views.get(submissionId)).toMatchObject({
        dispatch: {
          status: "succeeded",
          attempts: 1,
          updated_at: "2026-05-01T00:03:30.000Z",
          last_error_code: null,
        },
        archive: { status: "completed", occurred_at: completion.occurred_at },
        evaluation: { status: "pending" },
      });
      expect(state.events.map((event) => event.event_type)).toEqual(["archive.completed"]);
      const retry = await send();
      expect(retry.status).toBe(200);
      expect(await retry.json()).toMatchObject({ status: "already_recorded", submission_id: submissionId });
      expect(state.events).toHaveLength(1);
    });
  }

  it("retries dispatch confirmation after a concurrent attempt change", async () => {
    const state = new MemoryState();
    const submissionId = "019debcf-cb48-7000-8000-000000000001";
    state.views.set(submissionId, pendingView(submissionId, "2026-05-01T00:00:00.000Z", 0, "pending"));
    const original = state.updateDispatch.bind(state);
    const update = vi.spyOn(state, "updateDispatch").mockImplementationOnce(() => {
      state.views.set(submissionId, pendingView(submissionId, "2026-05-01T00:00:00.000Z", 1, "failed"));
      return Promise.reject(new StateEventConflictError("dispatch"));
    }).mockImplementation(original);
    const request = jsonRequest("/internal/v1/archive-completed", {
      schema_version: 1,
      occurred_at: "2026-05-01T00:03:00.000Z",
      locator: {
        schema_version: 1,
        submission_id: submissionId,
        archive_repository: "leanprover/lean-eval-audit",
        archive_commit: "a".repeat(40),
        archive_path: `archives/01/${submissionId}.tar.age`,
        archive_ciphertext_sha256: "b".repeat(64),
        encrypted: true,
      },
    });
    request.headers.set("authorization", `Bearer ${ENV.LIFECYCLE_CALLBACK_TOKEN}`);
    const response = await handleRequest(request, { ...ENV, INTAKE_ENABLED: "false" }, LIFECYCLE, { state });
    expect(response.status).toBe(201);
    expect(update).toHaveBeenCalledTimes(2);
    expect(update.mock.calls[1]?.[1]).toBe(1);
    expect(state.views.get(submissionId)?.dispatch).toMatchObject({ status: "succeeded", attempts: 1 });
  });

  it("refuses a second, different archive completion without appending", async () => {
    const state = new MemoryState();
    const submissionId = "019debcf-cb48-7000-8000-000000000001";
    state.views.set(submissionId, pendingView(submissionId, "2026-05-01T00:00:00.000Z", 1, "succeeded"));
    const send = async (occurredAt: string) => {
      const request = jsonRequest("/internal/v1/archive-completed", {
        schema_version: 1,
        occurred_at: occurredAt,
        locator: {
          schema_version: 1,
          submission_id: submissionId,
          archive_repository: "leanprover/lean-eval-audit",
          archive_commit: "a".repeat(40),
          archive_path: `archives/01/${submissionId}.tar.age`,
          archive_ciphertext_sha256: "b".repeat(64),
          encrypted: true,
        },
      });
      request.headers.set("authorization", `Bearer ${ENV.LIFECYCLE_CALLBACK_TOKEN}`);
      return handleRequest(request, { ...ENV, INTAKE_ENABLED: "false" }, LIFECYCLE, { state });
    };
    expect((await send("2026-05-01T00:03:00.000Z")).status).toBe(201);
    const second = await send("2026-05-01T04:03:00.000Z");
    expect(second.status).toBe(409);
    expect(await second.json()).toEqual({ error: "idempotency_conflict" });
    expect(state.events).toHaveLength(1);
  });

  it("accepts archive failure when the dispatch record is still pending", async () => {
    const state = new MemoryState();
    const submissionId = "019debcf-cb48-7000-8000-000000000001";
    state.views.set(submissionId, pendingView(submissionId, "2026-05-01T00:00:00.000Z", 0, "pending"));
    const request = jsonRequest("/internal/v1/archive-failed", {
      schema_version: 1,
      submission_id: submissionId,
      occurred_at: "2026-05-01T00:01:00.000Z",
      reason_code: "source_fetch_failed",
      retryable: true,
    });
    request.headers.set("authorization", `Bearer ${ENV.LIFECYCLE_CALLBACK_TOKEN}`);
    const response = await handleRequest(request, { ...ENV, INTAKE_ENABLED: "false" }, LIFECYCLE, { state });
    expect(response.status).toBe(201);
    expect(state.views.get(submissionId)).toMatchObject({
      dispatch: { status: "succeeded", attempts: 1 },
      archive: { status: "failed", reason_code: "source_fetch_failed" },
    });
  });

  it("does not confirm dispatch for an unauthenticated archive callback", async () => {
    const state = new MemoryState();
    const submissionId = "019debcf-cb48-7000-8000-000000000001";
    state.views.set(submissionId, pendingView(submissionId, "2026-05-01T00:00:00.000Z", 0, "pending"));
    const response = await handleRequest(
      jsonRequest("/internal/v1/archive-completed", {
        schema_version: 1,
        occurred_at: "2026-05-01T00:03:00.000Z",
        locator: {
          schema_version: 1,
          submission_id: submissionId,
          archive_repository: "leanprover/lean-eval-audit",
          archive_commit: "a".repeat(40),
          archive_path: `archives/01/${submissionId}.tar.age`,
          archive_ciphertext_sha256: "b".repeat(64),
          encrypted: true,
        },
      }),
      { ...ENV, INTAKE_ENABLED: "false" },
      LIFECYCLE,
      { state },
    );
    expect(response.status).toBe(401);
    expect(state.views.get(submissionId)?.dispatch.status).toBe("pending");
  });

  it("rejects every changed terminal completion, including a changed v2 start", async () => {
    const state = new MemoryState();
    const submissionId = terminalVector.completion.submission_id;
    state.views.set(submissionId, { ...acceptedView(submissionId), evaluation: { status: "pending" } });
    const send = (body: unknown) => {
      const request = jsonRequest("/internal/v1/evaluation-completed", body);
      request.headers.set("authorization", `Bearer ${ENV.LIFECYCLE_CALLBACK_TOKEN}`);
      return handleRequest(request, ENV, LIFECYCLE, { state });
    };
    expect((await send(terminalVector.completion)).status).toBe(201);
    const originalEvents = JSON.stringify(state.events);
    for (const changed of [
      { occurred_at: "2026-01-30T02:00:00.000Z" },
      { completed_at: "2026-01-31T13:00:00.000Z" },
      { attempt: 2 },
      { benchmark_repository: "other/benchmark" },
      { benchmark_commit: "e".repeat(40) },
      { toolchain: "leanprover/lean4:v4.35.0" },
      { outcome: { status: "accepted", evaluator_version: "f".repeat(40) } },
      { outcome: { status: "rejected", reason_code: "proof_rejected" } },
      { outcome: { status: "failed", reason_code: "evaluation_pipeline_failed", retryable: true } },
    ]) {
      expect((await send({ ...terminalVector.completion, ...changed })).status).toBe(409);
      expect(JSON.stringify(state.events)).toBe(originalEvents);
    }
    // Canonical Git serialization reorders object keys; semantic retries remain valid.
    const view = state.views.get(submissionId);
    if (!view || view.evaluation.status === "pending") throw new Error("missing terminal view");
    state.views.set(submissionId, decodeSubmissionView({
      ...view,
      evaluation: JSON.parse(JSON.stringify(view.evaluation, Object.keys(view.evaluation).sort())) as unknown,
    }));
    const reordered = Object.fromEntries(Object.entries(terminalVector.completion).reverse());
    expect((await send(reordered)).status).toBe(200);
    expect(JSON.stringify(state.events)).toBe(originalEvents);
    // Switching to the old protocol cannot bypass the recorded terminal boundary.
    const legacy = Object.fromEntries(Object.entries(terminalVector.completion).filter(([key]) => key !== "completed_at"));
    expect((await send({ ...legacy, schema_version: 1 })).status).toBe(409);
    expect(JSON.stringify(state.events)).toBe(originalEvents);
  });

  it.each([true, false])("preserves consecutive failed-evaluation retry policy (retryable=%s)", async (retryable) => {
    const state = new MemoryState();
    const submissionId = terminalVector.completion.submission_id;
    state.views.set(submissionId, { ...acceptedView(submissionId), evaluation: { status: "pending" } });
    const send = (body: unknown) => {
      const request = jsonRequest("/internal/v1/evaluation-completed", body);
      request.headers.set("authorization", `Bearer ${ENV.LIFECYCLE_CALLBACK_TOKEN}`);
      return handleRequest(request, ENV, LIFECYCLE, { state });
    };
    const failure = { ...terminalVector.completion,
      outcome: { status: "failed", reason_code: "evaluation_pipeline_failed", retryable } };
    expect((await send(failure)).status).toBe(201);
    expect((await send(failure)).status).toBe(200);
    const changedReason = { ...failure, outcome: { ...failure.outcome, reason_code: "source_fetch_failed" } };
    expect((await send(changedReason)).status).toBe(409);
    expect((await send({ ...terminalVector.completion, attempt: 2 })).status).toBe(409);
    const nextAttempt = { ...terminalVector.completion, attempt: 2,
      occurred_at: "2026-02-01T00:00:00.000Z", completed_at: "2026-02-01T04:00:00.000Z" };
    expect((await send(nextAttempt)).status).toBe(retryable ? 201 : 409);
    expect(state.events).toHaveLength(retryable ? 4 : 2);
    if (retryable) expect((await send(nextAttempt)).status).toBe(200);
  });

  it("records an authenticated archive failure without leaving status pending", async () => {
    const state = new MemoryState();
    const submissionId = "019debcf-cb48-7000-8000-000000000001";
    state.views.set(submissionId, pendingView(
      submissionId,
      "2026-05-01T00:00:00.000Z",
      1,
      "succeeded",
    ));
    const failure = {
      schema_version: 1,
      submission_id: submissionId,
      occurred_at: "2026-05-01T00:01:00.000Z",
      reason_code: "source_fetch_failed",
      retryable: true,
    };
    const request = jsonRequest("/internal/v1/archive-failed", failure);
    request.headers.set("authorization", `Bearer ${ENV.LIFECYCLE_CALLBACK_TOKEN}`);
    const response = await handleRequest(
      request,
      { ...ENV, INTAKE_ENABLED: "false" },
      LIFECYCLE,
      { state },
    );
    expect(response.status).toBe(201);
    expect(state.events.at(-1)).toMatchObject({
      event_type: "archive.failed",
      causation_event_id: submissionId,
      payload: { reason_code: "source_fetch_failed", retryable: true },
    });
    expect(state.views.get(submissionId)).toMatchObject({
      schema_version: 2,
      archive: { status: "failed", reason_code: "source_fetch_failed", retryable: true },
      evaluation: { status: "pending" },
    });
  });

  it("verifies an exact staging Results blob and atomically records result and release", async () => {
    const state = new MemoryState();
    const submissionId = "019debcf-cb48-7000-8000-000000000001";
    // This vector specifies the staged v2 producer contract; the separate producer
    // change checks it with the real Python CLI. The evaluation crosses a month boundary.
    state.views.set(submissionId, { ...acceptedView(submissionId), evaluation: { status: "pending" } });
    const evaluationRequest = () => {
      const request = jsonRequest("/internal/v1/evaluation-completed", terminalVector.completion);
      request.headers.set("authorization", `Bearer ${ENV.LIFECYCLE_CALLBACK_TOKEN}`);
      return request;
    };
    expect((await handleRequest(evaluationRequest(), ENV, LIFECYCLE, { state })).status).toBe(201);
    expect(state.events.slice(-2)).toMatchObject([
      { event_type: "evaluation.started", occurred_at: terminalVector.completion.occurred_at },
      { event_type: "evaluation.accepted", occurred_at: terminalVector.completion.completed_at },
    ]);
    const accepted = state.views.get(submissionId);
    if (!accepted) throw new Error("evaluation did not produce its submission view");
    expect(accepted.evaluation).toMatchObject({ occurred_at: terminalVector.completion.completed_at });
    const evaluationEventCount = state.events.length;
    // Delaying/retrying the callback does not create new identities or a new clock.
    expect((await handleRequest(evaluationRequest(), ENV, LIFECYCLE,
      { state, now: () => Date.parse("2026-02-02T12:00:00.000Z") })).status).toBe(200);
    expect(state.events).toHaveLength(evaluationEventCount);
    const resultId = `r2_${await digest(`lean-eval-result-v2\0${JSON.stringify([
      "alice", SUBMISSION.declared_model, SUBMISSION.problem_id, SUBMISSION.statement_revision,
    ])}`)}`;
    expect(resultId).toBe("r2_ecad1e075c37192258a92f9c40ffa743864404c99cd14f790ecd26e80dc4ddaf");
    const resultFile = JSON.stringify({
      schema_version: 2,
      user: "Alice",
      results: [{
        result_id: resultId,
        problem_id: SUBMISSION.problem_id,
        statement_revision: SUBMISSION.statement_revision,
        declared_model: SUBMISSION.declared_model,
      }],
    });
    const fileBytes = new TextEncoder().encode(resultFile);
    const fileDigest = await digest(resultFile);
    const treeDigest = await digest(`lean-eval-result-tree-v1\0${JSON.stringify([{
      path: "results/alice.json",
      sha256: fileDigest,
      size: fileBytes.byteLength,
    }])}`);
    expect(treeDigest).toBe("00e10d25d0f8a5a1acb0f838db8011a2d570677bb062925cd100b7297fc4f0b2");
    const resultFetch = vi.fn<typeof fetch>((input, init) => {
      const url = input instanceof Request
        ? input.url
        : typeof input === "string"
          ? input
          : input.toString();
      expect(url).toContain(`/contents/results/alice.json?ref=${"f".repeat(40)}`);
      expect(new Headers(init?.headers).get("x-lean-eval-expected-commit")).toBe("f".repeat(40));
      let binary = "";
      for (const byte of fileBytes) binary += String.fromCharCode(byte);
      return Promise.resolve(Response.json({
        type: "file",
        path: "results/alice.json",
        encoding: "base64",
        content: btoa(binary),
        size: fileBytes.byteLength,
      }));
    });
    const completion = {
      schema_version: 1,
      submission_id: submissionId,
      occurred_at: "2026-02-01T00:00:00.000Z",
      result_id: resultId,
      problem_id: SUBMISSION.problem_id,
      statement_revision: SUBMISSION.statement_revision,
      result_repository: "leanprover/lean-eval-submissions",
      result_branch: "staging-results",
      result_commit: "f".repeat(40),
      result_path: "results/alice.json",
      result_tree_digest: treeDigest,
    };
    const request = jsonRequest("/internal/v1/result-completed", completion);
    request.headers.set("authorization", `Bearer ${ENV.LIFECYCLE_CALLBACK_TOKEN}`);
    const response = await handleRequest(
      request,
      { ...ENV, INTAKE_ENABLED: "false" },
      LIFECYCLE,
      {
        state,
        provider: new GitHubProvider(undefined, undefined, undefined, undefined, resultFetch),
      },
    );
    expect(response.status).toBe(201);
    expect(state.events.slice(-2)).toMatchObject([
      {
        event_type: "result.recorded",
        subject_id: resultId,
        causation_event_id: accepted.evaluation.status === "accepted"
          ? accepted.evaluation.event_id
          : "unreachable",
        payload: {
          submission_id: submissionId,
          problem_id: SUBMISSION.problem_id,
          statement_revision: SUBMISSION.statement_revision,
          result_commit: completion.result_commit,
          tree_digest: treeDigest,
        },
      },
      {
        event_type: "release.scheduled",
        subject_id: resultId,
        payload: { result_id: resultId, release_at: "2026-03-31T12:34:56.789Z" },
      },
    ]);
    expect(state.views.get(submissionId)).toMatchObject({
      result_id: resultId,
      result_event_id: state.events.at(-2)?.event_id,
    });
    expect(resultFetch).toHaveBeenCalledOnce();

    const duplicateSubmissionId = "019debcf-cb48-7000-8000-000000000002";
    const duplicateAccepted = acceptedView(duplicateSubmissionId);
    state.views.set(duplicateSubmissionId, duplicateAccepted);
    const authorityEventId = "019debcf-cb48-7000-8000-000000000099";
    const guardCheck = vi.spyOn(state, "recordAcceptedResult").mockRejectedValue(
      new ResultIdentityCollisionError("recorded", authorityEventId),
    );
    const conflictWrite = vi.spyOn(state, "recordResultIdentityConflict");
    const duplicateCompletion = { ...completion, submission_id: duplicateSubmissionId };
    const duplicateRequest = jsonRequest("/internal/v1/result-completed", duplicateCompletion);
    duplicateRequest.headers.set("authorization", `Bearer ${ENV.LIFECYCLE_CALLBACK_TOKEN}`);
    const duplicate = await handleRequest(
      duplicateRequest,
      { ...ENV, INTAKE_ENABLED: "false" },
      LIFECYCLE,
      {
        state,
        provider: new GitHubProvider(undefined, undefined, undefined, undefined, resultFetch),
      },
    );
    expect(duplicate.status).toBe(201);
    const conflictEventId = await lifecycleEventId(
      "submission.result_identity_conflicted",
      duplicateSubmissionId,
      completion.occurred_at,
    );
    await expect(duplicate.json()).resolves.toEqual({
      status: "result_identity_conflicted",
      submission_id: duplicateSubmissionId,
      result_id: resultId,
      event_id: conflictEventId,
      authority_event_id: authorityEventId,
      existing_kind: "recorded",
      release_event_id: null,
    });
    expect(guardCheck).toHaveBeenCalledOnce();
    expect(conflictWrite).toHaveBeenCalledOnce();
    expect(state.events.at(-1)).toEqual({
      schema_version: 1,
      event_id: conflictEventId,
      event_type: "submission.result_identity_conflicted",
      occurred_at: completion.occurred_at,
      subject_id: duplicateSubmissionId,
      causation_event_id: duplicateAccepted.evaluation.status === "accepted"
        ? duplicateAccepted.evaluation.event_id
        : "unreachable",
      actor: { kind: "system" },
      payload: {
        result_id: resultId,
        authority_event_id: authorityEventId,
        existing_kind: "recorded",
        reason_code: "duplicate_result_identity",
      },
    });
    expect(state.views.get(duplicateSubmissionId)).toMatchObject({
      schema_version: 3,
      result_id: null,
      result_event_id: null,
      result_disposition: {
        status: "identity_conflict",
        event_id: conflictEventId,
        result_id: resultId,
        authority_event_id: authorityEventId,
        existing_kind: "recorded",
        reason_code: "duplicate_result_identity",
      },
    });

    const eventCount = state.events.length;
    const exactRetry = jsonRequest("/internal/v1/result-completed", duplicateCompletion);
    exactRetry.headers.set("authorization", `Bearer ${ENV.LIFECYCLE_CALLBACK_TOKEN}`);
    const retry = await handleRequest(
      exactRetry,
      { ...ENV, INTAKE_ENABLED: "false" },
      LIFECYCLE,
      {
        state,
        provider: new GitHubProvider(undefined, undefined, undefined, undefined, resultFetch),
      },
    );
    expect(retry.status).toBe(200);
    await expect(retry.json()).resolves.toMatchObject({
      status: "already_result_identity_conflicted",
      submission_id: duplicateSubmissionId,
      result_id: resultId,
      event_id: conflictEventId,
      release_event_id: null,
    });
    expect(state.events).toHaveLength(eventCount);
    expect(guardCheck).toHaveBeenCalledOnce();
    expect(conflictWrite).toHaveBeenCalledTimes(2);

    const alice: BrowserSession = {
      kind: "browser_session",
      login: "alice",
      github_id: 42,
      issued_at: Math.floor(NOW_MS / 1000),
      expires_at: Math.floor(NOW_MS / 1000) + 3600,
    };
    const authorization = `Bearer ${await signToken(SECRET, alice)}`;
    const metadata = await handleRequest(
      new Request(`https://submit.test/api/v1/submissions/${duplicateSubmissionId}/metadata`, {
        method: "PATCH",
        headers: {
          authorization,
          "content-type": "application/json",
          "idempotency-key": "019debd0-1000-7000-8000-000000000001",
        },
        body: JSON.stringify({ production_metadata: { notes: "conflict retained" } }),
      }),
      ENV,
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(metadata.status).toBe(200);
    expect(state.views.get(duplicateSubmissionId)).toMatchObject({
      schema_version: 3,
      production_metadata: { notes: "conflict retained" },
      result_disposition: { event_id: conflictEventId, status: "identity_conflict" },
    });

    const afterMetadata = state.events.length;
    const retryAfterMetadataRequest = jsonRequest(
      "/internal/v1/result-completed",
      duplicateCompletion,
    );
    retryAfterMetadataRequest.headers.set(
      "authorization",
      `Bearer ${ENV.LIFECYCLE_CALLBACK_TOKEN}`,
    );
    const retryAfterMetadata = await handleRequest(
      retryAfterMetadataRequest,
      { ...ENV, INTAKE_ENABLED: "false" },
      LIFECYCLE,
      {
        state,
        provider: new GitHubProvider(undefined, undefined, undefined, undefined, resultFetch),
      },
    );
    expect(retryAfterMetadata.status).toBe(200);
    await expect(retryAfterMetadata.json()).resolves.toMatchObject({
      status: "already_result_identity_conflicted",
      submission_id: duplicateSubmissionId,
      result_id: resultId,
      event_id: conflictEventId,
      release_event_id: null,
    });
    expect(state.events).toHaveLength(afterMetadata);
    expect(guardCheck).toHaveBeenCalledOnce();
    expect(conflictWrite).toHaveBeenCalledTimes(3);

    const beforePublication = state.events.length;
    const publication = await handleRequest(
      new Request(`https://submit.test/api/v1/submissions/${duplicateSubmissionId}/publication`, {
        method: "PUT",
        headers: {
          authorization,
          "content-type": "application/json",
          "idempotency-key": "019debd0-1000-7000-8000-000000000002",
        },
        body: JSON.stringify({ publication_choice: "scheduled" }),
      }),
      { ...ENV, RELEASE_OPT_IN_API_ENABLED: "true" },
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(publication.status).toBe(409);
    await expect(publication.json()).resolves.toEqual({ error: "result_identity_conflicted" });
    expect(state.events).toHaveLength(beforePublication);
  });

  it("fails closed with 429 when the Cloudflare limiter denies or errors", async () => {
    const request = jsonRequest("/api/v1/agent/challenges", {
      login: "alice",
      gist_id: "abcde",
      source_repository: "alice/proofs",
      source_commit: "a".repeat(40),
    });
    const bindingLimit = vi.fn<RateLimit["limit"]>(() => Promise.resolve({ success: false }));
    const denied = await handleRequest(request.clone(), { ...ENV, API_RATE_LIMITER: { limit: bindingLimit } }, LIFECYCLE);
    expect(denied.status).toBe(429);
    expect(denied.headers.get("retry-after")).toBe("60");
    expect(bindingLimit).toHaveBeenCalledOnce();
    const failed = await handleRequest(request, {
      ...ENV,
      API_RATE_LIMITER: { limit: () => Promise.reject(new Error("binding unavailable")) },
    }, LIFECYCLE);
    expect(failed.status).toBe(429);
  });

  it("keys transient limits by route and a hashed actor signal, not a shared IP alone", async () => {
    const keys: string[] = [];
    for (const userAgent of ["agent-a", "agent-b"]) {
      await handleRequest(new Request("https://submit.test/api/v1/agent/challenges", {
        method: "POST",
        headers: { "cf-connecting-ip": "192.0.2.1", "user-agent": userAgent },
      }), ENV, LIFECYCLE, {
        rateLimit: (key) => {
          keys.push(key);
          return Promise.resolve({ success: false });
        },
      });
    }
    expect(keys).toHaveLength(2);
    expect(keys[0]).not.toBe(keys[1]);
    expect(keys.every((key) => key.startsWith("POST:/api/v1/agent/challenges:"))).toBe(true);
    expect(keys.join(" ")).not.toContain("192.0.2.1");
  });
});

describe("production intake lease smoke", () => {
  const issuedAt = Math.floor(NOW_MS / 1000);
  const expiresAt = issuedAt + 900;
  const nonce = "lease-smoke-secret-with-at-least-thirty-two-bytes";
  const eventId = "019debcf-f258-7000-8000-000000000001";
  const stateCommit = "d".repeat(40);
  const targetCommit = "a".repeat(40);
  const body = {
    schema_version: 1,
    environment: "production",
    controller_commit: targetCommit,
    controller_run_attempt: "2",
    controller_run_id: "123456",
    event_id: eventId,
    expires_at: expiresAt,
    issued_at: issuedAt,
    nonce,
    state_commit: stateCommit,
    target_commit: targetCommit,
  } as const;

  async function leasedEnvironment(): Promise<RuntimeEnv> {
    return {
      ...ENV,
      DEPLOYED_COMMIT: targetCommit,
      DEPLOYMENT_ENVIRONMENT: "production",
      INTAKE_ENABLEMENT_MODE: "leased",
      INTAKE_LEASE_CONTROLLER_COMMIT: body.controller_commit,
      INTAKE_LEASE_CONTROLLER_RUN_ATTEMPT: body.controller_run_attempt,
      INTAKE_LEASE_CONTROLLER_RUN_ID: body.controller_run_id,
      INTAKE_LEASE_EVENT_ID: body.event_id,
      INTAKE_LEASE_EXPIRES_AT: String(body.expires_at),
      INTAKE_LEASE_ISSUED_AT: String(body.issued_at),
      INTAKE_LEASE_NONCE_DIGEST: await nonceDigest("intake_lease", nonce),
      INTAKE_LEASE_STATE_COMMIT: body.state_commit,
      INTAKE_LEASE_TARGET_COMMIT: body.target_commit,
      READINESS_TOKEN: "readiness-secret",
      STATE_REPOSITORY: "leanprover/lean-eval-state",
    };
  }

  function request(value: unknown = body): Request {
    return new Request("https://submit.test/internal/v1/intake-lease-smoke", {
      method: "POST",
      headers: {
        authorization: "Bearer readiness-secret",
        "content-type": "application/json",
      },
      body: JSON.stringify(value),
    });
  }

  it("consumes one exact deterministic State nonce and survives response loss", async () => {
    const state = new MemoryState();
    const env = await leasedEnvironment();
    const dependencies = { now: () => NOW_MS, state };
    const first = await handleRequest(request(), env, LIFECYCLE, dependencies);
    expect(first.status).toBe(200);
    await expect(first.json()).resolves.toMatchObject({
      status: "lease_smoke_consumed",
      state_commit: "e".repeat(40),
    });
    expect(state.events).toHaveLength(1);
    expect(state.events[0]).toMatchObject({
      event_id: eventId,
      occurred_at: new Date(issuedAt * 1000).toISOString(),
      payload: {
        purpose: "intake_lease",
        expires_at: new Date(expiresAt * 1000).toISOString(),
      },
    });

    const retry = await handleRequest(request(), env, LIFECYCLE, dependencies);
    expect(retry.status).toBe(200);
    await expect(retry.json()).resolves.toMatchObject({
      status: "lease_smoke_already_consumed",
      state_commit: "e".repeat(40),
    });
    expect(state.events).toHaveLength(1);
  });

  it("serializes concurrent duplicate consumption to one State event", async () => {
    const state = new MemoryState();
    const env = await leasedEnvironment();
    const responses = await Promise.all([
      handleRequest(request(), env, LIFECYCLE, { now: () => NOW_MS, state }),
      handleRequest(request(), env, LIFECYCLE, { now: () => NOW_MS, state }),
    ]);
    expect(responses.map((response) => response.status)).toEqual([200, 200]);
    const statuses = await Promise.all(responses.map(async (response) =>
      (await response.json<{ status: string }>()).status));
    expect(statuses.sort()).toEqual(["lease_smoke_already_consumed", "lease_smoke_consumed"]);
    expect(state.events).toHaveLength(1);
  });

  it("rechecks lease expiry immediately before the State mutation", async () => {
    const state = new MemoryState();
    const env = await leasedEnvironment();
    const times = [NOW_MS, expiresAt * 1000];
    const response = await handleRequest(request(), env, LIFECYCLE, {
      now: () => times.shift() ?? expiresAt * 1000,
      state,
    });
    expect(response.status).toBe(409);
    expect(state.events).toHaveLength(0);
  });

  it("rejects forged and cross-bound requests before touching State", async () => {
    const env = await leasedEnvironment();
    for (const [changed, expectedStatus] of [
      [{ ...body, nonce: `${nonce}x` }, 409],
      [{ ...body, target_commit: "c".repeat(40) }, 409],
      [{ ...body, controller_run_id: "123457" }, 409],
      [{ ...body, controller_run_attempt: "3" }, 409],
      [{ ...body, controller_commit: "c".repeat(40) }, 409],
      [{ ...body, state_commit: "c".repeat(40) }, 409],
      [{ ...body, environment: "staging" }, 400],
    ]) {
      const state = new MemoryState();
      const response = await handleRequest(request(changed), env, LIFECYCLE, {
        now: () => NOW_MS,
        state,
      });
      expect(response.status).toBe(expectedStatus);
      expect(state.events).toHaveLength(0);
    }
  });

  it("fails closed after expiry and when State no longer descends from the binding", async () => {
    const env = await leasedEnvironment();
    const expiredState = new MemoryState();
    const expired = await handleRequest(request(), env, LIFECYCLE, {
      now: () => expiresAt * 1000,
      state: expiredState,
    });
    expect(expired.status).toBe(409);
    await expect(expired.json()).resolves.toEqual({ error: "lease_not_effective" });
    expect(expiredState.events).toHaveLength(0);

    const ordinaryIntake = await handleRequest(
      new Request("https://submit.test/api/v1/agent/challenges", { method: "POST" }),
      env,
      LIFECYCLE,
      { now: () => expiresAt * 1000, state: expiredState },
    );
    expect(ordinaryIntake.status).toBe(503);
    await expect(ordinaryIntake.json()).resolves.toEqual({ error: "intake_disabled" });

    const diverged = new MemoryState();
    diverged.head = "f".repeat(40);
    const rejected = await handleRequest(request(), env, LIFECYCLE, {
      now: () => NOW_MS,
      state: diverged,
    });
    expect(rejected.status).toBe(409);
    await expect(rejected.json()).resolves.toEqual({ error: "state_lineage_mismatch" });
    expect(diverged.events).toHaveLength(0);
  });

  it("consumes the nonce after ordinary State writes advance past the binding", async () => {
    const env = await leasedEnvironment();
    const advanced = new MemoryState();
    advanced.headAncestors.add(stateCommit);
    advanced.head = "f".repeat(40);
    const response = await handleRequest(request(), env, LIFECYCLE, {
      now: () => NOW_MS,
      state: advanced,
    });
    expect(response.status).toBe(200);
    await expect(response.json()).resolves.toMatchObject({
      status: "lease_smoke_consumed",
      state_commit: "e".repeat(40),
    });
    expect(advanced.events).toHaveLength(1);
  });

  it("reports a rejected State fetch as the closed retryable response", async () => {
    const env = { ...(await leasedEnvironment()), ...(await stateAppEnv()) };
    const stateFetch = vi.fn<GitHubFetch>(() =>
      Promise.reject(new DOMException("The operation was aborted due to timeout", "TimeoutError")));
    const response = await handleRequest(request(), env, LIFECYCLE, {
      now: () => NOW_MS,
      stateFetch,
    });
    expect(response.status).toBe(503);
    await expect(response.json()).resolves.toEqual({ error: "state_unavailable" });
    expect(stateFetch).toHaveBeenCalled();
  });

  it("reports a GitHub body read timeout as the closed retryable response", async () => {
    const env = { ...(await leasedEnvironment()), ...(await stateAppEnv()) };
    const timingOut = () => new Response(new ReadableStream({
      pull(controller) {
        controller.error(new DOMException("The operation was aborted due to timeout", "TimeoutError"));
      },
    }), { status: 200, headers: { "content-type": "application/json" } });
    // Mint the State token normally, then fail the State branch-read body.
    const replies = [...stateAppTokenReplies(), timingOut()];
    const stateFetch = vi.fn<GitHubFetch>(() => {
      const reply = replies.shift();
      if (reply === undefined) throw new Error("unexpected State request");
      return Promise.resolve(reply);
    });
    const response = await handleRequest(request(), env, LIFECYCLE, {
      now: () => NOW_MS,
      stateFetch,
    });
    expect(response.status).toBe(503);
    await expect(response.json()).resolves.toEqual({ error: "state_unavailable" });
    expect(stateFetch).toHaveBeenCalledTimes(3);
    const branchRead = stateFetch.mock.calls[2]?.[0];
    const branchReadUrl = branchRead instanceof Request
      ? branchRead.url
      : branchRead instanceof URL ? branchRead.href : branchRead ?? "";
    expect(branchReadUrl).toContain("/git/ref/heads/");
  });

  it("reports a disabled version as a closed not-effective response", async () => {
    const env: RuntimeEnv = {
      ...ENV,
      DEPLOYED_COMMIT: targetCommit,
      DEPLOYMENT_ENVIRONMENT: "production",
      INTAKE_ENABLED: "false",
      INTAKE_ENABLEMENT_MODE: "disabled",
      READINESS_TOKEN: "readiness-secret",
      STATE_REPOSITORY: "leanprover/lean-eval-state",
    };
    const state = new MemoryState();
    const response = await handleRequest(request(), env, LIFECYCLE, { now: () => NOW_MS, state });
    expect(response.status).toBe(409);
    await expect(response.json()).resolves.toEqual({ error: "lease_not_effective" });
    expect(state.events).toHaveLength(0);
  });
});

describe("agent intake in workerd", () => {
  it("reads the exact secret gist anonymously instead of through the source broker", async () => {
    const anonymousFetch = vi.fn<typeof fetch>(function (this: unknown, _input, init) {
      expect(this).toBeUndefined();
      expect(new Headers(init?.headers).has("authorization")).toBe(false);
      return Promise.resolve(Response.json({
        public: false,
        owner: { id: 42, login: "Alice" },
        files: { "lean-eval-proof.txt": { truncated: false, content: "challenge" } },
      }));
    });
    const sourceBroker = vi.fn<typeof fetch>(() => Promise.reject(new Error("gist reached source broker")));
    const provider = new GitHubProvider(anonymousFetch, undefined, sourceBroker);
    await expect(provider.verifySecretGist("abcde", "alice", "challenge"))
      .resolves.toEqual({ id: 42, login: "alice" });
    expect(anonymousFetch).toHaveBeenCalledOnce();
    expect(sourceBroker).not.toHaveBeenCalled();
  });

  it("preserves safe GitHub rate limit headers from a failed gist fetch", async () => {
    const anonymousFetch = vi.fn<typeof fetch>(() => Promise.resolve(new Response("private gist response", {
      status: 403,
      headers: {
        "x-ratelimit-remaining": "0",
        "x-ratelimit-reset": "1800000000",
        "retry-after": "60",
        "x-github-request-id": "ABCD:1234:5678",
      },
    })));
    const provider = new GitHubProvider(anonymousFetch);
    await expect(provider.verifySecretGist("abcde", "alice", "challenge")).rejects.toMatchObject({
      status: 403,
      operation: "gist response",
      rateLimitRemaining: 0,
      rateLimitKind: "primary",
      rateLimitReset: 1_800_000_000,
      retryAfterSeconds: 60,
      requestId: "ABCD:1234:5678",
    });
  });

  it("identifies a secondary GitHub limit without echoing untrusted headers", async () => {
    const anonymousFetch = vi.fn<typeof fetch>(() => Promise.resolve(Response.json({
      message: "You have exceeded a secondary rate limit.",
    }, {
      status: 403,
      headers: {
        "x-ratelimit-remaining": "59",
        "x-ratelimit-reset": "invalid",
        "retry-after": "tomorrow",
        "x-github-request-id": "private owner/path",
      },
    })));
    const provider = new GitHubProvider(anonymousFetch);
    await expect(provider.verifySecretGist("abcde", "alice", "challenge")).rejects.toMatchObject({
      status: 403,
      rateLimitKind: "secondary",
      rateLimitRemaining: 59,
      rateLimitReset: undefined,
      retryAfterSeconds: undefined,
      requestId: undefined,
    });
  });

  it("verifies secret gist ownership and tag-at-exact-commit before one atomic append", async () => {
    const state = new MemoryState();
    let challenge = "";
    const upstream = vi.fn<typeof fetch>((input, init) => {
      const url = typeof input === "string"
        ? input
        : input instanceof URL
          ? input.toString()
          : input.url;
      if (url.includes("/gists/abcde")) {
        expect(new Headers(init?.headers).has("authorization")).toBe(false);
        return Promise.resolve(Response.json({
          public: false,
          owner: { id: 42, login: "alice" },
          files: { "lean-eval-proof.txt": { truncated: false, content: challenge } },
        }));
      }
      if (url.includes("/git/ref/tags/")) {
        return Promise.resolve(Response.json({ object: { type: "commit", sha: "a".repeat(40) } }));
      }
      if (url.endsWith(`/git/commits/${"a".repeat(40)}`)) {
        return Promise.resolve(Response.json({ sha: "a".repeat(40) }));
      }
      if (url.endsWith("/repos/alice/proofs")) {
        return Promise.resolve(Response.json({ full_name: "alice/proofs", private: true }));
      }
      return Promise.reject(new Error(`unexpected provider request: ${url}`));
    });
    const github = new GitHubProvider(
      upstream, "verification-token", undefined, undefined, undefined, undefined, intakeBenchmarkFetch, upstream,
    );
    const challengeResponse = await handleRequest(
      jsonRequest("/api/v1/agent/challenges", {
        login: "alice",
        gist_id: "abcde",
        source_repository: "alice/proofs",
        source_commit: "a".repeat(40),
      }),
      ENV,
      LIFECYCLE,
      { now: () => NOW_MS, provider: github, state },
    );
    const challengeBody = await challengeResponse.json<{ challenge: string; submission_id: string }>();
    challenge = challengeBody.challenge;
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
    const response = await handleRequest(
      jsonRequest("/api/v1/agent/submissions", { challenge, submission: INTAKE_SUBMISSION }),
      ENV,
      LIFECYCLE,
      { now: () => NOW_MS + 300_000, provider: github, state, dispatch },
    );
    expect(response.status).toBe(202);
    expect(state.events.map((event) => event.event_type)).toEqual([
      "authentication.nonce_consumed",
      "submission.received",
      "submission.metadata_amended",
      "submission.terms_accepted",
    ]);
    expect(state.events[0]?.payload).not.toHaveProperty("nonce");
    expect(state.events[0]?.occurred_at).toBe(new Date(NOW_MS + 300_000).toISOString());
    expect(state.events[1]?.occurred_at).toBe(new Date(NOW_MS + 300_001).toISOString());
    expect(dispatch).toHaveBeenCalledOnce();
    const dispatchBody = await dispatch.mock.calls[0]?.[0].json<{ inputs: Record<string, string> }>();
    expect(dispatchBody?.inputs.source_commit).toBe("a".repeat(40));
  });

  it("rejects public, truncated, wrong-owner, and wrong-content gist proofs", async () => {
    const cases = [
      { public: true, owner: { id: 42, login: "alice" }, truncated: false, content: "challenge" },
      { public: false, owner: { id: 42, login: "alice" }, truncated: true, content: "challenge" },
      { public: false, owner: { id: 43, login: "mallory" }, truncated: false, content: "challenge" },
      { public: false, owner: { id: 42, login: "alice" }, truncated: false, content: "different" },
    ];
    for (const candidate of cases) {
      const upstream = vi.fn<typeof fetch>((_input, init) => {
        expect(new Headers(init?.headers).has("authorization")).toBe(false);
        return Promise.resolve(Response.json({
          public: candidate.public,
          owner: candidate.owner,
          files: {
            "lean-eval-proof.txt": {
              truncated: candidate.truncated,
              content: candidate.content,
            },
          },
        }));
      });
      const provider = new GitHubProvider(upstream, "verification-token");
      await expect(provider.verifySecretGist("abcde", "alice", "challenge"))
        .rejects.toMatchObject({ status: 409 });
      expect(upstream).toHaveBeenCalledOnce();
    }
  });

  it("persists a failed dispatch and retries the existing submission without duplicating events", async () => {
    const state = new MemoryState();
    let challenge = "";
    const upstream = vi.fn<typeof fetch>((input) => {
      const url = input instanceof Request ? input.url : input.toString();
      if (url.includes("/gists/abcde")) return Promise.resolve(Response.json({
        public: false,
        owner: { id: 42, login: "alice" },
        files: { "lean-eval-proof.txt": { truncated: false, content: challenge } },
      }));
      if (url.includes("/git/ref/tags/")) return Promise.resolve(Response.json({ object: { type: "commit", sha: "a".repeat(40) } }));
      if (url.endsWith(`/git/commits/${"a".repeat(40)}`)) return Promise.resolve(Response.json({ sha: "a".repeat(40) }));
      if (url.endsWith("/repos/alice/proofs")) return Promise.resolve(Response.json({ full_name: "alice/proofs", private: true }));
      return Promise.reject(new Error(`unexpected provider request: ${url}`));
    });
    const github = new GitHubProvider(
      upstream, "verification-token", undefined, undefined, undefined, undefined, intakeBenchmarkFetch, upstream,
    );
    const challengeResponse = await handleRequest(jsonRequest("/api/v1/agent/challenges", {
      login: "alice", gist_id: "abcde", source_repository: "alice/proofs", source_commit: "a".repeat(40),
    }), ENV, LIFECYCLE, { now: () => NOW_MS, provider: github, state });
    challenge = (await challengeResponse.json<{ challenge: string }>()).challenge;
    const failedDispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.reject(new Error("temporary")));
    const first = await handleRequest(jsonRequest("/api/v1/agent/submissions", { challenge, submission: INTAKE_SUBMISSION }), ENV, LIFECYCLE, {
      now: () => NOW_MS + 1_000, provider: github, state, dispatch: failedDispatch,
    });
    expect(first.status).toBe(202);
    await expect(first.json()).resolves.toMatchObject({ dispatch_status: "failed" });
    expect(state.events).toHaveLength(4);
    expect(state.outbox).toHaveLength(1);

    const successfulDispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
    const retry = await handleRequest(jsonRequest("/api/v1/agent/submissions", { challenge, submission: INTAKE_SUBMISSION }), ENV, LIFECYCLE, {
      now: () => NOW_MS + 2_000, provider: github, state, dispatch: successfulDispatch,
    });
    expect(retry.status).toBe(200);
    await expect(retry.json()).resolves.toMatchObject({ status: "already_submitted", dispatch_status: "failed" });
    expect(state.events).toHaveLength(4);
    expect(state.outbox).toHaveLength(1);
    expect(successfulDispatch).not.toHaveBeenCalled();
  });

  describe("source toolchain verification", () => {
    const encoder = new TextEncoder();
    const blobOid = async (bytes: Uint8Array): Promise<string> => {
      const header = encoder.encode(`blob ${String(bytes.byteLength)}\0`);
      const material = new Uint8Array(header.byteLength + bytes.byteLength);
      material.set(header);
      material.set(bytes, header.byteLength);
      const digest = new Uint8Array(await crypto.subtle.digest("SHA-1", material));
      return Array.from(digest, (byte) => byte.toString(16).padStart(2, "0")).join("");
    };
    const contents = async (path: string, text: string): Promise<Response> => {
      const bytes = encoder.encode(text);
      return Response.json({
        type: "file", path, encoding: "base64", content: btoa(text), size: bytes.byteLength, sha: await blobOid(bytes),
      });
    };
    const benchmark = vi.fn<typeof fetch>(async (input, init) => {
      const url = input instanceof Request ? input.url : input.toString();
      const files: Record<string, string> = {
        "supported-toolchains.json": JSON.stringify({
          default: "latest",
          configurations: { latest: "toolchains/latest", "leanprover/lean4:v4.36.0": "toolchains/v4.36.0" },
          latest: "latest",
          stable: "latest",
          "previous-stable": "leanprover/lean4:v4.36.0",
        }),
        "toolchains/latest/lean-toolchain": "leanprover/lean4:v4.37.0\n",
        "toolchains/v4.36.0/lean-toolchain": "leanprover/lean4:v4.36.0\n",
        "generated/two_plus_two/Submission.lean": "theorem two_plus_two : 2 + 2 = 4 := by\n  sorry\n",
      };
      for (const [path, text] of Object.entries(files)) {
        if (url.includes(`/contents/${path}?`)) return contents(path, text);
      }
      return intakeBenchmarkFetch(input, init);
    });

    beforeEach(() => {
      clearBenchmarkFileCache();
    });

    async function submit(
      pin: string,
      treeStatus = 200,
      options: Readonly<{
        env?: RuntimeEnv;
        github?: (github: GitHubProvider) => GitHubProvider;
        rateLimit?: (key: string) => Promise<{ success: boolean }>;
      }> = {},
    ) {
      const state = new MemoryState();
      let currentChallenge = "";
      const files = new Map<string, { sha: string; text: string }>();
      const tree: Record<string, unknown>[] = [];
      for (const [path, text] of Object.entries({
        "lean-toolchain": pin,
        "TwoPlusTwo/lakefile.toml": 'name = "two_plus_two"\n',
        "TwoPlusTwo/Submission.lean": "theorem two_plus_two : 2 + 2 = 4 := by\n  rfl\n",
      })) {
        const sha = await blobOid(encoder.encode(text));
        files.set(path, { sha, text });
        tree.push({ path, mode: "100644", type: "blob", sha, size: encoder.encode(text).byteLength });
      }
      const upstream = vi.fn<typeof fetch>((input) => {
        const url = input instanceof Request ? input.url : input.toString();
        if (url.includes("/gists/abcde")) return Promise.resolve(Response.json({
          public: false,
          owner: { id: 42, login: "alice" },
          files: { "lean-eval-proof.txt": { truncated: false, content: currentChallenge } },
        }));
        if (url.includes("/git/ref/tags/")) {
          return Promise.resolve(Response.json({ object: { type: "commit", sha: SUBMISSION.source_commit } }));
        }
        if (url.endsWith(`/git/commits/${SUBMISSION.source_commit}`)) {
          return Promise.resolve(Response.json({ sha: SUBMISSION.source_commit }));
        }
        if (url.endsWith(`/git/trees/${SUBMISSION.source_commit}?recursive=1`)) {
          return Promise.resolve(treeStatus === 200
            ? Response.json({ sha: "c".repeat(40), tree, truncated: false })
            : Response.json({ error: "broker_unavailable" }, { status: treeStatus }));
        }
        const path = /\/repos\/alice\/proofs\/contents\/([^?]+)\?ref=/.exec(url)?.[1];
        const file = path === undefined ? undefined : files.get(path);
        if (path !== undefined && file !== undefined) {
          return Promise.resolve(Response.json({
            type: "file", path, sha: file.sha, encoding: "base64", content: btoa(file.text),
            size: encoder.encode(file.text).byteLength,
          }));
        }
        if (url.endsWith("/repos/alice/proofs")) {
          return Promise.resolve(Response.json({ full_name: "alice/proofs", private: true }));
        }
        return Promise.reject(new Error(`unexpected provider request: ${url}`));
      });
      const real = new GitHubProvider(
        upstream, undefined, upstream, undefined, undefined, undefined, benchmark, upstream,
      );
      const github = options.github?.(real) ?? real;
      const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
      currentChallenge = await signToken(SECRET, makeAgentChallenge({
        login: "alice",
        source_repository: SUBMISSION.source_repository,
        source_commit: SUBMISSION.source_commit,
        gist_id: "abcde",
      }, Math.floor(NOW_MS / 1000)));
      const response = await handleRequest(
        jsonRequest("/api/v1/agent/submissions", { challenge: currentChallenge, submission: INTAKE_SUBMISSION }),
        options.env ?? ENV,
        LIFECYCLE,
        {
          now: () => NOW_MS,
          provider: github,
          state,
          dispatch,
          ...(options.rateLimit === undefined ? {} : { rateLimit: options.rateLimit }),
        },
      );
      return { response, state, dispatch };
    }

    it("refuses a workspace pinned to a toolchain the benchmark dropped, before any State write", async () => {
      const { response, state, dispatch } = await submit("leanprover/lean4:v4.35.0\n");
      expect(response.status).toBe(422);
      const body = await response.json<Record<string, unknown>>();
      expect(body).toMatchObject({
        error: "unsupported_toolchain",
        stage: "source_toolchain_verification",
        requested_toolchain: "leanprover/lean4:v4.35.0",
        toolchain_file: "lean-toolchain",
        supported_toolchains: ["leanprover/lean4:v4.36.0", "leanprover/lean4:v4.37.0"],
      });
      expect(body.detail).toBe(
        "lean-toolchain requests leanprover/lean4:v4.35.0, which the benchmark cannot evaluate this problem with; " +
        "pin one of: leanprover/lean4:v4.36.0, leanprover/lean4:v4.37.0",
      );
      expect(state.events).toHaveLength(0);
      expect(state.views).toHaveLength(0);
      expect(dispatch).not.toHaveBeenCalled();
    });

    it("accepts a supported toolchain", async () => {
      const { response, state, dispatch } = await submit("leanprover/lean4:v4.36.0\n");
      expect(response.status).toBe(202);
      expect(state.events).toHaveLength(4);
      expect(dispatch).toHaveBeenCalledOnce();
    });

    it("charges a refusal against the submitting login's attempt budget", async () => {
      const keys: string[] = [];
      const rateLimit = (key: string) => {
        keys.push(key);
        return Promise.resolve({ success: true });
      };
      const { response } = await submit("leanprover/lean4:v4.35.0\n", 200, { rateLimit });
      expect(response.status).toBe(422);
      expect(keys.filter((key) => key === "submission-attempt:alice")).toHaveLength(5);
      const accepted: string[] = [];
      await submit("leanprover/lean4:v4.36.0\n", 200, {
        rateLimit: (key) => {
          accepted.push(key);
          return Promise.resolve({ success: true });
        },
      });
      expect(accepted.filter((key) => key === "submission-attempt:alice")).toHaveLength(1);
    });

    it("refuses an exhausted login before reading GitHub", async () => {
      const { response, state } = await submit("leanprover/lean4:v4.37.0\n", 200, {
        rateLimit: (key) => Promise.resolve({ success: !key.startsWith("submission-attempt:") }),
      });
      expect(response.status).toBe(429);
      expect(state.events).toHaveLength(0);
    });

    it("only logs a refusal when the kill switch selects log_only", async () => {
      const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
      try {
        const { response, state } = await submit("leanprover/lean4:v4.35.0\n", 200, {
          env: { ...ENV, SOURCE_TOOLCHAIN_CHECK_MODE: "log_only" },
        });
        expect(response.status).toBe(202);
        expect(state.events).toHaveLength(4);
        expect(warn).toHaveBeenCalledWith(JSON.stringify({
          event: "source_toolchain_check_would_refuse",
          requested_toolchain: "leanprover/lean4:v4.35.0",
          supported_toolchains: ["leanprover/lean4:v4.36.0", "leanprover/lean4:v4.37.0"],
        }));
      } finally {
        warn.mockRestore();
      }
    });

    it("admits the submission when the check throws an unexpected error", async () => {
      const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
      try {
        const { response, state } = await submit("leanprover/lean4:v4.35.0\n", 200, {
          github: (real) => {
            vi.spyOn(real, "verifySourceToolchain").mockRejectedValue(new TypeError("unexpected"));
            return real;
          },
        });
        expect(response.status).toBe(202);
        expect(state.events).toHaveLength(4);
        expect(warn).toHaveBeenCalledWith(JSON.stringify({ event: "source_toolchain_check_skipped", reason: "check_failed" }));
      } finally {
        warn.mockRestore();
      }
    });

    it("leaves the decision to evaluation when the source tree cannot be read", async () => {
      const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
      try {
        const { response, state } = await submit("leanprover/lean4:v4.35.0\n", 503);
        expect(response.status).toBe(202);
        expect(state.events).toHaveLength(4);
        expect(warn).toHaveBeenCalledWith(JSON.stringify({ event: "source_toolchain_check_skipped", reason: "provider_503" }));
      } finally {
        warn.mockRestore();
      }
    });
  });

  it("returns the original submission for the same exact identity under a fresh grant", async () => {
    const state = new MemoryState();
    let currentChallenge = "";
    const upstream = vi.fn<typeof fetch>((input) => {
      const url = input instanceof Request ? input.url : input.toString();
      if (url.includes("/gists/abcde")) return Promise.resolve(Response.json({
        public: false,
        owner: { id: 42, login: "alice" },
        files: { "lean-eval-proof.txt": { truncated: false, content: currentChallenge } },
      }));
      if (url.includes("/git/ref/tags/")) {
        return Promise.resolve(Response.json({ object: { type: "commit", sha: SUBMISSION.source_commit } }));
      }
      if (url.endsWith(`/git/commits/${SUBMISSION.source_commit}`)) {
        return Promise.resolve(Response.json({ sha: SUBMISSION.source_commit }));
      }
      if (url.endsWith("/repos/alice/proofs")) {
        return Promise.resolve(Response.json({ full_name: "alice/proofs", private: true }));
      }
      return Promise.reject(new Error(`unexpected provider request: ${url}`));
    });
    const github = new GitHubProvider(
      upstream, undefined, upstream, undefined, undefined, undefined, intakeBenchmarkFetch, upstream,
    );
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
    const responses: Response[] = [];
    for (const offset of [0, 1]) {
      const challenge = makeAgentChallenge({
        login: "alice",
        source_repository: SUBMISSION.source_repository,
        source_commit: SUBMISSION.source_commit,
        gist_id: "abcde",
      }, Math.floor(NOW_MS / 1000) + offset);
      currentChallenge = await signToken(SECRET, challenge);
      responses.push(await handleRequest(
        jsonRequest("/api/v1/agent/submissions", {
          challenge: currentChallenge,
          submission: INTAKE_SUBMISSION,
        }),
        ENV,
        LIFECYCLE,
        { now: () => NOW_MS + offset * 1_000, provider: github, state, dispatch },
      ));
    }

    expect(responses.map((response) => response.status)).toEqual([202, 200]);
    const first = await responses[0]?.json<{ submission_id: string }>();
    await expect(responses[1]?.json()).resolves.toMatchObject({
      status: "already_submitted",
      submission_id: first?.submission_id,
    });
    expect(state.events).toHaveLength(4);
    expect(state.views).toHaveLength(1);
    expect(dispatch).toHaveBeenCalledOnce();
  });

  it("rejects a fifth active submission for one owner without mutating State", async () => {
    const state = new MemoryState();
    let currentChallenge = "";
    let currentCommit = "";
    const upstream = vi.fn<typeof fetch>((input) => {
      const url = input instanceof Request ? input.url : input.toString();
      if (url.includes("/gists/abcde")) return Promise.resolve(Response.json({
        public: false,
        owner: { id: 42, login: "alice" },
        files: { "lean-eval-proof.txt": { truncated: false, content: currentChallenge } },
      }));
      if (url.includes("/git/ref/tags/")) {
        return Promise.resolve(Response.json({ object: { type: "commit", sha: currentCommit } }));
      }
      if (url.endsWith(`/git/commits/${currentCommit}`)) {
        return Promise.resolve(Response.json({ sha: currentCommit }));
      }
      if (url.endsWith("/repos/alice/proofs")) {
        return Promise.resolve(Response.json({ full_name: "alice/proofs", private: true }));
      }
      return Promise.reject(new Error(`unexpected provider request: ${url}`));
    });
    const github = new GitHubProvider(
      upstream, undefined, upstream, undefined, undefined, undefined, intakeBenchmarkFetch, upstream,
    );
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
    const responses: Response[] = [];
    for (let index = 0; index <= ACTIVE_SUBMISSION_LIMIT; index += 1) {
      currentCommit = index.toString(16).padStart(40, "0");
      const challenge = makeAgentChallenge({
        login: "alice",
        source_repository: SUBMISSION.source_repository,
        source_commit: currentCommit,
        gist_id: "abcde",
      }, Math.floor(NOW_MS / 1000) + index);
      currentChallenge = await signToken(SECRET, challenge);
      responses.push(await handleRequest(
        jsonRequest("/api/v1/agent/submissions", {
          challenge: currentChallenge,
          submission: { ...INTAKE_SUBMISSION, source_commit: currentCommit },
        }),
        ENV,
        LIFECYCLE,
        { now: () => NOW_MS + index * 1_000, provider: github, state, dispatch },
      ));
    }

    expect(responses.map((response) => response.status)).toEqual([202, 202, 202, 202, 429]);
    const limitedResponse = responses[4];
    if (limitedResponse === undefined) throw new Error("missing limited response");
    const limitedBody = await limitedResponse.json();
    expect(limitedBody).toMatchObject({
      error: "owner_active_submission_limit",
      limit: ACTIVE_SUBMISSION_LIMIT,
    });
    expect([...limitedResponse.headers.entries()]).toContainEqual(["retry-after", "300"]);
    expect(state.events).toHaveLength(ACTIVE_SUBMISSION_LIMIT * 4);
    expect(state.views).toHaveLength(ACTIVE_SUBMISSION_LIMIT);
    expect(dispatch).toHaveBeenCalledTimes(ACTIVE_SUBMISSION_LIMIT);
  });

  it("requires an authenticated owner and same-origin mutation", async () => {
    const authenticated: BrowserSession = {
      kind: "browser_session",
      login: "alice",
      github_id: 42,
      issued_at: Math.floor(NOW_MS / 1000),
      expires_at: Math.floor(NOW_MS / 1000) + 3600,
    };
    const token = await signToken(SECRET, authenticated);
    const response = await handleRequest(
      new Request("https://submit.test/api/v1/browser/submission-grants", {
        method: "POST",
        headers: { cookie: `lean_eval_session=${token}`, origin: "https://evil.test" },
      }),
      ENV,
      LIFECYCLE,
      { now: () => NOW_MS, state: new MemoryState() },
    );
    expect(response.status).toBe(401);
  });

  it("fails browser intake before State when the workflow App cannot read the repository", async () => {
    const state = new MemoryState();
    const authenticated: BrowserSession = {
      kind: "browser_session",
      login: "alice",
      github_id: 42,
      issued_at: Math.floor(NOW_MS / 1000),
      expires_at: Math.floor(NOW_MS / 1000) + 3600,
    };
    const sessionToken = await signToken(SECRET, authenticated);
    const grant = makeSubmissionGrant("alice", Math.floor(NOW_MS / 1000));
    const grantToken = await signToken(SECRET, grant);
    const sourceReader = vi.fn<typeof fetch>((input, init) => {
      const url = input instanceof Request ? input.url : input.toString();
      if (url.endsWith(`/git/commits/${SUBMISSION.source_commit}`)) {
        expect(new Headers(init?.headers).get("x-lean-eval-expected-commit"))
          .toBe(SUBMISSION.source_commit);
        return Promise.resolve(Response.json({ sha: SUBMISSION.source_commit }));
      }
      return Promise.resolve(Response.json({ full_name: "alice/proofs", private: true }));
    });
    const workflowReader = vi.fn<typeof fetch>(() =>
      Promise.resolve(Response.json({ message: "Not Found" }, { status: 404 })));
    const provider = new GitHubProvider(
      undefined,
      undefined,
      sourceReader,
      undefined,
      undefined,
      undefined,
      intakeBenchmarkFetch,
      workflowReader,
    );
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
    const response = await handleRequest(
      new Request("https://submit.test/api/v1/browser/submissions", {
        method: "POST",
        headers: {
          "content-type": "application/json",
          cookie: `lean_eval_session=${sessionToken}`,
          origin: "https://submit.test",
        },
        body: JSON.stringify({ grant: grantToken, submission: INTAKE_SUBMISSION }),
      }),
      ENV,
      LIFECYCLE,
      { now: () => NOW_MS, provider, state, dispatch },
    );
    expect(response.status).toBe(422);
    expect(await response.json()).toMatchObject({
      error: "source_not_found",
      stage: "source_repository_verification",
      provider_status: 404,
      provider_operation: "workflow source reader repository response",
    });
    expect(response.headers.get("x-request-id")).toMatch(/^[0-9a-f-]{36}$/u);
    expect(sourceReader).toHaveBeenCalled();
    expect(workflowReader).toHaveBeenCalledOnce();
    expect(state.events).toHaveLength(0);
    expect(state.views).toHaveLength(0);
    expect(state.outbox).toHaveLength(0);
    expect(dispatch).not.toHaveBeenCalled();

    workflowReader.mockImplementation(() =>
      Promise.resolve(Response.json({ message: "Validation Failed" }, { status: 422 })));
    const invalidProviderResponse = await handleRequest(
      new Request("https://submit.test/api/v1/browser/submissions", {
        method: "POST",
        headers: {
          "content-type": "application/json",
          cookie: `lean_eval_session=${sessionToken}`,
          origin: "https://submit.test",
        },
        body: JSON.stringify({ grant: grantToken, submission: INTAKE_SUBMISSION }),
      }),
      ENV,
      LIFECYCLE,
      { now: () => NOW_MS, provider, state, dispatch },
    );
    expect(invalidProviderResponse.status).toBe(503);
    expect(await invalidProviderResponse.json()).toMatchObject({
      error: "provider_unavailable",
      stage: "source_repository_verification",
      provider_status: 422,
      provider_operation: "workflow source reader repository response",
    });
  });

  it("fails headless intake before State when the legacy workflow reader cannot read the repository", async () => {
    const state = new MemoryState();
    const grant = makeAgentChallenge({
      login: "alice",
      source_repository: SUBMISSION.source_repository,
      source_commit: SUBMISSION.source_commit,
      gist_id: "abcde",
    }, Math.floor(NOW_MS / 1000));
    const challenge = await signToken(SECRET, grant);
    const anonymousFetch = vi.fn<typeof fetch>((input) => {
      const url = input instanceof Request ? input.url : input.toString();
      if (!url.endsWith("/gists/abcde")) {
        return Promise.reject(new Error(`unexpected anonymous request: ${url}`));
      }
      return Promise.resolve(Response.json({
        public: false,
        owner: { id: 42, login: "alice" },
        files: { "lean-eval-proof.txt": { truncated: false, content: challenge } },
      }));
    });
    const sourceReader = vi.fn<typeof fetch>((input, init) => {
      const url = input instanceof Request ? input.url : input.toString();
      if (url.includes("/git/ref/tags/")) {
        return Promise.resolve(Response.json({
          object: { type: "commit", sha: SUBMISSION.source_commit },
        }));
      }
      if (url.endsWith(`/git/commits/${SUBMISSION.source_commit}`)) {
        expect(new Headers(init?.headers).get("x-lean-eval-expected-commit"))
          .toBe(SUBMISSION.source_commit);
        return Promise.resolve(Response.json({ sha: SUBMISSION.source_commit }));
      }
      return Promise.resolve(Response.json({ full_name: "alice/proofs", private: true }));
    });
    const workflowReader = vi.fn<typeof fetch>(() =>
      Promise.resolve(Response.json({ message: "Not Found" }, { status: 404 })));
    const github = new GitHubProvider(
      anonymousFetch,
      undefined,
      sourceReader,
      undefined,
      undefined,
      undefined,
      intakeBenchmarkFetch,
      workflowReader,
    );
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
    const response = await handleRequest(
      jsonRequest("/api/v1/agent/submissions", { challenge, submission: INTAKE_SUBMISSION }),
      ENV,
      LIFECYCLE,
      { now: () => NOW_MS, provider: github, state, dispatch },
    );
    expect(response.status).toBe(422);
    expect(sourceReader).toHaveBeenCalled();
    expect(workflowReader).toHaveBeenCalledOnce();
    expect(state.events).toHaveLength(0);
    expect(state.views).toHaveLength(0);
    expect(state.outbox).toHaveLength(0);
    expect(dispatch).not.toHaveBeenCalled();
  });
});

describe("scheduled dispatch reconciliation in workerd", () => {
  it("routes the real scheduled State adapter through the shared budget", async () => {
    const responses = [
      ...stateAppTokenReplies(),
      Response.json({ object: { sha: "1".repeat(40) } }),
      Response.json({ tree: { sha: "2".repeat(40) } }),
    ];
    const stateFetch = vi.fn<GitHubFetch>(() => {
      const response = responses.shift();
      if (response === undefined) throw new Error("unexpected State request");
      return Promise.resolve(response);
    });
    const budget = new ScheduledSubrequestBudget(4);

    await expect(handleScheduled(
      { ...ENV, ...(await stateAppEnv()) },
      NOW_MS,
      {
        stateFetch,
        scheduledSubrequestBudget: budget,
        dispatch: () => Promise.resolve(),
      },
    )).rejects.toBeInstanceOf(ScheduledSubrequestBudgetError);

    expect(stateFetch).toHaveBeenCalledTimes(4);
    expect(budget.remaining).toBe(0);
  });

  it("logs and leaves due work pending when a full item reserve is unavailable", async () => {
    const state = new MemoryState();
    const scheduledTime = (Math.floor(NOW_MS / (256 * 60_000)) * 256 + 1) * 60_000;
    const submissionId = "019debcf-cb48-7000-8000-000000000001";
    const view = pendingView(submissionId, new Date(scheduledTime - 60_000).toISOString());
    state.views.set(submissionId, view);
    state.outbox.set(submissionId, {
      schema_version: 1,
      submission_id: submissionId,
      owner_login: view.owner_login,
      submission: view.submission,
      attempts: 0,
      next_attempt_at: new Date(scheduledTime - 1).toISOString(),
      workflow_ref: view.dispatch.workflow_ref,
    });
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
    const log = vi.spyOn(console, "error").mockImplementation(() => undefined);

    await handleScheduled(ENV, scheduledTime, {
      state,
      dispatch,
      scheduledSubrequestBudget: new ScheduledSubrequestBudget(154),
    });

    expect(dispatch).not.toHaveBeenCalled();
    expect(state.outbox).toHaveLength(1);
    expect(log).toHaveBeenCalledWith(expect.stringContaining("scheduled_dispatch_budget_deferred"));
    log.mockRestore();
  });

  it("does not read or mutate State while intake is disabled", async () => {
    const state = new MemoryState();
    const list = vi.spyOn(state, "listDispatchOutbox");
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
    await handleScheduled(
      { ...ENV, INTAKE_ENABLED: "false" },
      NOW_MS,
      { state, dispatch },
    );
    expect(list).not.toHaveBeenCalled();
    expect(dispatch).not.toHaveBeenCalled();
  });

  it("does not reconcile ordinary outboxes at the exact lease expiry", async () => {
    const issuedAt = Math.floor(NOW_MS / 1000);
    const expiresAt = issuedAt + 900;
    const targetCommit = "a".repeat(40);
    const state = new MemoryState();
    const list = vi.spyOn(state, "listDispatchOutbox");
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
    await handleScheduled(
      {
        ...ENV,
        DEPLOYED_COMMIT: targetCommit,
        DEPLOYMENT_ENVIRONMENT: "production",
        INTAKE_ENABLEMENT_MODE: "leased",
        INTAKE_LEASE_CONTROLLER_COMMIT: targetCommit,
        INTAKE_LEASE_CONTROLLER_RUN_ATTEMPT: "1",
        INTAKE_LEASE_CONTROLLER_RUN_ID: "123456",
        INTAKE_LEASE_EVENT_ID: "019debcf-f258-7000-8000-000000000001",
        INTAKE_LEASE_EXPIRES_AT: String(expiresAt),
        INTAKE_LEASE_ISSUED_AT: String(issuedAt),
        INTAKE_LEASE_NONCE_DIGEST: "b".repeat(64),
        INTAKE_LEASE_STATE_COMMIT: "d".repeat(40),
        INTAKE_LEASE_TARGET_COMMIT: targetCommit,
      },
      expiresAt * 1000,
      { now: () => expiresAt * 1000, state, dispatch },
    );
    expect(list).not.toHaveBeenCalled();
    expect(dispatch).not.toHaveBeenCalled();
  });

  it("reads one bounded shard and clears a due outbox after successful dispatch", async () => {
    const state = new MemoryState();
    const scheduledTime = (Math.floor(NOW_MS / (256 * 60_000)) * 256 + 1) * 60_000;
    const submissionId = "019debcf-cb48-7000-8000-000000000001";
    const view = pendingView(submissionId, new Date(scheduledTime - 60_000).toISOString(), 1, "failed");
    state.views.set(submissionId, view);
    state.outbox.set(submissionId, {
      schema_version: 1,
      submission_id: submissionId,
      owner_login: "alice",
      submission: SUBMISSION,
      attempts: 1,
      next_attempt_at: new Date(scheduledTime - 1).toISOString(),
      workflow_ref: view.dispatch.workflow_ref,
    });
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
    await handleScheduled(ENV, scheduledTime, { state, dispatch });
    expect(dispatch).toHaveBeenCalledOnce();
    expect(state.views.get(submissionId)?.dispatch).toMatchObject({ status: "succeeded", attempts: 2 });
    expect(state.outbox).toHaveLength(0);
  });

  it("reconciles due entries while the scheduled budget retains a full-item reserve", async () => {
    const state = new MemoryState();
    const scheduledTime = (Math.floor(NOW_MS / (256 * 60_000)) * 256 + 1) * 60_000;
    for (let index = 0; index < 3; index += 1) {
      const submissionId = `019debcf-cb48-7000-8000-000000000${String(index)}01`;
      const view = pendingView(submissionId, new Date(scheduledTime - 60_000).toISOString());
      state.views.set(submissionId, view);
      state.outbox.set(submissionId, {
        schema_version: 1,
        submission_id: submissionId,
        owner_login: view.owner_login,
        submission: view.submission,
        attempts: 0,
        next_attempt_at: new Date(scheduledTime - 1).toISOString(),
        workflow_ref: view.dispatch.workflow_ref,
      });
    }
    const list = vi.spyOn(state, "listDispatchOutbox");
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());

    await handleScheduled(ENV, scheduledTime, { state, dispatch });

    expect(list).toHaveBeenCalledOnce();
    expect(list.mock.calls[0]?.[0]).toBe("01");
    expect(list.mock.calls[0]?.[2]).toBe(32);
    expect(dispatch).toHaveBeenCalledTimes(3);
    expect(state.outbox).toHaveLength(0);
  });

  it("does not reinterpret a failed success-state write as a provider failure", async () => {
    const state = new MemoryState();
    const scheduledTime = (Math.floor(NOW_MS / (256 * 60_000)) * 256 + 1) * 60_000;
    const submissionId = "019debcf-cb48-7000-8000-000000000001";
    const view = pendingView(submissionId, new Date(scheduledTime - 60_000).toISOString());
    state.views.set(submissionId, view);
    state.outbox.set(submissionId, {
      schema_version: 1,
      submission_id: submissionId,
      owner_login: view.owner_login,
      submission: view.submission,
      attempts: 0,
      next_attempt_at: new Date(scheduledTime - 1).toISOString(),
      workflow_ref: view.dispatch.workflow_ref,
    });
    const update = vi.spyOn(state, "updateDispatch").mockRejectedValue(new Error("State unavailable"));
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());

    await expect(handleScheduled(ENV, scheduledTime, { state, dispatch })).rejects.toThrow("State unavailable");

    expect(dispatch).toHaveBeenCalledOnce();
    expect(update).toHaveBeenCalledOnce();
    expect(state.outbox).toHaveLength(1);
  });

  it("removes an ordinary outbox after its terminal retry bound", async () => {
    const state = new MemoryState();
    const scheduledTime = (Math.floor(NOW_MS / (256 * 60_000)) * 256 + 1) * 60_000;
    const submissionId = "019debcf-cb48-7000-8000-000000000001";
    const view = pendingView(
      submissionId,
      new Date(scheduledTime - 60_000).toISOString(),
      32,
      "failed",
    );
    state.views.set(submissionId, view);
    state.outbox.set(submissionId, {
      schema_version: 1,
      submission_id: submissionId,
      owner_login: view.owner_login,
      submission: view.submission,
      attempts: 32,
      next_attempt_at: new Date(scheduledTime - 1).toISOString(),
      workflow_ref: view.dispatch.workflow_ref,
    });
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
    const log = vi.spyOn(console, "error").mockImplementation(() => undefined);

    await handleScheduled(ENV, scheduledTime, { state, dispatch });

    expect(dispatch).not.toHaveBeenCalled();
    expect(state.outbox).toHaveLength(0);
    expect(log).toHaveBeenCalledWith(expect.stringContaining("submission_dispatch_terminal_retry_exhausted"));
    log.mockRestore();
  });

  it("does not let a canary-looking model label bypass production reconciliation", async () => {
    const state = new MemoryState();
    const scheduledTime = (Math.floor(NOW_MS / (256 * 60_000)) * 256 + 1) * 60_000;
    const submissionId = "019debcf-cb48-7000-8000-000000000001";
    const submission = {
      ...SUBMISSION,
      declared_model: "lean-eval automatic staging promotion canary v3",
    };
    const view = {
      ...pendingView(submissionId, new Date(scheduledTime - 60_000).toISOString(), 1, "failed"),
      submission,
    } satisfies SubmissionView;
    state.views.set(submissionId, view);
    state.outbox.set(submissionId, {
      schema_version: 1,
      submission_id: submissionId,
      owner_login: "alice",
      submission,
      attempts: 1,
      next_attempt_at: new Date(scheduledTime - 1).toISOString(),
      workflow_ref: view.dispatch.workflow_ref,
    });
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
    await handleScheduled({
      ...ENV,
      DEPLOYMENT_ENVIRONMENT: "production",
      STATE_REPOSITORY: "leanprover/lean-eval-state",
    }, scheduledTime, { state, dispatch });
    expect(dispatch).toHaveBeenCalledOnce();
    expect(state.outbox).toHaveLength(0);
  });
});

describe("automatic staging promotion canary in workerd", () => {
  const commit = "c".repeat(40);
  const canaryEnv = {
    ...ENV,
    DEPLOYED_COMMIT: commit,
    DISPATCH_WORKFLOW_REF: `lean-eval-dispatch/${commit}`,
    INTAKE_ENABLED: "false",
    PROMOTION_CANARY_ENABLED: "true",
    READINESS_TOKEN: SECRET,
    STATE_REPOSITORY: "leanprover/lean-eval-state-staging",
  } satisfies RuntimeEnv;
  const canaryBody = {
    schema_version: 2,
    deployed_commit: commit,
    dispatch_ref: `lean-eval-dispatch/${commit}`,
    controller_run_id: "32712345678",
    controller_run_attempt: "1",
  };

  function canaryRequest(): Request {
    return new Request("https://submit.test/internal/v1/promotion-canary", {
      method: "POST",
      headers: {
        authorization: `Bearer ${SECRET}`,
        "content-type": "application/json",
      },
      body: JSON.stringify(canaryBody),
    });
  }

  function canarySource(): ReturnType<typeof vi.fn<typeof fetch>> {
    return vi.fn<typeof fetch>((input) => {
      const url = input instanceof Request ? input.url : input.toString();
      if (url.endsWith("/git/commits/ae38f4d3e4ad2991212135435f54e6640bcc89e7")) {
        return Promise.resolve(Response.json({ sha: "ae38f4d3e4ad2991212135435f54e6640bcc89e7" }));
      }
      return Promise.resolve(Response.json({
        full_name: "kim-em/lean-eval-intake-fixture",
        private: true,
      }));
    });
  }

  function canaryProvider(
    source: ReturnType<typeof vi.fn<typeof fetch>>,
    benchmark: typeof fetch = intakeBenchmarkFetch,
  ): GitHubProvider {
    return new GitHubProvider(
      undefined, undefined, source, undefined, undefined, undefined, benchmark, source,
    );
  }

  it("blocks promotion before State writes when the benchmark catalog is unavailable", async () => {
    const state = new MemoryState();
    const source = canarySource();
    const benchmark = vi.fn<typeof fetch>(() => Promise.resolve(
      Response.json({ error: "broker_unavailable" }, { status: 503 }),
    ));
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
    const response = await handleRequest(canaryRequest(), canaryEnv, LIFECYCLE, {
      provider: canaryProvider(source, benchmark), state, dispatch,
    });
    expect(response.status).toBe(503);
    expect(await response.json()).toMatchObject({
      error: "provider_unavailable", stage: "promotion_canary_benchmark_connectivity",
    });
    expect(benchmark).toHaveBeenCalledOnce();
    expect(source).not.toHaveBeenCalled();
    expect(dispatch).not.toHaveBeenCalled();
    expect(state.views).toHaveLength(0);
    expect(state.outbox).toHaveLength(0);
  });

  it("verifies archived canary catalog access without opening that problem to ordinary intake", async () => {
    const state = new MemoryState();
    const source = canarySource();
    const benchmark = vi.fn<typeof fetch>((input, init) => {
      const url = input instanceof Request ? input.url : input.toString();
      if (url.includes("/contents/manifests/problems/two_plus_two.toml?")) {
        const manifest = [
          'id = "two_plus_two"', 'group = "formalization-evaluation"',
          'status = "archived"', 'visible = false', 'statement_revision = 1', '',
        ].join("\n");
        return Promise.resolve(Response.json({
          type: "file", path: "manifests/problems/two_plus_two.toml",
          encoding: "base64", content: btoa(manifest),
          size: new TextEncoder().encode(manifest).byteLength,
        }));
      }
      return intakeBenchmarkFetch(input, init);
    });
    const github = canaryProvider(source, benchmark);
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
    const response = await handleRequest(canaryRequest(), canaryEnv, LIFECYCLE, {
      provider: github, state, dispatch,
    });
    expect(response.status).toBe(202);
    expect(benchmark).toHaveBeenCalledTimes(2);
    expect(state.views).toHaveLength(1);
    expect(state.outbox).toHaveLength(1);
    await expect(github.resolveIntakeProblem("two_plus_two")).rejects.toMatchObject({
      status: 409, message: "GitHub provider 409: problem_not_open_for_submission",
    });
  });

  it("defers exact synthetic intake to the actual scheduled handler and is idempotent", async () => {
    const state = new MemoryState();
    const source = canarySource();
    const github = canaryProvider(source);
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
    const first = await handleRequest(canaryRequest(), canaryEnv, LIFECYCLE, {
      provider: github,
      state,
      dispatch,
    });
    expect(first.status).toBe(202);
    const firstBody = await first.json<Record<string, unknown>>();
    expect(firstBody).toMatchObject({
      status: "awaiting_scheduled_reconciliation",
      environment: "staging",
      deployed_commit: commit,
      dispatch_ref: `lean-eval-dispatch/${commit}`,
      controller_run_id: "32712345678",
      controller_run_attempt: "1",
      github_connectivity: "verified",
      synthetic_intake: "created",
      cas_contention: "collision_observed_and_retry_applied",
      dispatch_state: "pending",
      workflow_dispatch: "pending",
      scheduled_reconciliation: "pending",
    });
    expect(JSON.stringify(firstBody)).not.toContain("source_repository");
    expect(JSON.stringify(firstBody)).not.toContain("ae38f4d3");
    expect(dispatch).not.toHaveBeenCalled();
    expect(state.outbox).toHaveLength(1);

    const canaryId = String(firstBody.submission_id);
    const canaryMilliseconds = Number.parseInt(
      canaryId.replaceAll("-", "").slice(0, 12),
      16,
    );
    expect(canaryMilliseconds).toBeGreaterThanOrEqual(Date.UTC(2026, 7, 21));
    expect(canaryMilliseconds).toBeLessThan(Date.UTC(2026, 7, 22));
    expect(canaryMilliseconds).toBeGreaterThan(
      Date.parse("2026-08-20T06:47:06.000Z"),
    );
    const unrelatedId = `019debcf-f258-7000-8000-0000000000${canaryId.slice(-2)}`;
    const canaryOutbox = [...state.outbox.values()][0];
    if (canaryOutbox === undefined) throw new Error("canary outbox was not persisted");
    state.outbox.set(unrelatedId, {
      ...canaryOutbox,
      submission_id: unrelatedId,
    });

    const laterCommit = "d".repeat(40);
    await handleScheduled({
      ...canaryEnv,
      DEPLOYED_COMMIT: laterCommit,
      DISPATCH_WORKFLOW_REF: `lean-eval-dispatch/${laterCommit}`,
    }, Date.UTC(2026, 7, 25), { state, dispatch });
    expect(dispatch).toHaveBeenCalledOnce();
    const dispatched = dispatch.mock.calls[0]?.[0];
    expect(dispatched?.url).toContain("/actions/workflows/promotion-canary.yml/dispatches");
    expect(await dispatched?.clone().json()).toEqual({
      ref: `lean-eval-dispatch/${commit}`,
      inputs: {
        workflow_commit: commit,
        submission_id: canaryId,
        controller_run_id: "32712345678",
        controller_run_attempt: "1",
      },
    });
    expect(state.outbox).toHaveLength(1);
    expect(state.outbox.has(unrelatedId)).toBe(true);

    const second = await handleRequest(canaryRequest(), canaryEnv, LIFECYCLE, {
      provider: github,
      state,
      dispatch,
    });
    expect(second.status).toBe(200);
    expect(await second.json()).toMatchObject({
      status: "passed",
      submission_id: firstBody.submission_id,
      synthetic_intake: "idempotent",
      cas_contention: "idempotent_prior_collision_and_retry_proof",
      dispatch_state: "succeeded",
      workflow_dispatch: "accepted_by_github",
      scheduled_reconciliation: "completed",
    });
    expect(state.views).toHaveLength(1);
    expect(dispatch).toHaveBeenCalledOnce();
  });

  it("creates fresh material per workflow attempt and reconciles every prior run", async () => {
    const state = new MemoryState();
    const source = canarySource();
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
    const ids: string[] = [];
    for (const runAttempt of ["1", "2"]) {
      const request = new Request("https://submit.test/internal/v1/promotion-canary", {
        method: "POST",
        headers: {
          authorization: `Bearer ${SECRET}`,
          "content-type": "application/json",
        },
        body: JSON.stringify({ ...canaryBody, controller_run_attempt: runAttempt }),
      });
      const response = await handleRequest(request, canaryEnv, LIFECYCLE, {
        provider: canaryProvider(source),
        state,
        dispatch,
      });
      expect(response.status).toBe(202);
      const body = await response.json<Record<string, unknown>>();
      expect(body.synthetic_intake).toBe("created");
      expect(body.cas_contention).toBe("collision_observed_and_retry_applied");
      ids.push(String(body.submission_id));
    }
    expect(new Set(ids).size).toBe(2);
    expect(state.outbox).toHaveLength(2);
    await handleScheduled(canaryEnv, Date.UTC(2026, 7, 25), { state, dispatch });
    expect(dispatch).toHaveBeenCalledTimes(2);
    expect(state.outbox).toHaveLength(0);
  });

  it("reconciles one complete fixed-shard canary scan when operations are in-memory", async () => {
    const state = new MemoryState();
    const source = canarySource();
    const github = canaryProvider(source);
    for (let index = 0; index < 21; index += 1) {
      const request = new Request("https://submit.test/internal/v1/promotion-canary", {
        method: "POST",
        headers: {
          authorization: `Bearer ${SECRET}`,
          "content-type": "application/json",
        },
        body: JSON.stringify({ ...canaryBody, controller_run_id: String(1000 + index) }),
      });
      const response = await handleRequest(request, canaryEnv, LIFECYCLE, {
        provider: github,
        state,
        dispatch: () => Promise.resolve(),
      });
      expect(response.status).toBe(202);
    }
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
    await handleScheduled(canaryEnv, Date.UTC(2026, 7, 25), { state, dispatch });
    expect(dispatch).toHaveBeenCalledTimes(21);
    expect(state.outbox).toHaveLength(0);
  });

  it("records a failed no-op dispatch and reports it without claiming success", async () => {
    const state = new MemoryState();
    const source = canarySource();
    const github = canaryProvider(source);
    const failedDispatch = vi.fn<(request: Request) => Promise<void>>(() =>
      Promise.reject(new Error("source-free test failure")));
    await handleRequest(canaryRequest(), canaryEnv, LIFECYCLE, {
      provider: github,
      state,
      dispatch: failedDispatch,
    });
    await handleScheduled(canaryEnv, Date.UTC(2026, 7, 25), {
      state,
      dispatch: failedDispatch,
    });
    const response = await handleRequest(canaryRequest(), canaryEnv, LIFECYCLE, {
      provider: github,
      state,
      dispatch: failedDispatch,
    });
    expect(response.status).toBe(202);
    expect(await response.json()).toMatchObject({
      status: "dispatch_failed",
      dispatch_state: "failed",
      workflow_dispatch: "retry_pending",
      scheduled_reconciliation: "retry_pending",
    });
  });

  it("terminally removes an exact canary outbox after the bounded retry limit", async () => {
    const state = new MemoryState();
    const source = canarySource();
    const response = await handleRequest(canaryRequest(), canaryEnv, LIFECYCLE, {
      provider: canaryProvider(source),
      state,
      dispatch: () => Promise.resolve(),
    });
    const submissionId = String((await response.json<Record<string, unknown>>()).submission_id);
    const view = state.views.get(submissionId);
    const outbox = state.outbox.get(submissionId);
    if (!view || !outbox) throw new Error("canary material was not persisted");
    state.views.set(submissionId, {
      ...view,
      dispatch: {
        ...view.dispatch,
        status: "failed",
        attempts: 32,
        last_error_code: "dispatch_provider_unavailable",
      },
    });
    state.outbox.set(submissionId, {
      ...outbox,
      attempts: 32,
      next_attempt_at: "2026-08-20T00:00:00.000Z",
    });
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
    const log = vi.spyOn(console, "error").mockImplementation(() => undefined);
    await handleScheduled(canaryEnv, Date.UTC(2026, 7, 25), { state, dispatch });
    expect(dispatch).not.toHaveBeenCalled();
    expect(state.outbox.has(submissionId)).toBe(false);
    expect(log).toHaveBeenCalledWith(expect.stringContaining("promotion_canary_terminal_retry_exhausted"));
    log.mockRestore();
  });

  it("contains canary scheduler errors and still reconciles ordinary staging intake", async () => {
    const state = new MemoryState();
    const source = canarySource();
    await handleRequest(canaryRequest(), canaryEnv, LIFECYCLE, {
      provider: canaryProvider(source),
      state,
      dispatch: () => Promise.resolve(),
    });
    const exactCanary = [...state.outbox.values()][0];
    if (exactCanary === undefined) throw new Error("canary outbox was not persisted");
    state.outbox.clear();
    const corruptCanaryId = "019debcf-cb48-7000-8000-0000000000ca";
    state.outbox.set(corruptCanaryId, { ...exactCanary, submission_id: corruptCanaryId });

    const ordinaryId = "019debcf-f258-7000-8000-0000000000ca";
    const ordinary = pendingView(ordinaryId, "2026-08-20T00:00:00.000Z");
    const workflowRef = `lean-eval-dispatch/${commit}`;
    const ordinaryView = {
      ...ordinary,
      owner_login: "kim-em",
      dispatch: { ...ordinary.dispatch, workflow_ref: workflowRef },
    } satisfies SubmissionView;
    state.views.set(ordinaryId, ordinaryView);
    state.outbox.set(ordinaryId, {
      schema_version: 1,
      submission_id: ordinaryId,
      owner_login: ordinaryView.owner_login,
      submission: ordinaryView.submission,
      attempts: 0,
      next_attempt_at: ordinaryView.accepted_at,
      workflow_ref: workflowRef,
    });
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
    const log = vi.spyOn(console, "error").mockImplementation(() => undefined);
    await handleScheduled(
      { ...canaryEnv, INTAKE_ENABLED: "true" },
      1_787_624_280_000,
      { state, dispatch },
    );
    expect(log).toHaveBeenCalledWith(expect.stringContaining("promotion_canary_scheduled_scan_failed"));
    expect(dispatch).toHaveBeenCalledOnce();
    expect(dispatch.mock.calls[0]?.[0].url).toContain("/submission.yml/dispatches");
    expect(state.outbox.has(ordinaryId)).toBe(false);
    expect(state.outbox.has(corruptCanaryId)).toBe(true);
    log.mockRestore();
  });

  it("builds only the dedicated source-free canary dispatch contract", async () => {
    const request = buildPromotionCanaryDispatchRequest(
      "leanprover/lean-eval-submissions",
      `lean-eval-dispatch/${commit}`,
      "019debcf-cb48-7000-8000-0000000000ca",
      "32712345678",
      "3",
    );
    expect(request.url).toContain("/promotion-canary.yml/dispatches");
    const body = await request.json<Record<string, unknown>>();
    expect(JSON.stringify(body)).not.toMatch(/source|archive|audit|evaluation|result/iu);
    expect(() => buildPromotionCanaryDispatchRequest(
      "leanprover/lean-eval-submissions",
      `lean-eval-dispatch/${commit}`,
      "019debcf-cb48-7000-8000-000000000001",
      "32712345678",
      "3",
    )).toThrow(/identity/iu);
  });

  it("hides the route from production even with the staging flag and readiness token", async () => {
    const state = new MemoryState();
    const list = vi.spyOn(state, "listDispatchOutbox");
    const dispatch = vi.fn<(request: Request) => Promise<void>>(() => Promise.resolve());
    const productionEnv = { ...canaryEnv, DEPLOYMENT_ENVIRONMENT: "production" } as const;
    const response = await handleRequest(
      canaryRequest(),
      productionEnv,
      LIFECYCLE,
      { state },
    );
    expect(response.status).toBe(404);
    expect(state.views).toHaveLength(0);
    await handleScheduled(productionEnv, Date.UTC(2026, 7, 25), { state, dispatch });
    expect(list).not.toHaveBeenCalled();
    expect(dispatch).not.toHaveBeenCalled();
  });

  it("fails closed when the request is unauthenticated or the immutable ref is not exact", async () => {
    const state = new MemoryState();
    const unauthenticated = await handleRequest(
      new Request("https://submit.test/internal/v1/promotion-canary", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(canaryBody),
      }),
      canaryEnv,
      LIFECYCLE,
      { state, dispatch: () => Promise.resolve() },
    );
    expect(unauthenticated.status).toBe(404);
    const noncanonical = await handleRequest(
      new Request("https://submit.test/internal/v1/promotion-canary", {
        method: "POST",
        headers: {
          authorization: `Bearer ${SECRET}`,
          "content-type": "application/json",
        },
        body: JSON.stringify({ ...canaryBody, source_repository: "attacker/repository" }),
      }),
      canaryEnv,
      LIFECYCLE,
      { state, dispatch: () => Promise.resolve() },
    );
    expect(noncanonical.status).toBe(400);
    const invalidRun = await handleRequest(
      new Request("https://submit.test/internal/v1/promotion-canary", {
        method: "POST",
        headers: {
          authorization: `Bearer ${SECRET}`,
          "content-type": "application/json",
        },
        body: JSON.stringify({ ...canaryBody, controller_run_attempt: "000001" }),
      }),
      canaryEnv,
      LIFECYCLE,
      { state, dispatch: () => Promise.resolve() },
    );
    expect(invalidRun.status).toBe(400);
    const misbound = await handleRequest(
      canaryRequest(),
      { ...canaryEnv, DISPATCH_WORKFLOW_REF: `lean-eval-dispatch/${"d".repeat(40)}` },
      LIFECYCLE,
      { state, dispatch: () => Promise.resolve() },
    );
    expect(misbound.status).toBe(503);
    expect(state.views).toHaveLength(0);
  });
});

describe("browser OAuth and owner routes in workerd", () => {
  it("verifies and discards the OAuth token before atomically consuming bound state", async () => {
    const state = new MemoryState();
    const oauthToken = "oauth-token-never-persisted";
    const upstream = vi.fn<typeof fetch>((input, init) => {
      const url = typeof input === "string"
        ? input
        : input instanceof URL
          ? input.toString()
          : input.url;
      if (url === "https://github.com/login/oauth/access_token") {
        const body = init?.body;
        if (!(body instanceof URLSearchParams)) throw new Error("OAuth body was not form encoded");
        expect(body.toString()).toContain("code=abcdefgh");
        return Promise.resolve(Response.json({ access_token: oauthToken, token_type: "bearer" }));
      }
      if (url === "https://api.github.com/user") {
        expect(new Headers(init?.headers).get("authorization")).toBe(`Bearer ${oauthToken}`);
        return Promise.resolve(Response.json({ id: 42, login: "Alice" }));
      }
      return Promise.reject(new Error(`unexpected provider request: ${url}`));
    });
    const oauthEnv: RuntimeEnv = {
      ...ENV,
      BROWSER_SUCCESS_URL: "/preview/",
      GITHUB_OAUTH_CLIENT_ID: "client-id",
      GITHUB_OAUTH_CLIENT_SECRET: "client-secret",
      OAUTH_CALLBACK_URL: "https://submit.test/api/v1/oauth/callback",
    };
    const start = await handleRequest(
      new Request("https://submit.test/api/v1/oauth/start?return_to=%2Frelease%2F"),
      oauthEnv,
      LIFECYCLE,
      { now: () => NOW_MS, provider: new GitHubProvider(upstream), state },
    );
    expect(start.status).toBe(302);
    const location = new URL(start.headers.get("location") ?? "");
    const signedState = location.searchParams.get("state") ?? "";
    expect(signedState).not.toBe("");
    const startCookies = start.headers.getSetCookie();
    expect(startCookies).toHaveLength(2);
    const boundCookie = /lean_eval_oauth_state=([^;]+)/u.exec(startCookies[0] ?? "")?.[1] ?? "";
    expect(boundCookie).toBe(signedState);
    expect(startCookies[1]).toBe("lean_eval_oauth_return=/release/?oauth=success; Path=/; Max-Age=600; HttpOnly; Secure; SameSite=Lax");

    const untrustedReturn = await handleRequest(
      new Request("https://submit.test/api/v1/oauth/start?return_to=https%3A%2F%2Fattacker.test%2F"),
      oauthEnv,
      LIFECYCLE,
      { now: () => NOW_MS, provider: new GitHubProvider(upstream), state },
    );
    expect(untrustedReturn.headers.getSetCookie()[1]).toBe(
      "lean_eval_oauth_return=/preview/; Path=/; Max-Age=600; HttpOnly; Secure; SameSite=Lax",
    );

    const callbackUrl = new URL(oauthEnv.OAUTH_CALLBACK_URL ?? "");
    callbackUrl.search = new URLSearchParams({ code: "abcdefgh", state: signedState }).toString();
    const callback = await handleRequest(
      new Request(callbackUrl, {
        headers: { cookie: `lean_eval_oauth_state=${boundCookie}; lean_eval_oauth_return=/release/?oauth=success` },
      }),
      oauthEnv,
      LIFECYCLE,
      { now: () => NOW_MS, provider: new GitHubProvider(upstream), state },
    );
    expect(callback.status).toBe(303);
    expect(callback.headers.get("location")).toBe("https://submit.test/release/?oauth=success");
    const callbackCookies = callback.headers.getSetCookie();
    expect(callbackCookies).toHaveLength(3);
    expect(callbackCookies[0]).toMatch(/^lean_eval_session=/u);
    expect(callbackCookies[1]).toBe("lean_eval_oauth_state=deleted; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax");
    expect(callbackCookies[2]).toBe("lean_eval_oauth_return=deleted; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax");
    expect(JSON.stringify(state.events)).not.toContain(oauthToken);
    expect(state.events).toHaveLength(1);
    expect(state.events[0]?.event_type).toBe("authentication.nonce_consumed");

    state.created = false;
    const replay = await handleRequest(
      new Request(callbackUrl, { headers: { cookie: `lean_eval_oauth_state=${boundCookie}` } }),
      oauthEnv,
      LIFECYCLE,
      { now: () => NOW_MS, provider: new GitHubProvider(upstream), state },
    );
    expect(replay.status).toBe(401);
    expect(upstream).toHaveBeenCalledTimes(4);
  });

  it("keeps the legacy reverse publication transition hard-disabled", async () => {
    const state = new MemoryState();
    const submissionId = "019debcf-cb48-7000-8000-000000000001";
    const alice: BrowserSession = {
      kind: "browser_session",
      login: "alice",
      github_id: 42,
      issued_at: Math.floor(NOW_MS / 1000),
      expires_at: Math.floor(NOW_MS / 1000) + 3600,
    };
    const aliceToken = await signToken(SECRET, alice);
    const path = `/api/v1/browser/submissions/${submissionId}/publication-opt-out`;
    const request = () => new Request(
      `https://submit.test${path}`,
      {
        method: "POST",
        headers: {
          cookie: `lean_eval_session=${aliceToken}`,
          origin: "https://submit.test",
        },
      },
    );

    const disabledPage = await handleRequest(
      new Request("https://submit.test/"),
      ENV,
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(await disabledPage.text()).not.toContain('id="release-opt-out"');
    const enabledPage = await handleRequest(
      new Request("https://submit.test/"),
      { ...ENV, RELEASE_OPT_OUT_API_ENABLED: "true" },
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(await enabledPage.text()).not.toContain('id="release-opt-out"');

    for (const env of [ENV, { ...ENV, RELEASE_OPT_OUT_API_ENABLED: "true" }]) {
      const response = await handleRequest(
        request(),
        env,
        LIFECYCLE,
        { now: () => NOW_MS, state },
      );
      expect(response.status).toBe(404);
    }
    expect(state.events).toHaveLength(0);
  });

  it("allows only owner opt-in and schedules a previously accepted result", async () => {
    const state = new MemoryState();
    const submissionId = "019debcf-cb48-7000-8000-000000000011";
    const resultId = `r2_${"1".repeat(64)}`;
    const pending = pendingView(submissionId, "2026-01-30T00:00:00.000Z");
    state.views.set(submissionId, {
      ...pending,
      schema_version: 2,
      submission: { ...pending.submission, publication_choice: "withheld" },
      publication_choice: "withheld",
      archive: { status: "pending" },
      evaluation: {
        status: "accepted",
        event_id: "019debcf-cb48-7000-8000-000000000020",
        occurred_at: "2026-01-31T12:34:56.789Z",
        attempt: 1,
        benchmark_repository: "leanprover/lean-eval",
        benchmark_commit: "b".repeat(40),
        toolchain: "leanprover/lean4:v4.32.0",
        evaluator_version: "test",
      },
      result_id: resultId,
      result_event_id: "019debcf-cb48-7000-8000-000000000021",
    });
    const alice: BrowserSession = {
      kind: "browser_session",
      login: "alice",
      github_id: 42,
      issued_at: Math.floor(NOW_MS / 1000),
      expires_at: Math.floor(NOW_MS / 1000) + 3600,
    };
    const aliceToken = await signToken(SECRET, alice);
    const bobToken = await signToken(SECRET, { ...alice, login: "bob" });
    const path = `/api/v1/browser/submissions/${submissionId}/publication-opt-in`;
    const request = (token: string) => new Request(`https://submit.test${path}`, {
      method: "POST",
      headers: {
        cookie: `lean_eval_session=${token}`,
        origin: "https://submit.test",
      },
    });

    const disabled = await handleRequest(
      request(aliceToken),
      ENV,
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(disabled.status).toBe(404);
    const enabledEnv: RuntimeEnv = {
      ...ENV,
      INTAKE_ENABLED: "false",
      RELEASE_OPT_IN_API_ENABLED: "true",
    };
    const wrongOwner = await handleRequest(
      request(bobToken),
      enabledEnv,
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(wrongOwner.status).toBe(404);

    const optedIn = await handleRequest(
      request(aliceToken),
      enabledEnv,
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(optedIn.status).toBe(200);
    await expect(optedIn.json()).resolves.toMatchObject({
      submission_id: submissionId,
      publication_choice: "scheduled",
      release_schedule: "scheduled",
      status: "opted_in",
    });
    expect(state.events.slice(-2).map((event) => event.event_type)).toEqual([
      "submission.publication_changed",
      "release.scheduled",
    ]);
    expect(state.events.at(-1)).toMatchObject({
      subject_id: resultId,
      payload: {
        result_id: resultId,
        release_at: "2026-03-31T12:34:56.789Z",
      },
    });

    const retry = await handleRequest(
      request(aliceToken),
      enabledEnv,
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    await expect(retry.json()).resolves.toEqual({
      submission_id: submissionId,
      publication_choice: "scheduled",
      release_schedule: "scheduled",
      status: "already_scheduled",
    });
    expect(state.events.slice(-2).map((event) => event.event_type)).toEqual([
      "submission.publication_changed",
      "release.scheduled",
    ]);
  });

  it("records pre-result publication opt-in for normal result-time scheduling", async () => {
    const state = new MemoryState();
    const submissionId = "019debcf-cb48-7000-8000-000000000012";
    const pending = pendingView(submissionId, "2026-01-30T00:00:00.000Z");
    state.views.set(submissionId, {
      ...pending,
      submission: { ...pending.submission, publication_choice: "withheld" },
      publication_choice: "withheld",
    });
    const alice: BrowserSession = {
      kind: "browser_session",
      login: "alice",
      github_id: 42,
      issued_at: Math.floor(NOW_MS / 1000),
      expires_at: Math.floor(NOW_MS / 1000) + 3600,
    };
    const token = await signToken(SECRET, alice);
    const response = await handleRequest(
      new Request(
        `https://submit.test/api/v1/browser/submissions/${submissionId}/publication-opt-in`,
        {
          method: "POST",
          headers: {
            cookie: `lean_eval_session=${token}`,
            origin: "https://submit.test",
          },
        },
      ),
      { ...ENV, RELEASE_OPT_IN_API_ENABLED: "true" },
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    await expect(response.json()).resolves.toMatchObject({
      publication_choice: "scheduled",
      release_schedule: "pending_result",
      status: "opted_in",
    });
    expect(state.events.at(-1)?.event_type).toBe("submission.publication_changed");
    expect(state.views.get(submissionId)?.publication_choice).toBe("scheduled");
  });

  it("fails closed when an accepted scheduled submission has no release schedule", async () => {
    const state = new MemoryState();
    const submissionId = "019debcf-cb48-7000-8000-000000000013";
    const resultId = `r2_${"2".repeat(64)}`;
    const pending = pendingView(submissionId, "2026-01-30T00:00:00.000Z");
    state.views.set(submissionId, {
      ...pending,
      schema_version: 2,
      evaluation: {
        status: "accepted",
        event_id: "019debcf-cb48-7000-8000-000000000020",
        occurred_at: "2026-01-31T12:34:56.789Z",
        attempt: 1,
        benchmark_repository: "leanprover/lean-eval",
        benchmark_commit: "b".repeat(40),
        toolchain: "leanprover/lean4:v4.32.0",
        evaluator_version: "test",
      },
      result_id: resultId,
      result_event_id: "019debcf-cb48-7000-8000-000000000021",
    });
    const token = await signToken(SECRET, {
      kind: "browser_session",
      login: "alice",
      github_id: 42,
      issued_at: Math.floor(NOW_MS / 1000),
      expires_at: Math.floor(NOW_MS / 1000) + 3600,
    });
    const response = await handleRequest(
      new Request(
        `https://submit.test/api/v1/browser/submissions/${submissionId}/publication-opt-in`,
        {
          method: "POST",
          headers: {
            cookie: `lean_eval_session=${token}`,
            origin: "https://submit.test",
          },
        },
      ),
      { ...ENV, RELEASE_OPT_IN_API_ENABLED: "true" },
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(response.status).toBe(409);
    expect(state.events).toHaveLength(0);
  });

  it("explains how to request larger-runner access in owner status", async () => {
    const state = new MemoryState();
    const submissionId = "019debcf-cb48-7000-8000-000000000001";
    const base = acceptedView(submissionId);
    if (base.schema_version !== 2 || base.evaluation.status !== "accepted") throw new Error("expected accepted fixture");
    state.views.set(submissionId, {
      ...base,
      evaluation: {
        event_id: base.evaluation.event_id,
        occurred_at: base.evaluation.occurred_at,
        attempt: base.evaluation.attempt,
        benchmark_repository: base.evaluation.benchmark_repository,
        benchmark_commit: base.evaluation.benchmark_commit,
        toolchain: base.evaluation.toolchain,
        status: "failed",
        reason_code: "large_runner_allowlist_required",
        retryable: false,
      },
    });
    const alice: BrowserSession = {
      kind: "browser_session", login: "alice", github_id: 42,
      issued_at: Math.floor(NOW_MS / 1000), expires_at: Math.floor(NOW_MS / 1000) + 3600,
    };
    const response = await handleRequest(
      new Request(`https://submit.test/api/v1/submissions/${submissionId}`, {
        headers: { authorization: `Bearer ${await signToken(SECRET, alice)}` },
      }),
      ENV, LIFECYCLE, { now: () => NOW_MS, state },
    );
    expect(response.status).toBe(200);
    expect(await response.json()).toMatchObject({
      evaluation: {
        status: "failed",
        reason_code: "large_runner_allowlist_required",
        message: "Your submission appears to need a larger runner. Please ask Kim Morrison (@kim-em) to add your GitHub username to the larger-runner allowlist, then resubmit. This is not a rejection of your proof.",
      },
    });
  });

  it("explains an exceeded evaluation disk limit in owner status", async () => {
    const state = new MemoryState();
    const submissionId = "019debcf-cb48-7000-8000-000000000001";
    const base = acceptedView(submissionId);
    if (base.schema_version !== 2 || base.evaluation.status !== "accepted") throw new Error("expected accepted fixture");
    state.views.set(submissionId, {
      ...base,
      evaluation: {
        event_id: base.evaluation.event_id,
        occurred_at: base.evaluation.occurred_at,
        attempt: base.evaluation.attempt,
        benchmark_repository: base.evaluation.benchmark_repository,
        benchmark_commit: base.evaluation.benchmark_commit,
        toolchain: base.evaluation.toolchain,
        status: "failed",
        reason_code: "evaluation_disk_limit_exceeded",
        retryable: true,
      },
    });
    const alice: BrowserSession = {
      kind: "browser_session", login: "alice", github_id: 42,
      issued_at: Math.floor(NOW_MS / 1000), expires_at: Math.floor(NOW_MS / 1000) + 3600,
    };
    const response = await handleRequest(
      new Request(`https://submit.test/api/v1/submissions/${submissionId}`, {
        headers: { authorization: `Bearer ${await signToken(SECRET, alice)}` },
      }),
      ENV, LIFECYCLE, { now: () => NOW_MS, state },
    );
    expect(response.status).toBe(200);
    expect(await response.json()).toMatchObject({
      evaluation: {
        status: "failed",
        reason_code: "evaluation_disk_limit_exceeded",
        message: "The build exceeded the evaluation disk limit, so the evaluation was stopped. The submission could not be evaluated as submitted; reduce the size of its build output and resubmit.",
      },
    });
  });

  it("returns owner status, appends metadata, and rejects the dormant reverse route", async () => {
    const state = new MemoryState();
    const submissionId = "019debcf-cb48-7000-8000-000000000001";
    state.events.push(
      {
        schema_version: 1,
        event_id: submissionId,
        event_type: "submission.received",
        occurred_at: "2026-01-01T00:00:00.000Z",
        subject_id: submissionId,
        causation_event_id: null,
        actor: { kind: "github", login: "alice" },
        payload: {
          problem_id: "two_plus_two",
          statement_revision: 2,
          declared_model: "Example Model",
          source_repository: "alice/proofs",
          source_commit: "a".repeat(40),
          source_visibility: "private",
          publication_choice: "scheduled",
        },
      },
      {
        schema_version: 1,
        event_id: "019debcf-cb48-7000-8000-000000000002",
        event_type: "submission.metadata_amended",
        occurred_at: "2026-01-01T00:00:01.000Z",
        subject_id: submissionId,
        causation_event_id: submissionId,
        actor: { kind: "github", login: "alice" },
        payload: { production_metadata: { web_access: false } },
      },
    );
    state.views.set(submissionId, {
      schema_version: 1,
      submission_id: submissionId,
      owner_login: "alice",
      received_event_id: submissionId,
      mutation_event_id: "019debcf-cb48-7000-8000-000000000002",
      metadata_event_id: "019debcf-cb48-7000-8000-000000000002",
      publication_event_id: null,
      accepted_at: "2026-01-01T00:00:00.000Z",
      submission: { ...SUBMISSION, production_metadata: { web_access: false } },
      production_metadata: { web_access: false },
      publication_choice: "scheduled",
      archive: { status: "pending" },
      evaluation: { status: "pending" },
      result_id: null,
      dispatch: {
        status: "succeeded",
        attempts: 1,
        requested_at: "2026-01-01T00:00:00.000Z",
        updated_at: "2026-01-01T00:00:03.000Z",
        workflow_ref: `lean-eval-dispatch/${"b".repeat(40)}`,
        last_error_code: null,
      },
    });
    const alice: BrowserSession = {
      kind: "browser_session",
      login: "alice",
      github_id: 42,
      issued_at: Math.floor(NOW_MS / 1000),
      expires_at: Math.floor(NOW_MS / 1000) + 3600,
    };
    const authorization = `Bearer ${await signToken(SECRET, alice)}`;
    const patch = await handleRequest(
      new Request(`https://submit.test/api/v1/submissions/${submissionId}/metadata`, {
        method: "PATCH",
        headers: {
          authorization,
          "content-type": "application/json",
          "idempotency-key": "019debcf-cb48-7000-8000-000000000003",
        },
        body: JSON.stringify({ production_metadata: { notes: "amended" } }),
      }),
      ENV,
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(patch.status).toBe(200);
    expect(state.events.at(-1)).toMatchObject({
      event_type: "submission.metadata_amended",
      causation_event_id: "019debcf-cb48-7000-8000-000000000002",
    });

    const publicationRequest = (authorizationHeader: string) =>
      new Request(`https://submit.test/api/v1/submissions/${submissionId}/publication`, {
        method: "PUT",
        headers: {
          authorization: authorizationHeader,
          "content-type": "application/json",
          "idempotency-key": "019debcf-cb48-7000-8000-000000000004",
        },
        body: JSON.stringify({ publication_choice: "withheld" }),
      });
    const eventCount = state.events.length;
    const disabled = await handleRequest(
      publicationRequest(authorization),
      ENV,
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(disabled.status).toBe(404);
    expect(state.events).toHaveLength(eventCount);

    const releaseEnv: RuntimeEnv = {
      ...ENV,
      INTAKE_ENABLED: "false",
      RELEASE_OPT_IN_API_ENABLED: "true",
    };
    const bob = await signToken(SECRET, { ...alice, login: "bob" });
    const hiddenPublication = await handleRequest(
      publicationRequest(`Bearer ${bob}`),
      releaseEnv,
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(hiddenPublication.status).toBe(404);
    expect(state.events).toHaveLength(eventCount);

    const publication = await handleRequest(
      publicationRequest(authorization),
      releaseEnv,
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(publication.status).toBe(400);
    expect(state.events).toHaveLength(eventCount);

    const status = await handleRequest(
      new Request(`https://submit.test/api/v1/submissions/${submissionId}`, { headers: { authorization } }),
      ENV,
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(status.status).toBe(200);
    await expect(status.json()).resolves.toMatchObject({
      submission_id: submissionId,
      production_metadata: { notes: "amended" },
      publication_choice: "scheduled",
    });

    const hidden = await handleRequest(
      new Request(`https://submit.test/api/v1/submissions/${submissionId}`, {
        headers: { authorization: `Bearer ${bob}` },
      }),
      ENV,
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(hidden.status).toBe(404);
  });

  it("lets an authenticated owner irreversibly schedule a private submission through the generic API", async () => {
    const state = new MemoryState();
    const submissionId = "019debcf-cb48-7000-8000-000000000005";
    const pending = pendingView(submissionId, "2026-01-30T00:00:00.000Z");
    state.views.set(submissionId, {
      ...pending,
      submission: { ...pending.submission, publication_choice: "withheld" },
      publication_choice: "withheld",
    });
    const authorization = `Bearer ${await signToken(SECRET, {
      kind: "browser_session",
      login: "alice",
      github_id: 42,
      issued_at: Math.floor(NOW_MS / 1000),
      expires_at: Math.floor(NOW_MS / 1000) + 3600,
    })}`;
    const request = (choice: "scheduled" | "withheld", eventId: string) =>
      new Request(`https://submit.test/api/v1/submissions/${submissionId}/publication`, {
        method: "PUT",
        headers: {
          authorization,
          "content-type": "application/json",
          "idempotency-key": eventId,
        },
        body: JSON.stringify({ publication_choice: choice }),
      });
    const enabledEnv: RuntimeEnv = {
      ...ENV,
      INTAKE_ENABLED: "false",
      RELEASE_OPT_IN_API_ENABLED: "true",
    };

    const optedIn = await handleRequest(
      request("scheduled", "019debcf-cb48-7000-8000-000000000006"),
      enabledEnv,
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(optedIn.status).toBe(200);
    await expect(optedIn.json()).resolves.toMatchObject({
      submission_id: submissionId,
      publication_choice: "scheduled",
      release_schedule: "pending_result",
      status: "opted_in",
    });
    expect(state.views.get(submissionId)?.publication_choice).toBe("scheduled");

    const retry = await handleRequest(
      request("scheduled", "019debcf-cb48-7000-8000-000000000007"),
      enabledEnv,
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(retry.status).toBe(200);
    await expect(retry.json()).resolves.toMatchObject({
      publication_choice: "scheduled",
      release_schedule: "pending_result",
      status: "already_scheduled",
    });

    const reverse = await handleRequest(
      request("withheld", "019debcf-cb48-7000-8000-000000000008"),
      enabledEnv,
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(reverse.status).toBe(400);
    expect(state.views.get(submissionId)?.publication_choice).toBe("scheduled");
  });
});

describe("authenticated model identity producer routes", () => {
  const modelId = `mi1_${"1".repeat(64)}`;
  const contract = "f410468baefe0eb1e91ec131ded313f0ffad45f0";
  const ownerEnv: RuntimeEnv = {
    ...ENV,
    INTAKE_ENABLED: "false",
    MODEL_IDENTITY_OWNER_API_ENABLED: "true",
    MODEL_IDENTITY_MAINTAINER_API_ENABLED: "false",
    MODEL_IDENTITY_CONSOLIDATION_API_ENABLED: "false",
    MODEL_IDENTITY_MAINTAINERS: "[]",
    MODEL_IDENTITY_STATE_CONTRACT_COMMIT: contract,
  };

  async function authorization(githubId = 42, login = "alice"): Promise<string> {
    return `Bearer ${await signToken(SECRET, {
      kind: "browser_session",
      login,
      github_id: githubId,
      issued_at: Math.floor(NOW_MS / 1000),
      expires_at: Math.floor(NOW_MS / 1000) + 3600,
    })}`;
  }

  function mutation(path: string, method: string, body: unknown, eventId: string, auth: string): Request {
    return new Request(`https://submit.test${path}`, {
      method,
      headers: { authorization: auth, "content-type": "application/json", "idempotency-key": eventId },
      body: JSON.stringify(body),
    });
  }

  it("keeps both surfaces independently dark unless the exact State pin is present", async () => {
    const owner = new Request("https://submit.test/api/v1/model-identities", { method: "POST" });
    expect((await handleRequest(owner.clone(), { ...ENV, INTAKE_ENABLED: "false" }, LIFECYCLE)).status).toBe(404);
    expect((await handleRequest(owner, {
      ...ownerEnv,
      MODEL_IDENTITY_STATE_CONTRACT_COMMIT: "b".repeat(40),
    }, LIFECYCLE)).status).toBe(404);
    const decision = new Request(`https://submit.test/api/v1/model-identities/${modelId}/decisions`, { method: "POST" });
    expect((await handleRequest(decision, ownerEnv, LIFECYCLE)).status).toBe(404);
  });

  it("derives every owner actor from the signed session while intake remains disabled", async () => {
    const state = new MemoryState();
    const auth = await authorization();
    const request = await handleRequest(mutation(
      "/api/v1/model-identities", "POST", { display_name: "Model Alpha" },
      "019debd0-1968-7000-8000-000000000021", auth,
    ), ownerEnv, LIFECYCLE, { now: () => NOW_MS, state });
    expect(request.status).toBe(201);
    expect(state.modelIdentityRequests[0]).toMatchObject({ ownerLogin: "alice", displayName: "Model Alpha" });

    const alias = await handleRequest(mutation(
      `/api/v1/model-identities/${modelId}/aliases`, "POST", { alias: "Legacy Name" },
      "019debd0-1968-7000-8000-000000000022", auth,
    ), ownerEnv, LIFECYCLE, { now: () => NOW_MS, state });
    const rename = await handleRequest(mutation(
      `/api/v1/model-identities/${modelId}/name`, "PUT", { display_name: "Model Beta" },
      "019debd0-1968-7000-8000-000000000023", auth,
    ), ownerEnv, LIFECYCLE, { now: () => NOW_MS, state });
    expect([alias.status, rename.status]).toEqual([201, 201]);
    expect(state.modelAliasAssignments[0]).toMatchObject({ modelId, ownerLogin: "alice", alias: "Legacy Name" });
    expect(state.modelIdentityRenames[0]).toMatchObject({ modelId, ownerLogin: "alice", displayName: "Model Beta" });
    expect(ownerEnv.INTAKE_ENABLED).toBe("false");
  });

  it("keeps consolidation independently dark and derives its actor from the session", async () => {
    const auth = await authorization();
    const targetModelId = `mi1_${"2".repeat(64)}`;
    const request = () => mutation(
      `/api/v1/model-identities/${modelId}/consolidations`, "POST",
      { target_model_id: targetModelId },
      "019debd0-1968-7000-8000-000000000024", auth,
    );
    for (const env of [
      { ...ENV, INTAKE_ENABLED: "false" },
      { ...ownerEnv, MODEL_IDENTITY_OWNER_API_ENABLED: "false", MODEL_IDENTITY_CONSOLIDATION_API_ENABLED: "true" },
      ownerEnv,
    ]) {
      const state = new MemoryState();
      const response = await handleRequest(request(), env, LIFECYCLE, {
        now: () => NOW_MS,
        state,
      });
      expect(response.status).toBe(404);
      expect(state.modelIdentityRequests).toHaveLength(0);
      expect(state.modelIdentityDecisions).toHaveLength(0);
      expect(state.modelAliasAssignments).toHaveLength(0);
      expect(state.modelIdentityRenames).toHaveLength(0);
      expect(state.modelIdentityConsolidations).toHaveLength(0);
    }
    const state = new MemoryState();
    const consolidationEnv: RuntimeEnv = {
      ...ownerEnv,
      MODEL_IDENTITY_CONSOLIDATION_API_ENABLED: "true",
    };
    const response = await handleRequest(request(), consolidationEnv, LIFECYCLE, {
      now: () => NOW_MS,
      state,
    });
    expect(response.status).toBe(201);
    expect(await response.json()).toEqual({
      model_id: modelId,
      target_model_id: targetModelId,
      status: "identity_consolidated",
    });
    expect(state.modelIdentityConsolidations).toEqual([{
      eventId: "019debd0-1968-7000-8000-000000000024",
      occurredAt: new Date(NOW_MS).toISOString(),
      modelId,
      targetModelId,
      ownerLogin: "alice",
    }]);
  });

  it("binds maintainer authority to the exact numeric ID and lowercase login pair", async () => {
    const state = new MemoryState();
    const request = (auth: string) => mutation(
      `/api/v1/model-identities/${modelId}/decisions`, "POST", { decision: "reject", reason_code: "duplicate_identity" },
      "019debd0-1968-7000-8000-000000000025", auth,
    );
    const base = {
      ...ownerEnv,
      MODEL_IDENTITY_MAINTAINER_API_ENABLED: "true",
      MODEL_IDENTITY_MAINTAINERS: JSON.stringify([{ github_id: 42, login: "alice" }]),
    };
    const idDrift = await handleRequest(request(await authorization(43, "alice")), base, LIFECYCLE, { now: () => NOW_MS, state });
    const loginDrift = await handleRequest(request(await authorization(42, "renamed-alice")), base, LIFECYCLE, { now: () => NOW_MS, state });
    expect([idDrift.status, loginDrift.status]).toEqual([404, 404]);
    expect(state.modelIdentityDecisions).toHaveLength(0);
    const accepted = await handleRequest(request(await authorization()), base, LIFECYCLE, { now: () => NOW_MS, state });
    expect(accepted.status).toBe(201);
    expect(state.modelIdentityDecisions).toEqual([{
      eventId: "019debd0-1968-7000-8000-000000000025",
      occurredAt: new Date(NOW_MS).toISOString(),
      modelId,
      reviewerLogin: "alice",
      decision: "reject",
      reasonCode: "duplicate_identity",
    }]);
    const responseBody = JSON.stringify(await accepted.json());
    expect(responseBody).not.toContain("alice");
    expect(responseBody).not.toContain("duplicate_identity");
  });

  it("rejects actor smuggling and malformed labels before invoking State", async () => {
    const state = new MemoryState();
    const response = await handleRequest(mutation(
      "/api/v1/model-identities", "POST", { display_name: "Model", owner_login: "mallory" },
      "019debd0-1968-7000-8000-000000000026", await authorization(),
    ), ownerEnv, LIFECYCLE, { now: () => NOW_MS, state });
    expect(response.status).toBe(400);
    const surrogate = await handleRequest(mutation(
      `/api/v1/model-identities/${modelId}/aliases`, "POST", { alias: "\ud800" },
      "019debd0-1968-7000-8000-000000000027", await authorization(),
    ), ownerEnv, LIFECYCLE, { now: () => NOW_MS, state });
    expect(surrogate.status).toBe(400);
    expect(state.modelIdentityRequests).toHaveLength(0);
    expect(state.modelAliasAssignments).toHaveLength(0);
  });
});

describe("authenticated legacy result owner routes", () => {
  const enabledEnv: RuntimeEnv = {
    ...ENV,
    INTAKE_ENABLED: "false",
    LEGACY_RESULT_OWNER_API_ENABLED: "true",
    RESULT_OWNER_STATE_CONTRACT_COMMIT: "f410468baefe0eb1e91ec131ded313f0ffad45f0",
  };

  async function ownerAuthorization(login = "alice"): Promise<string> {
    const browser: BrowserSession = {
      kind: "browser_session",
      login,
      github_id: login === "alice" ? 42 : 43,
      issued_at: Math.floor(NOW_MS / 1000),
      expires_at: Math.floor(NOW_MS / 1000) + 3600,
    };
    return `Bearer ${await signToken(SECRET, browser)}`;
  }

  function comparatorEvidence(identifier: string, ownerLogin: string): ComparatorEvidence {
    return {
      repository: "leanprover/lean-eval-submissions",
      commit: "a".repeat(40),
      path: `results/${ownerLogin}.json`,
      blob_oid: "b".repeat(40),
      blob_sha256: "c".repeat(64),
      record_sha256: "d".repeat(64),
      binding_sha256: "e".repeat(64),
      verification_method: "github_commit_blob_v1",
      evidence_result_id: identifier,
      evidence_owner_login: ownerLogin,
      evidence_declared_model: "Example Model",
      evidence_base_problem_group: "formalization-evaluation",
      evidence_base_problem_id: "two_plus_two",
      evidence_base_statement_revision: 1,
      evidence_base_challenge_id: `ch1_${"1".repeat(64)}`,
      evidence_corrected_problem_group: "formalization-evaluation",
      evidence_corrected_problem_id: "two_plus_three",
      evidence_corrected_statement_revision: 2,
      evidence_corrected_challenge_id: `ch1_${"2".repeat(64)}`,
    };
  }

  it("keeps the route dark unless both reviewed configuration values are exact", async () => {
    const request = new Request("https://submit.test/api/v1/results/claims", { method: "POST" });
    const disabled = await handleRequest(request.clone(), { ...ENV, INTAKE_ENABLED: "false" }, LIFECYCLE);
    expect(disabled.status).toBe(404);
    const wrongContract = await handleRequest(request, {
      ...ENV,
      INTAKE_ENABLED: "false",
      LEGACY_RESULT_OWNER_API_ENABLED: "true",
      RESULT_OWNER_STATE_CONTRACT_COMMIT: "b".repeat(40),
    }, LIFECYCLE);
    expect(wrongContract.status).toBe(404);
  });

  it("claims an exact owner record while production intake stays disabled and redacts source bindings", async () => {
    const identifier = `r2_${await digest(
      `lean-eval-result-v2\0${JSON.stringify(["alice", "Example Model", "two_plus_two", 1])}`,
    )}`;
    const record = {
      result_id: identifier,
      problem_id: "two_plus_two",
      statement_revision: 1,
      declared_model: "Example Model",
      accepted_at: "2024-01-02T03:04:05Z",
      benchmark_commit: "c".repeat(40),
      intake: { kind: "issue", issue_number: 42 },
      submission: { kind: "gist", repo: "alice/abcdef", ref: "d".repeat(40), public: false },
      production_metadata: { solution_publication_status: "private" },
    };
    const documentBytes = new TextEncoder().encode(JSON.stringify({
      schema_version: 2,
      user: "alice",
      results: [record],
    }));
    let binary = "";
    for (const byte of documentBytes) binary += String.fromCharCode(byte);
    const resultFetch = vi.fn<typeof fetch>(() => Promise.resolve(Response.json({
      type: "file",
      path: "results/alice.json",
      encoding: "base64",
      content: btoa(binary),
      size: documentBytes.byteLength,
    })));
    const state = new MemoryState();
    const response = await handleRequest(new Request("https://submit.test/api/v1/results/claims", {
      method: "POST",
      headers: {
        authorization: await ownerAuthorization(),
        "content-type": "application/json",
        "idempotency-key": "019debd0-1968-7000-8000-000000000001",
      },
      body: JSON.stringify({ result_id: identifier, results_commit: "e".repeat(40) }),
    }), enabledEnv, LIFECYCLE, {
      now: () => NOW_MS,
      provider: new GitHubProvider(
        undefined,
        undefined,
        undefined,
        undefined,
        reachableLegacyResultFetch(resultFetch),
        "staging-results",
      ),
      state,
    });
    expect(response.status).toBe(201);
    const responseBody = await response.json();
    expect(responseBody).toEqual({ result_id: identifier, status: "claimed" });
    expect(state.legacyClaims).toHaveLength(1);
    expect(state.contractAssertions).toBe(0);
    expect(state.legacyClaims[0]).toMatchObject({
      eventId: "019debd0-1968-7000-8000-000000000001",
      occurredAt: new Date(NOW_MS).toISOString(),
      verified: {
        resultId: identifier,
        ownerLogin: "alice",
        baseResult: {
          results_commit: "e".repeat(40),
          results_path: "results/alice.json",
        },
      },
    });
    const publicResponse = JSON.stringify(responseBody);
    expect(publicResponse).not.toContain("results/alice.json");
    expect(publicResponse).not.toContain("e".repeat(40));
    expect(enabledEnv.INTAKE_ENABLED).toBe("false");
  });

  it("binds metadata backfill to the session, request body, and idempotency event", async () => {
    const state = new MemoryState();
    const identifier = `r2_${"1".repeat(64)}`;
    const response = await handleRequest(new Request(
      `https://submit.test/api/v1/results/${identifier}/metadata`,
      {
        method: "PATCH",
        headers: {
          authorization: await ownerAuthorization(),
          "content-type": "application/json",
          "idempotency-key": "019debd0-1968-7000-8000-000000000002",
        },
        body: JSON.stringify({ production_metadata: { notes: "historical note", web_access: false } }),
      },
    ), enabledEnv, LIFECYCLE, { now: () => NOW_MS, state });
    expect(response.status).toBe(201);
    expect(await response.json()).toEqual({ result_id: identifier, status: "backfilled" });
    expect(state.legacyBackfills).toEqual([{
      eventId: "019debd0-1968-7000-8000-000000000002",
      occurredAt: new Date(NOW_MS).toISOString(),
      resultId: identifier,
      ownerLogin: "alice",
      productionMetadata: { notes: "historical note", web_access: false },
    }]);
    expect(state.contractAssertions).toBe(0);
  });

  it("rejects a far-future idempotency event before invoking State", async () => {
    const state = new MemoryState();
    const identifier = `r2_${"1".repeat(64)}`;
    const response = await handleRequest(new Request(
      `https://submit.test/api/v1/results/${identifier}/metadata`,
      {
        method: "PATCH",
        headers: {
          authorization: await ownerAuthorization(),
          "content-type": "application/json",
          "idempotency-key": "ffffffff-ffff-7fff-bfff-ffffffffffff",
        },
        body: JSON.stringify({ production_metadata: { web_access: false } }),
      },
    ), enabledEnv, LIFECYCLE, { now: () => NOW_MS, state });
    expect(response.status).toBe(400);
    expect(await response.json()).toEqual({
      error: "invalid_request",
      detail: "Idempotency-Key timestamp must not be in the future",
    });
    expect(state.legacyBackfills).toHaveLength(0);
  });

  it("preserves millisecond ordering for owner mutations in the same second", async () => {
    const state = new MemoryState();
    const identifier = `r2_${"1".repeat(64)}`;
    const request = (eventId: string) => new Request(
      `https://submit.test/api/v1/results/${identifier}/metadata`,
      {
        method: "PATCH",
        headers: {
          authorization: "placeholder",
          "content-type": "application/json",
          "idempotency-key": eventId,
        },
        body: JSON.stringify({ production_metadata: { web_access: false } }),
      },
    );
    const first = request("019debd0-1968-7000-8000-000000000008");
    first.headers.set("authorization", await ownerAuthorization());
    const second = request("019debd0-1968-7000-8000-000000000009");
    second.headers.set("authorization", await ownerAuthorization());
    expect((await handleRequest(first, enabledEnv, LIFECYCLE, {
      now: () => NOW_MS + 123,
      state,
    })).status).toBe(201);
    expect((await handleRequest(second, enabledEnv, LIFECYCLE, {
      now: () => NOW_MS + 456,
      state,
    })).status).toBe(201);
    expect(state.legacyBackfills.map((entry) => entry.occurredAt)).toEqual([
      new Date(NOW_MS + 123).toISOString(),
      new Date(NOW_MS + 456).toISOString(),
    ]);
  });

  it("rejects missing authentication and empty metadata without invoking State", async () => {
    const state = new MemoryState();
    const identifier = `r2_${"1".repeat(64)}`;
    const unauthorized = await handleRequest(new Request(
      `https://submit.test/api/v1/results/${identifier}/metadata`,
      { method: "PATCH" },
    ), enabledEnv, LIFECYCLE, { now: () => NOW_MS, state });
    expect(unauthorized.status).toBe(401);
    const empty = await handleRequest(new Request(
      `https://submit.test/api/v1/results/${identifier}/metadata`,
      {
        method: "PATCH",
        headers: {
          authorization: await ownerAuthorization(),
          "content-type": "application/json",
          "idempotency-key": "019debd0-1968-7000-8000-000000000003",
        },
        body: JSON.stringify({ production_metadata: {} }),
      },
    ), enabledEnv, LIFECYCLE, { now: () => NOW_MS, state });
    expect(empty.status).toBe(400);
    expect(state.legacyBackfills).toHaveLength(0);
  });

  it("preserves owner-operation CAS exhaustion as an explicit 409 conflict", async () => {
    const state = new MemoryState();
    vi.spyOn(state, "backfillLegacyResultMetadata").mockRejectedValue(
      new ResultOwnerStateError(409, "State branch kept changing"),
    );
    const identifier = `r2_${"1".repeat(64)}`;
    const response = await handleRequest(new Request(
      `https://submit.test/api/v1/results/${identifier}/metadata`,
      {
        method: "PATCH",
        headers: {
          authorization: await ownerAuthorization(),
          "content-type": "application/json",
          "idempotency-key": "019debd0-1968-7000-8000-000000000004",
        },
        body: JSON.stringify({ production_metadata: { web_access: false } }),
      },
    ), enabledEnv, LIFECYCLE, { now: () => NOW_MS, state });
    expect(response.status).toBe(409);
    expect(await response.json()).toEqual({ error: "idempotency_conflict" });
  });

  it("maps an unknown State update outcome to a retryable 503", async () => {
    const state = new MemoryState();
    vi.spyOn(state, "backfillLegacyResultMetadata").mockRejectedValue(
      new StateUpdateOutcomeUnknownError(),
    );
    const identifier = `r2_${"1".repeat(64)}`;
    const response = await handleRequest(new Request(
      `https://submit.test/api/v1/results/${identifier}/metadata`,
      {
        method: "PATCH",
        headers: {
          authorization: await ownerAuthorization(),
          "content-type": "application/json",
          "idempotency-key": "019debd0-1968-7000-8000-000000000006",
        },
        body: JSON.stringify({ production_metadata: { web_access: false } }),
      },
    ), enabledEnv, LIFECYCLE, { now: () => NOW_MS, state });
    expect(response.status).toBe(503);
    expect(await response.json()).toEqual({ error: "state_unavailable" });
  });

  it("maps a first-authority identity collision to a terminal 409", async () => {
    const state = new MemoryState();
    vi.spyOn(state, "backfillLegacyResultMetadata").mockRejectedValue(
      new ResultIdentityCollisionError("recorded"),
    );
    const identifier = `r2_${"1".repeat(64)}`;
    const response = await handleRequest(new Request(
      `https://submit.test/api/v1/results/${identifier}/metadata`,
      {
        method: "PATCH",
        headers: {
          authorization: await ownerAuthorization(),
          "content-type": "application/json",
          "idempotency-key": "019debd0-1968-7000-8000-000000000007",
        },
        body: JSON.stringify({ production_metadata: { web_access: false } }),
      },
    ), enabledEnv, LIFECYCLE, { now: () => NOW_MS, state });
    expect(response.status).toBe(409);
    expect(await response.json()).toEqual({ error: "result_identity_conflict" });
  });

  it("does not expose private provider details in a response or structured log", async () => {
    const sensitive = "private-owner/repository oauth-secret-value";
    const resultFetch = vi.fn<typeof fetch>(() => Promise.resolve(new Response(sensitive, {
      status: 403,
      headers: {
        "x-ratelimit-remaining": "0",
        "x-ratelimit-reset": "1800000000",
        "retry-after": "60",
        "x-github-request-id": "ABCD:1234:5678",
      },
    })));
    const logged: string[] = [];
    const errorLog = vi.spyOn(console, "error").mockImplementation((value: unknown) => {
      logged.push(String(value));
    });
    try {
      const response = await handleRequest(new Request("https://submit.test/api/v1/results/claims", {
        method: "POST",
        headers: {
          authorization: await ownerAuthorization(),
          "content-type": "application/json",
          "idempotency-key": "019debd0-1968-7000-8000-000000000005",
        },
        body: JSON.stringify({ result_id: `r2_${"1".repeat(64)}`, results_commit: "e".repeat(40) }),
      }), enabledEnv, LIFECYCLE, {
        now: () => NOW_MS,
        provider: new GitHubProvider(undefined, undefined, undefined, undefined, resultFetch, "staging-results"),
        state: new MemoryState(),
      });
      const publicBody = await response.text();
      const publicJson: unknown = JSON.parse(publicBody);
      if (
        typeof publicJson !== "object" || publicJson === null ||
        !("request_id" in publicJson) || typeof publicJson.request_id !== "string"
      ) throw new Error("missing diagnostic request ID");
      expect(response.status).toBe(503);
      expect(publicBody).not.toContain(sensitive);
      expect(logged.join("\n")).not.toContain(sensitive);
      expect(publicJson).toMatchObject({
        provider_rate_limit_remaining: 0,
        provider_rate_limit_kind: "primary",
        provider_rate_limit_reset: 1_800_000_000,
        provider_retry_after_seconds: 60,
        provider_request_id: "ABCD:1234:5678",
      });
      expect(logged).toEqual([JSON.stringify({
        event: "submission_stage_failed",
        request_id: publicJson.request_id,
        stage: "legacy_result_verification",
        provider_status: 403,
        provider_operation: "protected Results branch response",
        provider_rate_limit_remaining: 0,
        provider_rate_limit_reset: 1_800_000_000,
        provider_retry_after_seconds: 60,
        provider_request_id: "ABCD:1234:5678",
        provider_rate_limit_kind: "primary",
        error_name: "GitHubProviderError",
        response_status: 503,
      })]);
    } finally {
      errorLog.mockRestore();
    }
  });

  it("keeps result amendment routes dark unless their independent reviewed gate is exact", async () => {
    const identifier = `r2_${"1".repeat(64)}`;
    const request = new Request(
      `https://submit.test/api/v1/results/${identifier}/retractions`,
      { method: "POST" },
    );
    const disabled = await handleRequest(request.clone(), enabledEnv, LIFECYCLE);
    expect(disabled.status).toBe(404);
    const wrongContract = await handleRequest(request, {
      ...enabledEnv,
      RESULT_AMENDMENT_OWNER_API_ENABLED: "true",
      RESULT_OWNER_STATE_CONTRACT_COMMIT: "b".repeat(40),
    }, LIFECYCLE);
    expect(wrongContract.status).toBe(404);
  });

  it("records a redacted owner retraction request while intake stays disabled", async () => {
    const state = new MemoryState();
    const identifier = `r2_${"1".repeat(64)}`;
    const response = await handleRequest(new Request(
      `https://submit.test/api/v1/results/${identifier}/retractions`,
      {
        method: "POST",
        headers: {
          authorization: await ownerAuthorization(),
          "content-type": "application/json",
          "idempotency-key": "019debd0-1968-7000-8000-000000000011",
        },
        body: JSON.stringify({ reason_code: "owner_requested_withdrawal" }),
      },
    ), {
      ...enabledEnv,
      RESULT_AMENDMENT_OWNER_API_ENABLED: "true",
    }, LIFECYCLE, { now: () => NOW_MS, state });
    expect(response.status).toBe(201);
    const body = await response.json();
    expect(body).toEqual({
      result_id: identifier,
      retraction_revision: 1,
      status: "retraction_requested",
    });
    expect(JSON.stringify(body)).not.toContain("owner_requested_withdrawal");
    expect(JSON.stringify(body)).not.toContain("alice");
    expect(state.retractionRequests).toEqual([{
      eventId: "019debd0-1968-7000-8000-000000000011",
      occurredAt: new Date(NOW_MS).toISOString(),
      resultId: identifier,
      ownerLogin: "alice",
      reasonCode: "owner_requested_withdrawal",
    }]);
    expect(enabledEnv.INTAKE_ENABLED).toBe("false");
  });

  it("authenticates amendment requests and enforces same-origin cookie mutations", async () => {
    const state = new MemoryState();
    const identifier = `r2_${"1".repeat(64)}`;
    const token = (await ownerAuthorization()).slice("Bearer ".length);
    const request = (headers: HeadersInit) => new Request(
      `https://submit.test/api/v1/results/${identifier}/retractions`,
      {
        method: "POST",
        headers: {
          ...Object.fromEntries(new Headers(headers)),
          "content-type": "application/json",
          "idempotency-key": "019debd0-1968-7000-8000-000000000012",
        },
        body: JSON.stringify({ reason_code: "owner_requested_withdrawal" }),
      },
    );
    const env = { ...enabledEnv, RESULT_AMENDMENT_OWNER_API_ENABLED: "true" };
    const unauthenticated = await handleRequest(request({}), env, LIFECYCLE, { state });
    expect(unauthenticated.status).toBe(401);
    const crossSiteCookie = await handleRequest(
      request({ cookie: `lean_eval_session=${token}`, origin: "https://attacker.test" }),
      env,
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(crossSiteCookie.status).toBe(401);
    expect(state.retractionRequests).toHaveLength(0);
  });

  it("records a redacted owner problem-repair request while intake stays disabled", async () => {
    const state = new MemoryState();
    const identifier = `r2_${"1".repeat(64)}`;
    const request = (authorization?: string) => new Request(
      `https://submit.test/api/v1/results/${identifier}/problem-repairs`,
      {
        method: "POST",
        headers: {
          ...(authorization === undefined ? {} : { authorization }),
          "content-type": "application/json",
          "idempotency-key": "019debd0-1968-7000-8000-000000000013",
        },
        body: JSON.stringify({
          corrected_problem_id: "corrected_problem",
          corrected_statement_revision: 2,
          reason_code: "wrong_problem_revision",
        }),
      },
    );
    const env = { ...enabledEnv, RESULT_AMENDMENT_OWNER_API_ENABLED: "true" };
    const unauthenticated = await handleRequest(request(), env, LIFECYCLE, { state });
    expect(unauthenticated.status).toBe(401);
    const response = await handleRequest(
      request(await ownerAuthorization()),
      env,
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(response.status).toBe(201);
    const body = await response.json();
    expect(body).toEqual({
      result_id: identifier,
      repair_revision: 1,
      status: "problem_repair_requested",
    });
    expect(JSON.stringify(body)).not.toContain("wrong_problem_revision");
    expect(JSON.stringify(body)).not.toContain("alice");
    expect(state.problemRepairRequests).toEqual([{
      eventId: "019debd0-1968-7000-8000-000000000013",
      occurredAt: new Date(NOW_MS).toISOString(),
      resultId: identifier,
      ownerLogin: "alice",
      correctedProblemId: "corrected_problem",
      correctedStatementRevision: 2,
      reasonCode: "wrong_problem_revision",
    }]);
    expect(state.retractionRequests).toHaveLength(0);
    expect(enabledEnv.INTAKE_ENABLED).toBe("false");
  });

  it("does not treat the lifecycle machine token as maintainer authority", async () => {
    const state = new MemoryState();
    const identifier = `r2_${"1".repeat(64)}`;
    for (const suffix of [
      "problem-repairs/decisions",
      "retractions/decisions",
      "retractions/override",
      "retractions/finalize",
    ]) {
      const response = await handleRequest(new Request(
        `https://submit.test/internal/v1/results/${identifier}/${suffix}`,
        {
          method: "POST",
          headers: {
            authorization: "Bearer machine-callback-token",
            "content-type": "application/json",
          },
          body: JSON.stringify({ reviewer_login: "forged-maintainer" }),
        },
      ), {
        ...enabledEnv,
        LIFECYCLE_CALLBACK_TOKEN: "machine-callback-token",
        RESULT_AMENDMENT_OWNER_API_ENABLED: "true",
      }, LIFECYCLE, { now: () => NOW_MS, state });
      expect(response.status).toBe(404);
      expect(await response.json()).toEqual({ error: "not_found" });
    }
    expect(state.retractionRequests).toHaveLength(0);
  });

  it("keeps maintainer routes dark unless the gate, State pin, and closed allowlist are valid", async () => {
    const identifier = `r2_${"1".repeat(64)}`;
    const request = () => new Request(
      `https://submit.test/api/v1/results/${identifier}/retractions/decisions`,
      { method: "POST" },
    );
    for (const env of [
      enabledEnv,
      {
        ...enabledEnv,
        RESULT_AMENDMENT_MAINTAINER_API_ENABLED: "true",
        RESULT_AMENDMENT_MAINTAINERS: "[]",
        RESULT_OWNER_STATE_CONTRACT_COMMIT: "b".repeat(40),
      },
      {
        ...enabledEnv,
        RESULT_AMENDMENT_MAINTAINER_API_ENABLED: "true",
        RESULT_AMENDMENT_MAINTAINERS: "not-json",
      },
    ]) {
      const response = await handleRequest(request(), env, LIFECYCLE);
      expect(response.status).toBe(404);
      expect(await response.json()).toEqual({ error: "not_found" });
    }
  });

  it("verifies and records a redacted maintainer problem-repair application", async () => {
    const state = new MemoryState();
    const identifier = `r2_${"1".repeat(64)}`;
    const authorityEventId = "0198abcd-3333-7000-8000-000000000010";
    const requestEventId = "0198abcd-3333-7000-8000-000000000011";
    state.maintainerAmendment = requestedProblemRepairView(
      initialResultAmendmentView({
        resultId: identifier,
        ownerLogin: "owner",
        declaredModel: "Example Model",
        authorityEventId,
        mutationEventId: authorityEventId,
        problemId: "two_plus_two",
        statementRevision: 1,
      }),
      requestEventId,
      "2026-08-20T06:07:09.000Z",
      "two_plus_three",
      2,
      "wrong_problem_revision",
    );
    const evidence = comparatorEvidence(identifier, "owner");
    const provider = new GitHubProvider();
    const verify = vi.spyOn(provider, "verifyProblemRepairComparator").mockResolvedValue(evidence);
    const env = {
      ...enabledEnv,
      RESULT_AMENDMENT_MAINTAINER_API_ENABLED: "true",
      RESULT_AMENDMENT_MAINTAINERS: JSON.stringify([{ github_id: 42, login: "alice" }]),
    };
    const response = await handleRequest(new Request(
      `https://submit.test/api/v1/results/${identifier}/problem-repairs/decisions`,
      {
        method: "POST",
        headers: {
          authorization: await ownerAuthorization(),
          "content-type": "application/json",
          "idempotency-key": "0198abcd-3333-7000-8000-000000000018",
        },
        body: JSON.stringify({ decision: "apply", results_commit: "a".repeat(40) }),
      },
    ), env, LIFECYCLE, { now: () => NOW_MS, provider, state });
    expect(response.status).toBe(201);
    const body = await response.json();
    expect(body).toEqual({
      result_id: identifier,
      repair_revision: 1,
      status: "problem_repair_applied",
    });
    expect(JSON.stringify(body)).not.toContain("alice");
    expect(JSON.stringify(body)).not.toContain("results/");
    expect(verify).toHaveBeenCalledWith({
      resultsCommit: "a".repeat(40),
      resultId: identifier,
      ownerLogin: "owner",
      declaredModel: "Example Model",
      baseProblemId: "two_plus_two",
      baseStatementRevision: 1,
      correctedProblemId: "two_plus_three",
      correctedStatementRevision: 2,
    });
    expect(state.problemRepairDecisions).toEqual([{
      eventId: "0198abcd-3333-7000-8000-000000000018",
      occurredAt: new Date(NOW_MS).toISOString(),
      resultId: identifier,
      reviewerLogin: "alice",
      decision: "apply",
      reasonCode: null,
      comparatorEvidence: evidence,
    }]);
  });

  it("records a redacted problem-repair rejection without invoking the comparator", async () => {
    const state = new MemoryState();
    const identifier = `r2_${"1".repeat(64)}`;
    const provider = new GitHubProvider();
    const verify = vi.spyOn(provider, "verifyProblemRepairComparator");
    const env = {
      ...enabledEnv,
      RESULT_AMENDMENT_MAINTAINER_API_ENABLED: "true",
      RESULT_AMENDMENT_MAINTAINERS: JSON.stringify([{ github_id: 42, login: "alice" }]),
    };
    const response = await handleRequest(new Request(
      `https://submit.test/api/v1/results/${identifier}/problem-repairs/decisions`,
      {
        method: "POST",
        headers: {
          authorization: await ownerAuthorization(),
          "content-type": "application/json",
          "idempotency-key": "0198abcd-3333-7000-8000-000000000019",
        },
        body: JSON.stringify({
          decision: "reject",
          reason_code: "insufficient_comparator_evidence",
        }),
      },
    ), env, LIFECYCLE, { now: () => NOW_MS, provider, state });
    expect(response.status).toBe(201);
    expect(await response.json()).toEqual({
      result_id: identifier,
      repair_revision: 1,
      status: "problem_repair_rejected",
    });
    expect(verify).not.toHaveBeenCalled();
    expect(state.problemRepairDecisions).toEqual([{
      eventId: "0198abcd-3333-7000-8000-000000000019",
      occurredAt: new Date(NOW_MS).toISOString(),
      resultId: identifier,
      reviewerLogin: "alice",
      decision: "reject",
      reasonCode: "insufficient_comparator_evidence",
      comparatorEvidence: null,
    }]);
  });

  it("authenticates the exact maintainer pair and returns a redacted retraction decision", async () => {
    const state = new MemoryState();
    const identifier = `r2_${"1".repeat(64)}`;
    const env = {
      ...enabledEnv,
      RESULT_AMENDMENT_MAINTAINER_API_ENABLED: "true",
      RESULT_AMENDMENT_MAINTAINERS: JSON.stringify([{ github_id: 42, login: "alice" }]),
    };
    const request = (authorization: string) => new Request(
      `https://submit.test/api/v1/results/${identifier}/retractions/decisions`,
      {
        method: "POST",
        headers: {
          authorization,
          "content-type": "application/json",
          "idempotency-key": "0198abcd-3333-7000-8000-000000000015",
        },
        body: JSON.stringify({ decision: "approve", reason_code: "owner_request_verified" }),
      },
    );
    const unauthorized = await handleRequest(
      request(await ownerAuthorization("mallory")),
      env,
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(unauthorized.status).toBe(404);
    expect(await unauthorized.json()).toEqual({ error: "not_found" });
    expect(state.retractionDecisions).toHaveLength(0);

    const response = await handleRequest(
      request(await ownerAuthorization()),
      env,
      LIFECYCLE,
      { now: () => NOW_MS, state },
    );
    expect(response.status).toBe(201);
    const body = await response.json();
    expect(body).toEqual({
      result_id: identifier,
      retraction_revision: 1,
      status: "retraction_approved",
    });
    expect(JSON.stringify(body)).not.toContain("owner_request_verified");
    expect(JSON.stringify(body)).not.toContain("alice");
    expect(state.retractionDecisions).toEqual([{
      eventId: "0198abcd-3333-7000-8000-000000000015",
      occurredAt: new Date(NOW_MS).toISOString(),
      resultId: identifier,
      reviewerLogin: "alice",
      decision: "approve",
      reasonCode: "owner_request_verified",
    }]);
  });

  it("uses closed redacted maintainer requests for override and terminal retraction", async () => {
    const state = new MemoryState();
    const identifier = `r2_${"1".repeat(64)}`;
    const env = {
      ...enabledEnv,
      RESULT_AMENDMENT_MAINTAINER_API_ENABLED: "true",
      RESULT_AMENDMENT_MAINTAINERS: JSON.stringify([{ github_id: 42, login: "alice" }]),
    };
    const authorization = await ownerAuthorization();
    const override = await handleRequest(new Request(
      `https://submit.test/api/v1/results/${identifier}/retractions/override`,
      {
        method: "POST",
        headers: {
          authorization,
          "content-type": "application/json",
          "idempotency-key": "0198abcd-3333-7000-8000-000000000016",
        },
        body: JSON.stringify({ reason_code: "owner_account_unavailable" }),
      },
    ), env, LIFECYCLE, { now: () => NOW_MS, state });
    expect(override.status).toBe(201);
    expect(await override.json()).toEqual({
      result_id: identifier,
      retraction_revision: 1,
      status: "retraction_overridden",
    });
    const terminal = await handleRequest(new Request(
      `https://submit.test/api/v1/results/${identifier}/retractions/finalize`,
      {
        method: "POST",
        headers: {
          authorization,
          "content-type": "application/json",
          "idempotency-key": "0198abcd-3333-7000-8000-000000000017",
        },
        body: JSON.stringify({}),
      },
    ), env, LIFECYCLE, { now: () => NOW_MS, state });
    expect(terminal.status).toBe(201);
    expect(await terminal.json()).toEqual({
      result_id: identifier,
      release_disposition: "not_published",
      status: "retracted",
    });
    expect(state.retractionOverrides).toHaveLength(1);
    expect(state.retractionFinalizations).toHaveLength(1);
    expect(state.retractionFinalizations[0]?.maintainerLogin).toBe("alice");
  });

  it("conceals wrong-owner retraction authority and preserves conflicts", async () => {
    const identifier = `r2_${"1".repeat(64)}`;
    const request = () => new Request(
      `https://submit.test/api/v1/results/${identifier}/retractions`,
      {
        method: "POST",
        headers: {
          authorization: "placeholder",
          "content-type": "application/json",
          "idempotency-key": "019debd0-1968-7000-8000-000000000014",
        },
        body: JSON.stringify({ reason_code: "owner_requested_withdrawal" }),
      },
    );
    const env = { ...enabledEnv, RESULT_AMENDMENT_OWNER_API_ENABLED: "true" };
    const hiddenState = new MemoryState();
    vi.spyOn(hiddenState, "requestResultRetraction").mockRejectedValue(
      new ResultOwnerStateError(404, "not found"),
    );
    const hiddenRequest = request();
    hiddenRequest.headers.set("authorization", await ownerAuthorization("mallory"));
    const hidden = await handleRequest(hiddenRequest, env, LIFECYCLE, {
      now: () => NOW_MS,
      state: hiddenState,
    });
    expect(hidden.status).toBe(404);
    expect(await hidden.json()).toEqual({ error: "not_found" });

    const conflictState = new MemoryState();
    vi.spyOn(conflictState, "requestResultRetraction").mockRejectedValue(
      new StateEventConflictError("event"),
    );
    const conflictRequest = request();
    conflictRequest.headers.set("authorization", await ownerAuthorization());
    const conflict = await handleRequest(conflictRequest, env, LIFECYCLE, {
      now: () => NOW_MS,
      state: conflictState,
    });
    expect(conflict.status).toBe(409);
    expect(await conflict.json()).toEqual({ error: "idempotency_conflict" });
  });
});

describe("headless maintainer sessions", () => {
  const modelId = `mi1_${"3".repeat(64)}`;
  const verifier = "v".repeat(43);
  const NOW_S = Math.floor(NOW_MS / 1000);
  const sessionEnv: RuntimeEnv = {
    ...ENV,
    INTAKE_ENABLED: "false",
    AGENT_SESSION_API_ENABLED: "true",
    MODEL_IDENTITY_OWNER_API_ENABLED: "false",
    MODEL_IDENTITY_MAINTAINER_API_ENABLED: "true",
    MODEL_IDENTITY_CONSOLIDATION_API_ENABLED: "false",
    MODEL_IDENTITY_MAINTAINERS: JSON.stringify([{ github_id: 42, login: "alice" }]),
    MODEL_IDENTITY_STATE_CONTRACT_COMMIT: "f410468baefe0eb1e91ec131ded313f0ffad45f0",
  };

  async function sha256Hex(value: string): Promise<string> {
    const bytes = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value)));
    return [...bytes].map((byte) => byte.toString(16).padStart(2, "0")).join("");
  }

  type Gist = Readonly<{
    public?: boolean;
    owner?: Readonly<{ id: number; login: string }>;
    files?: Record<string, Readonly<{ truncated: boolean; content: string }>>;
  }>;

  function gistProvider(gist: (challenge: string) => Gist | Response, challenge: () => string) {
    const fetcher = vi.fn<typeof fetch>((input, init) => {
      expect(input instanceof Request ? input.url : input.toString()).toBe("https://api.github.com/gists/abcde");
      expect(new Headers(init?.headers).has("authorization")).toBe(false);
      const value = gist(challenge());
      return Promise.resolve(value instanceof Response ? value : Response.json(value));
    });
    return { fetcher, provider: new GitHubProvider(fetcher) };
  }

  function validGist(challenge: string): Gist {
    return {
      public: false,
      owner: { id: 42, login: "Alice" },
      files: { "lean-eval-maintainer-session.txt": { truncated: false, content: challenge } },
    };
  }

  async function requestChallenge(env: RuntimeEnv = sessionEnv, login = "alice"): Promise<Response> {
    return handleRequest(
      jsonRequest("/api/v1/agent/session-challenges", { login, verifier_digest: await sha256Hex(verifier) }),
      env,
      LIFECYCLE,
      { now: () => NOW_MS },
    );
  }

  async function exchange(
    challenge: string,
    gist: (challenge: string) => Gist | Response,
    options: Readonly<{ env?: RuntimeEnv; nowMs?: number; verifier?: string }> = {},
  ): Promise<Response> {
    const { provider } = gistProvider(gist, () => challenge);
    return handleRequest(
      jsonRequest("/api/v1/agent/sessions", {
        challenge,
        gist_id: "abcde",
        verifier: options.verifier ?? verifier,
      }),
      options.env ?? sessionEnv,
      LIFECYCLE,
      { now: () => options.nowMs ?? NOW_MS + 30_000, provider },
    );
  }

  async function issuedChallenge(): Promise<string> {
    const response = await requestChallenge();
    expect(response.status).toBe(201);
    const body = await response.json<{ challenge: string; gist_content: string; gist_file: string; expires_at: string }>();
    expect(body.gist_content).toBe(body.challenge);
    expect(body.gist_file).toBe("lean-eval-maintainer-session.txt");
    expect(body.expires_at).toBe(new Date((NOW_S + 600) * 1000).toISOString());
    return body.challenge;
  }

  function decision(auth: string, eventId: string): Request {
    return new Request(`https://submit.test/api/v1/model-identities/${modelId}/decisions`, {
      method: "POST",
      headers: { authorization: auth, "content-type": "application/json", "idempotency-key": eventId },
      body: JSON.stringify({ decision: "approve" }),
    });
  }

  it("keeps both routes dark unless its own gate and the maintainer API are effective", async () => {
    const ungated: RuntimeEnv = { ...sessionEnv };
    delete (ungated as { AGENT_SESSION_API_ENABLED?: string }).AGENT_SESSION_API_ENABLED;
    for (const env of [
      ungated,
      { ...sessionEnv, AGENT_SESSION_API_ENABLED: "false" },
      { ...sessionEnv, AGENT_SESSION_API_ENABLED: "TRUE" },
      { ...sessionEnv, MODEL_IDENTITY_MAINTAINER_API_ENABLED: "false" },
      { ...sessionEnv, MODEL_IDENTITY_MAINTAINERS: "[]" },
      { ...sessionEnv, MODEL_IDENTITY_STATE_CONTRACT_COMMIT: "b".repeat(40) },
      { ...ENV, INTAKE_ENABLED: "true" },
    ] satisfies RuntimeEnv[]) {
      const challenge = await requestChallenge(env);
      const exchanged = await handleRequest(
        jsonRequest("/api/v1/agent/sessions", { challenge: "x", gist_id: "abcde", verifier }),
        env,
        LIFECYCLE,
        { now: () => NOW_MS },
      );
      expect([challenge.status, exchanged.status]).toEqual([404, 404]);
    }
  });

  it("mints a ten-minute maintainer session that authorizes the decision route", async () => {
    const challenge = await issuedChallenge();
    const response = await exchange(challenge, validGist);
    expect(response.status).toBe(201);
    const body = await response.json<{ session_token: string; expires_at: string; login: string }>();
    expect(body.login).toBe("alice");
    expect(body.expires_at).toBe(new Date((NOW_S + 30 + 600) * 1000).toISOString());
    await expect(verifyToken(SECRET, body.session_token, "maintainer_session", NOW_S + 30)).resolves.toEqual({
      kind: "maintainer_session",
      login: "alice",
      github_id: 42,
      proof_kind: "secret_gist_maintainer_v1",
      issued_at: NOW_S + 30,
      expires_at: NOW_S + 630,
    });

    const state = new MemoryState();
    const accepted = await handleRequest(
      decision(`Bearer ${body.session_token}`, "019debd0-1968-7000-8000-000000000031"),
      sessionEnv,
      LIFECYCLE,
      { now: () => NOW_MS + 60_000, state },
    );
    expect(accepted.status).toBe(201);
    expect(state.modelIdentityDecisions).toEqual([expect.objectContaining({
      modelId,
      reviewerLogin: "alice",
      decision: "approve",
    })]);
    const expired = await handleRequest(
      decision(`Bearer ${body.session_token}`, "019debd0-1968-7000-8000-000000000032"),
      sessionEnv,
      LIFECYCLE,
      { now: () => NOW_MS + 631_000, state },
    );
    expect(expired.status).toBe(401);
    expect(state.modelIdentityDecisions).toHaveLength(1);
  });

  it("refuses challenges and decisions for identities outside the maintainer list", async () => {
    expect((await requestChallenge(sessionEnv, "mallory")).status).toBe(404);
    const state = new MemoryState();
    for (const [githubId, login] of [[43, "mallory"], [43, "alice"], [42, "renamed-alice"]] as const) {
      const token = await signToken(SECRET, {
        kind: "maintainer_session",
        login,
        github_id: githubId,
        proof_kind: "secret_gist_maintainer_v1",
        issued_at: NOW_S,
        expires_at: NOW_S + 600,
      });
      const response = await handleRequest(
        decision(`Bearer ${token}`, "019debd0-1968-7000-8000-000000000033"),
        sessionEnv,
        LIFECYCLE,
        { now: () => NOW_MS, state },
      );
      expect(response.status).toBe(404);
    }
    expect(state.modelIdentityDecisions).toHaveLength(0);
  });

  it("rejects a gist with the wrong owner, visibility, file, or content", async () => {
    const challenge = await issuedChallenge();
    for (const gist of [
      (value: string): Gist => ({ ...validGist(value), owner: { id: 43, login: "mallory" } }),
      (value: string): Gist => ({ ...validGist(value), owner: { id: 43, login: "alice" } }),
      (value: string): Gist => ({ ...validGist(value), public: true }),
      (value: string): Gist => ({
        ...validGist(value),
        files: { "lean-eval-proof.txt": { truncated: false, content: value } },
      }),
      (value: string): Gist => ({
        ...validGist(value),
        files: { "lean-eval-maintainer-session.txt": { truncated: false, content: `${value}\n` } },
      }),
      (value: string): Gist => ({
        ...validGist(value),
        files: { "lean-eval-maintainer-session.txt": { truncated: true, content: value } },
      }),
      () => new Response("missing", { status: 404 }),
    ]) {
      const response = await exchange(challenge, gist);
      expect(response.status).toBe(401);
      expect(await response.json()).toEqual({ error: "authentication_failed" });
    }
  });

  it("keeps GitHub unavailability distinct from a failed proof", async () => {
    const challenge = await issuedChallenge();
    for (const status of [403, 502]) {
      const response = await exchange(challenge, () => new Response("unavailable", { status }));
      expect(response.status).toBe(503);
    }
  });

  it("bounds gist reads per maintainer, not per caller-chosen header", async () => {
    const challenge = await issuedChallenge();
    const keys: string[] = [];
    const { fetcher, provider } = gistProvider(validGist, () => challenge);
    const response = await handleRequest(
      new Request("https://submit.test/api/v1/agent/sessions", {
        method: "POST",
        headers: { "content-type": "application/json", "user-agent": "rotating-agent" },
        body: JSON.stringify({ challenge, gist_id: "abcde", verifier }),
      }),
      sessionEnv,
      LIFECYCLE,
      {
        now: () => NOW_MS + 30_000,
        provider,
        rateLimit: (key) => {
          keys.push(key);
          return Promise.resolve({ success: !key.startsWith("maintainer-session-attempt:") });
        },
      },
    );
    expect(response.status).toBe(429);
    expect(keys).toContain("maintainer-session-attempt:alice");
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("requires the client-held verifier bound into the challenge", async () => {
    const challenge = await issuedChallenge();
    const response = await exchange(challenge, validGist, { verifier: "w".repeat(43) });
    expect(response.status).toBe(401);
  });

  it("rejects an expired challenge", async () => {
    const challenge = await issuedChallenge();
    const response = await exchange(challenge, validGist, { nowMs: NOW_MS + 600_000 });
    expect(response.status).toBe(401);
  });

  it("refuses a challenge minted for a maintainer later removed from the list", async () => {
    const challenge = await issuedChallenge();
    const response = await exchange(challenge, validGist, {
      env: { ...sessionEnv, MODEL_IDENTITY_MAINTAINERS: JSON.stringify([{ github_id: 7, login: "bob" }]) },
    });
    expect(response.status).toBe(404);
  });

  it("never accepts a submission challenge as a session challenge or vice versa", async () => {
    const submissionChallenge = await signToken(SECRET, makeAgentChallenge({
      login: "alice",
      gist_id: "abcde",
      source_repository: "alice/proofs",
      source_commit: "a".repeat(40),
    }, NOW_S));
    const asSession = await exchange(submissionChallenge, (value) => ({
      ...validGist(value),
      files: {
        "lean-eval-proof.txt": { truncated: false, content: value },
        "lean-eval-maintainer-session.txt": { truncated: false, content: value },
      },
    }));
    expect(asSession.status).toBe(401);

    const sessionChallenge = await issuedChallenge();
    const asSubmission = await handleRequest(
      jsonRequest("/api/v1/agent/submissions", { challenge: sessionChallenge, submission: INTAKE_SUBMISSION }),
      ENV,
      LIFECYCLE,
      { now: () => NOW_MS + 30_000, provider: gistProvider(validGist, () => sessionChallenge).provider },
    );
    expect(asSubmission.status).toBe(401);
  });
});
