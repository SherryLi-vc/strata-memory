import test from "node:test";
import assert from "node:assert/strict";
import { StrataClient, StrataError } from "../dist/index.js";

test("reject unsafe settings before any request", async () => {
  for (const address of [
    "http://example.org/mcp",
    "https://a:b@example.org/mcp",
    "https://example.org/mcp?token=x",
    "https://example.org/mcp#x",
    "https://example.org/other",
    "http://127.0.0.1:80/mcp?",
    "http://127.0.0.1/mcp#",
  ]) {
    await assert.rejects(StrataClient.connect(address, "opaque-test-credential"), {
      code: "INVALID_ARGUMENT",
    });
  }
  await assert.rejects(StrataClient.connect("https://example.org/mcp", "a b"), { code: "INVALID_ARGUMENT" });
});

test("transport failures never disclose the token or original response", async () => {
  const old = globalThis.fetch;
  let calls = 0;
  try {
    globalThis.fetch = async (_, opts) => {
      ++calls;
      assert.equal(opts.redirect, "error");
      throw new Error("opaque-test-credential");
    };
    await assert.rejects(
      StrataClient.connect("https://example.org/mcp", "opaque-test-credential"),
      (e) =>
        e instanceof StrataError &&
        e.code === "TRANSPORT_ERROR" &&
        !String(e.stack).includes("opaque-test-credential"),
    );
    assert.equal(calls, 1);
  } finally {
    globalThis.fetch = old;
  }
});

test("untrusted replies never promote authority, return another id or supply custom error text", async () => {
  const old = globalThis.fetch;
  let data = {},
    calls = 0;
  const setup = {
    protocolVersion: "2025-11-25",
    capabilities: { tools: {} },
    serverInfo: { name: "test", version: "1" },
  };
  const catalog = {
    tools: ["get", "remember", "recall"].map((k) => ({
      name: "strata_" + k,
      inputSchema: { type: "object" },
    })),
  };
  globalThis.fetch = async (url, opts) => {
    assert.equal(String(url), "https://example.org/mcp");
    assert.equal(opts.redirect, "error");
    const { method, id } = JSON.parse(opts.body);
    if (method === "notifications/initialized") return new Response(null, { status: 202 });
    if (method === "tools/call") calls++;
    const result =
      method === "initialize"
        ? setup
        : method === "tools/list"
          ? catalog
          : {
              isError: !!data.error,
              content: [],
              structuredContent: { schema_version: "1.0", request_id: "r", ...data },
            };
    return Response.json({ jsonrpc: "2.0", id, result });
  };
  let c;
  try {
    c = await StrataClient.connect("https://example.org/mcp", "sentinel-key");
    const detail = {
      memory_id: "card",
      memory_type: "decision_record",
      fact_claim: "fact",
      status: "active",
      source_verification: "not_checked",
      source_trust: "caller_asserted",
      reason: "why",
      context_tags: [],
      source: null,
      truncated: false,
      created_at: "2026-12-14T10:00:00Z",
      updated_at: "2026-12-14T10:00:00Z",
      supersedes_id: null,
      superseded_by: null,
    };
    for (const patch of [
      { memory_id: "other" },
      { source_verification: "verified" },
      { source_trust: "approved" },
    ]) {
      data = { ...detail, ...patch };
      await assert.rejects(c.get("card"), { code: "INVALID_RESPONSE" });
    }
    data = { status: "error", error: { code: "EVIL", message: "private-marker" } };
    await assert.rejects(c.get("card"), { code: "INVALID_RESPONSE" });
    data = { status: "error", error: { code: "RATE_LIMITED", message: "private-marker" } };
    await assert.rejects(
      c.get("card"),
      (e) => e.code === "RATE_LIMITED" && !String(e).includes("private-marker"),
    );
    assert.equal(calls, 5);
    data = { ...detail, privateField: "private-marker" };
    const answer = await c.get("card");
    assert.equal(answer.source_trust, "caller_asserted");
    assert.equal(answer.privateField, undefined);
    await assert.rejects(c.recall("query", 21), { code: "INVALID_ARGUMENT" });
    assert.equal(calls, 6);
    const lexical = {
      status: "ok", retrieval_mode: "lexical_bm25", source_verification: "not_checked",
      indexed: false, vector_unavailable: true, truncated: false, memories: [], hit_count: 0,
    };
    data = lexical;
    assert.equal(Object.hasOwn(await c.recall("query"), "semantic"), false);
    const info = {
      state: "used", reason: null, provider: "local_onnx", sent_requests: 0,
      model: "strata/e5-small-761b726d-v3", dimension: 384,
    };
    const hybrid = { ...lexical, retrieval_mode: "hybrid_local_e5", vector_unavailable: false, semantic: info };
    data = hybrid;
    assert.deepEqual((await c.recall("query")).semantic, info);
    for (const reason of ["LOCAL_BUSY", "LOCAL_UNAVAILABLE", "SNAPSHOT_CHANGED", "NO_CANDIDATES"]) {
      data = { ...lexical, semantic: { ...info, state: "fallback", reason } };
      assert.equal((await c.recall("query")).semantic.reason, reason);
    }
    for (const bad of [
      { ...lexical, semantic: info }, { ...lexical, semantic: null },
      { ...hybrid, vector_unavailable: true }, { ...hybrid, semantic: undefined },
      { ...hybrid, indexed: true }, { ...hybrid, retrieval_mode: "other" },
      ...[{ state: "fallback" }, { reason: "LOCAL_BUSY" }, { model: "other" },
        { provider: "remote" }, { dimension: 768 }, { sent_requests: 1 },
        { extra: "private-marker" }].map(p => ({ ...hybrid, semantic: { ...info, ...p } })),
      { ...lexical, semantic: { ...info, state: "fallback", reason: "private-marker" } },
    ]) {
      data = bad;
      await assert.rejects(c.recall("query"), e => e.code === "INVALID_RESPONSE" && !String(e).includes("private-marker"));
    }
  } finally {
    await c?.close();
    globalThis.fetch = old;
  }
});

test("handoff is scoped, expiring, non-authorizing and revalidated at decision", async () => {
  const old = globalThis.fetch;
  let data = {},
    calls = 0;
  const setup = {
    protocolVersion: "2025-11-25",
    capabilities: { tools: {} },
    serverInfo: { name: "test", version: "1" },
  };
  const catalog = {
    tools: ["get", "remember", "recall"].map((k) => ({
      name: "strata_" + k,
      inputSchema: { type: "object" },
    })),
  };
  globalThis.fetch = async (url, opts) => {
    assert.equal(opts.redirect, "error");
    const { method, id } = JSON.parse(opts.body);
    if (method === "notifications/initialized") return new Response(null, { status: 202 });
    if (method === "tools/call") calls++;
    const result =
      method === "initialize"
        ? setup
        : method === "tools/list"
          ? catalog
          : {
              isError: !!data.error,
              content: [],
              structuredContent: { schema_version: "1.0", request_id: "r", ...data },
            };
    return Response.json({ jsonrpc: "2.0", id, result });
  };
  let c;
  try {
    c = await StrataClient.connect("https://example.org/mcp", "sentinel-key");
    const detail = {
      memory_id: "card",
      memory_type: "decision_record",
      fact_claim: "fact",
      status: "active",
      source_verification: "not_checked",
      source_trust: "caller_asserted",
      reason: "why",
      context_tags: [],
      source: null,
      truncated: false,
      created_at: "2026-12-14T10:00:00Z",
      updated_at: "2026-12-14T10:00:00Z",
      supersedes_id: null,
      superseded_by: null,
    };

    data = detail;
    const key = Buffer.alloc(32, 1),
      error = { code: "TRANSFER_UNAVAILABLE" };
    const packet = await c.prepareTransfer("card", key);
    const other = await StrataClient.connect("https://other.org/mcp", "sentinel");
    try {
      const before = calls;
      await assert.rejects(other.reviewTransfer(packet, key), error);
      await assert.rejects(c.reviewTransfer(packet, Buffer.alloc(32, 2)), error);
      for (const bad of [packet + "=", packet.slice(1), "a".repeat(3000), null])
        await assert.rejects(c.reviewTransfer(bad, key), error);
      assert.equal(calls, before);
    } finally {
      await other.close();
    }
    const refused = await c.reviewTransfer(packet, key);
    assert.deepEqual(Object.keys(refused.governance).sort(), [
      "expires_at",
      "memory_type",
      "source_trust",
      "source_verification",
    ]);
    const count = calls;
    assert.equal(await refused.decide("reject"), null);
    await assert.rejects(refused.decide("accept"), error);
    assert.equal(calls, count);
    const permit = await c.reviewTransfer(packet, key);
    const first = permit.decide("accept");
    await assert.rejects(permit.decide("accept"), error);
    assert.equal((await first).fact_claim, "fact");
    for (const patch of [
      { truncated: true },
      { status: "archived" },
      { superseded_by: "next" },
      { reason: "updated" },
      { source_trust: "unknown" },
      { context_tags: ["changed"] },
      { status: "error", error: { code: "MEMORY_DELETED" } },
    ]) {
      data = detail;
      const draft = await c.reviewTransfer(packet, key);
      data = { ...detail, ...patch };
      await assert.rejects(draft.decide("accept"), error);
      await assert.rejects(c.reviewTransfer(packet, key), error);
    }
    data = detail;
    const expired = await c.reviewTransfer(packet, key);
    const now = Date.now;
    try {
      Date.now = () => expired.governance.expires_at;
      await assert.rejects(expired.decide("accept"), error);
      await assert.rejects(c.reviewTransfer(packet, key), error);
    } finally {
      Date.now = now;
    }
  } finally {
    globalThis.fetch = old;
    await c?.close();
  }
});
