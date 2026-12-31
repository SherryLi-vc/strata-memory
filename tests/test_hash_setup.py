"""SM-015 personal-hash/1: ``setup --offline-hash`` and ``setup --capabilities``.

HASH-RUNTIME (``ops.hash_host``) and HASH-RENDER (``ops.host_profile``) live on
other branches. Both are stubbed through ``sys.modules`` so the CLI wiring, the
usage gates, the read-only check and the error containment are tested here
without them; the absent-dependency cases stub the installed modules first and
then halt only the listed imports. Nothing launches a process, a model or a host.
"""

import json
import os
import sys
import types

import pytest

from strata_memory import cli
from strata_memory.ops.setup_host import render_setup

HOSTS = ("claude-code", "codex")
RUNTIME = "strata_memory.ops.hash_host"
PROFILE = "strata_memory.ops.host_profile"
SECRET = "/no/user/private-palace"
UNAVAILABLE = "HASH_HOST_UNAVAILABLE\n"


def caps(host):
    """The exact personal-hash/1 description for one host."""
    return dict(
        schema="personal-hash/1",
        host=host,
        format="json" if host == "claude-code" else "toml",
        transport="stdio",
        profile="personal",
        backend="hashing",
        semantic=False,
        model_calls=False,
        automatic_setup=False,
        per_action_interception=False,
        requires=["installed_package", "private_palace", "posix"],
    )


def rendered(host, executable, palace):
    return json.dumps({"command": executable, "args": ["-I", "-m", "strata_memory.ops.hash_host", palace]})


@pytest.fixture
def stubs(monkeypatch):
    calls = {"validate": [], "render": [], "capabilities": [], "fail": {}}
    runtime, profile = types.ModuleType(RUNTIME), types.ModuleType(PROFILE)

    def validate_palace(palace):
        calls["validate"].append(palace)
        if "validate" in calls["fail"]:
            raise calls["fail"]["validate"]
        return "/canonical" + palace

    def render_hash(host, *, executable, palace):
        calls["render"].append((host, executable, palace))
        if "render" in calls["fail"]:
            raise calls["fail"]["render"]
        return rendered(host, executable, palace)

    def capabilities(host):
        calls["capabilities"].append(host)
        if "capabilities" in calls["fail"]:
            raise calls["fail"]["capabilities"]
        return caps(host)

    runtime.validate_palace = validate_palace
    profile.render_hash = render_hash
    profile.capabilities = capabilities
    monkeypatch.setitem(sys.modules, RUNTIME, runtime)
    monkeypatch.setitem(sys.modules, PROFILE, profile)
    return calls


def run(monkeypatch, capsys, *flags):
    """Go through the real ``main`` dispatcher; return (code, stdout, stderr)."""
    monkeypatch.setattr(sys, "argv", ["strata-memory-mcp", "setup", *flags])
    code = 0
    try:
        cli.main()
    except SystemExit as err:
        code = err.code
    out, err = capsys.readouterr()
    return code, out, err


@pytest.mark.parametrize("host", HOSTS)
def test_capabilities_prints_profile_only(monkeypatch, capsys, stubs, host):
    for order in (("--capabilities", "--host", host), ("--host", host, "--capabilities")):
        code, out, err = run(monkeypatch, capsys, *order)
        assert code == 0 and err == ""
        assert json.loads(out) == caps(host) and out.endswith("\n")
    assert stubs["capabilities"] == [host, host]
    # No palace is validated, rendered or even requested.
    assert stubs["validate"] == [] and stubs["render"] == []


@pytest.mark.parametrize("host", HOSTS)
def test_offline_hash_prints_exact_rendered_text(monkeypatch, capsys, stubs, host):
    code, out, err = run(monkeypatch, capsys, "--palace", SECRET, "--host", host, "--offline-hash")
    assert code == 0 and err == ""
    # Exact str reaches the validator; its canonical result and this interpreter reach the renderer.
    assert stubs["validate"] == [SECRET] and type(stubs["validate"][0]) is str
    assert stubs["render"] == [(host, sys.executable, "/canonical" + SECRET)]
    assert out == rendered(host, sys.executable, "/canonical" + SECRET)
    assert stubs["capabilities"] == []


def test_check_is_read_only_and_prints_no_path(monkeypatch, capsys, stubs, tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    before = sorted(p.name for p in tmp_path.iterdir())
    environ = dict(os.environ)
    code, out, err = run(monkeypatch, capsys, "--check", "--offline-hash", "--palace", str(palace), "--host", "codex")
    assert code == 0 and err == ""
    assert json.loads(out) == dict(status="ready", **caps("codex"))
    assert set(json.loads(out)) == {"status", *caps("codex")}
    # Compatible storage and rendering only: no path, no interpreter, no launch, no write.
    assert str(tmp_path) not in out and str(palace) not in out and sys.executable not in out
    assert stubs["render"] == [("codex", sys.executable, "/canonical" + str(palace))]
    assert sorted(p.name for p in tmp_path.iterdir()) == before and list(palace.iterdir()) == []
    assert dict(os.environ) == environ


BAD = [
    ["--offline-hash", "--palace", SECRET],
    ["--offline-hash"],
    ["--capabilities"],
    ["--offline-hash", "--host", "cursor", "--palace", SECRET],
    ["--offline-hash", "--host", "claude-desktop", "--palace", SECRET],
    ["--capabilities", "--host", "cursor"],
    ["--capabilities", "--host", "claude-desktop"],
    ["--offline-hash", "--host", "claude-code"],
    ["--offline-hash", "--host", "codex", "--palace"],
    ["--offline-hash", "--host", "codex", "--palace", "-" + SECRET],
    ["--offline-hash", "--host", "--palace", SECRET],
    ["--offline-hash", "--host", "codex", "--palace", SECRET, "--e5-dir", "/tmp/assets"],
    ["--offline-hash", "--host", "codex", "--palace", SECRET, "--session", "/tmp/grant.json"],
    ["--offline-hash", "--host", "codex", "--palace", SECRET, "--verify-save"],
    ["--offline-hash", "--host", "codex", "--palace", SECRET, "--capabilities"],
    ["--offline-hash", "--host", "codex", "--palace", SECRET, "--offline-hash"],
    ["--offline-hash", "--host", "codex", "--palace", SECRET, "--purpose", "review"],
    ["--offline-hash", "--host", "codex", "--palace", SECRET, "--total", "1"],
    ["--offline-hash", "--host", "codex", "--palace", SECRET, "--unknown"],
    ["--capabilities", "--host", "codex", "--palace", SECRET],
    ["--capabilities", "--host", "codex", "--check"],
    ["--capabilities", "--host", "codex", "--capabilities"],
    ["--capabilities", "--host", "codex", "--session", "/tmp/grant.json"],
    ["--capabilities", "--host", "codex", "--verify-save"],
    ["--capabilities", "--host", "codex", "--offline-hash", "--palace", SECRET],
    ["--capabilities", "--host", "codex", "--e5-dir", "/tmp/assets"],
]


@pytest.mark.parametrize("flags", BAD)
def test_invalid_combinations_use_usage_without_echo(monkeypatch, capsys, stubs, flags):
    code, out, err = run(monkeypatch, capsys, *flags)
    assert code == 2 and out == ""
    assert err.startswith("Usage: strata-memory-mcp setup --host cursor") and err.endswith("\n")
    assert "--offline-hash --palace ABS [--check]" in err and "--capabilities" in err
    assert SECRET not in err and "/tmp/" not in err
    assert stubs["validate"] == [] and stubs["render"] == [] and stubs["capabilities"] == []


FAILURES = [
    (["--offline-hash", "--host", "codex", "--palace", SECRET], "validate"),
    (["--offline-hash", "--host", "codex", "--palace", SECRET], "render"),
    (["--offline-hash", "--host", "codex", "--palace", SECRET, "--check"], "validate"),
    (["--offline-hash", "--host", "codex", "--palace", SECRET, "--check"], "render"),
    (["--offline-hash", "--host", "codex", "--palace", SECRET, "--check"], "capabilities"),
    (["--capabilities", "--host", "codex"], "capabilities"),
]


@pytest.mark.parametrize("mode,failure", FAILURES)
@pytest.mark.parametrize("error", [ValueError, OSError, RuntimeError])
def test_failures_are_contained(monkeypatch, capsys, stubs, mode, failure, error):
    stubs["fail"][failure] = error(f"{SECRET} sk-live-secret {sys.executable}")
    code, out, err = run(monkeypatch, capsys, *mode)
    assert code == 1 and out == "" and err == UNAVAILABLE
    assert "secret" not in err and SECRET not in err and sys.executable not in err
    if failure == "validate":
        assert stubs["render"] == []


MISSING = [(RUNTIME,), (PROFILE,), (RUNTIME, PROFILE)]
# (flags, profile_only): a profile-only mode must succeed while just the runtime is absent.
MODES = [
    (["--offline-hash", "--host", "codex", "--palace", SECRET], False),
    (["--offline-hash", "--host", "codex", "--palace", SECRET, "--check"], False),
    (["--capabilities", "--host", "claude-code"], True),
]


@pytest.mark.parametrize("missing", MISSING)
@pytest.mark.parametrize("mode,profile_only", MODES)
def test_absent_dependency_is_unavailable(monkeypatch, capsys, stubs, missing, mode, profile_only):
    # Stubs stand in for every installed module, so only the listed ones are absent;
    # a halted import never falls back to a real installed module from disk.
    for name in missing:
        monkeypatch.setitem(sys.modules, name, None)
    code, out, err = run(monkeypatch, capsys, *mode)
    if profile_only and missing == (RUNTIME,):
        # --capabilities reads the profile module alone: the runtime is never imported.
        assert code == 0 and err == "" and json.loads(out) == caps("claude-code")
        assert stubs["capabilities"] == ["claude-code"]
        assert stubs["validate"] == [] and stubs["render"] == []
        return
    assert code == 1 and out == "" and err == UNAVAILABLE and SECRET not in err
    assert stubs["render"] == [] and stubs["capabilities"] == []


def test_legacy_modes_unchanged(monkeypatch, capsys, stubs, tmp_path):
    code, out, err = run(monkeypatch, capsys, "--host", "cursor")
    assert code == 0 and err == "" and out == render_setup("cursor")
    code, out, err = run(monkeypatch, capsys, "--host", "codex", "--session", SECRET + ".json", "--check")
    assert code == 1 and out == "" and err == "SESSION_UNAVAILABLE\n" and SECRET not in err
    code, out, err = run(
        monkeypatch, capsys, "--host", "codex", "--palace", str(tmp_path), "--e5-dir", str(tmp_path), "--check"
    )
    assert code == 1 and out == "" and err == "LOCAL_HOST_UNAVAILABLE\n"
    code, out, err = run(monkeypatch, capsys, "--host", "claude-code", "--check")
    assert code == 2 and out == ""
    assert stubs["validate"] == [] and stubs["render"] == [] and stubs["capabilities"] == []
