import { createHash, createCipheriv, createDecipheriv, randomBytes } from "node:crypto";
// Project memory only. An authenticated host binds a single project per connection.
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";

const tools = ["strata_get", "strata_recall", "strata_remember"] as const;
const kinds = [
  "factual_truth",
  "user_preference",
  "procedure_rule",
  "episodic_event",
  "decision_record",
] as const;
const sources = ["document", "issue_comment", "manual", "conversation", "other"] as const;
const errors = new Set([
  "INVALID_ARGUMENT",
  "QUALITY_REJECTED",
  "SECRET_DETECTED",
  "NOT_FOUND_OR_FORBIDDEN",
  "IDEMPOTENCY_CONFLICT",
  "MEMORY_DELETED",
  "CONFLICT_REQUIRES_REVIEW",
  "FORBIDDEN",
  "UNAUTHENTICATED",
  "UNSUPPORTED_CAPABILITY",
  "PROJECT_BINDING_INVALID",
  "STORE_BUSY",
  "TEMPORARY_UNAVAILABLE",
  "RATE_LIMITED",
]);
export type MemoryType = (typeof kinds)[number];
export type Source = { kind: (typeof sources)[number]; ref: string };
export interface RememberInput {
  idempotency_key: string;
  memory_type: MemoryType;
  fact_claim: string;
  confidence_score: number;
  reason?: string;
  source?: Source;
  context_tags?: string[];
  supersedes_id?: string;
  source_repo?: string;
  source_path?: string;
  source_rev?: string;
  source_anchor?: string;
  source_kind?: string;
  source_logic_key?: string;
}
export class StrataError extends Error {
  readonly code: string;
  constructor(code: string) {
    super(code);
    this.name = "StrataError";
    this.code = code;
  }
}
function requireValid(ok: unknown, code = "INVALID_RESPONSE"): asserts ok {
  if (!ok) throw new StrataError(code);
}
function text(s: unknown, n: number): s is string {
  return typeof s === "string" && s.length <= 2 * n && s.trim().length > 0 && Array.from(s).length <= n;
}
type Dict = Record<string, unknown>;
function object(value: unknown): value is Dict {
  return !!value && typeof value === "object" && Object.getPrototypeOf(value) === Object.prototype;
}
function shape(value: unknown, keys: string[]): value is Dict {
  return (
    object(value) &&
    Reflect.ownKeys(value).every(
      (k) =>
        typeof k === "string" &&
        keys.includes(k) &&
        Object.getOwnPropertyDescriptor(value, k)?.enumerable &&
        Object.getOwnPropertyDescriptor(value, k)?.get === undefined,
    )
  );
}
function tags(value: unknown): value is string[] {
  return Array.isArray(value) && value.length <= 10 && Array.from(value).every((t) => text(t, 64));
}
function source(value: unknown): value is Source {
  return shape(value, ["kind", "ref"]) && sources.some((k) => k === value.kind) && text(value.ref, 512);
}
function memory(value: unknown): value is MemoryType {
  return kinds.some((k) => k === value);
}
function validate(input: RememberInput): Dict {
  const limits: Record<string, number> = {
    idempotency_key: 128,
    fact_claim: 4000,
    reason: 4000,
    supersedes_id: 128,
    source_rev: 128,
    source_repo: 512,
    source_path: 512,
    source_anchor: 512,
    source_kind: 512,
    source_logic_key: 512,
  };
  const code = "INVALID_ARGUMENT";
  requireValid(
    shape(input, [...Object.keys(limits), "confidence_score", "memory_type", "source", "context_tags"]),
    code,
  );
  requireValid(
    text(input.idempotency_key, 128) &&
      text(input.fact_claim, 4000) &&
      memory(input.memory_type) &&
      Number.isFinite(input.confidence_score) &&
      input.confidence_score >= 0 &&
      input.confidence_score <= 1,
    code,
  );
  for (const [key, n] of Object.entries(limits))
    if (Object.hasOwn(input, key)) requireValid(text(input[key], n), code);
  if (input.memory_type === "decision_record") requireValid(text(input.reason, 4000), code);
  const copy: Dict = { ...input };
  if (Object.hasOwn(input, "source")) {
    requireValid(source(input.source), code);
    copy.source = { kind: input.source.kind, ref: input.source.ref };
  }
  if (Object.hasOwn(input, "context_tags")) {
    requireValid(tags(input.context_tags), code);
    copy.context_tags = Array.from(input.context_tags);
  }
  return copy;
}
function trust(value: unknown): "unknown" | "caller_asserted" {
  requireValid(value === "unknown" || value === "caller_asserted");
  return value;
}
// Validate the reported retrieval path, not the truth of the server's claim.
function retrieval(d: Dict) {
  const lexical = { retrieval_mode: "lexical_bm25", vector_unavailable: true } as const;
  const legacy = d.retrieval_mode === lexical.retrieval_mode && d.vector_unavailable === true;
  if (!Object.hasOwn(d, "semantic")) {
    requireValid(legacy);
    return lexical;
  }
  const info = d.semantic;
  const keys = ["provider", "model", "dimension", "sent_requests", "state", "reason"];
  requireValid(shape(info, keys) && keys.every(k => Object.hasOwn(info, k)));
  requireValid(
    info.provider === "local_onnx" && info.dimension === 384 && info.sent_requests === 0 &&
    (info.model === "multilingual-e5-small@761b726d" || info.model === "strata/e5-small-761b726d-v3"),
  );
  const profile = {
    provider: info.provider, dimension: info.dimension, model: info.model, sent_requests: info.sent_requests,
  } as const;
  if (info.state === "used") {
    requireValid(info.reason === null && d.retrieval_mode === "hybrid_local_e5" && d.vector_unavailable === false);
    return {
      retrieval_mode: "hybrid_local_e5",
      vector_unavailable: false,
      semantic: { ...profile, state: "used", reason: null },
    } as const;
  }
  const reason = info.reason;
  requireValid(
    legacy && info.state === "fallback" &&
    (reason === "NO_CANDIDATES" || reason === "LOCAL_BUSY" ||
      reason === "SNAPSHOT_CHANGED" || reason === "LOCAL_UNAVAILABLE"),
  );
  return { ...lexical, semantic: { ...profile, state: "fallback", reason } } as const;
}
function card(row: unknown) {
  requireValid(
    object(row) &&
      text(row.memory_id, 128) &&
      memory(row.memory_type) &&
      text(row.summary, 4000) &&
      row.validity === "current" &&
      typeof row.score === "number" &&
      Number.isFinite(row.score) &&
      object(row.score_breakdown) &&
      row.score_breakdown.ranking_policy === "relevance_first_v1" &&
      typeof row.score_breakdown.secondary_score === "number" &&
      Number.isFinite(row.score_breakdown.secondary_score),
  );
  return {
    memory_id: row.memory_id,
    memory_type: row.memory_type,
    summary: row.summary,
    score: row.score,
    score_breakdown: {
      ranking_policy: "relevance_first_v1" as const,
      secondary_score: row.score_breakdown.secondary_score,
    },
    validity: "current" as const,
    source_trust: trust(row.source_trust),
  };
}
function endpoint(address: string): URL {
  try {
    const url = new URL(address);
    if (
      typeof address === "string" &&
      /^https?:\/\/[^@?#\s\\/]+\/mcp$/.test(address) &&
      (url.protocol === "https:" || ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname)) &&
      !url.username &&
      !url.password &&
      url.pathname === "/mcp"
    )
      return url;
  } catch {
    /* Never echo URL input. */
  }
  throw new StrataError("INVALID_ARGUMENT");
}

async function bounded(response: Response): Promise<Response> {
  if (response.status === 202 && !response.headers.has("mcp-session-id")) {
    await response.body?.cancel();
    return new Response(null, { status: 202 });
  }
  if (
    response.status !== 200 ||
    response.headers.has("mcp-session-id") ||
    response.headers.get("content-type")?.split(";")[0].trim().toLowerCase() !== "application/json" ||
    !response.body
  ) {
    await response.body?.cancel();
    throw new StrataError("TRANSPORT_ERROR");
  }
  const reader = response.body.getReader();
  const bytes = new Uint8Array(262144);
  let length = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      requireValid(value.byteLength <= bytes.length - length);
      bytes.set(value, length);
      length += value.byteLength;
    }
  } finally {
    await reader.cancel();
  }
  return new Response(bytes.subarray(0, length), { headers: { "content-type": "application/json" } });
}

export class StrataClient {
  #client = new Client({ name: "strata-project-client", version: "0.1.0" });
  #stop = new AbortController();
  #inflight = 0;
  #token: string;
  #timeout: number;
  readonly #address: string;
  private constructor(token: string, timeout: number, address: string) {
    this.#address = address;
    this.#token = token;
    this.#timeout = timeout;
  }

  static async connect(address: string, token: string, timeoutMs = 30000): Promise<StrataClient> {
    const url = endpoint(address);
    requireValid(
      typeof token === "string" &&
        /^[!-~]{1,256}$/.test(token) &&
        Number.isInteger(timeoutMs) &&
        timeoutMs >= 1 &&
        timeoutMs <= 120000,
      "INVALID_ARGUMENT",
    );
    const self = new StrataClient(token, timeoutMs, url.href);
    const transport = new StreamableHTTPClientTransport(url, {
      fetch: async (input, init) => {
        requireValid(!self.#stop.signal.aborted && String(input) === url.href, "TRANSPORT_ERROR");
        // The Python gateway has no SSE listener or mutable MCP session.
        if (init?.method === "GET") return new Response(null, { status: 405 });
        requireValid(
          init?.method === "POST" && typeof init.body === "string" && Buffer.byteLength(init.body) <= 65536,
          "TRANSPORT_ERROR",
        );
        const headers = new Headers(init.headers);
        headers.set("Authorization", "Bearer " + self.#token);
        const signals = [self.#stop.signal, AbortSignal.timeout(timeoutMs)];
        if (init.signal) signals.push(init.signal);
        return bounded(
          await fetch(url, {
            method: "POST",
            body: init.body,
            headers,
            credentials: "omit",
            signal: AbortSignal.any(signals),
            redirect: "error",
          }),
        );
      },
    });
    try {
      await self.#client.connect(transport, { timeout: timeoutMs });
      requireValid(transport.protocolVersion === "2025-11-25");
      await self.listTools();
      return self;
    } catch {
      await self.close();
      throw new StrataError("TRANSPORT_ERROR");
    }
  }
  async close() {
    if (!this.#stop.signal.aborted) {
      this.#token = "";
      this.#stop.abort();
      await this.#client.close().catch(() => undefined);
    }
  }
  async #request<T>(fn: () => Promise<T>): Promise<T> {
    requireValid(!this.#stop.signal.aborted, "CLOSED");
    requireValid(this.#inflight < 8, "CLIENT_BUSY");
    this.#inflight++;
    try {
      const result = await fn();
      if (!this.#stop.signal.aborted) return result;
    } catch {
      /* No token, model output, server text or underlying exception escapes. */
    } finally {
      this.#inflight--;
    }
    throw new StrataError("TRANSPORT_ERROR");
  }
  async listTools() {
    const result = await this.#request(() => this.#client.listTools(undefined, { timeout: this.#timeout }));
    requireValid(
      result.nextCursor === undefined &&
        result.tools.length === tools.length &&
        result.tools
          .map((t) => t.name)
          .sort()
          .every((name, i) => name === tools[i]),
    );
    return [...tools];
  }
  async #call(name: (typeof tools)[number], args: Dict) {
    const result = await this.#request(() =>
      this.#client.callTool({ name, arguments: args }, undefined, { timeout: this.#timeout }),
    );
    const data = result.structuredContent;
    requireValid(object(data) && data.schema_version === "1.0" && text(data.request_id, 128));
    if (result.isError === true) {
      requireValid(
        data.status === "error" &&
          object(data.error) &&
          typeof data.error.code === "string" &&
          errors.has(data.error.code),
      );
      throw new StrataError(data.error.code);
    }
    requireValid(!result.isError && !Object.hasOwn(data, "error"));
    return { data, base: { schema_version: "1.0" as const, request_id: data.request_id } };
  }
  async remember(input: RememberInput) {
    const args = validate(input);
    const { data: d, base } = await this.#call("strata_remember", args);
    requireValid(
      d.status === "ok" &&
        text(d.memory_id, 128) &&
        memory(d.memory_type) &&
        d.memory_type === args.memory_type &&
        typeof d.deduplicated === "boolean" &&
        typeof d.superseded === "boolean" &&
        d.indexed === false &&
        text(d.layer, 64),
    );
    return {
      ...base,
      status: "ok" as const,
      memory_id: d.memory_id,
      memory_type: d.memory_type,
      layer: d.layer,
      deduplicated: d.deduplicated,
      superseded: d.superseded,
      indexed: false,
    };
  }
  async get(memory_id: string) {
    requireValid(text(memory_id, 128), "INVALID_ARGUMENT");
    const { data: d, base } = await this.#call("strata_get", { memory_id });
    requireValid(
      d.memory_id === memory_id &&
        memory(d.memory_type) &&
        text(d.fact_claim, 4000) &&
        (d.status === "active" || d.status === "archived") &&
        d.source_verification === "not_checked" &&
        (d.reason === null || text(d.reason, 4000)) &&
        tags(d.context_tags) &&
        (d.source === null || source(d.source)) &&
        typeof d.truncated === "boolean",
    );
    requireValid(
      text(d.created_at, 128) &&
        text(d.updated_at, 128) &&
        (d.supersedes_id === null || text(d.supersedes_id, 128)) &&
        (d.superseded_by === null || text(d.superseded_by, 128)),
    );
    return {
      ...base,
      memory_id,
      memory_type: d.memory_type,
      created_at: d.created_at,
      updated_at: d.updated_at,
      supersedes_id: d.supersedes_id,
      superseded_by: d.superseded_by,
      status: d.status as "active" | "archived",
      fact_claim: d.fact_claim,
      source_trust: trust(d.source_trust),
      source_verification: "not_checked" as const,
      truncated: d.truncated,
      reason: d.reason,
      source: d.source,
      context_tags: d.context_tags,
    };
  }

  // Private per-project key, independent of both clients' service credentials.
  #binding() {
    return Buffer.from("strata/reference/1:" + this.#address);
  }
  async #current(id: string) {
    const { request_id: _, ...row } = await this.get(id);
    requireValid(!row.truncated && row.status === "active" && row.superseded_by === null);
    return { row, digest: createHash("sha256").update(JSON.stringify(row)).digest("hex") };
  }
  async prepareTransfer(id: string, projectKey: Uint8Array) {
    try {
      requireValid(projectKey instanceof Uint8Array && projectKey.byteLength === 32);
      const nonce = randomBytes(12);
      const cipher = createCipheriv("aes-256-gcm", projectKey, nonce);
      cipher.setAAD(this.#binding());
      const issued = Date.now();
      const { digest } = await this.#current(id);
      const sealed = cipher.update(JSON.stringify([id, digest, issued]), "utf8");
      return Buffer.concat([nonce, sealed, cipher.final(), cipher.getAuthTag()]).toString("base64url");
    } catch {
      throw new StrataError("TRANSFER_UNAVAILABLE");
    }
  }
  async reviewTransfer(packet: string, projectKey: Uint8Array) {
    try {
      requireValid(
        projectKey instanceof Uint8Array &&
          projectKey.byteLength === 32 &&
          typeof packet === "string" &&
          packet.length <= 2048,
      );
      const raw = Buffer.from(packet, "base64url");
      requireValid(raw.length > 28 && raw.toString("base64url") === packet);
      const open = createDecipheriv("aes-256-gcm", projectKey, raw.subarray(0, 12));
      open.setAAD(this.#binding());
      open.setAuthTag(raw.subarray(-16));
      const decoded: unknown = JSON.parse(
        Buffer.concat([open.update(raw.subarray(12, -16)), open.final()]).toString("utf8"),
      );
      requireValid(Array.isArray(decoded) && decoded.length === 3);
      const [id, expected, issued] = decoded;
      requireValid(
        text(id, 128) &&
          typeof expected === "string" &&
          typeof issued === "number" &&
          Number.isSafeInteger(issued),
      );
      const expires_at = issued + 300000;
      const fresh = () => {
        const now = Date.now();
        requireValid(now >= issued && now < expires_at);
      };
      const read = async () => {
        fresh();
        const { row, digest } = await this.#current(id);
        fresh();
        requireValid(expected === digest);
        return row;
      };
      const approval = Object.freeze(await read());
      Object.freeze(approval.context_tags);
      if (approval.source) Object.freeze(approval.source);
      const { memory_type, source_trust, source_verification } = approval;
      let used = false;
      // No reusable permission: consume before awaiting I/O, even on denial or timeout.
      const decide = async (choice: "accept" | "reject") => {
        try {
          requireValid(!used);
          used = true;
          if (choice === "reject") return null;
          requireValid(choice === "accept");
          return await read();
        } catch {
          throw new StrataError("TRANSFER_UNAVAILABLE");
        }
      };
      return Object.freeze({
        approval,
        governance: Object.freeze({ memory_type, source_trust, source_verification, expires_at }),
        decide,
      });
    } catch {
      throw new StrataError("TRANSFER_UNAVAILABLE");
    }
  }
  async recall(query: string, limit = 5) {
    requireValid(
      text(query, 2000) && Number.isInteger(limit) && limit >= 1 && limit <= 20,
      "INVALID_ARGUMENT",
    );
    const { data: d, base } = await this.#call("strata_recall", { query, limit, include_history: false });
    requireValid(
      d.status === "ok" &&
        d.source_verification === "not_checked" &&
        d.indexed === false &&
        typeof d.truncated === "boolean" &&
        Array.isArray(d.memories) &&
        d.memories.length <= limit &&
        d.memories.length === d.hit_count,
    );
    const memories = d.memories.map(card);
    requireValid(new Set(memories.map((m) => m.memory_id)).size === memories.length);
    return {
      ...base,
      status: "ok" as const,
      memories,
      hit_count: memories.length,
      truncated: d.truncated,
      ...retrieval(d),
      source_verification: "not_checked" as const,
      indexed: false as const,
    };
  }
}
