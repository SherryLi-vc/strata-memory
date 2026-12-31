"""Private controller preview of a normally terminated editor's durable save."""

import json
from contextlib import ExitStack, closing

from ..application import host_supervisor as supervisor
from ..application.host_checkpoint import _hash
from ..application.host_index import load_index
from ..application.host_session import _confirmed
from ..application.host_sync import matches, subscriber_key
from .handoff import _require


def _labels(cfg, step):
    completed, next_step, decision = step.split(":")
    # An operator report cannot restore a withdrawn or hidden decision.
    if cfg.get("mask_decision") or "decisions" in cfg["catalog"]:
        decision = None
    return dict(completed=completed, next_step=next_step, decision=decision)


def review(path, pin):
    try:
        with supervisor._records(path, pin, shared=True) as (fd, bridge, name, key), ExitStack() as guards:
            claim, end = supervisor._read(fd, name, key)
            _require(claim and len(claim) == 4 and end and end[1] == 0)
            hosts = {subscriber_key("claude"): "claude-code", subscriber_key("codex"): "codex"}
            cfg = bridge.c
            bridge._release(file_only=True)
            check = None
            if "background_pin" in cfg or "reference_floor" in cfg:
                from ..application.host_background import guard_references

                items = cfg["catalog"].get("project_memory", {}).get("items", {})
                required = tuple((k, v["sha256"]) for k, v in sorted(items.items()))
                _, check = guards.enter_context(guard_references(bridge, required))
            receipt, binding = _confirmed(bridge)
            seq = receipt["sequence"]
            with closing(bridge._open(read_only=True)) as db:
                db.execute("BEGIN")  # Read labels, startup receipt and index from one snapshot.
                stream = _hash(bridge.scope)
                rows = db.execute(
                    "SELECT seq,event,digest,body FROM host_events_v1 WHERE stream=? ORDER BY seq", (stream,)
                ).fetchall()
                _require(len(rows) == seq and matches(db, bridge, *claim[2:]))
                index, baseline = load_index(db, stream, seq, cfg["catalog"], tuple(cfg["paths"]))
                # Only decode the same bytes that _confirmed checked, never a later row.
                _require(_hash([path.name, bridge.pin, rows, index]) == binding)
                _, step, outcome = json.loads(rows[-1][3])
                _require(outcome == "reported")
            before = cfg["catalog"]["baseline"]["marks"]
            after = baseline["marks"]
            changed = sorted(k for k in after if after[k]["file"] != before[k]["file"])
            _require(all(cfg["catalog"]["sources"][k] in cfg["editable"] for k in changed))
            view = dict(
                state="saved_review",
                project=cfg["scope"][2],
                task=cfg["scope"][3],
                source_host=hosts[claim[2]],
                sequence=seq,
                grade="reported",
                report=_labels(cfg, step),
                changed=changed,
                sha256={k: after[k]["sha"] for k in changed},
            )
            if "background_pin" in cfg:
                # The operator approves the exact set, not a query that can widen later.
                view["reference_digests"] = dict(required)
            digest = _hash(["saved-review-v1", pin, binding, claim, end, view])
            bridge._release(file_only=True)
            _require(_confirmed(bridge) == (receipt, binding))
            _require(supervisor._read(fd, name, key) == (claim, end))
            if check is not None:
                check()
            return dict(view, review_sha256=digest), binding
    except Exception:
        raise ValueError("REVIEW_UNAVAILABLE") from None
