"""Controller-only restart on a separately authorized, strictly smaller workspace."""

import json
from copy import deepcopy
from pathlib import Path

from .host_checkpoint import _git_snapshot, _hash, _id, _Journal
from .host_grant import _control, _directory_lock, _limit, issue_session
from .host_index import capture
from .host_transfer import _ALLOWED, _REQUIRED


def _review(directory, retired, params):
    if not _REQUIRED <= params.keys() <= _ALLOWED or params.keys() & {"compare_previous", "compare_tests"}:
        raise ValueError
    root = Path(params["root"])
    paths = params["paths"]
    if (
        not root.is_absolute()
        or type(paths) is not tuple
        or not all(map(_id, paths))
        or type(params["scope"]) is not tuple
        or params["role"] != "continue"
        or params["track"] is not True
        or not _id(params["epoch"])
        or params["epoch"] != params["observed_epoch"]
        or not _id(params["event"])
    ):
        raise ValueError
    with _directory_lock(directory, shared=True):
        marker = _control(directory, retired)
        if (
            marker.get("enabled") is not False
            or marker.get("pending_scope") is not True
            or list(params["scope"]) != marker["scope"]
            or any(type(params[k]) is not int or params[k] != marker[k] for k in ("policy", "deletion"))
            or _hash(params["epoch"]) in marker["history"]["epochs"]
            or _limit(str(root), paths) != marker["history"]["limit"]
        ):
            raise ValueError
        # No old bridge, old journal body or removed path is required to rebase.
        if root.resolve(strict=True) != root:
            raise ValueError
        snap = _git_snapshot(root, paths, params["revision"], params["policy"], params["deletion"])
        rules = json.dumps(dict(params, root=str(root)), sort_keys=True, separators=(",", ":"), allow_nan=False)
        return {"state": "review_required", "binding": _hash(["restriction-v1", retired, rules, snap])}, snap


def review(directory, retired, **params):
    """Fingerprint the retained Git state and proposed grant, without authorizing it."""
    try:
        return _review(Path(directory).absolute(), retired, params)[0]
    except Exception:
        raise ValueError("RESTRICTED_UNAVAILABLE") from None


def resume(directory, retired, reviewed, *, allow, **params):
    """The trusted host must separately review retained work and approve the exact fingerprint."""
    try:
        directory = Path(directory).absolute()
        params = deepcopy(params)
        ticket, snapshot = _review(directory, retired, params)
        if type(reviewed) is not dict or reviewed != ticket or allow(ticket.copy()) is not True:
            raise ValueError
        return issue_session(directory, previous=retired, upper=1, _restart=(ticket["binding"], snapshot), **params)
    except Exception:
        raise ValueError("RESTRICTED_UNAVAILABLE") from None


def _seed(db, stream, config, snapshot, binding, current):
    journal = _Journal(db, stream)

    def guard():
        if current() != snapshot:
            raise ValueError

    # A crash before activation leaves this event inert. Only identical
    # authorization and bytes can replay it. Never inherit an old agent label.
    journal.record(
        binding,
        1,
        snapshot,
        "scope_reduced:verify_remaining:unknown",
        "reconciled",
        guard=guard,
        index=capture(config, snapshot),
    )
