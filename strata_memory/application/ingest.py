"""Trusted local transcript intake. Never expose the approval callback to model tools."""

import asyncio
import hashlib
import json
import re
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path

from ..algorithms import contracts
from ..config import truth_db_path
from ..governance import capture
from ..governance.quality_kernel import QualityKernel
from ..governance.secrets import contains_secret
from ..intelligence import report_brief
from ..intelligence.contracts import Capability, CapabilityConfig
from ..intelligence.decision_health import ProviderCall
from ..storage import project_state
from . import engineering_report
from .project_memory import _remember_args

_ID = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_VERSION = "conversation-v1"
# Only whole, affirmative user statements. A selector never supplies prose to commit.
_RULES = (
    ("reply_language", r"(?:I prefer (English|Chinese|Japanese) replies|我希望用(中文|英文|日文)回复)"),
    ("editor", r"(?:I prefer (Vim|Neovim|VS Code|Emacs) as my editor|我偏好的编辑器是 *(Vim|Neovim|VS Code|Emacs))"),
    (
        "test_runner",
        r"(?:This project uses (pytest|unittest|Jest|Vitest) for tests|"
        r"本项目使用 *(pytest|unittest|Jest|Vitest) *进行测试)",
    ),
    (
        "package_manager",
        r"(?:This project uses (npm|pnpm|yarn|uv|poetry) for dependencies|"
        r"本项目使用 *(npm|pnpm|yarn|uv|poetry) *管理依赖)",
    ),
    ("api_port", r"(?:The project API listens on port |本项目的 API 端口是 *)([1-9][0-9]{0,4})"),
)
_LANG = {"中文": "chinese", "英文": "english", "日文": "japanese"}
# Ingest memory types mapped onto the MIR candidate kinds. Anything else fails closed.
_MIR_KIND = {"user_preference": "preference", "episodic_event": "episode"}


def _require(ok):
    if not ok:
        raise ValueError("INGEST_UNAVAILABLE")


def _hash(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _keys(obj, expected):
    _require(type(obj) is dict and all(type(k) is str for k in obj) and set(obj) == set(expected))


def _scope(binding):
    return {k: binding[k] for k in project_state.IDENTITY_FIELDS}


def _match(text):
    for slot, pattern in _RULES:
        match = re.fullmatch(pattern + r"[.。]?", text, re.I | re.ASCII)
        if match:
            value = next(x for x in match.groups() if x).lower()
            if slot == "api_port" and int(value) > 65535:
                return None
            return slot, _LANG.get(value, value)
    return None


def _extract(transcript, binding, token, engineering_topic=None):
    topic = engineering_report.slot(engineering_topic, token) if engineering_topic is not None else None
    _keys(transcript, ("scope", "conversation_id", "messages"))
    scope = transcript["scope"]
    _keys(scope, project_state.IDENTITY_FIELDS)
    _require(all(type(v) is str for v in scope.values()) and scope == _scope(binding))
    cid = transcript["conversation_id"]
    _require(type(cid) is str and _ID.fullmatch(cid))
    messages = transcript["messages"]
    _require(type(messages) is list and 1 <= len(messages) <= 64)
    seen = set()
    rows = []
    for msg in messages:
        _keys(msg, ("id", "at", "role", "text"))
        _require(
            all(type(v) is str and len(v) <= 4000 and not contains_secret(v) and token not in v for v in msg.values())
        )
        mid, at, text = msg["id"], msg["at"], msg["text"]
        _require(_ID.fullmatch(mid) and mid not in seen and msg["role"] in ("user", "assistant", "system", "tool"))
        seen.add(mid)
        _require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", at))
        try:
            datetime.fromisoformat(at)
        except ValueError:
            raise ValueError("INGEST_UNAVAILABLE") from None
        _require(text and len(text.encode()) <= 8000)
        if msg["role"] != "user":
            continue
        matched = _match(text)
        if topic:
            matched = None if matched else engineering_report.match(text, topic)
        if not matched:
            continue
        slot, value = matched
        kind = "user_preference" if slot in ("reply_language", "editor") else "episodic_event"
        key = _hash([_VERSION, scope, cid, mid])
        ref = f"{cid}/{mid}@{at}:user:0-{len(text)}:{_hash(msg)}"
        rows.append(
            dict(
                **({"capture_revision": binding["capture_revision"]} if binding.get("capture_revision") else {}),
                extractor=engineering_report.VERSION if topic else _VERSION,
                scope_digest=_hash(scope),
                message_id=mid,
                role="user",
                at=at,
                start=0,
                end=len(text),
                source=ref,
                key=key,
                claim=text,
                memory_type=kind,
                evidence="user_reported",
                slot=slot,
                value=value,
            )
        )
    _require(not contains_secret(cid) and token not in cid)
    return rows


def _prepare(item):
    return _remember_args(
        dict(
            idempotency_key=item["key"],
            memory_type=item["memory_type"],
            fact_claim=item["claim"],
            confidence_score=0.75,
            reason=f"{_VERSION}:{item['slot']}:{item['value']}",
            source=dict(kind="conversation", ref=item["source"]),
        )
    )


def _classify(store, binding, rows):
    result = []
    seen = set()
    for item in rows:
        slot, value = item["slot"], item["value"]
        key, digest, _, _ = _prepare(item)
        prior = project_state.lookup_request(store, binding["binding_id"], key)
        if prior:
            old = store.get_by_id(prior["memory_id"])
            state = (
                "recorded"
                if (
                    prior["state"] == "committed"
                    and prior["payload_digest"] == digest
                    and old
                    and old["status"] == "active"
                    and not old["valid_to"]
                    and not old["superseded_by"]
                    and old["fact_claim"] == item["claim"]
                )
                else "retired"
            )
        elif any(other["slot"] == slot and other["value"] != value for other in rows):
            state = "conflict"
        else:
            prefix = f"{_VERSION}:{slot}:"
            with store._conn() as db:
                existing = {
                    r[0]
                    for r in db.execute(
                        """SELECT a.reason FROM memory_annotations a JOIN memories m ON m.id=a.memory_id
                    WHERE m.tenant_id=? AND m.user_id=? AND m.status='active' AND m.valid_to IS NULL
                    AND substr(a.reason,1,?)=?""",
                        (binding["tenant_id"], binding["user_id"], len(prefix), prefix),
                    )
                }
            if existing - {prefix + value}:
                state = "conflict"
            elif (
                existing
                or slot in seen
                or store.find_by_hash(
                    binding["tenant_id"], binding["user_id"], QualityKernel.content_hash(item["claim"])
                )
            ):
                state = "duplicate"
            else:
                state = "pending"
        seen.add(slot)
        result.append(dict(item, status=state))
    return result


@contextmanager
def _guard(service, token, *, replacing=False, key=None):
    existing = service.registry.authorize(token, "remember")
    rights = {"remember", "get", "forget"} if replacing else {"remember", "get"}
    _require(rights <= set(existing["allowed_ops"]))
    epoch = capture.revision(existing)
    path = truth_db_path(Path(existing["palace"]))
    _require(path.is_file() and path.resolve(strict=True) == path)
    binding, store, settings = service._context(token, "remember")
    _require(store.db_path == path)
    registry = service.registry
    with registry._conn() as auth:
        auth.execute("BEGIN IMMEDIATE")

        def verify():
            live = registry._credential(auth, token)
            _require(capture.revision(live) == epoch)
            _require(all(live[k] == binding[k] for k in (*project_state.IDENTITY_FIELDS, "palace")))
            _require(rights <= set(json.loads(live["allowed_ops"])) & set(json.loads(live["credential_ops"])))

        verify()
        protection = service._protect(binding, store, key=key) if key is not None else nullcontext()
        with protection, store.transaction():
            project_state.verify_identity(store, binding)
            yield dict(binding, capture_revision=epoch), store, settings
            verify()


async def preview(
    service, token, transcript, *, registry=None, config=None, timeout_ms=3000, engineering_topic=None, brief=False
):
    """Return located reports, never writing memories or calling external providers."""

    def snapshot():
        with _guard(service, token) as (binding, store, _):
            return _classify(store, binding, _extract(transcript, binding, token, engineering_topic))

    _require(type(brief) is bool)
    original = snapshot()
    if registry is None and config is None:
        return report_brief.render(original) if brief else original
    _require(registry is not None and type(config) is CapabilityConfig and config.enabled and not config.endpoint)
    _require(type(timeout_ms) is int and 0 < timeout_ms <= 30000)
    # Keep the complete conflict set for the human. No model sees retired,
    # already persisted, duplicated or disputed reports.
    choices = [dict(id=r["message_id"], text=r["claim"]) for r in original if r["status"] == "pending"]
    if brief:
        for i, item in enumerate(choices):
            item["id"] = f"s{i}"
        if not choices:
            return report_brief.render(original)
    if not choices:
        return [r for r in original if r["status"] == "conflict"]
    allowed = {c["id"] for c in choices}
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_ms / 1000
    call = healthy = None
    try:
        gate = registry._llm_health
        ticket, reason = gate.enter(config.provider, time.monotonic())
        _require(reason is None)
        call = ProviderCall(gate, ticket)
        llm = registry.resolve(Capability.LLM, config, allow_external=False)
        if llm.reason_code in ("INITIALIZATION_FAILED", "INVALID_PROVIDER"):
            healthy = False
        _require(llm.status == "ready")
        # A lazy factory may block or coincide with a local write. Release
        # both database locks before awaiting the cooperative local provider.
        invoked = False

        async def invoke():
            nonlocal invoked
            _require(loop.time() < deadline and snapshot() == original and loop.time() < deadline)
            invoked = True
            return await llm.provider.generate_structured(
                dict(task=report_brief.TASK if brief else "select_durable_reports_v1", choices=choices)
            )

        try:
            output = await call.run(invoke, deadline - loop.time())
            _require(loop.time() < deadline)
            if brief:
                picks = report_brief.validate(output, allowed)
            else:
                _keys(output, ("selected",))
                ids = output["selected"]
                _require(
                    type(ids) is list and len(ids) <= len(allowed) and all(type(x) is str and x in allowed for x in ids)
                )
                chosen = set(ids)
                _require(len(chosen) == len(ids))
        except Exception:
            if invoked:
                healthy = False
            raise
        healthy = True
    except Exception:
        raise ValueError("SELECTION_UNAVAILABLE") from None
    finally:
        if call is not None:
            call.release(healthy, time.monotonic)
    _require(snapshot() == original and loop.time() < deadline)
    if brief:
        return report_brief.render(original, picks)
    return [r for r in original if r["status"] == "conflict" or r["message_id"] in chosen]


async def preview_mir(service, token, transcript):
    """Return pending user reports as portable MIR bytes for the authorized conversation flow.

    Local Python API only: not a model tool, not an approval. Inside one existing
    _guard lock, _extract and _classify run directly; no provider is resolved and
    nothing is awaited while locked. Each pending row yields exactly
    dict(message_id, source, mir=<bytes>) in transcript order. The bytes are an
    untrusted structural preview and must never be passed to confirm. Guard
    failures propagate exactly as preview; serializer absence or failure fails
    closed with INGEST_UNAVAILABLE and no partial result.
    """

    def snapshot():
        with _guard(service, token) as (binding, store, _):
            rows = _classify(store, binding, _extract(transcript, binding, token))
            try:
                # Late lookup: an older core may not ship the serializer. Any
                # absence, DTO or serialization failure fails closed; nothing
                # partial escapes the lock.
                dump = getattr(contracts, "dump_mir")
                bound = contracts.TimeBound("unknown")
                interval = contracts.Interval(bound, bound)
                temporal = contracts.Temporal(valid=interval, system=interval)
                # Scope derives from the verified binding only, never from user fields.
                scope = contracts.Scope(**_scope(binding))
                exported = []
                for row in rows:
                    if row["status"] == "pending":
                        record = contracts.CandidateRecord(
                            proposal_id=row["key"],
                            kind=_MIR_KIND[row["memory_type"]],
                            content=row["claim"],
                            scope=scope,
                            temporal=temporal,
                            contract_version="MIR-v1-proposed",
                        )
                        exported.append((row, dump(record)))
            except Exception:
                raise ValueError("INGEST_UNAVAILABLE") from None
            result = []
            for row, mir in exported:
                # Wrong wire type or any credential echo fails closed; no partial list.
                if (
                    type(mir) is not bytes
                    or token.encode() in mir
                    or token in row["message_id"]
                    or token in row["source"]
                ):
                    raise ValueError("INGEST_UNAVAILABLE") from None
                result.append(dict(message_id=row["message_id"], source=row["source"], mir=mir))
            return result

    return snapshot()


async def confirm(service, token, transcript, candidate, *, approve, engineering_topic=None):
    """Approve one exact message. Revalidate against the current source and ledger under lock."""
    _require(type(candidate) is dict and all(type(k) is str and type(v) in (str, int) for k, v in candidate.items()))
    original = candidate.copy()
    current = await preview(service, token, transcript, engineering_topic=engineering_topic)
    if original.get("status") == "pending" and dict(original, status="recorded") in current:
        original["status"] = "recorded"
    _require(original in current and original["status"] in ("pending", "recorded"))
    _require(approve(original.copy()) is True)
    with _guard(service, token, key=_prepare(original)[0]) as (binding, store, settings):
        rows = _classify(store, binding, _extract(transcript, binding, token, engineering_topic))
        _require(original in rows)
        return await service._remember_in_transaction(binding, store, settings, _prepare(original))


def _json_snapshot(value):
    """Detach plain JSON input without coercing tuples or other container types."""

    def check(item):
        if item is None or type(item) in (str, int, float, bool):
            return
        if type(item) is list:
            for child in item:
                check(child)
            return
        if type(item) is dict:
            _require(all(type(key) is str for key in item))
            for child in item.values():
                check(child)
            return
        _require(False)

    check(value)
    try:
        return json.loads(json.dumps(value, allow_nan=False))
    except (TypeError, ValueError, OverflowError):
        raise ValueError("INGEST_UNAVAILABLE") from None


def _review_hash(transcript, row):
    # A recorded row is the replay of the same pending approval. Only its status
    # is normalized; every source, claim, key and capture revision stays bound.
    return _hash(["inbox-v1", transcript, dict(row, status="pending")])


def _review_card(transcript, row):
    pending = dict(row, status="pending")
    return dict(
        message_id=row["message_id"],
        claim=row["claim"],
        source=row["source"],
        status="pending",
        review=_review_hash(transcript, pending),
    )


async def review_cards(service, token, transcript, *, registry=None, config=None):
    """Build independent human-review cards without persisting or delegating approval."""
    try:
        snapshot = _json_snapshot(transcript)
        rows = await preview(service, token, snapshot, registry=registry, config=config)
        _require(_json_snapshot(transcript) == snapshot)
        cards = []
        for row in rows:
            if row["status"] == "conflict":
                cards.append(
                    dict(
                        message_id=row["message_id"],
                        claim=row["claim"],
                        source=row["source"],
                        status="conflict",
                        review=None,
                    )
                )
            elif row["status"] == "pending":
                cards.append(_review_card(snapshot, row))
        _require(_json_snapshot(transcript) == snapshot)
        return cards
    except asyncio.CancelledError:
        raise
    except Exception:
        raise ValueError("INGEST_UNAVAILABLE") from None


async def confirm_card(service, token, transcript, review, *, approve):
    """Confirm one hash-bound card through the existing guarded transaction."""
    try:
        _require(type(review) is str and re.fullmatch(r"[0-9a-f]{64}", review))
        snapshot = _json_snapshot(transcript)
        rows = await preview(service, token, snapshot)
        _require(_json_snapshot(transcript) == snapshot)
        matches = [
            row for row in rows if row["status"] in ("pending", "recorded") and _review_hash(snapshot, row) == review
        ]
        _require(len(matches) == 1)
        candidate = matches[0]
        card = _review_card(snapshot, candidate)

        def guarded(_):
            supplied = card.copy()
            expected = supplied.copy()
            _require(_json_snapshot(transcript) == snapshot)
            decision = approve(supplied)
            # The callback gets no internal row or authority. Reject edits to its
            # input or to any source message before confirm's transaction recheck.
            _require(decision is True and supplied == expected)
            _require(_json_snapshot(transcript) == snapshot)
            return True

        saved = await confirm(service, token, snapshot, candidate, approve=guarded)
        _require(_json_snapshot(transcript) == snapshot)
        _require(type(saved) is dict and type(saved.get("memory_id")) is str and bool(saved["memory_id"]))
        return dict(memory_id=saved["memory_id"])
    except asyncio.CancelledError:
        raise
    except Exception:
        raise ValueError("INGEST_UNAVAILABLE") from None
