import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from strata_memory.application import host_shadow as shadow
from strata_memory.application.host_bridge import _Bridge
from strata_memory.application.host_pack import compose
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import intake as intake
from tests.test_handoff_cli import run
from tests.test_host_background import setup as setup


def ready(setup):
    start, cfg, *_, remember = setup
    cfg["items"]["tax"] = remember("project", "Checkout tax accounting uses codes from Oslo.")
    cfg["items"]["quiet"] = remember("project", "Herbs need soil with good drainage.")
    writer, pin = start(role="write")
    assert _Bridge(writer).save_checkpoint("step", "cache", "none")["state"] == "new"
    return start(role="continue", previous=pin, upper=1)[0]


def compare(path, count=len, **options):
    return shadow.compare(path, count, **options)


def test_personal_cli(args, intake, monkeypatch):
    args[args.index("--next") + 1] = "api"
    session = run(*args, *intake[0])["session"]
    monkeypatch.setattr("strata_memory.ops.handoff.local_meter", lambda _: len)
    view = run("shadow", "--session", session, "--o200k-file", "/tmp/unused")
    assert view["state"] == "shadow"
    assert view["task"]["items"][0]["ref"] == "endpoint"
    assert intake[-1] not in json.dumps(view)


def test_no_data_or_side_effects(setup):
    path = ready(setup)
    before = compose(path, "handoff", 8192, 128, len)
    view = compare(path)
    assert before == compose(path, "handoff", 8192, 128, len)
    assert view["task"]["items"][0]["ref"] == "cache"
    assert view["frequency"] is None
    assert view["semantic"] == "disabled"
    assert view["baseline"]["items"]
    for private in ("foreign", "VAT", "Oslo", setup[3], setup[1]["items"]["cache"]["id"], str(path)):
        assert private not in json.dumps(view)
    for channel in ("task", "recent", "baseline"):
        assert not compare(path, budget=1)[channel]["items"]
    assert compare(path, model_dir="/not-here")["task"] == view["baseline"]


def test_usage_is_scoped_and_historical(setup, monkeypatch):
    path = ready(setup)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    monkeypatch.setattr(shadow, "_now", lambda: now.timestamp() + 10)
    view = compare(path)
    ev = dict(
        event="0" * 32,
        ref="tax",
        version=setup[1]["items"]["tax"]["sha256"],
        scope=view["scope"],
        at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        outcome="used",
    )

    def replay(events):
        return compare(path, history=json.dumps(events).encode())

    assert replay([ev]) == replay([ev, ev])
    assert replay([ev])["frequency"]["items"][0]["ref"] == "tax"
    assert replay([ev, dict(ev, event="1" * 32, outcome="ineffective")])["frequency"]["items"] == []
    for bad in (
        dict(scope="0" * 64),
        dict(outcome="verified"),
        dict(ref="foreign"),
        dict(version="1" * 64),
        dict(at="2200-01-01T00:00:00Z"),
        dict(at="2000-01-01T00:00:00Z"),
    ):
        with pytest.raises(ValueError):
            replay([dict(ev, **bad)])
    with pytest.raises(ValueError):
        replay([ev, dict(ev, outcome="ineffective")])
    for malformed in (b"{}", b'[{"ref":2,"ref":2}]', b"a" * 33000):
        with pytest.raises(ValueError):
            compare(path, history=malformed)


@pytest.mark.parametrize("kind", ["credential", "nonhit", "git", "grant"])
def test_revalidation(setup, kind):
    path = ready(setup)
    flag = []

    def count(blob):
        if not flag:
            flag.append(1)
            if kind == "credential":
                setup[4].revoke(setup[3])
            elif kind == "nonhit":
                setup[5].forget(setup[6]["project"], {"memory_id": setup[1]["items"]["quiet"]["id"]})
            elif kind == "git":
                (_Bridge(path).root / "api.py").write_text("changed")
            else:
                Path(path).chmod(0o644)
        return len(blob)

    with pytest.raises(ValueError):
        compare(path, count)
    assert flag


def test_pin_before_history_read(setup):
    with pytest.raises(ValueError):
        compare(ready(setup), expected_pin="0" * 64)
