"""Same-task local handoff by a trusted host, never a model tool or a process launcher."""

from pathlib import Path

from .host_bridge import _Bridge
from .host_grant import _control, _directory_lock, issue_session
from .host_session import _confirmed

_REQUIRED = frozenset(
    (
        "scope",
        "root",
        "revision",
        "policy",
        "deletion",
        "epoch",
        "observed_epoch",
        "paths",
        "catalog",
        "role",
        "editable",
        "event",
        "track",
    )
)
_ALLOWED = _REQUIRED | {"compare_previous", "compare_tests", "actions", "diagnostics", "environment", "recent_steps"}


def transfer(config, previous, *, terminal, authorize, _required_binding=None, _after_save=False):
    """Rotate exactly once after a durable save. The host independently authorizes the successor.

    Only a successful return may be considered for launch, subject to a fresh
    external permission check. Never retry a process on an ambiguous result.
    """
    try:
        if terminal is not True or type(previous) is not str:
            raise ValueError
        path = Path(config).absolute()
        with _directory_lock(path.parent, shared=True):
            _control(path.parent, previous)
            bridge = _Bridge(path)
            if bridge.c.get("track") is not True:
                raise ValueError
            if _after_save and _required_binding is None:
                raise ValueError
            receipt, binding = _confirmed(bridge, after_save=_after_save)
        if _required_binding is not None and binding != _required_binding:
            raise ValueError
        seq = receipt["sequence"]
        # No model-provided next step, path, authority or test claims are
        # interpreted as a dispatch instruction. The host supplies a new grant.
        request = authorize(receipt)
        if type(request) is not dict or not _REQUIRED <= request.keys() <= _ALLOWED:
            raise ValueError
        params = request.copy()
        source = bridge.c
        if (
            params["role"] not in ("continue", "read")
            or params["track"] is not True
            or params["event"] == source["event"]
            or Path(params["root"]).resolve(strict=True) != bridge.root
            or params["paths"] != tuple(source["paths"])
            or params["scope"] != tuple(source["scope"])
            or any(params[k] != source[k] for k in ("revision", "epoch", "observed_epoch", "policy", "deletion"))
        ):
            raise ValueError
        return issue_session(
            path.parent, previous=previous, upper=seq, _predecessor=(path, binding, _after_save), **params
        )
    except Exception:
        # External approval exceptions may contain sensitive details.
        raise ValueError("TRANSFER_UNAVAILABLE") from None
