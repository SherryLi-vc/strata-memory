"""Read-only managed Markdown diagnostics for the default personal palace."""

import json
import os
import sys
import types
from datetime import date

import pytest

from strata_memory.config import Config, save_config
from strata_memory.ops import projection_state
from strata_memory.ops.inspection import inspect_local
from tests.test_cli_inspection import init, signature
from tests.test_cli_inspection import palace as palace


def _render(tenant_id, user_id, rows, *, generated):
    grouped = {}
    for row in rows:
        name = "L0_profile.md" if row["layer"] == "L0" else row["memory_type"] + ".md"
        grouped.setdefault(name, []).append(row)
    return {
        name: "\n".join(
            [
                projection_state.scope_line(tenant_id, user_id),
                "generated: " + generated,
                *(row["id"] + " " + row["fact_claim"] for row in group),
            ]
        )
        for name, group in grouped.items()
    }


def _compare(text, *, scope_line, filename, expected, deleted):
    if text is not None and (not text.startswith(scope_line + "\n") or "generated: " not in text):
        return "unverified", frozenset()
    if text is None and expected is None:
        return "current", frozenset()
    if text is None or expected is None:
        state = "stale"
    else:
        state = "current" if text == expected else "stale"
    # This test double deliberately supplies only IDs already scoped by the
    # canonical tombstone query. Production comparison validates managed IDs.
    hits = frozenset(key for key in deleted if text is not None and key in text)
    return state, hits


@pytest.fixture
def peers(monkeypatch):
    module = types.ModuleType("strata_memory.algorithms.markdown_check")
    module.compare = _compare
    monkeypatch.setitem(sys.modules, module.__name__, module)
    from strata_memory.ops import projection

    monkeypatch.setattr(projection, "render_user", _render, raising=False)


def _insert(store, *, tenant="", user="owner", kind="factual_truth", claim="private body"):
    return store.insert_memory(
        tenant_id=tenant,
        user_id=user,
        session_id="",
        memory_type=kind,
        fact_claim=claim,
        content_hash=claim + tenant + user,
        confidence=0.9,
        force_no_ttl=True,
    )


def _register(store, root, *scopes):
    registry = projection_state.registry_path(store)
    entries = []
    if registry.exists():
        entries = json.loads(registry.read_text(encoding="utf-8"))["entries"]
    for tenant, user in scopes:
        entry = {"root": str(root), "tenant_id": tenant, "user_id": user}
        if entry not in entries:
            entries.append(entry)
    registry.write_text(json.dumps({"version": 1, "entries": entries}), encoding="utf-8")
    projection = root / "projection"
    projection.mkdir(parents=True, exist_ok=True)
    (projection / ".strata-owner").write_text(projection_state.owner(store), encoding="utf-8")


def _publish(store, root, tenant, user, rows):
    _register(store, root, (tenant, user))
    rendered = _render(tenant, user, rows, generated=date.today().isoformat())
    directory = projection_state.user_dir(root, tenant, user)
    directory.mkdir(parents=True, exist_ok=True)
    for name, text in rendered.items():
        (directory / name).write_text(text, encoding="utf-8")
    return rendered


def test_absent_projection_is_not_registered_and_untouched(palace):
    init(palace)
    before = signature(palace)
    report = inspect_local("rules", user_id="owner")
    assert report["status"] == "ok"
    assert report["markdown"] == {
        "status": "not_registered",
        "coverage": "default_root_only",
        "residue": None,
        "stale_files": None,
    }
    assert "markdown_default" not in report["deletion_checks"]
    assert "MRC-014" not in report["counts"]
    assert signature(palace) == before


def test_current_stale_and_deleted_residue(palace, peers):
    store = init(palace)
    row = _insert(store)
    _publish(store, palace, "", "owner", [row])
    before = signature(palace)
    current = inspect_local("rules", user_id="owner")
    assert signature(palace) == before
    assert current["status"] == "ok"
    assert current["markdown"] == {
        "status": "checked",
        "coverage": "default_root_only",
        "residue": 0,
        "stale_files": 0,
    }
    assert current["deletion_checks"] == ["canonical", "markdown_default"]
    assert current["counts"]["MRC-014"] == 0

    path = projection_state.user_dir(palace, "", "owner") / "L0_profile.md"
    path.write_text(path.read_text(encoding="utf-8") + "\nlocal edit", encoding="utf-8")
    stale = inspect_local("rules", user_id="owner")
    assert stale["status"] == "issues" and stale["markdown"]["stale_files"] == 1
    assert stale["counts"]["MRC-014"] == 1
    sample = stale["issues"][-1]
    assert sample["affected_ref"] == "markdown"
    assert sample["severity"] == "warning" and sample["recommendation"] == "rebuild_projection"

    store.delete_ids([row["id"]], user_id="owner")
    residue = inspect_local("rules", user_id="owner")
    assert residue["markdown"]["residue"] == 1
    assert residue["counts"]["MRC-007"] == 1
    residue_sample = next(issue for issue in residue["issues"] if issue["rule_id"] == "MRC-007")
    assert residue_sample["severity"] == "critical"
    assert residue_sample["recommendation"] == "isolate_projection"
    assert row["id"] not in str(residue) and row["fact_claim"] not in str(residue)


def test_same_user_in_empty_and_nonempty_tenants(palace, peers):
    store = init(palace)
    empty = _insert(store, tenant="", claim="empty tenant only")
    acme = _insert(store, tenant="acme", claim="acme tenant only")
    _publish(store, palace, "", "owner", [empty])
    _publish(store, palace, "acme", "owner", [acme])
    for tenant in ("", "acme"):
        save_config(Config(palace_path=str(palace), tenant_id=tenant))
        report = inspect_local("rules", user_id="owner")
        assert report["status"] == "ok" and report["markdown"]["status"] == "checked"
        assert report["rows"] == 1


def test_oversized_selected_fields_fail_before_render(palace, peers, monkeypatch):
    store = init(palace)
    row = _insert(store)
    _publish(store, palace, "", "owner", [row])
    with store._conn() as db:
        db.execute("UPDATE memories SET detail=? WHERE id=?", ("x" * (8 * 1024 * 1024), row["id"]))
    from strata_memory.ops import projection

    def forbidden(*args, **kwargs):
        raise AssertionError("renderer fetched oversized rows")

    monkeypatch.setattr(projection, "render_user", forbidden)
    report = inspect_local("rules", user_id="owner")
    assert report["status"] == "degraded"
    assert report["markdown"]["status"] == "unavailable"
    assert report["markdown"]["residue"] is None and report["markdown"]["stale_files"] is None


def test_absent_dependency_table_is_not_clean(palace, peers):
    store = init(palace)
    row = _insert(store, kind="episodic_event")
    with store._conn() as db:
        db.execute("DROP TABLE memory_annotations")
    row = store.get_by_id(row["id"])
    _publish(store, palace, "", "owner", [row])
    report = inspect_local("rules", user_id="owner")
    assert report["status"] == "degraded" and report["markdown"]["status"] == "unavailable"


def test_missing_compare_peer_is_not_clean(palace):
    store = init(palace)
    row = _insert(store)
    _publish(store, palace, "", "owner", [row])
    report = inspect_local("rules", user_id="owner")
    assert report["status"] == "degraded" and report["markdown"]["status"] == "unavailable"


@pytest.mark.parametrize("kind", ["legacy", "foreign_scope", "temporary"])
def test_unverified_artifacts_are_unavailable(palace, peers, kind):
    store = init(palace)
    row = _insert(store)
    _publish(store, palace, "", "owner", [row])
    path = projection_state.user_dir(palace, "", "owner") / "L0_profile.md"
    if kind == "legacy":
        path.write_text("legacy private text", encoding="utf-8")
    elif kind == "foreign_scope":
        path.write_text(path.read_text(encoding="utf-8").replace('["", "owner"]', '["other", "owner"]'))
    else:
        projection_state.temp_path(path).write_text("partial", encoding="utf-8")
    report = inspect_local("rules", user_id="owner")
    assert report["status"] == "degraded"
    assert report["markdown"] == {
        "status": "unavailable",
        "coverage": "default_root_only",
        "residue": None,
        "stale_files": None,
    }
    assert "private" not in str(report)


@pytest.mark.parametrize("kind", ["link", "fifo"])
def test_non_regular_managed_file_is_unavailable(palace, peers, tmp_path, kind):
    store = init(palace)
    row = _insert(store)
    _publish(store, palace, "", "owner", [row])
    path = projection_state.user_dir(palace, "", "owner") / "L0_profile.md"
    path.unlink()
    if kind == "link":
        external = tmp_path / "external"
        external.write_text("do not read", encoding="utf-8")
        path.symlink_to(external)
    else:
        os.mkfifo(path)
    report = inspect_local("rules", user_id="owner")
    assert report["status"] == "degraded" and report["markdown"]["status"] == "unavailable"


def test_change_and_read_errors_are_contained(palace, peers, monkeypatch):
    store = init(palace)
    row = _insert(store)
    _publish(store, palace, "", "owner", [row])
    path = projection_state.user_dir(palace, "", "owner") / "L0_profile.md"
    from strata_memory.ops import projection

    def changed(*args, **kwargs):
        result = _render(*args, **kwargs)
        path.write_text("changed during inspection", encoding="utf-8")
        return result

    monkeypatch.setattr(projection, "render_user", changed)
    report = inspect_local("rules", user_id="owner")
    assert report["status"] == "degraded" and report["markdown"]["status"] == "unavailable"
    assert "changed during inspection" not in str(report)

    path.write_text(_render("", "owner", [row], generated=date.today().isoformat())["L0_profile.md"])
    original_open = os.open

    def denied(target, *args, **kwargs):
        if target == path:
            raise PermissionError("private operating system detail")
        return original_open(target, *args, **kwargs)

    monkeypatch.setattr(os, "open", denied)
    report = inspect_local("rules", user_id="owner")
    assert report["status"] == "degraded" and report["markdown"]["status"] == "unavailable"
    assert "private operating system detail" not in str(report)
    assert str(palace) not in str(report)
