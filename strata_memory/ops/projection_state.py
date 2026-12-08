"""Ownership and lifecycle of disposable Markdown snapshots.

The SQLite writer lock orders snapshot publication against authoritative deletion.
The registry contains paths/scopes only, never memory text. Keep it with the DB.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

from ..storage.truth_store import TruthStore

NAMES = (
    "L0_profile.md",
    "factual_truth.md",
    "user_preference.md",
    "procedure_rule.md",
    "episodic_event.md",
    "decision_record.md",
)


def owner(store: TruthStore) -> str:
    return hashlib.sha256(str(store.db_path.resolve()).encode()).hexdigest()


def registry_path(store: TruthStore) -> Path:
    return store.db_path.with_name(store.db_path.name + ".projection_registry.json")


def safe_path(path: Path) -> Path:
    path = Path(os.path.abspath(path))
    for part in (*reversed(path.parents), path):
        if part.is_symlink():
            raise ValueError("Projection paths must not contain symbolic links")
    return path


@contextmanager
def locked_registry(store: TruthStore):
    with store._conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        path = registry_path(store)
        if path.is_symlink():
            raise ValueError("Projection registry must not be a symbolic link")
        data = json.loads(path.read_text()) if path.exists() else {"version": 1, "entries": []}
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("entries"), list):
            raise ValueError("Invalid projection registry")
        for entry in data["entries"]:
            if (
                not isinstance(entry, dict)
                or set(entry) != {"root", "tenant_id", "user_id"}
                or not all(isinstance(v, str) for v in entry.values())
                or not entry["user_id"]
                or not Path(entry["root"]).is_absolute()
            ):
                raise ValueError("Invalid projection registry entry")
        yield data["entries"]


def save_registry(store: TruthStore, entries: list[dict]) -> None:
    path = registry_path(store)
    # No fact text in this temporary file; serialize under the database lock.
    fd, name = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"version": 1, "entries": entries}, stream, ensure_ascii=False)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def bind_root(store: TruthStore, root: Path, *, create: bool) -> Path:
    root = safe_path(root)
    proj = safe_path(root / "projection")
    marker = safe_path(proj / ".strata-owner")
    if create:
        proj.mkdir(parents=True, exist_ok=True)
        try:
            with marker.open("x", encoding="utf-8") as stream:
                stream.write(owner(store))
        except FileExistsError:
            pass
    if not marker.is_file() or marker.read_text() != owner(store):
        raise ValueError("Projection root is not owned by this database")
    return root


def component(value: str) -> str:
    if not value:
        raise ValueError("Projection user must not be empty")
    encoded = quote(value, safe="")
    return encoded.replace(".", "%2E") if encoded in {".", ".."} else encoded


def user_dir(root: Path, tenant_id: str, user_id: str) -> Path:
    proj = root / "projection"
    if tenant_id:
        proj = proj / "tenants" / component(tenant_id)
    return safe_path(proj / "users" / component(user_id))


def scope_line(tenant_id: str, user_id: str) -> str:
    return "strata_scope: " + json.dumps([tenant_id, user_id], ensure_ascii=True)


def temp_path(path: Path) -> Path:
    return path.with_name("." + path.name + ".strata-tmp")


def check_file(path: Path, marker: str) -> None:
    safe_path(path)
    if path.exists():
        if not path.is_file():
            raise ValueError("Projection target is not a regular file")
        with path.open(encoding="utf-8") as stream:
            header = [stream.readline().rstrip("\n") for _ in range(8)]
        if marker not in header or (marker.startswith("strata_scope:") and "strata_projection: true" not in header):
            raise ValueError("Unmanaged or mismatched projection file")


def scope_paths(root: Path, tenant_id: str, user_id: str) -> list[Path]:
    directory = user_dir(root, tenant_id, user_id)
    return [p for name in NAMES for p in (directory / name, temp_path(directory / name))]


def check_scope(root: Path, tenant_id: str, user_id: str) -> None:
    for path in scope_paths(root, tenant_id, user_id):
        check_file(path, scope_line(tenant_id, user_id))


class IncompleteCleanup(OSError):
    """Carry only confirmed progress, not filesystem exception details."""

    def __init__(self, removed: int):
        super().__init__("Projection cleanup incomplete")
        self.removed = removed


def remove_scope(root: Path, tenant_id: str, user_id: str) -> int:
    check_scope(root, tenant_id, user_id)
    removed = 0
    for path in scope_paths(root, tenant_id, user_id):
        if path.exists():
            try:
                path.unlink()
            except OSError as exc:
                raise IncompleteCleanup(removed) from exc
            removed += 1
    return removed


def atomic_write(path: Path, text: str) -> None:
    safe_path(path)
    temporary = safe_path(temp_path(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    # An interrupted temporary file is checked/removed by the next reconciliation.
    with temporary.open("x", encoding="utf-8") as stream:
        stream.write(text)
    os.replace(temporary, path)


def cleanup_projections(store: TruthStore, *, tenant_id: str, user_id: str) -> dict:
    removed = 0
    failed = False
    try:
        with locked_registry(store) as entries:
            matches = [e for e in entries if e["tenant_id"] == tenant_id and e["user_id"] == user_id]
            # Pre-registry standard snapshots cannot be silently certified clean.
            if store.db_path.name == "strata.db" and store.db_path.parent.name == "truth":
                default = Path(os.path.abspath(store.db_path.parent.parent))
                projection = default / "projection"
                if not any(e["root"] == str(default) for e in entries):
                    if projection.is_symlink() or (
                        projection.exists() and (not projection.is_dir() or any(projection.iterdir()))
                    ):
                        failed = True
            # A root registered for another user does not prove old files for
            # this user were migrated. Do not certify untracked scoped files.
            for root_name in {e["root"] for e in entries}:
                if not any(e["root"] == root_name for e in matches):
                    if any(p.exists() or p.is_symlink() for p in scope_paths(Path(root_name), tenant_id, user_id)):
                        failed = True
                if tenant_id:
                    # Old tenant-blind layouts cannot be assigned to a tenant.
                    try:
                        check_scope(Path(root_name), "", user_id)
                    except (OSError, ValueError):
                        failed = True
            for entry in matches:
                try:
                    root = bind_root(store, Path(entry["root"]), create=False)
                    removed += remove_scope(root, tenant_id, user_id)
                except IncompleteCleanup as exc:
                    removed += exc.removed
                    failed = True
                except (OSError, ValueError):
                    failed = True
            status = "error" if failed else ("ok" if matches else "not_registered")
    except Exception:
        # Deletion has already committed. Never hide that fact or expose raw paths.
        status = "error"
    return {"status": status, "files_removed": removed}
