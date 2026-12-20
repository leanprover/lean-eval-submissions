import { describe, expect, it } from "vitest";

import {
  makeAgentChallenge,
  makeAgentSession,
  makeMaintainerSession,
  makeMaintainerSessionChallenge,
  signToken,
  verifyToken,
  verifyUserSession,
  type AgentSession,
  type BrowserSession,
  type MaintainerSession,
  type MaintainerSessionChallenge,
} from "../src/auth";

const NOW = 1_800_000_000;
const SECRET = "test-only-agent-session-signing-secret";

function challenge() {
  return makeAgentChallenge({
    login: "owner",
    source_repository: "owner/private-proof",
    source_commit: "a".repeat(40),
    gist_id: "abcde",
  }, NOW);
}

describe("source-bound agent sessions", () => {
  it("retains the exact secret-gist/tag/source-commit proof in the signed session", async () => {
    const session = makeAgentSession({ id: 42, login: "owner" }, challenge(), NOW);
    const token = await signToken(SECRET, session);
    await expect(verifyToken<AgentSession>(SECRET, token, "agent_session", NOW))
      .resolves.toEqual(session);
    await expect(verifyUserSession(SECRET, token, NOW)).resolves.toEqual(session);
    expect(session).toMatchObject({
      kind: "agent_session",
      github_id: 42,
      login: "owner",
      source_repository: "owner/private-proof",
      source_commit: "a".repeat(40),
      proof_kind: "secret_gist_tag_source_commit_v1",
    });
    await expect(verifyToken<BrowserSession>(SECRET, token, "browser_session", NOW))
      .rejects.toThrow(/fields|purpose/);
  });

  it("still accepts a separately issued OAuth browser session", async () => {
    const session: BrowserSession = {
      kind: "browser_session",
      login: "owner",
      github_id: 42,
      issued_at: NOW,
      expires_at: NOW + 3600,
    };
    const token = await signToken(SECRET, session);
    await expect(verifyUserSession(SECRET, token, NOW)).resolves.toEqual(session);
  });

  it("rejects identity drift and malformed source bindings", async () => {
    expect(() => makeAgentSession({ id: 42, login: "other-owner" }, challenge(), NOW))
      .toThrow(/identity/);
    const malformed: AgentSession = {
      ...makeAgentSession({ id: 42, login: "owner" }, challenge(), NOW),
      source_commit: "A".repeat(40),
    };
    await expect(verifyToken<AgentSession>(
      SECRET,
      await signToken(SECRET, malformed),
      "agent_session",
      NOW,
    )).rejects.toThrow(/source proof/);
  });
});

describe("headless maintainer sessions", () => {
  const maintainer = { github_id: 42, login: "owner" };
  const digest = "d".repeat(64);

  it("accepts a maintainer session as a user session and nothing else as one", async () => {
    const sessionChallenge = makeMaintainerSessionChallenge(maintainer, digest, NOW);
    const session = makeMaintainerSession({ id: 42, login: "owner" }, sessionChallenge, NOW);
    const sessionToken = await signToken(SECRET, session);
    await expect(verifyUserSession(SECRET, sessionToken, NOW)).resolves.toEqual(session);
    await expect(verifyToken<AgentSession>(SECRET, sessionToken, "agent_session", NOW)).rejects.toThrow(/fields/);
    const challengeToken = await signToken(SECRET, sessionChallenge);
    await expect(verifyUserSession(SECRET, challengeToken, NOW)).rejects.toThrow();
    await expect(verifyToken(SECRET, challengeToken, "agent_challenge", NOW)).rejects.toThrow(/fields/);
    await expect(verifyToken<MaintainerSessionChallenge>(SECRET, challengeToken, "maintainer_session_challenge", NOW))
      .resolves.toEqual(sessionChallenge);
    const submissionChallenge = await signToken(SECRET, challenge());
    await expect(verifyToken(SECRET, submissionChallenge, "maintainer_session_challenge", NOW)).rejects.toThrow(/fields/);
  });

  it("caps both maintainer token kinds at ten minutes", async () => {
    const challenge = makeMaintainerSessionChallenge(maintainer, digest, NOW);
    expect(challenge.expires_at - challenge.issued_at).toBe(600);
    const session = makeMaintainerSession({ id: 42, login: "owner" }, challenge, NOW);
    expect(session.expires_at - session.issued_at).toBe(600);
    const longSession: MaintainerSession = { ...session, expires_at: NOW + 601 };
    await expect(verifyUserSession(SECRET, await signToken(SECRET, longSession), NOW)).rejects.toThrow();
    const longChallenge: MaintainerSessionChallenge = { ...challenge, expires_at: NOW + 601 };
    await expect(verifyToken(SECRET, await signToken(SECRET, longChallenge), "maintainer_session_challenge", NOW))
      .rejects.toThrow(/timing/);
  });

  it("binds the session to the challenge's exact GitHub ID and login", () => {
    const challenge = makeMaintainerSessionChallenge(maintainer, digest, NOW);
    expect(() => makeMaintainerSession({ id: 43, login: "owner" }, challenge, NOW)).toThrow(/identity/);
    expect(() => makeMaintainerSession({ id: 42, login: "other" }, challenge, NOW)).toThrow(/identity/);
    expect(() => makeMaintainerSessionChallenge(maintainer, "D".repeat(64), NOW)).toThrow(/digest/);
  });
});
