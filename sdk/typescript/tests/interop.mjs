// Synthetic integration test driven by tests/interop.py. No tokens in argv or files.
import assert from "node:assert/strict";
import { StrataClient } from "../dist/index.js";
let input = "";
for await (const chunk of process.stdin) input += chunk;
const { url, token, action, otherId, key } = JSON.parse(input);
if (action === "revoked") {
  await assert.rejects(StrataClient.connect(url, token), { code: "TRANSPORT_ERROR" });
  process.stdout.write("{}");
  process.exit(0);
}
const client = await StrataClient.connect(url, token, 5000);
try {
  assert.deepEqual(await client.listTools(), ["strata_get", "strata_recall", "strata_remember"]);
  const request = {
    idempotency_key: "billing-card",
    memory_type: "decision_record",
    fact_claim: "The API gateway uses amber deployment configuration on port 8017.",
    confidence_score: 0.95,
    reason: "Prevent collisions with the original server.",
    source: { kind: "issue_comment", ref: "issue:42" },
    context_tags: ["gateway"],
    source_repo: "https://example.test/repo",
    source_path: "docs/adr.md",
    source_rev: "a".repeat(40),
  };
  const projectKey = Buffer.from(key, "hex");
  if (action === "resume") {
    const preview = await client.reviewTransfer(otherId.packet, projectKey);
    assert.equal(preview.approval.memory_id, otherId.id);
    assert.equal(preview.governance.source_verification, "not_checked");
    const record = await preview.decide("accept");
    assert.equal(record.fact_claim, request.fact_claim);
    assert.equal(record.reason, request.reason);
    await assert.rejects(client.remember(request), { code: "FORBIDDEN" });
    process.stdout.write("{}");
  } else if (action === "transfer-blocked") {
    await assert.rejects(client.reviewTransfer(otherId.packet, projectKey), { code: "TRANSFER_UNAVAILABLE" });
    process.stdout.write("{}");
  } else if (action === "write") {
    await assert.rejects(client.remember({ ...request, tenant_id: "other" }), { code: "INVALID_ARGUMENT" });
    const first = await client.remember(request);
    const again = await client.remember(request);
    assert.equal(first.memory_id, again.memory_id);
    await assert.rejects(client.remember({ ...request, reason: "Changed" }), {
      code: "IDEMPOTENCY_CONFLICT",
    });
    const got = await client.get(first.memory_id);
    assert.equal(got.source_trust, "caller_asserted");
    assert.equal(got.reason, request.reason);
    assert.deepEqual(got.source, request.source);
    assert.equal((await client.recall("amber")).memories[0].memory_id, first.memory_id);
    process.stdout.write(
      JSON.stringify({
        id: first.memory_id,
        packet: await client.prepareTransfer(first.memory_id, projectKey),
      }),
    );
  } else if (action === "cross-language" || action === "referenced") {
    const answer = await client.recall("使用靛蓝色部署配置的网关监听哪个端口？", 2);
    assert.equal(answer.retrieval_mode, "hybrid_local_e5");
    assert.equal(answer.semantic.model, "strata/e5-small-761b726d-v3");
    assert.equal(answer.semantic.state, "used");
    assert.equal(answer.vector_unavailable, false);
    if (action === "cross-language") {
      assert.equal(answer.memories[0].memory_id, otherId);
    }
    // Resolve the writer's receipt, never the highest-ranked alternative.
    const matching = answer.memories.filter(row => row.memory_id === otherId);
    assert.equal(matching.length, 1);
    const current = await client.get(matching[0].memory_id);
    assert.equal(current.fact_claim, "The gateway uses indigo deployment configuration on port 9012.");
    process.stdout.write(JSON.stringify({ rank: answer.memories.indexOf(matching[0]) + 1 }));
  } else if (action === "empty-project") {
    const answer = await client.recall("部署配置");
    assert.equal(answer.retrieval_mode, "lexical_bm25");
    assert.equal(answer.vector_unavailable, true);
    assert.equal(answer.semantic.reason, "NO_CANDIDATES");
    assert.equal(answer.hit_count, 0);
    process.stdout.write("{}");
  } else if (action === "read") {
    const hit = await client.get(otherId);
    assert.equal(hit.fact_claim, "The gateway uses indigo deployment configuration on port 9012.");
    assert.equal((await client.recall("indigo")).memories[0].memory_id, otherId);
    await assert.rejects(client.remember(request), { code: "FORBIDDEN" });
    process.stdout.write("{}");
  } else {
    const removed = action === "deleted" ? otherId.mid : otherId;
    await assert.rejects(client.get(removed), { code: "NOT_FOUND_OR_FORBIDDEN" });
    const answer = await client.recall("amber");
    if (action === "deleted" && answer.retrieval_mode === "hybrid_local_e5") {
      assert.deepEqual(answer.memories.map(row => row.memory_id), [otherId.survivor]);
      assert.doesNotMatch(JSON.stringify(answer), /amber|8017/i);
    } else {
      assert.equal(answer.hit_count, 0);
    }
    if (action === "deleted") await assert.rejects(client.remember(request), { code: "MEMORY_DELETED" });
    process.stdout.write("{}");
  }
} finally {
  await client.close();
  await assert.rejects(client.recall("amber"), { code: "CLOSED" });
}
