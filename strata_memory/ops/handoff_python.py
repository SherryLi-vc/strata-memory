"""Explicit controller check. Never execute the repository or an agent command."""

import hashlib
import subprocess
import sys
from pathlib import Path

from ..application.host_checkpoint import _fingerprint, _hash
from ..application.host_observations import _access

ACTION = "python_syntax"
_PROGRAM = """import sys
source=sys.stdin.buffer.read().decode('utf-8-sig')
try:
    compile(source,'<selected>','exec',dont_inherit=True)
except SyntaxError:
    sys.exit(42)
"""


def environment():
    path = Path(sys.executable).resolve(strict=True)
    with path.open("rb") as f:
        return _hash([ACTION, sys.version, str(path), hashlib.file_digest(f, "sha256").hexdigest(), _PROGRAM])


def select(sources, alias):
    if alias is not None and (alias not in sources or not sources[alias].lower().endswith(".py")):
        raise ValueError("INVALID_CHECK")
    return alias


def capture(root, name):
    data = bytearray()
    fingerprint = _fingerprint(root, name, capture=data)
    if hashlib.sha256(data).hexdigest() != fingerprint[1]:
        raise ValueError("INVALID_SOURCE")
    data.decode("utf-8-sig")
    return fingerprint, bytes(data)


def registered(c):
    if not c.get("actions"):
        return None
    if c["actions"] != [ACTION]:
        raise ValueError("INVALID_CHECK")
    catalog = c["catalog"]
    (alias,) = catalog["test_sources"][ACTION]
    return select(catalog["sources"], alias)


def run(path, pin, alias):
    # Require the precise pending observation, not just a matching alias.
    with _access(path, ACTION, pin) as (bridge, db, version):
        if bridge.c["environment"] != environment() or registered(bridge.c) != alias:
            raise ValueError("STALE_CHECK")
        event = _hash(["preflight-v1", bridge.scope, version, _hash(ACTION)])
        if not db.execute("SELECT 1 FROM trials_v1 WHERE event=? AND pin=? AND code IS NULL", (event, pin)).fetchone():
            raise ValueError("STALE_CHECK")
        name = bridge.c["catalog"]["sources"][alias]
        fingerprint, data = capture(bridge.root, name)
        if _hash(fingerprint) != bridge.observed[1][_hash(name)]:
            raise ValueError("INVALID_SOURCE")
    # No imported project modules, bytecode writes, provider credentials or raw diagnostics.
    result = subprocess.run(
        [sys.executable, "-ISB", "-Wignore", "-c", _PROGRAM],
        cwd="/",
        env={},
        input=bytes(data),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=5,
        check=False,
    )
    if result.returncode not in (0, 42):
        raise ValueError("INDETERMINATE")
    return result
