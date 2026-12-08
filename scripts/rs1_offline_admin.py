"""Explicit synthetic-test registry administration; never a model runner."""

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from strata_memory.governance.remote_recall import (  # noqa: E402
    MIGRATION_ID,
    RS1Error,
    migrate_rs1,
    offline_registry_transaction,
    parse_offline_spec,
    prune_offline_attempts,
    register_offline_grant,
    revoke_offline_grant,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("migrate", "register", "revoke", "prune"))
    parser.add_argument("--registry", type=Path, required=True, help="Existing synthetic-test registry only")
    parser.add_argument("--spec", type=Path)
    parser.add_argument("--grant-id")
    parser.add_argument("--expected-version", type=int)
    args = parser.parse_args()
    try:
        spec = None
        if args.command == "register":
            if args.spec is None:
                raise RS1Error("RS1_SPEC_REQUIRED")
            with args.spec.open("rb") as stream:
                spec = parse_offline_spec(stream.read(65537), now_ms=time.time_ns() // 1000000)
        if args.command == "revoke" and (args.grant_id is None or args.expected_version is None):
            raise RS1Error("RS1_ARGUMENT_INVALID")
        with offline_registry_transaction(args.registry, lock_deadline=time.monotonic() + 0.2) as conn:
            now = time.time_ns() // 1000000
            if args.command == "migrate":
                migrate_rs1(conn)
            elif args.command == "register":
                register_offline_grant(conn, spec, expected_version=args.expected_version, now_ms=now)
            elif args.command == "revoke":
                revoke_offline_grant(conn, args.grant_id, expected_version=args.expected_version, now_ms=now)
            else:
                prune_offline_attempts(conn, now_ms=now)
        print(json.dumps({"result": "ok", "migration": MIGRATION_ID, "mode": "offline_synthetic_only"}))
        return 0
    except (RS1Error, OSError) as exc:
        code = str(exc) if isinstance(exc, RS1Error) else "RS1_SOURCE_UNAVAILABLE"
        print(json.dumps({"result": "error", "code": code}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
