"""Explicit local controller tests only. A trusted verifier has OS access; -I is not a sandbox."""

import fcntl
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from ..application import host_observations as obs
from ..application.host_background import guard_references
from ..application.host_checkpoint import _fingerprint, _hash
from ..application.host_grant import issue_session
from ..application.host_release import _file

ACTION = "project_regression"
_HARNESS = """import json,sys
import runpy
nonce,sources=json.load(sys.stdin)
try:
    result=runpy.run_path("reviewed.py")["verify"](sources)
except BaseException:
    sys.exit(1)
if result is not True:
    sys.exit(1)
sys.stdout.write(nonce)
"""


# Keep the original bytes for grants issued before verdict reporting.
_HARNESS_V2 = """import json,sys
import runpy
nonce,sources=json.load(sys.stdin)
try:
    result=runpy.run_path("reviewed.py")["verify"](sources)
except BaseException:
    sys.exit(1)
if result is True:
    sys.stdout.write(nonce)
elif result is False:
    sys.stdout.write(nonce+":false")
else:
    sys.exit(1)
"""


def _require(ok):
    if not ok:
        raise ValueError("CHECK_UNAVAILABLE")


def _environment(digest, harness=_HARNESS_V2):
    with Path(sys.executable).open("rb") as f:
        return _hash([ACTION, digest, sys.version, sys.platform, hashlib.file_digest(f, "sha256").hexdigest(), harness])


def configure(grant, digest, refs):
    catalog = grant["catalog"]
    _require(type(digest) is str and re.fullmatch("[a-f0-9]{64}", digest))
    _require(1 <= len(refs) <= 32 and len(set(refs)) == len(refs) and set(refs) <= catalog["sources"].keys())
    _require("project_memory" in catalog and not grant["editable"] and "actions" not in grant)
    grant.update(role="read", actions=(ACTION,), environment=_environment(digest))
    catalog.update(verification_sha256=digest, test_sources={ACTION: sorted(refs)})


@contextmanager
def exclusive(bridge):
    # Serialise explicit verification and return to editing. Revocation never waits on this lock.
    with os.fdopen(os.open(bridge.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _require(os.path.samestat(os.fstat(file.fileno()), bridge.path.lstat()) and bridge._read() == bridge.raw)
        yield


def _validate(bridge):
    c = bridge.c
    catalog = c["catalog"]
    _require(c["role"] == "read" and c["actions"] == [ACTION] and not c["editable"])
    digest = catalog["verification_sha256"]
    harness = _HARNESS_V2
    if c["environment"] != _environment(digest):
        _require(c["environment"] == _environment(digest, _HARNESS))
        harness = _HARNESS
    bridge._release(file_only=True)
    items = catalog["project_memory"]["items"]
    with guard_references(bridge, tuple((k, v["sha256"]) for k, v in sorted(items.items()))) as (_, check):
        check()
    return harness


def status(bridge):
    _validate(bridge)
    with obs._access(bridge.path, ACTION, bridge.pin) as (_, db, version):
        row = db.execute(
            "SELECT code FROM trials_v1 WHERE version=? AND action=? AND pin=? ORDER BY seq DESC LIMIT 1",
            (version, _hash(ACTION), bridge.pin),
        ).fetchone()
    state = (
        "verification_ready" if not row else "checks_pending" if row[0] is None else "failed" if row[0] else "passed"
    )
    return dict(
        state=state,
        session=str(bridge.path),
        sequence=bridge.c["upper"],
        verifier_sha256=bridge.c["catalog"]["verification_sha256"],
        sources=bridge.c["catalog"]["test_sources"][ACTION],
    )


def resume(bridge, pin, grant, *, carry_check=None, carry_outcome=False):
    with exclusive(bridge):
        current = status(bridge)
        _require(not carry_outcome or carry_check in ("passed", "failed"))
        if carry_check is None:
            _require(current["state"] in ("passed", "failed"))
        else:
            c = bridge.c
            catalog = c["catalog"]
            target = grant["catalog"]
            _require(current["state"] == ("checks_pending" if carry_check == "abandon-pending" else carry_check))
            _require(target.get("project_memory") == catalog["project_memory"])
            _require(target.get("local_release") == catalog.get("local_release"))
            # The exclusive session lock excludes a live verify(). A crashed
            # verifier's reservation stays pending forever, never a pass.
            with obs._access(bridge.path, ACTION, bridge.pin) as (_, db, version):
                row = obs.verification_row(db, bridge.pin, version)
                outcome = {None: "unknown", 0: "passed", 1: "failed"}[row[2]]
                _require(outcome == ("unknown" if carry_check == "abandon-pending" else carry_check))
                target["prior_check"] = dict(
                    previous=bridge.pin,
                    version=version,
                    trial=_hash(row),
                    index=c["index_pin"],
                    reader=c["background_pin"],
                    display=dict(
                        outcome=outcome,
                        sources=current["sources"],
                        verifier_sha256=current["verifier_sha256"],
                        environment_sha256=c["environment"],
                        recheck_required=True,
                        sequence=c["upper"],
                    ),
                )
                if carry_outcome:
                    from ..application.host_outcome import load

                    prior = target["prior_check"]
                    receipt = load(bridge, db, bridge.pin, version, row, prior["display"])
                    prior["outcome_digest"] = receipt["episode_id"]
            _validate(bridge)
        _require("project_memory" in grant["catalog"] and grant["role"] == "continue")
        return issue_session(bridge.path.parent, previous=pin, upper=bridge.c["upper"], **grant)


def _payload(bridge, refs):
    with obs._access(bridge.path, ACTION, bridge.pin) as (live, _, _):
        selected = {}
        total = 0
        for ref in refs:
            name = live.c["catalog"]["sources"][ref]
            data = bytearray()
            mode, digest = _fingerprint(live.root, name, capture=data)
            total += len(data)
            _require(len(data) <= 262144 and total <= 1048576 and hashlib.sha256(data).hexdigest() == digest)
            _require(_hash((mode, digest)) == live.observed[1][_hash(name)])
            selected[ref] = data.decode("utf-8-sig")
        return selected


def verify(bridge, path, *, record_outcome=False):
    with exclusive(bridge):
        current = status(bridge)
        _require(not path.is_relative_to(bridge.root) and not path.is_relative_to(bridge.path.parent))
        program, _ = _file(path, current["verifier_sha256"])
        if current["state"] != "verification_ready":
            return current
        sources = _payload(bridge, current["sources"])
        nonce = secrets.token_hex(32)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "reviewed.py").write_bytes(program)
            harness = _validate(bridge)
            trial = obs.begin(bridge.path, "verify-" + bridge.pin, ACTION)
            _require(trial.pin == bridge.pin)
            try:
                with tempfile.TemporaryFile() as receipt:
                    result = subprocess.run(
                        [sys.executable, "-ISB", "-c", harness],
                        cwd=tmp,
                        input=json.dumps([nonce, sources]).encode(),
                        stdout=receipt,
                        stderr=subprocess.DEVNULL,
                        env={},
                        timeout=30,
                        check=False,
                    )
                    receipt.seek(0)
                    answer = receipt.read(len(nonce) + 7)
                    # A nonzero exit, noise, or early process exit cannot prove
                    # a negative assertion. Never forward arbitrary stdout.
                    verdict = "execution_error"
                    if result.returncode == 0:
                        if answer == nonce.encode():
                            verdict = "passed"
                        elif harness == _HARNESS_V2 and answer == (nonce + ":false").encode():
                            verdict = "check_false"
            except subprocess.TimeoutExpired:
                verdict = "timed_out"
            except OSError:
                verdict = "execution_error"
        _validate(bridge)
        obs.finish(
            trial,
            subprocess.CompletedProcess([], 0 if verdict == "passed" else 1),
            record_outcome=record_outcome,
            verdict=verdict if record_outcome and harness == _HARNESS_V2 else None,
        )
        return status(bridge)
