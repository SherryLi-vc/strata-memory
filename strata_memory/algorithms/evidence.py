"""Private synthetic checks under coordination.e08.private-channels/1.

These values carry NO authority. They cannot attest access, coverage, approval,
wall-clock validity or delivery. No public DTO, I/O or production adapter exists.
"""
from dataclasses import dataclass as _dataclass, fields as _fields
from enum import Enum as _Enum

__all__ = ()


class _Verification(_Enum):
    VERIFIED = 'verified'
    STALE = 'stale'
    UNAVAILABLE = 'unavailable'
    DENIED = 'denied'
    DISPUTED = 'disputed'


class _Eligibility(_Enum):
    ELIGIBLE = 'eligible'
    BACKGROUND_ONLY = 'background_only'
    HISTORY_ONLY = 'history_only'
    EXCLUDED = 'excluded'
    NEEDS_VERIFICATION = 'needs_verification'
    DENIED = 'denied'


class _Coverage(_Enum):
    COMPLETE_CLEAR = 'complete_clear'
    VISIBLE_CONFLICT = 'visible_conflict'
    OPAQUE_FAILURE = 'opaque_failure'
    INCOMPLETE = 'incomplete'


class _Unused(_Enum):
    KNOWN_AT = 'known_at_unused'


class _Gate(_Enum):
    ALLOW = 'synthetic_formal_gate_passed'
    UNAVAILABLE = 'resource_unavailable'


@_dataclass(frozen=True, slots=True, repr=False)
class _Binding:
    # Opaque synthetic tokens, not parsed timestamps, wire hashes or real IDs.
    record_id: str
    record_revision: str
    content_digest: str
    evidence_digest: str
    evidence_revision: str
    tenant: str
    user: str
    binding: str
    project: str
    memory_space: str
    module: str
    principal_id: str
    question_claim: str
    use_mode: str
    purpose: str
    as_of: str
    known_at: str | _Unused
    activation_id: str
    canonical_instance_id: str
    principal_version: int
    policy_version: int
    canonical_version: int
    deletion_version: int
    registration_version: int
    approval_version: int
    conflict_version: int
    verifier_version: int
    use_rule_version: int


@_dataclass(frozen=True, slots=True, repr=False)
class _Channel:
    state: _Verification | _Eligibility
    binding: _Binding


@_dataclass(frozen=True, slots=True, repr=False)
class _Conditions:
    authorized: bool
    not_deleted: bool
    valid: bool
    coverage: _Coverage


def _complete(binding: _Binding) -> bool:
    if type(binding) is not _Binding:
        return False
    for field in _fields(_Binding):
        value = getattr(binding, field.name)
        if field.name == 'known_at' and value is _Unused.KNOWN_AT:
            continue
        if field.type is int:
            # bool is an int subclass; implicit epoch 0/True is never valid.
            if type(value) is not int or value <= 0:
                return False
        elif type(value) is not str or not value.strip():
            return False
    return True


def _policy(current: _Conditions) -> tuple[_Verification, _Eligibility]:
    """Internal table only. Never publish this pair as a diagnostic response."""
    unavailable = (_Verification.UNAVAILABLE, _Eligibility.NEEDS_VERIFICATION)
    if type(current) is not _Conditions:
        return unavailable
    # Authorization/deletion take precedence even for historical selections.
    if current.authorized is not True or current.not_deleted is not True:
        return (_Verification.DENIED, _Eligibility.DENIED)
    if current.valid is not True:
        return unavailable
    if current.coverage is _Coverage.COMPLETE_CLEAR:
        return (_Verification.VERIFIED, _Eligibility.ELIGIBLE)
    if current.coverage is _Coverage.VISIBLE_CONFLICT:
        return (_Verification.DISPUTED, _Eligibility.NEEDS_VERIFICATION)
    return unavailable


def _formal_gate(
    verification: _Channel,
    eligibility: _Channel,
    expected: _Binding,
    current: _Conditions,
) -> _Gate:
    """Compare both synthetic results with the *current expected* full binding.

    Equality alone is insufficient: three equally incomplete bindings must fail.
    Current conditions are explicit fixture inputs, not fresh authorization.
    Formal rejection never produces background content or an internal reason.
    """
    if type(verification) is not _Channel or type(eligibility) is not _Channel:
        return _Gate.UNAVAILABLE
    if not all(_complete(b) for b in (expected, verification.binding, eligibility.binding)):
        return _Gate.UNAVAILABLE
    if verification.binding != expected or eligibility.binding != expected:
        return _Gate.UNAVAILABLE
    if verification.state is not _Verification.VERIFIED or eligibility.state is not _Eligibility.ELIGIBLE:
        return _Gate.UNAVAILABLE
    if _policy(current) != (_Verification.VERIFIED, _Eligibility.ELIGIBLE):
        return _Gate.UNAVAILABLE
    return _Gate.ALLOW
