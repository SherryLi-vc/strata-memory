#!/usr/bin/env python3
"""Offline PC10 measurements and old-backup risk reproduction, never recovery tooling.

Exit zero means measurement completed; the product gate remains blocked.
Only synthetic databases in a new TemporaryDirectory are changed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import platform
import sqlite3
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier

import psutil

from strata_memory.application.project_memory import ProjectMemoryService
from strata_memory.config import Config
from strata_memory.governance import ToolError
from strata_memory.governance.project_access import ProjectAccessRegistry
from strata_memory.pipeline.recall import recall_context
from strata_memory.storage.truth_store import TruthStore

REPO = Path(__file__).resolve().parents[1]


def percentile(samples, percent):
    """Linear interpolation between ordered observations, not nearest-rank."""
    if not samples:
        return None
    ordered = sorted(samples)
    rank = (len(ordered) - 1) * percent / 100
    lower = math.floor(rank)
    upper = math.ceil(rank)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (rank - lower)


def fixture_queries(size):
    if size < 30:
        raise ValueError("Fixture requires at least 30 rows")
    return [
        dict(index=i, position=position, query=f"pc10marker{i:06d}", expected_id=f"pc10-{i:06d}")
        for position, start in (("early", 0), ("middle", size // 2 - 5), ("late", size - 10))
        for i in range(start, start + 10)
    ]


def build_fixture(root, size):
    store = TruthStore(root / "truth" / "strata.db")
    epoch = datetime(2020, 1, 1, tzinfo=timezone.utc)
    with store.transaction():
        for i in range(size):
            claim = f"Synthetic catalog pc10marker{i:06d} records deployment configuration."
            row = store.insert_memory(
                tenant_id="benchmark",
                user_id="benchmark",
                session_id="",
                memory_type="factual_truth",
                fact_claim=claim,
                content_hash=f"fixture-{i}",
                confidence=0.95,
                force_no_ttl=True,
            )
            # IDs and age order are fixed before any measurements. FTS triggers
            # track this synthetic update within the same fixture transaction.
            stamp = (epoch + timedelta(seconds=i)).isoformat()
            with store._conn() as conn:
                conn.execute(
                    "UPDATE memories SET id=?,created_at=?,updated_at=?,last_accessed=? WHERE id=?",
                    (f"pc10-{i:06d}", stamp, stamp, stamp, row["id"]),
                )
    return fixture_queries(size)


def measure_request(root, query, index, barrier=None):
    if barrier is not None:
        barrier.wait(timeout=60)
    started = time.perf_counter()
    try:
        store = TruthStore(root / "truth" / "strata.db")
        config = Config(palace_path=str(root), tenant_id="benchmark")
        result = asyncio.run(
            recall_context(
                config=config,
                store=store,
                embed_provider=None,
                chroma=None,
                tenant_id="benchmark",
                user_id="benchmark",
                query=query["query"],
                limit=5,
                verify_source=False,
            )
        )
        ids = [hit["id"] for hit in result["hits"]]
        sample = dict(
            ok=True,
            top1=bool(ids and ids[0] == query["expected_id"]),
            hit=query["expected_id"] in ids,
            truncated=bool(result["truncated"]),
            returned=len(ids),
        )
    except Exception as exc:
        # Never serialize exception text, query text, credentials or filesystem paths.
        sample = dict(ok=False, error_type=type(exc).__name__)
    return dict(index=index, position=query["position"], latency_ms=(time.perf_counter() - started) * 1000, **sample)


def summarize(samples, elapsed):
    count = len(samples)
    successful = [s for s in samples if s["ok"]]
    latency = [s["latency_ms"] for s in successful]
    return dict(
        requests=count,
        successful=len(successful),
        errors=count - len(successful),
        error_rate=(count - len(successful)) / count if count else None,
        hit_rate_all_requests=sum(s.get("hit", False) for s in samples) / count if count else None,
        top1_rate_all_requests=sum(s.get("top1", False) for s in samples) / count if count else None,
        truncated_rate_all_requests=sum(s.get("truncated", False) for s in samples) / count if count else None,
        success_latency_ms=dict(p50=percentile(latency, 50), p95=percentile(latency, 95)),
        returned_total=sum(s["returned"] for s in successful),
        returned_mean_success=sum(s["returned"] for s in successful) / len(successful) if successful else None,
        wall_seconds=elapsed,
        attempted_requests_per_second=count / elapsed,
        successful_requests_per_second=len(successful) / elapsed,
    )


def capacity_experiment(root, size):
    queries = build_fixture(root, size)
    first = measure_request(root, queries[0], 0)
    if not first["ok"]:
        raise RuntimeError("First request measurement failed")
    runs = []
    for workers in (5, 20):
        barrier = Barrier(workers)

        def request(index):
            return measure_request(root, queries[index % len(queries)], index, barrier)

        started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            samples = list(pool.map(request, range(60)))
        runs.append(dict(threads=workers, **summarize(samples, time.perf_counter() - started), samples=samples))
    return dict(rows=size, questions=30, first_call=first, runs=runs)


def backup(source, target):
    """SQLite snapshot/restore, confined by callers to the experiment temp root."""
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)


def expect_code(fn, code):
    try:
        fn()
    except ToolError as exc:
        if exc.code == code:
            return True
        raise
    return False


async def recovery_experiment(root):
    root.mkdir(parents=True, exist_ok=True)
    access = root / "access.db"
    truth = root / "palace" / "truth" / "strata.db"
    registry = ProjectAccessRegistry(access)
    registry.register(
        binding_id="recovery",
        project_id="recovery",
        memory_space_id="shared",
        tenant_id="synthetic",
        user_id="synthetic",
        palace=root / "palace",
        expires_at=time.time() + 3600,
        allowed_ops=["remember", "recall", "get", "forget"],
    )
    token = registry.issue_credential(
        "recovery",
        expires_at=time.time() + 3600,
        allowed_ops=["remember", "recall", "get", "forget"],
    )
    service = ProjectMemoryService(registry)
    requests = [
        dict(
            idempotency_key=f"recovery-{name}",
            memory_type="factual_truth",
            fact_claim=f"Synthetic {name} gateway uses configuration port {number}.",
            confidence_score=0.95,
        )
        for name, number in (("amber", 8017), ("violet", 9019))
    ]
    a = await service.remember(token, requests[0])
    backup(truth, root / "old-truth.db")
    backup(access, root / "old-access.db")
    service.forget(token, {"memory_id": a["memory_id"]})
    b = await service.remember(token, requests[1])
    service.forget(token, {"memory_id": b["memory_id"]})
    rejected = []
    for request in requests:
        try:
            await service.remember(token, request)
        except ToolError as exc:
            if exc.code != "MEMORY_DELETED":
                raise
            rejected.append(True)
        else:
            rejected.append(False)
    registry.revoke(token)
    token_rejected = expect_code(lambda: registry.authorize(token, "get"), "UNAUTHENTICATED")
    backup(truth, root / "latest-truth.db")
    backup(access, root / "latest-access.db")
    with closing(sqlite3.connect(root / "latest-truth.db")) as conn:
        tombstones = conn.execute("SELECT count(*) FROM memory_tombstones").fetchone()[0]
        deleted_keys = conn.execute("SELECT count(*) FROM idempotency_ledger WHERE state='deleted'").fetchone()[0]
        remaining = conn.execute("SELECT count(*) FROM memories").fetchone()[0]
    if not (all(rejected) and token_rejected and tombstones == 2 and deleted_keys == 2 and remaining == 0):
        raise RuntimeError("Latest-state control did not establish deletion and revocation")
    # No active services or persistent connections exist. Restore only these
    # experiment-owned paths; never reconcile production projection registries.
    backup(root / "old-truth.db", truth)
    backup(root / "old-access.db", access)
    restored = ProjectMemoryService(ProjectAccessRegistry(access))
    revived_token = not expect_code(lambda: restored.registry.authorize(token, "get"), "UNAUTHENTICATED")
    a_visible = not expect_code(lambda: restored.get(token, {"memory_id": a["memory_id"]}), "NOT_FOUND_OR_FORBIDDEN")
    replay_a = await restored.remember(token, requests[0])
    replay_b = await restored.remember(token, requests[1])
    return dict(
        gate_status="blocked",
        product_recovery_implemented=False,
        latest_control=dict(
            old_token_rejected=token_rejected,
            deleted_requests_rejected=all(rejected),
            tombstones=tombstones,
            deleted_ledger_keys=deleted_keys,
            remaining_memories=remaining,
        ),
        observed_risks=dict(
            deleted_a_visible_after_restore=a_visible,
            old_a_key_returns_deleted_id=replay_a["memory_id"] == a["memory_id"],
            old_b_key_recreates_deleted_fact=replay_b["memory_id"] != b["memory_id"],
            revoked_token_reauthorized=revived_token,
        ),
        snapshots="old and latest snapshots retained within temporary experiment until report completion",
        safety_result="U13/U16 blocked; risk reproduction is not a successful product restore",
    )


def run():
    with tempfile.TemporaryDirectory(prefix="strata-pc10-") as directory:
        root = Path(directory).resolve()
        capacity = [capacity_experiment(root / f"capacity-{size}", size) for size in (1000, 10000)]
        recovery = asyncio.run(recovery_experiment(root / "recovery"))
    return dict(
        schema_version=1,
        gate_status="blocked",
        measurement_completed=True,
        revision=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip(),
        environment=dict(
            python=platform.python_version(),
            platform=platform.platform(),
            cpu_count=os.cpu_count(),
            ram_bytes=psutil.virtual_memory().total,
            sqlite=sqlite3.sqlite_version,
        ),
        scope="core only; no HTTP/Gateway, embeddings, models or external requests",
        timing="per-request new TruthStore/Config plus recall; barrier wait excluded; full batch wall time included",
        cold_label="first application request only; OS caches are not cleared",
        fixture="fixed synthetic storage insertion in one transaction; not write-policy or write-throughput validation",
        quality="30 exact marker questions across early/middle/late rows; not semantic reasoning evaluation",
        existing_diagnostic=dict(
            script="scripts/recall_benchmark.py",
            facts=6,
            questions=8,
            purpose="separate literal/paraphrase diagnostic, not this capacity benchmark",
        ),
        capacity=capacity,
        recovery=recovery,
        pending=[
            "safe product recovery",
            "HTTP default admission and 20 concurrency",
            "post-commit connection loss",
            "Gateway capacity",
            "30-question model quality",
            "UI",
            "complete U01-U17 independent UAT",
        ],
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists() or args.output.is_symlink():
        parser.error("Output must be a new file")
    try:
        report = run()
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, indent=2, allow_nan=False)
            stream.write("\n")
    except Exception:
        parser.exit(1, "PC10 measurement failed; no product readiness claim.\n")
    print("PC10 measurement completed; gate_status=blocked")


if __name__ == "__main__":
    main()
