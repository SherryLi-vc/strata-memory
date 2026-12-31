"""Personal operator preview only. A match never authorizes a merge."""

import hashlib
import json
import math
import re
import sqlite3
import unicodedata
from contextlib import closing
from itertools import combinations
from pathlib import Path

from ..config import truth_db_path
from ..storage.episode_dependencies import filter_rows


def _require(ok):
    if not ok:
        raise ValueError("REVIEW_UNAVAILABLE")


_NEGATIVE = re.compile(
    r"\b(?:never|no|not|without|cannot|disabled|forbidden)\b|n['’]t\b|[不未无没勿]|禁止", re.I | re.ASCII
)
_UNITS = {
    unit: names.split()[0]
    for names in (
        "ms millisecond milliseconds 毫秒",
        "s sec second seconds 秒",
        "min minute minutes 分钟",
        "h hour hours 小时",
        "b byte bytes 字节",
        "kb",
        "mb",
        "gb",
        "kib",
        "mib",
        "gib",
    )
    for unit in names.split()
}


def _flags(a, b):
    # Advisory only. Absence of a flag does not establish equivalent meaning.
    def units(text):
        return [
            _UNITS[u.lower()]
            for u in re.findall(r"(?<=\d)\s*([a-zA-Z]+|毫秒|秒|分钟|小时|字节)", text)
            if u.lower() in _UNITS
        ]

    changes = {
        "numerical_change": lambda t: re.findall(r"[+-]?\d+(?:\.\d+)?", t),
        "unit_change": units,
        "negation_change": lambda t: bool(_NEGATIVE.search(t)),
    }
    result = [name for name, fn in changes.items() if fn(a) != fn(b)]
    if a != b and a.lower() == b.lower():
        result.append("case_change")
    return result


def _bucket(value):
    return hashlib.sha256(value.encode()).digest()


def _snapshot(path, scope):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        return _eligible(db, scope)


def _eligible(db, scope):
    _require(not db.execute("SELECT 1 FROM project_identity LIMIT 1").fetchone())
    rows = db.execute(
        """SELECT * FROM memories WHERE tenant_id=? AND user_id=? AND session_id=?
    AND status='active' AND is_scratch=0 AND valid_to IS NULL AND superseded_by IS NULL
    AND (valid_from IS NULL OR julianday(valid_from)<=julianday('now'))
    AND (expires_at IS NULL OR julianday(expires_at)>julianday('now'))
    AND NOT EXISTS(SELECT 1 FROM memory_tombstones WHERE memory_id=memories.id)
    ORDER BY id LIMIT 257""",
        scope,
    ).fetchall()
    _require(len(rows) <= 256)
    return filter_rows(db, rows)


def _scores(directory, texts):
    from ..embedding.e5 import SYMMETRIC, LocalProjectEncoder

    if not texts:
        return SYMMETRIC, None

    vectors = LocalProjectEncoder(directory, model=SYMMETRIC).vectors(texts, query=False)
    _require(len(vectors) == len(texts) and all(len(v) == 384 and all(type(x) is float for x in v) for v in vectors))
    lengths = [math.hypot(*v) for v in vectors]
    _require(all(math.isfinite(n) and n > 0 for n in lengths))
    unit = [[x / n for x in v] for v, n in zip(vectors, lengths, strict=True)]

    def cosine(i, j):
        value = math.fsum(x * y for x, y in zip(unit[i], unit[j], strict=True))
        return max(-1.0, min(1.0, value))

    return SYMMETRIC, cosine


def review(config, *, user_id, session_id, model_dir=None, minimum=None, limit=20):
    scope = (config.tenant_id, user_id, session_id)
    _require(config.mode == "personal" and all(type(x) is str for x in scope) and user_id.strip())
    _require(type(limit) is int and 1 <= limit <= 100)
    _require(
        (model_dir is None and minimum is None)
        or (model_dir is not None and type(minimum) in (float, int) and 0 <= minimum <= 1)
    )
    path = truth_db_path(Path(config.palace_path)).absolute()
    rows = _snapshot(path, scope)
    normalized = []
    refs = []
    for row in rows:
        claim = row["fact_claim"]
        _require(type(claim) is str and 0 < len(claim) <= 4000)
        nfc = unicodedata.normalize("NFC", claim)
        normalized.append((_bucket(nfc), nfc))
        refs.append(
            dict(
                id=row["id"],
                revision=hashlib.sha256(json.dumps(row, sort_keys=True, allow_nan=False).encode()).hexdigest(),
            )
        )
    model, scores = (None, None) if model_dir is None else _scores(model_dir, [r["fact_claim"] for r in rows])
    candidates = []
    for i, j in combinations(range(len(rows)), 2):
        a, b = rows[i], rows[j]
        if a["room"] != b["room"] or a["memory_type"] != b["memory_type"]:
            continue
        # Recompare the actual text even within a matching hash bucket.
        if normalized[i] == normalized[j]:
            priority = 0 if a["fact_claim"] == b["fact_claim"] else 1
            candidates.append((priority, 0, i, j))
        elif scores is not None and (score := scores(i, j)) >= minimum:
            candidates.append((2, -score, i, j))
    pairs = []
    for rank, negative, i, j in sorted(candidates)[:limit]:
        pairs.append(
            dict(
                left=refs[i],
                right=refs[j],
                relation="unknown",
                review_flags=_flags(normalized[i][1], normalized[j][1]),
                match=("raw_equal", "nfc_equal", "semantic_candidate")[rank],
                cosine=-negative if rank == 2 else None,
            )
        )
    # Inference runs outside SQLite. Never return an old proposal after visible drift.
    _require(rows == _snapshot(path, scope))
    return dict(
        version="duplicates/1",
        dry_run=True,
        model=model,
        minimum=minimum,
        scanned=len(rows),
        total=len(candidates),
        truncated=len(candidates) > limit,
        pairs=pairs,
    )
