# V1.2 R1 development checks

The product revision is `e42314fb5330de556b99bc2f4b328098751aeac5` on
`development/v1.2-r1`. The package still reports 2.2.1. Identify a local build
by its Git revision and archive digest. Keep it separate from earlier builds.

## Exact scope update

Deletion and export now preserve the stored user and session identifiers,
including spaces. The default empty session still means no session filter.
An all-whitespace user ID remains invalid. A vector filter combines every
sibling predicate with its nested `$and` clauses. An empty filter cannot
delete vectors. Explicit index resets are unchanged.

To check these changes with the development dependencies, run
`uv run --no-sync python -m pytest -q tests/test_forget_scope.py tests/test_export_scope.py tests/test_vector_scope.py`.
The local integration candidate passed 99 affected tests and 21 subtests.
These are development regressions with disposable data.

## Earlier checks at `3fe83597e68b9006c7fe19adf42274f3a1152e68`

| Local development scope | Evidence |
| --- | --- |
| Personal memory across processes | The local hash profile accepts JSON configuration for Claude Code and TOML for Codex. A synthetic MCP client launched separate stdio servers, wrote a preference, recalled it with the same identity, checked isolation, expanded it and forgot it. A fresh process could no longer recall it. |
| Engineering recovery | Checkpoint and recovery fixtures passed on Python 3.11 and 3.12. [Try a disposable Git checkout](../development-checkpoint.md). |
| Managed Markdown | The doctor compares managed projections to current records, including stale and deleted entries. It does not treat arbitrary notes as authoritative. |
| Index publication | Concurrent deletion during commit or rebuild left no stale vector for the deleted record in the local two-connection reproduction. The affected suites passed 278 tests and 47 subtests per Python version. |
| Request boundaries | Conflicting deletion selectors fail before mutation. The Python local REST client rejects JSON over 1 MiB in encoded form or deeper than 128 containers including the root. Invalid requests fail before opening the transport. |

The checks were incremental. The earlier affected set below passed 556 tests on
each of Python 3.11 and 3.12. Counts overlap earlier checks and must not be
added together. Earlier development runs exposed a missing fixture import and
version-dependent handling of deeply nested input. Both were corrected and the
affected checks rerun. This is not a full-suite result on the final commit.

## Reproduce the earlier selection from the repository root

Use a disposable environment, temporary memory stores and the locked development
dependencies. No product model account is needed for this selection.

```sh
uv sync --locked --extra dev
uv run --no-sync python -m pytest -q \
  tests/test_forget_export.py tests/test_forget_selectors.py \
  tests/test_rest_depth.py tests/test_remote_facade.py \
  tests/test_tenant_privacy.py tests/test_projection_cleanup.py \
  tests/test_index_commit.py tests/test_index_rebuild.py \
  tests/test_remote_client.py tests/test_remote_source_presence.py
```

To discard a trial, stop its local processes and return to your previous
environment and configuration. Keep earlier data stores separate. Do not
downgrade a shared store in place.

## Limits

The stdio check exercises generated configurations and real server processes
with synthetic data. It does not demonstrate live editor behavior, end-user
acceptance, production authority, service capacity, hosted model quality or a
release. Historical evidence in this directory applies to its original revisions.
