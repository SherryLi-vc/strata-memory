"""Markdown read-only projection from SQLite SoT.

Markdown is no longer the database — it is a human-friendly view
generated on demand (or by nightly dump).

Each published file carries one unkeyed ``strata_md_v1`` line at zero-based
line 8. It binds the ordered memory IDs to the exact remaining bytes so a
later read-only scan can detect accidental drift or deletion residue. The
stamp is plain metadata: without a key it proves nothing about who wrote a
file, and it is never a source of identity or truth.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Any, Optional

from ..governance.source_pointer import extract_pointer_fields, row_provenance
from ..storage.truth_store import TruthStore
from .projection_state import (
    NAMES,
    atomic_write,
    bind_root,
    check_file,
    check_scope,
    locked_registry,
    owner,
    remove_scope,
    save_registry,
    scope_line,
    temp_path,
    user_dir,
)

MARK = "<!-- strata_md_v1 "
PER_TYPE_NAMES = tuple(NAMES[1:])
MAX_IDS = 50000
MAX_ID_CHARS = 256


def _ordered_ids(rows: list[dict]) -> list[str]:
    ids = [row["id"] for row in rows]
    if not 1 <= len(ids) <= MAX_IDS or len(set(ids)) != len(ids):
        raise ValueError("Projection identifiers must be distinct and bounded")
    for value in ids:
        if type(value) is not str or not 1 <= len(value) <= MAX_ID_CHARS or not value.isprintable():
            raise ValueError("Projection identifier is not printable text")
    return ids


def stamp_line(ids: list[str], original: str) -> str:
    """Exact managed line binding ordered IDs to the unstamped document."""
    compact = json.dumps(ids, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    digest = hashlib.sha256(compact + b"\x00" + original.encode("utf-8")).hexdigest()
    return MARK + digest + " " + compact.decode("ascii") + " -->"


def _stamped(lines: list[str], ids: list[str]) -> str:
    original = "\n".join(lines)
    return "\n".join((*lines[:8], stamp_line(ids, original), *lines[8:]))


def render_user(tenant_id: str, user_id: str, rows: list[dict], *, generated: str) -> dict[str, str]:
    """Pure renderer: map published file names to their full text for one scope.

    Only names with at least one row are published, in the fixed order
    ``L0_profile.md`` then the per-type files. Identifiers in the stamp come
    solely from the supplied rows in rendered order, never from content.
    """
    mems = list(rows)
    published: dict[str, str] = {}

    l0 = [m for m in mems if m.get("layer") == "L0"]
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
            lines.extend(_pointer_lines(m, indent="  "))
        published[NAMES[0]] = _stamped(lines, _ordered_ids(l0))

    for mtype in PER_TYPE_NAMES:
        subset = [m for m in mems if m.get("memory_type") == mtype[:-3]]
        if not subset:
            continue
        lines = [
            "---",
            "strata_projection: true",
            scope_line(tenant_id, user_id),
            f"memory_type: {mtype[:-3]}",
            f"user_id: {user_id}",
            f"generated: {generated}",
            "read_only: true",
            "---",
            "",
            f"# {mtype[:-3]} — {user_id}",
            "",
        ]
        for m in subset:
            lines.append(f"## {m['id']}")
            lines.append(f"- layer: {m.get('layer')}")
            lines.append(f"- confidence: {m.get('confidence')}")
            lines.append(f"- created: {m.get('created_at')}")
            lines.extend(_pointer_lines(m))
            lines.append("")
            lines.append(m["fact_claim"])
            lines.append("")
        published[mtype] = _stamped(lines, _ordered_ids(subset))
    return published


def dump_markdown_projection(
    store: TruthStore,
    out_dir: Path,
    *,
    tenant_id: str = "",
    user_id: Optional[str] = None,
) -> dict[str, Any]:
    """Reconcile this exact tenant/user scope under the SQLite writer lock."""
    tenant_id = tenant_id or ""
    with locked_registry(store) as entries:
        root = bind_root(store, Path(out_dir), create=True)
        rows = [
            r
            for r in store.iter_for_index(tenant_id=tenant_id, user_id=user_id)
            if (r.get("tenant_id") or "") == tenant_id
        ]
        by_user: dict[str, list[dict]] = {}
        for row in rows:
            by_user.setdefault(row["user_id"], []).append(row)
        users = set(by_user)
        users.update(
            e["user_id"]
            for e in entries
            if e["root"] == str(root) and e["tenant_id"] == tenant_id and (user_id is None or e["user_id"] == user_id)
        )
        if user_id is not None:
            users.add(user_id)
        manifest = root / "projection" / "README.md"
        manifest_marker = f"<!-- strata_owner: {owner(store)} -->"
        for path in (manifest, temp_path(manifest)):
            check_file(path, manifest_marker)
        for uid in users:
            check_scope(root, tenant_id, uid)
        for uid in sorted(users):
            entry = {"root": str(root), "tenant_id": tenant_id, "user_id": uid}
            if entry not in entries:
                entries.append(entry)
        save_registry(store, entries)
        removed = sum(remove_scope(root, tenant_id, uid) for uid in users)
        temp_path(manifest).unlink(missing_ok=True)
        result = _write_projection(root, by_user, tenant_id, manifest_marker, len(rows))
        result["files_removed"] = removed
        return result


def _write_projection(out_dir, by_user, tenant_id, manifest_marker, memory_count):
    proj = out_dir / "projection"
    files = 0
    generated = date.today().isoformat()
    for uid, mems in by_user.items():
        directory = user_dir(out_dir, tenant_id, uid)
        directory.mkdir(parents=True, exist_ok=True)
        for name, text in render_user(tenant_id, uid, mems, generated=generated).items():
            atomic_write(directory / name, text)
            files += 1

    # Manifest
    manifest = proj / "README.md"
    atomic_write(
        manifest,
        f"# Strata Memory Projection\n{manifest_marker}\n\n"
        f"Generated: {date.today().isoformat()}\n\n"
        f"These Markdown files are **read-only views** of the SQLite Truth Store.\n"
        f"Edits here are NOT authoritative. Use `commit_memory` MCP tool to write.\n",
    )
    files += 1

    return {
        "status": "ok",
        "files_written": files,
        "users": list(by_user.keys()),
        "projection_dir": str(proj),
        "memory_count": memory_count,
    }


def _pointer_lines(row: dict, *, indent: str = "") -> list[str]:
    fields = extract_pointer_fields(row_provenance(row))
    lines = []
    for key in (
        "source_repo",
        "source_path",
        "source_rev",
        "source_anchor",
        "source_kind",
        "source_logic_key",
    ):
        if fields.get(key):
            lines.append(f"{indent}- {key}: {fields[key]}")
    return lines
