"""Two-stage synthetic retrieval replay. No training, real identifiers or host writes."""

import hashlib
import json
import math
from dataclasses import asdict, dataclass

from ..intelligence.prediction import Prediction, _ref
from .prediction_ports import PredictionPorts

_SPLITS = ("train", "calibration", "test")
_ARMS = ("baseline", "recent", "frequency", "prediction")


@dataclass(frozen=True, slots=True)
class Candidate:
    ref: str
    revision: str
    available: int
    tokens: int


@dataclass(frozen=True, slots=True)
class Feedback:
    scope: tuple[str, str]
    event: str
    ref: str
    revision: str
    occurred: int
    known: int
    used: bool


@dataclass(frozen=True, slots=True)
class Frame:
    scope: tuple[str, str]
    context: str
    family: str
    split: str
    known: int
    cut: int
    horizon: int
    candidates: tuple[Candidate, ...]
    history: tuple[Feedback, ...]


@dataclass(frozen=True, slots=True)
class Outcome:
    scope: tuple[str, str]
    context: str
    evidence: str
    end: int
    known: int
    relevant: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class Trace:
    frame: Frame
    status: str
    selections: tuple[tuple[int, ...], ...]


@dataclass(frozen=True, slots=True)
class Replay:
    version: str
    encoder: str
    meter: str
    budget: int
    limit: int
    provider: tuple
    traces: tuple[Trace, ...]

    @property
    def digest(self):
        return _hash(asdict(self))


def _hash(value):
    return hashlib.sha256(
        json.dumps(["synthetic-replay/1", value], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _check(ok):
    if not ok:
        raise ValueError("INVALID_REPLAY")


def _integer(n, upper=2**53 - 1):
    return type(n) is int and 1 <= n <= upper


def _pair(pair):
    return type(pair) is tuple and len(pair) == 2 and all(map(_ref, pair))


def _validate(frames):
    _check(type(frames) is tuple and 1 <= len(frames) <= 256)
    contexts = set()
    families = set()
    owners = {}
    events = {}
    for f in frames:
        _check(type(f) is Frame and type(f.split) is str and f.split in _SPLITS and _pair(f.scope))
        _check(_ref(f.context) and f.context not in contexts and _ref(f.family) and f.family not in families)
        contexts.add(f.context)
        families.add(f.family)
        for key in enumerate(f.scope):
            _check(owners.setdefault(key, f.split) == f.split)
        _check(_integer(f.known) and _integer(f.cut) and f.known < f.cut and _integer(f.horizon, 86400))
        _check(type(f.candidates) is tuple and 1 <= len(f.candidates) <= 64)
        source = {}
        for c in f.candidates:
            _check(type(c) is Candidate and _ref(c.ref) and _ref(c.revision) and c.ref not in source)
            _check(_integer(c.tokens, 1048576) and _integer(c.available) and c.available < f.cut)
            source[c.ref] = c
        _check(type(f.history) is tuple and len(f.history) <= 1024)
        seen = set()
        for e in f.history:
            _check(type(e) is Feedback and _pair(e.scope) and e.scope == f.scope and type(e.used) is bool)
            _check(_ref(e.event) and e.event not in seen and _ref(e.ref) and e.ref in source)
            seen.add(e.event)
            _check(_ref(e.revision) and e.revision == source[e.ref].revision)
            _check(
                _integer(e.occurred) and _integer(e.known) and source[e.ref].available <= e.occurred <= e.known < f.cut
            )
            _check(events.setdefault((f.scope, e.event), e) == e)
    boundary = 0
    starts = {}
    for part in _SPLITS:
        group = [f for f in frames if f.split == part]
        _check(group)
        starts[part] = min(f.cut for f in group)
        _check(boundary < starts[part])
        boundary = max(f.cut + f.horizon for f in group)
    return starts


def _frequency(frame):
    # Repeated reports in one UTC day count once. A negative vetoes the day.
    days = {}
    for e in frame.history:
        key = (e.ref, e.occurred // 86400)
        days[key] = days.get(key, True) and e.used
    counts = dict.fromkeys((c.ref for c in frame.candidates), 0)
    for (ref, _), used in days.items():
        counts[ref] += int(used)
    return tuple(counts.values())


def _fit(frame, scores, limit, budget):
    chosen = []
    for i in sorted(range(len(scores)), key=lambda j: -scores[j]):
        cost = frame.candidates[i].tokens
        if cost <= budget:
            chosen.append(i)
            budget -= cost
        if len(chosen) == limit:
            break
    return tuple(chosen)


async def replay_synthetic(ports, frames, *, source, version, encoder, meter, limit, budget, permit):
    """Freeze this digest before joining blinded outcomes. Inputs must be synthetic and pre-screened."""
    _check(type(ports) is PredictionPorts and type(source) is str and source == "synthetic-v1")
    _check(all(map(_ref, (version, encoder, meter))) and _integer(limit, 64) and _integer(budget, 1048576))
    _validate(frames)
    traces = []
    cfg = ports.settings.prediction.capability
    for f in sorted(frames, key=lambda row: (row.cut, row.context)):
        _check(permit(f) is True)
        # No labels, partition IDs, future events or raw identifiers in provider input.
        context = asdict(f)
        del context["split"], context["family"]
        request = dict(
            context_ref=_hash([version, context]),
            encoder_identity=encoder,
            horizon_seconds=f.horizon,
            candidate_refs=tuple(_hash([version, f.scope, c.ref, c.revision]) for c in f.candidates),
        )
        # A provider failure may fall back to baseline. An observed denial
        # invalidates the batch even if the next permission check succeeds.
        denied = False

        def authorize(*_, frame=f):
            nonlocal denied
            try:
                denied = denied or permit(frame) is not True
            except Exception:
                denied = True
            return not denied

        answer = await ports.predict("retrieval", request, permit=authorize)
        _check(authorize())
        base = (0,) * len(f.candidates)
        values = (
            base,
            tuple(c.available for c in f.candidates),
            _frequency(f),
            answer.scores if type(answer) is Prediction else base,
        )
        traces.append(Trace(f, answer.status, tuple(_fit(f, scores, limit, budget) for scores in values)))
    _check(all(permit(f) is True for f in frames))
    return Replay(version, encoder, meter, budget, limit, (cfg.provider, cfg.model, cfg.revision), tuple(traces))


def _metrics(trace, selected, gold, limit):
    rows = trace.frame.candidates
    hits = [(rows[i].ref, rows[i].revision) in gold for i in selected]
    ideal = sum(1 / math.log2(i + 2) for i in range(min(limit, len(gold))))
    return dict(
        recall=sum(hits) / len(gold),
        ndcg=sum(int(hit) / math.log2(i + 2) for i, hit in enumerate(hits)) / ideal,
        irrelevant=1 - sum(hits) / len(hits) if hits else 0,
        tokens=sum(rows[i].tokens for i in selected),
    )


def score_synthetic(run, expected, outcomes):
    """Trusted synthetic controller only. Never discard failed predictions from the denominator."""
    _check(type(run) is Replay and _ref(expected) and run.digest == expected)
    _check(type(outcomes) is tuple and len(outcomes) == len(run.traces))
    starts = _validate(tuple(t.frame for t in run.traces))
    deadlines = dict(train=starts["calibration"], calibration=starts["test"], test=2**53)
    by_context = {}
    evidence = set()
    for o in outcomes:
        _check(type(o) is Outcome and _ref(o.context) and o.context not in by_context)
        _check(_ref(o.evidence) and o.evidence not in evidence and _pair(o.scope))
        _check(_integer(o.end) and _integer(o.known) and o.end <= o.known)
        _check(type(o.relevant) is tuple and 1 <= len(o.relevant) <= 64 and all(map(_pair, o.relevant)))
        _check(len(set(o.relevant)) == len(o.relevant))
        by_context[o.context] = o
        evidence.add(o.evidence)
    result = {}
    for split in _SPLITS:
        group = [t for t in run.traces if t.frame.split == split]
        measured = sum(t.status == "prediction" for t in group)
        report = dict(measured=measured, missing=len(group) - measured)
        scores = {arm: [] for arm in _ARMS}
        for t in group:
            f = t.frame
            o = by_context.get(f.context)
            _check(o and o.scope == f.scope and o.end == f.cut + f.horizon and o.known < deadlines[split])
            gold = set(o.relevant)
            _check(gold <= {(c.ref, c.revision) for c in f.candidates})
            for arm, chosen in zip(_ARMS, t.selections, strict=True):
                scores[arm].append(_metrics(t, chosen, gold, run.limit))
        for arm, values in scores.items():
            report[arm] = {k: math.fsum(row[k] for row in values) / len(group) for k in values[0]}
        result[split] = report
    return result
