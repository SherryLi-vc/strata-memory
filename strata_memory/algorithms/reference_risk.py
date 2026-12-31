"""Advisory comparison of local memory reference texts."""

from __future__ import annotations

import re
from decimal import Decimal

__all__ = ["compare_references"]

_NUMBER_RE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")
_UNIT_RE = re.compile(
    r"\s*(min|ms|mb|gb|kb|tb|h|s|毫秒|秒钟|分钟|小时|秒(?!钟)|%)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_EN_NEGATION_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:not|no|never|without|don['’]t|doesn['’]t|didn['’]t|"
    r"can['’]t|won['’]t|shouldn['’]t|mustn['’]t|isn['’]t|aren['’]t|wasn['’]t|"
    r"weren['’]t|wouldn['’]t|couldn['’]t|hasn['’]t|haven['’]t|hadn['’]t)"
    r"(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_ZH_NEGATIONS = ("禁止", "不能", "不要", "不允许", "不得", "请勿", "严禁", "无需")

_INVALID = "INVALID_REFERENCES"


def _validate_references(texts: object) -> tuple[str, ...]:
    if type(texts) is not tuple or len(texts) > 3:
        raise ValueError(_INVALID)
    for text in texts:
        if type(text) is not str:
            raise ValueError(_INVALID)
        if not (1 <= len(text) <= 4096):
            raise ValueError(_INVALID)
        if not text.strip() or not text.isprintable():
            raise ValueError(_INVALID)
    return texts


def _extract_features(text: str) -> tuple[list[Decimal], list[str | None], bool]:
    numbers: list[Decimal] = []
    units: list[str | None] = []
    for match in _NUMBER_RE.finditer(text):
        numbers.append(Decimal(match.group()))
        unit_match = _UNIT_RE.match(text, match.end())
        units.append(unit_match.group(1).lower() if unit_match is not None else None)
    negated = _EN_NEGATION_RE.search(text) is not None or any(token in text for token in _ZH_NEGATIONS)
    return numbers, units, negated


def compare_references(
    texts: tuple[str, ...],
) -> tuple[tuple[int, int, tuple[str, ...]], ...]:
    """Return ordered (i, j, flags) advisory differences for pairs in texts."""
    validated = _validate_references(texts)
    features = [_extract_features(text) for text in validated]

    results: list[tuple[int, int, tuple[str, ...]]] = []
    for i in range(len(features)):
        for j in range(i + 1, len(features)):
            nums_i, units_i, neg_i = features[i]
            nums_j, units_j, neg_j = features[j]
            flags: list[str] = []
            if nums_i != nums_j:
                flags.append("number")
            if len(nums_i) == len(nums_j):
                if units_i != units_j:
                    flags.append("unit")
            else:
                recognized_i = [unit for unit in units_i if unit is not None]
                recognized_j = [unit for unit in units_j if unit is not None]
                if recognized_i != recognized_j:
                    flags.append("unit")
            if neg_i != neg_j:
                flags.append("negation")
            if flags:
                results.append((i, j, tuple(flags)))
    return tuple(results)
