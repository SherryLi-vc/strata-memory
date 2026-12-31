import json
import subprocess
from pathlib import Path

import pytest

from strata_memory.application import host_pack, project_view
from strata_memory.application.host_bridge import _Bridge
from strata_memory.ops import context_brief, handoff_changes
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import run
from tests.test_host_release import release as release
from tests.test_project_view import project as project


def v2(obj, module="billing"):
    obj.update(version=2, module=module)
    for row in obj["facts"]:
        row["module"] = module
    obj["facts"][0].update(field="term", ref="deployment")


def test_project_and_module_do_not_alias(args, release):
    obj, path, publish = release
    v2(obj)
    session = run(*args, "--module", "billing", *publish())["session"]
    bridge = _Bridge(session)
    assert bridge.scope[2] == "demo"
    payload, _ = host_pack.compose(session, "handoff", 16000, 0, len)
    packet = json.loads(payload)
    assert packet["blocks"]["project"]["module"] == "billing"
    (item,) = packet["blocks"]["term"]["items"]
    assert item["text"] == "Make deployments reversible."
    assert item["citation"]["line"] == 2 and item["ref"] == "deployment"
    assert b"neighbor private" not in payload
    for lang, title in (("zh", "术语"), ("en", "Glossary")):
        brief = context_brief.render(packet, lang)
        assert title in brief and item["text"] in brief
    with pytest.raises(ValueError):
        host_pack.compose(session, "handoff", 16000, 0, lambda raw: 17000 if "term" in json.loads(raw)["blocks"] else 1)
    path.chmod(0o600)
    path.write_text("{}")
    with pytest.raises(ValueError):
        host_pack.compose(session, "handoff", 16000, 0, len)


@pytest.mark.parametrize(
    "bad", ["mismatch", "row", "project", "legacy", "unknown", "self", "missing", "action", "legacy_term"]
)
def test_denied_before_seed(args, release, bad):
    obj, _, publish = release
    v2(obj)
    option = ["--module", "billing"]
    if bad == "mismatch":
        option[-1] = "library"
    elif bad == "row":
        obj["facts"][0]["module"] = "library"
    elif bad == "project":
        obj["project"] = "library"
    elif bad == "legacy":
        del obj["module"]
        obj.update(version=1, facts=[])
    elif bad == "unknown":
        obj.update(version=3)
    elif bad == "self":
        obj["facts"][0]["reviewer"] = "owner"
    elif bad == "missing":
        del obj["module"]
    elif bad == "action":
        option.extend(["--require", "edit=fact:term:deployment"])
    elif bad == "legacy_term":
        option = []
        v2(obj, "demo")
        del obj["module"]
        obj.update(version=1)
    with pytest.raises(ValueError):
        run(*args, *option, *publish())
    assert not Path(args[4]).exists()


def test_same_module_reissue(args, release, monkeypatch):
    from tests.test_host_release import test_reissue

    obj, _, _ = release
    v2(obj)
    args.extend(["--module", "billing"])
    # Reuse the entire transfer with a simulated editor and real Git,
    # including revision advancement and the withdrawal of the earlier fact.
    test_reissue(args, release, monkeypatch)
    current = run("status", "--state", args[4])["session"]
    packet = json.loads(host_pack.compose(current, "handoff", 16000, 0, len)[0])
    assert packet["blocks"]["project"]["module"] == "billing"
    assert packet["blocks"]["term"] == dict(state="unknown", items=[])


def test_reject_downgrade(args, release):
    from strata_memory.application.host_release import load

    obj, path, publish = release
    flags = publish()
    import os

    with pytest.raises(ValueError, match="RELEASE_UNAVAILABLE"):
        load(
            Path(args[2]),
            Path(args[4]),
            ("personal", str(os.getuid()), "demo", "repair", "personal-cli-v1"),
            obj["sources"],
            path,
            flags[-1],
            module="demo",
            minimum=2,
        )


# UX-WATCH-31 SOLO: the real watch_module (WATCH-VIEW-31) is absent until the
# supervisor merges it, so only that late lookup is replaced. Everything else
# (grant, Git repository, read-only view) is real.


def _watch(monkeypatch, outcome, calls=None):
    """Replace the late lookup only; record what the SDK passed through."""

    def watch(config, *, module, cursor_dir, sequence):
        if calls is not None:
            calls.append((config, module, cursor_dir, sequence))
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome() if callable(outcome) else outcome

    monkeypatch.setattr(project_view, "watch_module", watch, raising=False)


def _view(path):
    return json.loads(json.dumps(_Bridge(path).project_context()))


def _unavailable(result):
    assert result == {"event": "unavailable", "next_action": "recheck_access"}


def test_module_update_initial_hint_is_advisory_only(project, tmp_path, monkeypatch):
    repo, host, _, _, grant = project
    path, _ = grant()
    cursor = tmp_path / "cursor"
    calls = []
    view = _view(path)
    assert view["changes"]["state"] == "initial"
    _watch(monkeypatch, lambda: dict(event="initial", sequence=1, view=view), calls)
    before = sorted(p.name for p in host.iterdir())
    raw = path.read_bytes()
    result = handoff_changes.module_update(path, module="core", cursor_dir=cursor, sequence=1)
    assert result == dict(
        event="initial",
        sequence=1,
        module="core",
        next_action="inspect",
        fields=dict(goal="known", stage="known", constraint="known", risk="unknown"),
        direct=[],
        recheck=[],
        moved=[],
        removed=[],
        file_only=[],
    )
    # The exact config, module, cursor directory and ordinal reach the lookup once.
    assert calls == [(path, "core", cursor, 1)]
    assert calls[0][0] is path and calls[0][2] is cursor
    # Output lists are copies, never the view's own mutable lists.
    assert result["direct"] is not view["changes"]["direct"]
    text = json.dumps(result)
    assert not any(x in text for x in ["Restore work safely", "Require review", "api.py", str(repo), str(host)])
    assert not any(x in text for x in ["hidden", "private", "known items", "sha", "citation"])
    # No grant, truth, repository or cursor writes from the SDK itself.
    assert sorted(p.name for p in host.iterdir()) == before and path.read_bytes() == raw
    assert not (host / "journal.sqlite").exists() and not cursor.exists()
    status = subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, check=True)
    assert status.stdout == b""


def test_module_update_string_config_and_optional_term(project, monkeypatch):
    _, host, _, _, grant = project
    path, _ = grant()
    view = _view(path)
    view["fields"]["term"] = {"state": "disputed", "items": []}
    _watch(monkeypatch, lambda: dict(event="repeat", sequence=4, view=view))
    result = handoff_changes.module_update(str(path), module="core", cursor_dir=host / "cursor", sequence=4)
    assert result["fields"] == dict(goal="known", stage="known", constraint="known", risk="unknown", term="disputed")
    assert result["next_action"] == "inspect" and result["event"] == "repeat"
    assert list(result) == [
        "event",
        "sequence",
        "module",
        "next_action",
        "fields",
        "direct",
        "recheck",
        "moved",
        "removed",
        "file_only",
    ]


@pytest.mark.parametrize(
    "event,patch,action",
    [
        ("next", {}, "inspect"),
        ("repeat", {}, "inspect"),
        ("initial", dict(state="initial"), "inspect"),
        ("next", dict(direct=["api"]), "review_impact"),
        ("next", dict(recheck=["check"]), "review_impact"),
        ("next", dict(moved=["api"]), "review_impact"),
        ("next", dict(removed=["check"]), "review_impact"),
        ("next", dict(direct=["api"], recheck=["check"]), "review_impact"),
        ("gap", dict(direct=["api"], recheck=["check"]), "review_snapshot"),
        ("refresh", dict(direct=["api"], moved=["doc"]), "review_snapshot"),
        ("gap", {}, "review_snapshot"),
        ("refresh", {}, "review_snapshot"),
    ],
)
def test_module_update_actions(project, monkeypatch, event, patch, action):
    _, host, _, _, grant = project
    path, _ = grant()
    view = _view(path)
    changes = dict(state="compared", direct=[], recheck=[], interfaces={})
    changes.update(patch)
    view["changes"] = changes
    _watch(monkeypatch, lambda: dict(event=event, sequence=9, view=view))
    result = handoff_changes.module_update(path, module="core", cursor_dir=host / "c", sequence=9)
    assert result["next_action"] == action and result["event"] == event
    assert result["fields"] == dict(goal="known", stage="known", constraint="known", risk="unknown")
    assert result["direct"] == patch.get("direct", [])
    assert result["recheck"] == patch.get("recheck", [])
    assert result["moved"] == patch.get("moved", [])
    assert result["removed"] == patch.get("removed", [])
    assert result["file_only"] == []


def test_module_update_file_only_sorted_aliases(project, monkeypatch):
    _, host, _, _, grant = project
    path, _ = grant()
    view = _view(path)
    view["changes"] = dict(
        state="compared",
        direct=["check", "api", "doc", "policy"],
        recheck=["api"],
        interfaces={
            "doc": {"level": "file"},
            "policy": {"level": "file"},
            "check": {"level": "removed"},
            "api": {"level": "python_signatures", "added": 0, "removed": 1, "changed": 0},
        },
    )
    _watch(monkeypatch, lambda: dict(event="next", sequence=2, view=view))
    result = handoff_changes.module_update(path, module="core", cursor_dir=host / "c", sequence=2)
    assert result["file_only"] == ["doc", "policy"]
    assert result["next_action"] == "review_impact"
    assert result["direct"] == ["check", "api", "doc", "policy"] and result["recheck"] == ["api"]
    # The view itself is never reordered or mutated.
    assert view["changes"]["direct"] == ["check", "api", "doc", "policy"]
    assert view["changes"]["interfaces"]["api"]["level"] == "python_signatures"


def test_module_update_base_changed_drops_every_alias(project, monkeypatch):
    _, host, _, _, grant = project
    path, _ = grant()
    view = _view(path)
    view["fields"]["term"] = {"state": "known", "items": []}
    view["changes"] = dict(
        state="base_changed",
        direct=["api"],
        recheck=["check"],
        moved=["doc"],
        removed=["policy"],
        interfaces={"api": {"level": "file"}},
    )
    _watch(monkeypatch, lambda: dict(event="next", sequence=7, view=view))
    result = handoff_changes.module_update(str(path), module="core", cursor_dir=host / "c", sequence=7)
    assert result == dict(
        event="next",
        sequence=7,
        module="core",
        next_action="refresh_baseline",
        fields=dict(goal="verify", stage="verify", constraint="verify", risk="verify", term="verify"),
        direct=[],
        recheck=[],
        moved=[],
        removed=[],
        file_only=[],
    )
    assert view["changes"]["direct"] == ["api"] and view["fields"]["goal"]["state"] == "known"


@pytest.mark.parametrize(
    "bad",
    [
        "absent",
        "revoked",
        "crash",
        "extra_key",
        "missing_key",
        "event",
        "module",
        "sequence",
        "bool_sequence",
        "view_state",
        "view_module",
        "changes_state",
        "field_state",
        "extra_field",
        "missing_field",
        "alias_type",
        "alias_path",
        "alias_duplicate",
        "moved_shape",
        "interfaces_shape",
        "level",
        "not_dict",
    ],
)
def test_module_update_invalid_hint_fails_closed(project, monkeypatch, bad):
    _, host, _, _, grant = project
    path, _ = grant()
    view = _view(path)
    result = dict(event="next", sequence=3, view=view)
    sequence = 3
    if bad == "absent":
        monkeypatch.delattr(project_view, "watch_module", raising=False)
    elif bad == "revoked":
        _watch(monkeypatch, ValueError("WATCH_UNAVAILABLE"))
    elif bad == "crash":
        _watch(monkeypatch, RuntimeError("secret diagnostic /private/cursor"))
    elif bad == "extra_key":
        result["extra"] = 1
    elif bad == "missing_key":
        del result["view"]
    elif bad == "event":
        result["event"] = "delivered"
    elif bad == "module":
        view["module"] = "other"
    elif bad == "sequence":
        result["sequence"] = 4
    elif bad == "bool_sequence":
        # True compares equal to 1, but is not a plain int ordinal.
        result["sequence"] = True
        sequence = 1
    elif bad == "view_state":
        view["state"] = "unavailable"
    elif bad == "view_module":
        del view["module"]
    elif bad == "changes_state":
        view["changes"]["state"] = "workspace_review"
    elif bad == "field_state":
        view["fields"]["goal"]["state"] = "Restore work safely"
    elif bad == "extra_field":
        view["fields"]["notes"] = {"state": "known", "items": []}
    elif bad == "missing_field":
        del view["fields"]["risk"]
    elif bad == "alias_type":
        view["changes"]["direct"] = ["api", 3]
    elif bad == "alias_path":
        view["changes"]["direct"] = ["../api"]
    elif bad == "alias_duplicate":
        view["changes"]["recheck"] = ["check", "check"]
    elif bad == "moved_shape":
        view["changes"]["moved"] = "api"
    elif bad == "interfaces_shape":
        view["changes"]["interfaces"] = ["api"]
    elif bad == "level":
        view["changes"]["interfaces"] = {"api": {"level": "text of signature"}}
    elif bad == "not_dict":
        result = {"state": "unavailable"}
    if bad not in ("absent", "revoked", "crash"):
        _watch(monkeypatch, result)
    raw = path.read_bytes()
    output = handoff_changes.module_update(path, module="core", cursor_dir=host / "c", sequence=sequence)
    _unavailable(output)
    text = json.dumps(output)
    assert not any(x in text for x in ["WATCH_UNAVAILABLE", "secret", "private", "Restore", "api"])
    assert path.read_bytes() == raw and not (host / "c").exists()


@pytest.mark.parametrize(
    "module,sequence",
    [
        ("core", 0),
        ("core", -1),
        ("core", True),
        ("core", 2**63),
        ("core", 1.0),
        ("core", "1"),
        ("core", None),
        (None, 1),
        ("", 1),
        ("a b", 1),
        ("core/x", 1),
        (b"core", 1),
        (1, 1),
    ],
)
def test_module_update_rejects_bad_arguments_before_lookup(project, monkeypatch, module, sequence):
    _, host, _, _, grant = project
    path, _ = grant()
    calls = []
    _watch(monkeypatch, ValueError("must not be called"), calls)
    raw = path.read_bytes()
    _unavailable(handoff_changes.module_update(path, module=module, cursor_dir=host / "c", sequence=sequence))
    assert calls == [] and path.read_bytes() == raw and not (host / "c").exists()


# JOIN-31: the real WATCH-VIEW-31 watch_module under the real UX-WATCH-31
# module_update, over the actual moved/removed repository and a real inspect
# grant. No mocks: grant, Git, private cursor directory and view are all live.


def test_join31_module(project, tmp_path):
    import os

    from strata_memory.application.host_grant import revoke_session
    from tests.test_project_view import _move

    repo, host, git, _, _ = project
    config, pin = _move(project)()
    cursors = tmp_path / "join31-cursors"
    cursors.mkdir(mode=0o700)
    update = handoff_changes.module_update
    grant_bytes = config.read_bytes()

    def porcelain():
        return subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, check=True).stdout

    def cursor():
        files = sorted(p.name for p in cursors.iterdir())
        assert len(files) == 1
        path = cursors / files[0]
        info = path.lstat()
        assert os.path.stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_mode & 0o777 == 0o600
        return path.read_bytes()

    def no_plaintext(text):
        return (
            not any(
                marker in text
                for marker in (
                    "api.py",
                    "new.py",
                    "policy.md",
                    "goal.md",
                    "Restore work safely",
                    "Require review",
                    "Green",
                    "Old",
                )
            )
            and str(tmp_path) not in text
        )

    staged = porcelain()
    assert b"new.py" in staged and b"policy.md" in staged

    result = update(config, module="core", cursor_dir=cursors, sequence=1)
    # First decisive assertion: the live watch opens this stream at ordinal 1.
    assert result["event"] == "initial"
    assert result["sequence"] == 1 and result["module"] == "core"
    # A moved api, a removed policy and the affected check all need review.
    assert result["moved"] == ["api"] and result["removed"] == ["policy"]
    assert result["direct"] == ["api", "check", "policy"] and result["recheck"] == ["api", "check", "policy"]
    assert result["file_only"] == [] and result["next_action"] == "review_impact"
    assert result["fields"] == dict(goal="known", stage="verify", constraint="verify", risk="unknown")
    assert no_plaintext(json.dumps(result))
    raw = cursor()
    assert len(raw) <= 1024 and set(json.loads(raw)) == {"version", "stream", "sequence", "observation"}
    assert json.loads(raw)["sequence"] == 1 and no_plaintext(raw.decode("ascii")) and b"core" not in raw

    # Reopening the same ordinal recomputes but rewrites nothing.
    again = update(config, module="core", cursor_dir=cursors, sequence=1)
    assert again == dict(result, event="repeat") and cursor() == raw

    # A skipped ordinal is only a hint to review the snapshot again.
    gap = update(config, module="core", cursor_dir=cursors, sequence=3)
    assert gap["event"] == "gap" and gap["sequence"] == 3 and gap["next_action"] == "review_snapshot"
    assert gap["moved"] == ["api"] and gap["removed"] == ["policy"] and no_plaintext(json.dumps(gap))
    advanced = cursor()
    assert json.loads(advanced)["sequence"] == 3

    # A lower ordinal is refused without rolling the watermark back.
    _unavailable(update(config, module="core", cursor_dir=cursors, sequence=2))
    assert cursor() == advanced
    assert update(config, module="core", cursor_dir=cursors, sequence=3)["event"] == "repeat"
    assert config.read_bytes() == grant_bytes and porcelain() == staged

    # Checking out another branch hides every alias derived from the old baseline.
    git("switch", "-q", "-c", "join31-elsewhere")
    hidden = update(config, module="core", cursor_dir=cursors, sequence=4)
    assert hidden["event"] == "next" and hidden["next_action"] == "refresh_baseline"
    assert hidden["fields"] == dict(goal="verify", stage="verify", constraint="verify", risk="verify")
    assert hidden["direct"] == hidden["recheck"] == hidden["moved"] == hidden["removed"] == hidden["file_only"] == []
    assert "api" not in json.dumps(hidden) and "policy" not in json.dumps(hidden)
    revoked_mark = cursor()

    # Revoking the grant stops delivery and leaves the cursor untouched.
    revoke_session(host, pin)
    _unavailable(update(config, module="core", cursor_dir=cursors, sequence=5))
    assert cursor() == revoked_mark
