"""Private local controller approval only. A successful check does not certify the explanation."""

import asyncio
import hashlib
import json
import re
from pathlib import Path

from ..application import host_background as bg
from ..application import host_experience as experience
from ..application.host_checkpoint import _hash
from ..application.project_memory import ProjectMemoryService
from ..config import truth_db_path
from ..governance.project_access import ProjectAccessRegistry
from ..storage.project_state import IDENTITY_FIELDS
from .handoff_verify import ACTION, _require, exclusive, status
from .ingest import _reject, _target, _unique


def record(bridge, pin, credential, approve, raw, *, replace=None):
    _require(0 < len(raw) <= 8192)
    fields = json.loads(raw.decode(), object_pairs_hook=_unique, parse_constant=_reject)
    _require(type(fields) is dict and fields.keys() == {"event", "problem", "cause", "condition", "solution"})
    _require(all(type(v) is str for v in fields.values()))
    with exclusive(bridge):
        current = status(bridge)
        _require(current["state"] == "passed")
        cfg = bridge.c["catalog"]["project_memory"]
        path = Path(cfg["registry"])

        def writer():
            bg._identity(credential, bridge.root, bridge.path.parent)
            return bg._reader(credential)

        token = writer()
        registry = ProjectAccessRegistry.open_existing(path)
        binding = registry.authorize(token, "remember")
        scope = {k: binding[k] for k in IDENTITY_FIELDS}
        _require(scope["binding_id"] == cfg["binding_id"] and scope["memory_space_id"] == cfg["memory_space_id"])
        database = truth_db_path(Path(binding["palace"]))
        target = _target(scope, path, database)
        if replace is not None:
            mid, digest, expected = replace.rsplit(":", 2)
            _require(expected == target)
            fields.update(replaces_id=mid, replaces_sha256=digest)
        args = (bridge.path, pin, ProjectMemoryService(registry), token)
        draft = experience.preview(*args, action=ACTION, **fields)

        def fingerprint(value):
            _require(writer() == token and _target(scope, path, database) == target)
            return _hash(["lesson-v1", pin, target, hashlib.sha256(token.encode()).hexdigest(), value])

        approval = fingerprint(draft)
        if approve is None:
            return dict(
                state="pending",
                authority="operator_report",
                verifier_sha256=current["verifier_sha256"],
                approval=approval,
                **draft,
            )
        _require(approve == approval)
        saved = asyncio.run(experience.commit(*args, draft, approve=lambda reviewed: fingerprint(reviewed) == approve))
        return dict(
            state="recorded",
            authority="operator_report",
            handoff_reference=f"{saved['id']}:{saved['sha256']}:{target}",
            **saved,
        )


# UX-CASE-36: a card explains a current trial outcome or points an operator at the
# verified replacement workflow. It never writes, never grants, and never infers cause.
_HEX = re.compile("[0-9a-f]{64}")
_REVIEW = {  # state -> (reason, advice); the pair must arrive together to be accepted
    "failed": ("test_failed", "avoid_repeat"),
    "passed": ("test_passed", "review_result"),
    "pending": ("awaiting_result", "wait"),
    "unknown": ("no_current_result", "verify_current"),
}
_CORRECTION = ("event", "action", "problem", "cause", "condition", "solution", "replaces_id", "replaces_sha256")


def _card(condition, action, prior):
    # prior is an untrusted local hint only: it may flag a difference, never evidence.
    _require(type(condition) is str and _HEX.fullmatch(condition))
    _require(type(action) is str and 0 < len(action) <= 40)
    comparison = "uncompared" if prior is None else "same" if condition == prior else "different"
    return dict(condition=condition, comparison=comparison)


def _plain(config, pin):
    # The real session path is a PosixPath; type(x) is Path would reject the actual setup.
    return (type(config) is str or isinstance(config, Path)) and type(pin) is str and _HEX.fullmatch(pin)


def attempt_card(config, pin, *, action, prior=None):
    """Plain local card for a tracked trial. No event, failure text or secret is echoed."""
    try:
        _require(_plain(config, pin))
        _require(type(action) is str and 0 < len(action) <= 40)
        _require(prior is None or (type(prior) is str and _HEX.fullmatch(prior)))
        review = experience.attempt_review(config, pin, action=action, prior=prior)
        _require(type(review) is dict and set(review) == {"state", "condition", "comparison", "advice"})
        _require(all(type(review[k]) is str for k in ("state", "condition", "comparison", "advice")))
        state = review["state"]
        _require(state in _REVIEW)
        reason, advice = _REVIEW[state]
        _require(review["advice"] == advice)
        expected = _card(review["condition"], action, prior)
        _require(review["comparison"] == expected["comparison"])
        return dict(review, reason=reason)
    except Exception:
        return dict(state="unavailable")


def _correction_fields(fields):
    # A plain dict with exactly the eight string fields; key order must not matter.
    _require(type(fields) is dict and all(type(k) is str for k in fields) and set(fields) == set(_CORRECTION))
    _require(all(type(fields[k]) is str and fields[k].strip() and fields[k].isprintable() for k in _CORRECTION))
    _require(_HEX.fullmatch(fields["replaces_sha256"]))
    return {k: fields[k] for k in _CORRECTION}


def correction_card(config, pin, service, token, *, fields):
    """Suggest a replacement only after the existing verified preview accepted every field.

    Malformed input is unavailable before any preview. A well-formed request that
    the preview denies or finds stale is suggest_only. A successful card still
    carries no claim, token, digest or write ability; the operator must re-run
    preview and confirmation before any commit.
    """
    try:
        _require(_plain(config, pin))
        fields = _correction_fields(fields)
    except Exception:
        return dict(state="unavailable")
    try:
        draft = experience.preview(config, pin, service, token, **fields)
        _require(type(draft) is dict and all(draft.get(k) == v for k, v in fields.items()))
        _require(type(draft.get("previous_claim")) is str and draft["previous_claim"])
        return dict(state="review_required", authority="operator_report", next_action="review_replacement")
    except Exception:
        return dict(state="suggest_only")
