"""Private single-machine offline budget controller. Never accept agent-supplied callbacks."""

import json
import os
import secrets
import sqlite3
import stat
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from ..algorithms import budget_contracts as b

R = b.BudgetReason
S = b.BudgetState
_KINDS = {
    b.ReservationRequest: "reserve",
    b.DispatchCommand: "dispatch",
    b.CancelUnsentCommand: "cancel",
    b.MarkUncertainCommand: "unknown",
    b.SettleCommand: "settle",
}


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _nano(text, *, ceiling=False):
    b.compare_usd(text, "0")
    whole, _, digits = text.partition(".")
    return int(whole + digits[:9].ljust(9, "0")) + int(ceiling and bool(digits[9:].strip("0")))


def _limits(values):
    if type(values) is not dict or not values:
        raise ValueError
    for key, value in values.items():
        if type(key) is not str or not key or key.strip() != key or len(key) > 128:
            raise ValueError
        _nano(value)
    return values


def _check(path):
    parent = path.parent.stat()
    if not path.is_absolute() or path.resolve() != path or parent.st_uid != os.getuid() or parent.st_mode & 0o077:
        raise ValueError


def _deny(reason):
    return b.BudgetResult("rejected", reason, None, False)


def _accept(row, replay=False, alert=False):
    if alert:
        return b.BudgetResult("applied_with_alert", R.BUDGET_OVERRUN, row, replay)
    return b.BudgetResult("ok", None, row, replay)


def _require(ok):
    if not ok:
        raise ValueError("LEDGER_UNAVAILABLE")


def _semantic(command):
    payload = asdict(command)
    payload.pop("expected_revision", None)
    return _json(payload)


def _proved(prove, row, cmd):
    # A proof must describe the same inputs we commit, even across a callback.
    copy = b.Reservation.from_mapping(asdict(row))
    proposed = type(cmd).from_mapping(asdict(cmd))
    return prove(copy, proposed) is True and copy == row and proposed == cmd


def _history(row, ops, frozen):
    """Reconstruct the only legal event sequence, including a reconciled unknown."""
    key = row.binding.request_id
    ids = (row.reservation_id, row.ledger_instance_id, key)
    expected = {"reserve": b.ReservationRequest(row.contract_version, row.binding, row.amount_usd)}
    if row.dispatch_ref:
        expected["dispatch"] = b.DispatchCommand(*ids, 1, row.dispatch_ref)
    if row.cancellation_ref:
        expected["cancel"] = b.CancelUnsentCommand(*ids, 1, row.cancellation_ref)
    if row.state == S.UNCERTAIN or (row.state == S.SETTLED and "unknown" in ops):
        _require(frozen)
        reason = json.loads(ops["unknown"][0])["reason"]
        expected["unknown"] = b.MarkUncertainCommand(*ids, 2, reason)
    alert = False
    if row.settlement:
        if "unknown" in expected:
            _require(row.settlement.usage_source.source_kind == "reconciliation")
        expected["settle"] = b.SettleCommand(*ids, len(expected), row.settlement)
        alert = b.compare_usd(row.settlement.actual_cost_usd, row.amount_usd) > 0
        _require(not alert or frozen)
    _require(row.ledger_revision == len(expected) and ops.keys() == expected.keys())
    for kind, cmd in expected.items():
        _require(ops[kind] == (_semantic(cmd), int(kind == "settle" and alert)))


def _summary(db, instance, raw, frozen):
    limits = json.loads(raw)
    _require(_json(limits) == raw and limits.keys() == {"cap", "phases", "batches"} and frozen in (0, 1))

    def bucket(value):
        return dict(limit=_nano(value), held=0, settled=0)

    total = bucket(limits["cap"])
    phases = {k: bucket(v) for k, v in _limits(limits["phases"]).items()}
    batches = {k: bucket(v) for k, v in _limits(limits["batches"]).items()}
    counts = {state.value: 0 for state in S}
    pending = {}
    for key, kind, payload, alert in db.execute("SELECT request,kind,payload,alert FROM operations"):
        group = pending.setdefault(key, {})
        _require(kind not in group)
        group[kind] = (payload, alert)
    for key, rid, data in db.execute("SELECT request,id,data FROM reservations"):
        row = b.parse_reservation(data)
        _require((key, rid, instance) == (row.binding.request_id, row.reservation_id, row.ledger_instance_id))
        _history(row, pending.pop(key), frozen)
        counts[row.state.value] += 1
        group = (total, phases[row.binding.phase_id], batches[row.binding.batch_id])
        if row.state == S.CANCELLED:
            continue
        value = row.settlement.actual_cost_usd if row.settlement else row.amount_usd
        for part in group:
            part["settled" if row.settlement else "held"] += _nano(value, ceiling=True)
    # Missing reservations cannot be interpreted as released funds.
    _require(not pending)
    for part in (total, *phases.values(), *batches.values()):
        left = part["limit"] - part["settled"] - part["held"]
        _require(frozen or left >= 0)
        part["available"] = 0 if frozen else left
    return dict(unit="nano_usd", frozen=bool(frozen), states=counts, total=total, phases=phases, batches=batches)


def _fits(summary, request):
    binding = request.binding
    available = min(
        summary["total"]["available"],
        summary["phases"].get(binding.phase_id, {}).get("available", 0),
        summary["batches"].get(binding.batch_id, {}).get("available", 0),
    )
    return available >= _nano(request.amount_usd, ceiling=True)


@dataclass(frozen=True)
class LocalBudget:
    path: Path
    instance: str

    @classmethod
    def create(cls, path, cap, phases, batches):
        path = Path(path)
        _check(path)
        _nano(cap)
        limits = _json(dict(cap=cap, phases=_limits(phases), batches=_limits(batches)))
        instance = secrets.token_hex(16)
        os.close(os.open(path, os.O_EXCL | os.O_CREAT | os.O_WRONLY, 0o600))
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE meta(instance TEXT PRIMARY KEY, limits TEXT NOT NULL, frozen INTEGER NOT NULL);
                CREATE TABLE reservations(request TEXT PRIMARY KEY, id TEXT UNIQUE NOT NULL, data TEXT NOT NULL);
                CREATE TABLE operations(request TEXT, kind TEXT, payload TEXT NOT NULL, alert INTEGER NOT NULL,
                    PRIMARY KEY(request,kind));
            """)
            db.execute("INSERT INTO meta VALUES(?,?,0)", (instance, limits))
        return cls(path, instance)

    def _check_file(self):
        _check(self.path)
        info = self.path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError

    def exposure(self, *, authorize):
        """Private accounting snapshot. This neither checks a provider balance nor grants spending permission."""
        try:
            _require(authorize(self.instance) is True)
            self._check_file()
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN")
                ((instance, limits, frozen),) = db.execute("SELECT instance,limits,frozen FROM meta")
                _require(instance == self.instance)
                result = _summary(db, instance, limits, frozen)
                _require(authorize(instance) is True)
                return result
        except Exception:
            raise ValueError("LEDGER_UNAVAILABLE") from None

    def recover(self, request, *, authorize, stopped):
        """Accountant-only restart path. Never infer a stopped sender from elapsed time.

        A trusted controller confirms termination of this specific dispatch.
        Reserved funds are never released here. Terminal and already uncertain
        rows are read back as replays, never permissions to dispatch.
        """
        if type(request) is not b.ReservationRequest:
            return _deny(R.INVALID_SHAPE)
        try:
            b.validate_budget_fields(request)
            original = b.ReservationRequest.from_mapping(asdict(request))
        except Exception:
            return _deny(R.INVALID_SHAPE)
        try:
            if authorize(original.binding) is not True:
                return _deny(R.BUDGET_DENIED)
            self._check_file()
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=10)) as db, db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("BEGIN IMMEDIATE")
                ((instance, limits, frozen),) = db.execute("SELECT instance,limits,frozen FROM meta")
                _require(instance == self.instance)
                _summary(db, instance, limits, frozen)
                key = original.binding.request_id
                found = db.execute("SELECT data FROM reservations WHERE request=?", (key,)).fetchone()
                if not found or authorize(original.binding) is not True:
                    return _deny(R.BUDGET_DENIED)
                row = b.parse_reservation(found[0])
                # Use exact request semantics, including amount spelling.
                if b.ReservationRequest(row.contract_version, row.binding, row.amount_usd) != original:
                    return _deny(R.BUDGET_DENIED)
                if row.state != S.DISPATCHED:
                    alert = row.state == S.SETTLED and b.compare_usd(row.settlement.actual_cost_usd, row.amount_usd) > 0
                    return _accept(row, replay=True, alert=alert)
                candidate = b.parse_reservation(found[0])
                if stopped(candidate) is not True or candidate != row:
                    return _deny(R.BUDGET_DENIED)
                cmd = b.MarkUncertainCommand(row.reservation_id, instance, key, row.ledger_revision, "process_recovery")
                # Reuse the same CAS, final authorization and freeze transaction.
                return self._apply(db, cmd, "unknown", authorize, None)
        except Exception:
            return _deny(R.LEDGER_UNAVAILABLE)

    def apply(self, command, *, authorize, prove=None):
        """Only the trusted host supplies live access and independent evidence checks."""
        try:
            kind = _KINDS[type(command)]
            b.validate_budget_fields(command)
            command = type(command).from_mapping(asdict(command))
        except (ValueError, TypeError, KeyError, AttributeError):
            return _deny(R.INVALID_SHAPE)
        try:
            self._check_file()
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=10)) as db, db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("BEGIN IMMEDIATE")
                return self._apply(db, command, kind, authorize, prove)
        except Exception:
            # Never silently replace missing or corrupt accounting with a fresh balance.
            return _deny(R.LEDGER_UNAVAILABLE)

    def _apply(self, db, cmd, kind, authorize, prove):
        ((instance, limits, frozen),) = db.execute("SELECT instance,limits,frozen FROM meta")
        reserve = kind == "reserve"
        if self.instance != instance or (not reserve and cmd.ledger_instance_id != instance):
            return _deny(R.INSTANCE_MISMATCH)
        key = cmd.binding.request_id if reserve else cmd.request_id
        found = db.execute("SELECT data FROM reservations WHERE request=?", (key,)).fetchone()
        row = b.parse_reservation(found[0]) if found else None
        if row and (row.ledger_instance_id != instance or row.binding.request_id != key):
            return _deny(R.LEDGER_UNAVAILABLE)
        if reserve and authorize(cmd.binding) is not True:
            return _deny(R.BUDGET_DENIED)
        if row and authorize(row.binding) is not True:
            return _deny(R.BUDGET_DENIED)
        if not reserve:
            if not row:
                return _deny(R.NOT_FOUND)
            if row.reservation_id != cmd.reservation_id:
                return _deny(R.BINDING_MISMATCH)
        summary = _summary(db, instance, limits, frozen)
        # The audit can outlive a deadline or grant, including for replays.
        if reserve and authorize(cmd.binding) is not True:
            return _deny(R.BUDGET_DENIED)
        if row and authorize(row.binding) is not True:
            return _deny(R.BUDGET_DENIED)
        semantic = _semantic(cmd)
        prior = db.execute("SELECT payload,alert FROM operations WHERE request=? AND kind=?", (key, kind)).fetchone()
        if prior:
            if not row:
                return _deny(R.LEDGER_UNAVAILABLE)
            if prior[0] != semantic:
                if kind == "settle":
                    db.execute("UPDATE meta SET frozen=1")
                return _deny(R.IDEMPOTENCY_CONFLICT)
            return _accept(row, True, bool(prior[1]))
        if not reserve and cmd.expected_revision != row.ledger_revision:
            return _deny(R.STALE_REVISION)
        if frozen and kind in ("reserve", "dispatch"):
            return _deny(R.LEDGER_FROZEN)
        alert = False
        if reserve:
            if row:
                return _deny(R.LEDGER_UNAVAILABLE)
            if not _fits(summary, cmd):
                return _deny(R.BUDGET_DENIED)
            row = b.Reservation(
                cmd.contract_version,
                secrets.token_hex(16),
                instance,
                cmd.binding,
                cmd.amount_usd,
                S.RESERVED,
                1,
                None,
                None,
                None,
            )
            db.execute("INSERT INTO reservations VALUES(?,?,?)", (key, row.reservation_id, _json(asdict(row))))
        else:
            if kind == "dispatch" and row.state == S.RESERVED:
                updated = replace(row, state=S.DISPATCHED, dispatch_ref=cmd.dispatch_ref)
            elif kind == "cancel" and row.state == S.RESERVED:
                if not prove or not _proved(prove, row, cmd):
                    return _deny(R.UNSENT_UNPROVEN)
                if authorize(row.binding) is not True:
                    return _deny(R.BUDGET_DENIED)
                updated = replace(row, state=S.CANCELLED, cancellation_ref=cmd.cancellation_ref)
            elif kind == "unknown" and row.state == S.DISPATCHED:
                updated = replace(row, state=S.UNCERTAIN)
                db.execute("UPDATE meta SET frozen=1")
            elif kind == "settle" and row.state in (S.DISPATCHED, S.UNCERTAIN):
                if (
                    row.state == S.UNCERTAIN
                    and cmd.settlement.usage_source.source_kind != "reconciliation"
                    or not prove
                    or not _proved(prove, row, cmd)
                ):
                    return _deny(R.USAGE_UNVERIFIED)
                if authorize(row.binding) is not True:
                    return _deny(R.BUDGET_DENIED)
                updated = replace(row, state=S.SETTLED, settlement=cmd.settlement)
                alert = b.compare_usd(cmd.settlement.actual_cost_usd, row.amount_usd) > 0
                if alert:
                    db.execute("UPDATE meta SET frozen=1")
            else:
                return _deny(R.BUDGET_STATE_CONFLICT)
            row = replace(updated, ledger_revision=row.ledger_revision + 1)
            db.execute("UPDATE reservations SET data=? WHERE request=?", (_json(asdict(row)), key))
        db.execute("INSERT INTO operations VALUES(?,?,?,?)", (key, kind, semantic, int(alert)))
        return _accept(row, alert=alert)
