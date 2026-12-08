"""Explicit local administrator entry point for isolated experimental S1 only.

Not registered as a public console script or HTTP/Agent tool. Deployment
configuration is trusted operator input; no real canonical database is opened.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
from pathlib import Path

from .contracts import ExperimentDeployment, SyntheticInstanceFixture
from .lifecycle import ControlStorageError


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError("INVALID_INPUT")


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("INVALID_INPUT")
        result[key] = value
    return result


def _load_deployment(path: str) -> ExperimentDeployment:
    file = Path(path)
    if file.is_symlink():
        raise ValueError("INVALID_INPUT")
    fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid() or before.st_mode & 0o077:
            raise ValueError("INVALID_INPUT")
        data = os.read(fd, 65537)
        after = os.fstat(fd)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ) or len(data) > 65536:
            raise ValueError("INVALID_INPUT")
    finally:
        os.close(fd)
    raw = json.loads(data, object_pairs_hook=_object)
    if (
        type(raw) is not dict
        or set(raw) != {"control_db_path", "activation_file_path", "lock_file_path", "fixtures", "fixtures_digest"}
        or type(raw["fixtures"]) is not list
        or len(raw["fixtures"]) > 256
    ):
        raise ValueError("INVALID_INPUT")
    fixtures = []
    for row in raw["fixtures"]:
        if type(row) is not dict or set(row) != {
            "authority_id",
            "binding_id",
            "canonical_instance_id",
            "test_database_path",
        }:
            raise ValueError("INVALID_INPUT")
        fixtures.append(SyntheticInstanceFixture(**row))
    return ExperimentDeployment(
        raw["control_db_path"],
        raw["activation_file_path"],
        raw["lock_file_path"],
        tuple(fixtures),
        raw["fixtures_digest"],
    )


def main(argv=None) -> int:
    parser = _Parser(description="Local experimental control lifecycle only")
    parser.add_argument("operation", choices=("migrate", "activate", "recover"))
    parser.add_argument("--experimental", action="store_true")
    parser.add_argument("--deployment", required=True)
    try:
        args = parser.parse_args(argv)
        if not args.experimental:
            raise ValueError("INVALID_INPUT")
        deployment = _load_deployment(args.deployment)
        from .store import ControlStore

        store = ControlStore(deployment.control_db_path, deployment.activation_file_path, deployment.lock_file_path)
        if args.operation == "migrate":
            store.migrate_experiment(deployment.fixtures)
        elif args.operation == "activate":
            store.activate()
        else:
            store.recover_activation()
    except (ControlStorageError, ValueError, OSError, TypeError, RecursionError):
        print('{"status":"unavailable"}')
        return 2
    # Deliberately no paths, credentials, full vector or hidden failure detail.
    print('{"status":"completed"}')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
