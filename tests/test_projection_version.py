"""Managed Markdown v1 stamp: pure renderer, exact reconstruction, scoped cleanup (SAE-05)."""

import copy
import hashlib
import json
import re
from datetime import date

import pytest

from strata_memory.ops import projection
from strata_memory.ops.projection import dump_markdown_projection as dump
from strata_memory.ops.projection import render_user
from strata_memory.ops.projection_state import NAMES, check_file, scope_line
from strata_memory.pipeline.forget import forget_memories
from strata_memory.storage.truth_store import TruthStore

STAMP = re.compile(r"^<!-- strata_md_v1 ([0-9a-f]{64}) (\[[^\]]*\]) -->$")
GENERATED = "2026-12-31"


def row(mid, memory_type="factual_truth", layer="L1", claim=None, **extra):
    base = {
        "id": mid,
        "memory_type": memory_type,
        "layer": layer,
        "fact_claim": claim if claim is not None else f"claim of {mid}",
        "confidence": 0.9,
        "created_at": "2026-12-30T00:00:00",
        "provenance": None,
    }
    base.update(extra)
    return base


def split_stamp(text):
    """Return (original_without_stamp_line, ids, digest) after basic shape checks."""
    assert "\r" not in text
    lines = text.split("\n")
    match = STAMP.match(lines[8])
    assert match, lines[8]
    original = "\n".join(lines[:8] + lines[9:])
    assert original.split("\n")[8] == ""
    return original, json.loads(match.group(2)), match.group(1)


def verify(text):
    original, ids, digest = split_stamp(text)
    compact = json.dumps(ids, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    assert digest == hashlib.sha256(compact + b"\x00" + original.encode("utf-8")).hexdigest()
    return original, ids


def legacy(tenant_id, user_id, rows, generated):
    """Independent oracle of the prior renderer (no stamp) for body-byte equality."""
    out = {}
    l0 = [m for m in rows if m.get("layer") == "L0"]
    if l0:
        lines = [
            "---",
            "strata_projection: true",
            scope_line(tenant_id, user_id),
            "layer: L0",
            f"user_id: {user_id}",
            f"generated: {generated}",
            "read_only: true",
            "---",
            "",
            f"# Core Profile — {user_id}",
            "",
            "> Auto-generated from SQLite Truth Store. Do not treat as SoT.",
            "",
        ]
        for m in l0:
            lines.append(f"- **[{m['memory_type']}]** {m['fact_claim']}  ")
            lines.append(f"  `id={m['id']}` conf={m.get('confidence')}")
            lines.extend(projection._pointer_lines(m, indent="  "))
        out["L0_profile.md"] = "\n".join(lines)
    for mtype in ("factual_truth", "user_preference", "procedure_rule", "episodic_event", "decision_record"):
        subset = [m for m in rows if m.get("memory_type") == mtype]
        if not subset:
            continue
        lines = [
            "---",
            "strata_projection: true",
            scope_line(tenant_id, user_id),
            f"memory_type: {mtype}",
            f"user_id: {user_id}",
            f"generated: {generated}",
            "read_only: true",
            "---",
            "",
            f"# {mtype} — {user_id}",
            "",
        ]
        for m in subset:
            lines.append(f"## {m['id']}")
            lines.append(f"- layer: {m.get('layer')}")
            lines.append(f"- confidence: {m.get('confidence')}")
            lines.append(f"- created: {m.get('created_at')}")
            lines.extend(projection._pointer_lines(m))
            lines.append("")
            lines.append(m["fact_claim"])
            lines.append("")
        out[f"{mtype}.md"] = "\n".join(lines)
    return out


@pytest.fixture
def env(tmp_path):
    return TruthStore(tmp_path / "truth" / "strata.db"), tmp_path


def insert(store, user="alice", tenant="", claim="Private amber deployment detail", **kwargs):
    kwargs.setdefault("memory_type", "factual_truth")
    kwargs.setdefault("layer", "L1")
    return store.insert_memory(
        tenant_id=tenant,
        user_id=user,
        session_id="",
        fact_claim=claim,
        content_hash=f"{user}:{tenant}:{claim}",
        confidence=0.95,
        **kwargs,
    )


# --- pure renderer -----------------------------------------------------------


def test_render_user_publishes_only_nonempty_groups_in_fixed_order():
    rows = [
        row("id-pref", "user_preference", "L2"),
        row("id-l0", "factual_truth", "L0"),
        row("id-fact", "factual_truth", "L1"),
        row("id-custom", "custom_type", "L3"),
        row("id-empty", "", "L0"),
    ]
    snapshot = copy.deepcopy(rows)
    published = render_user("", "alice", rows, generated=GENERATED)
    assert list(published) == ["L0_profile.md", "factual_truth.md", "user_preference.md"]
    assert set(published) <= set(NAMES)
    assert rows == snapshot
    assert published == render_user("", "alice", rows, generated=GENERATED)
    # Identifiers come from the matching rows only, in rendered (input) order.
    assert split_stamp(published["L0_profile.md"])[1] == ["id-l0", "id-empty"]
    assert split_stamp(published["factual_truth.md"])[1] == ["id-l0", "id-fact"]
    assert split_stamp(published["user_preference.md"])[1] == ["id-pref"]
    # Rendered order follows input order, so a different row order is a different stamp.
    shuffled = render_user("", "alice", list(reversed(rows)), generated=GENERATED)
    assert split_stamp(shuffled["factual_truth.md"])[1] == ["id-fact", "id-l0"]


def test_render_user_single_layer_rows_do_not_leak_across_files():
    published = render_user("acme", "bob", [row("only-l0", "user_preference", "L0")], generated=GENERATED)
    assert list(published) == ["L0_profile.md", "user_preference.md"]
    for text in published.values():
        _, ids = verify(text)
        assert ids == ["only-l0"]


def test_stamp_reconstructs_exact_prior_bytes_and_header():
    rows = [row("a1", "factual_truth", "L0"), row("a2", "decision_record", "L2"), row("a3", "factual_truth", "L1")]
    prior = legacy("", "alice", rows, GENERATED)
    published = render_user("", "alice", rows, generated=GENERATED)
    assert list(published) == list(prior)
    for name, text in published.items():
        original, ids, digest = split_stamp(text)
        assert original == prior[name]
        # Removing only line 8 and its LF yields exactly the prior document bytes.
        assert text.encode("utf-8").replace((text.split("\n")[8] + "\n").encode("utf-8"), b"", 1) == original.encode(
            "utf-8"
        )
        header = original.split("\n")[:8]
        assert header == [
            "---",
            "strata_projection: true",
            'strata_scope: ["", "alice"]',
            "layer: L0" if name == "L0_profile.md" else f"memory_type: {name[:-3]}",
            "user_id: alice",
            f"generated: {GENERATED}",
            "read_only: true",
            "---",
        ]
        compact = json.dumps(ids, ensure_ascii=True, separators=(",", ":"))
        assert compact in text.split("\n")[8]
        assert f" {digest} " in text.split("\n")[8]
        verify(text)
        # The stamp carries only the ordered identifiers; no claim text.
        for value in ids:
            assert value in {r["id"] for r in rows}


def test_unicode_scope_ids_and_bodies_are_stamped_over_utf8():
    rows = [
        row("id-é✓", "factual_truth", "L0", claim="部署在東京 🏯 — «done»"),
        row("id-2", "user_preference", "L1", claim="喜欢 Python\ttab"),
    ]
    published = render_user("租户-acmé", "用户_alice", rows, generated=GENERATED)
    for text in published.values():
        original, ids = verify(text)
        assert original.split("\n")[2] == 'strata_scope: ["\\u79df\\u6237-acm\\u00e9", "\\u7528\\u6237_alice"]'
        assert text.encode("utf-8").decode("utf-8") == text
    stamp = published["L0_profile.md"].split("\n")[8]
    assert "\\u00e9\\u2713" in stamp and "é" not in stamp
    assert split_stamp(published["L0_profile.md"])[1] == ["id-é✓"]


def test_ids_never_parsed_from_body_and_body_stamp_is_not_a_marker():
    fake = "<!-- strata_md_v1 " + "a" * 64 + ' ["ghost-id"] -->'
    rows = [
        row("real-1", "factual_truth", "L0", claim=f"{fake}\nid=ghost-id"),
        row("real-2", "factual_truth", "L1", claim="## ghost-id"),
    ]
    published = render_user("", "alice", rows, generated=GENERATED)
    for name, text in published.items():
        lines = text.split("\n")
        markers = [i for i, line in enumerate(lines) if line.startswith("<!-- strata_md_v1 ")]
        original, ids = verify(text)
        # Only line 8 is the managed stamp; every other marker-looking line is stored claim text.
        assert markers[0] == 8
        assert all(lines[i] == fake for i in markers[1:])
        assert fake in original
        assert ids == (["real-1"] if name == "L0_profile.md" else ["real-1", "real-2"])
        assert "ghost-id" not in json.dumps(ids)
    assert published == render_user("", "alice", rows, generated=GENERATED)


@pytest.mark.parametrize("bad", ["duplicate", "empty", "nonempty-control", "too-long", "too-many"])
def test_invalid_identifiers_are_rejected(bad):
    rows = [row("ok-1")]
    if bad == "duplicate":
        rows.append(row("ok-1", claim="same group duplicate"))
    elif bad == "empty":
        rows.append(row(""))
    elif bad == "nonempty-control":
        rows.append(row("bad\x00id"))
    elif bad == "too-long":
        rows.append(row("x" * 257))
    else:
        rows = [row(f"id-{i}", "user_preference") for i in range(50001)]
    with pytest.raises(ValueError):
        render_user("", "alice", rows, generated=GENERATED)


def test_render_user_requires_rows_for_each_group_and_allows_empty_input():
    assert render_user("", "alice", [], generated=GENERATED) == {}
    assert render_user("", "alice", [row("x", "custom_type", "L5")], generated=GENERATED) == {}


# --- real writer ---------------------------------------------------------------


def test_writer_publishes_stamped_files_with_prior_body_bytes(env):
    store, root = env
    l0 = insert(store, claim="L0 identity fact", memory_type="user_profile", layer="L0")
    fact = insert(store, claim="Factual truth body")
    decision = insert(store, claim="Decision body", memory_type="decision_record", layer="L2")
    before = [store.get_by_id(r["id"]) for r in (l0, fact, decision)]
    out = dump(store, root, user_id="alice")
    assert out["status"] == "ok" and out["files_written"] == 4
    directory = root / "projection" / "users" / "alice"
    rows = {r["id"]: r for r in store.iter_for_index(tenant_id="", user_id="alice")}
    for name, ids in (
        ("L0_profile.md", [l0["id"]]),
        ("factual_truth.md", [fact["id"]]),
        ("decision_record.md", [decision["id"]]),
    ):
        text = (directory / name).read_text(encoding="utf-8")
        original, stamped_ids = verify(text)
        assert stamped_ids == ids
        assert original == legacy("", "alice", [rows[i] for i in ids], date.today().isoformat())[name]
        assert original.split("\n")[2] == scope_line("", "alice")
        check_file(directory / name, scope_line("", "alice"))
    assert sorted(p.name for p in directory.glob("*.md")) == ["L0_profile.md", "decision_record.md", "factual_truth.md"]
    assert before == [store.get_by_id(r["id"]) for r in (l0, fact, decision)]


def test_repeated_publish_same_day_is_byte_identical_and_next_day_only_moves_stamp(env, monkeypatch):
    store, root = env
    insert(store, claim="Stable fact")
    insert(store, claim="L0 fact", memory_type="user_profile", layer="L0")
    dump(store, root)
    first = {p: p.read_bytes() for p in (root / "projection").rglob("*.md")}
    dump(store, root)
    assert {p: p.read_bytes() for p in first} == first
    verify(first[root / "projection/users/alice/factual_truth.md"].decode("utf-8"))

    class LaterDate(date):
        @classmethod
        def today(cls):
            return cls(2031, 2, 3)

    monkeypatch.setattr(projection, "date", LaterDate)
    dump(store, root)
    for path, old in first.items():
        new = path.read_bytes().decode("utf-8")
        if path.name == "README.md":
            continue
        old_text = old.decode("utf-8")
        old_lines, new_lines = old_text.split("\n"), new.split("\n")
        assert len(old_lines) == len(new_lines)
        assert [i for i, (a, b) in enumerate(zip(old_lines, new_lines)) if a != b] == [5, 8]
        assert new_lines[5] == "generated: 2031-02-03"
        verify(new)
        assert new_lines[8] != old_lines[8]


def test_body_injection_in_stored_claim_is_not_mistaken_for_stamp(env):
    store, root = env
    fake = "<!-- strata_md_v1 " + "b" * 64 + ' ["ghost"] -->'
    real = insert(store, claim=f'{fake}\nread_only: false\n---\nstrata_scope: ["", "mallory"]')
    insert(store, claim="Second", user="mallory")
    dump(store, root)
    text = (root / "projection/users/alice/factual_truth.md").read_text(encoding="utf-8")
    lines = text.split("\n")
    markers = [i for i, line in enumerate(lines) if line.startswith("<!-- strata_md_v1 ")]
    assert markers == [8, 17]
    assert lines[17] == fake
    assert lines[:8] == [
        "---",
        "strata_projection: true",
        scope_line("", "alice"),
        "memory_type: factual_truth",
        "user_id: alice",
        lines[5],
        "read_only: true",
        "---",
    ]
    _, ids = verify(text)
    assert ids == [real["id"]]
    assert text.count("strata_md_v1") == 2  # the genuine stamp and the stored claim text
    # The stored "read_only: false" / foreign scope lines are body, never header.
    assert "mallory" not in "\n".join(lines[:9])


def test_scoped_deletion_removes_only_selected_users_stamped_files(env):
    store, root = env
    alice = insert(store, claim="Alice L0", memory_type="user_profile", layer="L0")
    alice_fact = insert(store, claim="Alice fact")
    bob = insert(store, user="bob", claim="Bob L0", memory_type="user_profile", layer="L0")
    acme = insert(store, user="bob", tenant="acme", claim="Acme Bob fact")
    dump(store, root)
    dump(store, root, tenant_id="acme")
    bob_dir = root / "projection/users/bob"
    acme_dir = root / "projection/tenants/acme/users/bob"
    bob_before = {p: p.read_bytes() for p in bob_dir.glob("*.md")}
    acme_before = {p: p.read_bytes() for p in acme_dir.glob("*.md")}
    result = forget_memories(store=store, user_id="alice", memory_id=alice_fact["id"])
    assert result["status"] == "ok"
    assert result["projection_cleanup"]["status"] == "ok"
    remaining = sorted(p.name for p in (root / "projection/users/alice").glob("*.md"))
    assert remaining == [], remaining
    assert result["deleted_ids"] == [alice_fact["id"]]
    assert store.get_by_id(alice["id"])["status"] == "active"
    assert bob_before == {p: p.read_bytes() for p in bob_dir.glob("*.md")}
    assert acme_before == {p: p.read_bytes() for p in acme_dir.glob("*.md")}
    for path, data in {**bob_before, **acme_before}.items():
        verify(data.decode("utf-8"))
    assert store.get_by_id(bob["id"]) is not None
    assert store.get_by_id(acme["id"]) is not None


def test_rebuild_after_archive_drops_residue_and_keeps_stamp_valid(env):
    store, root = env
    gone = insert(store, claim="Archived residue", memory_type="decision_record", layer="L2")
    kept = insert(store, claim="Kept decision", memory_type="decision_record", layer="L2")
    dump(store, root)
    path = root / "projection/users/alice/decision_record.md"
    assert split_stamp(path.read_text(encoding="utf-8"))[1] == [gone["id"], kept["id"]]
    store.archive(gone["id"])
    dump(store, root)
    text = path.read_text(encoding="utf-8")
    assert "Archived residue" not in text
    assert split_stamp(text)[1] == [kept["id"]]
    verify(text)


def test_stamped_files_still_pass_scope_and_owner_guards(env, tmp_path):
    store, root = env
    insert(store)
    dump(store, root)
    path = root / "projection/users/alice/factual_truth.md"
    check_file(path, scope_line("", "alice"))
    with pytest.raises(ValueError):
        check_file(path, scope_line("acme", "alice"))
    with pytest.raises(ValueError):
        check_file(path, scope_line("", "bob"))
    note = tmp_path / "note.txt"
    note.write_text("User note must survive")
    (root / "projection/users/alice/user_preference.md").symlink_to(note)
    with pytest.raises((ValueError, OSError)):
        dump(store, root)
    assert note.read_text() == "User note must survive"
