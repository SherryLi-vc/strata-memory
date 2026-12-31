import copy
import json
from types import SimpleNamespace

import pytest

from strata_memory.algorithms.recovery_inputs import check_mapping
from strata_memory.application import host_pack as pack
from strata_memory.application import host_trace
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import run
from tests.test_host_release import release as release
from tests.test_project_view import _handoff as _task33_handoff
from tests.test_project_view import project as project


def select(monkeypatch, meter, *, pinned=False, purpose="handoff", total=6, texts=None):
    memory = {"pin_setting": "a"} if pinned else {}
    bridge = SimpleNamespace(c={"catalog": {"project_memory": memory}}, pin="pin", scope=["scope"], observations=[])
    texts = texts or ("cache cache cache", "cache policy", "recovery context")
    fields = dict.fromkeys(("constraint", "risk", "stage"), {"state": "unknown"})
    fields["goal"] = {"state": "known", "items": [{"text": "context policy"}]}
    report = dict(
        project=dict(
            module="cache", head="abc", revision=1, snapshot="snap", changes={"state": "compared"}, fields=fields
        ),
        grade="reported",
        sequence=1,
        completed="begin",
        next_step="recovery",
        decision=None,
        tests={},
        background=dict(items=[dict(ref=k, text=t) for k, t in zip("abc", texts)]),
    )
    monkeypatch.setattr(pack, "_Bridge", lambda _: bridge)
    monkeypatch.setattr(pack, "_collect", lambda *_: report)
    monkeypatch.setattr(pack, "_revalidate", lambda *_: None)

    def count(data):
        block = json.loads(data)["blocks"]
        refs = "".join(x["ref"] for x in block.get("background", {}).get("items", []))
        return meter("goal" in block, "stage" in block, refs)

    raw, left = pack.compose(None, purpose, total, 1, count)
    blocks = json.loads(raw)["blocks"]
    return (
        "goal" in blocks,
        "stage" in blocks,
        "".join(x["ref"] for x in blocks.get("background", {}).get("items", [])),
        left,
    )


def test_complementary_short_cards(monkeypatch):
    def meter(goal, stage, refs):
        return 1 + sum(4 if x == "a" else 2 for x in refs)

    assert select(monkeypatch, meter) == (True, True, "bc", 0)
    assert select(monkeypatch, meter, pinned=True) == (True, True, "a", 0)


@pytest.mark.parametrize("purpose", ["handoff", "resume", "debug", "new_task", "overview", "review"])
def test_whole_packet_oracle(monkeypatch, purpose):
    # Closed-form utility order for these three texts. Model wire costs with
    # deliberate inversions where dropping a block makes the packet larger.
    def meter(goal, stage, refs):
        return (5 * int(goal) + 8 * int(stage) + sum(ord(c) for c in refs)) % 17 + 3

    legal = []
    for goal in (True, False):
        if not goal and purpose not in ("review", "debug"):
            continue
        for stage in (True, False):
            if not stage and purpose in ("overview", "review"):
                continue
            for refs in ("abc", "bc", "ac", "ab", *(("b", "c", "a") if goal else ("a", "b", "c")), ""):
                legal.append((goal, stage, refs))
    for total in range(2, 22):
        best = next((row for row in legal if meter(*row) < total), None)
        if best is None:
            with pytest.raises(ValueError, match="^PACK_UNAVAILABLE$"):
                select(monkeypatch, meter, purpose=purpose, total=total)
        else:
            assert select(monkeypatch, meter, purpose=purpose, total=total) == (*best, total - 1 - meter(*best))


def test_pins_duplicates_diversity(monkeypatch):
    assert select(monkeypatch, lambda *_: 5, texts=("cache", "cache", "recovery"), pinned=True)[2] == "ac"
    assert (
        select(
            monkeypatch, lambda g, s, r: 1 + 2 * len(r), texts=("cache result", "cache result data", "cache repair")
        )[2]
        == "bc"
    )
    with pytest.raises(ValueError, match="PACK_UNAVAILABLE"):
        select(monkeypatch, lambda g, s, r: 1 + 7 * ("a" in r), pinned=True)


def test_bounded_search_and_meter_change(monkeypatch):
    seen = []

    def cost(*args):
        seen.append(args)
        return 1 if args == (False, False, "") else 10

    assert select(monkeypatch, cost, purpose="debug") == (False, False, "", 4)
    assert len(set(seen)) == 32 and len(seen) == 33
    for second in (True, 2, RuntimeError("private detail")):
        calls = iter((1, second))

        def count(*args):
            item = next(calls)
            if isinstance(item, Exception):
                raise item
            return item

        with pytest.raises(ValueError, match="^PACK_UNAVAILABLE$"):
            select(monkeypatch, count)


def history_blocks(through=4, sequences=(2, 3)):
    return {
        "checkpoint": {"sequence": through, "completed": "current", "next_step": "verify"},
        "sync": {
            "state": "snapshot",
            "discard_previous": True,
            "through": through,
            "recent": {
                "state": "reported_history",
                "steps": [
                    {
                        "sequence": sequence,
                        "completed": f"done-{sequence}",
                        "next_step": f"next-{sequence}",
                        "grade": "historical_report",
                    }
                    for sequence in sequences
                ],
            },
        },
    }


@pytest.mark.parametrize(
    ("through", "sequences"),
    [(3, (2,)), (4, (2, 3)), (5, (2, 3, 4)), (2**63 - 1, (2**63 - 4, 2**63 - 3, 2**63 - 2))],
)
def test_history04_recent_labels_positive_and_no_mutation(through, sequences):
    blocks = history_blocks(through, sequences)
    original = copy.deepcopy(blocks)
    result = pack.recent_labels(blocks)
    assert result == tuple((n, f"done-{n}", f"next-{n}") for n in sequences)
    assert type(result) is tuple and all(type(row) is tuple for row in result)
    assert blocks == original


def test_history04_recent_label_boundaries():
    blocks = history_blocks(3, (2,))
    step = blocks["sync"]["recent"]["steps"][0]
    step["completed"] = "A"
    step["next_step"] = "a-Z0_9.-" + "x" * 32
    assert len(step["next_step"]) == 40
    assert pack.recent_labels(blocks) == ((2, "A", step["next_step"]),)


@pytest.mark.parametrize("malformed", [None, [], (), "blocks", 1, True])
def test_history04_rejects_malformed_blocks(malformed):
    assert pack.recent_labels(malformed) == ()


def test_history04_rejects_interruption_and_checkpoint_recovery():
    blocks = history_blocks()
    blocks["interruption"] = {"state": "recheck"}
    assert pack.recent_labels(blocks) == ()
    blocks = history_blocks()
    blocks["checkpoint"]["recovery"] = {"interval": "unknown"}
    assert pack.recent_labels(blocks) == ()


@pytest.mark.parametrize("missing", ["checkpoint", "sync"])
def test_history04_rejects_incomplete_blocks(missing):
    blocks = history_blocks()
    del blocks[missing]
    assert pack.recent_labels(blocks) == ()


@pytest.mark.parametrize("part", ["blocks", "checkpoint", "sync", "recent", "step"])
def test_history04_rejects_dict_subclasses(part):
    class DictSubclass(dict):
        pass

    blocks = history_blocks()
    if part == "blocks":
        blocks = DictSubclass(blocks)
    elif part == "step":
        blocks["sync"]["recent"]["steps"][0] = DictSubclass(blocks["sync"]["recent"]["steps"][0])
    elif part == "recent":
        blocks["sync"]["recent"] = DictSubclass(blocks["sync"]["recent"])
    else:
        blocks[part] = DictSubclass(blocks[part])
    assert pack.recent_labels(blocks) == ()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("state", "delta"),
        ("state", None),
        ("discard_previous", False),
        ("discard_previous", 1),
        ("discard_previous", None),
        ("through", True),
        ("through", 0),
        ("through", -1),
        ("through", 2**63),
        ("through", 4.0),
        ("through", "4"),
    ],
)
def test_history04_rejects_unsupported_sync(key, value):
    blocks = history_blocks()
    blocks["sync"][key] = value
    assert pack.recent_labels(blocks) == ()


@pytest.mark.parametrize("missing", ["state", "discard_previous", "through", "recent"])
def test_history04_rejects_incomplete_sync(missing):
    blocks = history_blocks()
    del blocks["sync"][missing]
    assert pack.recent_labels(blocks) == ()


@pytest.mark.parametrize("sequence", [True, 3, 4.0, "4", None, 0, -1, 2**63])
def test_history04_rejects_checkpoint_sequence_mismatch_or_type(sequence):
    blocks = history_blocks()
    blocks["checkpoint"]["sequence"] = sequence
    assert pack.recent_labels(blocks) == ()


@pytest.mark.parametrize(
    "recent",
    [
        None,
        [],
        {"state": "unavailable"},
        {"state": "covered_by_delta"},
        {"state": "reported_history"},
        {"steps": []},
        {
            "state": "reported_history",
            "steps": (),
        },
        {"state": "reported_history", "steps": [], "recovery": {}},
        {"state": "reported_history", "steps": [], "extra": None},
    ],
)
def test_history04_rejects_unsupported_recent(recent):
    blocks = history_blocks()
    blocks["sync"]["recent"] = recent
    assert pack.recent_labels(blocks) == ()


@pytest.mark.parametrize("sequences", [(), (2, 3, 4, 5)])
def test_history04_rejects_empty_or_long_windows(sequences):
    through = 6 if sequences else 4
    assert pack.recent_labels(history_blocks(through, sequences)) == ()


@pytest.mark.parametrize("sequences", [(2, 2), (2, 4), (3, 2), (1, 2), (2, 3, 5)])
def test_history04_rejects_duplicates_gaps_and_order(sequences):
    assert pack.recent_labels(history_blocks(sequences=sequences)) == ()


@pytest.mark.parametrize("sequence", [True, False, 1, 0, -2, 2.0, "2", None])
def test_history04_rejects_bad_step_sequence(sequence):
    blocks = history_blocks(3, (2,))
    blocks["sync"]["recent"]["steps"][0]["sequence"] = sequence
    assert pack.recent_labels(blocks) == ()


@pytest.mark.parametrize("field", ["sequence", "completed", "next_step", "grade"])
def test_history04_rejects_missing_step_fields(field):
    blocks = history_blocks()
    del blocks["sync"]["recent"]["steps"][0][field]
    assert pack.recent_labels(blocks) == ()


@pytest.mark.parametrize("field", ["recovery", "decision", "secret", "extra"])
def test_history04_rejects_extra_step_fields(field):
    blocks = history_blocks()
    blocks["sync"]["recent"]["steps"][0][field] = "hidden"
    assert pack.recent_labels(blocks) == ()


@pytest.mark.parametrize("grade", ["reported", "HISTORICAL_REPORT", None, True])
def test_history04_rejects_wrong_grade(grade):
    blocks = history_blocks()
    blocks["sync"]["recent"]["steps"][0]["grade"] = grade
    assert pack.recent_labels(blocks) == ()


@pytest.mark.parametrize("field", ["completed", "next_step"])
@pytest.mark.parametrize(
    "label", [None, True, 1, "", "a" * 41, "two words", "slash/value", "中文", "line\nfeed", "tab\t", "\x00"]
)
def test_history04_rejects_non_ascii_or_control_labels(field, label):
    blocks = history_blocks()
    blocks["sync"]["recent"]["steps"][0][field] = label
    assert pack.recent_labels(blocks) == ()


def _retest05_row(test="test.visible", check="retest", **overrides):
    row = dict(
        requirement="req.one",
        design="design.one",
        code="code.one",
        test=test,
        basis="operator_declared",
        check=check,
    )
    row.update(overrides)
    return row


def _retest05_changes(rows=None):
    return dict(state="compared", trace_reviews=[_retest05_row()] if rows is None else rows)


def test_retest05_visible_aliases_from_attached_host_packet():
    chains = [
        ["req.z", "design.z", "code.z", "test.z"],
        ["req.z2", "design.z2", "code.z2", "test.z"],
        ["req.a", "design.a", "adr.a", "code.a", "test.a"],
        ["req.same", "design.same", "code.same", "test.unchanged"],
        ["req.hidden", "design.hidden", "code.hidden", "test.hidden"],
    ]
    visible = {ref for chain in chains[:4] for ref in chain}
    catalog = dict(map_refs=visible, trace_chains=chains)
    changes = dict(state="compared", recheck=["test.z", "test.a", "test.hidden"])
    now = dict(head="head", marks={ref: {"sha": "0" * 64} for chain in chains for ref in chain})
    host_trace.attach(catalog, changes, now)
    packet = {"blocks": {"changes": changes}}
    original = copy.deepcopy(packet)

    # Only complete visible rows participate: repeated aliases collapse and sort,
    # while no_registered_change and filtered aliases never become suggestions.
    assert host_trace.visible_retests(packet["blocks"]["changes"]) == ("test.a", "test.z")
    assert packet == original
    assert (
        host_trace.visible_retests(
            _retest05_changes([_retest05_row(test="test.unchanged", check="no_registered_change")])
        )
        == ()
    )


@pytest.mark.parametrize(
    "changes",
    [
        None,
        [],
        (),
        "changes",
        1,
        True,
        {},
        {"state": "delta", "trace_reviews": [_retest05_row()]},
        {"state": "missing", "trace_reviews": [_retest05_row()]},
        {"state": "compared"},
        {"state": "compared", "trace_reviews": None},
        {"state": "compared", "trace_reviews": ()},
        {"state": "compared", "trace_reviews": []},
    ],
)
def test_retest05_rejects_missing_other_state_or_bad_container(changes):
    assert host_trace.visible_retests(changes) == ()


def test_retest05_rejects_dict_subclasses_and_trace_list_bounds():
    class DictSubclass(dict):
        pass

    assert host_trace.visible_retests(DictSubclass(_retest05_changes())) == ()
    assert host_trace.visible_retests(_retest05_changes([DictSubclass(_retest05_row())])) == ()
    assert host_trace.visible_retests(_retest05_changes([_retest05_row()] * 32)) == ("test.visible",)
    assert host_trace.visible_retests(_retest05_changes([_retest05_row()] * 33)) == ()


@pytest.mark.parametrize("field", ["requirement", "design", "code", "test", "basis", "check"])
def test_retest05_rejects_missing_row_fields_atomically(field):
    row = _retest05_row(test="test.bad", check="no_registered_change")
    del row[field]
    changes = _retest05_changes([_retest05_row(test="test.good"), row])
    assert host_trace.visible_retests(changes) == ()


@pytest.mark.parametrize("extra", [{"extra": "hidden"}, {"adr": "adr.one", "extra": None}])
def test_retest05_rejects_extra_row_fields_atomically(extra):
    row = _retest05_row(test="test.bad", check="no_registered_change", **extra)
    changes = _retest05_changes([_retest05_row(test="test.good"), row])
    assert host_trace.visible_retests(changes) == ()


@pytest.mark.parametrize("row", [None, [], (), "row", 1, True])
def test_retest05_rejects_non_dict_rows(row):
    assert host_trace.visible_retests(_retest05_changes([_retest05_row(test="test.good"), row])) == ()


@pytest.mark.parametrize("field", ["requirement", "design", "adr", "code", "test"])
@pytest.mark.parametrize(
    "alias",
    [None, True, 1, "", "a" * 65, "two words", "slash/value", "中文", "line\nfeed", "tab\t", "\x00"],
)
def test_retest05_rejects_bad_aliases(field, alias):
    row = _retest05_row()
    row["adr"] = "adr.one"
    row[field] = alias
    assert host_trace.visible_retests(_retest05_changes([row])) == ()


@pytest.mark.parametrize("field", ["requirement", "design", "adr", "code", "test", "basis", "check"])
def test_retest05_rejects_string_subclasses(field):
    class StrSubclass(str):
        pass

    value = "operator_declared" if field == "basis" else "retest" if field == "check" else "valid.alias"
    row = _retest05_row()
    row["adr"] = "adr.one"
    row[field] = StrSubclass(value)
    assert host_trace.visible_retests(_retest05_changes([row])) == ()


@pytest.mark.parametrize("basis", ["OPERATOR_DECLARED", "inferred", "", None, True, 1])
def test_retest05_rejects_wrong_basis(basis):
    assert host_trace.visible_retests(_retest05_changes([_retest05_row(basis=basis)])) == ()


@pytest.mark.parametrize("check", ["RETEST", "unknown", "", None, True, 1])
def test_retest05_rejects_wrong_check(check):
    assert host_trace.visible_retests(_retest05_changes([_retest05_row(check=check)])) == ()


def test_retest05_requires_distinct_role_aliases_within_each_row():
    roles = ("requirement", "design", "adr", "code", "test")
    for index, left in enumerate(roles):
        for right in roles[index + 1 :]:
            row = _retest05_row(adr="adr.one")
            row[right] = row[left]
            assert host_trace.visible_retests(_retest05_changes([row])) == (), (left, right)


def test_retest05_rejects_contradictory_status_for_same_test_atomically():
    rows = [
        _retest05_row(test="test.good"),
        _retest05_row(test="test.same", requirement="req.two", design="design.two", code="code.two"),
        _retest05_row(
            test="test.same",
            check="no_registered_change",
            requirement="req.three",
            design="design.three",
            code="code.three",
        ),
    ]
    assert host_trace.visible_retests(_retest05_changes(rows)) == ()


def _gaps06_blocks():
    recheck = ["z.fail", "a.fail", "z.pending", "a.pending", "z.none", "a.none", "pass"]
    return {
        "checkpoint": {"sequence": 4},
        "previous_change": {
            "from_sequence": 3,
            "to_sequence": 4,
            "advisory_only": True,
            "changes": {"state": "compared", "recheck": list(recheck)},
            "check_mapping": {alias: "unmapped" for alias in recheck},
        },
    }


def test_gaps06_real_check_mapping_status_order_passes_and_no_mutation():
    blocks = _gaps06_blocks()
    previous = blocks["previous_change"]
    affected = tuple(previous["changes"]["recheck"])
    checks = (
        ("failed", ("z.fail", "a.fail")),
        ("unknown", ("z.pending", "a.pending")),
        ("passed", ("pass",)),
    )
    previous["check_mapping"] = dict(check_mapping(affected, checks))
    original = copy.deepcopy(blocks)

    assert pack.checkpoint_gaps(blocks) == (
        ("mapped_failure", "a.fail"),
        ("mapped_failure", "z.fail"),
        ("mapped_pending", "a.pending"),
        ("mapped_pending", "z.pending"),
        ("unmapped", "a.none"),
        ("unmapped", "z.none"),
    )
    assert blocks == original


def test_gaps06_all_mapped_pass_returns_empty():
    blocks = _gaps06_blocks()
    previous = blocks["previous_change"]
    previous["check_mapping"] = dict.fromkeys(previous["changes"]["recheck"], "mapped_pass")
    assert pack.checkpoint_gaps(blocks) == ()


def test_gaps06_upper_sequence_boundary():
    blocks = _gaps06_blocks()
    previous = blocks["previous_change"]
    previous["from_sequence"] = 2**63 - 2
    previous["to_sequence"] = blocks["checkpoint"]["sequence"] = 2**63 - 1
    previous["changes"]["recheck"] = ["last"]
    previous["check_mapping"] = {"last": "mapped_failure"}
    assert pack.checkpoint_gaps(blocks) == (("mapped_failure", "last"),)


@pytest.mark.parametrize("malformed", [None, [], (), "blocks", 1, True])
def test_gaps06_rejects_malformed_blocks(malformed):
    assert pack.checkpoint_gaps(malformed) == ()


@pytest.mark.parametrize(
    "path",
    [
        ("checkpoint",),
        ("previous_change",),
        ("checkpoint", "sequence"),
        ("previous_change", "from_sequence"),
        ("previous_change", "to_sequence"),
        ("previous_change", "advisory_only"),
        ("previous_change", "changes"),
        ("previous_change", "check_mapping"),
        ("previous_change", "changes", "recheck"),
    ],
)
def test_gaps06_rejects_missing_required_data(path):
    blocks = _gaps06_blocks()
    parent = blocks
    for key in path[:-1]:
        parent = parent[key]
    del parent[path[-1]]
    assert pack.checkpoint_gaps(blocks) == ()


@pytest.mark.parametrize("part", ["blocks", "checkpoint", "previous_change", "changes", "check_mapping"])
def test_gaps06_rejects_dict_subclasses(part):
    class DictSubclass(dict):
        pass

    blocks = _gaps06_blocks()
    if part == "blocks":
        blocks = DictSubclass(blocks)
    elif part in ("checkpoint", "previous_change"):
        blocks[part] = DictSubclass(blocks[part])
    else:
        blocks["previous_change"][part] = DictSubclass(blocks["previous_change"][part])
    assert pack.checkpoint_gaps(blocks) == ()


def test_gaps06_rejects_recheck_list_subclass():
    class ListSubclass(list):
        pass

    blocks = _gaps06_blocks()
    previous = blocks["previous_change"]
    previous["changes"]["recheck"] = ListSubclass(previous["changes"]["recheck"])
    assert pack.checkpoint_gaps(blocks) == ()


@pytest.mark.parametrize("key", ["interruption", "recovery"])
def test_gaps06_rejects_interruption_or_checkpoint_recovery(key):
    blocks = _gaps06_blocks()
    target = blocks if key == "interruption" else blocks["checkpoint"]
    target[key] = None
    assert pack.checkpoint_gaps(blocks) == ()


@pytest.mark.parametrize(
    ("from_sequence", "to_sequence", "checkpoint_sequence"),
    [
        (True, 4, 4),
        (3, True, 4),
        (3, 4, True),
        (False, 4, 4),
        (0, 4, 4),
        (-1, 4, 4),
        (2, 4, 4),
        (4, 4, 4),
        (5, 4, 4),
        (3, 5, 4),
        (3, 4, 5),
        (3.0, 4, 4),
        ("3", 4, 4),
        (3, 2**63, 2**63),
        (2**63 - 1, 2**63, 2**63),
    ],
)
def test_gaps06_rejects_bad_nonadjacent_or_mismatched_sequences(from_sequence, to_sequence, checkpoint_sequence):
    blocks = _gaps06_blocks()
    previous = blocks["previous_change"]
    previous["from_sequence"] = from_sequence
    previous["to_sequence"] = to_sequence
    blocks["checkpoint"]["sequence"] = checkpoint_sequence
    assert pack.checkpoint_gaps(blocks) == ()


@pytest.mark.parametrize("advisory_only", [False, 1, None, "true"])
def test_gaps06_requires_literal_advisory_only(advisory_only):
    blocks = _gaps06_blocks()
    blocks["previous_change"]["advisory_only"] = advisory_only
    assert pack.checkpoint_gaps(blocks) == ()


@pytest.mark.parametrize("recheck", [None, {}, (), "aliases", 1, True, []])
def test_gaps06_rejects_bad_recheck_container(recheck):
    blocks = _gaps06_blocks()
    blocks["previous_change"]["changes"]["recheck"] = recheck
    assert pack.checkpoint_gaps(blocks) == ()


def test_gaps06_recheck_bounds_and_duplicates():
    blocks = _gaps06_blocks()
    previous = blocks["previous_change"]
    previous["changes"]["recheck"] = [f"alias-{index}" for index in range(200)]
    previous["check_mapping"] = dict.fromkeys(previous["changes"]["recheck"], "mapped_pass")
    assert pack.checkpoint_gaps(blocks) == ()

    previous["changes"]["recheck"].append("alias-200")
    previous["check_mapping"]["alias-200"] = "mapped_failure"
    assert pack.checkpoint_gaps(blocks) == ()

    previous["changes"]["recheck"] = ["same", "same"]
    previous["check_mapping"] = {"same": "mapped_failure"}
    assert pack.checkpoint_gaps(blocks) == ()


@pytest.mark.parametrize(
    "alias", [None, True, 1, "", "a" * 65, "two words", "slash/value", "中文", "line\nfeed", "tab\t", "\x00"]
)
def test_gaps06_rejects_bad_aliases(alias):
    blocks = _gaps06_blocks()
    previous = blocks["previous_change"]
    previous["changes"]["recheck"] = [alias]
    previous["check_mapping"] = {alias: "mapped_failure"}
    assert pack.checkpoint_gaps(blocks) == ()


@pytest.mark.parametrize("part", ["alias", "mapping_key", "mapping_value"])
def test_gaps06_rejects_string_subclasses(part):
    class StrSubclass(str):
        pass

    blocks = _gaps06_blocks()
    previous = blocks["previous_change"]
    if part == "alias":
        previous["changes"]["recheck"][0] = StrSubclass(previous["changes"]["recheck"][0])
    elif part == "mapping_key":
        alias = previous["changes"]["recheck"][0]
        previous["check_mapping"][StrSubclass(alias)] = previous["check_mapping"].pop(alias)
    else:
        previous["check_mapping"]["z.fail"] = StrSubclass("mapped_failure")
    assert pack.checkpoint_gaps(blocks) == ()


@pytest.mark.parametrize("extra", [True, False])
def test_gaps06_rejects_extra_or_missing_mapping_aliases(extra):
    blocks = _gaps06_blocks()
    mapping = blocks["previous_change"]["check_mapping"]
    if extra:
        mapping["extra.alias"] = "mapped_failure"
    else:
        del mapping["z.fail"]
    assert pack.checkpoint_gaps(blocks) == ()


@pytest.mark.parametrize("status", ["failed", "MAPPED_FAILURE", "", None, True, 1])
def test_gaps06_rejects_bad_mapping_status_atomically(status):
    blocks = _gaps06_blocks()
    mapping = blocks["previous_change"]["check_mapping"]
    mapping["z.fail"] = "mapped_failure"
    mapping["a.fail"] = status
    assert pack.checkpoint_gaps(blocks) == ()


def _return11_blocks(after=3, through=5, recent_sequences=(2, 3), change_sequences=(4, 5)):
    def row(sequence):
        return {
            "sequence": sequence,
            "completed": f"done-{sequence}",
            "next_step": f"next-{sequence}",
            "grade": "reported" if sequence == through else "historical_report",
        }

    return {
        "checkpoint": {
            "grade": "reported",
            "sequence": through,
            "completed": f"done-{through}",
            "next_step": f"next-{through}",
            "decision": "never-return-this",
        },
        "sync": {
            "state": "delta",
            "after": after,
            "through": through,
            "changes": [row(sequence) for sequence in change_sequences],
            "recent": {"state": "reported_history", "steps": [row(sequence) for sequence in recent_sequences]},
        },
    }


def test_return11_joins_split_history_once_without_mutation():
    blocks = _return11_blocks()
    original = copy.deepcopy(blocks)

    result = pack.returning_labels(blocks)

    assert result == ((2, "done-2", "next-2"), (3, "done-3", "next-3"), (4, "done-4", "next-4"))
    assert type(result) is tuple and all(type(row) is tuple for row in result)
    assert all(row[0] != blocks["checkpoint"]["sequence"] for row in result)
    assert all("never-return-this" not in row for row in result)
    assert blocks == original


@pytest.mark.parametrize(
    ("after", "through", "recent_sequences"),
    [
        (2, 3, (2,)),
        (4, 5, (2, 3, 4)),
        (2**63 - 2, 2**63 - 1, (2**63 - 2,)),
    ],
)
def test_return11_valid_bounds_and_window_sizes(after, through, recent_sequences):
    changes = tuple(range(after + 1, through + 1))
    blocks = _return11_blocks(after, through, recent_sequences, changes)
    expected = range(after - len(recent_sequences) + 1, through)
    assert pack.returning_labels(blocks) == tuple((n, f"done-{n}", f"next-{n}") for n in expected)


def test_return11_label_boundaries_match_recent_labels():
    blocks = _return11_blocks()
    step = blocks["sync"]["recent"]["steps"][0]
    step["completed"] = "A"
    step["next_step"] = "a-Z0_9.-" + "x" * 32
    assert len(step["next_step"]) == 40
    assert pack.returning_labels(blocks)[0] == (2, "A", step["next_step"])


@pytest.mark.parametrize("malformed", [None, [], (), "blocks", 1, True])
def test_return11_rejects_malformed_blocks(malformed):
    assert pack.returning_labels(malformed) == ()


@pytest.mark.parametrize("part", ["blocks", "checkpoint", "sync", "recent", "step", "change"])
def test_return11_rejects_dict_subclasses(part):
    class DictSubclass(dict):
        pass

    blocks = _return11_blocks()
    if part == "blocks":
        blocks = DictSubclass(blocks)
    elif part == "step":
        target = blocks["sync"]["recent"]["steps"]
        target[0] = DictSubclass(target[0])
    elif part == "change":
        target = blocks["sync"]["changes"]
        target[0] = DictSubclass(target[0])
    elif part == "recent":
        blocks["sync"]["recent"] = DictSubclass(blocks["sync"]["recent"])
    else:
        blocks[part] = DictSubclass(blocks[part])
    assert pack.returning_labels(blocks) == ()


@pytest.mark.parametrize("part", ["steps", "changes"])
def test_return11_rejects_list_subclasses(part):
    class ListSubclass(list):
        pass

    blocks = _return11_blocks()
    if part == "steps":
        blocks["sync"]["recent"]["steps"] = ListSubclass(blocks["sync"]["recent"]["steps"])
    else:
        blocks["sync"]["changes"] = ListSubclass(blocks["sync"]["changes"])
    assert pack.returning_labels(blocks) == ()


@pytest.mark.parametrize("part", ["blocks", "checkpoint", "sync", "recent", "step", "change"])
def test_return11_requires_exact_string_keys(part):
    class StringSubclass(str):
        pass

    blocks = _return11_blocks()
    key = "sequence" if part in ("step", "change") else "state" if part in ("sync", "recent") else "grade"
    if part == "blocks":
        target, key = blocks, "checkpoint"
    elif part == "checkpoint":
        target = blocks["checkpoint"]
    elif part in ("sync", "recent"):
        target = blocks["sync"] if part == "sync" else blocks["sync"]["recent"]
    elif part == "step":
        target = blocks["sync"]["recent"]["steps"][0]
    else:
        target = blocks["sync"]["changes"][0]
    value = target.pop(key)
    target[StringSubclass(key)] = value
    assert pack.returning_labels(blocks) == ()


def test_return11_rejects_non_string_checkpoint_and_block_keys():
    for part in ("blocks", "checkpoint"):
        blocks = _return11_blocks()
        target = blocks if part == "blocks" else blocks["checkpoint"]
        target[1] = "hidden"
        assert pack.returning_labels(blocks) == ()


@pytest.mark.parametrize("key", ["after", "through", "changes", "recent", "state"])
def test_return11_requires_exact_sync_fields(key):
    for missing in (False, True):
        blocks = _return11_blocks()
        if missing:
            del blocks["sync"][key]
        else:
            blocks["sync"][key + "_extra"] = None
        assert pack.returning_labels(blocks) == ()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("state", "snapshot"),
        ("state", None),
        ("after", True),
        ("after", False),
        ("after", 1),
        ("after", 0),
        ("after", 5),
        ("after", 6),
        ("after", 3.0),
        ("after", "3"),
        ("through", True),
        ("through", 3),
        ("through", 2),
        ("through", 2**63),
        ("through", 5.0),
        ("through", "5"),
        ("changes", None),
        ("changes", ()),
        ("changes", []),
    ],
)
def test_return11_rejects_bad_sync_values(field, value):
    blocks = _return11_blocks()
    blocks["sync"][field] = value
    assert pack.returning_labels(blocks) == ()


@pytest.mark.parametrize(
    "recent",
    [
        None,
        [],
        {"state": "unavailable", "steps": []},
        {"state": "covered_by_delta", "steps": []},
        {"state": "reported_history"},
        {"steps": []},
        {"state": "reported_history", "steps": []},
        {"state": "reported_history", "steps": ()},
        {"state": "reported_history", "steps": [None]},
        {"state": "reported_history", "steps": [], "extra": None},
    ],
)
def test_return11_rejects_bad_recent_windows(recent):
    blocks = _return11_blocks()
    blocks["sync"]["recent"] = recent
    assert pack.returning_labels(blocks) == ()


@pytest.mark.parametrize(
    ("recent_sequences", "change_sequences"),
    [
        ((), (4, 5)),
        ((1, 2, 3, 4), (5,)),
        ((2, 2), (4, 5)),
        ((2, 4), (4, 5)),
        ((3, 2), (4, 5)),
        ((1, 2), (4, 5)),
        ((2, 3), (4, 4)),
        ((2, 3), (4, 6)),
        ((2, 3), (5, 4)),
        ((2, 3), (4, 5, 6)),
        ((2, 3, 4), (5, 6)),
    ],
)
def test_return11_rejects_gaps_duplicates_order_and_total_bounds(recent_sequences, change_sequences):
    blocks = _return11_blocks(recent_sequences=recent_sequences, change_sequences=change_sequences)
    assert pack.returning_labels(blocks) == ()


@pytest.mark.parametrize("part", ["step", "change"])
@pytest.mark.parametrize("malformed", [None, [], (), "row", 1, True])
def test_return11_rejects_malformed_step_records(part, malformed):
    blocks = _return11_blocks()
    rows = blocks["sync"]["recent"]["steps"] if part == "step" else blocks["sync"]["changes"]
    rows[0] = malformed
    assert pack.returning_labels(blocks) == ()


@pytest.mark.parametrize("part", ["step", "change"])
@pytest.mark.parametrize("field", ["sequence", "completed", "next_step", "grade"])
def test_return11_requires_exact_step_fields(part, field):
    for missing in (False, True):
        blocks = _return11_blocks()
        rows = blocks["sync"]["recent"]["steps"] if part == "step" else blocks["sync"]["changes"]
        if missing:
            del rows[0][field]
        else:
            rows[0]["extra"] = "hidden"
        assert pack.returning_labels(blocks) == ()


@pytest.mark.parametrize("sequence", [True, False, 1, 0, -2, 2.0, "2", None])
def test_return11_rejects_bad_step_sequences(sequence):
    blocks = _return11_blocks()
    blocks["sync"]["recent"]["steps"][0]["sequence"] = sequence
    assert pack.returning_labels(blocks) == ()


@pytest.mark.parametrize(("part", "index"), [("steps", 0), ("changes", 0)])
@pytest.mark.parametrize("grade", ["reported", "reconciled", "HISTORICAL_REPORT", None, True])
def test_return11_requires_historical_grades_except_current(part, index, grade):
    blocks = _return11_blocks()
    rows = blocks["sync"]["recent"]["steps"] if part == "steps" else blocks["sync"]["changes"]
    rows[index]["grade"] = grade
    assert pack.returning_labels(blocks) == ()


def test_return11_requires_current_reported_grade():
    blocks = _return11_blocks()
    blocks["sync"]["changes"][-1]["grade"] = "historical_report"
    assert pack.returning_labels(blocks) == ()


@pytest.mark.parametrize("part", ["step", "change"])
@pytest.mark.parametrize("field", ["completed", "next_step"])
@pytest.mark.parametrize(
    "label", [None, True, 1, "", "a" * 41, "two words", "slash/value", "中文", "line\nfeed", "tab\t", "\x00"]
)
def test_return11_rejects_invalid_labels_atomically(part, field, label):
    blocks = _return11_blocks()
    rows = blocks["sync"]["recent"]["steps"] if part == "step" else blocks["sync"]["changes"]
    rows[0][field] = label
    assert pack.returning_labels(blocks) == ()


@pytest.mark.parametrize("field", ["grade", "sequence", "completed", "next_step"])
def test_return11_requires_checkpoint_fields(field):
    blocks = _return11_blocks()
    del blocks["checkpoint"][field]
    assert pack.returning_labels(blocks) == ()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("grade", "reconciled"),
        ("grade", None),
        ("grade", True),
        ("sequence", True),
        ("sequence", 4),
        ("sequence", 6),
        ("sequence", 5.0),
        ("completed", "done-4"),
        ("completed", None),
        ("completed", True),
        ("next_step", "next-4"),
        ("next_step", None),
        ("next_step", True),
    ],
)
def test_return11_requires_matching_current_checkpoint(field, value):
    blocks = _return11_blocks()
    blocks["checkpoint"][field] = value
    assert pack.returning_labels(blocks) == ()


@pytest.mark.parametrize("location", ["blocks", "checkpoint", "step", "change"])
def test_return11_rejects_interruption_recovery_and_reconciliation(location):
    blocks = _return11_blocks()
    if location == "blocks":
        blocks["interruption"] = {"state": "recheck"}
    elif location == "checkpoint":
        blocks["checkpoint"]["recovery"] = {"origin": "host_reconciled", "interval": "unknown"}
    else:
        rows = blocks["sync"]["recent"]["steps"] if location == "step" else blocks["sync"]["changes"]
        rows[0]["recovery"] = {"origin": "host_reconciled", "interval": "unknown"}
    assert pack.returning_labels(blocks) == ()


def test_return11_keeps_recent_labels_snapshot_only():
    assert pack.recent_labels(_return11_blocks()) == ()


def _covered12_blocks(after=2, through=6, change_sequences=None):
    if change_sequences is None:
        change_sequences = tuple(range(after + 1, through + 1))

    def row(sequence, final=False):
        return {
            "sequence": sequence,
            "completed": f"done-{sequence}",
            "next_step": f"next-{sequence}",
            "grade": "reported" if final else "historical_report",
        }

    return {
        "checkpoint": {
            "grade": "reported",
            "sequence": through,
            "completed": f"done-{through}",
            "next_step": f"next-{through}",
            "decision": "never-return-this",
        },
        "sync": {
            "state": "delta",
            "after": after,
            "through": through,
            "recent": {"state": "covered_by_delta"},
            "changes": [
                row(sequence, index == len(change_sequences) - 1) for index, sequence in enumerate(change_sequences)
            ],
        },
    }


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_covered12_returns_exact_authorized_suffix_without_mutation(limit):
    blocks = _covered12_blocks()
    original = copy.deepcopy(blocks)

    result = pack.covered_labels(blocks, limit)

    expected = tuple((n, f"done-{n}", f"next-{n}") for n in range(6 - limit, 6))
    assert result == expected
    assert len(result) == limit
    assert type(result) is tuple and all(type(row) is tuple for row in result)
    assert all(row[0] != blocks["checkpoint"]["sequence"] for row in result)
    assert all("never-return-this" not in row for row in result)
    assert blocks == original


@pytest.mark.parametrize(
    ("after", "through", "limit"),
    [
        (1, 3, 1),
        (1, 5, 3),
        (10, 74, 3),
        (2**63 - 65, 2**63 - 1, 3),
    ],
)
def test_covered12_accepts_sequence_and_window_bounds(after, through, limit):
    blocks = _covered12_blocks(after, through)
    assert len(blocks["sync"]["changes"]) <= 64
    assert pack.covered_labels(blocks, limit) == tuple(
        (n, f"done-{n}", f"next-{n}") for n in range(through - limit, through)
    )


def test_covered12_label_boundaries_match_returning_labels():
    blocks = _covered12_blocks()
    step = blocks["sync"]["changes"][-2]
    step["completed"] = "A"
    step["next_step"] = "a-Z0_9.-" + "x" * 32
    assert len(step["next_step"]) == 40
    assert pack.covered_labels(blocks, 1) == ((5, "A", step["next_step"]),)


@pytest.mark.parametrize("limit", [None, True, False, 0, -1, 4, 1.0, "1", [], ()])
def test_covered12_rejects_untrusted_or_out_of_range_limits(limit):
    assert pack.covered_labels(_covered12_blocks(), limit) == ()


def test_covered12_rejects_int_subclass_limit():
    class IntSubclass(int):
        pass

    assert pack.covered_labels(_covered12_blocks(), IntSubclass(1)) == ()


@pytest.mark.parametrize("malformed", [None, [], (), "blocks", 1, True])
def test_covered12_rejects_malformed_blocks(malformed):
    assert pack.covered_labels(malformed, 1) == ()


@pytest.mark.parametrize("part", ["blocks", "checkpoint", "sync", "recent", "step"])
def test_covered12_rejects_dict_subclasses(part):
    class DictSubclass(dict):
        pass

    blocks = _covered12_blocks()
    if part == "blocks":
        blocks = DictSubclass(blocks)
    elif part == "step":
        rows = blocks["sync"]["changes"]
        rows[0] = DictSubclass(rows[0])
    elif part == "recent":
        blocks["sync"]["recent"] = DictSubclass(blocks["sync"]["recent"])
    else:
        blocks[part] = DictSubclass(blocks[part])
    assert pack.covered_labels(blocks, 1) == ()


def test_covered12_rejects_changes_list_subclass():
    class ListSubclass(list):
        pass

    blocks = _covered12_blocks()
    rows = blocks["sync"]["changes"]
    blocks["sync"]["changes"] = ListSubclass(rows)
    assert pack.covered_labels(blocks, 1) == ()


@pytest.mark.parametrize("part", ["blocks", "checkpoint", "sync", "recent", "step"])
def test_covered12_requires_exact_string_keys(part):
    class StringSubclass(str):
        pass

    blocks = _covered12_blocks()
    key = "sequence" if part == "step" else "state" if part in ("sync", "recent") else "grade"
    if part == "blocks":
        target, key = blocks, "checkpoint"
    elif part == "checkpoint":
        target = blocks["checkpoint"]
    elif part in ("sync", "recent"):
        target = blocks["sync"] if part == "sync" else blocks["sync"]["recent"]
    else:
        target = blocks["sync"]["changes"][0]
    value = target.pop(key)
    target[StringSubclass(key)] = value
    assert pack.covered_labels(blocks, 1) == ()


@pytest.mark.parametrize("field", ["state", "after", "through", "recent", "changes"])
def test_covered12_requires_exact_sync_fields(field):
    for missing in (False, True):
        blocks = _covered12_blocks()
        if missing:
            del blocks["sync"][field]
        else:
            blocks["sync"][field + "_extra"] = None
        assert pack.covered_labels(blocks, 1) == ()


@pytest.mark.parametrize(
    "recent",
    [
        None,
        [],
        {},
        {"state": "reported_history"},
        {"state": "covered_by_delta", "steps": []},
        {"state": "covered_by_delta", "extra": None},
        {"state": None},
        {"state": True},
    ],
)
def test_covered12_requires_exact_covered_recent(recent):
    blocks = _covered12_blocks()
    blocks["sync"]["recent"] = recent
    assert pack.covered_labels(blocks, 1) == ()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("state", "snapshot"),
        ("state", None),
        ("state", True),
        ("after", True),
        ("after", 0),
        ("after", -1),
        ("after", 6),
        ("after", 7),
        ("after", 2.0),
        ("after", "2"),
        ("through", True),
        ("through", 2),
        ("through", 1),
        ("through", 2**63),
        ("through", 6.0),
        ("through", "6"),
        ("changes", None),
        ("changes", ()),
        ("changes", []),
    ],
)
def test_covered12_rejects_bad_sync_values(field, value):
    blocks = _covered12_blocks()
    blocks["sync"][field] = value
    assert pack.covered_labels(blocks, 1) == ()


def test_covered12_enforces_change_count_and_limit_bounds():
    assert pack.covered_labels(_covered12_blocks(after=2, through=5), 3) == ()
    assert pack.covered_labels(_covered12_blocks(after=1, through=66), 1) == ()
    blocks = _covered12_blocks(change_sequences=(3, 4, 6))
    assert pack.covered_labels(blocks, 1) == ()


@pytest.mark.parametrize(
    "sequences",
    [
        (3, 3, 5, 6),
        (3, 4, 4, 6),
        (3, 5, 6),
        (4, 3, 5, 6),
        (2, 3, 4, 5),
        (3, 4, 5, 7),
        (3, 4, 5, 6, 7),
    ],
)
def test_covered12_rejects_gaps_duplicates_order_and_length_mismatch(sequences):
    assert pack.covered_labels(_covered12_blocks(change_sequences=sequences), 1) == ()


@pytest.mark.parametrize("malformed", [None, [], (), "row", 1, True])
def test_covered12_rejects_malformed_rows_outside_display_window(malformed):
    blocks = _covered12_blocks()
    blocks["sync"]["changes"][0] = malformed
    assert pack.covered_labels(blocks, 1) == ()


@pytest.mark.parametrize("field", ["sequence", "completed", "next_step", "grade"])
def test_covered12_requires_exact_row_fields_outside_display_window(field):
    for missing in (False, True):
        blocks = _covered12_blocks()
        row = blocks["sync"]["changes"][0]
        if missing:
            del row[field]
        else:
            row["extra"] = "hidden"
        assert pack.covered_labels(blocks, 1) == ()


@pytest.mark.parametrize("sequence", [True, False, 1, 0, -2, 3.0, "3", None])
def test_covered12_rejects_bad_row_sequences(sequence):
    blocks = _covered12_blocks()
    blocks["sync"]["changes"][0]["sequence"] = sequence
    assert pack.covered_labels(blocks, 1) == ()


@pytest.mark.parametrize("index", [0, 1, 2])
@pytest.mark.parametrize("grade", ["reported", "reconciled", "HISTORICAL_REPORT", None, True])
def test_covered12_requires_historical_grades_before_current(index, grade):
    blocks = _covered12_blocks()
    blocks["sync"]["changes"][index]["grade"] = grade
    assert pack.covered_labels(blocks, 1) == ()


@pytest.mark.parametrize("grade", ["historical_report", "reconciled", "REPORTED", None, True])
def test_covered12_requires_final_reported_grade(grade):
    blocks = _covered12_blocks()
    blocks["sync"]["changes"][-1]["grade"] = grade
    assert pack.covered_labels(blocks, 1) == ()


@pytest.mark.parametrize("field", ["completed", "next_step"])
@pytest.mark.parametrize(
    "label", [None, True, 1, "", "a" * 41, "two words", "slash/value", "中文", "line\nfeed", "tab\t", "\x00"]
)
def test_covered12_rejects_invalid_labels_atomically(field, label):
    blocks = _covered12_blocks()
    blocks["sync"]["changes"][0][field] = label
    assert pack.covered_labels(blocks, 1) == ()


@pytest.mark.parametrize("field", ["grade", "sequence", "completed", "next_step"])
def test_covered12_requires_checkpoint_fields(field):
    blocks = _covered12_blocks()
    del blocks["checkpoint"][field]
    assert pack.covered_labels(blocks, 1) == ()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("grade", "reconciled"),
        ("grade", None),
        ("grade", True),
        ("sequence", True),
        ("sequence", 5),
        ("sequence", 7),
        ("sequence", 6.0),
        ("completed", "done-5"),
        ("completed", None),
        ("completed", True),
        ("next_step", "next-5"),
        ("next_step", None),
        ("next_step", True),
    ],
)
def test_covered12_requires_matching_current_checkpoint(field, value):
    blocks = _covered12_blocks()
    blocks["checkpoint"][field] = value
    assert pack.covered_labels(blocks, 1) == ()


@pytest.mark.parametrize("location", ["blocks", "checkpoint", "recent", "step", "current"])
def test_covered12_suppresses_interruption_recovery_and_recovered_entries(location):
    blocks = _covered12_blocks()
    if location == "blocks":
        blocks["interruption"] = {"state": "recheck"}
        assert pack.covered_labels(blocks, 1) == ()
        blocks = _covered12_blocks()
        blocks["recovery"] = {"interval": "unknown"}
    elif location == "checkpoint":
        blocks["checkpoint"]["recovery"] = {"interval": "unknown"}
    elif location == "recent":
        blocks["sync"]["recent"]["recovery"] = {"interval": "unknown"}
    elif location == "step":
        blocks["sync"]["changes"][0]["recovery"] = {"interval": "unknown"}
    else:
        blocks["sync"]["changes"][-1]["recovery"] = {"interval": "unknown"}
    assert pack.covered_labels(blocks, 1) == ()


def test_covered12_keeps_existing_history_projections_unchanged():
    blocks = _covered12_blocks()
    assert pack.recent_labels(blocks) == ()
    assert pack.returning_labels(blocks) == ()


def _verdict16_blocks(outcome="passed", status="observed", verdict="passed"):
    return {
        "checkpoint": {"sequence": 7},
        "previous_verification": {
            "sequence": 7,
            "verifier_sha256": "a" * 64,
            "environment_sha256": "b" * 64,
            "sources": ["project.regression"],
            "outcome": outcome,
            "verification_status": status,
            "verdict": verdict,
            "recheck_required": True,
        },
    }


@pytest.mark.parametrize(
    ("outcome", "status", "verdict", "expected"),
    [
        ("passed", "observed", "passed", "passed"),
        ("failed", "observed", "check_false", "check_false"),
        ("failed", "inconclusive", "timed_out", "timed_out"),
        ("failed", "inconclusive", "execution_error", "execution_error"),
    ],
)
def test_verdict16_classifies_exact_carried_triples_without_mutation(outcome, status, verdict, expected):
    blocks = _verdict16_blocks(outcome, status, verdict)
    original = copy.deepcopy(blocks)

    result = pack.historical_check_kind(blocks)

    assert result == expected
    assert type(result) is str
    assert blocks == original


@pytest.mark.parametrize("malformed", [None, [], (), "blocks", 1, True])
def test_verdict16_rejects_malformed_blocks(malformed):
    assert pack.historical_check_kind(malformed) == "unknown"


@pytest.mark.parametrize("previous", [None, [], (), "previous", 1, True])
def test_verdict16_rejects_malformed_previous_verification(previous):
    blocks = _verdict16_blocks()
    blocks["previous_verification"] = previous
    assert pack.historical_check_kind(blocks) == "unknown"


def test_verdict16_rejects_missing_previous_verification_and_interruption():
    assert pack.historical_check_kind({}) == "unknown"
    assert pack.historical_check_kind({"checkpoint": {}}) == "unknown"
    blocks = _verdict16_blocks()
    blocks["interruption"] = {"state": "recheck"}
    assert pack.historical_check_kind(blocks) == "unknown"


@pytest.mark.parametrize("field", ["outcome", "verification_status", "verdict", "recheck_required"])
def test_verdict16_requires_every_classification_field(field):
    blocks = _verdict16_blocks()
    del blocks["previous_verification"][field]
    assert pack.historical_check_kind(blocks) == "unknown"


@pytest.mark.parametrize("part", ["blocks", "previous_verification"])
def test_verdict16_rejects_dict_subclasses(part):
    class DictSubclass(dict):
        pass

    blocks = _verdict16_blocks()
    if part == "blocks":
        blocks = DictSubclass(blocks)
    else:
        blocks[part] = DictSubclass(blocks[part])
    assert pack.historical_check_kind(blocks) == "unknown"


@pytest.mark.parametrize("part", ["blocks", "previous_verification"])
def test_verdict16_requires_exact_string_keys(part):
    class StringSubclass(str):
        pass

    for key in (1, StringSubclass("checkpoint" if part == "blocks" else "outcome")):
        blocks = _verdict16_blocks()
        target = blocks if part == "blocks" else blocks["previous_verification"]
        original = "checkpoint" if part == "blocks" else "outcome"
        value = target.pop(original)
        target[key] = value
        assert pack.historical_check_kind(blocks) == "unknown"


@pytest.mark.parametrize("field", ["outcome", "verification_status", "verdict"])
@pytest.mark.parametrize("value", [None, True, 1, [], {}, ()])
def test_verdict16_rejects_non_string_and_unhashable_values(field, value):
    blocks = _verdict16_blocks()
    blocks["previous_verification"][field] = value
    assert pack.historical_check_kind(blocks) == "unknown"


@pytest.mark.parametrize("field", ["outcome", "verification_status", "verdict"])
def test_verdict16_rejects_string_subclass_values(field):
    class StringSubclass(str):
        pass

    blocks = _verdict16_blocks()
    previous = blocks["previous_verification"]
    previous[field] = StringSubclass(previous[field])
    assert pack.historical_check_kind(blocks) == "unknown"


@pytest.mark.parametrize("recheck_required", [False, None, 1, 0, "true", [], {}])
def test_verdict16_requires_literal_recheck_required(recheck_required):
    blocks = _verdict16_blocks()
    blocks["previous_verification"]["recheck_required"] = recheck_required
    assert pack.historical_check_kind(blocks) == "unknown"


@pytest.mark.parametrize(
    ("outcome", "status", "verdict"),
    [
        ("passed", "observed", "check_false"),
        ("passed", "observed", "timed_out"),
        ("passed", "observed", "execution_error"),
        ("passed", "inconclusive", "passed"),
        ("failed", "observed", "passed"),
        ("failed", "observed", "timed_out"),
        ("failed", "observed", "execution_error"),
        ("failed", "inconclusive", "passed"),
        ("failed", "inconclusive", "check_false"),
        ("failed", "observed", "unknown"),
        ("unknown", "observed", "passed"),
        ("failed", "unknown", "timed_out"),
        ("FAILED", "inconclusive", "timed_out"),
        ("failed", "INCONCLUSIVE", "execution_error"),
        ("failed", "inconclusive", "TIMED_OUT"),
    ],
)
def test_verdict16_rejects_unknown_and_contradictory_triples(outcome, status, verdict):
    assert pack.historical_check_kind(_verdict16_blocks(outcome, status, verdict)) == "unknown"


def _retest17_blocks():
    return {
        "checkpoint": {"sequence": 4},
        "previous_change": {
            "from_sequence": 3,
            "to_sequence": 4,
            "advisory_only": True,
            "retest": {
                "current": "recheck",
                "prior": "unknown",
                "affected": "recheck",
                "unknown": "unknown",
                "safe": "no_known_impact",
            },
            "previous_tests": {
                "current": "passed",
                "prior": "failed",
                "affected": "passed",
                "unknown": "passed",
                "safe": "passed",
            },
            "check_priority": [
                {"action": "current", "reason": "review_failure"},
                {"action": "prior", "reason": "prior_failure"},
                {"action": "affected", "reason": "affected"},
                {"action": "unknown", "reason": "unmapped"},
                {"action": "safe", "reason": "no_known_impact"},
            ],
        },
        "observations": {
            "tests": {
                "current": "failed",
                "prior": "unknown",
                "affected": "unknown",
                "unknown": "unknown",
                "safe": "unknown",
            }
        },
    }


def test_retest17_returns_first_authorized_pair_without_mutation():
    blocks = _retest17_blocks()
    original = copy.deepcopy(blocks)

    result = pack.first_retest(blocks)

    assert result == ("current", "review_failure")
    assert type(result) is tuple and all(type(value) is str for value in result)
    assert blocks == original


def test_retest17_uses_real_retest_order_and_stable_supplied_order():
    blocks = _retest17_blocks()
    previous = blocks["previous_change"]
    previous["retest"]["z.last"] = "recheck"
    previous["previous_tests"]["z.last"] = "unknown"
    blocks["observations"]["tests"]["z.last"] = "unknown"
    previous["check_priority"] = [
        {"action": "z.last", "reason": "affected"},
        {"action": "affected", "reason": "affected"},
    ]
    assert pack.first_retest(blocks) == ("z.last", "affected")

    previous["check_priority"].reverse()
    assert pack.first_retest(blocks) == ("affected", "affected")


def test_retest17_rejects_cross_priority_reordering():
    blocks = _retest17_blocks()
    priority = blocks["previous_change"]["check_priority"]
    priority[0], priority[1] = priority[1], priority[0]
    assert pack.first_retest(blocks) == ()


def test_retest17_absent_history_means_unknown_not_missing_authorization():
    blocks = _retest17_blocks()
    previous = blocks["previous_change"]
    previous["check_priority"] = [{"action": "affected", "reason": "affected"}]
    del previous["previous_tests"]
    assert pack.first_retest(blocks) == ("affected", "affected")

    previous["previous_tests"] = {}
    assert pack.first_retest(blocks) == ("affected", "affected")


@pytest.mark.parametrize("mapping", ["tests", "retest"])
def test_retest17_requires_explicit_current_and_retest_grants(mapping):
    blocks = _retest17_blocks()
    target = blocks["observations"] if mapping == "tests" else blocks["previous_change"]
    del target[mapping]["current"]
    assert pack.first_retest(blocks) == ()


def test_retest17_does_not_infer_absent_historical_failure():
    blocks = _retest17_blocks()
    del blocks["previous_change"]["previous_tests"]["prior"]
    assert pack.first_retest(blocks) == ()


def test_retest17_ignores_unlisted_observations_and_retest_entries():
    blocks = _retest17_blocks()
    blocks["observations"]["tests"]["hidden"] = "failed"
    blocks["previous_change"]["retest"]["hidden"] = "recheck"
    blocks["previous_change"]["previous_tests"]["hidden"] = "failed"
    assert pack.first_retest(blocks) == ("current", "review_failure")

    blocks["previous_change"]["check_priority"] = [
        {"action": "hidden", "reason": "review_failure"},
        *blocks["previous_change"]["check_priority"],
    ]
    assert pack.first_retest(blocks) == ("hidden", "review_failure")


def test_retest17_current_pass_supersedes_without_subset_salvage():
    blocks = _retest17_blocks()
    blocks["observations"]["tests"]["current"] = "passed"
    assert pack.first_retest(blocks) == ()


def test_retest17_suppresses_no_known_impact():
    blocks = _retest17_blocks()
    blocks["previous_change"]["check_priority"] = [{"action": "safe", "reason": "no_known_impact"}]
    assert pack.first_retest(blocks) == ()


@pytest.mark.parametrize("reason", ["prior_failure", "affected", "unmapped", "no_known_impact", "unknown"])
def test_retest17_rejects_contradictory_supplied_reason(reason):
    blocks = _retest17_blocks()
    blocks["previous_change"]["check_priority"][0]["reason"] = reason
    assert pack.first_retest(blocks) == ()


def test_retest17_rejects_duplicate_aliases_atomically():
    blocks = _retest17_blocks()
    duplicate = copy.deepcopy(blocks["previous_change"]["check_priority"][0])
    blocks["previous_change"]["check_priority"].append(duplicate)
    assert pack.first_retest(blocks) == ()


@pytest.mark.parametrize("size", [0, 65])
def test_retest17_enforces_priority_bounds(size):
    blocks = _retest17_blocks()
    previous = blocks["previous_change"]
    aliases = [f"check-{index}" for index in range(size)]
    previous["check_priority"] = [{"action": alias, "reason": "review_failure"} for alias in aliases]
    previous["retest"] = dict.fromkeys(aliases, "recheck")
    previous["previous_tests"] = {}
    blocks["observations"]["tests"] = dict.fromkeys(aliases, "failed")
    assert pack.first_retest(blocks) == ()


def test_retest17_accepts_exact_64_entry_boundary():
    blocks = _retest17_blocks()
    previous = blocks["previous_change"]
    aliases = [f"check-{index}" for index in range(64)]
    previous["check_priority"] = [{"action": alias, "reason": "review_failure"} for alias in aliases]
    previous["retest"] = dict.fromkeys(aliases, "recheck")
    previous["previous_tests"] = {}
    blocks["observations"]["tests"] = dict.fromkeys(aliases, "failed")
    assert pack.first_retest(blocks) == ("check-0", "review_failure")


@pytest.mark.parametrize("malformed", [None, [], (), "blocks", 1, True])
def test_retest17_rejects_malformed_blocks(malformed):
    assert pack.first_retest(malformed) == ()


@pytest.mark.parametrize(
    "path",
    [
        ("checkpoint",),
        ("previous_change",),
        ("observations",),
        ("observations", "tests"),
        ("previous_change", "retest"),
        ("previous_change", "check_priority"),
        ("previous_change", "from_sequence"),
        ("previous_change", "to_sequence"),
        ("previous_change", "advisory_only"),
    ],
)
def test_retest17_rejects_missing_scoped_inputs(path):
    blocks = _retest17_blocks()
    parent = blocks
    for key in path[:-1]:
        parent = parent[key]
    del parent[path[-1]]
    assert pack.first_retest(blocks) == ()


@pytest.mark.parametrize(
    "part", ["blocks", "checkpoint", "previous_change", "observations", "tests", "retest", "previous_tests", "item"]
)
def test_retest17_rejects_dict_subclasses(part):
    class DictSubclass(dict):
        pass

    blocks = _retest17_blocks()
    if part == "blocks":
        blocks = DictSubclass(blocks)
    elif part in ("checkpoint", "previous_change", "observations"):
        blocks[part] = DictSubclass(blocks[part])
    elif part == "tests":
        blocks["observations"]["tests"] = DictSubclass(blocks["observations"]["tests"])
    elif part == "item":
        blocks["previous_change"]["check_priority"][0] = DictSubclass(blocks["previous_change"]["check_priority"][0])
    else:
        blocks["previous_change"][part] = DictSubclass(blocks["previous_change"][part])
    assert pack.first_retest(blocks) == ()


def test_retest17_rejects_priority_list_subclass():
    class ListSubclass(list):
        pass

    blocks = _retest17_blocks()
    previous = blocks["previous_change"]
    previous["check_priority"] = ListSubclass(previous["check_priority"])
    assert pack.first_retest(blocks) == ()


@pytest.mark.parametrize("mapping", ["tests", "retest", "previous_tests"])
@pytest.mark.parametrize("malformed", [None, [], (), "mapping", 1, True])
def test_retest17_rejects_malformed_maps(mapping, malformed):
    blocks = _retest17_blocks()
    target = blocks["observations"] if mapping == "tests" else blocks["previous_change"]
    target[mapping] = malformed
    assert pack.first_retest(blocks) == ()


@pytest.mark.parametrize(
    "part", ["blocks", "checkpoint", "previous_change", "observations", "tests", "retest", "previous_tests", "item"]
)
def test_retest17_requires_plain_string_keys(part):
    class StringSubclass(str):
        pass

    for key in (1, StringSubclass("x")):
        blocks = _retest17_blocks()
        if part == "blocks":
            target = blocks
        elif part in ("checkpoint", "previous_change", "observations"):
            target = blocks[part]
        elif part == "tests":
            target = blocks["observations"]["tests"]
        elif part == "item":
            target = blocks["previous_change"]["check_priority"][0]
        else:
            target = blocks["previous_change"][part]
        target[key] = "hidden"
        assert pack.first_retest(blocks) == ()


@pytest.mark.parametrize("field", ["action", "reason"])
@pytest.mark.parametrize("value", [None, True, 1, [], {}, ()])
def test_retest17_rejects_non_string_or_unhashable_priority_values(field, value):
    blocks = _retest17_blocks()
    blocks["previous_change"]["check_priority"][0][field] = value
    assert pack.first_retest(blocks) == ()


@pytest.mark.parametrize("mapping", ["tests", "retest", "previous_tests"])
@pytest.mark.parametrize("value", [None, True, 1, [], {}, ()])
def test_retest17_rejects_invalid_or_unhashable_row_values(mapping, value):
    blocks = _retest17_blocks()
    target = blocks["observations"] if mapping == "tests" else blocks["previous_change"]
    target[mapping]["current"] = value
    assert pack.first_retest(blocks) == ()


@pytest.mark.parametrize("part", ["action", "reason", "tests", "retest", "previous_tests"])
def test_retest17_rejects_string_subclasses(part):
    class StringSubclass(str):
        pass

    blocks = _retest17_blocks()
    previous = blocks["previous_change"]
    if part in ("action", "reason"):
        item = previous["check_priority"][0]
        item[part] = StringSubclass(item[part])
    else:
        target = blocks["observations"] if part == "tests" else previous
        target[part]["current"] = StringSubclass(target[part]["current"])
    assert pack.first_retest(blocks) == ()


@pytest.mark.parametrize("item", [None, [], (), "item", 1, True, {}, {"action": "current"}])
def test_retest17_rejects_malformed_priority_items(item):
    blocks = _retest17_blocks()
    blocks["previous_change"]["check_priority"][0] = item
    assert pack.first_retest(blocks) == ()


def test_retest17_requires_exact_priority_item_fields():
    blocks = _retest17_blocks()
    blocks["previous_change"]["check_priority"][0]["extra"] = "hidden"
    assert pack.first_retest(blocks) == ()


@pytest.mark.parametrize(
    ("from_sequence", "to_sequence", "checkpoint_sequence"),
    [
        (True, 4, 4),
        (3, True, 4),
        (3, 4, True),
        (0, 4, 4),
        (2, 4, 4),
        (4, 4, 4),
        (3, 5, 4),
        (3, 4, 5),
        (3.0, 4, 4),
        (3, 2**63, 2**63),
    ],
)
def test_retest17_requires_adjacent_matching_checkpoint_sequence(from_sequence, to_sequence, checkpoint_sequence):
    blocks = _retest17_blocks()
    previous = blocks["previous_change"]
    previous["from_sequence"] = from_sequence
    previous["to_sequence"] = to_sequence
    blocks["checkpoint"]["sequence"] = checkpoint_sequence
    assert pack.first_retest(blocks) == ()


@pytest.mark.parametrize("advisory_only", [False, 1, None, "true"])
def test_retest17_requires_literal_advisory_only(advisory_only):
    blocks = _retest17_blocks()
    blocks["previous_change"]["advisory_only"] = advisory_only
    assert pack.first_retest(blocks) == ()


@pytest.mark.parametrize("key", ["interruption", "recovery"])
def test_retest17_rejects_interruption_or_checkpoint_recovery(key):
    blocks = _retest17_blocks()
    target = blocks if key == "interruption" else blocks["checkpoint"]
    target[key] = {"state": "recheck"}
    assert pack.first_retest(blocks) == ()


def test_required27_real_release_complete_fields_and_budget(args, release):
    import threading

    _, _, publish = release
    session = run(*args, *publish())["session"]
    payload, remaining = pack.compose_required(
        session,
        required_fields=("goal", "constraint"),
        total=100000,
        reserved=11,
        count=len,
        cancel=threading.Event(),
    )
    envelope = json.loads(payload)
    assert type(payload) is bytes and len(payload) <= 65536
    assert remaining == 100000 - 11 - len(payload)
    for name in ("goal", "constraint"):
        field = envelope["blocks"][name]
        assert field["state"] == "known" and field["items"]
        for item in field["items"]:
            assert item["citation"]["verification"] == "git_line_match"
            assert item["citation"]["commit"]
            assert "path" not in item and "path" not in item["citation"]


def test_required27_missing_field_is_actionable_evidence(args, release):
    import threading

    _, _, publish = release
    session = run(*args, *publish())["session"]
    with pytest.raises(ValueError, match="^PACK_EVIDENCE$"):
        pack.compose_required(
            session,
            required_fields=("goal", "risk"),
            total=100000,
            reserved=0,
            count=len,
            cancel=threading.Event(),
        )


def test_required27_complete_coverage_over_budget(args, release):
    import threading

    _, _, publish = release
    session = run(*args, *publish())["session"]
    with pytest.raises(ValueError, match="^PACK_BUDGET$"):
        pack.compose_required(
            session,
            required_fields=("goal", "constraint"),
            total=1,
            reserved=0,
            count=len,
            cancel=threading.Event(),
        )


def test_required27_cancellation_during_metering(args, release):
    import threading

    _, _, publish = release
    session = run(*args, *publish())["session"]
    cancel = threading.Event()
    calls = []

    def meter(data):
        calls.append(data)
        cancel.set()
        return len(data)

    with pytest.raises(ValueError, match="^PACK_CANCELLED$"):
        pack.compose_required(
            session,
            required_fields=("goal", "constraint"),
            total=100000,
            reserved=0,
            count=meter,
            cancel=cancel,
        )
    assert len(calls) == 1


def test_required27_release_loss_during_metering_is_unavailable(args, release):
    import threading

    _, path, publish = release
    session = run(*args, *publish())["session"]
    calls = []

    def meter(data):
        calls.append(data)
        if len(calls) == 1:
            path.unlink()
        return len(data)

    with pytest.raises(ValueError, match="^PACK_UNAVAILABLE$"):
        pack.compose_required(
            session,
            required_fields=("goal", "constraint"),
            total=100000,
            reserved=0,
            count=meter,
            cancel=threading.Event(),
        )
    assert len(calls) == 2


def _task33_config(project, purpose, *, ordered=False, migration=True):
    catalog = project[3]["catalog"]
    catalog["action_requirements"] = {
        "inspect": ["fact:goal:g"],
        "migrate": ["fact:constraint:p"] if migration else ["decision:migration:private"],
        "ship": ["test:check"],
    }
    if ordered:
        catalog["action_order"] = ["migrate", "ship", "inspect"]
    if purpose in ("overview", "new_task"):
        return project[-1]()[0], None
    rotate, pin = _task33_handoff(project)
    path, pin = rotate(pin, actions=("check",), environment="e" * 64)
    return path, pin


@pytest.mark.parametrize("purpose", ["overview", "new_task", "resume", "debug", "review", "handoff"])
def test_task33_real_six_purposes(project, purpose):
    path, _ = _task33_config(project, purpose, migration=False)
    calls = []

    def permit(action):
        calls.append(action)
        return True

    result = pack.review_task(path, purpose=purpose, total=100000, reserved=7, count=len, permit=permit)

    assert result["state"] == "ready"
    assert type(result["payload"]) is bytes
    assert json.loads(result["payload"])["purpose"] == purpose
    assert result["purpose"] == purpose
    assert result["tokens"] == len(result["payload"]) > 0
    assert result["remaining"] == 100000 - 7 - result["tokens"]
    assert result["advice"] == {
        "inspect": "recheck_before_execution",
        "migrate": "missing_evidence",
        "ship": "verify_evidence" if purpose not in ("overview", "new_task") else "missing_evidence",
    }
    assert calls == ["inspect", "inspect"]
    envelope = json.loads(result["payload"])
    assert envelope["blocks"]["actions"]["inspect"]["state"] == "ready_for_host_check"
    assert set(envelope["blocks"]["actions"]) == set(result["advice"])
    assert "advice" not in envelope


def test_task33_exact_and_insufficient_budget_retain_action_dependencies(project):
    path, _ = _task33_config(project, "review")
    generous = pack.review_task(path, purpose="review", total=100000, reserved=0, count=len, permit=lambda _: True)
    exact = pack.review_task(
        path,
        purpose="review",
        total=generous["tokens"],
        reserved=0,
        count=len,
        permit=lambda _: True,
    )
    assert exact["payload"] == generous["payload"]
    assert exact["remaining"] == 0
    envelope = json.loads(exact["payload"])
    for name in ("project", "constraint", "risk", "changes", "checkpoint", "observations", "actions"):
        assert name in envelope["blocks"] and name not in envelope["omitted"]

    calls = []
    blocked = pack.review_task(
        path,
        purpose="review",
        total=1,
        reserved=0,
        count=len,
        permit=lambda action: calls.append(action) or True,
    )
    assert blocked == {"state": "budget_blocked"}
    assert calls == ["inspect", "migrate", "inspect", "migrate"]


def test_task33_denied_migration_does_not_freeze_analysis_and_order(project):
    path, _ = _task33_config(project, "handoff", ordered=True)
    calls = []

    def permit(action):
        calls.append(action)
        return action == "inspect"

    result = pack.review_task(path, purpose="handoff", total=100000, reserved=0, count=len, permit=permit)
    assert result["state"] == "ready"
    assert list(result["advice"]) == ["migrate", "ship", "inspect"]
    assert result["advice"] == {
        "migrate": "request_permission",
        "ship": "verify_evidence",
        "inspect": "recheck_before_execution",
    }
    assert calls == ["migrate", "inspect", "migrate", "inspect"]
    assert b"migrate" in result["payload"]


@pytest.mark.parametrize("answer", [False, None, 0, 1, "true", [], {}])
def test_task33_malformed_or_false_permit_denies_only_action(project, answer):
    path, _ = _task33_config(project, "resume")
    result = pack.review_task(path, purpose="resume", total=100000, reserved=0, count=len, permit=lambda _: answer)
    assert result["state"] == "ready"
    assert result["advice"]["inspect"] == "request_permission"
    assert result["advice"]["migrate"] == "request_permission"
    assert result["advice"]["ship"] == "verify_evidence"


def test_task33_permit_exception_is_local_denial(project):
    path, _ = _task33_config(project, "resume")

    def permit(action):
        if action == "migrate":
            raise RuntimeError("private permission detail")
        return True

    result = pack.review_task(path, purpose="resume", total=100000, reserved=0, count=len, permit=permit)
    assert result["advice"]["migrate"] == "request_permission"
    assert result["advice"]["inspect"] == "recheck_before_execution"


def test_task33_policy_drift_and_unstable_meter_are_unavailable(project):
    path, _ = _task33_config(project, "review")
    answers = iter((True, False))
    with pytest.raises(ValueError, match="^TASK_UNAVAILABLE$"):
        pack.review_task(
            path,
            purpose="review",
            total=100000,
            reserved=0,
            count=len,
            permit=lambda _: next(answers),
        )

    counts = iter((100, 101))
    with pytest.raises(ValueError, match="^TASK_UNAVAILABLE$"):
        pack.review_task(
            path,
            purpose="review",
            total=100000,
            reserved=0,
            count=lambda _: next(counts),
            permit=lambda _: True,
        )


def test_task33_count_revocation_is_unavailable(project):
    from strata_memory.application.host_grant import revoke_session

    path, pin = _task33_config(project, "review")

    def count(data):
        revoke_session(project[1], pin)
        return len(data)

    with pytest.raises(ValueError, match="^TASK_UNAVAILABLE$") as caught:
        pack.review_task(path, purpose="review", total=100000, reserved=0, count=count, permit=lambda _: True)
    assert caught.value.__cause__ is None


def test_task33_no_rules_has_empty_advice_without_permit(project):
    rotate, pin = _task33_handoff(project)
    path, _ = rotate(pin)

    def forbidden(_):
        raise AssertionError("permit must not be queried without actions")

    result = pack.review_task(path, purpose="handoff", total=100000, reserved=0, count=len, permit=forbidden)
    assert result["state"] == "ready" and result["advice"] == {}
    assert "actions" not in json.loads(result["payload"])["blocks"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"purpose": "interruption"},
        {"purpose": 1},
        {"total": True},
        {"reserved": -1},
        {"count": None},
        {"permit": None},
    ],
)
def test_task33_rejects_malformed_call(project, overrides):
    path, _ = _task33_config(project, "handoff")
    arguments = dict(purpose="handoff", total=100000, reserved=0, count=len, permit=lambda _: True)
    arguments.update(overrides)
    with pytest.raises(ValueError, match="^TASK_UNAVAILABLE$"):
        pack.review_task(path, **arguments)


def test_citation45_real_release_uses_live_nonconstant_source_revision(args, release):
    import threading

    obj, _, publish = release
    obj["git_sources"]["revision"] = 2**63 - 1
    session = run(*args, *publish())["session"]

    payload, remaining = pack.compose_required(
        session,
        required_fields=("goal", "constraint"),
        total=100000,
        reserved=13,
        count=len,
        cancel=threading.Event(),
    )

    envelope = json.loads(payload)
    expected_commit = obj["facts"][0]["evidence"]["commit"]
    assert remaining == 100000 - 13 - len(payload)
    for name in ("goal", "constraint"):
        for item in envelope["blocks"][name]["items"]:
            citation = item["citation"]
            assert item["text"].strip() and "path" not in item and "path" not in citation
            assert citation["verification"] == "git_line_match"
            assert citation["commit"] == expected_commit and len(expected_commit) in (40, 64)
            assert type(citation["line"]) is int and 0 < citation["line"] < 2**63
            assert citation["source_revision"] == 2**63 - 1
            assert len(citation["section_sha256"]) == 64
            assert citation["section_sha256"] == citation["section_sha256"].lower()


def test_citation45_invalid_first_variant_is_not_metered(args, release, monkeypatch):
    import threading

    _, _, publish = release
    session = run(*args, *publish())["session"]
    real_variants = pack._variants

    def corrupt_first(bridge, purpose, report, *, optimize=False):
        for index, payload in enumerate(real_variants(bridge, purpose, report, optimize=optimize)):
            if index == 0:
                envelope = json.loads(payload)
                envelope["blocks"]["constraint"]["items"][0]["citation"]["line"] = 0
                payload = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()
            yield payload

    monkeypatch.setattr(pack, "_variants", corrupt_first)
    calls = []

    def count(payload):
        calls.append(payload)
        return len(payload)

    payload, _ = pack.compose_required(
        session,
        required_fields=("goal", "constraint"),
        total=100000,
        reserved=0,
        count=count,
        cancel=threading.Event(),
    )

    # The first generated variant is corrupt; the next valid variant is selected.
    assert len(calls) == 2 and calls == [payload, payload]
    assert json.loads(payload)["blocks"]["constraint"]["items"][0]["citation"]["line"] > 0


@pytest.mark.parametrize(
    ("location", "field", "value"),
    [
        ("item", "text", ""),
        ("item", "text", " \t\r\n"),
        ("item", "text", None),
        ("item", "path", "spec.md"),
        ("citation", "path", "spec.md"),
        ("citation", "verification", "unverified"),
        ("citation", "commit", "A" * 40),
        ("citation", "commit", "0" * 40),
        ("citation", "commit", "a" * 39),
        ("citation", "commit", None),
        ("citation", "line", True),
        ("citation", "line", 0),
        ("citation", "line", 2**63),
        ("citation", "source_revision", True),
        ("citation", "source_revision", 0),
        ("citation", "source_revision", 2**63),
        ("citation", "source_revision", 2),
        ("citation", "section_sha256", "A" * 64),
        ("citation", "section_sha256", "a" * 63),
        ("citation", "section_sha256", None),
    ],
)
def test_citation45_corrupt_real_variants_are_evidence_without_metering(
    args, release, monkeypatch, location, field, value
):
    import threading

    _, _, publish = release
    session = run(*args, *publish())["session"]
    real_variants = pack._variants

    def corrupt_all(bridge, purpose, report, *, optimize=False):
        for payload in real_variants(bridge, purpose, report, optimize=optimize):
            envelope = json.loads(payload)
            # Leave goal intact: corrupting only a later required item proves
            # that one valid citation cannot certify the whole required set.
            item = envelope["blocks"]["constraint"]["items"][0]
            target = item if location == "item" else item["citation"]
            target[field] = value
            yield json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()

    monkeypatch.setattr(pack, "_variants", corrupt_all)
    calls = []

    def count(payload):
        calls.append(payload)
        return len(payload)

    with pytest.raises(ValueError, match="^PACK_EVIDENCE$"):
        pack.compose_required(
            session,
            required_fields=("goal", "constraint"),
            total=100000,
            reserved=0,
            count=count,
            cancel=threading.Event(),
        )
    assert calls == []
