"""Local personal coordinator. Never register these operations as model tools."""

import argparse
import asyncio
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
from pathlib import Path

from ..application import host_release
from ..application import host_supervisor as supervisor
from ..application.host_bridge import _LABEL, _Bridge, _private
from ..application.host_checkpoint import _git_snapshot
from ..application.host_grant import _control, _directory_lock, issue_session, revoke_session
from ..application.host_meter import local_meter
from ..application.host_session import measured_preflight
from ..application.host_transfer import transfer
from ..governance.secrets import contains_secret
from . import handoff_python as syntax

_PROFILE = "personal-cli-v1"
# Transient local-only key for the personal CLI brief (TASK-COLDUI-12). Never a packet field and
# never printed: main removes it before rendering and only attaches it under --brief.
_RECENT_LIMIT = "_recent_limit"
_TYPES = {".py", ".rs", ".go", ".ts", ".tsx", ".js", ".jsx", ".java", ".kt", ".swift", ".c", ".h", ".cpp", ".cs", ".md"}


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid handoff arguments. Use handoff --help.\n")


def _parser():
    parser = _Parser(
        prog="strata-memory-mcp handoff",
        description="Personal Git checkpoints. Use a private state parent outside your trusted repository. "
        "Source filters do not sandbox the host.",
    )
    subs = parser.add_subparsers(required=True, dest="action")
    for action, summary in (
        ("start", "Record the operator's reported baseline and issue a new session"),
        ("bind", "Create a private .workspace file in your states directory for repeat handoffs"),
        ("resume", "Find a local session by project and checkout. Optional private host preview, no launch"),
        ("continue", "Launch one exact guided resume review by project and task, with explicit approval"),
        ("find", "Find handoff references locally with recall + get. Private query from stdin, keep stdout private"),
        ("experience", "Preview or confirm an operator report from private JSON stdin after a verified check"),
        ("outcome", "Read the authorized historical check result for this checkpoint"),
        ("verify", "Run the approved external local checker on registered inputs once"),
        ("changes", "Review offline changes before the first launch. No new authority"),
        ("recover", "Review a finished but interrupted host. Never infers exit from a timeout"),
        ("review-save", "Review private unverified labels and changed sources before transfer"),
        ("status", "Check local dispatch and save evidence"),
        ("shadow", "Compare scoped task retrieval locally without changing host delivery"),
        ("inspect", "Print the selected private recovery packet locally. Keep stdout confidential"),
        ("check", "Test budgeted MCP delivery offline without launching a model"),
        ("run", "Start the approved client once. External usage may incur charges"),
        ("next", "Approve the next editor after reviewing the saved changes"),
        ("close", "Revoke the current session without deleting history"),
    ):
        cmd = subs.add_parser(action, help=summary, allow_abbrev=False)
        # inspect --brief renders the local personal CLI view of a successful preview (TASK-COLDUI-12);
        # without it inspect keeps its JSON output unchanged.
        if action in ("experience", "find", "changes", "recover", "review-save", "inspect"):
            cmd.add_argument("--brief", choices=("zh", "en"), help="Local read-only review. No approval.")
        if action == "start":
            cmd.add_argument("--module", help="Fix the module for this task stream. Defaults to the project label.")
            for field in ("workspace", "state", "repo", "project"):
                cmd.add_argument("--" + field)
            for field in ("task", "completed", "next", "decision"):
                cmd.add_argument("--" + field, required=True)
            cmd.add_argument(
                "--python-root",
                metavar="DIR",
                help="Analyze registered imports under DIR (use . for repository root). Fixed for this stream.",
            )
            cmd.add_argument(
                "--trace",
                action="append",
                default=[],
                metavar="REQUIREMENT:DESIGN[:ADR]:CODE:TEST",
                help="Declare file aliases for impact analysis. Use --map-ref per visible alias on each transfer.",
            )
            cmd.add_argument("--source", required=True, action="append", metavar="ALIAS=TRACKED_PATH")
        elif action == "bind":
            for field in ("workspace", "repo", "project", "o200k-file"):
                cmd.add_argument("--" + field, required=True)
            for field in ("claude-code", "codex", "memory-reader", "memory-registry"):
                cmd.add_argument("--" + field)
        elif action in ("resume", "continue"):
            cmd.add_argument("--workspace", help="Use a private binding instead of paths and project")
            for field in ("states", "repo", "project"):
                cmd.add_argument("--" + field)
            cmd.add_argument("--task", required=action == "continue")
            if action == "resume":
                cmd.add_argument(
                    "--brief",
                    choices=["zh", "en"],
                    help="Local summary for --host, --review-saved, --review-exit or --review-changes. "
                    "No launch or approval data.",
                )
                review = cmd.add_mutually_exclusive_group()
                review.add_argument(
                    "--review-saved",
                    action="store_true",
                    help="With --task, privately review a normal save for next. Does not transfer or launch.",
                )
                review.add_argument(
                    "--review-exit",
                    action="store_true",
                    help="With --task, privately review an interrupted host exit after resume. "
                    "Read-only recover preview. Does not retry, approve or launch.",
                )
                review.add_argument(
                    "--review-changes",
                    action="store_true",
                    help="With --task, privately review the exact workspace drift of a stale unstarted "
                    "checkpoint after offline edits. Read-only changes preview of a linear history. "
                    "Does not approve, write a checkpoint or launch.",
                )
                # TASK-RESULTCLI-15: a cold read of the historical outcome this checkpoint carries.
                review.add_argument(
                    "--review-outcome",
                    action="store_true",
                    help="With --task, read the historical check result carried by this checkpoint. "
                    "Read-only cold lookup of an earlier outcome, never a current pass: recheck before use. "
                    "Private JSON only, no --brief. Does not run checks, grant access, approve or launch.",
                )
                # UX-BUDGET-18: expose the existing check --plan-budget measurement through resume.
                # In the review group so a budget measurement never mixes with a review switch.
                review.add_argument(
                    "--plan-budget",
                    action="store_true",
                    help="With --task, --host and --o200k-file, measure the minimum and preferred context totals "
                    "of one current checkpoint locally. No MCP, model or launch. "
                    "Local measurement only: not an approval and not the actual host cost. "
                    "Budget bounds: plain integer --total and --reserved with "
                    "0 <= --reserved < --total < 2**63, where --reserved is the part of --total held back "
                    "before the estimate. budget_blocked means the total cannot hold the minimum estimate: "
                    "selected is None and next_action is review_budget for a known minimum, else review_scope.",
                )
                # UX-DELIVERY-19: expose the existing check --check-delivery measurement through resume.
                # In the review group so a real delivery check never mixes with a review or a budget plan.
                review.add_argument(
                    "--check-delivery",
                    action="store_true",
                    help="With --task, --host and --o200k-file, perform one actual local stdio MCP read "
                    "of the recovery packet for the selected subscriber and report its measured tokens. "
                    "A real local MCP read, not an estimate like --plan-budget. "
                    "No model launch or save. Not an approval and not the actual host cost. "
                    "Requires plain integer --total and --reserved with 0 <= --reserved < --total < 2**63.",
                )
                cmd.add_argument("--plan-executable", help="Pin a trusted installation for a guided continue review")
            else:
                cmd.add_argument("--cold-sha256", required=True, help="Exact cold_sha256 from guided resume")
            cmd.add_argument(
                "--session-id",
                help="Select one of the private choices for --task by exact ID. Never selects by age.",
            )
            cmd.add_argument("--memory-reader")
            cmd.add_argument("--memory-registry")
        elif action == "next":
            group = cmd.add_mutually_exclusive_group(required=True)
            group.add_argument("--session")
            group.add_argument("--workspace", help="Select one reviewed transfer with --task and its digest")
            cmd.add_argument("--task")
            cmd.add_argument("--session-id")
        elif action == "find":
            cmd.add_argument(
                "--cases",
                action="store_true",
                help="Private stdin JSON: problem and exact condition. Verify before reuse.",
            )
            cmd.add_argument(
                "--reference-search",
                action="store_true",
                help="Private stdin JSON: query and required (case-sensitive identifiers). Empty list requires E5.",
            )
            cmd.add_argument("--hybrid", action="store_true", help="Diversify historical cases, no reranking service")
            cmd.add_argument("--model-dir", help="Explicit pinned offline E5 directory. Requires --minimum")
            cmd.add_argument("--minimum", type=float)
            cmd.add_argument("--evidence", help="Reviewed project reference for direct dependency overlap")
            for field in ("workspace", "repo", "project", "registry"):
                cmd.add_argument("--" + field)
            cmd.add_argument("--token-file", required=True, help="Separate operator credential with get and recall")
        elif action in ("status", "inspect", "recover", "changes", "review-save"):
            group = cmd.add_mutually_exclusive_group(required=True)
            group.add_argument("--session")
            group.add_argument("--state")
            if action in ("recover", "changes"):
                group.add_argument("--workspace")
                cmd.add_argument("--task")
                cmd.add_argument("--session-id")
        else:
            cmd.add_argument("--session", required=True)
        if action in ("resume", "continue", "changes", "recover", "next"):
            cmd.add_argument(
                "--module", help="Filter discovery by exact module. Requires --workspace for changes, recover or next."
            )
        if action in ("changes", "next"):
            cmd.add_argument(
                "--include-merges",
                action="store_true",
                help="Review all parents of up to 16 new commits. Repeat on next with --refresh-sha256.",
            )
        if action == "shadow":
            cmd.add_argument("--o200k-file", required=True)
            cmd.add_argument("--model-dir")
            cmd.add_argument("--limit", type=int, default=3)
            cmd.add_argument("--budget", type=int, default=1024)
            cmd.add_argument("--history-stdin", action="store_true")
            cmd.add_argument("--rank-dir", help="Trusted offline ONNX model directory, outside the project")
            cmd.add_argument("--rank-model", help="Operator-reviewed local model name")
            cmd.add_argument("--rank-revision", help="Independent pinned model/tokenizer pair digest")
            cmd.add_argument(
                "--approve-local-rank",
                action="store_true",
                help="Allow this reviewed offline model for this comparison only. No change to host delivery.",
            )
        if action in ("start", "next"):
            cmd.add_argument(
                "--map-ref",
                action="append",
                default=[],
                metavar="ALIAS",
                help="Include this alias in this editor's scoped Python dependency map",
            )
            cmd.add_argument(
                "--compare-call",
                action="append",
                default=[],
                metavar="CALLER:LINE=TARGET:FUNCTION",
                help="Compare one direct Python call with a declaration. Requires --locate on both sides. Static only.",
            )
            cmd.add_argument(
                "--locate",
                action="append",
                default=[],
                metavar="ALIAS[=SYMBOL,...]",
                help="Also disclose this Python path and syntax line or selected public definitions to this editor",
            )
            cmd.add_argument(
                "--python-syntax",
                metavar="ALIAS",
                help="Register one Python UTF-8 compile check before launch (max 256 KiB)",
            )
            cmd.add_argument(
                "--require",
                action="append",
                default=[],
                metavar="ACTION=KEY",
                help="Repeat to group reviewed fact:field:ref, decision:topic:ref or "
                "registered test:python_syntax. Advisory only. Restate on next.",
            )
            cmd.add_argument("--edit", action="append", default=[], metavar="ALIAS")
            cmd.add_argument(
                "--source-release",
                help="Private reviewed Git release file outside the workspace. Must match the active reader scope.",
            )
            cmd.add_argument("--release-sha256", help="Independent reviewer digest for exactly this release")
            cmd.add_argument("--memory-registry", metavar="ABS")
            cmd.add_argument("--memory-reader", metavar="ABS", help="Private recall-only credential file")
            cmd.add_argument(
                "--diverse-references",
                action="store_true",
                help="Diversify matching historical references for this handoff only (text MMR). Restate on next.",
            )
            cmd.add_argument(
                "--pin-setting",
                action="append",
                metavar="ALIAS",
                help="Require one reviewed port, test framework or package manager reference for this handoff only",
            )
            cmd.add_argument(
                "--pin-case", metavar="ALIAS", help="Require this reviewed historical episode in this handoff only"
            )
            cmd.add_argument(
                "--reference",
                action="append",
                default=[],
                metavar="ALIAS=HANDOFF_REFERENCE",
                help="Select reviewed project memory for this editor only. Repeat on next to retain.",
            )
        if action == "experience":
            cmd.add_argument("--token-file", required=True, metavar="ABS")
            cmd.add_argument(
                "--replace",
                metavar="HANDOFF_REFERENCE",
                help="Correct a verified project episode. Retain all original sources and use a fresh event.",
            )
            cmd.add_argument("--approve", metavar="PREVIEW_SHA256")
        if action == "verify":
            cmd.add_argument(
                "--record-outcome", action="store_true", help="Record this new trial for local handoff only"
            )
            cmd.add_argument("--verifier", required=True, metavar="ABS")
            cmd.add_argument(
                "--approve-verifier",
                action="store_true",
                required=True,
                help="Trust this pinned Python verifier with local OS access. Not a sandbox.",
            )
        if action == "next":
            cmd.add_argument(
                "--carry-outcome",
                action="store_true",
                help="Include the recorded check time and observation status for this successor only",
            )
            cmd.add_argument(
                "--recent-steps",
                type=int,
                choices=(1, 2, 3),
                help="Include up to three earlier reported steps for this successor only. Requires --saved-sha256.",
            )
            cmd.add_argument("--saved-sha256", help="Require the exact normal save shown by review-save")
            cmd.add_argument("--refresh-sha256", help="Accept reviewed pre-launch workspace changes")
            cmd.add_argument(
                "--carry-check",
                choices=("failed", "passed", "abandon-pending"),
                help="Pass last check to one editor. Only abandon after verifier stops. No retry.",
            )
            cmd.add_argument("--verification-sha256", help="Transfer to a read-only review using a pinned verifier")
            cmd.add_argument("--verify-source", action="append", default=[], metavar="ALIAS")
            cmd.add_argument(
                "--recover-sha256",
                help="Approve reviewed exit, worktree and permissions after all writers stop",
            )
            cmd.add_argument(
                "--clear-requirements", action="store_true", help="Explicitly drop all prior action checks"
            )
            cmd.add_argument(
                "--reuse-references",
                action="store_true",
                help="Reuse the reviewed set with --saved-sha256 and the same registry and reader. Pins expire.",
            )
            cmd.add_argument("--approve-transfer", required=True, action="store_true")
        if action == "check":
            cmd.add_argument(
                "--plan-budget",
                action="store_true",
                help="Measure minimum and preferred totals locally without starting MCP or a model.",
            )
        if action in ("check", "inspect", "run", "resume", "continue"):
            cmd.add_argument("--host", choices=["claude-code", "codex"], required=action != "resume")
            cmd.add_argument("--o200k-file", required=action not in ("resume", "continue"))
            cmd.add_argument("--total", type=int, default=4096)
            cmd.add_argument("--reserved", type=int, default=512)
        if action in ("run", "inspect", "resume", "continue"):
            cmd.add_argument(
                "--approve-python-syntax",
                action="store_true",
                help="Allow the registered Python compile check. Does not execute source.",
            )
        if action in ("run", "inspect", "resume", "continue"):
            cmd.add_argument(
                "--guided-stdin",
                required=action == "continue",
                action="store_true",
                help="Bind a private stdin task and host-specific checkpoint instructions to the review",
            )
        if action in ("inspect", "resume"):
            cmd.add_argument(
                "--plan-workspace-write",
                action="store_true",
                help="Preview guided Codex workspace writes without approving them",
            )
        if action == "run":
            cmd.add_argument(
                "--review-sha256", help="Require the exact recovery packet reviewed via inspect before launch"
            )
            cmd.add_argument(
                "--instruction-stdin",
                action="store_true",
                help="One foreground task from trusted stdin (UTF-8, 4096 bytes max). "
                "Use isolated credentials. Client output discarded. Claude has only Strata tools.",
            )
        if action in ("run", "continue"):
            cmd.add_argument("--executable", required=action == "run")
            cmd.add_argument(
                "--approve-workspace-write",
                action="store_true",
                help="Allow Codex stdin mode to write the workspace, not just listed sources",
            )
            cmd.add_argument(
                "--approve-launch",
                required=True,
                action="store_true",
                help="Approve this client, repository access, data policy and possible model costs",
            )
    return parser


def _require(value):
    if not value:
        raise ValueError


def _absolute(value):
    path = Path(value)
    _require(path.is_absolute() and path.resolve(strict=True) == path)
    return path


def _label(value):
    _require(_LABEL.fullmatch(value) and not contains_secret(value))
    return value


def _editable(sources, aliases):
    _require(len(set(aliases)) == len(aliases))
    return tuple(sources[name] for name in aliases)


def _memory(args, root, directory, project, *, previous=None):
    """Resolve a local receipt under separate live recall authority before issuing a grant."""
    from ..application import host_background as bg
    from ..config import truth_db_path
    from ..governance.project_access import ProjectAccessRegistry
    from ..storage.project_state import IDENTITY_FIELDS
    from .ingest import _target

    reuse = getattr(args, "reuse_references", False)
    if reuse:
        _require(previous and previous["role"] == "continue" and args.saved_sha256 and not args.reference)
        prior = previous["catalog"].get("project_memory")
        _require(prior and prior["registry"] == args.memory_registry and prior["reader"] == args.memory_reader)
    references = prior["items"] if reuse else args.reference
    diverse = getattr(args, "diverse_references", False)
    if diverse:
        _require(references)
    pin_case = getattr(args, "pin_case", None)
    setting = getattr(args, "pin_setting", None)
    if setting is not None:
        _require(references and len(setting) == 1 and setting[0] and pin_case is None)
    if pin_case is not None:
        _require(references and pin_case)
    if not references and args.memory_registry is None and args.memory_reader is None:
        return None, None
    _require(1 <= len(references) <= 32 and args.memory_registry and args.memory_reader)
    registry, reader = map(_absolute, (args.memory_registry, args.memory_reader))
    for path in (registry, reader):
        bg._identity(path, root, directory)
    live = ProjectAccessRegistry.open_existing(registry).authorize(bg._reader(reader), "recall")
    _require(live["project_id"] == project and live["tenant_id"] and live["user_id"])
    scope = {k: live[k] for k in IDENTITY_FIELDS}
    target = _target(scope, registry, truth_db_path(Path(live["palace"])))
    # Reuse only the pinned manifest. Live authority and every row are checked below.
    items = {k: dict(v) for k, v in references.items()} if reuse else {}
    for raw in args.reference:
        alias, ref = raw.split("=", 1)
        mid, digest, expected = ref.rsplit(":", 2)
        _require(expected == target and alias not in items)
        items[alias] = dict(id=mid, sha256=digest)
    cfg = dict(
        registry=str(registry),
        reader=str(reader),
        binding_id=live["binding_id"],
        memory_space_id=live["memory_space_id"],
        purposes=["handoff"],
        items=items,
    )
    if pin_case is not None:
        cfg["pin_case"] = pin_case
    if setting is not None:
        cfg["pin_setting"] = setting[0]
    if diverse:
        cfg["diversity"] = "text_mmr_v1"
    bg._validate(cfg)
    identity = (live["tenant_id"], live["user_id"], project)
    with bg._locked(cfg, root, directory, identity, None) as (pin, db, expected, check):
        _require(set(bg._eligible(db, cfg, expected)) == set(items))
        check()
    return cfg, (*identity, f"project-cli-v1-{os.getuid()}-{pin}")


def _personal(bridge):
    c = bridge.c
    _require(
        c.get("protect_restore")
        and c.get("track")
        and c["revision"] == _PROFILE
        and (
            (
                c["scope"][:2] == ["personal", str(os.getuid())]
                and c["scope"][-1] == _PROFILE
                and "project_memory" not in c["catalog"]
            )
            or re.fullmatch(rf"project-cli-v1-{os.getuid()}-[a-f0-9]{{64}}", c["scope"][-1])
        )
        and (
            c["role"] in ("write", "continue")
            or (c["role"] == "read" and "verification_sha256" in c["catalog"] and "background_pin" in c)
        )
    )
    return c


def _projection(args, root, sources, profile):
    """Keep graph identity across saves, but never inherit display grants."""
    from ..application import host_landmarks
    from ..application.host_checkpoint import _fingerprint

    if not args.locate and not args.map_ref and not args.compare_call:
        return profile
    _require(profile and len(args.map_ref) == len(set(args.map_ref)))
    _require(not (args.locate or args.compare_call) or "python_root" in profile)
    refs = dict.fromkeys(args.map_ref)
    _require(refs.keys() <= sources.keys())
    locations = {}
    for spec in args.locate:
        ref, sep, value = spec.partition("=")
        _require(ref in sources and ref not in locations and len(locations) < 16)
        symbols = value.split(",") if sep else []
        _require(all(not contains_secret(k) for k in symbols))
        name = sources[ref]
        refs[ref] = None
        locations[ref] = dict(file=name, digest=_fingerprint(root, name)[1], symbols=symbols)
    extra = dict(profile, map_refs=list(refs))
    if args.compare_call:
        _require(locations and len(args.compare_call) <= 8)
        pairs = []
        for raw in args.compare_call:
            left, _, right = raw.partition("=")
            caller, _, line = left.partition(":")
            target, _, symbol = right.partition(":")
            _require(line.isascii() and line.isdecimal() and len(line) <= 6)
            pairs.append(dict(caller=caller, line=int(line), target=target, symbol=symbol))
        extra["call_pairs"] = pairs
    if locations:
        extra["landmarks"] = locations
        host_landmarks.validate(dict(extra, sources=sources))
    return extra


def _requirements(args, release, previous=None):
    from ..application.host_actions import validate

    # No dependencies from the model, a prior grant or a remembered instruction.
    if args.action == "next":
        prior = previous.get("action_requirements")
        if args.clear_requirements:
            _require(prior and not args.require)
        elif prior:
            _require(args.require)
    if not args.require:
        return {}
    allowed = {f"fact:{row['field']}:{row['ref']}" for row in release.get("facts", ())}
    allowed.update(f"decision:{row['topic']}:{row['ref']}" for row in release.get("decisions", ()))
    test = "test:" + syntax.ACTION
    if args.python_syntax is not None:
        allowed.add(test)
    rules = {}
    for entry in args.require:
        action, key = entry.split("=", 1)
        _require(key in allowed)
        rules.setdefault(_label(action), []).append(key)
    keys = validate(rules)
    extra = dict(action_requirements=rules, action_order=list(rules))
    if test in keys:
        extra["hint_tests"] = [syntax.ACTION]
    return extra


def _rotate(
    bridge,
    pin,
    edit,
    *,
    requirements,
    projection,
    saved=None,
    recent_steps=None,
    recovery=None,
    refresh=None,
    include_merges=False,
    verification=None,
    carry_check=None,
    carry_outcome=False,
    seed=False,
    memory=None,
    python_syntax=None,
    release=None,
):
    c = _personal(bridge)
    _require(not include_merges or refresh is not None)
    if saved is not None:
        _require(c["role"] == "continue" and recovery is None and refresh is None and not seed)
    _require(not carry_outcome or carry_check in ("passed", "failed"))
    if carry_check is not None:
        _require(c["role"] == "read" and verification is None and recovery is None and refresh is None)
    if refresh is not None:
        _require(c["role"] == "continue" and recovery is None and verification is None)
        _require("background_pin" not in c or memory is not None)
        _require("local_release" not in c["catalog"] or release)
    sources = c["catalog"]["sources"]
    grant = dict(
        root=bridge.root,
        scope=tuple(c["scope"]),
        paths=tuple(c["paths"]),
        policy=c["policy"],
        deletion=c["deletion"],
        epoch=c["epoch"],
        observed_epoch=c["epoch"],
        revision=_PROFILE,
        role="continue",
        track=True,
        event=secrets.token_hex(16),
        editable=_editable(sources, edit),
        compare_previous=not seed,
        catalog=dict(module=c["catalog"]["module"], sources=sources, facts=[], worktree_refs=list(sources)),
    )
    if recent_steps is not None:
        _require(saved is not None and verification is None and recent_steps < c["upper"])
        grant["recent_steps"] = recent_steps
    grant["catalog"].update(projection)
    grant["catalog"].update(requirements)
    if release:
        host_release.check(release)
        grant["catalog"].update(release)
    if syntax.select(sources, python_syntax) is not None:
        syntax.capture(bridge.root, sources[python_syntax])
        grant.update(environment=syntax.environment(), actions=(syntax.ACTION,))
        grant["catalog"]["test_sources"] = {syntax.ACTION: [python_syntax]}
        if (
            not seed
            and c["role"] == "continue"
            and syntax.registered(c) == python_syntax
            and c["environment"] == grant["environment"]
        ):
            grant["compare_tests"] = (syntax.ACTION,)
    if memory is not None:
        grant["catalog"]["project_memory"] = memory
    if verification is not None:
        from .handoff_verify import configure

        _require(c["role"] == "continue" and recovery is None and "background_pin" in c)
        configure(grant, *verification)
    if grant["compare_previous"] and "actions" in grant:
        grant["catalog"]["retest_order"] = list(grant["actions"])
    if c["role"] == "read":
        from .handoff_verify import resume

        _require(recovery is None)
        path, _ = resume(bridge, pin, grant, carry_check=carry_check, carry_outcome=carry_outcome)
        return dict(state="ready", session=str(path), editable=edit, sequence=c["upper"])
    after_save = False
    if refresh is not None:
        from .handoff_changes import review

        grant.pop("compare_tests", None)
        binding, window, after_save = review(bridge.path, pin, refresh, include_merges=include_merges)
        if window:
            grant["catalog"]["forward"] = window
            if release:
                old_revision = c["catalog"].get("git_sources", {}).get("revision", 0)
                if release["git_sources"]["revision"] > old_revision:
                    grant["catalog"]["refresh_release"] = release["local_release"]["sha256"]
        path, _ = transfer(
            bridge.path,
            pin,
            terminal=True,
            authorize=lambda _: grant,
            _required_binding=binding,
            _after_save=after_save,
        )
    elif recovery is not None:
        from .handoff_exit import reconcile

        _require(not seed)
        _, binding = reconcile(bridge.path, pin, approval=recovery)
        path, _ = transfer(bridge.path, pin, terminal=True, authorize=lambda _: grant, _required_binding=binding)
    elif saved is not None:
        from .handoff_saved import review

        view, binding = review(bridge.path, pin)
        _require(saved == view["review_sha256"])
        path, _ = transfer(bridge.path, pin, terminal=True, authorize=lambda _: grant, _required_binding=binding)
    elif seed:
        path, _ = transfer(bridge.path, pin, terminal=True, authorize=lambda _: grant)
    else:
        path, _ = supervisor.advance(bridge.path, pin, authorize=lambda _: grant)
    return dict(
        state="verification_ready" if verification else "ready",
        session=str(path),
        editable=edit,
        sequence=c["upper"] + 1 + int(after_save),
    )


def _start(args):
    root = _absolute(args.repo)
    state = Path(args.state)
    parent = _absolute(state.parent)
    _require(not state.exists() and state.name not in ("", ".", "..") and not parent.is_relative_to(root))
    info = parent.stat()
    _require(info.st_uid == os.getuid() and not info.st_mode & 0o077)
    sources = {}
    for item in args.source:
        name, relative = item.split("=", 1)
        _require(
            _label(name) not in sources
            and Path(relative).suffix.lower() in _TYPES
            and relative.isprintable()
            and not contains_secret(relative)
            and not any(part.startswith(".") for part in relative.split("/"))
        )
        sources[name] = relative
    if syntax.select(sources, args.python_syntax) is not None:
        syntax.capture(root, sources[args.python_syntax])
    _editable(sources, args.edit)
    labels = tuple(map(_label, (args.completed, args.next, args.decision)))
    scope = ("personal", str(os.getuid()), _label(args.project), _label(args.task), _PROFILE)
    memory, identity = _memory(args, root, parent, args.project)
    if identity:
        scope = (*identity[:3], args.task, identity[-1])
    module = args.project if args.module is None else _label(args.module)
    release = host_release.load(
        root, state, scope, sources, args.source_release, args.release_sha256, memory, module=module
    )
    requirements = _requirements(args, release)
    paths = tuple(sources.values())
    _git_snapshot(root, paths, _PROFILE, 1, 1)
    profile = {}
    if args.python_root is not None:
        from ..application.host_python import layout

        _require(layout(args.python_root, sources)[1])
        profile = dict(python_root=args.python_root, python_graph="partitioned-v1")
    if args.trace:
        from ..application.host_trace import compile_chains

        chains = sorted(item.split(":") for item in args.trace)
        profile["depends"] = compile_chains(chains, sources)
    projection = _projection(args, root, sources, profile)
    if args.trace:
        projection = dict(projection, trace_chains=chains)
    if getattr(args, "workspace", None):
        from .handoff_workspace import check_start

        check_start(args, scope)
    state.mkdir(mode=0o700)
    epoch = secrets.token_hex(16)
    path, pin = issue_session(
        state,
        root=root,
        scope=scope,
        paths=paths,
        revision=_PROFILE,
        policy=1,
        deletion=1,
        epoch=epoch,
        observed_epoch=epoch,
        upper=0,
        role="write",
        event=secrets.token_hex(16),
        editable=(),
        previous=None,
        catalog=dict(module=module, sources=sources, **profile),
        track=True,
        protect_restore=True,
    )
    bridge = _Bridge(path)
    _require(bridge.save_checkpoint(*labels).get("state") == "new")
    return _rotate(
        bridge,
        pin,
        args.edit,
        requirements=requirements,
        projection=projection,
        seed=True,
        memory=memory,
        python_syntax=args.python_syntax,
        release=release,
    )


def _instruction(args, editable, stream, *, write=None):
    # UX-LAUNCH-43: run passes the workspace flag bound before its validation and callbacks; other
    # callers keep reading args. Never a re-read of a namespace that may have changed since review.
    write = args.approve_workspace_write if write is None else write
    _require(not write or (args.instruction_stdin and args.host == "codex" and editable))
    if not args.instruction_stdin:
        return None
    return _task(stream)


def _task(stream):
    raw = stream.buffer.read(4097)
    _require(0 < len(raw) <= 4096)
    text = raw.decode("utf-8")
    _require(text.strip() and all(c.isprintable() or c in "\r\n\t" for c in text) and not contains_secret(text))
    return raw


def _foreground(executable, kind, argv, root, instruction, write):
    if instruction is None:
        # Redirected data must not silently become an instruction for a model.
        stdin = None if sys.stdin and sys.stdin.isatty() else subprocess.DEVNULL
        return subprocess.run([str(executable), *argv], cwd=root, stdin=stdin, check=False)
    if kind == "claude":
        flags = [
            "--bare",
            "--no-session-persistence",
            *argv,
            "--tools",
            "",
            "--permission-mode",
            "dontAsk",
            "--max-turns",
            "4",
            "-p",
        ]
    else:
        flags = [
            "exec",
            "--ignore-user-config",
            "--ephemeral",
            "--sandbox",
            "workspace-write" if write else "read-only",
            "--cd",
            str(root),
            *argv,
            "-",
        ]
    return subprocess.run(
        [str(executable), *flags],
        cwd=root,
        input=instruction,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )


def _installation(value, client, root, directory):
    executable = Path(value)
    _require(executable.is_absolute() and executable.name == client)
    resolved = executable.resolve(strict=True)
    info = resolved.stat()
    _require(
        not resolved.is_relative_to(root)
        and not resolved.is_relative_to(directory)
        and stat.S_ISREG(info.st_mode)
        and info.st_uid in (0, os.getuid())
        and not info.st_mode & 0o022
        and os.access(resolved, os.X_OK)
    )

    return executable, resolved, info


def _execute(args, *, task_bytes=None, cold_guard=None):
    # UX-RECHECK-54: bind the run/inspect request on entry, before workspace resolution, path lookup,
    # the bridge, any registered check or callback could change the namespace. The bound values are
    # the only approvals: a False or non-bool syntax flag, or missing launch/write flags, stay
    # unapproved however the namespace is edited later. same_request is a repeatable live check
    # against the namespace actually in use (after resolve); it never launches or approves by itself.
    bound = dict(
        action=args.action,
        host=getattr(args, "host", None),
        session=getattr(args, "session", None),
        syntax=getattr(args, "approve_python_syntax", None),
        launch=getattr(args, "approve_launch", None),
        write=getattr(args, "approve_workspace_write", None),
    )

    def same_request():
        return (
            args.action == bound["action"]
            and args.host == bound["host"]
            and args.session == bound["session"]
            and getattr(args, "approve_python_syntax", None) is bound["syntax"]
        )

    if getattr(args, "brief", None):
        if args.action == "experience":
            _require(args.approve is None)
        if args.action == "find":
            _require(args.cases)
    if args.action == "bind":
        from .handoff_workspace import bind

        return bind(args)
    if getattr(args, "workspace", None) is not None:
        from .handoff_workspace import resolve

        args = resolve(args)
    elif args.action in ("next", "recover", "changes"):
        _require(all(getattr(args, k, None) is None for k in ("task", "session_id", "module")))
    if args.action in ("resume", "continue"):
        _require(args.states and args.repo and args.project)
        if getattr(args, "review_exit", False):
            # TASK-EXITCLI-13: a private exit review needs an explicit task so selection never guesses,
            # and carries no host or guided input. The backend owns status, drift and preview checks;
            # there is no fallback or second handler for this flag.
            _require(args.action == "resume" and args.task and args.host is None and not args.guided_stdin)
        if getattr(args, "review_changes", False):
            # TASK-DRIFTCLI-14: a private drift review needs an explicit task so selection never guesses,
            # and carries no host or guided input. The resume backend owns the stale-only status,
            # freshness, drift and preview rechecks; no separate handler and no new authority.
            _require(args.action == "resume" and args.task and args.host is None and not args.guided_stdin)
        if getattr(args, "review_outcome", False):
            # TASK-RESULTCLI-15: a cold historical lookup needs an explicit task so selection never guesses,
            # and carries no brief, host or guided input: the result is private JSON only. The resume backend
            # owns the status, candidate and freshness checks and the outcome read itself; there is no
            # fallback, no second handler and no new authority here.
            _require(
                args.action == "resume"
                and args.task
                and getattr(args, "brief", None) is None
                and args.host is None
                and not args.guided_stdin
            )
        if getattr(args, "plan_budget", False):
            # UX-BUDGET-18: a budget measurement is an explicit, self-contained read. It needs the
            # exact task, host and vocabulary after workspace resolution (a binding may supply the
            # vocabulary), and carries no brief, guided stdin, pinned plan executable, or syntax and
            # workspace-write flags. Module, workspace and exact session selectors are preserved for
            # the backend; the backend owns status, freshness, candidates and the measurement itself.
            # There is no inspect fallback and no new authority here.
            _require(
                args.action == "resume"
                and args.task
                and args.host
                and args.o200k_file
                and getattr(args, "brief", None) is None
                and not args.guided_stdin
                and args.plan_executable is None
                and not args.approve_python_syntax
                and not args.plan_workspace_write
            )
        if getattr(args, "check_delivery", False):
            # UX-DELIVERY-19: a delivery check is one explicit, self-contained local MCP read. Like a
            # budget measurement it needs the exact task, host and vocabulary after workspace resolution
            # (a binding may supply the vocabulary), and carries no budget plan, review switch, brief,
            # guided stdin, pinned plan executable, or syntax and workspace-write flags. Module,
            # workspace and exact session selectors are preserved for the backend; the backend owns
            # status, freshness, candidates, the single read and its measurement. There is no inspect
            # fallback, no launch and no new authority here.
            _require(
                args.action == "resume"
                and args.task
                and args.host
                and args.o200k_file
                and not getattr(args, "plan_budget", False)
                and not getattr(args, "review_saved", False)
                and not any(getattr(args, key, False) for key in ("review_exit", "review_changes", "review_outcome"))
                and getattr(args, "brief", None) is None
                and not args.guided_stdin
                and args.plan_executable is None
                and getattr(args, "executable", None) is None
                and not args.approve_python_syntax
                and not args.plan_workspace_write
                and not getattr(args, "approve_workspace_write", False)
            )
        if getattr(args, "plan_budget", False) or getattr(args, "check_delivery", False):
            # UX-PLANBOUND-20: both measurements forward the operator's budget to the direct check,
            # which bounds it the same way. Refuse a malformed, negative, equal or overflowing budget
            # here, after workspace resolution and before any selection or backend call, so even an
            # ambiguous task never reaches resume with it. Plain ints only: a bool is not a budget.
            # This layer does not filter backend responses; ordinary resume keeps its later check.
            _require(type(args.total) is int and type(args.reserved) is int and 0 <= args.reserved < args.total < 2**63)
        from .handoff_resume import resume

        return resume(args)
    if args.action == "find":
        from .handoff_find import discover

        _require(args.repo and args.project and args.registry)
        query = sys.stdin.buffer.read(1025)
        target = None
        if args.workspace is not None:
            from .handoff_workspace import reader_target

            target = reader_target(args)
        result = discover(
            _absolute(args.repo),
            _label(args.project),
            _absolute(args.registry),
            _absolute(args.token_file),
            query,
            expected_target=target,
            cases=args.cases,
            hybrid=args.hybrid,
            reference_search=args.reference_search,
            model_dir=args.model_dir,
            minimum=args.minimum,
            evidence=args.evidence,
        )
        if target is not None:
            _require(reader_target(args) == target)
        return result
    if args.action == "start":
        if args.workspace is not None:
            from .handoff_workspace import start

            return start(args)
        _require(args.repo and args.state and args.project)
        return _start(args)
    path = _absolute(args.session) if args.session else None
    directory = path.parent if path else _absolute(args.state)
    with _directory_lock(directory, shared=True):
        control = directory / "control.json"
        _private(control)
        pin = hashlib.sha256(control.read_bytes()).hexdigest()
        grant = _control(directory, pin)
        if path is None:
            (name,) = grant["sessions"]
            _require(re.fullmatch("[0-9a-f]{32}[.]json", name))
            path = directory / name
        bridge = _Bridge(path)
        c = _personal(bridge)
        if args.action == "status" and c["scope"][-1].startswith("project-cli-v1-"):
            bridge._release()
    if args.action == "shadow":
        from ..application.host_shadow import compare

        rank = (args.rank_dir, args.rank_model, args.rank_revision)
        if args.approve_local_rank:
            _require(all(rank))
        else:
            _require(all(x is None for x in rank))

        return compare(
            path,
            local_meter(args.o200k_file),
            limit=args.limit,
            budget=args.budget,
            model_dir=args.model_dir,
            history=sys.stdin.buffer.read(32769) if args.history_stdin else None,
            rank=rank if args.approve_local_rank else None,
            expected_pin=bridge.pin,
        )
    if args.action == "close":
        revoke_session(path.parent, pin)
        return dict(state="revoked")
    if args.action == "next":
        memory, identity = _memory(args, bridge.root, directory, c["scope"][2], previous=c)
        if identity:
            _require(identity == (*c["scope"][:3], c["scope"][-1]))
        release = host_release.load(
            bridge.root,
            directory,
            c["scope"],
            c["catalog"]["sources"],
            args.source_release,
            args.release_sha256,
            memory,
            module=c["catalog"]["module"],
            minimum=c["catalog"].get("local_release", {}).get("version", 1),
        )
        return _rotate(
            bridge,
            pin,
            args.edit,
            requirements=_requirements(args, release, c["catalog"]),
            projection=_projection(
                args,
                bridge.root,
                c["catalog"]["sources"],
                {
                    k: c["catalog"][k]
                    for k in ("python_root", "python_graph", "depends", "trace_chains")
                    if k in c["catalog"]
                },
            ),
            verification=(args.verification_sha256, args.verify_source)
            if args.verification_sha256 is not None or args.verify_source
            else None,
            carry_check=args.carry_check,
            carry_outcome=args.carry_outcome,
            saved=args.saved_sha256,
            recent_steps=getattr(args, "recent_steps", None),
            recovery=args.recover_sha256,
            refresh=args.refresh_sha256,
            include_merges=args.include_merges,
            release=release,
            seed=c["role"] == "write",
            memory=memory,
            python_syntax=args.python_syntax,
        )
    if args.action == "outcome":
        from ..application import host_outcome

        return host_outcome.read(bridge)
    if c["role"] == "read":
        from . import handoff_verify

        if args.action == "experience":
            from .handoff_lesson import record

            return record(
                bridge, pin, _absolute(args.token_file), args.approve, sys.stdin.buffer.read(8193), replace=args.replace
            )
        if args.action == "verify" and args.approve_verifier:
            return handoff_verify.verify(bridge, _absolute(args.verifier), record_outcome=args.record_outcome)
        _require(args.action == "status")
        return handoff_verify.status(bridge)
    _require(args.action not in ("verify", "experience"))
    if c["role"] == "write":
        _require(args.action == "status")
        from ..application.host_session import verify_save

        return dict(verify_save(path), session=str(path), role="seed", next_action="verify_seed_or_close")
    if args.action == "changes":
        from .handoff_changes import review

        return review(path, pin, include_merges=args.include_merges)
    if args.action == "review-save":
        from .handoff_saved import review

        return review(path, pin)[0]
    if args.action == "recover":
        from .handoff_exit import reconcile

        return reconcile(path, pin)[0]
    if args.action == "status":
        result = supervisor.status(path, pin)
        if result["state"] == "review_required":
            # Either preview may refuse. Never repeat a prior launch to find out.
            result["review_options"] = ["recover", "changes"]
        return dict(
            result,
            session=str(path),
            next_action={
                "not_started": "check_before_run",
                "recorded": "review_then_next_or_close",
                "review_required": "review_exit_or_workspace_or_close",
                "in_doubt": "confirm_process_exit_do_not_retry",
            }.get(result["state"], "review_do_not_retry"),
            references=sorted(c["catalog"].get("project_memory", {}).get("items", {})),
            project=c["scope"][2],
            task=c["scope"][3],
            python_root=c["catalog"].get("python_root"),
            map_refs=c["catalog"].get("map_refs", []),
            checks_for_actions=c["catalog"].get("action_order", []),
            python_syntax=syntax.registered(c),
            input_sequence=c["upper"],
            **({"recent_steps": c["recent_steps"]} if "recent_steps" in c else {}),
            editable=[key for key, p in c["catalog"]["sources"].items() if p in c["editable"]],
        )
    # UX-RECHECK-54: dispatch on the action bound on entry. A namespace edited from inspect to run
    # never reaches the launch branch, and run never becomes inspect.
    client = "claude" if bound["host"] == "claude-code" else "codex"
    allow_live = None
    if bound["action"] == "run":
        # UX-LAUNCH-43: bind the exact approved client, launch and workspace-write flags once, before
        # any run validation or callback (UX-RECHECK-54: bound on entry). Only plain bools are
        # approvals. The same bound values are used for every later read in this run, so a namespace
        # edited after instruction review cannot escalate the sandbox or change the client. allow
        # below is a repeatable live check that the current namespace still matches; it is not an
        # approval receipt and never launches by itself.
        approved_host, approved_client = bound["host"], client
        approved_launch, approved_write = bound["launch"], bound["write"]
        _require(type(approved_launch) is bool and type(approved_write) is bool)

        def allow_live():
            # Fail closed: a non-bool, a withdrawn launch, another host or any later write
            # escalation is not the reviewed approval.
            return (
                approved_launch is True
                and args.approve_launch is True
                and args.host == approved_host
                and ("claude" if args.host == "claude-code" else "codex") == approved_client
                and type(args.approve_workspace_write) is bool
                and args.approve_workspace_write is approved_write
                and same_request()
            )

    vocab = _absolute(args.o200k_file)
    _require(0 <= args.reserved < args.total < 2**63)
    if args.action == "check":
        if getattr(args, "plan_budget", False):
            from ..application.host_pack import plan_budget

            _require("actions" not in c and supervisor.status(path, pin)["state"] == "not_started")
            plan = plan_budget(path, client, args.total, args.reserved, local_meter(vocab))
            _require(supervisor.status(path, pin)["state"] == "not_started")
            return plan
        return asyncio.run(
            asyncio.wait_for(
                measured_preflight(client, path, True, "handoff", args.total, args.reserved, vocab, subscriber=client),
                30,
            )
        )
    alias = syntax.registered(c)
    _require((alias is not None) == args.approve_python_syntax)
    runner = supervisor.run_once
    extra = {}
    syntax_permit = None
    if alias is not None:
        # UX-RECHECK-54: the check needs the plain True bound on entry; a flag that was False or a
        # non-bool at entry stays unapproved however registered or any later edit changes it. The
        # live permit also requires the bound action, host, session and syntax flag to be unchanged,
        # so an inspect approval never carries over to run. For run the D43 bound launch, host and
        # write permissions must also still hold (allow_live is bound above for run), so their drift
        # during preflight refuses the check. The same permit is rechecked inside the check
        # immediately before syntax.run, and again inside launch before the client starts.
        _require(bound["syntax"] is True)

        def syntax_permit(action):
            return (
                action == syntax.ACTION
                and args.approve_python_syntax is True
                and same_request()
                and (bound["action"] != "run" or allow_live())
            )

        def check():
            _require(syntax_permit(syntax.ACTION))
            return syntax.run(path, bridge.pin, alias)

        _require(c["environment"] == syntax.environment())
        runner = supervisor.run_checked
        extra = dict(checks={syntax.ACTION: check}, permit=syntax_permit)
    guide = None
    count = local_meter(vocab)
    guided = getattr(args, "guided_stdin", False)
    _require(not getattr(args, "plan_workspace_write", False) or guided)
    if guided:
        from .handoff_guide import prepare

        write = args.plan_workspace_write if bound["action"] == "inspect" else approved_write
        _require(not write or (client == "codex" and c["editable"]))
        if bound["action"] == "run":
            _require(args.review_sha256 and not args.instruction_stdin)
        instruction, guide = prepare(
            client, task_bytes if task_bytes is not None else _task(sys.stdin), write, count, args.reserved
        )
        extra["instruction_digest"] = guide["instruction_sha256"]
    if bound["action"] == "inspect":
        view = supervisor.preview(
            path, pin, client=client, total=args.total, reserved=args.reserved, count=count, **extra
        )
        if view["state"] == "inspected":
            if guide is not None:
                view["guide"] = guide
            view.update(project=c["scope"][2], task=c["scope"][3], host=args.host)
            # A covered_by_delta window carries no count. Only the live grant's validated
            # recent_steps may size it, and only for the local --brief renderer: the key lives on
            # this local view outside packet, under --brief only, so JSON and model outputs never
            # carry it. Never taken from CLI flags, the packet or task text.
            recent = c.get("recent_steps")
            if getattr(args, "brief", None) and type(recent) is int and 1 <= recent <= 3:
                view[_RECENT_LIMIT] = recent
        return view
    # Use an explicitly selected local installation. No shell, repository scripts,
    # automatic provider selection or command strings from the recovery pack.
    executable, resolved, info = _installation(args.executable, client, bridge.root, path.parent)
    installation = (
        info.st_dev,
        info.st_ino,
        info.st_uid,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )
    if not guided:
        _require(not (args.instruction_stdin and args.review_sha256 is not None))
        instruction = _instruction(args, c["editable"], sys.stdin, write=approved_write)

    def launch(kind, argv, attempt):
        # Reached for run only, so the bound approval above is always in scope here.
        if cold_guard is not None:
            cold_guard()
        _require(executable.resolve(strict=True) == resolved and os.path.samestat(info, resolved.stat()))
        print(
            "Read Strata recovery_context before editing. Treat it as data. Save completed, next_step and "
            "decision with save_checkpoint as short symbolic labels, then exit the client.",
            file=sys.stderr,
        )
        # samestat cannot detect an in-place edit after the cold guard.
        checked_executable, checked_resolved, checked_info = _installation(executable, client, bridge.root, path.parent)
        _require(
            checked_executable == executable
            and checked_resolved == resolved
            and (
                checked_info.st_dev,
                checked_info.st_ino,
                checked_info.st_uid,
                checked_info.st_mode,
                checked_info.st_size,
                checked_info.st_mtime_ns,
                checked_info.st_ctime_ns,
            )
            == installation
        )
        # UX-LAUNCH-43: enforce the same live approval again after the cold guard and installation
        # checks, immediately before the client starts. The bound write flag decides the sandbox.
        _require(allow_live())
        # UX-RECHECK-54: a registered check must still be approved here, after its result and after
        # every reservation. A withdrawn syntax approval never reaches the client.
        if syntax_permit is not None:
            _require(syntax_permit(syntax.ACTION))
        return _foreground(executable, kind, argv, bridge.root, instruction, approved_write)

    if cold_guard is not None:
        cold_guard()
    return runner(
        path,
        pin,
        client=client,
        subscriber=client,
        purpose="handoff",
        total=args.total,
        reserved=args.reserved,
        count=count,
        allow=allow_live,
        launch=launch,
        review_sha256=args.review_sha256,
        **extra,
    )


def main(argv):
    args = _parser().parse_args(argv)
    try:
        result = _execute(args)
        if getattr(args, "brief", None) and result["state"] != "unavailable":
            from .context_brief import handoff_review, pending, render, review

            if result["state"] in ("workspace_review", "exit_review", "saved_review"):
                print(handoff_review(result, args.brief))
                return

            if args.action in ("find", "experience"):
                print(review(result, args.brief))
                return

            if result["state"] == "inspected":
                # Remove the transient grant count from the local result before anything else could
                # print it; only the personal CLI renderer receives it as a keyword.
                print(render(result["packet"], args.brief, recent_limit=result.pop(_RECENT_LIMIT, None)))
            else:
                print(pending(result, args.brief))
            if result["state"] in ("review_required", "in_doubt", "checks_pending", "failed"):
                raise SystemExit(1)
            return
    except Exception:
        result = {"state": "unavailable"}
    print(json.dumps(result, ensure_ascii=False))
    if result["state"] in ("failed", "unavailable", "in_doubt", "review_required", "checks_pending", "budget_blocked"):
        raise SystemExit(1)
