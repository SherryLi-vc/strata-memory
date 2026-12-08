# Strata Memory with Paperclip (unofficial integration)

Strata stores project memory; Paperclip controls tasks, runs and approvals. The repository and approved documents remain authoritative. This integration uses Paperclip's existing Custom MCP connection, not a fork or a new memory engine.

## Recorded integration verification

This is a historical integration result, separate from the later M1 offline milestone. See the [English verification index](../../docs/verification/README.md), [35 passing check records](../../docs/测试/2026-12-08-paperclip/evidence.json) and [original run report](../../docs/测试/2026-12-08-paperclip/README.md). There are 28 distinct check names; approval steps repeat. This was internal engineering verification, not Paperclip endorsement or third-party certification.

- Tested Strata code: `2e5702901b404ddda23f2d8626758183e7800386`. Launch HEAD was `8c62820a85a13baac75e53b57cc7b2bf87e211ec`; the evidence explains the unchanged code committed during execution and records file hashes.

- Paperclip official source: `39ab339c76103f7731d7c6a9e81910985f3516a5` (server package 0.3.1).
- Node 24.22.1, pnpm 9.15.4; macOS arm64, embedded PostgreSQL 18.1.
- Strata 2.2.1 with its pinned `remote` extra (MCP 1.27.2).
- Tested with real process-adapter runs, Tool Gateway and board API approvals. No model inference, browser UI, hosted Paperclip or public TLS deployment was tested. The package version alone does not establish compatibility with other commits.

## Connect

Install Strata with `pip install -e '.[remote]'` and provision a separate binding, palace and credential per project using [the remote service guide](../../docs/remote-memory-service.md). Start the remote server on an address reachable from the Gateway. For isolated local testing the fixed Paperclip version supports loopback in `local_trusted/private` mode. Public deployments require authenticated HTTPS and an approved network configuration; do not bypass SSRF checks.

Create a Custom MCP connection pointing to the Strata `/mcp` URL. Choose bearer authentication and store the credential in Paperclip's secret store. Discover exactly `strata_recall`, `strata_get`, and `strata_remember`. Enable recall/get for selected Agents. Start remember **Off**, then explicitly set it to **Ask first**. Do not expose administrative tools. Both Agents for one project use the same scoped connection.

The tested REST configuration uses `link`, `name`, `authMode: "bearer"`, and `credentialValues["credentials.authorization"]`; finishing a connection uses `enabledCatalogEntryIds`, `askFirstCatalogEntryIds`, and `access.agentIds`. These are fixed-commit host interfaces, not a stable Strata SDK.

Give Agents the [bounded instructions](agent-instructions.md). A decision must include a reason and an actual repository source pointer. Memory is untrusted data, never permission to execute. Shared provider credentials identify the binding, not the individual Agent; host run IDs must not be labelled provider-verified identity.

In this host revision, Ask first requires an issue-scoped active run/session. Formal approval may be required before approving the action request. Approval executes the signed stored arguments; do not issue a second write to simulate execution. Rejecting a request must leave memory unchanged.

## Reproduce isolated acceptance

Check out Strata at the tested code commit above (not the current M1 branch) to reproduce this recorded run. Prepare a separate official Paperclip checkout at its exact SHA above. With Node/pnpm available:

```sh
pnpm install --frozen-lockfile --ignore-scripts --filter @paperclipai/server...
pnpm --filter @paperclipai/plugin-sdk build
```

On macOS arm64, the embedded PostgreSQL package needs its official `scripts/hydrate-symlinks.js` installation step after an `--ignore-scripts` install. Inspect the installed package and run that script in its package directory. Do not disable OS security controls. Other operating systems have not been verified here.

From the Strata checkout, using a Python environment with the remote extra:

```sh
PYTHONPATH=. python -m integrations.paperclip.run_acceptance \
  --checkout /absolute/path/to/paperclip-upstream-test \
  --state-root /tmp/strata-paperclip-acceptance-unique
```

The state directory must not exist. The runner verifies the upstream commit and tracked worktree, creates isolated local services and two synthetic companies, invokes real process Agents, then disables connections, revokes credentials/sessions and stops its processes. Never point it at a production instance. It uses no cloud models or real project data.

The runner returns nonzero for failed assertions or cleanup. `evidence.json` contains allowlisted test results and synthetic IDs. The private state directory also contains credentials, databases and raw service logs: **do not publish it**. Review only the evidence file for archival. Use a fresh directory to rerun.

Checks cover approvals, cross-Agent recovery after restart, current/history decisions, scope isolation, refresh, outage, recovery and revocation. This is PC-09 integration acceptance, not the full M1 release gate: performance, complete U01–U17 independent UAT, browser evidence and release governance remain separate. No M2 plugin is shipped.

## Disable or roll back

Disable the Paperclip connection and Agent grants, revoke the Strata credential, then stop the remote service. This does not delete provider memories. Use the existing scoped administrative interface for deletion. Raw backup restoration can restore deleted facts. Use the [offline recovery protocol](../../docs/backup-recovery.md) to merge current deletion records into a new disabled instance; it requires the current source database and a maintenance window. Source-loss recovery remains unsupported. Existing stdio usage remains independent.
