"""Explicit local administrator entry point for unverified S2-A staging only."""

from __future__ import annotations

import argparse
import json
import os
import stat


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError("INVALID_INPUT")


def _read_limited(path, maximum):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.getuid()
            or before.st_nlink != 1
            or before.st_mode & 0o022
            or before.st_size > maximum
        ):
            raise ValueError("INVALID_INPUT")
        pieces = []
        size = 0
        while size <= maximum:
            part = os.read(fd, min(65536, maximum + 1 - size))
            if not part:
                break
            pieces.append(part)
            size += len(part)
        after = os.fstat(fd)
        if (
            size > maximum
            or size != before.st_size
            or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
        ):
            raise ValueError("INVALID_INPUT")
        return b"".join(pieces)
    finally:
        os.close(fd)


def main(argv=None):
    parser = _Parser(description="Local experimental unverified staging only")
    parser.add_argument("operation", choices=("migrate-stage", "stage", "read-staged"))
    parser.add_argument("--experimental", action="store_true")
    parser.add_argument("--bootstrap", required=True)
    parser.add_argument("--config")
    parser.add_argument("--manifest")
    parser.add_argument("--expected-activation-id")
    parser.add_argument("--expected-activation-generation", type=int)
    parser.add_argument("--request-key")
    parser.add_argument("--stage-id")
    try:
        args = parser.parse_args(argv)
        if not args.experimental:
            raise ValueError("INVALID_INPUT")
        from .trust_stage import TrustStageInitializationError, TrustStageService

        try:
            service = TrustStageService.open_experiment(bootstrap_path=args.bootstrap)
            if args.operation == "migrate-stage":
                result = service.migrate_stage()
            elif args.operation == "stage":
                if any(
                    value is None
                    for value in (
                        args.config,
                        args.manifest,
                        args.expected_activation_id,
                        args.expected_activation_generation,
                        args.request_key,
                    )
                ):
                    raise ValueError("INVALID_INPUT")
                result = service.stage(
                    config_bytes=_read_limited(args.config, 1048576),
                    manifest_bytes=_read_limited(args.manifest, 8388608),
                    expected_activation_id=args.expected_activation_id,
                    expected_activation_generation=args.expected_activation_generation,
                    request_key=args.request_key,
                )
            else:
                if args.stage_id is None:
                    raise ValueError("INVALID_INPUT")
                result = service.read_staged(stage_id=args.stage_id)
        except TrustStageInitializationError:
            raise ValueError("INVALID_INPUT") from None
        if result.status == "unavailable":
            raise ValueError("INVALID_INPUT")
        output = {"status": result.status}
        for name in (
            "stage_id",
            "release_id",
            "config_id",
            "config_sha256",
            "manifest_sha256",
            "decision_authenticated",
            "coverage_evaluated",
        ):
            if hasattr(result, name):
                output[name] = getattr(result, name)
        # Only this local admin command can print stored declarations. It is not
        # a provider tool, receipt, or public memory output.
        if args.operation == "read-staged":
            output["config_utf8"] = result.config_bytes.decode("utf-8")
            output["manifest_utf8"] = result.manifest_bytes.decode("utf-8")
        print(json.dumps(output, ensure_ascii=False, separators=(",", ":")))
        return 0
    except (ValueError, TypeError, OSError, RecursionError):
        print('{"status":"unavailable"}')
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
