"""Personal local intake from a trusted transcript export. No exposed model tools."""

import argparse
import asyncio
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path

from ..application.host_background import _reader
from ..application.ingest import _hash, _require, confirm, preview
from ..application.project_memory import ProjectMemoryService
from ..config import truth_db_path
from ..governance.project_access import ProjectAccessRegistry


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid arguments. Use ingest --help.\n")


def _file(path):
    _require(path.is_absolute() and path.resolve(strict=True) == path)
    st = path.stat()
    _require(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and st.st_nlink == 1 and not st.st_mode & 0o022)
    return str(path), st.st_dev, st.st_ino


def _target(scope, registry, database):
    return _hash(["handoff-target-v1", scope, _file(registry), _file(database)])


def _unique(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def _reject(_):
    raise ValueError


def _selector_settings(path, *, allow_disabled=False):
    """Only the local LLM subset. This file grants neither egress nor approval."""
    from ..governance.secrets import contains_secret
    from ..intelligence.configuration import parse_settings

    identity = _file(path)
    parent = path.parent.stat()
    _require(parent.st_uid == os.getuid() and not parent.st_mode & 0o077)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        _require(
            stat.S_ISREG(st.st_mode)
            and stat.S_IMODE(st.st_mode) == 0o600
            and st.st_nlink == 1
            and st.st_uid == os.getuid()
            and (st.st_dev, st.st_ino) == identity[1:]
            and 0 < st.st_size <= 8192
        )
        raw = os.read(fd, 8193)
        _require(len(raw) == st.st_size and os.fstat(fd).st_ctime_ns == st.st_ctime_ns and _file(path) == identity)
    finally:
        os.close(fd)
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_reject)
    _require(type(data) is dict and data.keys() == {"schema_version", "config_revision", "llm"})
    parsed = parse_settings(data)
    _require(parsed.valid and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", parsed.settings.config_revision))
    fields = data["llm"]
    if allow_disabled and fields.keys() == {"enabled"} and fields["enabled"] is False:
        return None
    _require(
        {"enabled", "provider", "model", "timeout_ms"}
        <= fields.keys()
        <= {"enabled", "provider", "model", "timeout_ms", "mode", "max_inflight"}
    )
    route = parsed.settings.llm
    cfg = route.capability
    _require(
        (cfg.enabled or allow_disabled)
        and cfg.provider == "local-report-selector"
        and route.max_inflight == 1
        and route.timeout_ms <= 30000
    )
    _require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./:-]{0,127}", cfg.model) and not contains_secret(cfg.model))
    if not cfg.enabled:
        return None
    return cfg.model, route.timeout_ms, (identity, st.st_ctime_ns, hashlib.sha256(raw).digest())


async def _run(args, raw, *, input_pin=None):
    _require(0 < len(raw) <= 1048576)
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_reject)
    _file(args.registry)
    _file(args.token_file)
    token = _reader(args.token_file)
    if input_pin is not None:
        _require(input_pin == (_file(args.registry), _file(args.token_file), token))
    options = [getattr(args, key, None) for key in ("witness", "archive", "series")]
    brief = getattr(args, "brief", False)
    if brief:
        _require(args.approve is None and getattr(args, "replace", None) is None and all(x is None for x in options))
    recovery_writer = None
    if any(x is not None for x in options):
        from .source_loss import RecoveryWriter

        _require(all(options))
        recovery_writer = RecoveryWriter(*options)
    service = ProjectMemoryService(ProjectAccessRegistry.open_existing(args.registry), recovery_writer=recovery_writer)
    binding = service.registry.authorize(token, "remember")
    database = truth_db_path(Path(binding["palace"]))
    _file(database)

    topic = getattr(args, "engineering_topic", None)
    replacing = getattr(args, "replace", None) is not None
    selection = {}
    socket = getattr(args, "selector_socket", None)
    model = getattr(args, "selector_model", None)
    approved = getattr(args, "approve_local_selection", False)
    settings_path = getattr(args, "selector_settings", None)
    if approved or socket is not None or model is not None or settings_path is not None:
        from ..application.ingest import _guard, _scope
        from ..intelligence.providers.local_reports import local_selector

        _require(approved is True and socket and args.approve is None and not replacing)
        if settings_path is not None:
            _require(model is None)
            model, timeout, pin = _selector_settings(settings_path)
        _require(model and token not in model)
        files = (_file(args.registry), _file(database))

        def authorized():
            if settings_path is not None and _selector_settings(settings_path)[2] != pin:
                return False
            if _reader(args.token_file) != token or files != (_file(args.registry), _file(database)):
                return False
            with _guard(service, token) as (live, store, _):
                return _scope(live) == _scope(binding) and store.db_path == database

        selection = local_selector(socket, model, authorize=authorized)
        if settings_path is not None:
            selection["timeout_ms"] = timeout
    action = "replacement" if replacing else "pending"

    def fingerprint(row):
        # An exact replay can only return the existing memory, never create a second row.
        _require(row["status"] in (action, "recorded") and _reader(args.token_file) == token)
        return _hash(
            [
                "replacement-review-v1" if replacing else "intake-review-v1",
                hashlib.sha256(raw).hexdigest(),
                _file(args.registry),
                _file(database),
                dict(row, status=action),
            ]
        )

    if replacing:
        from ..application.ingest_change import confirm_change, preview_change

        mid, sha, expected = args.replace.rsplit(":", 2)
        _require(_target(data["scope"], args.registry, database) == expected)
        items = [preview_change(service, token, data, mid, sha, engineering_topic=topic)]
        apply = confirm_change
    else:
        items = await preview(service, token, data, engineering_topic=topic, brief=brief, **selection)
        apply = confirm
    if selection:
        _require(authorized())
    if brief:
        _require(_reader(args.token_file) == token)
        return items
    if args.approve is None:
        return {
            "candidates": [dict(row, approval=fingerprint(row) if row["status"] == action else None) for row in items]
        }
    (row,) = [r for r in items if r["status"] in (action, "recorded") and fingerprint(r) == args.approve]
    target = _target(data["scope"], args.registry, database)
    saved = await apply(
        service, token, data, row, engineering_topic=topic, approve=lambda current: fingerprint(current) == args.approve
    )
    digest = hashlib.sha256(row["claim"].encode()).hexdigest()
    return dict(saved, handoff_reference=f"{saved['memory_id']}:{digest}:{target}")


class IntakeInbox:
    """Single-user transient human review inbox over application.ingest.review_cards.

    Trusted in-process local SDK; never a model tool. An instance keeps only the digest
    of the opened transcript, each pending review hash mapped to a digest of its complete
    card, and one instance revision. It never retains a credential, a provider, a
    registry, the transcript or any claim or source text, and it never edits a quote or
    approves anything by itself. A review hash alone authorizes nothing: confirm needs
    the identical transcript, a live pending hash and exactly one caller approval that
    returns literal True for the exact reviewed five-field card, left unmodified.
    """

    _FIELDS = frozenset(("message_id", "claim", "source", "status", "review"))
    _HEX = re.compile(r"[0-9a-f]{64}")
    _CARD = "inbox-card-v1"

    def __init__(self):
        self._revision = 0
        self._digest = None
        self._pending = None

    def _clear(self):
        """Invalidate every earlier open, including one still awaiting its cards."""
        self._revision += 1
        self._digest = self._pending = None
        return self._revision

    def withdraw(self):
        """Drop every draft. A committed write is not a draft and stays."""
        self._clear()
        return dict(state="withdrawn")

    async def open(self, service, token, transcript, *, registry=None, config=None):
        """Late lookup application.ingest.review_cards with identical arguments."""
        from ..application import ingest as application

        revision = self._clear()
        try:
            cards = await getattr(application, "review_cards")(
                service, token, transcript, registry=registry, config=config
            )
            # A withdraw or a newer open while awaiting discards this result.
            if self._revision != revision:
                return dict(state="unavailable")
            cards = self._validated(cards, transcript)
            self._digest = _hash(transcript)
            # Digests only: no claim, source or other card text stays in this instance.
            self._pending = {card["review"]: _hash([self._CARD, card]) for card in cards if card["status"] == "pending"}
            return dict(state="preview", cards=cards)
        except Exception:
            return dict(state="unavailable")

    def _validated(self, cards, transcript):
        """Strict shapes; every card bound to its ORIGINAL user message as _extract locates it."""
        _require(type(cards) is list and len(cards) <= 64)
        cid = transcript["conversation_id"]
        _require(type(cid) is str)
        users = {}
        for msg in transcript["messages"]:
            if type(msg) is dict and msg.get("role") == "user":
                users[msg["id"]] = msg
        result, seen, hashes = [], set(), set()
        for card in cards:
            # Exactly five plain string keys; a subclass or any other key is not a card.
            _require(type(card) is dict and all(type(k) is str for k in card) and set(card) == self._FIELDS)
            _require(all(type(card[k]) is str and card[k] for k in ("message_id", "claim", "source")))
            _require(type(card["status"]) is str and card["status"] in ("pending", "conflict"))
            if card["status"] == "pending":
                _require(type(card["review"]) is str and self._HEX.fullmatch(card["review"]))
                # One review hash identifies one card; two pending cards never share it.
                _require(card["review"] not in hashes)
                hashes.add(card["review"])
            else:
                _require(card["review"] is None)
            mid = card["message_id"]
            _require(mid in users and mid not in seen)
            seen.add(mid)
            msg = users[mid]
            text = msg["text"]
            # Same locator as _extract: conversation/message@at:user:0-len:hash(message).
            _require(type(text) is str and card["claim"] == text)
            _require(card["source"] == f"{cid}/{mid}@{msg['at']}:user:0-{len(text)}:{_hash(msg)}")
            result.append(dict(card))
        return result

    async def confirm(self, service, token, transcript, review, *, approve):
        """One-shot confirmation of one reviewed card through application.ingest.confirm_card."""
        from ..application import ingest as application

        try:
            _require(type(review) is str and self._pending is not None and review in self._pending)
            _require(self._digest == _hash(transcript))
            revision, digest, expected = self._revision, self._digest, self._pending[review]
            # Consumed before the first await: the same hash, a reentrant or a repeated
            # confirmation finds no live draft.
            self._digest = self._pending = None
            calls, verdict = [], False

            def guarded(current):
                nonlocal verdict
                # Every refused or declined callback ends this confirmation: the lookup
                # never gets a later True. Exactly one callback for this generation,
                # holding exactly the reviewed five plain fields. A full internal row,
                # a missing review or an extra field is never a card.
                verdict = False
                if calls or self._revision != revision or type(current) is not dict:
                    return False
                if not all(type(k) is str for k in current) or set(current) != self._FIELDS:
                    return False
                if not all(type(v) is str for v in current.values()):
                    return False
                if current["status"] != "pending" or current["review"] != review:
                    return False
                # Identity by digest only; this instance holds no claim or source text.
                if _hash([self._CARD, current]) != expected:
                    return False
                calls.append(None)
                supplied, unchanged = dict(current), dict(current)
                decision = approve(supplied)
                # Withdrawal or replacement in the callback, a decision that is not the
                # literal True, or an edit to the reviewed card: the lookup never gets True.
                if self._revision != revision:
                    return False
                if decision is not True or supplied != unchanged:
                    return False
                verdict = True
                return True

            saved = await getattr(application, "confirm_card")(service, token, transcript, review, approve=guarded)
            # Exactly one affirmative callback, the same transcript and generation, and an
            # upstream that honoured the callback; anything else is never reported as saved.
            _require(len(calls) == 1 and verdict and self._revision == revision)
            _require(_hash(transcript) == digest)
            _require(type(saved) is dict and set(saved) == {"memory_id"})
            _require(type(saved["memory_id"]) is str and saved["memory_id"])
            return dict(state="saved", memory_id=saved["memory_id"])
        except Exception:
            return dict(state="unavailable")


async def _probe(settings, socket):
    from ..intelligence.providers.local_reports import local_selector

    selected = _selector_settings(settings, allow_disabled=True) if settings is not None else None
    if selected is None:
        return dict(status="disabled", tested=False)
    if socket is None:
        return dict(status="configured", tested=False)
    model, timeout, pin = selected
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout / 1000

    def current():
        return _selector_settings(settings)[2] == pin and loop.time() < deadline

    route = local_selector(socket, model, authorize=current)
    result = route["registry"].resolve("llm", route["config"], allow_external=False)
    _require(result.status == "ready" and current())
    # Never forward stdin or ask the local model for an approval or a fact.
    payload = dict(
        task="select_durable_reports_v1", choices=[dict(id="probe", text="This project uses pytest for tests.")]
    )
    async with asyncio.timeout_at(deadline):
        await result.provider.generate_structured(payload)
    _require(current())
    return dict(status="schema_verified", tested=True)


def _check_selector(argv):
    parser = _Parser(
        prog="strata-memory-mcp ingest check-selector",
        allow_abbrev=False,
        epilog=(
            "Example private JSON (directory 0700, file 0600): "
            '{"schema_version":1,"config_revision":"demo","llm":{"enabled":true,'
            '"provider":"local-report-selector","model":"example","timeout_ms":3000}}'
        ),
        description="Check private LLM settings without reading project data or stdin. No service call by default.",
    )
    parser.add_argument("--selector-settings", type=Path, help="Absolute path to private local selector settings")
    parser.add_argument(
        "--selector-socket", type=Path, help="Trusted offline Unix socket for an optional synthetic request"
    )
    parser.add_argument(
        "--approve-local-selection", action="store_true", help="Approve one local zero-cost schema probe"
    )
    options = [flag.partition("=")[0] for flag in argv if flag.startswith("--")]
    if len(set(options)) != len(options):
        parser.error("duplicate option")
    args = parser.parse_args(argv)
    if (args.selector_socket is not None) != args.approve_local_selection or (
        args.approve_local_selection and args.selector_settings is None
    ):
        parser.error("invalid combination")
    try:
        result = asyncio.run(_probe(args.selector_settings, args.selector_socket))
    except Exception:
        print('{"status":"unavailable"}')
        raise SystemExit(1) from None
    print(json.dumps(result))


def _capture(argv):
    from ..governance.capture import change

    parser = _Parser(
        prog="strata-memory-mcp ingest capture",
        allow_abbrev=False,
        description="Trusted local operator. Control transcript intake only. Keep the private policy directory intact.",
    )
    parser.add_argument("action", choices=("status", "pause", "resume"))
    parser.add_argument("--registry", required=True, type=Path)
    parser.add_argument("--binding-id", required=True)
    parser.add_argument("--expected-revision", help="Required for resume. Use the current paused revision.")
    args = parser.parse_args(argv)
    try:
        _file(args.registry)
        registry = ProjectAccessRegistry.open_existing(args.registry)
        result = change(registry, args.binding_id, args.action, expected=args.expected_revision)
    except Exception:
        print('{"status":"unavailable"}')
        raise SystemExit(1) from None
    print(json.dumps(result))


def main(argv):
    if argv and argv[0] == "capture":
        return _capture(argv[1:])
    if argv and argv[0] == "check-selector":
        return _check_selector(argv[1:])
    parser = _Parser(
        prog="strata-memory-mcp ingest",
        allow_abbrev=False,
        epilog="See ingest capture --help for pause/resume or ingest check-selector --help for local diagnostics.",
        description="Read trusted conversation JSON on stdin. Preview only by default. Protect candidate output.",
    )
    parser.add_argument("--registry", required=True, type=Path)
    parser.add_argument("--token-file", required=True, type=Path)
    parser.add_argument(
        "--approve", metavar="SHA256", help="Confirm one reviewed message against identical input bytes"
    )
    parser.add_argument(
        "--replace",
        metavar="OLD_HANDOFF_REFERENCE",
        help="Review a newer report for the same setting. Requires get, remember and forget.",
    )
    parser.add_argument(
        "--engineering-topic",
        metavar="SLUG",
        help="Review user-reported engineering observations on one issue. No official decisions or automatic writes.",
    )
    parser.add_argument(
        "--selector-socket",
        type=Path,
        help="Preview only. Trusted offline Unix socket. One in-flight request per private service directory.",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--selector-model", help="Exact local model ID")
    group.add_argument(
        "--selector-settings",
        type=Path,
        help="Private LLM settings JSON. Requires a socket and explicit local approval.",
    )
    parser.add_argument(
        "--approve-local-selection",
        action="store_true",
        help="Confirm local-only zero-cost screening of candidate texts. Omit selector flags when confirming a memory.",
    )
    parser.add_argument(
        "--brief",
        action="store_true",
        help="Preview up to three quoted reports and list conflicts. No writes or approvals.",
    )
    parser.add_argument("--witness", type=Path)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--series", help="Enrolled local project only. Requires --witness and --archive.")
    args = parser.parse_args(argv)
    try:
        from ..governance.capture import before_input

        pin = (_file(args.registry), _file(args.token_file), _reader(args.token_file))
        with before_input(ProjectAccessRegistry.open_existing(args.registry), pin[2]):
            result = asyncio.run(_run(args, sys.stdin.buffer.read(1048577), input_pin=pin))
    except Exception:
        print('{"status":"unavailable"}')
        raise SystemExit(1) from None
    print(json.dumps(result, ensure_ascii=False))
