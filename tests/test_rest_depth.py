"""UX-REST-DEPTH: local_rest caps outbound JSON containers at 128 (root = 1).

Offline only: httpx.AsyncClient is replaced by a recording MockTransport, so a refusal
is proven by "no client was built, no request was seen" and an acceptance by the exact
bytes that reached the transport. The limit is a deterministic property of the input,
independent of the interpreter's recursion limit (3.12 encodes a 5000-deep dict that
3.11 cannot; both must refuse it identically).
"""

import collections
import json
import sys

import httpx
import pytest

import strata_memory.client as client_module
from strata_memory.client import StrataRemoteError, local_rest

ORIGIN = "http://127.0.0.1:8123"
TOKEN = "rest-depth-synthetic-token"
MARKER = "depth-marker-'\"[]{}"
LIMIT = client_module._REST_DEPTH_LIMIT

ACK = {
    "schema_version": "1.0",
    "request_id": "rid-depth-1",
    "status": "ok",
    "memory_id": "mem-depth",
    "memory_type": "factual_truth",
    "layer": "fact",
    "indexed": False,
    "deduplicated": False,
    "superseded": False,
}
GET = dict(ACK, status="active")
RECALL = {
    "schema_version": "1.0",
    "request_id": "rid-depth-2",
    "status": "ok",
    "memories": [],
}
READY = {"status": "ready", "retrieval_mode": "lexical_bm25"}


def _chain(containers, leaf):
    """A dict chain of exactly ``containers`` containers wrapped around ``leaf``."""
    value = leaf
    for _ in range(containers):
        value = {"n": value}
    return value


def _mixed_chain(containers, leaf):
    """A chain of exactly ``containers`` containers rotating dict, list and tuple."""
    value = leaf
    for index in range(containers):
        value = {"n": value} if index % 3 == 0 else [value] if index % 3 == 1 else (value,)
    return value


def _diamond(levels):
    """One container per level referenced twice by the next: 2**levels paths, levels + 1 containers."""
    value = [MARKER]
    for _ in range(levels):
        value = [value, value]
    return value


class _HushList(list):
    """A list subclass whose __iter__ hides its stored items from the iteration protocol."""

    def __iter__(self):
        return iter(())


Point = collections.namedtuple("Point", "x y")


def _reply(request):
    operation = request.url.path.rsplit("/", 1)[-1]
    if operation == "readyz":
        body = READY
    elif operation == "recall":
        body = RECALL
    elif operation == "get":
        body = dict(GET, memory_id=json.loads(request.content)["memory_id"])
    else:
        body = ACK
    return httpx.Response(
        200,
        headers={"content-type": "application/json"},
        content=json.dumps(body).encode(),
    )


@pytest.fixture
def rest(monkeypatch):
    """Route local_rest through a recording synthetic transport."""
    seen = {"requests": [], "options": None}
    real = httpx.AsyncClient

    async def recorded(request):
        seen["requests"].append(request)
        return _reply(request)

    def factory(**options):
        seen["options"] = options
        return real(transport=httpx.MockTransport(recorded), **options)

    monkeypatch.setattr(client_module.httpx, "AsyncClient", factory)
    return seen


async def _refused(rest, operation, arguments):
    """The constant INVALID_ARGUMENT, no cause, no raw input, no client built, no request sent."""
    rest.update(requests=[], options=None)
    with pytest.raises(ValueError) as caught:
        await local_rest(ORIGIN, TOKEN, operation, arguments)
    error = caught.value
    assert type(error) is client_module._InvalidRestArgument
    assert isinstance(error, StrataRemoteError) and error.code == "INVALID_ARGUMENT"
    assert str(error) == "Arguments do not match the tool contract."
    assert error.__cause__ is None and (error.__suppress_context__ or error.__context__ is None)
    assert MARKER not in repr(error) and "n" * 40 not in repr(error)
    assert rest["options"] is None and rest["requests"] == []


async def _accepted(rest, operation, arguments, body=None):
    """The exact encoding reached the transport once; the validated reply is returned."""
    rest.update(requests=[], options=None)
    data = await local_rest(ORIGIN, TOKEN, operation, arguments)
    assert rest["options"] is not None
    assert len(rest["requests"]) == 1
    request = rest["requests"][0]
    assert request.method == ("GET" if operation == "ready" else "POST")
    expected = body if body is not None else json.dumps(arguments, ensure_ascii=False, allow_nan=False).encode()
    assert request.content == expected
    assert data["status"] in ("ready", "ok", "active")
    return request


# ---- the boundary itself ---------------------------------------------------------------------------------


@pytest.mark.parametrize("operation", ["remember", "recall", "get"])
@pytest.mark.parametrize("extra", [0, 1, 2])
async def test_depth_128_is_accepted_and_129_is_refused(rest, operation, extra):
    """The root dict is depth 1: LIMIT containers in total still fit; one more does not.

    ``extra`` adds that many list levels below the root so the chain is not only dicts.
    """
    get_fields = {"memory_id": "mem-depth"} if operation == "get" else {}
    at_limit = {"a": _chain(LIMIT - 1 - 2 * extra, MARKER)}
    too_deep = {"a": _chain(LIMIT - 2 * extra, MARKER)}
    for _ in range(extra):
        at_limit = {"a": [at_limit]}
        too_deep = {"a": [too_deep]}
    await _accepted(rest, operation, {**get_fields, **at_limit})
    await _refused(rest, operation, {**get_fields, **too_deep})


@pytest.mark.parametrize("operation", ["remember", "recall", "get"])
async def test_original_deep_reproducer_is_refused_before_transport(rest, operation):
    """The owner's 5000-deep dict, under a dict, a list or an int key, never reaches MockTransport."""
    nested = {"fact_claim": MARKER}
    for _ in range(5000):
        nested = {"nested": nested}
    for arguments in (nested, {"a": [nested]}, {"a": {1: nested}}):
        await _refused(rest, operation, arguments)


async def test_wider_than_any_recursion_limit_is_still_bounded(rest):
    """The encoder stops at the cap even for a deeply nested object."""
    deep = _chain(100000, MARKER)
    await _refused(rest, "remember", deep)


@pytest.mark.parametrize("extra", [0, 1, 2])
async def test_mixed_list_tuple_dict_chain_counts_every_container(rest, extra):
    """Tuples encode as arrays and count exactly like lists and dicts, so mixed depth is additive."""
    fitting = {"a": _mixed_chain(LIMIT - 1 - 2 * extra, MARKER)}
    too_deep = {"a": _mixed_chain(LIMIT - 2 * extra, MARKER)}
    for _ in range(extra):
        fitting = {"a": (fitting, 1)}
        too_deep = {"a": (too_deep, 1)}
    await _accepted(rest, "remember", fitting)
    await _refused(rest, "remember", too_deep)


# ---- cycles and sharing -----------------------------------------------------------------------------------


@pytest.mark.parametrize("label", ["dict_self", "list_self", "tuple_holder", "mutual", "deep_then_cycle"])
async def test_cycle_stops_at_the_limit_and_is_refused(rest, label):
    """A cycle has no bottom: the walk stops at depth 129 even though nothing new is ever met."""
    if label == "dict_self":
        arguments = {"a": {}}
        arguments["a"]["self"] = arguments["a"]
    elif label == "list_self":
        arguments = {"a": []}
        arguments["a"].append(arguments["a"])
    elif label == "tuple_holder":
        holder = []
        arguments = {"a": (holder,)}
        holder.append(arguments["a"])
    elif label == "mutual":
        first, second = {}, {}
        first["b"] = second
        second["a"] = first
        arguments = {"a": first}
    else:
        arguments = _chain(LIMIT - 3, MARKER)
        arguments["n"]["n"] = arguments
    await _refused(rest, "remember", arguments)


@pytest.mark.parametrize("levels", [2, 5])
async def test_small_shared_subgraph_encodes_exactly(rest, levels):
    """2**levels paths over levels + 1 containers: a shallow alias is legal."""
    arguments = {"aliases": _diamond(levels)}
    await _accepted(rest, "remember", arguments)


async def test_alias_reused_deeper_is_still_judged_by_its_deepest_position(rest):
    """The same list at a legal depth and again under a chain to depth 129: refused for the latter."""
    shared = [MARKER]
    await _refused(rest, "remember", {"shallow": shared, "deep": _chain(LIMIT - 1, shared)})
    await _accepted(rest, "remember", {"shallow": shared, "deep": _chain(LIMIT - 2, shared)})
    shallow = {"first": shared, "second": shared, "third": [shared, shared]}
    await _accepted(rest, "remember", shallow)


async def test_diamond_that_reaches_depth_129_through_sharing_is_refused(rest):
    """A shared subgraph is judged by where it sits, not by how few containers it owns."""
    shared = _diamond(10)  # 11 containers; its own deepest point is 11 below its root
    await _accepted(rest, "remember", {"a": _chain(LIMIT - 12, shared)})
    await _refused(rest, "remember", {"a": _chain(LIMIT - 11, shared)})


# ---- what is not a container -------------------------------------------------------------------------------


async def test_quotes_and_brackets_inside_strings_never_count(rest):
    """Only containers count; a long string of quotes and brackets is a leaf at depth 2."""
    arguments = {
        "q": MARKER * 1000,
        "r": "[" * 5000 + "]" * 5000,
        "s": '{"a": [' * 2000,
    }
    await _accepted(rest, "recall", arguments)


async def test_scalars_empty_containers_and_key_types_are_unchanged(rest):
    """Empty values and the key types json supports encode exactly as before; nothing is reordered."""
    arguments = {
        2: "int",
        1.5: "float",
        True: "bool",
        None: "none",
        "text": "amber é",
        "empty_dict": {},
        "empty_list": [],
        "empty_tuple": (),
        "zero": 0,
        "nothing": None,
    }
    await _accepted(rest, "remember", arguments)


@pytest.mark.parametrize(
    "label,factory",
    [
        ("ordered_dict", lambda: collections.OrderedDict(n=MARKER)),
        ("default_dict", lambda: collections.defaultdict(dict, n=MARKER)),
        ("namedtuple", lambda: Point(MARKER, 1)),
        ("plain_subclass", _HushList),
    ],
)
async def test_supported_subclasses_count_as_containers(rest, label, factory):
    """Subclasses that json encodes are containers at their own depth: at 128 accepted, at 129 refused."""
    await _accepted(rest, "remember", {"a": _chain(LIMIT - 2, factory())})
    await _refused(rest, "remember", {"a": _chain(LIMIT - 1, factory())})


async def test_subclass_is_judged_by_what_is_encoded(rest):
    # A contradictory iterator may produce an unmatched closing bracket
    # with the streaming encoder. It must never reach the transport.
    obj = {"a": _HushList([MARKER])}
    try:
        json.loads("".join(json.JSONEncoder().iterencode(obj)))
    except ValueError:
        await _refused(rest, "remember", obj)
    else:
        await _accepted(rest, "remember", obj)

    class Extra(list):
        def __iter__(self):
            yield _chain(LIMIT, MARKER)

    await _refused(rest, "remember", {"a": Extra([0])})


async def test_wire_bytes_and_shared_objects_are_bounded(rest):
    cap = 1024 * 1024
    text = "例" + "x" * (cap - len(json.dumps({"a": "例"}, ensure_ascii=False).encode()))
    await _accepted(rest, "remember", {"a": text})
    await _refused(rest, "remember", {"a": text + "!"})
    # Enough to exceed the limit. Only traverse the first MiB of encoded data.
    await _refused(rest, "remember", {"a": _diamond(17)})


async def test_get_at_the_limit_binds_the_exact_requested_id(rest):
    """UX-GET-41 is untouched at the boundary: the nested get still succeeds only for its own id."""
    await _accepted(
        rest,
        "get",
        {"memory_id": "mem-depth", "payload": _mixed_chain(LIMIT - 1, MARKER)},
    )
    await _refused(rest, "get", {"memory_id": "mem-depth", "payload": _mixed_chain(LIMIT, MARKER)})


async def test_ready_and_plain_calls_are_untouched(rest):
    await _accepted(rest, "ready", None, body=b"")
    request = await _accepted(rest, "remember", {"fact_claim": MARKER})
    assert request.headers["content-type"] == "application/json"


async def test_unserializable_deep_value_is_still_invalid_argument(rest):
    """Depth does not replace the encoder's own checks; an unencodable value fails closed either way."""
    await _refused(rest, "remember", {"a": object()})
    await _refused(rest, "remember", {"a": _chain(LIMIT - 1, object())})


async def test_depth_check_never_touches_the_recursion_limit_or_global_state():
    before = sys.getrecursionlimit()
    with pytest.raises(ValueError):
        client_module._rest_body(_chain(100000, 1))
    assert client_module._rest_body(_chain(LIMIT, 1))
    assert sys.getrecursionlimit() == before


async def test_container_exception_is_redacted_before_transport(rest):
    class BrokenList(list):
        def __iter__(self):
            raise RuntimeError(MARKER)

    await _refused(rest, "remember", {"values": BrokenList([1])})
