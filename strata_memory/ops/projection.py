"""Markdown read-only projection from SQLite SoT.

Markdown is no longer the database — it is a human-friendly view
generated on demand (or by nightly dump).
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any, Optional

from ..governance.source_pointer import extract_pointer_fields, row_provenance
from ..storage.truth_store import TruthStore
from .projection_state import (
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
    for uid, mems in by_user.items():
        directory = user_dir(out_dir, tenant_id, uid)
        directory.mkdir(parents=True, exist_ok=True)

        # L0 profile projection
        l0 = [m for m in mems if m.get("layer") == "L0"]
        if l0:
            lines = [
                "---",
                "strata_projection: true",
                scope_line(tenant_id, uid),
                "layer: L0",
                f"user_id: {uid}",
                f"generated: {date.today().isoformat()}",
                "read_only: true",
                "---",
                "",
                f"# Core Profile — {uid}",
                "",
                "> Auto-generated from SQLite Truth Store. Do not treat as SoT.",
                "",
            ]
            for m in l0:
                lines.append(f"- **[{m['memory_type']}]** {m['fact_claim']}  ")
                lines.append(f"  `id={m['id']}` conf={m.get('confidence')}")
                lines.extend(_pointer_lines(m, indent="  "))
            fp = directory / "L0_profile.md"
            atomic_write(fp, "\n".join(lines))
            files += 1

        # Per-type dumps
        for mtype in (
            "factual_truth",
            "user_preference",
            "procedure_rule",
            "episodic_event",
            "decision_record",
        ):
            subset = [m for m in mems if m.get("memory_type") == mtype]
            if not subset:
                continue
            lines = [
                "---",
                "strata_projection: true",
                scope_line(tenant_id, uid),
                f"memory_type: {mtype}",
                f"user_id: {uid}",
                f"generated: {date.today().isoformat()}",
                "read_only: true",
                "---",
                "",
                f"# {mtype} — {uid}",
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
            fp = directory / f"{mtype}.md"
            atomic_write(fp, "\n".join(lines))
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
