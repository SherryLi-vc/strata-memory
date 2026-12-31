import json
import sqlite3
from pathlib import Path

import pytest

from strata_memory.application import host_observations as obs
from strata_memory.application.host_bridge import _Bridge
from strata_memory.application.host_pack import compose
from strata_memory.application.host_pack_server import _Delivery
from strata_memory.ops.handoff_verify import ACTION, exclusive
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import intake as intake
from tests.test_handoff_cli import run
from tests.test_handoff_verify import PROGRAM
from tests.test_handoff_verify import finished as finished
from tests.test_handoff_verify import register as register


def back(verify, intake, mode):
    return run("next", *verify[1:3], "--approve-transfer", *intake[0], "--edit", "api", "--carry-check", mode)[
        "session"
    ]


def view(path):
    return json.loads(compose(path, "handoff", 32000, 0, len)[0])["blocks"]


def test_pending(register, intake):
    v = register(PROGRAM)
    b = _Bridge(Path(v[2]))
    with pytest.raises(ValueError):
        back(v, intake, "abandon-pending")
    obs.begin(b.path, "verify-" + b.pin, ACTION)
    assert run("status", *v[1:3])["state"] == "checks_pending"
    with exclusive(b), pytest.raises(BlockingIOError):
        back(v, intake, "abandon-pending")
    with pytest.raises(ValueError):
        run("next", *v[1:3], "--approve-transfer", *intake[0])
    path = back(v, intake, "abandon-pending")
    assert view(path)["previous_verification"]["outcome"] == "unknown"
    with pytest.raises(ValueError):
        run(*v)


@pytest.mark.parametrize("mode", ["passed", "failed"])
def test_terminal(mode, register, intake):
    v = register(PROGRAM if mode == "passed" else PROGRAM.replace("==42", "==40"))
    report = run(*v)
    assert report["state"] == mode
    with pytest.raises(ValueError):
        back(v, intake, "passed" if mode == "failed" else "abandon-pending")
    path = back(v, intake, mode)
    blocks = view(path)
    check = blocks["previous_verification"]
    assert check["outcome"] == mode and check["recheck_required"] is True
    assert check["sources"] == ["api"] and check["verifier_sha256"] == report["verifier_sha256"]
    assert "observations" not in blocks
    with pytest.raises(ValueError):
        compose(path, "handoff", 20, 0, len)
    b = _Bridge(Path(path))
    with sqlite3.connect(obs.events(b.path.parent, b.c) / "observations.sqlite") as db:
        db.execute("UPDATE trials_v1 SET code=NULL")
    with pytest.raises(ValueError):
        view(path)


def test_revoked_after_delivery(register, intake):
    import hashlib

    v = register(PROGRAM)
    run(*v)
    path = back(v, intake, "passed")
    b = _Bridge(Path(path))
    payload = compose(path, "handoff", 32000, 0, len)[0]
    client = _Delivery(path, b.pin, "handoff", hashlib.sha256(payload).hexdigest())
    assert "previous_verification" in json.loads(client.recovery_context())["blocks"]
    intake[1].forget(intake[2].read_text(), {"memory_id": intake[4]})
    assert client.save_checkpoint("ok", "verify", "pending")["state"] == "unavailable"
    with pytest.raises(ValueError):
        view(path)
