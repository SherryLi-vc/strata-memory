"""Local, non-authoritative extracts from a revalidated personal bundle."""

import math
import re

from .value import _digest

_TICKET = re.compile(r"[0-9a-f]{64}")
_BANDS = ("high", "ordinary", "watch", "low", "unknown")
_SNAPSHOT_KEYS = {"ticket", "half_life", "kind", "wordings", "sources", "members"}
_MEMBER_KEYS = {"id", "wording", "source", "band", "retained", "effective_days", "retention"}
_ABSTRACT_KEYS = {"version", "ticket", "sha256", "groups", "members"}
_ABSTRACT_VERSION = "abstract-view/1"


def render(bundle):
    # Preserve complete wording even when variants differ only by case
    # or normalization. Semantic proximity does not imply agreement.
    sources = []
    positions = {}
    size = 0
    for pos, row in enumerate(bundle["members"]):
        text = row["fact_claim"]
        size += len(text.encode())
        positions.setdefault(text, []).append(pos)
        sources.append(
            {k: row[k] for k in ("id", "revision", "source_ref", "memory_type", "valid_from", "valid_to", "expires_at")}
        )
    quotes = sorted(positions, key=lambda text: -len(positions[text]))
    result = dict(
        version="bundle-extract/1",
        id=bundle["id"],
        relation="unverified",
        authority="reference_only",
        next_step="open_and_verify_sources",
        sources=sources,
        quotes=[dict(text=text, sources=positions[text]) for text in quotes],
        original_bytes=size,
        quote_bytes=sum(len(text.encode()) for text in quotes),
        duplicates=len(sources) - len(quotes),
    )
    return dict(result, sha256=_digest(result))


def _count(value, minimum):
    # bool is an int subclass; it is never a count, an index or a half-life.
    return type(value) is int and value >= minimum


def _request(user_id, session_id, ticket):
    # Explicit personal local operator only; the scope and the exact lowercase
    # 64-hex ticket must already be valid here.
    return (
        type(user_id) is str
        and user_id.strip()
        and type(session_id) is str
        and type(ticket) is str
        and _TICKET.fullmatch(ticket)
    )


def _half_life(half_life):
    return _count(half_life, 1) and half_life <= 36500


def _card(snapshot, ticket, half_life):
    if type(snapshot) is not dict or set(snapshot) != _SNAPSHOT_KEYS:
        raise ValueError("LIFECYCLE_CARD_UNAVAILABLE")
    kind, wordings, sources, members = (snapshot[k] for k in ("kind", "wordings", "sources", "members"))
    if not (
        type(snapshot["ticket"]) is str
        and snapshot["ticket"] == ticket
        and _count(snapshot["half_life"], 1)
        and snapshot["half_life"] == half_life
        and type(kind) is str
        and kind in ("exact", "variant")
        and _count(wordings, 1)
        and _count(sources, 1)
        and type(members) is list
        and 2 <= len(members) <= 8
    ):
        raise ValueError("LIFECYCLE_CARD_UNAVAILABLE")
    seen = {"wording": set(), "source": set()}
    ids = set()
    items = []
    for position, member in enumerate(members, 1):
        if type(member) is not dict or set(member) != _MEMBER_KEYS:
            raise ValueError("LIFECYCLE_CARD_UNAVAILABLE")
        mid, band, retained, days, retention = (
            member[k] for k in ("id", "band", "retained", "effective_days", "retention")
        )
        if not (
            type(mid) is str
            and mid
            and mid not in ids
            and _count(member["wording"], 1)
            and _count(member["source"], 1)
            and type(band) is str
            and band in _BANDS
            and type(retained) is bool
            and _count(days, 0)
            and type(retention) is float
            and math.isfinite(retention)
            and 0 <= retention <= 1
        ):
            raise ValueError("LIFECYCLE_CARD_UNAVAILABLE")
        ids.add(mid)
        # Dense first-seen indices: a value seen for the first time must be
        # exactly the next ordinal; later members reuse the existing index.
        for key in ("wording", "source"):
            if member[key] in seen[key]:
                continue
            if member[key] != len(seen[key]) + 1:
                raise ValueError("LIFECYCLE_CARD_UNAVAILABLE")
            seen[key].add(member[key])
        # Only ordinals and derived bands leave this function. Identifiers,
        # claims, sources, feedback, scores and holds stay inside the snapshot.
        items.append(
            dict(
                position=position,
                wording=member["wording"],
                source=member["source"],
                band=band,
                protection="retained" if retained else "reference_only",
                reinforced=days > 0,
                retention_percent=int(retention * 100),
            )
        )
    if len(seen["wording"]) != wordings or len(seen["source"]) != sources:
        raise ValueError("LIFECYCLE_CARD_UNAVAILABLE")
    if kind != ("exact" if wordings == 1 else "variant"):
        raise ValueError("LIFECYCLE_CARD_UNAVAILABLE")
    # Proximity, repetition or a shared source is never approval to delete;
    # this card only reports reference state and names the explicit undo.
    return dict(
        state="reference_only", comparison=kind, wordings=wordings, sources=sources, items=items, undo="withdraw_bundle"
    )


def lifecycle_card(config, *, user_id, session_id, ticket, half_life=30):
    """Identifier-free reference view of one saved bundle, read once.

    ``consolidate.lifecycle_snapshot`` is looked up late and called exactly
    once with the validated scope. Any invalid request, lookup error or
    malformed snapshot yields ``{"state": "unavailable"}`` and nothing else.
    """
    try:
        if not (_request(user_id, session_id, ticket) and _half_life(half_life)):
            return dict(state="unavailable")
        from . import consolidate

        snapshot = consolidate.lifecycle_snapshot(
            config, user_id=user_id, session_id=session_id, ticket=ticket, half_life=half_life
        )
        return _card(snapshot, ticket, half_life)
    except Exception:
        return dict(state="unavailable")


def _hex(value):
    # bool, bytes, subclasses and any non-lowercase spelling are never digests.
    return type(value) is str and _TICKET.fullmatch(value)


def _abstract_card(snapshot, ticket, expected):
    # Keys and plain container types are checked before any member is read, so
    # subclasses, extra keys and list shapes never reach the partition check.
    # Exact key types are checked by iteration first: a str subclass (or any
    # equal-hash, equal-comparing object) would pass set comparison and lookup
    # by value while running its own hooks, so it is rejected before either.
    if type(snapshot) is not dict or any(type(key) is not str for key in snapshot):
        raise ValueError("ABSTRACT_CARD_UNAVAILABLE")
    if set(snapshot) != _ABSTRACT_KEYS:
        raise ValueError("ABSTRACT_CARD_UNAVAILABLE")
    version, sha256, groups, members = (snapshot[k] for k in ("version", "sha256", "groups", "members"))
    if not (
        type(version) is str
        and version == _ABSTRACT_VERSION
        and type(snapshot["ticket"]) is str
        and snapshot["ticket"] == ticket
        and _hex(sha256)
        # The caller already saw the digest it asked for, or asked for nothing.
        and (expected is None or expected == sha256)
        and type(groups) is tuple
        and type(members) is tuple
        and 2 <= len(members) <= 8
    ):
        raise ValueError("ABSTRACT_CARD_UNAVAILABLE")
    # Every member keeps its own entry: a shared source_ref is shared
    # provenance, not a licence to collapse two saved revisions.
    sources = []
    for member in members:
        if type(member) is not tuple or len(member) != 2:
            raise ValueError("ABSTRACT_CARD_UNAVAILABLE")
        revision, source_ref = member
        if not (_hex(revision) and _hex(source_ref)):
            raise ValueError("ABSTRACT_CARD_UNAVAILABLE")
        sources.append(dict(position=len(sources) + 1, revision=revision, source_ref=source_ref))
    seen = set()
    cards = []
    for group in groups:
        if type(group) is not tuple or not group:
            raise ValueError("ABSTRACT_CARD_UNAVAILABLE")
        previous = 0
        entries = []
        for position in group:
            # Exact int only: bool is an int subclass and never a position.
            if type(position) is not int or not previous < position <= len(members) or position in seen:
                raise ValueError("ABSTRACT_CARD_UNAVAILABLE")
            seen.add(position)
            previous = position
            entries.append(sources[position - 1])
        cards.append(dict(quote=len(cards) + 1, sources=entries))
    # Exact partition: every member appears in exactly one quote group.
    if len(seen) != len(members):
        raise ValueError("ABSTRACT_CARD_UNAVAILABLE")
    # Render orders quotes by descending size, ties by first position; the
    # digest is bound to that order, so the groups must already arrive so.
    order = sorted(cards, key=lambda card: (-len(card["sources"]), card["sources"][0]["position"]))
    if [card["quote"] for card in order] != list(range(1, len(cards) + 1)):
        raise ValueError("ABSTRACT_CARD_UNAVAILABLE")
    # Only ordinals and digests leave this function. Raw text, member ids,
    # paths and any authority stay inside the snapshot; undo stays explicit.
    return dict(state="reference_only", sha256=sha256, groups=cards, undo="withdraw_bundle")


def abstract_card(config, *, user_id, session_id, ticket, expected=None):
    """Identifier-free reference view of one saved bundle's existing quotes, read once.

    ``consolidate.abstract_snapshot`` is looked up late and called exactly
    once with the validated scope and the optional expected digest. Any
    invalid request, lookup error, stale ``expected`` or malformed snapshot
    yields ``{"state": "unavailable"}`` and nothing else. Nothing is merged,
    summarized, archived, withdrawn or written.
    """
    try:
        if not (_request(user_id, session_id, ticket) and (expected is None or _hex(expected))):
            return dict(state="unavailable")
        from . import consolidate

        snapshot = consolidate.abstract_snapshot(
            config, user_id=user_id, session_id=session_id, ticket=ticket, expected=expected
        )
        return _abstract_card(snapshot, ticket, expected)
    except Exception:
        return dict(state="unavailable")


def undo_bundle(config, *, user_id, session_id, ticket, confirm):
    """Explicit operator undo of one saved bundle via the existing withdraw.

    Requires ``confirm`` to be the identical validated ticket. The existing
    ``consolidate.run(..., withdraw=ticket)`` is looked up late and called
    exactly once; only its exact receipt ``{"withdrawn": True}`` counts.
    Nothing is deleted, merged or written beyond that withdrawal.
    """
    try:
        if not (_request(user_id, session_id, ticket) and type(confirm) is str and confirm == ticket):
            return dict(state="unavailable")
        from . import consolidate

        result = consolidate.run(config, user_id=user_id, session_id=session_id, withdraw=ticket)
        if type(result) is dict and set(result) == {"withdrawn"} and result["withdrawn"] is True:
            return dict(state="withdrawn")
    except Exception:
        pass
    return dict(state="unavailable")
