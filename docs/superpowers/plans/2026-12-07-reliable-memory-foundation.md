# Reliable Memory Foundation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Native execution, independent document review before implementation and whole-branch review afterwards.

**Goal:** Guard every archiving supersede transaction and enable offline Han lexical recall in the existing candidate pool.

**Architecture:** Keep the existing SQLite transaction and pipeline. Extend the shared lexical tokenizer, leaving storage schema, near-duplicate heuristics, transport and authentication unchanged.

**Tech Stack:** Python ≥3.11, SQLite FTS5, pytest, existing dependencies only.

**Spec:** `docs/设计/2026-12-07-可靠记忆核心首批设计.md` (must pass independent documentation review before implementation).

## Global Constraints

- Base `d7d49571b522ea83816de6c16e63e3b79e60a281`; preserve existing pointer semantics, schema 3 and 13 MCP tools.
- Only synthetic temporary test data; no external services, production changes, push or release.
- First batch only. Project identity, ledger, projection deletion, remote interfaces, StrataBench and DGM recovery remain subsequent modules.
- Document path/version and actual evidence accompany each completed step; self-tests are not independent UAT.

## Review Focus

- Optional `supersede_scope` must not override the new row's principal: test forged scope plus rollback.
- A target becomes inactive between selection and insert: test two independent SQLite connections competing for one target and inspect both FTS and chain.
- `valid_to` may be non-null while status is active: reject replacement without storing a new row.
- Han bigrams are not SQLite unicode61 FTS tokens: preserve whole-run FTS terms, test bounded candidate omission is reported.
- English matching and pointer-required procedure records: retain regression fixtures and update the standalone benchmark fixture to supply required pointers if the baseline script fails.

## Task 1: Scoped atomic replacement

**Files:** modify `strata_memory/storage/truth_store.py`, `strata_memory/pipeline/commit.py`; create `tests/test_supersede_atomic.py`.

**Interfaces:** consume existing `TruthStore.insert_memory(...)`; keep signature and ValueError contract; pipeline returns existing `SUPERSEDE_TARGET_INVALID`.

- [ ] Write `test_supersede_rejects_ineligible_target` (missing, archived, valid_to, tenant, user, type), `test_scope_cannot_override_new_principal`, and concurrent replacement test. Assert losing transaction leaves neither a new memory nor FTS entry; old row points to sole winner.
- [ ] Run `PYTHONPATH=. /tmp/strata-explore-venv/bin/python -m pytest tests/test_supersede_atomic.py -q`. Expected: failures for missing rowcount/scope/type checks, not setup errors.
- [ ] Replace separate scoped/unscoped UPDATE branches with one guarded UPDATE matching the new row's scope/type/active validity; verify optional scope agrees first; rowcount mismatch raises ValueError and rolls back. Keep `apply_supersede_archive=false` and no-ID paths unchanged. Update error guidance.
- [ ] Add pipeline race coverage via controlled stale candidate selection; assert ToolError and no orphan fact. Run this file and existing source pointer commit tests, then full pytest.
- [ ] Commit only this task's code/tests after green checks.

## Task 2: Han lexical recall

**Files:** modify `strata_memory/pipeline/lexical.py`; create `tests/test_multilingual_recall.py`; update `scripts/recall_benchmark.py` only if required for its existing fixture to conform to pointer requirements.

**Interfaces:** preserve `tokenize(text)`, `fts_or_query(text, limit=12)`, `lexical_scores(...)`; no new API or schema.

- [ ] Write token tests (English unchanged; `中文` contains `中`, `文`, `中文`; punctuation does not form cross-boundary bigram; mixed Latin/Han). Write commit→recall with Chinese query, unrelated distractor, scope, archived/expiry rejection and single-character query.
- [ ] Run multilingual tests. Expected: Han token and recall assertions fail on baseline.
- [ ] Tokenize each English or Han run in source order; preserve English stop rules, emit Han unigrams plus adjacent bigrams within runs. FTS uses English content words and entire Han runs quoted, bounded to limit.
- [ ] Test a matching Chinese row excluded by the 300-row base pool plus non-matching exact FTS run; assert truncation and no fabricated hit. Run existing L0/recall/source-pointer tests and baseline benchmark. If benchmark requires pointer fixture repair, first capture its failure, add only synthetic required pointers for procedure/decision rows and verify prior literal results.
- [ ] Run full pytest, Ruff on changed files, MCP handshake, benchmark. Record inherited global formatting/lint failures separately. Commit task-owned files.

## Closing evidence

Record independent review findings, fixes and actual tests in `docs/过程与交接/2026-12-07-可靠核心首批执行记录.md`; reviewer checks the record before its commit. Keep outstanding roadmap modules explicit and do not mark the overall roadmap complete.
