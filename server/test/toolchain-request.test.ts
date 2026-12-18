import { beforeEach, describe, expect, it, vi } from "vitest";

import tomlVectors from "./fixtures/toml-subset-vectors-v1.json";
import vectors from "./fixtures/toolchain-request-vectors-v1.json";
import { clearBenchmarkFileCache, GitHubProvider, type IntakeProblem } from "../src/github-provider";
import {
  decodeToolchainRegistry,
  MAX_SOURCE_BLOB_READS,
  problemSupportRoles,
  pythonAsciiStrip,
  UnsupportedToolchainError,
  type ToolchainCheck,
} from "../src/toolchain-request";
import { parseTomlSubset } from "../src/toml-subset";

const BENCHMARK_COMMIT = "b".repeat(40);
const SOURCE_COMMIT = "a".repeat(40);
const REPOSITORY = "alice/proofs";

type FileEntry = Readonly<{ mode: string; content: string }>;
type Files = Readonly<Record<string, FileEntry>>;

const encoder = new TextEncoder();

async function blobOid(bytes: Uint8Array): Promise<string> {
  const header = encoder.encode(`blob ${String(bytes.byteLength)}\0`);
  const material = new Uint8Array(header.byteLength + bytes.byteLength);
  material.set(header);
  material.set(bytes, header.byteLength);
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-1", material));
  return Array.from(digest, (byte) => byte.toString(16).padStart(2, "0")).join("");
}

function base64(bytes: Uint8Array): string {
  return btoa(String.fromCharCode(...bytes));
}

function url(input: RequestInfo | URL): string {
  return input instanceof Request ? input.url : input.toString();
}

function manifest(problem: string, supported: readonly string[] | null, extra = ""): string {
  return [
    `id = "${problem}"`,
    'group = "formalization-evaluation"',
    'status = "active"',
    "visible = true",
    "statement_revision = 2",
    ...(supported === null ? [] : [`supported_configurations = ${JSON.stringify(supported)}`]),
    "",
  ].join("\n") + extra;
}

type Benchmark = Readonly<{
  registry: unknown;
  toolchains: Readonly<Record<string, string>>;
  problems: Readonly<Record<string, Readonly<{
    supported_configurations: readonly string[] | null;
    stub: string;
    manifest_extra?: string;
  }>>>;
}>;

function benchmarkFetch(benchmark: Benchmark): ReturnType<typeof vi.fn<typeof fetch>> {
  const files = new Map<string, string>([["supported-toolchains.json", JSON.stringify(benchmark.registry)]]);
  for (const [path, pin] of Object.entries(benchmark.toolchains)) files.set(`${path}/lean-toolchain`, pin);
  for (const [problem, data] of Object.entries(benchmark.problems)) {
    files.set(`manifests/problems/${problem}.toml`, manifest(problem, data.supported_configurations, data.manifest_extra));
    files.set(`generated/${problem}/Submission.lean`, data.stub);
  }
  return vi.fn<typeof fetch>(async (input, init) => {
    const target = new URL(url(input));
    expect(target.searchParams.get("ref")).toBe(BENCHMARK_COMMIT);
    expect(new Headers(init?.headers).get("x-lean-eval-expected-commit")).toBe(BENCHMARK_COMMIT);
    const path = target.pathname.replace("/repos/leanprover/lean-eval/contents/", "");
    const text = files.get(path);
    if (text === undefined) return Response.json({ message: "Not Found" }, { status: 404 });
    const bytes = encoder.encode(text);
    return Response.json({
      type: "file", path, encoding: "base64", content: base64(bytes), size: bytes.byteLength, sha: await blobOid(bytes),
    });
  });
}

async function sourceFetch(files: Files, options: Readonly<{ truncated?: boolean }> = {}) {
  const tree: Record<string, unknown>[] = [];
  const directories = new Set<string>();
  for (const [path, entry] of Object.entries(files)) {
    const bytes = encoder.encode(entry.content);
    const sha = await blobOid(bytes);
    tree.push({ path, mode: entry.mode, type: "blob", sha, size: bytes.byteLength });
    const parts = path.split("/");
    for (let index = 1; index < parts.length; index += 1) directories.add(parts.slice(0, index).join("/"));
  }
  for (const directory of directories) tree.push({ path: directory, mode: "040000", type: "tree", sha: "e".repeat(40) });
  tree.sort((left, right) => String(left.path).localeCompare(String(right.path)));
  return vi.fn<typeof fetch>((input, init) => {
    const target = new URL(url(input));
    const expected = new Headers(init?.headers).get("x-lean-eval-expected-commit");
    if (target.pathname === `/repos/${REPOSITORY}/git/trees/${SOURCE_COMMIT}`) {
      expect(target.searchParams.get("recursive")).toBe("1");
      expect(expected).toBe(SOURCE_COMMIT);
      return Promise.resolve(Response.json({ sha: "c".repeat(40), tree, truncated: options.truncated ?? false }));
    }
    const prefix = `/repos/${REPOSITORY}/contents/`;
    const path = target.pathname.startsWith(prefix)
      ? target.pathname.slice(prefix.length).split("/").map(decodeURIComponent).join("/")
      : undefined;
    const entry = path === undefined ? undefined : files[path];
    if (path === undefined || entry === undefined) {
      return Promise.reject(new Error(`unexpected source request: ${target.href}`));
    }
    expect(target.searchParams.get("ref")).toBe(SOURCE_COMMIT);
    expect(expected).toBe(SOURCE_COMMIT);
    const bytes = encoder.encode(entry.content);
    return blobOid(bytes).then((sha) => Response.json({
      type: "file", path, sha, encoding: "base64", content: base64(bytes), size: bytes.byteLength,
    }));
  });
}

function problem(problemId: string): IntakeProblem {
  return { problemId, problemGroup: "formalization-evaluation", statementRevision: 2, benchmarkCommit: BENCHMARK_COMMIT };
}

async function check(
  files: Files,
  problemId: string,
  benchmark: Benchmark = vectors.benchmark,
  options: Readonly<{ truncated?: boolean }> = {},
): Promise<{
  result: ToolchainCheck | UnsupportedToolchainError;
  source: ReturnType<typeof vi.fn<typeof fetch>>;
  bench: ReturnType<typeof vi.fn<typeof fetch>>;
}> {
  const source = await sourceFetch(files, options);
  const bench = benchmarkFetch(benchmark);
  const provider = new GitHubProvider(
    undefined, undefined, source, undefined, undefined, undefined, bench, source,
  );
  try {
    return { result: await provider.verifySourceToolchain(REPOSITORY, SOURCE_COMMIT, problem(problemId)), source, bench };
  } catch (error) {
    if (error instanceof UnsupportedToolchainError) return { result: error, source, bench };
    throw error;
  }
}

describe("intake toolchain request mirror", () => {
  beforeEach(() => {
    clearBenchmarkFileCache();
  });

  // The vectors also record the authoritative selector's outcome, checked
  // against leanprover/lean-eval's select_submission_toolchain.py when the
  // vectors change. Intake may only refuse what the selector refuses.
  for (const vector of vectors.cases) {
    it(`${vector.expected}s: ${vector.name}`, async () => {
      if (vector.expected === "reject") expect(vector.python).toBe("reject");
      const { result } = await check(vector.files, vector.problem);
      if (vector.expected === "reject") {
        expect(result).toBeInstanceOf(UnsupportedToolchainError);
        expect(result).toMatchObject({
          requestedToolchain: vector.requested_toolchain,
          toolchainFile: vector.toolchain_file,
          supportedToolchains: vector.supported_toolchains,
        });
      } else if ("skip_reason" in vector) {
        expect(result).toEqual({ status: "skipped", reason: vector.skip_reason });
      } else {
        expect(result).toEqual({ status: "checked" });
      }
    });
  }

  it("bounds source reads and leaves larger sources to the selector", async () => {
    const files: Record<string, FileEntry> = {};
    for (let index = 0; index <= MAX_SOURCE_BLOB_READS; index += 1) {
      files[`w${String(index).padStart(2, "0")}/lean-toolchain`] = { mode: "100644", content: `leanprover/lean4:v4.0.${String(index)}\n` };
      files[`w${String(index).padStart(2, "0")}/lakefile.toml`] = { mode: "100644", content: 'name = "unrelated"\n' };
      files[`w${String(index).padStart(2, "0")}/Submission.lean`] = { mode: "100644", content: `-- ${String(index)}\n` };
    }
    const { result, source } = await check(files, "two_plus_two");
    expect(result).toEqual({ status: "skipped", reason: "source_workspaces_exceed_bound" });
    expect(source).toHaveBeenCalledOnce();
  });

  it("reads only the pins of attempted workspaces when every request is supported", async () => {
    const supported = vectors.cases.find((vector) => vector.name === "supported workspace pin overrides a dropped root pin");
    if (supported === undefined) throw new Error("missing vector");
    const { result, source } = await check(supported.files, supported.problem);
    expect(result).toEqual({ status: "checked" });
    // The tree and the one closest pin; no lakefile is needed.
    expect(source).toHaveBeenCalledTimes(2);
  });

  it("spends no benchmark read when no attempted workspace has a pin", async () => {
    const unpinned = vectors.cases.find((vector) => vector.name === "missing pin selects the default");
    if (unpinned === undefined) throw new Error("missing vector");
    const { result, source, bench } = await check(unpinned.files, unpinned.problem);
    expect(result).toEqual({ status: "checked" });
    expect(source).toHaveBeenCalledOnce();
    expect(bench).not.toHaveBeenCalled();
  });

  it("reads each benchmark file once per benchmark commit", async () => {
    const refused = vectors.cases[0];
    if (refused === undefined) throw new Error("missing vector");
    const first = await check(refused.files, refused.problem);
    const second = await check(refused.files, refused.problem);
    expect(first.result).toBeInstanceOf(UnsupportedToolchainError);
    expect(second.result).toBeInstanceOf(UnsupportedToolchainError);
    expect(first.bench).toHaveBeenCalledTimes(6);
    expect(second.bench).not.toHaveBeenCalled();
  });

  it("leaves an incomplete source tree to the selector", async () => {
    const files = vectors.cases[0]?.files;
    if (files === undefined) throw new Error("missing vector");
    const { result, source } = await check(files, "two_plus_two", vectors.benchmark, { truncated: true });
    expect(result).toEqual({ status: "skipped", reason: "source_tree_incomplete" });
    expect(source).toHaveBeenCalledOnce();
  });

  it("skips a benchmark registry whose configurations it cannot read exactly", async () => {
    const files = vectors.cases[0]?.files;
    if (files === undefined) throw new Error("missing vector");
    const registry = { ...vectors.benchmark.registry, configurations: { latest: "." } };
    const { result, source } = await check(files, "two_plus_two", { ...vectors.benchmark, registry });
    expect(result).toEqual({ status: "skipped", reason: "benchmark_registry_undecidable" });
    expect(source).toHaveBeenCalledOnce();
  });

  it("propagates a benchmark read failure for intake to log and skip", async () => {
    const files = vectors.cases[0]?.files;
    if (files === undefined) throw new Error("missing vector");
    const source = await sourceFetch(files);
    const benchmark = vi.fn<typeof fetch>(() => Promise.resolve(Response.json({ error: "broker_unavailable" }, { status: 503 })));
    const provider = new GitHubProvider(undefined, undefined, source, undefined, undefined, undefined, benchmark, source);
    await expect(provider.verifySourceToolchain(REPOSITORY, SOURCE_COMMIT, problem("two_plus_two")))
      .rejects.toMatchObject({ status: 503 });
    expect(source).toHaveBeenCalledOnce();
  });

  it("stops at its overall deadline", async () => {
    const files = vectors.cases[0]?.files;
    if (files === undefined) throw new Error("missing vector");
    const source = await sourceFetch(files);
    const provider = new GitHubProvider(
      undefined, undefined, source, undefined, undefined, undefined, benchmarkFetch(vectors.benchmark), source,
    );
    const deadline = new AbortController();
    deadline.abort(new DOMException("deadline", "TimeoutError"));
    const signals: (AbortSignal | null | undefined)[] = [];
    source.mockImplementationOnce((_input, init) => {
      signals.push(init?.signal);
      return Promise.reject(init?.signal?.reason as Error);
    });
    await expect(provider.verifySourceToolchain(REPOSITORY, SOURCE_COMMIT, problem("two_plus_two"), deadline.signal))
      .rejects.toMatchObject({ name: "TimeoutError" });
    expect(signals[0]?.aborted).toBe(true);
  });

  it("refuses source trees larger than its bound", async () => {
    const source = vi.fn<typeof fetch>(() => Promise.resolve(new Response("x".repeat(2 * 1024 * 1024 + 1))));
    const provider = new GitHubProvider(
      undefined, undefined, source, undefined, undefined, undefined, benchmarkFetch(vectors.benchmark), source,
    );
    await expect(provider.verifySourceToolchain(REPOSITORY, SOURCE_COMMIT, problem("two_plus_two")))
      .rejects.toMatchObject({ status: 413 });
  });
});

describe("TOML subset", () => {
  // tests/test_toolchain_request_vectors.py checks that tomllib reads every
  // accepted document to the same root values.
  it("reads exactly the recorded documents and refuses the rest", () => {
    for (const vector of tomlVectors.cases) {
      const root = parseTomlSubset(vector.text);
      expect(root === null ? null : Object.fromEntries(root), JSON.stringify(vector.text)).toEqual(vector.subset_root);
    }
  });
});

describe("toolchain registry and manifest decoding", () => {
  it("assigns each configuration its first support role, as configuration_alias does", () => {
    const registry = decodeToolchainRegistry(JSON.stringify(vectors.benchmark.registry));
    expect(registry === null ? null : Object.fromEntries(registry.roles)).toEqual({
      latest: "latest",
      "leanprover/lean4:v4.37.0": "rc",
      "leanprover/lean4:v4.36.0": "previous-stable",
    });
    const variant = decodeToolchainRegistry(JSON.stringify({
      default: "latest",
      configurations: { latest: "toolchains/latest", stacks: "toolchains/stacks", orphan: "toolchains/orphan" },
      variants: { stacks: { support_role: "stable" } },
    }));
    expect(variant === null ? null : Object.fromEntries(variant.roles)).toEqual({ latest: "latest", stacks: "stable" });
  });

  it("refuses registries outside the exactly decidable shape", () => {
    for (const text of [
      "not json",
      "[]",
      JSON.stringify({ configurations: { latest: "toolchains/latest" } }),
      JSON.stringify({ default: "latest", configurations: {} }),
      JSON.stringify({ default: "latest", configurations: { latest: "toolchains/../x" } }),
      JSON.stringify({ default: "latest", configurations: { latest: "toolchains/latest" }, variants: [] }),
    ]) {
      expect(decodeToolchainRegistry(text)).toBeNull();
    }
  });

  it("reads supported_configurations from the root table and otherwise allows every role", () => {
    const all = ["latest", "rc", "stable", "previous-stable"];
    expect([...problemSupportRoles('id = "p"\n')]).toEqual(all);
    expect([...problemSupportRoles('supported_configurations = ["latest", "rc"]\n')]).toEqual(["latest", "rc"]);
    expect([...problemSupportRoles('supported_configurations = ["latest", "unknown"]\n')]).toEqual(all);
    expect([...problemSupportRoles('[extra]\nsupported_configurations = ["latest"]\n')]).toEqual(all);
  });

  it("strips the whitespace Python strips", () => {
    expect(pythonAsciiStrip("\x1c\t leanprover/lean4:v4.37.0\r\n\x0b")).toBe("leanprover/lean4:v4.37.0");
    expect(pythonAsciiStrip("a b")).toBe("a b");
  });
});
