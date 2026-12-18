// Early intake mirror of the benchmark's submission toolchain selection.
//
// The authoritative selection is leanprover/lean-eval's
// scripts/select_submission_toolchain.py, which the archive and evaluation
// lanes run against the archived source. Intake reads the same benchmark files
// (supported-toolchains.json, each configuration's lean-toolchain, and the
// problem manifest's supported_configurations) at the exact benchmark commit it
// used to resolve the problem, and the same source files (each problem
// workspace's lakefile.toml and Submission.lean, and the closest lean-toolchain)
// at the exact source commit. It only rejects a request that selection would
// certainly reject. Anything it cannot decide exactly is left to the
// authoritative selection, so this check can make late rejections rarer but
// can never refuse a submission that selection would accept.

export const SUPPORT_ROLES = ["latest", "rc", "stable", "previous-stable"] as const;
export type SupportRole = (typeof SUPPORT_ROLES)[number];

const CONFIGURATION_PATH = /^toolchains\/[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$/;
const OBJECT_ID = /^[0-9a-f]{40}$/;
const REGULAR_FILE_MODES = new Set(["100644", "100755"]);
export const MAX_CONFIGURATIONS = 8;
// The selector rejects larger lean-toolchain files without reading them.
export const MAX_TOOLCHAIN_FILE_BYTES = 256;
// Workspace lakefiles are small; larger ones are left to the selector.
export const MAX_LAKEFILE_BYTES = 64 * 1024;
// Distinct source blobs read per submission; more workspaces skip the check.
export const MAX_SOURCE_BLOB_READS = 16;

export type ToolchainRegistry = Readonly<{
  configurations: ReadonlyMap<string, string>;
  roles: ReadonlyMap<string, SupportRole>;
}>;

function isRole(value: unknown): value is SupportRole {
  return typeof value === "string" && (SUPPORT_ROLES as readonly string[]).includes(value);
}

function plainObject(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null;
}

/**
 * Decode supported-toolchains.json. Each configuration's role follows
 * problem_configurations.configuration_alias: the first support role whose
 * alias names it, else a variant's declared support role. A configuration
 * without a role cannot be selected successfully. Returns null when the
 * registry is outside the shape this mirror can decide exactly.
 */
export function decodeToolchainRegistry(text: string): ToolchainRegistry | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text) as unknown;
  } catch {
    return null;
  }
  const data = plainObject(parsed);
  const declared = plainObject(data?.configurations);
  if (data === null || declared === null || typeof data.default !== "string") return null;
  const entries = Object.entries(declared);
  if (entries.length < 1 || entries.length > MAX_CONFIGURATIONS) return null;
  const configurations = new Map<string, string>();
  for (const [name, path] of entries) {
    if (typeof path !== "string" || !CONFIGURATION_PATH.test(path)) return null;
    configurations.set(name, path);
  }
  const variants = data.variants === undefined ? {} : plainObject(data.variants);
  if (variants === null) return null;
  const roles = new Map<string, SupportRole>();
  for (const name of configurations.keys()) {
    const alias = SUPPORT_ROLES.find((role) =>
      (role in data ? data[role] : role === "rc" ? data.default : role) === name);
    const variant = Object.hasOwn(variants, name) ? plainObject(variants[name]) : null;
    const role = alias ?? (isRole(variant?.support_role) ? variant.support_role : undefined);
    if (role !== undefined) roles.set(name, role);
  }
  return { configurations, roles };
}

function rootTable(text: string): string {
  const tableStart = text.search(/^[\t ]*\[/mu);
  return tableStart === -1 ? text : text.slice(0, tableStart);
}

/**
 * Read a manifest's supported_configurations. Absent means every role, as in
 * problem_configurations.supported_configurations. Any value this mirror does
 * not recognize also yields every role, so intake never rejects on it.
 */
export function problemSupportRoles(manifest: string): ReadonlySet<SupportRole> {
  const all = new Set<SupportRole>(SUPPORT_ROLES);
  const matches = [...rootTable(manifest).matchAll(/^supported_configurations[\t ]*=[\t ]*\[([^\]\n]*)\][\t ]*\r?$/gmu)];
  if (matches.length !== 1) return all;
  const items = (matches[0]?.[1] ?? "").split(",").map((item) => item.trim()).filter((item) => item !== "");
  const roles = new Set<SupportRole>();
  for (const item of items) {
    const value = /^"([a-z-]+)"$/u.exec(item)?.[1];
    if (!isRole(value)) return all;
    roles.add(value);
  }
  return roles.size === 0 ? all : roles;
}

/**
 * Python's str.strip() on ASCII text. JavaScript's trim() differs on the
 * ASCII information separators, which Python also treats as whitespace.
 */
const PYTHON_ASCII_WHITESPACE = new Set([0x09, 0x0a, 0x0b, 0x0c, 0x0d, 0x1c, 0x1d, 0x1e, 0x1f, 0x20]);

export function pythonAsciiStrip(text: string): string {
  let start = 0;
  let end = text.length;
  while (start < end && PYTHON_ASCII_WHITESPACE.has(text.charCodeAt(start))) start += 1;
  while (end > start && PYTHON_ASCII_WHITESPACE.has(text.charCodeAt(end - 1))) end -= 1;
  return text.slice(start, end);
}

/**
 * Toolchains that can select at least one configuration whose role the
 * problem supports. A request for any other toolchain is rejected by the
 * selector, either as an unknown toolchain or by require_supported.
 */
export function problemToolchains(
  registry: ToolchainRegistry,
  toolchainByConfiguration: ReadonlyMap<string, string>,
  roles: ReadonlySet<SupportRole>,
): string[] {
  const result = new Set<string>();
  for (const [name, toolchain] of toolchainByConfiguration) {
    const role = registry.roles.get(name);
    if (role !== undefined && roles.has(role)) result.add(toolchain);
  }
  return [...result].sort();
}

export type SourceTreeEntry = Readonly<{
  path: string;
  mode: string;
  type: string;
  sha: string;
  size: number | null;
}>;

export type WorkspaceCandidate = Readonly<{
  directory: string;
  lakefile: SourceTreeEntry;
  // The closest entry named lean-toolchain at or above the workspace, of any
  // kind: the selector treats a non-file pin as an invalid request.
  pin: SourceTreeEntry | null;
}>;

/** Decode a recursive GitHub tree, or return null when it is incomplete or malformed. */
export function decodeSourceTree(value: unknown): SourceTreeEntry[] | null {
  const data = plainObject(value);
  if (data?.truncated !== false || !Array.isArray(data.tree)) return null;
  const entries: SourceTreeEntry[] = [];
  for (const raw of data.tree as unknown[]) {
    const entry = plainObject(raw);
    if (
      entry === null || typeof entry.path !== "string" || entry.path === "" ||
      typeof entry.mode !== "string" || typeof entry.type !== "string" ||
      typeof entry.sha !== "string" || !OBJECT_ID.test(entry.sha) ||
      (entry.size !== undefined && (typeof entry.size !== "number" || !Number.isSafeInteger(entry.size)))
    ) {
      return null;
    }
    entries.push({
      path: entry.path,
      mode: entry.mode,
      type: entry.type,
      sha: entry.sha,
      size: typeof entry.size === "number" ? entry.size : null,
    });
  }
  return entries;
}

function split(path: string): { directory: string; name: string } {
  const index = path.lastIndexOf("/");
  return index === -1
    ? { directory: "", name: path }
    : { directory: path.slice(0, index), name: path.slice(index + 1) };
}

function parent(directory: string): string | null {
  if (directory === "") return null;
  const index = directory.lastIndexOf("/");
  return index === -1 ? "" : directory.slice(0, index);
}

export function isRegularBlob(entry: SourceTreeEntry): boolean {
  return entry.type === "blob" && REGULAR_FILE_MODES.has(entry.mode);
}

/**
 * Directories that the selector may treat as attempted workspaces: a regular
 * lakefile.toml next to a regular Submission.lean that is not byte-identical
 * to the benchmark's pristine stub. The selector additionally requires the
 * lakefile's root name to be the problem, which the caller checks.
 */
export function workspaceCandidates(
  entries: readonly SourceTreeEntry[],
  stubBlobSha: string,
): WorkspaceCandidate[] {
  const pins = new Map<string, SourceTreeEntry>();
  const lakefiles = new Map<string, SourceTreeEntry>();
  const submissions = new Map<string, SourceTreeEntry>();
  for (const entry of entries) {
    const { directory, name } = split(entry.path);
    if (name === "lean-toolchain") pins.set(directory, entry);
    else if (name === "lakefile.toml" && isRegularBlob(entry)) lakefiles.set(directory, entry);
    else if (name === "Submission.lean" && isRegularBlob(entry)) submissions.set(directory, entry);
  }
  const candidates: WorkspaceCandidate[] = [];
  for (const [directory, lakefile] of lakefiles) {
    const submission = submissions.get(directory);
    if (submission === undefined || submission.sha === stubBlobSha) continue;
    let pin: SourceTreeEntry | null = null;
    for (let current: string | null = directory; current !== null; current = parent(current)) {
      const found = pins.get(current);
      if (found !== undefined) {
        pin = found;
        break;
      }
    }
    candidates.push({ directory, lakefile, pin });
  }
  return candidates.sort((left, right) => left.directory.localeCompare(right.directory));
}

/**
 * Whether a lakefile's root table names this problem in the exact form Lake
 * generates. Other spellings are left to the selector.
 */
export function lakefileNamesProblem(text: string, problemId: string): boolean {
  // tomllib refuses a byte order mark, so the selector ignores such a workspace.
  if (text.startsWith("\ufeff")) return false;
  const matches = [...rootTable(text).matchAll(/^name = "([A-Za-z0-9_-]+)"[\t ]*\r?$/gmu)];
  return matches.length === 1 && matches[0]?.[1] === problemId;
}

/** Decode a lean-toolchain file as the selector does, or null when it would refuse it. */
export function decodeToolchainPin(bytes: Uint8Array): string | null {
  if (bytes.byteLength > MAX_TOOLCHAIN_FILE_BYTES || bytes.some((byte) => byte > 0x7f)) return null;
  return pythonAsciiStrip(String.fromCharCode(...bytes));
}

export class UnsupportedToolchainError extends Error {
  constructor(
    readonly requestedToolchain: string,
    readonly toolchainFile: string,
    readonly supportedToolchains: readonly string[],
  ) {
    super("unsupported_toolchain");
    this.name = "UnsupportedToolchainError";
  }
}

export type ToolchainCheck = Readonly<{ status: "checked" } | { status: "skipped"; reason: string }>;
