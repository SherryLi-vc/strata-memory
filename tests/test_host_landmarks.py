import hashlib
import json

import pytest

from strata_memory.application.host_landmarks import locate, validate


def entry(data, symbols=None):
    return dict(file="lib/compute.py", digest=hashlib.sha256(data).hexdigest(), symbols=symbols or [])


def read(data, *names):
    spec = entry(data, list(names))
    return locate(spec, data, spec["digest"])


def test_static_only(tmp_path):
    flag = tmp_path / "unexpected"
    content = f"""open({str(flag)!r},"w")
class Runner:
    async def process(self):
        return "sensitive details"

def hidden(): pass
""".encode()
    loc = read(content, "Runner", "Runner.process", "absent")
    assert loc == dict(
        state="static", file="lib/compute.py", spans={"Runner": [2, 4], "Runner.process": [3, 4], "absent": None}
    )
    assert not flag.exists()
    assert locate(entry(content), b"", "f" * 64) == dict(state="verify")
    assert "sensitive" not in json.dumps(loc)


@pytest.mark.parametrize(
    "data",
    [
        b"def run(): pass\ndef run(): pass",
        b"if True:\n def run(): pass",
        b"def run():pass\nif True:\n def run():pass",
        b"def outer():\n def run():pass",
    ],
)
def test_ambiguous(data):
    assert read(data, "run")["spans"]["run"] is None


def test_error_line_only():
    assert read(b"import os\ndef never_publish(") == {"file": "lib/compute.py", "state": "syntax", "line": 2}
    for raw in (b"\xff", b"x" * 262145, b"# coding: latin1\npass", b"a\0b"):
        assert read(raw) == dict(file="lib/compute.py", state="file")


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "../x.py",
        "/lib/x.py",
        "./lib/x.py",
        "a/.private/x.py",
        "secret.txt",
        "foo\\bar.py",
        "a\nb.py",
        "x.py --flag",
        "x//y.py",
    ],
)
def test_unsafe_paths(bad):
    with pytest.raises(ValueError):
        validate(dict(sources={"a": bad}, map_refs=["a"], landmarks={"a": dict(entry(b""), file=bad)}))


def test_schema():
    row = entry(b"x", ["Box.run"])
    data = dict(sources={"ref": "lib/compute.py"}, map_refs=["ref"], landmarks={"ref": row})
    validate(data)
    for delta in (dict(map_refs=[]), dict(sources={"ref": "other.py"}), dict(landmarks={})):
        with pytest.raises(ValueError):
            validate(dict(data, **delta))
    for delta in (
        dict(extra=1),
        dict(digest="z" * 64),
        dict(symbols=["os.system()"]),
        dict(symbols=["run", "run"]),
        dict(symbols=["_secret"]),
        dict(symbols=["class"]),
    ):
        with pytest.raises(ValueError):
            validate(dict(data, landmarks={"ref": dict(row, **delta)}))


@pytest.mark.parametrize(
    ("params", "args", "state"),
    [
        ("a,/,b=1,*,c", "1,c=2", "shape_matches"),
        ("a,/,b=1,*,c", "1", "missing_required"),
        ("a,/,**extras", "1,a=2", "shape_matches"),
        ("a,/,**extras", "a=2", "missing_required"),
        ("a,/", "a=2", "positional_only"),
        ("a,b=2", "1,a=3", "multiple_values"),
        ("a,b=2", "a=1,a=3", "multiple_values"),
        ("*data,needed", "1,2,3", "missing_required"),
        ("*data,needed", "1,2,3,needed=1", "shape_matches"),
        ("a", "1,2", "too_many_positional"),
        ("a", "1,b=3", "unexpected_keyword"),
        ("a", "*data", "verify"),
        ("a", "**data", "verify"),
        ("", "", "shape_matches"),
    ],
)
def test_call_shape(params, args, state):
    import ast

    from strata_memory.application.host_landmarks import compare

    source = ast.parse(f"apply({args})")
    target = ast.parse(f"async def apply({params}): pass")
    assert compare(source, target, 1, "apply") == state


@pytest.mark.parametrize(
    "source,target",
    [
        ("apply(); apply()", "def apply(): pass"),
        ("obj.apply()", "def apply(): pass"),
        ("other()", "def apply(): pass"),
        ("apply()", "@wrapper\ndef apply(): pass"),
        ("apply()", "def apply(): pass\nif x:\n def apply(): pass"),
        ("apply()", "class apply: pass"),
    ],
)
def test_unresolved_call(source, target):
    import ast

    from strata_memory.application.host_landmarks import compare

    assert compare(ast.parse(source), ast.parse(target), 1, "apply") == "verify"
