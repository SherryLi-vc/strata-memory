"""Capture fixed-source S1 validation locally; never invoke a model/provider."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import platform
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


def now():
    return datetime.now(timezone.utc).isoformat()


def fingerprint():
    return dict(
        python=sys.version,
        executable=sys.executable,
        platform=platform.platform(),
        packages=sorted((d.metadata["Name"], d.version) for d in importlib.metadata.distributions()),
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--scope", choices=("control", "all"), required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    target = Path(args.output).resolve()
    target.mkdir(parents=True, exist_ok=False)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    dirty = subprocess.check_output(["git", "status", "--porcelain"], cwd=root, text=True)
    if dirty:
        raise RuntimeError("Fixed source requires a clean tree")
    before = fingerprint()
    (target / "dependencies-before.json").write_text(json.dumps(before, indent=2) + "\n")
    argv = [sys.executable, "-m", "pytest", "-q", "tests/control" if args.scope == "control" else "tests"]
    result = dict(source_sha=head, cwd=str(root), argv=argv, started_at=now(), timeout_seconds=300)
    with (target / "stdout.log").open("wb") as log:
        try:
            proc = subprocess.run(argv, cwd=root, stdout=log, stderr=subprocess.STDOUT, timeout=300)
            result["exit_code"] = proc.returncode
        except subprocess.TimeoutExpired:
            result["exit_code"] = 124
            result["timeout"] = True
    result["ended_at"] = now()
    after = fingerprint()
    (target / "dependencies-after.json").write_text(json.dumps(after, indent=2) + "\n")
    result["dependency_fingerprint_equal"] = before == after
    result["source_clean_after"] = not subprocess.check_output(["git", "status", "--porcelain"], cwd=root, text=True)
    result["sha256"] = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in target.iterdir() if p.is_file()}
    (target / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result))
    return result["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
