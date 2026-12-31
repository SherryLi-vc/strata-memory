"""CLI for Strata Memory.

Usage:
    strata-memory-mcp                         # MCP server
    strata-memory-mcp setup --host cursor
    strata-memory-mcp setup --host codex --session /absolute/grant.json --check
    strata-memory-mcp setup --host codex --offline-hash --palace /absolute/private --check
    strata-memory-mcp setup --host codex --capabilities
    strata-memory-mcp context --session /absolute/grant.json
    strata-memory-mcp export --user USER [--out FILE] [--offset N] [--limit N]
    python -m strata_memory.cli init
    python -m strata_memory.cli doctor
    python -m strata_memory.cli doctor --prediction-profile lite
    python -m strata_memory.cli stats
    python -m strata_memory.cli digest [--apply]
    python -m strata_memory.cli project
    python -m strata_memory.cli migrate [--apply] [--palace PATH] ...
    python -m strata_memory.cli serve
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import cast


def _init_preflight(palace: Path) -> None:
    """Refuse, before any prompt or write, a palace that is not a missing or empty trusted directory.

    An existing config.json or truth DB (including broken links), any link in place
    of the palace, a non-directory, or a non-empty root (legacy or partial store)
    is left untouched and reported with a static code only.
    """
    if palace.is_symlink() or (palace.exists() and not palace.is_dir()):
        print("INIT_REFUSED", file=sys.stderr)
        raise SystemExit(1)
    if palace.exists():
        if (
            os.path.lexists(palace / "config.json")
            or os.path.lexists(palace / "truth" / "strata.db")
            or any(palace.iterdir())
        ):
            print("INIT_REFUSED", file=sys.stderr)
            raise SystemExit(1)


def cmd_init() -> None:
    print("Strata Memory — CLI init")
    print("=" * 40)
    try:
        from . import __version__
        from .config import Config, _default_palace_path, ensure_palace, truth_db_path
        from .storage.truth_store import TruthStore

        palace = Path(_default_palace_path())
        _init_preflight(palace)

        mode = input("Mode [personal/company] (default: personal): ").strip() or "personal"
        if mode not in ("personal", "company"):
            raise ValueError("mode")
        tenant_id = ""
        if mode == "company":
            tenant_id = input("tenant_id: ").strip()
            if not tenant_id:
                raise ValueError("tenant_id")

        # No key prompt: secrets stay in the environment and are resolved at load time.
        cfg = Config(
            mode=mode,
            tenant_id=tenant_id,
            palace_path=str(palace),
            version=__version__,
            cbt={
                "enabled": mode == "personal",
                "mode": "passive" if mode == "personal" else "off",
            },
            audit={"enabled": mode == "company", "log_to_db": True},
        )
        palace.mkdir(parents=True, exist_ok=True)
        # Exclusive first publish: a concurrent or pre-existing winner raises FileExistsError
        # and this process never lays out or initializes the store.
        from .config import create_config

        create_config(cfg)
        ensure_palace(palace)
        TruthStore(truth_db_path(palace))
    except SystemExit:
        raise
    except Exception:
        # Published state is never removed on a later failure; no path, input or secret is echoed.
        print("INIT_FAILED", file=sys.stderr)
        raise SystemExit(1) from None
    print(
        json.dumps(
            {
                "status": "ok",
                "version": __version__,
                "palace": str(palace),
                "truth_db": str(truth_db_path(palace)),
                "mode": mode,
            },
            indent=2,
        )
    )


def _inspection(action):
    from .ops.inspection import inspect_local

    result = inspect_local(action)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if action != "doctor" and result.get("status") == "degraded":
        raise SystemExit(1)


def cmd_doctor() -> None:
    if any(arg.startswith("--rules") for arg in sys.argv[2:]):
        from .ops.inspection import inspect_local

        args = sys.argv[2:]
        if len(args) != 3 or args[:2] != ["--rules", "--user"] or not args[2].strip() or args[2].startswith("-"):
            print(json.dumps({"status": "unavailable", "reason": "expected --rules --user USER"}))
            raise SystemExit(2)
        result = inspect_local("rules", user_id=args[2])
        print(json.dumps(result))
        if result.get("status") != "ok":
            raise SystemExit(1 if result.get("status") == "issues" else 2)
        return
    if any(arg.startswith("--prediction-profile") for arg in sys.argv[2:]):
        from .application.prediction_ports import inspect_profile

        try:
            option, name = sys.argv[2:]
            if option != "--prediction-profile":
                raise ValueError
            report = asyncio.run(inspect_profile(name))
        except Exception:
            print(json.dumps({"status": "unavailable"}))
            raise SystemExit(1) from None
        print(json.dumps(report))
        return
    _inspection("doctor")


def cmd_stats() -> None:
    _inspection("stats")


def cmd_consolidate() -> None:
    import argparse

    from .config import load_config
    from .pipeline.consolidate import run

    parser = argparse.ArgumentParser(prog="strata-memory-mcp consolidate", allow_abbrev=False)
    parser.add_argument("--user", dest="user_id", required=True)
    parser.add_argument("--session", dest="session_id", required=True)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--model-dir")
    parser.add_argument("--minimum", type=float)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--save")
    action.add_argument(
        "--plan", metavar="TICKET", help="Privately preview the quoted sources and feedback; no writes by default"
    )
    parser.add_argument(
        "--approve-plan", metavar="SHA256", help="With --plan only. Save the reviewed association, never merge facts"
    )
    action.add_argument("--open", dest="open_id")
    action.add_argument(
        "--compare", action="store_true", help="Compare exact, complete-link and connected groups without saving"
    )
    action.add_argument("--abstract", help="Group unchanged quotations from one saved bundle with source references")
    action.add_argument("--withdraw")
    options = parser.parse_args(sys.argv[2:])
    try:
        result = run(load_config(), **vars(options))
    except Exception:
        raise SystemExit("BUNDLE_UNAVAILABLE") from None
    print(json.dumps(result, indent=2))


def cmd_value() -> None:
    import argparse

    from .config import load_config
    from .pipeline.value import feedback, review

    parser = argparse.ArgumentParser(prog="strata-memory-mcp value", allow_abbrev=False)
    parser.add_argument("--user", required=True)
    parser.add_argument("--session", required=True)
    parser.add_argument("--half-life", type=int)
    parser.add_argument("--query-stdin", action="store_true")
    parser.add_argument(
        "--audit-stdin",
        action="store_true",
        help="Compare private labeled cases and optional recorded responses offline; no provider calls",
    )
    parser.add_argument("--assess")
    parser.add_argument("--prior")
    parser.add_argument("--feedback", choices=["used", "ineffective", "retain", "release"])
    for name in ("memory", "revision", "watermark", "event"):
        parser.add_argument("--" + name)
    args = parser.parse_args(sys.argv[2:])
    fields = (args.memory, args.revision, args.watermark, args.event)
    scope = dict(user_id=args.user, session_id=args.session)
    try:
        if args.audit_stdin:
            from .application.decision_audit import audit

            if args.query_stdin or any(
                v is not None for v in (*fields, args.assess, args.prior, args.feedback, args.half_life)
            ):
                raise ValueError
            result = audit(load_config(), args.user, args.session, sys.stdin.buffer.read(4194305))
        elif args.assess is not None:
            import asyncio

            from .application.assessment import assess

            if args.feedback or any(f is not None for f in fields) or args.half_life is not None:
                raise ValueError
            result = asyncio.run(
                assess(
                    load_config(),
                    **scope,
                    memory_id=args.assess,
                    prior=args.prior,
                    query=sys.stdin.read(2001) if args.query_stdin else None,
                )
            )
        elif args.prior is not None:
            raise ValueError
        elif args.feedback:
            if not all(fields) or args.half_life is not None or args.query_stdin:
                raise ValueError
            result = feedback(
                load_config(),
                **scope,
                memory_id=args.memory,
                revision=args.revision,
                watermark=args.watermark,
                event_id=args.event,
                action=args.feedback,
            )
        else:
            if any(f is not None for f in fields):
                raise ValueError
            result = review(
                load_config(),
                **scope,
                query=sys.stdin.read(2001) if args.query_stdin else None,
                half_life=30 if args.half_life is None else args.half_life,
            )
    except Exception:
        raise SystemExit("VALUE_UNAVAILABLE") from None
    print(json.dumps(result, indent=2))


def cmd_duplicates() -> None:
    import argparse

    from .config import load_config
    from .pipeline.duplicates import review

    parser = argparse.ArgumentParser(prog="strata-memory-mcp duplicates", allow_abbrev=False)
    parser.add_argument("--user", dest="user_id", required=True)
    parser.add_argument("--session", dest="session_id", required=True)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--model-dir")
    parser.add_argument("--minimum", type=float)
    options = parser.parse_args(sys.argv[2:])
    try:
        result = review(load_config(), **vars(options))
    except Exception:
        raise SystemExit("REVIEW_UNAVAILABLE") from None
    print(json.dumps(result, indent=2))


def cmd_digest() -> None:
    from .config import load_config, truth_db_path
    from .pipeline.digest import run_digest
    from .storage.truth_store import TruthStore

    # Mixed flags must never upgrade a preview into a maintenance write.
    if sys.argv[2:] in ([], ["--dry-run"]):
        return _inspection("digest")
    if sys.argv[2:] != ["--apply"]:
        print("Usage: strata-memory-mcp digest [--dry-run | --apply]", file=sys.stderr)
        raise SystemExit(2)
    cfg = load_config()
    store = TruthStore(truth_db_path(Path(cfg.palace_path)))
    print(json.dumps(run_digest(store, cfg, dry_run=False), indent=2, ensure_ascii=False))


def cmd_context() -> None:
    from .ops.context import display

    display(sys.argv[2:])


def cmd_project() -> None:
    from .config import load_config, truth_db_path
    from .ops.projection import dump_markdown_projection
    from .storage.truth_store import TruthStore

    cfg = load_config()
    store = TruthStore(truth_db_path(Path(cfg.palace_path)))
    print(
        json.dumps(
            dump_markdown_projection(store, Path(cfg.palace_path)),
            indent=2,
            ensure_ascii=False,
        )
    )


def cmd_migrate() -> None:
    """Migrate 0.2 Markdown drawers → 2.0 SQLite. Forwards argv to migrate_v02."""
    from .ops.migrate_v02 import main as migrate_main

    # Drop "migrate" so argparse sees only its own flags
    code = migrate_main(sys.argv[2:])
    sys.exit(code)


def cmd_serve() -> None:
    from .server import run

    asyncio.run(run())


def _flag(name: str, default: str = "") -> str:
    if name not in sys.argv:
        return default
    idx = sys.argv.index(name)
    if idx + 1 >= len(sys.argv):
        return default
    return sys.argv[idx + 1]


def cmd_setup() -> None:
    from .ops.setup_host import HostName, render_setup

    def usage():
        print(
            "Usage: strata-memory-mcp setup --host cursor|claude-code|claude-desktop\n"
            "       strata-memory-mcp setup --host claude-code|codex --session ABS [--check | --verify-save]\n"
            "       strata-memory-mcp setup --host claude-code|codex --palace ABS --e5-dir ABS [--check]\n"
            "       strata-memory-mcp setup --host claude-code|codex --offline-hash --palace ABS [--check]\n"
            "       strata-memory-mcp setup --host claude-code|codex --capabilities\n"
            "       Budget (except --verify-save) --purpose KIND --total N --reserved R --o200k-file ABS",
            file=sys.stderr,
        )
        raise SystemExit(2)

    budget = {"--total", "--reserved", "--purpose", "--o200k-file"}
    local = {"--palace", "--e5-dir"}
    # SM-015 personal-hash/1: valueless flags for the installed, no-download entry.
    hash_flags = {"--offline-hash", "--capabilities"}
    flags = {}
    args = iter(sys.argv[2:])
    for flag in args:
        if flag in flags or flag not in budget | local | hash_flags | {
            "--check",
            "--host",
            "--session",
            "--verify-save",
        }:
            usage()
        if flag in ("--check", "--verify-save", "--offline-hash", "--capabilities"):
            flags[flag] = True
        else:
            value = next(args, "")
            if not value or value.startswith("-"):
                usage()
            flags[flag] = value
    host = flags.get("--host", "cursor")
    if hash_flags.intersection(flags):
        # Explicit host only; no combination with the session, E5 or budget paths.
        if "--capabilities" in flags:
            # Describes this profile only: no palace is read, validated or rendered.
            if set(flags) != {"--host", "--capabilities"} or host not in ("claude-code", "codex"):
                usage()
            try:
                from .ops.host_profile import capabilities

                print(json.dumps(capabilities(host)))
            except Exception:
                print("HASH_HOST_UNAVAILABLE", file=sys.stderr)
                raise SystemExit(1) from None
            return
        if (
            host not in ("claude-code", "codex")
            or "--palace" not in flags
            or flags.keys() - {"--host", "--offline-hash", "--palace", "--check"}
        ):
            usage()
        # Late imports only: the other setup paths never load these modules.
        try:
            from .ops.hash_host import validate_palace
            from .ops.host_profile import render_hash

            # Validation is read-only; rendering never launches a process.
            palace = validate_palace(str(flags["--palace"]))
            text = render_hash(host, executable=sys.executable, palace=palace)
            if "--check" in flags:
                from .ops.host_profile import capabilities

                print(json.dumps(dict(status="ready", **capabilities(host))))
            else:
                print(text, end="")
        except Exception:
            print("HASH_HOST_UNAVAILABLE", file=sys.stderr)
            raise SystemExit(1) from None
        return
    if local.intersection(flags):
        from .ops.local_host import render

        if (
            host not in ("claude-code", "codex")
            or not local.issubset(flags)
            or flags.keys() - local - {"--host", "--check"}
        ):
            usage()
        try:
            print(render(host, flags["--palace"], flags["--e5-dir"], "--check" in flags))
        except Exception:
            print("LOCAL_HOST_UNAVAILABLE", file=sys.stderr)
            raise SystemExit(1) from None
        return
    measured = bool(budget.intersection(flags))
    if measured:
        from .application.host_pack import PURPOSES

        if (
            not budget.issubset(flags)
            or "--session" not in flags
            or "--verify-save" in flags
            or flags["--purpose"] not in PURPOSES
            or not Path(flags["--o200k-file"]).is_absolute()
            or any(
                not (v.isascii() and v.isdecimal() and len(v) <= 19) for v in (flags["--total"], flags["--reserved"])
            )
            or not 0 <= int(flags["--reserved"]) < int(flags["--total"]) < 2**63
        ):
            usage()
    if "--session" in flags:
        path = Path(flags["--session"])
        if not path.is_absolute() or host not in ("claude-code", "codex"):
            usage()
        if "--verify-save" in flags:
            if "--check" in flags:
                usage()
            from .application.host_session import verify_save

            receipt = verify_save(path)
            print(json.dumps(receipt))
            if receipt["state"] != "recorded":
                raise SystemExit(1)
            return
        from .application.host_session import preflight

        try:
            client = "claude" if host == "claude-code" else "codex"
            if measured:
                from .application.host_session import measured_preflight

                probe = measured_preflight(
                    client,
                    path,
                    "--check" in flags,
                    flags["--purpose"],
                    int(flags["--total"]),
                    int(flags["--reserved"]),
                    Path(flags["--o200k-file"]),
                )
            else:
                probe = preflight(client, path, "--check" in flags)
            result = asyncio.run(asyncio.wait_for(probe, 20))
        except Exception:
            print("SESSION_UNAVAILABLE", file=sys.stderr)
            raise SystemExit(1) from None
        print(json.dumps(result))
        return
    if "--check" in flags or "--verify-save" in flags or host not in ("cursor", "claude-code", "claude-desktop"):
        usage()
    print(render_setup(cast(HostName, host)), end="")


def cmd_export() -> None:
    import argparse
    import tempfile

    from .config import load_config, truth_db_path
    from .pipeline.export_json import export_memories
    from .storage.truth_store import TruthStore

    parser = argparse.ArgumentParser(prog="strata-memory-mcp export", allow_abbrev=False)
    parser.add_argument("--user", required=True)
    parser.add_argument("--tenant")
    parser.add_argument("--session", default="")
    parser.add_argument("--include-archived", action="store_true")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int, default=500)
    parser.add_argument("--out")
    args = parser.parse_args(sys.argv[2:])
    if args.offset < 0 or not args.user.strip() or args.out == "":
        parser.error("Provide a user, a nonnegative offset and a valid output path")
    cfg = load_config()
    database = truth_db_path(Path(cfg.palace_path))
    out = Path(args.out) if args.out is not None else None
    if out is not None:
        if (
            out.is_symlink()
            or (out.exists() and not out.is_file())
            or out.resolve() in {Path(str(database.resolve()) + suffix) for suffix in ("", "-wal", "-shm", "-journal")}
        ):
            parser.error("Unsafe output target")
    store = TruthStore(database)
    payload = export_memories(
        store=store,
        user_id=args.user,
        tenant_id=args.tenant if args.tenant is not None else cfg.tenant_id or "",
        session_id=args.session,
        include_archived=args.include_archived,
        limit=args.limit,
        offset=args.offset,
    )
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    if out is None:
        print(text)
        return

    # Publish a complete private page, never create a partial plaintext export
    # under the final name or follow an existing link.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=out.parent, mode="w", encoding="utf-8", delete=False) as stream:
            temporary = Path(stream.name)
            os.fchmod(stream.fileno(), 0o600)
            stream.write(text + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, out)
        temporary = None
    except OSError:
        raise SystemExit("EXPORT_WRITE_FAILED") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    receipt = {key: payload[key] for key in ("count", "total", "remaining", "next_offset")}
    print(json.dumps(dict(status="ok", path=args.out, **receipt)))


_USAGE = (
    "Usage: strata-memory-mcp {setup|handoff|ingest|context|export|init|doctor|stats|"
    "consolidate|duplicates|value|digest|project|migrate|serve}"
)


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] in {"help", "--help", "-h"}:
        print(
            _USAGE + "\n"
            "       strata-memory-mcp        # start the MCP server\n"
            "The PyPI name is strata-memory-mcp. Do not run uvx strata-memory."
        )
        sys.exit(0 if len(sys.argv) > 1 else 1)
    cmd = sys.argv[1]
    if cmd == "ingest":
        from .ops.ingest import main as ingest

        ingest(sys.argv[2:])
        return
    if cmd == "handoff":
        from .ops.handoff import main as handoff

        handoff(sys.argv[2:])
        return
    handlers = {
        "init": cmd_init,
        "doctor": cmd_doctor,
        "stats": cmd_stats,
        "digest": cmd_digest,
        "value": cmd_value,
        "consolidate": cmd_consolidate,
        "duplicates": cmd_duplicates,
        "project": cmd_project,
        "migrate": cmd_migrate,
        "serve": cmd_serve,
        "setup": cmd_setup,
        "context": cmd_context,
        "export": cmd_export,
    }
    if cmd not in handlers:
        print(f"Unknown command: {cmd}")
        print(_USAGE)
        sys.exit(1)
    handlers[cmd]()


if __name__ == "__main__":
    main()
