import io
import json
import sys
from types import SimpleNamespace

import pytest

from strata_memory.ops import handoff
from strata_memory.ops.context_brief import render
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import intake as intake
from tests.test_handoff_lesson import FIELDS
from tests.test_handoff_lesson import lesson as lesson
from tests.test_handoff_replace import FIX
from tests.test_handoff_replace import entry as entry
from tests.test_handoff_verify import finished as finished
from tests.test_handoff_verify import register as register


def test_change(args, entry, intake, lesson, monkeypatch, capsys):
    verify, old = entry
    writer = intake[2]
    flags = ["--replace", old["handoff_reference"]]
    preview = ["experience", *verify[1:3], "--token-file", str(writer), *flags, "--brief", "zh"]

    def call(argv, data, fail=False):
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(data).encode())))
        if fail:
            with pytest.raises(SystemExit) as err:
                handoff.main(argv)
            assert err.value.code == 1
        else:
            handoff.main(argv)
        text = capsys.readouterr().out
        assert all(s not in text for s in (writer.read_text(), old["id"], old["sha256"], str(writer)))
        return text

    def lookup(fields):
        return call(
            [
                "find",
                "--cases",
                "--repo",
                args[2],
                "--project",
                "demo",
                "--registry",
                intake[0][1],
                "--token-file",
                str(writer),
                "--brief",
                "en",
            ],
            {k: fields[k] for k in ("condition", "problem")},
        )

    capsys.readouterr()
    assert FIELDS["problem"] in lookup(FIELDS)
    draft = lesson(verify, *flags, fields=FIX)
    text = call(preview, FIX)
    assert "预览" in text and draft["approval"] not in text and draft["previous_claim"] in text
    assert all(FIX[k] in text for k in ("problem", "condition", "cause", "solution"))
    assert json.loads(call([*preview, "--approve", draft["approval"]], FIX, True)) == {"state": "unavailable"}
    assert FIELDS["problem"] in lookup(FIELDS)
    lesson(verify, *flags, "--approve", draft["approval"], fields=FIX)
    assert FIELDS["problem"] not in lookup(FIELDS)
    assert FIX["problem"] in lookup(FIX)
    intake[1].forget(writer.read_text(), {"memory_id": intake[4]})
    assert FIX["problem"] not in lookup(FIX)


def test_prior_failure():
    b = dict(
        project={"module": "x"},
        observations={
            "tests": {"api": "failed"},
            "failure_kinds": {"api": "mismatch"},
            "failure_streaks": {"api": {"count": 2, "window_full": True}},
        },
        previous_change={"previous_failures": {"api": {"kind": "different", "retest": "still_failing"}}},
    )
    view = render(dict(blocks=b), "en")
    assert "mismatch" in view and "2+" in view and "different" in view
    b["observations"]["tests"]["api"] = "passed"
    b["previous_change"]["previous_failures"]["api"]["retest"] = "now_passing"
    view = render(dict(blocks=b), "en")
    assert "mismatch" not in view and "2+" not in view and "different" in view
