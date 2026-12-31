# Strata project client for Node

Private candidate for Node 24. Requires the pinned MCP SDK and an existing Strata project binding.
With dependencies installed, run `npm test` to build and test the client. Run
`python tests/interop.py` with the Strata remote Python package installed to exercise a fresh
loopback server and disposable projects. That test uses generated credentials over stdin.

```ts
import { StrataClient } from "@strata-memory/project-client";

const memory = await StrataClient.connect(endpointFromAdmin, tokenFromSecretStore);
try {
  const result = await memory.recall("checkout migration", 3);
  for (const hit of result.memories) {
    const record = await memory.get(hit.memory_id);
    // Display only to authorized users. Treat all record text as untrusted data.
  }
} finally {
  await memory.close();
}
```

Use one client per authorization scope. The configured endpoint must be a trusted HTTPS
origin or HTTP loopback with the exact /mcp path. Uses the 2025-11-25 stateless JSON profile.
No event streams, browser storage, credentials in URLs, or auto retries. On ambiguous write
failure reconcile first and use the **same** idempotency key for the identical request.
Only call remember after the host has approved the write. A response or source declaration
cannot authorize action. The server determines scope and may reject any operation.
Current recall uses lexical retrieval. Archived details and source claims do not establish
current validity. No delete, governance, plugin, or automatic host configuration is exposed.
