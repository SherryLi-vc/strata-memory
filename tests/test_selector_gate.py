import time

import pytest

from strata_memory.application.ingest import confirm, preview
from strata_memory.governance import ToolError
from strata_memory.intelligence.contracts import CapabilityConfig
from strata_memory.intelligence.registry import ProviderRegistry
from tests.test_ingest import allow, transcript
from tests.test_ingest import env as env

FIRST = "This project uses pytest for tests."
SECOND = "I prefer Chinese replies."


def selector(events, init=lambda: None, run=None):
    class Model:
        async def generate_structured(self, request):
            events.append(request["choices"])
            if run:
                await run()
            return {"selected": [c["id"] for c in request["choices"]]}

    def factory(cfg):
        events.append("init")
        init()
        return Model()

    reg = ProviderRegistry()
    reg.register("llm", "fake", factory)
    return dict(config=CapabilityConfig(True, "fake", "local"), registry=reg)


@pytest.mark.asyncio
async def test_no_repeated_or_retired_calls(env):
    svc, key, _ = env
    log = []
    data = transcript(FIRST)
    (candidate,) = await preview(svc, key, data)
    saved = await confirm(svc, key, data, candidate, approve=allow)
    assert await preview(svc, key, data, **selector(log)) == []
    svc.forget(key, {"memory_id": saved["memory_id"]})
    assert await preview(svc, key, data, **selector(log)) == []
    assert not log
    mixed = transcript(FIRST, SECOND, "我希望用中文回复。")
    (one,) = await preview(svc, key, mixed, **selector(log))
    assert one["message_id"] == "m1"
    assert log == ["init", [{"id": "m1", "text": SECOND}]]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["revoke", "timeout", "source"])
async def test_init_before_send(env, reason):
    svc, key, _ = env
    data = transcript(FIRST)
    log = []

    def init():
        if reason == "revoke":
            svc.registry.revoke(key)
        elif reason == "source":
            data["messages"][0]["text"] = SECOND
        else:
            time.sleep(0.05)

    with pytest.raises((ValueError, ToolError)):
        await preview(svc, key, data, timeout_ms=25 if reason == "timeout" else 3000, **selector(log, init))
    assert log == ["init"]


@pytest.mark.asyncio
async def test_classification_drift(env):
    svc, key, _ = env
    data = transcript(FIRST)
    (candidate,) = await preview(svc, key, data)

    async def save():
        await confirm(svc, key, data, candidate, approve=allow)

    log = []
    with pytest.raises(ValueError):
        await preview(svc, key, data, **selector(log, run=save))
    assert len(log) == 2


# UX-INBOX-30 solo tests. application.ingest.review_cards and confirm_card are absent
# until the supervisor merges them, so a stub over the real preview and confirm stands in
# for both. Nothing here is a JOIN test; only the registered synthetic selector is used.


def _upstream(monkeypatch, calls, *, shape=None, hold=None):
    """Stand in for the two absent upstream entry points on the real intake pipeline."""
    from strata_memory.application import ingest as core
    from strata_memory.application.ingest import _hash, confirm, preview

    async def review_cards(service, token, transcript, *, registry=None, config=None):
        calls.append(("review", service, token, transcript, registry, config))
        if hold is not None:
            await hold("review", transcript)
        rows = await preview(service, token, transcript, registry=registry, config=config)
        cards = [
            dict(
                message_id=row["message_id"],
                claim=row["claim"],
                source=row["source"],
                status=row["status"],
                review=None if row["status"] == "conflict" else _hash(["inbox-v1", transcript, row]),
            )
            for row in rows
            if row["status"] in ("pending", "conflict")
        ]
        return shape(cards) if shape is not None else cards

    async def confirm_card(service, token, transcript, review, *, approve):
        calls.append(("confirm", service, token, transcript, review))
        if hold is not None:
            await hold("confirm", transcript)
        for row in await preview(service, token, transcript):
            if row["status"] == "pending" and _hash(["inbox-v1", transcript, row]) == review:
                # The approved upstream contract: the callback receives exactly the five
                # card fields (status pending), and the result is exactly dict(memory_id).
                return dict(
                    memory_id=(
                        await confirm(
                            service,
                            token,
                            transcript,
                            row,
                            approve=lambda _: approve(
                                dict(
                                    message_id=row["message_id"],
                                    claim=row["claim"],
                                    source=row["source"],
                                    status="pending",
                                    review=review,
                                )
                            ),
                        )
                    )["memory_id"]
                )
        raise ValueError("INGEST_UNAVAILABLE")

    monkeypatch.setattr(core, "review_cards", review_cards, raising=False)
    monkeypatch.setattr(core, "confirm_card", confirm_card, raising=False)


def _hex64(value):
    return type(value) is str and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


@pytest.mark.asyncio
async def test_inbox30_cards_bound_to_original_user_messages_then_one_shot(env, monkeypatch):
    from strata_memory.ops.ingest import IntakeInbox

    svc, key, _ = env
    calls = []
    _upstream(monkeypatch, calls)
    source = transcript(FIRST, "I prefer English replies.", "我希望用中文回复。")
    source["messages"].append(
        dict(id="a1", role="assistant", at="2026-12-14T08:00:00Z", text="This project uses uv for dependencies.")
    )
    inbox = IntakeInbox()
    opened = await inbox.open(svc, key, source)
    rows = {r["message_id"]: r for r in await preview(svc, key, source)}
    assert opened["state"] == "preview" and len(opened["cards"]) == 3
    assert [(c["message_id"], c["status"]) for c in opened["cards"]] == [
        ("m0", "pending"),
        ("m1", "conflict"),
        ("m2", "conflict"),
    ]
    card, *conflicts = opened["cards"]
    assert all(set(c) == {"message_id", "claim", "source", "status", "review"} for c in opened["cards"])
    assert card["claim"] == FIRST == source["messages"][0]["text"]
    assert card["source"] == rows["m0"]["source"]
    prefix, tail = card["source"].rsplit(":", 1)
    assert prefix == f"chat/m0@2026-12-14T08:00:00Z:user:0-{len(FIRST)}" and _hex64(tail)
    assert _hex64(card["review"]) and card["review"] != tail
    assert [c["review"] for c in conflicts] == [None, None]
    assert [c["source"] for c in conflicts] == [rows["m1"]["source"], rows["m2"]["source"]]
    # Identical arguments reach the late lookup; only digest, cards and revision are kept.
    assert calls == [("review", svc, key, source, None, None)]
    assert key not in repr(vars(inbox)) and all(v is not source and v is not svc for v in vars(inbox).values())
    # The caller may mutate the returned value; the reviewed cards stay intact.
    review = card["review"]
    opened["cards"].clear()
    opened["state"] = "saved"
    saved = await inbox.confirm(svc, key, source, review, approve=allow)
    assert saved == dict(state="saved", memory_id=saved["memory_id"]) and saved["memory_id"]
    assert calls[1] == ("confirm", svc, key, source, review)
    assert all(v is None or type(v) is int for v in vars(inbox).values())
    # One-shot: the same hash, a replay or a strange hash finds no live draft.
    for stale in (review, "0" * 64, None, 1):
        assert await inbox.confirm(svc, key, source, stale, approve=allow) == dict(state="unavailable")
    assert len(calls) == 2
    assert len((await svc.recall(key, {"query": "pytest"}))["hits"]) == 1
    # Withdraw after a commit cancels nothing already written.
    assert inbox.withdraw() == dict(state="withdrawn")
    assert (await svc.recall(key, {"query": "pytest"}))["hits"]


@pytest.mark.asyncio
async def test_inbox30_requires_live_digest_hash_and_literal_approval(env, monkeypatch):
    from strata_memory.ops.ingest import IntakeInbox

    svc, key, other = env
    calls = []
    _upstream(monkeypatch, calls)
    source = transcript(FIRST, SECOND)
    inbox = IntakeInbox()
    # A wrong credential never reaches confirm; the open itself is unavailable.
    assert await inbox.open(svc, other, source) == dict(state="unavailable")
    cards = {c["message_id"]: c for c in (await inbox.open(svc, key, source))["cards"]}
    assert set(cards) == {"m0", "m1"}
    # A changed transcript: the digest no longer matches, so no lookup happens.
    assert await inbox.confirm(svc, key, transcript(FIRST), cards["m0"]["review"], approve=allow) == dict(
        state="unavailable"
    )
    assert len(calls) == 2
    # Wrong credential: consumed, then rejected by the existing access rules. Nothing written.
    assert await inbox.confirm(svc, other, source, cards["m0"]["review"], approve=allow) == dict(state="unavailable")
    assert await inbox.confirm(svc, key, source, cards["m0"]["review"], approve=allow) == dict(state="unavailable")
    assert not (await svc.recall(key, {"query": "pytest"}))["hits"]
    # Declined: only literal True saves, and the draft is consumed either way.
    for decision in (False, 1, "yes", None):
        (card,) = [c for c in (await inbox.open(svc, key, source))["cards"] if c["message_id"] == "m0"]
        declined = await inbox.confirm(svc, key, source, card["review"], approve=lambda _, d=decision: d)
        assert declined == dict(state="unavailable")
        assert await inbox.confirm(svc, key, source, card["review"], approve=allow) == dict(state="unavailable")
    assert not (await svc.recall(key, {"query": "pytest"}))["hits"]
    assert [r["status"] for r in await preview(svc, key, source)] == ["pending", "pending"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "not_list",
        "too_many",
        "extra_field",
        "missing_field",
        "int_id",
        "empty_claim",
        "empty_source",
        "bad_status",
        "pending_null_review",
        "conflict_hash",
        "short_review",
        "upper_review",
        "nonhex_review",
        "duplicate_id",
        "wrong_cid",
        "wrong_at",
        "wrong_len",
        "wrong_hash",
        "wrong_claim",
        "assistant_id",
        "raises",
        "absent",
    ],
)
async def test_inbox30_invalid_review_cards_fail_closed(env, monkeypatch, mode):
    from strata_memory.application import ingest as core
    from strata_memory.ops.ingest import IntakeInbox

    svc, key, _ = env
    source = transcript(FIRST, "I prefer English replies.", "我希望用中文回复。")
    source["messages"].append(dict(id="a1", role="assistant", at="2026-12-14T08:00:00Z", text=FIRST))
    calls = []
    _upstream(monkeypatch, calls)
    inbox = IntakeInbox()
    (card, *_) = (await inbox.open(svc, key, source))["cards"]
    review = card["review"]

    def shape(cards):
        first, second = cards[0], cards[1]
        if mode == "not_list":
            return dict(first)
        if mode == "too_many":
            return cards + [dict(first, message_id=f"x{i}") for i in range(62)]
        if mode == "extra_field":
            return [dict(first, authority=True), *cards[1:]]
        if mode == "missing_field":
            return [{k: v for k, v in first.items() if k != "review"}, *cards[1:]]
        if mode == "int_id":
            return [dict(first, message_id=0), *cards[1:]]
        if mode == "empty_claim":
            return [dict(first, claim=""), *cards[1:]]
        if mode == "empty_source":
            return [dict(first, source=""), *cards[1:]]
        if mode == "bad_status":
            return [dict(first, status="recorded"), *cards[1:]]
        if mode == "pending_null_review":
            return [dict(first, review=None), *cards[1:]]
        if mode == "conflict_hash":
            return [first, dict(second, review=review)]
        if mode == "short_review":
            return [dict(first, review=review[:63]), *cards[1:]]
        if mode == "upper_review":
            return [dict(first, review=review.upper()), *cards[1:]]
        if mode == "nonhex_review":
            return [dict(first, review="g" * 64), *cards[1:]]
        if mode == "duplicate_id":
            return [first, dict(second, message_id="m0")]
        if mode == "wrong_cid":
            return [dict(first, source="other" + first["source"][4:]), *cards[1:]]
        if mode == "wrong_at":
            return [dict(first, source=first["source"].replace("08:00:00", "09:00:00")), *cards[1:]]
        if mode == "wrong_len":
            return [
                dict(first, source=first["source"].replace(f":user:0-{len(FIRST)}:", f":user:0-{len(FIRST) + 1}:")),
                *cards[1:],
            ]
        if mode == "wrong_hash":
            src = first["source"]
            return [dict(first, source=src[:-1] + ("0" if src[-1] != "0" else "1")), *cards[1:]]
        if mode == "wrong_claim":
            return [dict(first, claim=SECOND), *cards[1:]]
        if mode == "assistant_id":
            return [dict(first, message_id="a1", source=first["source"].replace("/m0@", "/a1@")), *cards[1:]]
        return cards

    if mode == "absent":
        monkeypatch.delattr(core, "review_cards", raising=False)
    elif mode == "raises":

        async def broken(*args, **kwargs):
            raise RuntimeError("secret detail " + key)

        monkeypatch.setattr(core, "review_cards", broken, raising=False)
    else:
        _upstream(monkeypatch, calls, shape=shape)
    opened = await inbox.open(svc, key, source)
    assert opened == dict(state="unavailable")
    # The previous card set was reset first: its hash no longer confirms anything.
    assert await inbox.confirm(svc, key, source, review, approve=allow) == dict(state="unavailable")
    assert not (await svc.recall(key, {"query": "pytest"}))["hits"]


@pytest.mark.asyncio
async def test_inbox30_withdraw_or_revoke_during_approval(env, monkeypatch):
    from strata_memory.ops.ingest import IntakeInbox

    svc, key, _ = env
    calls = []
    _upstream(monkeypatch, calls)
    source = transcript(FIRST)
    inbox = IntakeInbox()

    def revoke(_):
        svc.registry.revoke(key)
        return True

    (card,) = (await inbox.open(svc, key, source))["cards"]
    assert await inbox.confirm(svc, key, source, card["review"], approve=revoke) == dict(state="unavailable")
    fresh = svc.registry.issue_credential("alpha", expires_at=time.time() + 600)
    assert not (await svc.recall(fresh, {"query": "pytest"}))["hits"]

    def withdraw(_):
        assert inbox.withdraw() == dict(state="withdrawn")
        return True

    (card,) = (await inbox.open(svc, fresh, source))["cards"]
    assert await inbox.confirm(svc, fresh, source, card["review"], approve=withdraw) == dict(state="unavailable")
    assert not (await svc.recall(fresh, {"query": "pytest"}))["hits"]
    assert await inbox.confirm(svc, fresh, source, card["review"], approve=allow) == dict(state="unavailable")

    def mutate(current):
        current["claim"] = "I prefer English replies."
        return True

    # A caller editing the card it was asked to approve is declined; nothing is written
    # and the reviewed report stays pending for a later genuine approval.
    (card,) = (await inbox.open(svc, fresh, source))["cards"]
    assert (await inbox.confirm(svc, fresh, source, card["review"], approve=mutate))["state"] == "unavailable"
    assert (await preview(svc, fresh, source))[0]["status"] == "pending"
    # A different conversation keeps its own idempotency key, so this is a clean control.
    english = transcript("I prefer English replies.")
    english["conversation_id"] = "english"
    assert (await preview(svc, fresh, english))[0]["status"] == "pending"


@pytest.mark.asyncio
async def test_inbox30_replaced_open_invalidates_in_flight_confirmation(env, monkeypatch):
    import asyncio

    from strata_memory.ops.ingest import IntakeInbox

    svc, key, _ = env
    gate = {"entered": asyncio.Event(), "released": asyncio.Event()}

    async def hold(stage, data):
        if stage == "confirm":
            gate["entered"].set()
            await gate["released"].wait()

    calls = []
    _upstream(monkeypatch, calls, hold=hold)
    inbox = IntakeInbox()
    source = transcript(FIRST)
    (card,) = (await inbox.open(svc, key, source))["cards"]
    task = asyncio.create_task(inbox.confirm(svc, key, source, card["review"], approve=allow))
    await gate["entered"].wait()
    other = transcript("I prefer Vim as my editor.")
    replaced = await inbox.open(svc, key, other)
    gate["released"].set()
    assert await task == dict(state="unavailable")
    assert not (await svc.recall(key, {"query": "pytest"}))["hits"]
    assert replaced["state"] == "preview" and [c["message_id"] for c in replaced["cards"]] == ["m0"]
    saved = await inbox.confirm(svc, key, other, replaced["cards"][0]["review"], approve=allow)
    assert saved["state"] == "saved"
    assert not (await svc.recall(key, {"query": "pytest"}))["hits"]
    assert (await svc.recall(key, {"query": "Vim"}))["hits"]


@pytest.mark.asyncio
async def test_inbox30_concurrent_open_withdraw_and_cancellation(env, monkeypatch):
    import asyncio

    from strata_memory.ops.ingest import IntakeInbox

    svc, key, _ = env
    held = transcript(FIRST)
    gate = {"entered": asyncio.Event(), "released": asyncio.Event()}

    async def hold(stage, data):
        if data is held:
            gate["entered"].set()
            await gate["released"].wait()

    calls = []
    _upstream(monkeypatch, calls, hold=hold)
    inbox = IntakeInbox()
    task = asyncio.create_task(inbox.open(svc, key, held))
    await gate["entered"].wait()
    assert inbox.withdraw() == dict(state="withdrawn")
    gate["released"].set()
    assert await task == dict(state="unavailable")
    assert await inbox.confirm(svc, key, held, "0" * 64, approve=allow) == dict(state="unavailable")
    # A newer open wins; the older result arriving late is discarded.
    gate["entered"], gate["released"] = asyncio.Event(), asyncio.Event()
    older = asyncio.create_task(inbox.open(svc, key, held))
    await gate["entered"].wait()
    newer = transcript("I prefer Vim as my editor.")
    current = await inbox.open(svc, key, newer)
    assert current["state"] == "preview" and [c["message_id"] for c in current["cards"]] == ["m0"]
    gate["released"].set()
    assert await older == dict(state="unavailable")
    assert (await inbox.confirm(svc, key, newer, current["cards"][0]["review"], approve=allow))["state"] == "saved"
    # Cancelling a pending open propagates and leaves no draft behind.
    gate["entered"], gate["released"] = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(inbox.open(svc, key, held))
    await gate["entered"].wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await inbox.confirm(svc, key, held, "0" * 64, approve=allow) == dict(state="unavailable")
    assert all(v is None or type(v) is int for v in vars(inbox).values())


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["card", "row", "claim", "source", "status", "review", "skip", "wide", "empty_id"])
async def test_inbox30_guarded_callback_binds_exact_card(env, monkeypatch, mode):
    from strata_memory.application import ingest as core
    from strata_memory.ops.ingest import IntakeInbox

    svc, key, _ = env
    source = transcript(FIRST)
    calls = []
    _upstream(monkeypatch, calls)
    inbox = IntakeInbox()
    (card,) = (await inbox.open(svc, key, source))["cards"]
    seen, caller = [], []

    async def confirm_card(service, token, transcript, review, *, approve):
        assert (service, token, transcript, review) == (svc, key, source, card["review"])
        if mode == "skip":
            return dict(memory_id="fake")
        # Only the bare five-field card is a review card; a located row never reaches the human.
        current = dict(card, key="k", slot="test_runner", value="pytest") if mode == "row" else dict(card)
        for field, value in (("claim", SECOND), ("source", "chat/m0@x"), ("status", "recorded"), ("review", "0" * 64)):
            if mode == field:
                current[field] = value
        seen.append(current)
        if approve(dict(current)) is not True:
            raise ValueError("INGEST_UNAVAILABLE")
        return (
            dict(memory_id="", status="ok")
            if mode == "empty_id"
            else dict(memory_id="fake", status="ok")
            if mode == "wide"
            else dict(memory_id="fake")
        )

    monkeypatch.setattr(core, "confirm_card", confirm_card, raising=False)

    def approve(current):
        caller.append(current)
        assert current == card
        return True

    saved = await inbox.confirm(svc, key, source, card["review"], approve=approve)
    if mode == "card":
        assert saved == dict(state="saved", memory_id="fake") and len(caller) == 1
        assert caller[0]["claim"] == FIRST and seen[0]["claim"] == FIRST
    else:
        # Drifted cards and raw rows never reach the caller; a success without a real
        # callback, a wider result or an empty id is not an exact success.
        assert saved == dict(state="unavailable")
        assert len(seen) == (0 if mode == "skip" else 1)
        assert len(caller) == (0 if mode in ("claim", "source", "status", "review", "skip", "row") else 1)
    assert not (await svc.recall(key, {"query": "pytest"}))["hits"]


@pytest.mark.asyncio
async def test_inbox30_selector_filters_ids_only_after_dedup(env, monkeypatch):
    from strata_memory.intelligence.contracts import CapabilityConfig
    from strata_memory.intelligence.registry import ProviderRegistry
    from strata_memory.ops.ingest import IntakeInbox

    svc, key, _ = env
    source = transcript(FIRST, "I prefer English replies.", "我希望用中文回复。")
    source["messages"].append(
        dict(id="a1", role="assistant", at="2026-12-14T08:00:00Z", text="This project uses uv for dependencies.")
    )
    calls = []
    _upstream(monkeypatch, calls)
    inbox = IntakeInbox()
    log = []
    selection = selector(log)
    opened = await inbox.open(svc, key, source, **selection)
    # Only the deduplicated pending report reaches the selector; conflicts and
    # assistant text never do, yet every conflict stays on the card list.
    assert log == ["init", [{"id": "m0", "text": FIRST}]]
    assert calls[0][0] == "review" and calls[0][4] is selection["registry"] and calls[0][5] is selection["config"]
    assert [(c["message_id"], c["status"]) for c in opened["cards"]] == [
        ("m0", "pending"),
        ("m1", "conflict"),
        ("m2", "conflict"),
    ]
    # Adversarial selections: unknown or non-pending IDs, extra content, or nothing picked.
    for mode in ("unknown", "conflict", "extra"):
        registry, seen = ProviderRegistry(), []

        class Model:
            async def generate_structured(self, request):
                seen.append(request["choices"])
                if mode == "unknown":
                    return {"selected": ["a1"]}
                if mode == "conflict":
                    return {"selected": ["m1"]}
                return {"selected": ["m0"], "authority": True}

        registry.register("llm", "fake", lambda _: Model())
        opened = await inbox.open(svc, key, source, registry=registry, config=CapabilityConfig(True, "fake", "local"))
        assert opened == dict(state="unavailable") and seen == [[{"id": "m0", "text": FIRST}]]
    registry = ProviderRegistry()

    class Empty:
        async def generate_structured(self, request):
            return {"selected": []}

    registry.register("llm", "fake", lambda _: Empty())
    opened = await inbox.open(svc, key, source, registry=registry, config=CapabilityConfig(True, "fake", "local"))
    assert opened["state"] == "preview" and [c["status"] for c in opened["cards"]] == ["conflict", "conflict"]
    assert await inbox.confirm(svc, key, source, "0" * 64, approve=allow) == dict(state="unavailable")
    # The manual card confirms without any selector; the review hash does not depend on it.
    (card, *_) = (await inbox.open(svc, key, source))["cards"]
    assert (await inbox.confirm(svc, key, source, card["review"], approve=allow))["state"] == "saved"


@pytest.mark.asyncio
async def test_inbox30_capture_pause_and_revision_in_hash(env, monkeypatch):
    from strata_memory.governance.capture import change
    from strata_memory.ops.ingest import IntakeInbox

    svc, key, _ = env
    calls = []
    _upstream(monkeypatch, calls)
    inbox = IntakeInbox()
    source = transcript(FIRST)
    paused = change(svc.registry, "alpha", "pause")
    assert await inbox.open(svc, key, source) == dict(state="unavailable")
    change(svc.registry, "alpha", "resume", expected=paused["revision"])
    (card,) = (await inbox.open(svc, key, source))["cards"]
    # A later pause blocks the lookup; the resume changes the capture revision
    # inside the reviewed hash, so the earlier card never confirms.
    paused = change(svc.registry, "alpha", "pause")
    assert await inbox.confirm(svc, key, source, card["review"], approve=allow) == dict(state="unavailable")
    change(svc.registry, "alpha", "resume", expected=paused["revision"])
    assert await inbox.confirm(svc, key, source, card["review"], approve=allow) == dict(state="unavailable")
    (fresh,) = (await inbox.open(svc, key, source))["cards"]
    assert fresh["review"] != card["review"]
    assert (await inbox.confirm(svc, key, source, fresh["review"], approve=allow))["state"] == "saved"
    assert not (await svc.recall(key, {"query": "English"}))["hits"]


# JOIN-30. The real application.ingest.review_cards and confirm_card meet the real
# ops.ingest.IntakeInbox over the real intake pipeline; nothing is patched or stubbed.
# Only the registered synthetic BYO selector from this file is used.


@pytest.mark.asyncio
async def test_join30_inbox(env):
    import hashlib
    import json

    from strata_memory.application.ingest import confirm_card
    from strata_memory.ops.ingest import IntakeInbox

    svc, key, _ = env
    fields = {"message_id", "claim", "source", "status", "review"}
    source = transcript(
        FIRST, SECOND, "我希望用中文回复。", "I do not prefer English replies.", '"I prefer Japanese replies."'
    )
    inbox = IntakeInbox()
    log = []
    response = await inbox.open(svc, key, source, **selector(log))
    assert response["state"] == "preview"
    # Two pending cards (m0 test_runner, m1 reply_language); the quoted, negated and
    # duplicate statements never become cards, and the selector sees only the originals.
    assert set(response) == {"state", "cards"}
    assert [(c["message_id"], c["status"]) for c in response["cards"]] == [("m0", "pending"), ("m1", "pending")]
    assert all(type(c) is dict and set(c) == fields for c in response["cards"])
    assert log == ["init", [{"id": "m0", "text": FIRST}, {"id": "m1", "text": SECOND}]]
    for card in response["cards"]:
        text = source["messages"][int(card["message_id"][1])]["text"]
        message_hash = hashlib.sha256(
            json.dumps(source["messages"][int(card["message_id"][1])], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        assert card["claim"] == text and _hex64(card["review"])
        assert card["source"] == f"chat/{card['message_id']}@2026-12-14T08:00:00Z:user:0-{len(text)}:{message_hash}"
    assert key not in str(response) and "Japanese" not in str(response)
    assert not (await svc.recall(key, {"query": "pytest"}))["hits"]
    assert not (await svc.recall(key, {"query": "Chinese"}))["hits"]

    # Withdraw cancels every draft: the old confirmations are unavailable, and the
    # selector is not run again for a confirmation.
    assert inbox.withdraw() == dict(state="withdrawn")
    for card in response["cards"]:
        assert await inbox.confirm(svc, key, source, card["review"], approve=allow) == dict(state="unavailable")
    assert len(log) == 2
    assert not (await svc.recall(key, {"query": "pytest"}))["hits"]

    # The caller revises the user input and re-opens manually: no selector, and the
    # previous digest is refused in both directions before any lookup.
    revised = transcript(
        FIRST,
        SECOND,
        "我希望用中文回复。",
        "I do not prefer English replies.",
        '"I prefer Japanese replies."',
        "Thanks, that is all.",
    )
    manual = await inbox.open(svc, key, revised)
    assert manual["state"] == "preview"
    current = {c["message_id"]: c for c in manual["cards"]}
    assert [(c["message_id"], c["status"]) for c in manual["cards"]] == [("m0", "pending"), ("m1", "pending")]
    assert all(c["review"] != old["review"] for c, old in zip(manual["cards"], response["cards"]))
    assert all(
        c["source"] == old["source"] and c["claim"] == old["claim"]
        for c, old in zip(manual["cards"], response["cards"])
    )
    assert len(log) == 2
    assert await inbox.confirm(svc, key, source, current["m0"]["review"], approve=allow) == dict(state="unavailable")
    for old in response["cards"]:
        assert await inbox.confirm(svc, key, revised, old["review"], approve=allow) == dict(state="unavailable")
    assert not (await svc.recall(key, {"query": "pytest"}))["hits"]

    # Approval must be for the exact current card; only then does the real write happen.
    shown = []

    def approve(card):
        shown.append(card)
        return card == current["m0"]

    saved = await inbox.confirm(svc, key, revised, current["m0"]["review"], approve=approve)
    assert saved == dict(state="saved", memory_id=saved["memory_id"]) and saved["memory_id"]
    assert shown == [current["m0"]]
    detail = svc.get(key, {"memory_id": saved["memory_id"]})
    assert detail["fact_claim"] == FIRST == revised["messages"][0]["text"]
    assert detail["source"]["ref"] == current["m0"]["source"]
    assert (
        detail["source"]["ref"]
        == f"chat/m0@2026-12-14T08:00:00Z:user:0-{len(FIRST)}:"
        + hashlib.sha256(json.dumps(revised["messages"][0], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    )
    assert len((await svc.recall(key, {"query": "pytest"}))["hits"]) == 1

    # Re-opening shows no duplicate pending card for the stored claim, the one-shot
    # confirmation does not write again, and a real replay returns the same id.
    again = await inbox.open(svc, key, revised)
    assert again["state"] == "preview"
    assert [(c["message_id"], c["status"], c["review"]) for c in again["cards"]] == [
        ("m1", "pending", current["m1"]["review"])
    ]
    assert await inbox.confirm(svc, key, revised, current["m0"]["review"], approve=allow) == dict(state="unavailable")
    replay = await confirm_card(svc, key, revised, current["m0"]["review"], approve=allow)
    assert replay == dict(memory_id=saved["memory_id"])
    assert svc.get(key, {"memory_id": replay["memory_id"]})["fact_claim"] == FIRST
    assert len((await svc.recall(key, {"query": "pytest"}))["hits"]) == 1
    assert not (await svc.recall(key, {"query": "Chinese"}))["hits"]
    # No model run on confirm or replay: the selector log is still exactly the first open.
    assert log == ["init", [{"id": "m0", "text": FIRST}, {"id": "m1", "text": SECOND}]]


# OWNER RETURN D30 regressions for UX-INBOX-30 against the real merged
# application.ingest API. A fake confirm_card stands in only where the finding is an
# upstream that disobeys its own callback contract. No secret, provider or model.


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    ["claim", "source", "status", "review", "extra", "missing", "replace", "message", "withdraw"],
)
async def test_d30_edited_card_or_drift_during_approval_never_writes(env, mode):
    from strata_memory.ops.ingest import IntakeInbox

    svc, key, _ = env
    source = transcript(FIRST, SECOND, "Thanks, that is all.")
    inbox = IntakeInbox()
    (card, other, *_) = (await inbox.open(svc, key, source))["cards"]
    assert (card["message_id"], card["status"]) == ("m0", "pending")

    def approve(current):
        assert current == card
        if mode == "claim":
            current["claim"] = SECOND
        elif mode == "source":
            current["source"] = "chat/m0@x"
        elif mode == "status":
            current["status"] = "recorded"
        elif mode == "review":
            current["review"] = "0" * 64
        elif mode == "extra":
            current["authority"] = True
        elif mode == "missing":
            del current["review"]
        elif mode == "replace":
            current.clear()
            current.update(
                message_id="m1", claim=SECOND, source=card["source"], status="pending", review=card["review"]
            )
        elif mode == "message":
            # An unrelated, non-claim user message changes while the human decides.
            source["messages"][2]["text"] = "Actually, one more thing."
        elif mode == "withdraw":
            inbox.withdraw()
        return True

    assert await inbox.confirm(svc, key, source, card["review"], approve=approve) == dict(state="unavailable")
    assert not (await svc.recall(key, {"query": "pytest"}))["hits"]
    source["messages"][2]["text"] = "Thanks, that is all."
    # Nothing was written: the same two reports come back pending under the same hashes.
    again = (await inbox.open(svc, key, source))["cards"]
    assert [(c["message_id"], c["status"], c["review"]) for c in again] == [
        ("m0", "pending", card["review"]),
        ("m1", "pending", other["review"]),
    ]
    saved = await inbox.confirm(svc, key, source, card["review"], approve=allow)
    assert saved["state"] == "saved"
    detail = svc.get(key, {"memory_id": saved["memory_id"]})
    assert detail["fact_claim"] == FIRST and detail["source"]["ref"] == card["source"]


@pytest.mark.asyncio
async def test_d30_instance_keeps_only_digests_of_complete_cards(env):
    from strata_memory.application.ingest import _hash
    from strata_memory.ops.ingest import IntakeInbox

    svc, key, _ = env
    source = transcript(FIRST, SECOND)
    inbox = IntakeInbox()
    cards = (await inbox.open(svc, key, source))["cards"]
    state = vars(inbox)
    assert set(state) == {"_revision", "_digest", "_pending"} and type(state["_revision"]) is int
    assert state["_digest"] == _hash(source) and _hex64(state["_digest"])
    pending = state["_pending"]
    assert type(pending) is dict and set(pending) == {c["review"] for c in cards}
    # Each pending hash maps to the stable digest of its complete five-field card.
    assert pending == {c["review"]: _hash(["inbox-card-v1", c]) for c in cards}
    assert all(_hex64(k) and _hex64(v) and v != k for k, v in pending.items())
    text = repr(state)
    assert FIRST not in text and SECOND not in text and "chat/m" not in text and key not in text
    assert all(v is not source and v is not svc for v in state.values())
    # Those digests still confirm the exact card; nothing else is kept afterwards.
    assert (await inbox.confirm(svc, key, source, cards[0]["review"], approve=allow))["state"] == "saved"
    assert all(v is None or type(v) is int for v in vars(inbox).values())


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["duplicate_hash", "status_subclass", "key_subclass", "card_subclass", "bool_review"])
async def test_d30_open_rejects_shared_pending_hash_and_non_plain_types(env, monkeypatch, mode):
    from collections import OrderedDict

    from strata_memory.ops.ingest import IntakeInbox

    svc, key, _ = env
    source = transcript(FIRST, SECOND)
    calls = []

    class Text(str):
        pass

    def shape(cards):
        first, second = cards
        if mode == "duplicate_hash":
            # Two different ids claiming one review hash must not collapse into one draft.
            return [first, dict(second, review=first["review"])]
        if mode == "status_subclass":
            return [dict(first, status=Text("pending")), second]
        if mode == "key_subclass":
            return [{Text(k): v for k, v in first.items()}, second]
        if mode == "card_subclass":
            return [OrderedDict(first), second]
        return [dict(first, review=True), second]

    _upstream(monkeypatch, calls, shape=shape)
    inbox = IntakeInbox()
    assert await inbox.open(svc, key, source) == dict(state="unavailable")
    assert await inbox.confirm(svc, key, source, "0" * 64, approve=allow) == dict(state="unavailable")
    assert all(v is None or type(v) is int for v in vars(inbox).values())
    assert not (await svc.recall(key, {"query": "pytest"}))["hits"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "row",
        "missing_review",
        "extra_field",
        "list_value",
        "recorded_status",
        "other_review",
        "ignore_false",
        "false_then_true",
        "skip",
        "twice",
        "withdraw_after",
        "replace_after",
        "transcript_after",
        "wide",
        "empty_id",
        "ok",
    ],
)
async def test_d30_confirmation_needs_one_exact_affirmative_callback(env, monkeypatch, mode):
    from strata_memory.application import ingest as core
    from strata_memory.ops.ingest import IntakeInbox

    svc, key, _ = env
    source = transcript(FIRST, SECOND, "Thanks, that is all.")
    inbox = IntakeInbox()
    (card, *_) = (await inbox.open(svc, key, source))["cards"]
    caller = []
    real = core.confirm_card
    refused = ("row", "missing_review", "extra_field", "list_value", "recorded_status", "other_review", "skip")

    async def confirm_card(service, token, data, review, *, approve):
        assert (service, token, data, review) == (svc, key, source, card["review"])
        if mode == "ok":
            return await real(service, token, data, review, approve=approve)
        # An upstream that disobeys its callback: it hands over something other than the
        # exact card, ignores a False, calls repeatedly, or changes things afterwards.
        current = dict(card, key="k", slot="test_runner", value="pytest") if mode == "row" else dict(card)
        if mode == "missing_review":
            del current["review"]
        if mode == "extra_field":
            current["authority"] = True
        if mode == "list_value":
            current["claim"] = [FIRST]
        if mode == "recorded_status":
            current["status"] = "recorded"
        if mode == "other_review":
            current["review"] = "0" * 64
        if mode != "skip":
            approve(current)
            if mode in ("false_then_true", "twice"):
                approve(current)
        if mode == "withdraw_after":
            inbox.withdraw()
        if mode == "replace_after":
            await inbox.open(svc, key, transcript("I prefer Vim as my editor."))
        if mode == "transcript_after":
            data["messages"][2]["text"] = "Changed after approval."
        if mode == "empty_id":
            return dict(memory_id="", status="ok")
        return dict(memory_id="fake", status="ok") if mode == "wide" else dict(memory_id="fake")

    def approve(current):
        caller.append(dict(current))
        # false_then_true: decline first, then say yes to a repeated request.
        return len(caller) > 1 if mode == "false_then_true" else mode != "ignore_false"

    monkeypatch.setattr(core, "confirm_card", confirm_card)
    saved = await inbox.confirm(svc, key, source, card["review"], approve=approve)
    assert key not in str(saved)
    if mode == "ok":
        assert saved == dict(state="saved", memory_id=saved["memory_id"]) and saved["memory_id"]
        detail = svc.get(key, {"memory_id": saved["memory_id"]})
        assert detail["fact_claim"] == FIRST and detail["source"]["ref"] == card["source"]
        assert len(caller) == 1
    else:
        assert saved == dict(state="unavailable")
        # The human is asked once at most, only for the exact reviewed five-field card.
        assert len(caller) == (0 if mode in refused else 1)
        assert all(c == card for c in caller)
        assert not (await svc.recall(key, {"query": "pytest"}))["hits"]


@pytest.mark.asyncio
async def test_d30_returned_cards_are_copies_and_digest_survives_caller_edits(env):
    from strata_memory.application.ingest import _hash
    from strata_memory.ops.ingest import IntakeInbox

    svc, key, _ = env
    source = transcript(FIRST)
    inbox = IntakeInbox()
    opened = await inbox.open(svc, key, source)
    (card,) = opened["cards"]
    review = card["review"]
    pristine = dict(card)
    # The caller edits its own returned value; the kept digest is the pristine card.
    card["claim"] = SECOND
    opened["cards"].clear()
    opened["state"] = "saved"
    digest = vars(inbox)["_pending"][review]
    assert digest == _hash(["inbox-card-v1", pristine]) != _hash(["inbox-card-v1", card])
    shown = []

    def approve(current):
        shown.append(dict(current))
        return current == pristine

    saved = await inbox.confirm(svc, key, source, review, approve=approve)
    assert saved["state"] == "saved" and shown == [pristine]
    assert svc.get(key, {"memory_id": saved["memory_id"]})["fact_claim"] == FIRST
