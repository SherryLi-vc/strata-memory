"""Generate per-process MCP arguments from an explicitly granted host session."""

import json
import sys

from .host_bridge import _Bridge
from .host_checkpoint import provenance


def _refresh_event(c):
    from .host_checkpoint import _hash

    return _hash(["post-save-v1", c["event"]])


def _confirmed(bridge, *, after_save=False):
    """Caller holds the host directory lock. The binding never leaves the controller."""
    from contextlib import closing

    from .host_bridge import _LABEL
    from .host_checkpoint import _hash, _Journal
    from .host_index import load_index

    c = bridge.c
    if c["role"] not in ("write", "continue"):
        raise ValueError
    seq = c["upper"] + 1 + int(after_save)
    event = _refresh_event(c) if after_save else c["event"]
    # The journal outgrows the 64 KiB per-grant JSON limit. Use the
    # database file checks and never create a store for receipt reads.
    with closing(bridge._open(read_only=True)) as db:
        journal = _Journal(db, bridge.scope)
        rows = journal._rows()
        if len(rows) != seq or rows[-1][:2] != (seq, _hash(event)):
            raise ValueError
        point = journal.resume(seq, bridge._current)
        if point.state != "current" or point.report not in ("reported", "reconciled"):
            raise ValueError
        if after_save:
            # This is a separate controller event. It never confirms a model save.
            if (
                c["role"] != "continue"
                or not c.get("track")
                or seq < 3
                or rows[-2][:2] != (seq - 1, _hash(c["event"]))
                or json.loads(rows[-2][3])[2] != "reported"
                or point.report != "reconciled"
                or point.step != "workspace_changed:inspect:unknown"
            ):
                raise ValueError
        labels = point.step.split(":")
        if len(labels) != 3 or not all(map(_LABEL.fullmatch, labels)):
            raise ValueError
        index = None
        if c.get("track"):
            index, _ = load_index(db, journal.scope, seq, c["catalog"], tuple(c["paths"]))
        if after_save:
            prior, _ = load_index(db, journal.scope, seq - 1, c["catalog"], tuple(c["paths"]))
            index = ["post-save-v1", prior, index]
        if journal._rows() != rows or tuple(json.loads(rows[-1][3])[0]) != bridge._current():
            raise ValueError
        receipt = {"state": "recorded", "sequence": seq, "grade": "reported", **provenance(point.report)}
        return receipt, _hash([bridge.path.name, bridge.pin, rows, index])


def verify_save(config):
    """Confirm this grant's event from a new read-only connection, never the CLI exit status."""
    import sqlite3
    from pathlib import Path

    from .host_grant import _directory_lock

    path = Path(config).absolute()
    try:
        with _directory_lock(path.parent, shared=True):
            return _confirmed(_Bridge(path))[0]
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError, AttributeError):
        return {"state": "unavailable"}


def session_args(client, config):
    return _arguments(client, *_launch(_Bridge(config)))


def budgeted_session(client, config, purpose, total, reserved, count):
    """Have a trusted local tokenizer select one exact payload before startup."""
    args, tools, _, remaining = _measured(config, purpose, total, reserved, count)
    return _arguments(client, args, tools), remaining


def _measured(config, purpose, total, reserved, count, subscriber=None):
    import hashlib

    from .host_pack import compose

    bridge = _Bridge(config)
    payload, remaining = compose(bridge.path, purpose, total, reserved, count, _subscriber=subscriber)
    bridge._current()
    args = _stdio("strata_memory.application.host_pack_server", bridge)
    args.extend([purpose, hashlib.sha256(payload).hexdigest()])
    if subscriber is not None:
        args.append(subscriber)
    tools = ["recovery_context"]
    if bridge.c["role"] == "continue":
        tools.append("save_checkpoint")
    return args, tools, payload, remaining


def compare_handoff(config, *, previous, total, reserved, count):
    """Compare current approved requirements without persisting or launching anything."""
    try:
        import hashlib
        import re
        import threading

        from . import host_pack
        from .host_checkpoint import _hash

        # These digests are untrusted comparison hints, not evidence. Snapshot the
        # exact plain mapping so tokenizer callbacks cannot change the review basis.
        if previous is None:
            before = prior = None
        else:
            if (
                type(previous) is not dict
                or previous.keys() != {"goal", "constraint"}
                or any(
                    type(previous.get(field)) is not str
                    or re.fullmatch(r"[0-9a-f]{64}", previous[field], flags=re.ASCII) is None
                    for field in ("goal", "constraint")
                )
            ):
                raise ValueError
            before = dict(previous)
            prior = [before["goal"], before["constraint"]]

        bridge = _Bridge(config)
        if bridge.c["role"] not in ("read", "continue") or "local_release" not in bridge.c.get("catalog", {}):
            raise ValueError
        payload, remaining = host_pack.compose_required(
            config,
            required_fields=("goal", "constraint"),
            total=total,
            reserved=reserved,
            count=count,
            cancel=threading.Event(),
        )
        if previous != before or type(payload) is not bytes or type(remaining) is not int:
            raise ValueError
        if not 0 <= remaining < total - reserved:
            raise ValueError

        # Reconstruct the selected canonical variant through a freshly pinned
        # reader. The final independent report check also rechecks Git/release.
        fresh = _Bridge(config, bridge.pin)
        report = host_pack._collect(fresh, "handoff")
        if not host_pack._required_coverage(
            payload, ("goal", "constraint"), report["project"]["head"], fresh.c["catalog"]["git_sources"]["revision"]
        ):
            raise ValueError
        if not any(candidate == payload for candidate in host_pack._variants(fresh, "handoff", report)):
            raise ValueError
        host_pack._revalidate(fresh, "handoff", report)

        envelope = json.loads(payload)
        fields = {}
        for field in ("goal", "constraint"):
            sections = []
            for item in envelope["blocks"][field]["items"]:
                citation = item["citation"]
                section = citation["section_sha256"]
                if (
                    citation["verification"] != "git_line_match"
                    or citation["commit"] != report["project"]["head"]
                    or type(section) is not str
                    or re.fullmatch(r"[0-9a-f]{64}", section, flags=re.ASCII) is None
                ):
                    raise ValueError
                # Sorting ignores line/order moves; the list retains duplicates.
                sections.append(section)
            fields[field] = _hash(["requirements-v1", field, sorted(sections)])

        if previous != before:
            raise ValueError
        changed = [] if prior is None else sorted(field for field in fields if fields[field] != before[field])
        payload_sha256 = hashlib.sha256(payload).hexdigest()
        args = _stdio("strata_memory.application.host_pack_server", fresh)
        args.extend(["handoff", payload_sha256])
        tools = ["recovery_context"]
        if fresh.c["role"] == "continue":
            tools.append("save_checkpoint")
        review = _hash(["handover-v1", fresh.pin, prior, payload_sha256, total, reserved, remaining])
        return dict(
            payload=payload,
            fields=fields,
            changed=changed,
            review=review,
            tools=tools,
            remaining=remaining,
            args=args,
        )
    except Exception:
        raise ValueError("HANDOVER_UNAVAILABLE") from None


def _stdio(module, bridge):
    return [
        "-i",
        "PATH=/usr/bin:/bin",
        "LANG=en_US.UTF-8",
        sys.executable,
        "-I",
        "-B",
        "-m",
        module,
        str(bridge.path),
        bridge.pin,
    ]


def _launch(bridge):
    bridge._current()
    args = _stdio("strata_memory.application.host_bridge", bridge)
    tools = []
    if bridge.c["role"] == "inspect":
        tools.append("project_context")
    if bridge.c["role"] in ("read", "continue"):
        tools.append("resume_checkpoint")
    if bridge.c["role"] in ("write", "continue"):
        tools.append("save_checkpoint")
    return args, tools


def _arguments(client, args, tools):
    if client == "claude":
        spec = {"mcpServers": {"strata": {"command": "/usr/bin/env", "args": args}}}
        return [
            "--strict-mcp-config",
            "--mcp-config",
            json.dumps(spec),
            "--allowedTools",
            ",".join("mcp__strata__" + tool for tool in tools),
        ]
    if client == "codex":
        options = [
            'mcp_servers.strata.command="/usr/bin/env"',
            "mcp_servers.strata.args=" + json.dumps(args, ensure_ascii=False),
            "mcp_servers.strata.required=true",
            "mcp_servers.strata.enabled_tools=" + json.dumps(tools),
        ]
        options.extend("mcp_servers.strata.tools." + tool + '.approval_mode="approve"' for tool in tools)
        return [arg for opt in options for arg in ("-c", opt)]
    raise ValueError("UNKNOWN_CLIENT")


async def preflight(client, config, check):
    """Probe the pinned stdio server without launching an agent or saving work."""
    import os

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    bridge = _Bridge(config)
    args, tools = _launch(bridge)
    options = _arguments(client, args, tools)
    params = StdioServerParameters(command="/usr/bin/env", args=args)
    state = "write_only"
    with open(os.devnull, "w") as sink:
        async with stdio_client(params, errlog=sink) as (rx, tx), ClientSession(rx, tx) as session:
            await session.initialize()
            listed = await session.list_tools()
            if listed.nextCursor or sorted(tool.name for tool in listed.tools) != sorted(tools):
                raise ValueError("TOOL_MISMATCH")
            for name in tools:
                if name == "save_checkpoint":
                    continue
                reply = await session.call_tool(name, {})
                if reply.isError:
                    raise ValueError("UNAVAILABLE")
                state = json.loads(reply.content[0].text)["state"]
                allowed = {"inspect": ("read_only",), "read": ("current", "recheck"), "continue": ("current",)}
                if state not in allowed[bridge.c["role"]]:
                    raise ValueError("UNAVAILABLE")
    bridge._current()
    if check:
        return dict(client=client, state=state, tools=tools)
    return options


if __name__ == "__main__":
    try:
        print(json.dumps(session_args(*sys.argv[1:])))
    except (ValueError, TypeError, KeyError, OSError):
        raise SystemExit("UNAVAILABLE") from None


async def measured_preflight(client, config, check, purpose, total, reserved, vocab, *, subscriber=None):
    """Verify the actual one-text MCP response without starting either model."""
    import os

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from .host_meter import local_meter

    count = local_meter(vocab)
    from .host_sync import subscriber_key

    args, tools, payload, left = _measured(config, purpose, total, reserved, count, subscriber_key(subscriber))
    params = StdioServerParameters(command="/usr/bin/env", args=args)
    with open(os.devnull, "w") as sink:
        async with stdio_client(params, errlog=sink) as (rx, tx), ClientSession(rx, tx) as session:
            await session.initialize()
            listed = await session.list_tools()
            if listed.nextCursor or sorted(t.name for t in listed.tools) != sorted(tools):
                raise ValueError("TOOL_MISMATCH")
            result = await session.call_tool("recovery_context", {})
            if (
                result.isError
                or len(result.content) != 1
                or result.structuredContent is not None
                or result.content[0].type != "text"
                or result.content[0].text.encode() != payload
                or count(payload) + reserved + left != total
            ):
                raise ValueError("PACK_UNAVAILABLE")
    if check:
        return dict(
            client=client,
            state="measured",
            purpose=purpose,
            tools=tools,
            meter="o200k_base",
            tokens=total - reserved - left,
            remaining=left,
        )
    return _arguments(client, args, tools)
