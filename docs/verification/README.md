# Engineering verification index

This index separates two historical verification tracks. Neither is a production certification, an external audit, or an endorsement by Paperclip maintainers. “Independent” in archived reports means a separate internal reviewer or validation agent, not an independent organization.

## Paperclip integration: 35 recorded checks

- Tested Strata code: `2e5702901b404ddda23f2d8626758183e7800386` (package 2.2.1).
- Launch HEAD: `8c62820a85a13baac75e53b57cc7b2bf87e211ec`. The code was committed unchanged during execution; the archived evidence records four file hashes. Do not substitute launch HEAD for tested code.
- Paperclip: `39ab339c76103f7731d7c6a9e81910985f3516a5`, server 0.3.1; Node 24.22.1, pnpm 9.15.4, Python 3.12.8, MCP 1.27.2; macOS arm64, embedded PostgreSQL 18.1.
- Result: **35 passing check records (28 distinct check names), cleanup passed**. Repeated approval steps are separate records, not 35 distinct capabilities.
- Scope: real process-adapter runs, Tool Gateway, board API approvals, synthetic companies and memory; discovery/grants, approval denial and execution, replay, restart, decision history, isolation, outage/recovery and credential revocation.
- Excluded: model inference, browser UI approval, hosted Paperclip, public TLS, capacity and full user acceptance. This historical integration run does **not** establish that the later M1 product passed the same checks.

[English integration and reproduction guide](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/integrations/paperclip/README.md) · [35-check machine-readable evidence](https://github.com/SherryLi-vc/strata-memory/blob/e5b0b31d2205c3042f0ab76148f09bda11974b9b/docs/测试/2026-12-08-paperclip/evidence.json) · [Original run report (Chinese)](https://github.com/SherryLi-vc/strata-memory/blob/e5b0b31d2205c3042f0ab76148f09bda11974b9b/docs/测试/2026-12-08-paperclip/README.md) · [Original checksums](https://github.com/SherryLi-vc/strata-memory/blob/e5b0b31d2205c3042f0ab76148f09bda11974b9b/docs/测试/2026-12-08-paperclip/SHA256SUMS)

## M1 offline product verification

- Tested product: `4dd6cc29d5681e7aa8273051f7d4bc9b149981d7`; delivery branch: `milestone/m1-offline-integration`. The implementation is not merged into `main` and is not a published release.
- Wheel SHA-256: `4b16e1591dd5716f5231f7b0beda73d103fb8d1968e51404c559b4b627643c87`.
- Recorded result: 210 affected source checks, 17 author installed smoke checks and five final checks by a separate internal validation agent passed. These are distinct scopes, not a new combined test count.
- The first installed-smoke attempt failed before test execution because of a harness syntax error. The corrected harness passed against the same wheel; both records remain available.
- Included: project memory and decision/budget representations, recall ranking, control preparation/abort and experimental controller slices using synthetic inputs and mocked transport. No business-data apply operation or live model validation was accepted in this milestone.
- Excluded: production trust activation, capacity claims, quality-benchmark approval, full release acceptance and production readiness.

[Build and author checks](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/docs/测试/E00/M1/handoff.md) · [Separate internal installation checks](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/docs/测试/E03/20261208-m1-install/handoff.md) · [Internal scoped review](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/docs/审查/E11/20261208-81-M1-final/handoff.md)

Reproduce against the fixed product commit using the commands and harnesses in those reports, in a fresh environment. Local home paths in historical logs identify the original machine, not required locations. Dependency installation may need network access; use the explicit local hash embedding backend for offline checks. This documentation update did not rerun either historical acceptance track.

Internal reviewer commit IDs (including `c7d6656`, `ea56ccb`, `1263a3d` and `4406a8e`) are provenance labels from separate working repositories; they are not guaranteed public checkout targets. Use the public report-file links above instead.

## Publication and redaction

[Public-material handling and redaction manifest](publication.md) explains which current files were sanitized and why historical checksum lists must not be used to verify transformed copies. Original conclusions and failures are retained. This is not a full Git-history secret audit.

## Internal evidence terminology

The [bilingual milestone detail appendix](milestone-details.md) retains the earlier detailed summary, internal work-slice labels, baseline hashes and report pointers. These labels are not prerequisites for using Strata.
