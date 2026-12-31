"""Local, purpose-limited recovery. Counts final bytes with a host tokenizer.

This module is only for a trusted caller with an authorized grant and a local
tokenizer. The returned bytes are informational, never an execution permit.
"""

import json
import re
import sqlite3
import threading

from strata_memory.algorithms.recovery_inputs import fit_variant, retest_order, verify_delivery_order

from .host_bridge import _Bridge
from .host_checkpoint import _hash
from .project_view import _label

PURPOSES = ("resume", "debug", "review", "overview", "new_task", "handoff", "interruption")


def historical_check_kind(blocks):
    """Classify a carried historical check, never a current defect or permission."""
    if type(blocks) is not dict or any(type(key) is not str for key in blocks) or "interruption" in blocks:
        return "unknown"
    previous = blocks.get("previous_verification")
    if type(previous) is not dict or any(type(key) is not str for key in previous):
        return "unknown"

    outcome = previous.get("outcome")
    status = previous.get("verification_status")
    verdict = previous.get("verdict")
    if previous.get("recheck_required") is not True or any(
        type(value) is not str for value in (outcome, status, verdict)
    ):
        return "unknown"
    # A nonzero process result is not itself a failed check. Only the complete,
    # consent-bound verdict triple distinguishes a false check from an
    # inconclusive verifier timeout or execution error. Legacy v1 records have
    # no verdict and deliberately remain unknown.
    return {
        ("passed", "observed", "passed"): "passed",
        ("failed", "observed", "check_false"): "check_false",
        ("failed", "inconclusive", "timed_out"): "timed_out",
        ("failed", "inconclusive", "execution_error"): "execution_error",
    }.get((outcome, status, verdict), "unknown")


def checkpoint_gaps(blocks):
    """Project advisory previous-change check gaps without mutating the packet."""
    if type(blocks) is not dict or "interruption" in blocks:
        return ()
    checkpoint = blocks.get("checkpoint")
    previous = blocks.get("previous_change")
    if type(checkpoint) is not dict or "recovery" in checkpoint or type(previous) is not dict:
        return ()
    changes = previous.get("changes")
    mapping = previous.get("check_mapping")
    if type(changes) is not dict or type(mapping) is not dict:
        return ()

    from_sequence = previous.get("from_sequence")
    to_sequence = previous.get("to_sequence")
    sequence = checkpoint.get("sequence")
    if (
        any(type(value) is not int for value in (from_sequence, to_sequence, sequence))
        or not 1 <= from_sequence < to_sequence == sequence <= 2**63 - 1
        or to_sequence != from_sequence + 1
        or previous.get("advisory_only") is not True
    ):
        return ()

    recheck = changes.get("recheck")
    if type(recheck) is not list or not 1 <= len(recheck) <= 200:
        return ()
    if any(
        type(alias) is not str or re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", alias, flags=re.ASCII) is None
        for alias in recheck
    ):
        return ()
    if len(set(recheck)) != len(recheck) or any(type(alias) is not str for alias in mapping):
        return ()
    if set(mapping) != set(recheck):
        return ()

    statuses = ("mapped_failure", "mapped_pending", "unmapped", "mapped_pass")
    if any(type(mapping[alias]) is not str or mapping[alias] not in statuses for alias in mapping):
        return ()
    aliases = sorted(recheck)
    return tuple((status, alias) for status in statuses[:-1] for alias in aliases if mapping[alias] == status)


def first_retest(blocks):
    """Return the first authorized advisory retest, or no recommendation."""
    try:
        if type(blocks) is not dict or any(type(key) is not str for key in blocks) or "interruption" in blocks:
            return ()
        checkpoint = blocks.get("checkpoint")
        previous = blocks.get("previous_change")
        observations = blocks.get("observations")
        if (
            type(checkpoint) is not dict
            or any(type(key) is not str for key in checkpoint)
            or "recovery" in checkpoint
            or type(previous) is not dict
            or any(type(key) is not str for key in previous)
            or type(observations) is not dict
            or any(type(key) is not str for key in observations)
        ):
            return ()

        from_sequence = previous.get("from_sequence")
        to_sequence = previous.get("to_sequence")
        sequence = checkpoint.get("sequence")
        if (
            any(type(value) is not int for value in (from_sequence, to_sequence, sequence))
            or not 1 <= from_sequence < to_sequence == sequence <= 2**63 - 1
            or to_sequence != from_sequence + 1
            or previous.get("advisory_only") is not True
        ):
            return ()

        priority = previous.get("check_priority")
        if type(priority) is not list or not 1 <= len(priority) <= 64:
            return ()
        tests = observations.get("tests")
        impacts = previous.get("retest")
        history = previous.get("previous_tests", {})
        if any(
            type(mapping) is not dict or any(type(key) is not str for key in mapping)
            for mapping in (tests, impacts, history)
        ):
            return ()

        rows = []
        for item in priority:
            if (
                type(item) is not dict
                or any(type(key) is not str for key in item)
                or set(item) != {"action", "reason"}
                or type(item["action"]) is not str
                or type(item["reason"]) is not str
            ):
                return ()
            alias = item["action"]
            # Only the supplied grant rows participate. Other observed checks
            # cannot create a candidate or fill a missing authorization.
            if alias not in tests or alias not in impacts:
                return ()
            rows.append((alias, tests[alias], history.get(alias, "unknown"), impacts[alias]))

        supplied = tuple((item["action"], item["reason"]) for item in priority)
        if retest_order(tuple(rows)) != supplied:
            return ()
        return supplied[0] if supplied[0][1] in ("review_failure", "prior_failure", "affected", "unmapped") else ()
    except (TypeError, ValueError):
        return ()


def recent_labels(blocks):
    """Return a complete, validated reported-history window without mutating it."""
    if type(blocks) is not dict or "interruption" in blocks:
        return ()
    checkpoint = blocks.get("checkpoint")
    sync = blocks.get("sync")
    if type(checkpoint) is not dict or type(sync) is not dict or "recovery" in checkpoint:
        return ()
    recent = sync.get("recent")
    if type(recent) is not dict:
        return ()

    through = sync.get("through")
    if (
        type(sync.get("state")) is not str
        or sync["state"] != "snapshot"
        or sync.get("discard_previous") is not True
        or type(through) is not int
        or not 1 <= through < 2**63
        or type(checkpoint.get("sequence")) is not int
        or checkpoint["sequence"] != through
        or set(recent) != {"state", "steps"}
        or type(recent["state"]) is not str
        or recent["state"] != "reported_history"
    ):
        return ()
    steps = recent["steps"]
    if type(steps) is not list or not 1 <= len(steps) <= 3:
        return ()

    labels = []
    start = through - len(steps)
    for expected, step in enumerate(steps, start):
        if type(step) is not dict or set(step) != {"sequence", "completed", "next_step", "grade"}:
            return ()
        sequence = step["sequence"]
        completed = step["completed"]
        next_step = step["next_step"]
        # Exact ints exclude bool; fixed endpoints also reject gaps and reordering.
        if (
            type(sequence) is not int
            or sequence < 2
            or sequence != expected
            or type(step["grade"]) is not str
            or step["grade"] != "historical_report"
            or type(completed) is not str
            or re.fullmatch(r"[a-zA-Z0-9_.-]{1,40}", completed) is None
            or type(next_step) is not str
            or re.fullmatch(r"[a-zA-Z0-9_.-]{1,40}", next_step) is None
        ):
            return ()
        labels.append((sequence, completed, next_step))
    return tuple(labels)


def covered_labels(blocks, limit):
    """Return exactly the authorized prior-report suffix of a covered delta."""
    if type(limit) is not int or not 1 <= limit <= 3:
        return ()
    if (
        type(blocks) is not dict
        or any(type(key) is not str for key in blocks)
        or "interruption" in blocks
        or "recovery" in blocks
    ):
        return ()
    checkpoint = blocks.get("checkpoint")
    sync = blocks.get("sync")
    if (
        type(checkpoint) is not dict
        or any(type(key) is not str for key in checkpoint)
        or "recovery" in checkpoint
        or type(sync) is not dict
        or any(type(key) is not str for key in sync)
        or set(sync) != {"state", "after", "through", "recent", "changes"}
        or type(sync["state"]) is not str
        or sync["state"] != "delta"
    ):
        return ()
    recent = sync["recent"]
    if (
        type(recent) is not dict
        or any(type(key) is not str for key in recent)
        or set(recent) != {"state"}
        or type(recent["state"]) is not str
        or recent["state"] != "covered_by_delta"
    ):
        return ()

    after = sync["after"]
    through = sync["through"]
    changes = sync["changes"]
    if (
        type(after) is not int
        or type(through) is not int
        or not 1 <= after < through < 2**63
        or type(changes) is not list
        or len(changes) != through - after
        or not limit + 1 <= len(changes) <= 64
    ):
        return ()

    labels = []
    for expected, step in enumerate(changes, after + 1):
        if (
            type(step) is not dict
            or any(type(key) is not str for key in step)
            or set(step) != {"sequence", "completed", "next_step", "grade"}
        ):
            return ()
        sequence = step["sequence"]
        completed = step["completed"]
        next_step = step["next_step"]
        expected_grade = "reported" if expected == through else "historical_report"
        if (
            type(sequence) is not int
            or sequence != expected
            or type(step["grade"]) is not str
            or step["grade"] != expected_grade
            or type(completed) is not str
            or re.fullmatch(r"[a-zA-Z0-9_.-]{1,40}", completed) is None
            or type(next_step) is not str
            or re.fullmatch(r"[a-zA-Z0-9_.-]{1,40}", next_step) is None
        ):
            return ()
        labels.append((sequence, completed, next_step))

    current = changes[-1]
    if (
        type(checkpoint.get("grade")) is not str
        or checkpoint["grade"] != "reported"
        or type(checkpoint.get("sequence")) is not int
        or checkpoint["sequence"] != through
        or type(checkpoint.get("completed")) is not str
        or checkpoint["completed"] != current["completed"]
        or type(checkpoint.get("next_step")) is not str
        or checkpoint["next_step"] != current["next_step"]
    ):
        return ()
    return tuple(labels[-limit - 1 : -1])


def returning_labels(blocks):
    """Join an authorized split delta window, excluding its current checkpoint."""
    if type(blocks) is not dict or any(type(key) is not str for key in blocks) or "interruption" in blocks:
        return ()
    checkpoint = blocks.get("checkpoint")
    sync = blocks.get("sync")
    if (
        type(checkpoint) is not dict
        or any(type(key) is not str for key in checkpoint)
        or "recovery" in checkpoint
        or type(sync) is not dict
        or any(type(key) is not str for key in sync)
        or set(sync) != {"state", "after", "through", "changes", "recent"}
        or sync.get("state") != "delta"
        or type(sync["state"]) is not str
    ):
        return ()
    recent = sync["recent"]
    if (
        type(recent) is not dict
        or any(type(key) is not str for key in recent)
        or set(recent) != {"state", "steps"}
        or type(recent["state"]) is not str
        or recent["state"] != "reported_history"
    ):
        return ()

    after = sync["after"]
    through = sync["through"]
    steps = recent["steps"]
    changes = sync["changes"]
    if (
        type(after) is not int
        or type(through) is not int
        or not 2 <= after < through < 2**63
        or type(steps) is not list
        or not 1 <= len(steps) <= 3
        or type(changes) is not list
        or not changes
        or len(changes) != through - after
        or not 1 <= len(steps) + len(changes) - 1 <= 3
    ):
        return ()

    rows = (*steps, *changes)
    labels = []
    start = after - len(steps) + 1
    for expected, step in enumerate(rows, start):
        if (
            type(step) is not dict
            or any(type(key) is not str for key in step)
            or set(step) != {"sequence", "completed", "next_step", "grade"}
        ):
            return ()
        sequence = step["sequence"]
        completed = step["completed"]
        next_step = step["next_step"]
        expected_grade = "reported" if expected == through else "historical_report"
        # Fixed endpoints reject gaps, duplicates and reordering. Only the
        # current delta row is reported; every returned row is historical.
        if (
            type(sequence) is not int
            or sequence < 2
            or sequence != expected
            or type(step["grade"]) is not str
            or step["grade"] != expected_grade
            or type(completed) is not str
            or re.fullmatch(r"[a-zA-Z0-9_.-]{1,40}", completed) is None
            or type(next_step) is not str
            or re.fullmatch(r"[a-zA-Z0-9_.-]{1,40}", next_step) is None
        ):
            return ()
        labels.append((sequence, completed, next_step))

    current = changes[-1]
    if (
        type(checkpoint.get("grade")) is not str
        or checkpoint["grade"] != "reported"
        or type(checkpoint.get("sequence")) is not int
        or checkpoint["sequence"] != through
        or type(checkpoint.get("completed")) is not str
        or checkpoint["completed"] != current["completed"]
        or type(checkpoint.get("next_step")) is not str
        or checkpoint["next_step"] != current["next_step"]
    ):
        return ()
    return tuple(labels[:-1])


def _parts(report, purpose):
    project = report["project"]
    fields = project["fields"]
    blocks = {
        "project": {k: project[k] for k in ("module", "dependency_map", "locations") if k in project},
        "constraint": fields["constraint"],
        "risk": fields["risk"],
        "changes": project["changes"],
    }
    dependencies = {
        "project": (),
        "constraint": ("project",),
        "risk": ("constraint",),
        "changes": ("constraint",),
    }
    if "retest" in project:
        blocks["retest"] = project["retest"]
        dependencies["retest"] = ("changes",)
    if purpose == "interruption":
        # Never turn an unsaved interval into an inferred next action. Old
        # tests, labels and decisions do not describe this working tree.
        blocks["goal"] = fields["goal"]
        dependencies["goal"] = ("changes",)
        dependencies["interruption"] = tuple(blocks)
        blocks["interruption"] = dict(
            state="recheck", last_sequence=report["sequence"], interval="unknown", prior_tests="stale"
        )
        return blocks, dependencies, frozenset(blocks)
    if "term" in fields:
        # An approved glossary is indivisible. Never elide a definition for budget.
        blocks["term"] = fields["term"]
        dependencies["term"] = ("project", "changes")
    if "previous_change" in project:
        blocks["previous_change"] = project["previous_change"]
        dependencies["previous_change"] = ("changes",)
    if "decisions" in project:
        blocks["decisions"] = project["decisions"]
        dependencies["decisions"] = ("constraint", "changes")
    if purpose not in ("overview", "new_task"):
        if purpose == "handoff" and blocks["changes"]["state"] != "compared":
            raise ValueError
        dependencies["checkpoint"] = tuple(blocks)
        blocks["checkpoint"] = {k: report[k] for k in ("grade", "sequence", "completed", "next_step", "decision")}
        if "recovery" in report:
            blocks["checkpoint"]["recovery"] = report["recovery"]
        if "previous_verification" in report:
            blocks["previous_verification"] = report["previous_verification"]
            dependencies["previous_verification"] = ("checkpoint",)
        if "tests" in report:
            blocks["observations"] = {
                k: report[k]
                for k in ("tests", "failed_actions", "failure_kinds", "failure_locations", "failure_streaks")
                if k in report
            }
            dependencies["observations"] = ("checkpoint",)
        elif purpose in ("debug", "review"):
            raise ValueError
    if "sync" in report:
        blocks["sync"] = report["sync"]
        dependencies["sync"] = ("checkpoint",)
    required = set(blocks)
    for key in ("goal", "stage"):
        blocks[key] = fields[key]
        dependencies[key] = ("changes",)
    # Resume prioritizes the project goal. Review needs the recorded stage.
    if purpose in ("overview", "new_task", "resume", "handoff"):
        required.add("goal")
    if purpose in ("overview", "review"):
        required.add("stage")
    if "actions" in project:
        # Without the evidence blocks an action summary would be misleading.
        dependencies["actions"] = tuple(blocks)
        blocks["actions"] = project["actions"]
        if "next_check" in project:
            dependencies["next_check"] = tuple(blocks)
            blocks["next_check"] = project["next_check"]
        required.update(blocks)
    # Historical references never participate in requirements or action gates.
    if "background" in report:
        blocks["background"] = report["background"]
        dependencies["background"] = ("project", "changes")
    return blocks, dependencies, frozenset(required)


def _collect(bridge, purpose, subscriber=None):
    if "local_release" in bridge.c.get("catalog", {}) and purpose != "handoff":
        raise ValueError("UNAVAILABLE")
    report = _engineering(bridge, purpose)
    if "prior_check" in bridge.c.get("catalog", {}):
        from .host_observations import carried

        if purpose != "handoff":
            raise ValueError("UNAVAILABLE")
        report["previous_verification"] = carried(bridge)
    if "background_pin" in bridge.c:
        from .host_background import lookup

        extra = lookup(bridge, purpose, report)
        if extra:
            report["background"] = extra
    if subscriber is not None:
        from .host_sync import attach

        attach(bridge, report, subscriber)
    return report


def _engineering(bridge, purpose):
    # Initial contact cannot inherit a checkpoint or the previous editor's
    # claims. Only an independently granted project overview is accepted.
    if purpose in ("overview", "new_task"):
        project = bridge.project_context()
        if project["state"] != "read_only":
            raise ValueError
        return {"project": project}
    report = bridge.resume_checkpoint()
    if purpose == "interruption":
        if (
            bridge.c["role"] != "read"
            or bridge.c.get("track") is not True
            or report["state"] != "recheck"
            or report["project"]["changes"]["state"] not in ("compared", "base_changed")
        ):
            raise ValueError
        return report
    if report["state"] != "current":
        raise ValueError
    return report


def _variants(bridge, purpose, report, *, optimize=False):
    project = report["project"]
    blocks, graph, required = _parts(report, purpose)
    # An explicit operator selection is still only historical reference.
    # Never silently omit it to make the token budget fit.
    memory = bridge.c.get("catalog", {}).get("project_memory", {})
    pinned = memory.get("pin_case", memory.get("pin_setting"))
    if pinned is not None:
        if purpose != "handoff" or report["background"]["items"][0]["ref"] != pinned:
            raise ValueError("PACK_UNAVAILABLE")
        required = required | {"background"}
    binding = _hash(
        [
            bridge.scope,
            bridge.pin,
            bridge.observations,
            project["head"],
            project["revision"],
            project["snapshot"],
            report,
        ]
    )
    for blocks in _choices(blocks, required, pinned, report if optimize else None):
        order = tuple(blocks)
        if not verify_delivery_order(order, graph, required):
            raise ValueError
        envelope = dict(
            purpose=purpose,
            read_only=True,
            recheck_before_action=True,
            binding=binding,
            order=order,
            blocks=blocks,
            omitted=sorted(graph.keys() - blocks.keys()),
        )
        payload = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()
        yield payload


def _choices(blocks, required, pinned, report):
    from itertools import product

    from ..algorithms.recovery_optimizer import _packet_order
    from ..pipeline.lexical import tokenize

    optional = tuple(k for k in blocks if k not in required and k != "background")
    if not set(optional) <= {"goal", "stage"}:
        raise ValueError("PACK_UNAVAILABLE")
    background = blocks.get("background")
    cards = []
    if background is not None:
        if not 1 <= len(background["items"]) <= 3:
            raise ValueError("PACK_UNAVAILABLE")
        seen = set()
        for card in background["items"]:
            # The explicit pin is always first. Do not replace it with an alias.
            if card["text"] not in seen:
                cards.append(card)
                seen.add(card["text"])
    if pinned is not None and (not cards or cards[0]["ref"] != pinned):
        raise ValueError("PACK_UNAVAILABLE")

    task = goal = frozenset()
    if report is not None and cards:
        task = frozenset(tokenize(blocks["project"]["module"] + " " + report.get("next_step", "")))
        field = blocks["goal"]
        if field["state"] == "known":
            goal = frozenset(tokenize(" ".join(item["text"] for item in field["items"][:4])))
        features = tuple(frozenset(tokenize(card["text"])) for card in cards)
    # Whole engineering blocks take precedence over every optional reference.
    # The receiving MCP process can enumerate the same legal payloads without
    # reranking them: delivery requires the exact digest selected by the host.
    for flags in product((True, False), repeat=len(optional)):
        include = required.union(k for k, keep in zip(optional, flags, strict=True) if keep)
        base = {k: v for k, v in blocks.items() if k in include and k != "background"}
        if not cards:
            yield base
            continue
        if report is None:
            combinations = product((True, False), repeat=len(cards))
        else:
            combinations = _packet_order(
                features, task, goal if "goal" in base else frozenset(), pinned=pinned is not None
            )
        for bits in combinations:
            if pinned is not None and not bits[0]:
                continue
            chosen = [card for card, keep in zip(cards, bits, strict=True) if keep]
            yield dict(base, background=dict(background, items=chosen)) if chosen else dict(base)


def _revalidate(bridge, purpose, report):
    fresh = _Bridge(bridge.path, bridge.pin)
    if (
        _collect(fresh, purpose, bridge.sync_input[0] if bridge.sync_input else None) != report
        or fresh.observations != bridge.observations
    ):
        raise ValueError("PACK_UNAVAILABLE")
    fresh._release()


def compose(config, purpose, total, reserved, count, *, _subscriber=None):
    """Return canonical UTF-8 JSON and remaining tokens, or fail closed."""
    if (
        type(purpose) is not str
        or purpose not in PURPOSES
        or type(total) is not int
        or type(reserved) is not int
        or not 0 <= reserved < total < 2**63
        or not callable(count)
    ):
        raise ValueError("PACK_UNAVAILABLE")
    try:
        bridge = _Bridge(config)
        report = _collect(bridge, purpose, _subscriber)
        # At most four engineering masks by eight reference subsets.
        for payload in _variants(bridge, purpose, report, optimize=True):
            try:
                measured = count(payload)
            except Exception:
                # Provider errors may carry request data; expose no exception text.
                raise ValueError from None
            if fit_variant(((len(payload), measured),), total, reserved) == 0:
                try:
                    final = count(payload)
                except Exception:
                    raise ValueError from None
                if type(final) is not int or final != measured:
                    raise ValueError
                break
        else:
            raise ValueError
        # No lock held across tokenizer callbacks. A fresh reader cannot
        # inherit write state and must see exactly the same authorized view.
        _revalidate(bridge, purpose, report)
        return payload, total - reserved - measured
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, ArithmeticError):
        raise ValueError("PACK_UNAVAILABLE") from None


def _task_policy(bridge, report, permit):
    """Project local action advice in the authorized order, never authority."""
    project = report["project"]
    catalog = bridge.c.get("catalog", {})
    if type(catalog) is not dict:
        raise ValueError
    if "actions" not in project:
        if "action_requirements" in catalog or "action_order" in catalog:
            raise ValueError
        return {}
    actions = project["actions"]

    rules = catalog.get("action_requirements")
    if (
        type(actions) is not dict
        or not 1 <= len(actions) <= 200
        or type(rules) is not dict
        or set(rules) != set(actions)
        or any(not _label(alias) for alias in actions)
    ):
        raise ValueError
    if "action_order" in catalog:
        ordered = catalog["action_order"]
        if (
            type(ordered) is not list
            or len(ordered) != len(actions)
            or any(not _label(alias) for alias in ordered)
            or len(set(ordered)) != len(ordered)
            or set(ordered) != set(actions)
        ):
            raise ValueError
    else:
        ordered = sorted(actions)

    checks = {
        "ready_for_host_check": "check_live_permissions",
        "verify": "recheck_evidence",
        "blocked": "request_review",
    }
    advice = {}
    for alias in ordered:
        action = actions[alias]
        if (
            type(action) is not dict
            or any(type(key) is not str for key in action)
            or not {"state", "next_check"} <= action.keys()
            or not action.keys() <= {"state", "next_check", "verification"}
        ):
            raise ValueError
        state = action["state"]
        if (
            type(state) is not str
            or state not in checks
            or type(action["next_check"]) is not str
            or action["next_check"] != checks[state]
        ):
            raise ValueError
        if state == "verify":
            advice[alias] = "verify_evidence"
        elif state == "blocked":
            advice[alias] = "missing_evidence"
        else:
            try:
                allowed = permit(alias)
            except Exception:
                # A local permission failure denies only this action. It never
                # suppresses the measured task analysis or leaks error text.
                allowed = None
            advice[alias] = "recheck_before_execution" if allowed is True else "request_permission"
    return advice


def review_task(config, *, purpose, total, reserved, count, permit):
    """Join live local action advice with a measured, read-only task packet."""
    try:
        if (
            type(purpose) is not str
            or purpose not in ("overview", "new_task", "resume", "debug", "review", "handoff")
            or type(total) is not int
            or type(reserved) is not int
            or not 0 <= reserved < total < 2**63
            or not callable(count)
            or not callable(permit)
        ):
            raise ValueError
        bridge = _Bridge(config)
        report = _collect(bridge, purpose)
        before = _task_policy(bridge, report, permit)
        has_actions = "actions" in report["project"]
        selected = None
        for payload in _variants(bridge, purpose, report, optimize=True):
            if type(payload) is not bytes:
                raise ValueError
            if has_actions:
                # Action evidence is indivisible. A tight budget cannot turn an
                # action-free or partial projection into an apparently ready task.
                envelope = json.loads(payload)
                if envelope["blocks"].get("actions") != report["project"]["actions"]:
                    continue
            try:
                measured = count(payload)
            except Exception:
                raise ValueError from None
            if fit_variant(((len(payload), measured),), total, reserved) == 0:
                try:
                    final = count(payload)
                except Exception:
                    raise ValueError from None
                if type(final) is not int or final != measured:
                    raise ValueError
                selected = payload, measured
                break

        # Permit callbacks are outside locks. Recheck both values and ordering,
        # then make report/grant revalidation the last callback-free operation.
        after = _task_policy(bridge, report, permit)
        if tuple(before.items()) != tuple(after.items()):
            raise ValueError
        _revalidate(bridge, purpose, report)
        if selected is None:
            return dict(state="budget_blocked")
        payload, tokens = selected
        return dict(
            state="ready",
            payload=payload,
            purpose=purpose,
            tokens=tokens,
            remaining=total - reserved - tokens,
            advice=before,
        )
    except Exception:
        raise ValueError("TASK_UNAVAILABLE") from None


def _required_coverage(payload, required_fields, head, source_revision):
    """Accept only complete, current-head engineering evidence in this variant."""
    if (
        type(head) is not str
        or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", head, flags=re.ASCII) is None
        or type(source_revision) is not int
        or not 0 < source_revision < 2**63
    ):
        return False
    blocks = json.loads(payload)["blocks"]
    for name in required_fields:
        field = blocks.get(name)
        if type(field) is not dict or field.get("state") != "known":
            return False
        items = field.get("items")
        if type(items) is not list or not items:
            return False
        for item in items:
            if (
                type(item) is not dict
                or "path" in item
                or type(item.get("text")) is not str
                or not item["text"].strip()
            ):
                return False
            citation = item.get("citation")
            if type(citation) is not dict or "path" in citation:
                return False
            commit = citation.get("commit")
            line = citation.get("line")
            revision = citation.get("source_revision")
            section = citation.get("section_sha256")
            if (
                type(citation.get("verification")) is not str
                or citation["verification"] != "git_line_match"
                or type(commit) is not str
                or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit, flags=re.ASCII) is None
                or commit != head
                or type(line) is not int
                or not 0 < line < 2**63
                or type(revision) is not int
                or not 0 < revision < 2**63
                or revision != source_revision
                or type(section) is not str
                or re.fullmatch(r"[0-9a-f]{64}", section, flags=re.ASCII) is None
            ):
                return False
    return True


def _compose_required(config, required_fields, total, reserved, count, cancel):
    if cancel.is_set():
        return "PACK_CANCELLED"
    bridge = _Bridge(config)
    if "local_release" not in bridge.c.get("catalog", {}):
        raise ValueError
    report = _collect(bridge, "handoff")
    head = report["project"]["head"]
    source_revision = bridge.c["catalog"]["git_sources"]["revision"]
    coverage = False
    selected = None
    for payload in _variants(bridge, "handoff", report, optimize=True):
        # Optional goal/stage omission and incomplete evidence are never metered.
        if not _required_coverage(payload, required_fields, head, source_revision):
            continue
        coverage = True
        if cancel.is_set():
            return "PACK_CANCELLED"
        measured = count(payload)
        if cancel.is_set():
            return "PACK_CANCELLED"
        # fit_variant is the sole authority for both byte and token limits.
        if fit_variant(((len(payload), measured),), total, reserved) != 0:
            continue
        if cancel.is_set():
            return "PACK_CANCELLED"
        final = count(payload)
        if cancel.is_set():
            return "PACK_CANCELLED"
        if type(final) is not int or final != measured:
            raise ValueError
        selected = payload, measured
        break

    # Diagnostics are also snapshots: loss or mutation of authority wins over
    # an otherwise actionable evidence/budget result. No tokenizer call follows.
    _revalidate(bridge, "handoff", report)
    if cancel.is_set():
        return "PACK_CANCELLED"
    if selected is None:
        return "PACK_BUDGET" if coverage else "PACK_EVIDENCE"
    payload, measured = selected
    return payload, total - reserved - measured


def compose_required(config, *, required_fields, total, reserved, count, cancel):
    """Return a complete current-release handoff or a fixed recovery code."""
    try:
        if (
            type(required_fields) is not tuple
            or not required_fields
            or any(type(field) is not str for field in required_fields)
            or len(set(required_fields)) != len(required_fields)
            or not set(required_fields) <= {"goal", "stage", "constraint", "risk", "term"}
            or type(total) is not int
            or type(reserved) is not int
            or not 0 <= reserved < total < 2**63
            or not callable(count)
            or type(cancel) is not threading.Event
        ):
            raise ValueError
        result = _compose_required(config, required_fields, total, reserved, count, cancel)
    except Exception:
        # In particular, never preserve a tokenizer callback's exception text.
        raise ValueError("PACK_UNAVAILABLE") from None
    if type(result) is str:
        raise ValueError(result)
    return result


def plan_budget(config, client, total, reserved, count):
    """Size an authorized handoff locally. Returns no packet, digest or launch authority."""
    from .host_sync import subscriber_key

    try:
        if (
            client not in ("claude", "codex")
            or type(total) is not int
            or type(reserved) is not int
            or not 0 <= reserved < total < 2**63
        ):
            raise ValueError
        bridge = _Bridge(config)
        report = _collect(bridge, "handoff", subscriber_key(client))
        minimum = preferred = selected = None
        # Token cost need not decrease when we remove an optional block.
        # Measure every legal variant and never construct a split evidence chain.
        for index, packet in enumerate(_variants(bridge, "handoff", report, optimize=True)):
            if len(packet) > 65536:
                continue
            cost = count(packet)
            fits = fit_variant(((len(packet), cost),), total, reserved) == 0
            again = count(packet)
            if type(again) is not int or again != cost:
                raise ValueError
            needed = reserved + cost
            if needed >= 2**63:
                continue
            if index == 0:
                preferred = needed
            if minimum is None or needed < minimum:
                minimum = needed
            if fits and selected is None:
                selected = cost
        _revalidate(bridge, "handoff", report)
        return dict(
            state="budget_ready" if selected is not None else "budget_blocked",
            client=client,
            meter="o200k_base",
            total=total,
            reserved=reserved,
            selected=selected,
            minimum_total=minimum,
            preferred_total=preferred,
            next_action="inspect"
            if selected is not None
            else ("review_budget" if minimum is not None else "review_scope"),
        )
    except Exception:
        raise ValueError("PACK_UNAVAILABLE") from None
