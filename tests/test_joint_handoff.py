import json

import pytest

from strata_memory.application import host_bridge, host_pack
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import intake as intake
from tests.test_handoff_cli import run
from tests.test_host_release import release as release

SCOPE = dict(binding_id="binding", tenant_id="org", user_id="person", project_id="demo", memory_space_id="common")


@pytest.mark.parametrize("key", [*SCOPE, "no-project", "no-memory"])
def test_mixed_authority(args, release, intake, key):
    obj, _, publish = release
    flags = intake[0]
    if key == "no-memory":
        obj["project_scope"] = SCOPE
        flags = []
    elif key != "no-project":
        obj["project_scope"] = {**SCOPE, key: "wrong"}
    with pytest.raises(ValueError):
        run(*args, *flags, *publish())


@pytest.mark.parametrize("when", ["before", "delivery", "save", "valid"])
def test_live_reader(args, release, intake, when):
    flags, service, writer, reader, mid, claim = intake
    obj, _, publish = release
    obj["project_scope"] = SCOPE
    args[args.index("--next") + 1] = "api"
    path = run(*args, *flags, *publish())["session"]

    def revoke():
        service.registry.revoke(reader.read_text())

    if when == "before":
        revoke()
    if when == "delivery":

        def meter(data):
            revoke()
            return len(data)

        with pytest.raises(ValueError):
            host_pack.compose(path, "handoff", 16000, 0, meter)
    if when in ("before", "delivery"):
        with pytest.raises(ValueError):
            host_pack.compose(path, "handoff", 16000, 0, len)
    else:
        blocks = json.loads(host_pack.compose(path, "handoff", 16000, 0, len)[0])["blocks"]
        assert blocks["goal"]["items"][0]["citation"]["verification"] == "git_line_match"
        assert blocks["background"]["authority"] == "reference_only"
        assert blocks["background"]["items"][0]["text"] == claim
        # No memory cards delivered. Project permission is still required for Git.
        editor = host_bridge._Bridge(path)
        assert editor.resume_checkpoint()["state"] == "current"
        assert not editor.delivered_refs
        if when == "save":
            revoke()
        expected = "unavailable" if when == "save" else "new"
        assert editor.save_checkpoint("done", "verify", "ready")["state"] == expected
    assert run("close", "--session", path)["state"] == "revoked"
