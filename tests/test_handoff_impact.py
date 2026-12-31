import json
import subprocess
from pathlib import Path

import pytest

from strata_memory.application.host_pack_server import _Delivery
from strata_memory.ops import handoff
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import run


def add_source(args, name, alias, body):
    root = Path(args[2])
    (root / name).write_text(body)
    subprocess.run(["git", "add", name], cwd=root, check=True)
    args.extend(["--source", alias + "=" + name])


@pytest.mark.parametrize(
    "extra",
    [
        ["--map-ref", "api"],
        ["--python-root", "missing"],
        ["--python-root", ".", "--map-ref", "unknown"],
        ["--python-root", ".", "--locate", "api=_secret"],
        ["--python-root", ".", "--locate", "api="],
        ["--python-root", ".", "--locate", "api", "--locate", "api"],
        ["--python-root", ".", "--locate", "api=A.b.c"],
        ["--python-root", ".", "--map-ref", "api", "--map-ref", "api"],
    ],
)
def test_invalid_projection(args, extra):
    with pytest.raises(ValueError):
        run(*args, *extra)
    assert not Path(args[4]).exists()


def test_layout_collision(args):
    add_source(args, "MAIN.py", "other", "pass")
    with pytest.raises(ValueError):
        run(*args, "--python-root", ".")
    assert not Path(args[4]).exists()


def test_changed_dependency(args, monkeypatch):
    add_source(args, "worker.py", "worker", "from main import sample\nimport private_helper\n")
    add_source(args, "private_helper.py", "other", "def hidden(): pass")
    session = run(*args, "--python-root", ".", "--map-ref", "worker", "--locate", "api=sample")["session"]
    file = Path(args[2]) / "main.py"
    fake = Path(args[4]).parent / "claude"
    fake.write_text("inert")
    fake.chmod(0o700)
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)

    def launch(exe, kind, argv, *a):
        agent = _Delivery(*json.loads(argv[2])["mcpServers"]["strata"]["args"][-5:])
        blocks = json.loads(agent.recovery_context())["blocks"]
        view = blocks["project"]
        assert view["locations"]["api"] == dict(state="static", file="main.py", spans={"sample": [2, 2]})
        assert view["dependency_map"]["requires"] == {"worker": ["api"], "api": []}
        assert "private_helper" not in str(blocks)
        file.write_text("# interrupted\ndef sample(:")
        assert agent.save_checkpoint("partial", "repair", "none")["state"] == "new"
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(handoff, "_foreground", launch)
    opts = ["--host", "claude-code", "--o200k-file", str(fake), "--total", "32000"]
    assert run("run", "--session", session, *opts, "--executable", str(fake), "--approve-launch")["state"] == "recorded"
    next_session = run("next", "--session", session, "--approve-transfer", "--locate", "api")["session"]
    status = run("status", "--session", next_session)
    assert status["python_root"] == "." and status["map_refs"] == ["api"]
    blocks = run("inspect", "--session", next_session, *opts)["packet"]["blocks"]
    assert blocks["project"]["locations"] == {"api": dict(state="syntax", file="main.py", line=2)}
    assert blocks["project"]["dependency_map"]["requires"] == {"api": []}
    assert "worker" in blocks["previous_change"]["changes"]["recheck"]


def test_review_call(args, monkeypatch):
    add_source(args, "client.py", "client", "from main import sample\nsample('undisclosed')\n")
    opts = ["--python-root", ".", "--locate", "client", "--locate", "api=sample"]
    for bad in ("client:0=api:sample", "other:2=api:sample", "client:2=api:secret", "client:2=api:sample.extra"):
        with pytest.raises(ValueError):
            run(*args, *opts, "--compare-call", bad)
    session = run(*args, *opts, "--compare-call", "client:2=api:sample")["session"]
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    host = ["--host", "claude-code", "--o200k-file", session, "--total", "32000"]
    blocks = run("inspect", "--session", session, *host)["packet"]["blocks"]
    rows = blocks["project"]["locations"]["client"]["static_call_shapes"]
    assert rows == [dict(line=2, target="api", symbol="sample", state="too_many_positional")]
    assert "undisclosed" not in str(blocks)
    (Path(args[2]) / "main.py").write_text("def sample(x): pass")
    assert "packet" not in run("inspect", "--session", session, *host)
