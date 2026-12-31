"""Background digest / forgetting job.

Do NOT ask the LLM to decide deletions mid-conversation.
Run as cron / CLI: demote stale L2 → L3, archive expired TTLs.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from ..config import Config
from ..governance.source_pointer import is_complete_pointer, row_provenance
from ..pipeline.scoring import compute_score, promotion_decision
from ..storage.episode_dependencies import available, marked
from ..storage.truth_store import TruthStore
from .value import lifecycle


def run_digest(
    store: TruthStore,
    config: Config,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Apply demotion / archive rules to stale memories."""
    if dry_run:
        return _digest(store, config, dry_run=True)
    # Do not race a write, deletion or credential-bound storage guard. The
    # audit row and lifecycle transitions must either all commit or all abort.
    with store.transaction():
        return _digest(store, config, dry_run=False)


def _digest(store, config, *, dry_run):
    now = datetime.now(timezone.utc)
    demoted = 0
    archived = 0
    kept = 0
    actions: list[dict[str, Any]] = []

    tenant = config.tenant_id or ""
    rows = store.maintenance_rows(tenant_id=tenant, include_expired=True)
    feedback = lifecycle(store, rows, now) if config.mode == "personal" else {}
    for row in rows:
        # A parent may have been archived earlier in this transaction.
        if marked(row) and not available(store, row):
            continue
        # Complete-pointer decision_record: no auto archive, no auto L3 demote, do not clear pointers.
        if _exempt_pointed_decision(row):
            kept += 1
            continue

        # TTL expiry → archive
        exp = row.get("expires_at")
        if exp:
            try:
                exp_dt = datetime.fromisoformat(exp.replace("Z", "+00:00"))
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                if exp_dt < now:
                    actions.append({"id": row["id"], "action": "archive", "reason": "ttl_expired"})
                    if not dry_run:
                        store.archive(row["id"], reason="ttl_expired")
                    archived += 1
                    continue
            except ValueError:
                pass

        last = row.get("last_accessed") or row.get("created_at")
        days = 0
        if last:
            try:
                la = datetime.fromisoformat(last.replace("Z", "+00:00"))
                if la.tzinfo is None:
                    la = la.replace(tzinfo=timezone.utc)
                days = max(0, (now - la).days)
            except ValueError:
                days = 0

        usage = int(row.get("usage_count") or 0)
        if row["id"] in feedback:
            state, age = feedback[row["id"]]
            if state["retained"]:
                kept += 1
                continue
            if state["feedback_days"]:
                usage = state["effective_days"]
                days = age
        score = compute_score(
            base_importance=float(row.get("importance") or 0.5),
            usage_count=usage,
            emotional_salience=float(row.get("emotional_salience") or 0.0),
            category=_legacy_category(row.get("memory_type", "episodic_event")),
            days_since_last_access=days,
        )
        decision = promotion_decision(
            score=score,
            usage_count=usage,
            is_negative_schema=bool(row.get("is_negative_schema")),
            cooling_hours=config.cbt.cooling_hours,
            created_at=row.get("created_at"),
            days_unaccessed=days,
        )
        act = decision["action"]
        if act == "demote_l3" and row.get("layer") != "L3":
            actions.append({"id": row["id"], "action": "demote_l3", "reason": decision["reason"], "score": score})
            if not dry_run:
                store.demote(row["id"], "L3")
            demoted += 1
        elif act == "delete":
            # Inhibitory control: archive, never hard-delete
            actions.append({"id": row["id"], "action": "archive", "reason": decision["reason"], "score": score})
            if not dry_run:
                store.archive(row["id"], reason="score_below_threshold")
            archived += 1
        else:
            kept += 1

    if not dry_run:
        store.audit(
            "digest_job",
            tenant_id=tenant,
            summary=f"demoted={demoted} archived={archived} kept={kept}",
        )

    return {
        "status": "ok",
        "dry_run": dry_run,
        "demoted": demoted,
        "archived": archived,
        "kept": kept,
        "actions_sample": actions[:30],
    }


def _exempt_pointed_decision(row: dict[str, Any]) -> bool:
    return row.get("memory_type") == "decision_record" and is_complete_pointer(row_provenance(row))


def _legacy_category(memory_type: str) -> str:
    return {
        "factual_truth": "fact",
        "user_preference": "preference",
        "procedure_rule": "procedure",
        "episodic_event": "event",
    }.get(memory_type, "event")
