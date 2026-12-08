"""strata.budget/1: immutable, untrusted structural values only.

No ledger, CAS, dispatch, proof verification, network, or implicit version source.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, fields
from enum import StrEnum
from typing import Literal

MAX_INPUT_BYTES = 1_048_576
_TYPES: set[type] = set()


class BudgetState(StrEnum):
    RESERVED = "reserved"
    DISPATCHED = "dispatched"
    SETTLED = "settled"
    CANCELLED = "cancelled"
    UNCERTAIN = "uncertain"


class BudgetReason(StrEnum):
    INVALID_SHAPE = "INVALID_SHAPE"
    INVALID_AMOUNT = "INVALID_AMOUNT"
    LIMIT_EXCEEDED = "LIMIT_EXCEEDED"
    VERSION_UNAVAILABLE = "VERSION_UNAVAILABLE"
    STALE_REVISION = "STALE_REVISION"
    INSTANCE_MISMATCH = "INSTANCE_MISMATCH"
    BINDING_MISMATCH = "BINDING_MISMATCH"
    NOT_FOUND = "NOT_FOUND"
    BUDGET_STATE_CONFLICT = "BUDGET_STATE_CONFLICT"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    BUDGET_DENIED = "BUDGET_DENIED"
    LEDGER_FROZEN = "LEDGER_FROZEN"
    LEDGER_UNAVAILABLE = "LEDGER_UNAVAILABLE"
    NUMERIC_CAPACITY_EXCEEDED = "NUMERIC_CAPACITY_EXCEEDED"
    UNSENT_UNPROVEN = "UNSENT_UNPROVEN"
    USAGE_UNVERIFIED = "USAGE_UNVERIFIED"
    BUDGET_OVERRUN = "BUDGET_OVERRUN"


class BudgetContractError(ValueError):
    """Fixed diagnostic code/path; never includes input values or custom keys."""

    def __init__(self, code=BudgetReason.INVALID_SHAPE, field="record"):
        self.code = str(code)
        self.field = field
        super().__init__(f"{self.code}:{field}")


def _fail(code=BudgetReason.INVALID_SHAPE):
    raise BudgetContractError(code) from None


def _id(value, *, empty=False):
    if type(value) is not str or not value and not empty or value != value.strip():
        _fail()
    if len(value) > 128:
        _fail(BudgetReason.LIMIT_EXCEEDED)
    if "\x00" in value:
        _fail()
    try:
        value.encode("utf-8")
    except UnicodeError:
        _fail()
    return value


def _optional_id(value):
    return None if value is None else _id(value)


def _revision(value):
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        _fail(BudgetReason.VERSION_UNAVAILABLE)


def _choice(value, allowed):
    if type(value) is not str or value not in allowed:
        _fail()


def _enum(cls, value):
    if type(value) not in (str, cls):
        _fail()
    try:
        return cls(value)
    except ValueError:
        _fail()


def _usd(value):
    if type(value) is not str or not 1 <= len(value) <= 128:
        _fail(BudgetReason.INVALID_AMOUNT)
    if re.fullmatch(r"(0|[1-9][0-9]*)(\.[0-9]+)?", value, flags=re.ASCII) is None:
        _fail(BudgetReason.INVALID_AMOUNT)
    return value


def compare_usd(left: str, right: str) -> Literal[-1, 0, 1]:
    """Exact comparison retaining caller lexemes; no Decimal context or float."""
    left, right = _usd(left), _usd(right)
    li, _, lf = left.partition(".")
    ri, _, rf = right.partition(".")
    if len(li) != len(ri):
        return 1 if len(li) > len(ri) else -1
    if li != ri:
        return 1 if li > ri else -1
    width = max(len(lf), len(rf))
    lf, rf = lf.ljust(width, "0"), rf.ljust(width, "0")
    return 0 if lf == rf else (1 if lf > rf else -1)


def _positive_amount(value):
    if compare_usd(value, "0") <= 0:
        _fail(BudgetReason.INVALID_AMOUNT)


def _bounded(value):
    """Measure compact UTF8 JSON and nesting before any recursive DTO copying."""
    budget = MAX_INPUT_BYTES
    active = set()

    def charge(size):
        nonlocal budget
        budget -= size
        if budget < 0:
            _fail(BudgetReason.LIMIT_EXCEEDED)

    def visit(item, depth):
        if depth > 16:
            _fail(BudgetReason.LIMIT_EXCEEDED)
        kind = type(item)
        if kind in (BudgetState, BudgetReason):
            visit(item.value, depth)
        elif kind is str:
            if len(item) > budget:
                _fail(BudgetReason.LIMIT_EXCEEDED)
            if "\x00" in item:
                _fail()
            try:
                charge(len(json.dumps(item, ensure_ascii=False).encode("utf-8")))
            except UnicodeError:
                _fail()
        elif item is None or kind is bool:
            charge(4 if item is None or item is True else 5)
        elif kind is int:
            if item.bit_length() > 64:
                _fail(BudgetReason.LIMIT_EXCEEDED)
            charge(len(str(item)))
        elif kind in (dict, list, tuple) or kind in _TYPES:
            if id(item) in active:
                _fail()
            active.add(id(item))
            try:
                if kind in _TYPES:
                    members = fields(item)
                    charge(2 + max(0, len(members) - 1) + len(members))
                    for f in members:
                        visit(f.name, depth + 1)
                        visit(getattr(item, f.name), depth + 1)
                else:
                    if len(item) > budget:
                        _fail(BudgetReason.LIMIT_EXCEEDED)
                    charge(2 + max(0, len(item) - 1))
                    if kind is dict:
                        charge(len(item))
                        for key, child in item.items():
                            if type(key) is not str:
                                _fail()
                            visit(key, depth + 1)
                            visit(child, depth + 1)
                    else:
                        for child in item:
                            visit(child, depth + 1)
            finally:
                active.remove(id(item))
        else:
            _fail()

    visit(value, 0)


def _decode(payload):
    if type(payload) not in (str, bytes):
        return payload
    if len(payload) > MAX_INPUT_BYTES:
        _fail(BudgetReason.LIMIT_EXCEEDED)
    try:
        if type(payload) is bytes:
            payload = payload.decode("utf-8")
        if len(payload.encode("utf-8")) > MAX_INPUT_BYTES:
            _fail(BudgetReason.LIMIT_EXCEEDED)
    except UnicodeError:
        _fail()
    if payload.startswith("\ufeff"):
        _fail()
    depth, quoted, escaped = 0, False, False
    for char in payload:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            if depth > 16:
                _fail(BudgetReason.LIMIT_EXCEEDED)
        elif char in "]}":
            depth -= 1

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                _fail()
            result[key] = value
        return result

    def integer(raw):
        if len(raw) > 20:
            _fail(BudgetReason.LIMIT_EXCEEDED)
        return int(raw)

    try:
        return json.loads(
            payload,
            object_pairs_hook=pairs,
            parse_int=integer,
            parse_float=lambda _: _fail(),
            parse_constant=lambda _: _fail(),
        )
    except BudgetContractError:
        raise
    except (ValueError, RecursionError):
        _fail()


def _typed(cls, value):
    if type(value) is cls:
        _bounded(value)
        return cls(**{f.name: getattr(value, f.name) for f in fields(value)})
    return cls.from_mapping(value)


class _DTO:
    def __init_subclass__(cls):
        _TYPES.add(cls)

    def __post_init__(self):
        _bounded(self)
        self._validate()

    def _put(self, name, value):
        object.__setattr__(self, name, value)

    @classmethod
    def from_mapping(cls, payload):
        payload = _decode(payload)
        if type(payload) is not dict:
            _fail()
        # Do not build/compare key sets until exact key types are established.
        if any(type(key) is not str for key in payload):
            _fail()
        names = {f.name for f in fields(cls)}
        if len(payload) != len(names) or set(payload) != names:
            _fail()
        _bounded(payload)
        return cls(**payload)


@dataclass(frozen=True)
class BudgetScope(_DTO):
    tenant_id: str
    user_id: str
    binding_id: str
    project_id: str
    memory_space_id: str
    module_id: str | None

    def _validate(self):
        _id(self.tenant_id, empty=True)
        for name in ("user_id", "binding_id", "project_id", "memory_space_id"):
            _id(getattr(self, name))
        _optional_id(self.module_id)


@dataclass(frozen=True)
class BudgetModel(_DTO):
    gateway: str
    requested_model: str

    def _validate(self):
        _id(self.gateway)
        _id(self.requested_model)


@dataclass(frozen=True)
class BudgetBinding(_DTO):
    request_id: str
    batch_id: str
    phase_id: str
    scope: BudgetScope
    principal_id: str
    principal_revision: int
    policy_revision: int
    model: BudgetModel

    def _validate(self):
        for name in ("request_id", "batch_id", "phase_id", "principal_id"):
            _id(getattr(self, name))
        _revision(self.principal_revision)
        _revision(self.policy_revision)
        self._put("scope", _typed(BudgetScope, self.scope))
        self._put("model", _typed(BudgetModel, self.model))


@dataclass(frozen=True)
class ReservationRequest(_DTO):
    contract_version: str
    binding: BudgetBinding
    amount_usd: str

    def _validate(self):
        _choice(self.contract_version, ("strata.budget/1",))
        _positive_amount(self.amount_usd)
        self._put("binding", _typed(BudgetBinding, self.binding))


@dataclass(frozen=True)
class UsageSource(_DTO):
    source_id: str
    source_kind: str
    actual_model: str | None
    provider: str | None
    model_revision: str | None

    def _validate(self):
        _id(self.source_id)
        _choice(self.source_kind, ("provider_usage", "reconciliation"))
        for name in ("actual_model", "provider", "model_revision"):
            _optional_id(getattr(self, name))


@dataclass(frozen=True)
class Settlement(_DTO):
    reservation_id: str
    request_id: str
    actual_cost_usd: str
    usage_source: UsageSource
    outcome: str

    def _validate(self):
        _id(self.reservation_id)
        _id(self.request_id)
        _usd(self.actual_cost_usd)
        _choice(self.outcome, ("cost_confirmed",))
        self._put("usage_source", _typed(UsageSource, self.usage_source))


def _settlement_binding(reservation_id, request_id, settlement):
    if settlement.reservation_id != reservation_id or settlement.request_id != request_id:
        _fail(BudgetReason.BINDING_MISMATCH)


@dataclass(frozen=True)
class Reservation(_DTO):
    contract_version: str
    reservation_id: str
    ledger_instance_id: str
    binding: BudgetBinding
    amount_usd: str
    state: BudgetState
    ledger_revision: int
    dispatch_ref: str | None
    cancellation_ref: str | None
    settlement: Settlement | None

    def _validate(self):
        _choice(self.contract_version, ("strata.budget/1",))
        _id(self.reservation_id)
        _id(self.ledger_instance_id)
        _positive_amount(self.amount_usd)
        _revision(self.ledger_revision)
        self._put("state", _enum(BudgetState, self.state))
        self._put("binding", _typed(BudgetBinding, self.binding))
        _optional_id(self.dispatch_ref)
        _optional_id(self.cancellation_ref)
        if self.settlement is not None:
            self._put("settlement", _typed(Settlement, self.settlement))
            _settlement_binding(self.reservation_id, self.binding.request_id, self.settlement)
        present = (self.dispatch_ref is not None, self.cancellation_ref is not None, self.settlement is not None)
        expected = {
            BudgetState.RESERVED: (False, False, False),
            BudgetState.DISPATCHED: (True, False, False),
            BudgetState.UNCERTAIN: (True, False, False),
            BudgetState.SETTLED: (True, False, True),
            BudgetState.CANCELLED: (False, True, False),
        }
        if present != expected[self.state]:
            _fail(BudgetReason.BUDGET_STATE_CONFLICT)


def _command_ids(command):
    for name in ("reservation_id", "ledger_instance_id", "request_id"):
        _id(getattr(command, name))
    _revision(command.expected_revision)


@dataclass(frozen=True)
class DispatchCommand(_DTO):
    reservation_id: str
    ledger_instance_id: str
    request_id: str
    expected_revision: int
    dispatch_ref: str

    def _validate(self):
        _command_ids(self)
        _id(self.dispatch_ref)


@dataclass(frozen=True)
class CancelUnsentCommand(_DTO):
    reservation_id: str
    ledger_instance_id: str
    request_id: str
    expected_revision: int
    cancellation_ref: str

    def _validate(self):
        _command_ids(self)
        _id(self.cancellation_ref)


@dataclass(frozen=True)
class MarkUncertainCommand(_DTO):
    reservation_id: str
    ledger_instance_id: str
    request_id: str
    expected_revision: int
    reason: str

    def _validate(self):
        _command_ids(self)
        _choice(
            self.reason,
            ("timeout", "cancelled_after_dispatch", "transport_unknown", "usage_unverified", "process_recovery"),
        )


@dataclass(frozen=True)
class SettleCommand(_DTO):
    reservation_id: str
    ledger_instance_id: str
    request_id: str
    expected_revision: int
    settlement: Settlement

    def _validate(self):
        _command_ids(self)
        self._put("settlement", _typed(Settlement, self.settlement))
        _settlement_binding(self.reservation_id, self.request_id, self.settlement)


@dataclass(frozen=True)
class BudgetResult(_DTO):
    status: str
    reason: BudgetReason | None
    reservation: Reservation | None
    replay: bool

    def _validate(self):
        _choice(self.status, ("ok", "rejected", "applied_with_alert"))
        if type(self.replay) is not bool:
            _fail()
        if self.reason is not None:
            self._put("reason", _enum(BudgetReason, self.reason))
        if self.reservation is not None:
            self._put("reservation", _typed(Reservation, self.reservation))
        if self.status == "ok":
            if self.reason is not None or self.reservation is None:
                _fail()
        elif self.status == "applied_with_alert":
            if (
                self.reason != BudgetReason.BUDGET_OVERRUN
                or self.reservation is None
                or self.reservation.state != BudgetState.SETTLED
            ):
                _fail()
            if compare_usd(self.reservation.settlement.actual_cost_usd, self.reservation.amount_usd) <= 0:
                _fail()
        elif self.reason is None or self.reason == BudgetReason.BUDGET_OVERRUN or self.replay:
            _fail()


def parse_reservation_request(payload) -> ReservationRequest:
    return ReservationRequest.from_mapping(payload)


def parse_reservation(payload) -> Reservation:
    return Reservation.from_mapping(payload)


def parse_settlement(payload) -> Settlement:
    return Settlement.from_mapping(payload)


def validate_budget_fields(dto) -> None:
    if type(dto) not in _TYPES:
        _fail()
    _typed(type(dto), dto)
