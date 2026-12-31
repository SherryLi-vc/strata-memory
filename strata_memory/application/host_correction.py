"""Private trusted coordinator for a single filtered local catalog.

The host must authenticate the approving reviewer independently. Neither
a proposal nor its review identifier is a capability. No MCP mutations.
"""

from dataclasses import dataclass
from pathlib import Path

from .host_bridge import _Bridge
from .host_checkpoint import _hash, _id
from .host_grant import _control, _directory_lock, _publish, _retired
from .project_view import _label, _view


@dataclass(frozen=True)
class _Proposal:
    module: str
    ref: str
    version: str
    pin: str
    snapshot: str


def _locate(config, ref):
    bridge = _Bridge(config)
    if not _id(ref) or bridge.c["role"] not in ("read", "continue", "inspect") or "catalog" not in bridge.c:
        raise ValueError("UNAVAILABLE")
    if "local_release" in bridge.c.get("catalog", {}):
        raise ValueError("USE_REVIEWED_RELEASE")
    before = bridge._current()
    view = _view(bridge.c)
    groups = [*view["fields"].values(), *view.get("decisions", {}).values()]
    matches = [item for field in groups for item in field["items"] if item["ref"] == ref]
    if len(matches) != 1 or before != bridge._current() or (view["head"], view["snapshot"]) != (before[0], before[2]):
        raise ValueError("UNAVAILABLE")
    return _Proposal(view["module"], ref, matches[0]["version"], bridge.pin, _hash(before))


def propose(config, ref):
    path = Path(config).absolute()
    with _directory_lock(path.parent, shared=True):
        return _locate(path, ref)


def withdraw(config, previous, proposal, review, deletion):
    """Consume an externally reviewed correction and retire the entire old session."""
    return _retire(config, previous, proposal, review, deletion, None)


def supersede(config, previous, proposal, review, deletion, successor):
    """Record only a reviewed successor fingerprint. A fresh grant is still required."""
    if type(successor) is not dict or any(type(k) is not str or type(v) is not str for k, v in successor.items()):
        raise ValueError("INVALID_SUCCESSOR")
    return _retire(config, previous, proposal, review, deletion, successor.copy())


def _edge(path, proposal, successor, removed):
    from .host_grant import _row_pin

    catalog = _Bridge(path, proposal.pin).c["catalog"]
    if "git_sources" in catalog:
        raise ValueError("REVISION_REQUIRED")
    rows = [
        (group, row)
        for group in ("facts", "decisions")
        for row in catalog.get(group, ())
        if row["module"] == proposal.module
    ]
    existing = [(group, row) for group, row in rows if row["ref"] == proposal.ref]
    if len(existing) != 1:
        raise ValueError("AMBIGUOUS_PREDECESSOR")
    group, original = existing[0]
    status, slot = ("status", "field") if group == "facts" else ("kind", "topic")
    ref = successor.get("ref")
    key = _hash([proposal.module, ref])
    if (
        successor.keys() != {"module", "source", "digest", "ref", "text", status, slot}
        or not _label(ref)
        or not _id(successor["text"])
        or not successor["text"].isprintable()
        or original[status] != "approved"
        or successor[status] != "approved"
        or any(successor[k] != original[k] for k in ("module", "source", "digest", slot))
        or any(row["ref"] == ref for _, row in rows)
        or key in removed
    ):
        raise ValueError("INVALID_SUCCESSOR")
    return [key, _row_pin(group, successor)]


def _retire(config, previous, proposal, review, deletion, successor):
    if type(proposal) is not _Proposal or not _id(review) or type(deletion) is not int:
        raise ValueError("INVALID_CORRECTION")
    path = Path(config).absolute()
    with _directory_lock(path.parent) as fd:
        prior = _control(path.parent, previous)
        if prior.get("enabled") is not True or not prior["deletion"] < deletion < 2**63:
            raise ValueError("STALE_CONTROL")
        if _locate(path, proposal.ref) != proposal:
            raise ValueError("RECHECK")
        marker = _retired(prior, previous)
        marker["deletion"] = deletion
        key = _hash([proposal.module, proposal.ref])
        marker["history"]["removed"][key] = [proposal.version, _hash(review), deletion]
        if successor is not None:
            from .host_grant import _successors

            removed = marker["history"]["removed"]
            removed[key].extend(_edge(path, proposal, successor, removed))
            if removed[key][3] not in _successors(removed) or _locate(path, proposal.ref) != proposal:
                raise ValueError("RECHECK")
        return _publish(path.parent, fd, marker, activate=True)[1]
