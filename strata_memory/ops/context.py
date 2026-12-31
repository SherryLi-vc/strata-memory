"""Render one local, already authorized recovery package. No default store."""

import json
import os
import re
import sys
import threading
from pathlib import Path

_USAGE = (
    "Usage: strata-memory-mcp context --session ABS [--purpose KIND] [--brief zh|en] "
    "[--total N --reserved R --o200k-file ABS]\n"
    "KIND: overview, new_task, resume, debug, review, handoff, interruption"
)


def _parse(args):
    from ..application.host_pack import PURPOSES

    budget = {"--total", "--reserved", "--o200k-file"}
    fields = {}
    it = iter(args)
    for key in it:
        value = next(it, "")
        if (
            key not in budget | {"--session", "--purpose", "--brief"}
            or key in fields
            or not value
            or value.startswith("-")
        ):
            raise ValueError
        fields[key] = value
    path = Path(fields.get("--session", ""))
    purpose = fields.get("--purpose")
    brief = fields.get("--brief")
    if brief not in (None, "zh", "en"):
        raise ValueError
    if not path.is_absolute() or (purpose is not None and purpose not in PURPOSES):
        raise ValueError
    if not budget.intersection(fields):
        # Local display only. Bytes are never reported as token measurements.
        return path, purpose, 65536, 0, None, brief
    if not budget <= fields.keys() or any(
        not (v.isascii() and v.isdecimal() and len(v) <= 19) for v in (fields["--total"], fields["--reserved"])
    ):
        raise ValueError
    total, reserved = int(fields["--total"]), int(fields["--reserved"])
    vocab = Path(fields["--o200k-file"])
    if not 0 <= reserved < total < 2**63 or not vocab.is_absolute():
        raise ValueError
    return path, purpose, total, reserved, vocab, brief


def display(args):
    if args in (["--help"], ["-h"]):
        print(_USAGE)
        return
    try:
        path, purpose, total, reserved, vocab, brief = _parse(args)
    except ValueError:
        print(_USAGE, file=sys.stderr)
        raise SystemExit(2) from None
    try:
        from ..application.host_bridge import _Bridge
        from ..application.host_meter import local_meter
        from ..application.host_pack import compose

        bridge = _Bridge(path)
        role = bridge.c["role"]
        if role == "write":
            raise ValueError
        if purpose is None:
            if role == "inspect":
                purpose = "overview"
            elif role == "continue":
                purpose = "resume"
            else:
                state = bridge.resume_checkpoint()["state"]
                purpose = {"current": "resume", "recheck": "interruption"}[state]
        payload, _ = compose(path, purpose, total, reserved, len if vocab is None else local_meter(vocab))
        if brief:
            import json

            from .context_brief import render

            payload = (render(json.loads(payload), brief) + "\n").encode()
        if len(payload) > 65536 or bridge._read() != bridge.raw:
            raise ValueError
    except Exception:
        print("CONTEXT_UNAVAILABLE", file=sys.stderr)
        raise SystemExit(1) from None
    sys.stdout.buffer.write(payload)


# UX-RECOVER-27: strict local SDK recovery path. The wrapper never meters,
# never edits returned bytes and never echoes engine exception text.
_REQUIRED_FIELDS = frozenset({"goal", "stage", "constraint", "risk", "term"})
_CORE_BLOCKS = frozenset({"project", "checkpoint", "changes", "constraint", "risk"})
_BINDING = re.compile(r"[0-9a-f]{64}")
# UX-CITATION-45: a cited commit is exact lowercase hex of 40 (sha1) or 64 (sha256).
_COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_PACKET_BYTES = 65536
_OUTCOMES = {
    "PACK_EVIDENCE": ("missing_evidence", "review_sources"),
    "PACK_BUDGET": ("over_budget", "review_budget"),
    "PACK_CANCELLED": ("cancelled", "stop"),
}
_UNAVAILABLE = ("unavailable", "recheck_access")


def _outcome(code):
    state, action = _OUTCOMES.get(code, _UNAVAILABLE) if type(code) is str else _UNAVAILABLE
    return dict(state=state, next_action=action)


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _reject_constant(_name):
    raise ValueError


def _qualifying(payload, required_fields):
    """Boundary: exact canonical handoff envelope carrying every requested field."""
    try:
        envelope = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)
        # Canonical re-encoding must reproduce the metered bytes: any edit after
        # serialization (whitespace, trailing data, non-compact separators) fails.
        canonical = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()
        if type(envelope) is not dict or canonical != payload:
            return False
        blocks, order, omitted = envelope["blocks"], envelope["order"], envelope["omitted"]
        if (
            envelope["purpose"] != "handoff"
            or envelope["read_only"] is not True
            or envelope["recheck_before_action"] is not True
            or type(envelope["binding"]) is not str
            or not _BINDING.fullmatch(envelope["binding"])
            or type(blocks) is not dict
            or type(order) is not list
            or type(omitted) is not list
            or any(type(name) is not str for name in order + omitted)
            # Exact sequence, not membership: order must be list(blocks) itself.
            or order != list(blocks)
            or set(order) & set(omitted)
            or not _CORE_BLOCKS <= set(blocks)
            or not set(required_fields) <= set(blocks)
            or any(type(block) is not dict for block in blocks.values())
        ):
            return False
        # UX-CITATION-45: every required citation carries the whole stated
        # contract and the whole required set cites one commit at one source
        # revision. This boundary reads neither Git nor the catalog, so it
        # cannot certify HEAD; it only rejects replies that break the contract.
        head = revision = None
        for name in required_fields:
            field = blocks[name]
            items = field.get("items")
            # An unknown, disputed, empty or uncited field never qualifies.
            if field.get("state") != "known" or type(items) is not list or not items:
                return False
            for item in items:
                citation = item.get("citation") if type(item) is dict else None
                if (
                    type(citation) is not dict
                    # A path leaks a private tree location on either carrier.
                    or "path" in item
                    or "path" in citation
                    or citation.get("verification") != "git_line_match"
                    or type(item.get("text")) is not str
                    or not item["text"].strip()
                    or type(citation.get("commit")) is not str
                    or not _COMMIT.fullmatch(citation["commit"])
                    # Exact ints only: bool, float and str never qualify.
                    or type(citation.get("line")) is not int
                    or not 0 < citation["line"] < 2**63
                    or type(citation.get("source_revision")) is not int
                    or not 0 < citation["source_revision"] < 2**63
                    or type(citation.get("section_sha256")) is not str
                    or not _BINDING.fullmatch(citation["section_sha256"])
                ):
                    return False
                if head is None:
                    head, revision = citation["commit"], citation["source_revision"]
                elif (citation["commit"], citation["source_revision"]) != (head, revision):
                    return False
        return True
    except Exception:
        return False


def recover_required(config, *, required_fields, total, reserved, count, cancel):
    """Return dict(state="ready", packet=bytes, remaining=int) or an actionable state.

    The engine (host_pack.compose_required) is looked up late and is the only
    metering authority. ``count`` is passed through, never called here.
    """
    if (
        not isinstance(config, (str, os.PathLike))
        or type(required_fields) is not tuple
        or not required_fields
        or any(type(field) is not str or field not in _REQUIRED_FIELDS for field in required_fields)
        or len(set(required_fields)) != len(required_fields)
        or type(total) is not int
        or type(reserved) is not int
        or not 0 <= reserved < total < 2**63
        or not callable(count)
        or type(cancel) is not threading.Event
    ):
        return _outcome(None)
    if cancel.is_set():
        return _outcome("PACK_CANCELLED")
    try:
        from ..application.host_pack import compose_required

        result = compose_required(
            config,
            required_fields=required_fields,
            total=total,
            reserved=reserved,
            count=count,
            cancel=cancel,
        )
    except Exception as error:
        # Only the fixed code of a ValueError is read; its text is never echoed.
        code = error.args[0] if isinstance(error, ValueError) and len(error.args) == 1 else None
        return _outcome("PACK_CANCELLED" if cancel.is_set() else code)
    if cancel.is_set():
        return _outcome("PACK_CANCELLED")
    if type(result) is not tuple or len(result) != 2:
        return _outcome(None)
    payload, remaining = result
    if (
        type(payload) is not bytes
        or not 0 < len(payload) <= _PACKET_BYTES
        or type(remaining) is not int
        or not 0 <= remaining < total - reserved
        or not _qualifying(payload, required_fields)
    ):
        return _outcome(None)
    if cancel.is_set():
        return _outcome("PACK_CANCELLED")
    return dict(state="ready", packet=payload, remaining=remaining)
