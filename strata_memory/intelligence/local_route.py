"""Offline-only Decision path for a trusted controller. No agent-configured providers.

LocalRouter supplies the pinned route, registry, ledger and deadline here; pinned
response identity is checked only after this state machine preserves accounting.
"""

import asyncio
import secrets
from dataclasses import asdict, replace
from time import monotonic as _clock

from ..algorithms import budget_contracts as b
from ..algorithms import decision_contracts as d
from .contracts import Capability, CapabilityConfig, CapabilityResult
from .decision_health import ProviderCall
from .local_budget import LocalBudget
from .registry import ProviderRegistry


def _deny(code):
    return CapabilityResult("unavailable", code)


def _ids(row):
    return row.reservation_id, row.ledger_instance_id, row.binding.request_id, row.ledger_revision


def _provider_health(bound, output):
    try:
        d.validate_decision_response(bound, output, profile="generic")
        if output._bound_request == bound:
            if output.status == "ok":
                return True
            if output.reason == "ANSWER_REFUSED":
                return None
    except Exception:
        pass
    return False


async def decide_local(
    request: d.DecisionRequest,
    budget: b.ReservationRequest,
    config: CapabilityConfig,
    *,
    registry: ProviderRegistry,
    ledger: LocalBudget,
    permit,
    accountant,
    observe,
    prove,
    timeout_ms: int,
):
    """Host supplies unique request IDs, upper bounds, live permission and separate accounting.

    observe(row, output) reads independent usage, even on provider failure.
    permit(binding, request) must authorize this exact content and version.
    accountant(binding) remains independent of revoked reader access.
    The decision deadline includes setup and settlement. Synchronous controller
    work may outlast it, but must never authorize a late send or answer.
    """
    started = _clock()
    try:
        if (
            type(request) is not d.DecisionRequest
            or type(budget) is not b.ReservationRequest
            or type(config) is not CapabilityConfig
            or type(timeout_ms) is not int
            or not 0 < timeout_ms <= 120000
        ):
            return _deny("INVALID_REQUEST")
        deadline = started + timeout_ms / 1000
        request = replace(request)
        budget = replace(budget)
        binding = budget.binding
        if (
            request.request_id != binding.request_id
            or request.reservation_id is not None
            or request.authz_snapshot_ref is None
            or asdict(request.scope) != asdict(binding.scope)
            or asdict(request.model) != asdict(binding.model)
            or request.model.gateway != config.provider
            or request.model.requested_model != config.model
            or config.endpoint
        ):
            return _deny("BINDING_MISMATCH")

        def allowed(current):
            return current == binding and permit(current, request) is True

        def timely(current):
            return _clock() < deadline and allowed(current) and _clock() < deadline

        if not allowed(binding) or accountant(binding) is not True:
            return _deny("ACCESS_DENIED")
        if _clock() >= deadline:
            return _deny("TIMEOUT")
        if not config.enabled:
            return CapabilityResult("disabled", "DISABLED")
        gate = registry._decision_health
        ticket, reason = gate.enter(config.provider, _clock())
        if reason:
            return _deny(reason)
    except Exception:
        return _deny("CONTROLLER_UNAVAILABLE")

    call = ProviderCall(gate, ticket)
    healthy = None
    try:
        try:
            resolution = registry.resolve(Capability.DECISION, config, allow_external=False)
            if resolution.status != "ready":
                if resolution.reason_code in ("INITIALIZATION_FAILED", "INVALID_PROVIDER"):
                    healthy = False
                return CapabilityResult(resolution.status, resolution.reason_code)
            if _clock() >= deadline:
                return _deny("TIMEOUT")
            from .providers.systemone import _Local, encode

            local = type(resolution.provider) is _Local
            if local:
                if not resolution.provider.allowed(request):
                    return _deny("ACCESS_DENIED")
                encode(request)
            held = ledger.apply(budget, authorize=timely)
            if held.status != "ok" or held.replay:
                return _deny("TIMEOUT" if _clock() >= deadline else "NO_NEW_RESERVATION")
            row = held.reservation
            bound = replace(request, reservation_id=row.reservation_id)
            dispatched = ledger.apply(b.DispatchCommand(*_ids(row), secrets.token_hex(16)), authorize=timely)
            if dispatched.status != "ok" or dispatched.replay:
                if not dispatched.replay and dispatched.reason in (
                    b.BudgetReason.BUDGET_DENIED,
                    b.BudgetReason.LEDGER_FROZEN,
                ):
                    # Only a definitive pre-send denial of OUR fresh hold qualifies.
                    # A competing dispatcher, missing proof or accounting denial
                    # must leave the original exposure intact.
                    cancel = b.CancelUnsentCommand(*_ids(row), secrets.token_hex(16))
                    released = ledger.apply(cancel, authorize=accountant, prove=prove)
                    if released.status != "ok" or released.replay:
                        return _deny("BILLING_UNAVAILABLE")
                return _deny("TIMEOUT" if _clock() >= deadline else "NO_NEW_DISPATCH")
        except Exception:
            return _deny("CONTROLLER_UNAVAILABLE")

        row = dispatched.reservation
        output = None
        reason = "transport_unknown"

        invoked = False

        async def invoke():
            nonlocal invoked
            payload = asdict(bound)
            if not timely(binding):
                return None
            invoked = True
            if local:
                return await resolution.provider._send(bound, lambda: timely(binding))
            return await resolution.provider.decide(payload)

        try:
            remaining = deadline - _clock()
            if remaining <= 0:
                raise TimeoutError
            output = await call.run(invoke, remaining)
            # A provider may suppress cancellation. Preserve charge evidence, never deliver a late answer.
            if _clock() >= deadline:
                raise TimeoutError
            reason = "usage_unverified"
        except asyncio.CancelledError:
            reason = "cancelled_after_dispatch"
            raise
        except TimeoutError:
            reason = "timeout"
        except Exception:
            pass
        finally:
            # Health is independent of billing. Cancellation and failures
            # before invocation never count against a provider.
            if invoked and reason != "cancelled_after_dispatch":
                healthy = reason == "usage_unverified" and _provider_health(bound, output)
            # A malformed answer can still have a verified cost. Never infer a zero charge.
            settled = None
            try:
                usage = observe(row, output)
                command = b.SettleCommand(*_ids(row), usage)
                settled = ledger.apply(command, authorize=accountant, prove=prove)
            except Exception:
                pass
            if settled is None or settled.status == "rejected":
                ledger.apply(b.MarkUncertainCommand(*_ids(row), reason), authorize=accountant)
        if settled is None or settled.status != "ok" or settled.replay:
            return _deny("BILLING_UNAVAILABLE")
        if reason == "timeout" or _clock() >= deadline:
            return _deny("TIMEOUT")
        try:
            d.validate_decision_response(bound, output, profile="generic")
            if output._bound_request != bound or output.status != "ok":
                return _deny("INVALID_RESPONSE")
            if (local and not resolution.provider.allowed(bound)) or not allowed(binding):
                return _deny("ACCESS_DENIED")
            return _deny("TIMEOUT") if _clock() >= deadline else output
        except Exception:
            return _deny("INVALID_RESPONSE")

    finally:
        call.release(healthy, _clock)
