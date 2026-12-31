"""Drift check for managed Strata markdown projections.

Compares an original projection to a regeneration. Validity of the managed
header is required before any drift result. This detects accidental drift; it
does not authenticate a document.
"""

import datetime
import hashlib
import json

_MAX_BYTES = 8 * 1024 * 1024

_FILENAMES = frozenset(
    (
        "L0_profile.md",
        "factual_truth.md",
        "user_preference.md",
        "procedure_rule.md",
        "episodic_event.md",
        "decision_record.md",
    )
)

_STAMP_PREFIX = "<!-- strata_md_v1 "
_STAMP_SUFFIX = " -->"
_HEX = "0123456789abcdef"
_UNVERIFIED = ("unverified", frozenset())
# Lines 0..8 each need a terminating LF. Later separators are body and stay uncollected.
_HEADER_LF_COUNT = 9


def compare(text, *, scope_line, filename, expected, deleted):
    """Return (state, hits) for original text versus regenerated expected.

    state is 'current', 'stale', or 'unverified'. hits is the frozenset of
    managed header IDs from a validated original that also appear in deleted.
    Invalid callers and malformed supplied documents return unverified and
    never raise.
    """
    try:
        return _compare(text, scope_line, filename, expected, deleted)
    except Exception:
        return _UNVERIFIED


def _compare(text, scope_line, filename, expected, deleted):
    user = _parse_scope(scope_line)
    if type(filename) is not str or filename not in _FILENAMES:
        raise ValueError("filename")
    if type(deleted) is not frozenset or any(type(item) is not str for item in deleted):
        raise ValueError("deleted")
    if text is None and expected is None:
        return ("current", frozenset())
    parsed_text = None if text is None else _parse_document(text, scope_line, user, filename)
    parsed_expected = None if expected is None else _parse_document(expected, scope_line, user, filename)
    if parsed_text is None:
        return ("stale", frozenset())
    ids, normalized = parsed_text
    hits = frozenset(item for item in ids if item in deleted)
    if parsed_expected is None or ids != parsed_expected[0] or normalized != parsed_expected[1]:
        return ("stale", hits)
    return ("current", hits)


def _parse_scope(scope_line):
    prefix = "strata_scope: "
    if type(scope_line) is not str or not scope_line.startswith(prefix):
        raise ValueError("scope")
    payload = scope_line[len(prefix) :]
    parsed = json.loads(payload)
    if type(parsed) is not list or len(parsed) != 2:
        raise ValueError("scope")
    tenant, user = parsed
    if type(tenant) is not str or type(user) is not str or user == "":
        raise ValueError("scope")
    if not _is_single_line(tenant) or not _is_single_line(user):
        raise ValueError("scope")
    if json.dumps([tenant, user], ensure_ascii=True) != payload:
        raise ValueError("scope")
    return user


def _is_single_line(value):
    if value == "":
        return True
    parts = value.splitlines()
    return len(parts) == 1 and parts[0] == value


def _kind_line(filename):
    if filename == "L0_profile.md":
        return "layer: L0"
    return "memory_type: " + filename[:-3]


def _parse_document(text, scope_line, user, filename):
    if type(text) is not str or "\r" in text:
        raise ValueError("document")
    if len(text) > _MAX_BYTES or len(text.encode("utf-8")) > _MAX_BYTES:
        raise ValueError("size")
    newlines = _newline_positions(text)
    expected = (
        "---",
        "strata_projection: true",
        scope_line,
        _kind_line(filename),
        "user_id: " + user,
        None,
        "read_only: true",
        "---",
    )
    for index, want in enumerate(expected):
        content = _line_content(text, newlines, index)
        if index == 5:
            prefix = "generated: "
            if not content.startswith(prefix) or not _valid_date(content[len(prefix) :]):
                raise ValueError("date")
            if content != prefix + content[len(prefix) :]:
                raise ValueError("date")
        elif content != want:
            raise ValueError("front")
    if len(newlines) < _HEADER_LF_COUNT:
        raise ValueError("stamp")
    stamp = _line_content(text, newlines, 8)
    original = _remove_line(text, newlines, 8)
    original_utf8 = original.encode("utf-8")
    ids = _parse_stamp(stamp, original_utf8)
    normalized = _remove_line(original, _newline_positions(original), 5).encode("utf-8")
    return ids, normalized


def _newline_positions(text):
    positions = []
    start = 0
    while len(positions) < _HEADER_LF_COUNT:
        found = text.find("\n", start)
        if found < 0:
            break
        positions.append(found)
        start = found + 1
    return positions


def _line_bounds(text, newlines, index):
    if index == 0:
        start = 0
    else:
        if index - 1 >= len(newlines):
            raise ValueError("line")
        start = newlines[index - 1] + 1
    if index < len(newlines):
        return start, newlines[index]
    if start >= len(text):
        raise ValueError("line")
    return start, len(text)


def _line_content(text, newlines, index):
    start, end = _line_bounds(text, newlines, index)
    return text[start:end]


def _remove_line(text, newlines, index):
    start, end = _line_bounds(text, newlines, index)
    if index < len(newlines):
        end += 1
    return text[:start] + text[end:]


def _valid_date(value):
    if len(value) != 10 or value[4] != "-" or value[7] != "-":
        return False
    if not (value[:4].isdigit() and value[5:7].isdigit() and value[8:10].isdigit()):
        return False
    try:
        datetime.date(int(value[:4]), int(value[5:7]), int(value[8:10]))
    except ValueError:
        return False
    return True


def _parse_stamp(stamp, original_utf8):
    if not stamp.startswith(_STAMP_PREFIX) or not stamp.endswith(_STAMP_SUFFIX):
        raise ValueError("stamp")
    rest = stamp[len(_STAMP_PREFIX) : -len(_STAMP_SUFFIX)]
    if len(rest) < 65 or rest[64] != " ":
        raise ValueError("stamp")
    hexpart = rest[:64]
    compact = rest[65:]
    if len(hexpart) != 64 or any(char not in _HEX for char in hexpart):
        raise ValueError("stamp")
    compact_ids_ascii = compact.encode("ascii")
    digest = hashlib.sha256(compact_ids_ascii + b"\x00" + original_utf8).hexdigest()
    if digest != hexpart:
        raise ValueError("digest")
    parsed = json.loads(compact)
    if type(parsed) is not list or not 1 <= len(parsed) <= 50000:
        raise ValueError("ids")
    seen = set()
    for item in parsed:
        if type(item) is not str or item == "" or len(item) > 256 or not item.isprintable():
            raise ValueError("id")
        if item in seen:
            raise ValueError("dup")
        seen.add(item)
    if json.dumps(parsed, ensure_ascii=True, separators=(",", ":")) != compact:
        raise ValueError("canon")
    return parsed
