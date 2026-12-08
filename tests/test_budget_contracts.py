"""Frozen Budget structure only; no ledger, sending, proof, or CAS simulation."""

import importlib
import json
import unittest
from dataclasses import FrozenInstanceError
from decimal import localcontext
from types import MappingProxyType


def binding():
    return dict(
        request_id="request",
        batch_id="batch",
        phase_id="phase",
        scope=dict(
            tenant_id="",
            user_id="user",
            binding_id="binding",
            project_id="project",
            memory_space_id="space",
            module_id=None,
        ),
        principal_id="principal",
        principal_revision=1,
        policy_revision=1,
        model=dict(gateway="openrouter", requested_model="typesafe/jev-1.14"),
    )


def settlement():
    return dict(
        reservation_id="reservation",
        request_id="request",
        actual_cost_usd="0",
        usage_source=dict(
            source_id="source", source_kind="provider_usage", actual_model=None, provider=None, model_revision=None
        ),
        outcome="cost_confirmed",
    )


def reservation():
    return dict(
        contract_version="strata.budget/1",
        reservation_id="reservation",
        ledger_instance_id="instance",
        binding=binding(),
        amount_usd="0.10",
        state="reserved",
        ledger_revision=1,
        dispatch_ref=None,
        cancellation_ref=None,
        settlement=None,
    )


class BudgetTests(unittest.TestCase):
    def test_proxy_input_boundary(self):
        c = self.c
        calls = []

        class CallbackDict(dict):
            def trap(self, *args):
                calls.append("callback")
                raise RuntimeError("synthetic proxy callback must not run")

            items = keys = values = get = __iter__ = __len__ = __getitem__ = __contains__ = trap

        proxy = MappingProxyType(CallbackDict())

        def reject(operation):
            with self.assertRaises(c.BudgetContractError) as cm:
                operation()
            self.assertEqual((cm.exception.code, cm.exception.field), ("INVALID_SHAPE", "record"))

        for cls in c._TYPES:
            reject(lambda: cls.from_mapping(proxy))
        reject(
            lambda: c.BudgetModel.from_mapping(MappingProxyType({"gateway": "local", "requested_model": "synthetic"}))
        )
        for parse in (c.parse_reservation_request, c.parse_reservation, c.parse_settlement):
            reject(lambda: parse(proxy))
        reject(lambda: c.BudgetModel(proxy, "synthetic"))
        for field in ("model", "scope"):
            data = binding()
            data[field] = proxy
            reject(lambda: c.BudgetBinding.from_mapping(data))
        data = reservation()
        data["binding"] = proxy
        reject(lambda: c.parse_reservation(data))
        data = settlement()
        data["usage_source"] = proxy
        reject(lambda: c.parse_settlement(data))
        value = c.parse_reservation(reservation())
        object.__setattr__(value.binding, "model", proxy)
        reject(lambda: c.validate_budget_fields(value))
        self.assertEqual(calls, [])

    def setUp(self):
        try:
            self.c = importlib.import_module("strata_memory.algorithms.budget_contracts")
        except ModuleNotFoundError:
            self.fail("frozen Budget contract is not implemented yet")

    def test_exact_comparison_independent_of_decimal_context(self):
        with localcontext() as ctx:
            ctx.prec = 2
            self.assertEqual(self.c.compare_usd("0.10", "0.1"), 0)
            self.assertEqual(self.c.compare_usd("0.0000000001", "0.0000000002"), -1)
            self.assertEqual(self.c.compare_usd("9" * 128, "1" + "0" * 127), 1)
            self.assertEqual(self.c.compare_usd("1." + "0" * 125 + "1", "1." + "0" * 126), 1)
        for bad in (None, False, 0, 0.1, "-0", "+1", "1e-3", "NaN", "01", " 1", "١", "1\x00", "1" * 129):
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(self.c.BudgetContractError):
                    self.c.compare_usd(bad, "0")

    def test_request_required_null_and_immutability(self):
        data = dict(contract_version="strata.budget/1", binding=binding(), amount_usd="0.10")
        result = self.c.parse_reservation_request(json.dumps(data))
        self.assertEqual(result.amount_usd, "0.10")
        data["binding"]["scope"]["user_id"] = "changed"
        self.assertEqual(result.binding.scope.user_id, "user")
        with self.assertRaises(FrozenInstanceError):
            result.amount_usd = "1"
        for field in ("phase_id", "principal_revision"):
            invalid = binding()
            del invalid[field]
            with self.assertRaises(self.c.BudgetContractError):
                self.c.BudgetBinding.from_mapping(invalid)
        for amount in ("0", "0.00", None, False):
            with self.assertRaises(self.c.BudgetContractError):
                self.c.ReservationRequest("strata.budget/1", binding(), amount)

    def test_all_five_state_shapes(self):
        shapes = {
            "reserved": (None, None, None),
            "dispatched": ("dispatch", None, None),
            "uncertain": ("dispatch", None, None),
            "settled": ("dispatch", None, settlement()),
            "cancelled": (None, "cancel", None),
        }
        for state, (dispatch, cancel, settle) in shapes.items():
            data = dict(reservation(), state=state, dispatch_ref=dispatch, cancellation_ref=cancel, settlement=settle)
            record = self.c.parse_reservation(data)
            self.assertEqual(record.state, state)
            self.c.validate_budget_fields(record)
            for other in shapes:
                if other == state or {other, state} == {"uncertain", "dispatched"}:
                    continue
                with self.subTest(state=state, other=other):
                    with self.assertRaises(self.c.BudgetContractError):
                        self.c.parse_reservation(dict(data, state=other))
        for state in ("unknown", "released", "absent", "pending_capacity_review"):
            with self.assertRaises(self.c.BudgetContractError):
                self.c.parse_reservation(dict(reservation(), state=state))

    def test_settlement_and_command_binding(self):
        settle = self.c.parse_settlement(settlement())
        self.assertEqual(settle.actual_cost_usd, "0")
        for change in ({"actual_cost_usd": None}, {"outcome": "answer_ok"}):
            with self.assertRaises(self.c.BudgetContractError):
                self.c.parse_settlement(dict(settlement(), **change))
        data = dict(
            reservation(), state="settled", dispatch_ref="dispatch", settlement=dict(settlement(), request_id="other")
        )
        with self.assertRaises(self.c.BudgetContractError):
            self.c.parse_reservation(data)
        self.c.SettleCommand("reservation", "instance", "request", 1, settle)
        with self.assertRaises(self.c.BudgetContractError):
            self.c.SettleCommand("other", "instance", "request", 1, settle)

    def test_results_and_refs_are_not_proofs(self):
        reserved = self.c.parse_reservation(reservation())
        self.c.BudgetResult("ok", None, reserved, False)
        self.c.DispatchCommand("reservation", "instance", "request", 1, "untrusted-claim")
        self.c.CancelUnsentCommand("reservation", "instance", "request", 1, "untrusted-claim")
        self.c.MarkUncertainCommand("reservation", "instance", "request", 1, "timeout")
        for result in (
            ("ok", "BUDGET_DENIED", reserved, False),
            ("ok", None, None, False),
            ("applied_with_alert", "BUDGET_OVERRUN", reserved, False),
            ("rejected", "BUDGET_OVERRUN", None, False),
            ("rejected", "IDEMPOTENCY_CONFLICT", reserved, True),
        ):
            with self.assertRaises(self.c.BudgetContractError):
                self.c.BudgetResult(*result)
        settled = self.c.parse_reservation(
            dict(
                reservation(),
                state="settled",
                dispatch_ref="dispatch",
                settlement=dict(settlement(), actual_cost_usd="0.11"),
            )
        )
        self.c.BudgetResult("applied_with_alert", "BUDGET_OVERRUN", settled, True)
        # A reserve replay may return a now-settled row with original ok result.
        self.c.BudgetResult("ok", None, settled, True)
        self.assertFalse(hasattr(self.c, "dispatch"))
        self.assertFalse(hasattr(self.c, "verify_unsent"))

    def test_raw_shape_limits_and_versions(self):
        for raw in (b"\xff", b"\xef\xbb\xbf{}", '{"x":1,"x":2}', '{"x":NaN}', "[" * 17 + "0" + "]" * 17, "x" * 1048577):
            with self.assertRaises(self.c.BudgetContractError):
                self.c.parse_reservation(raw)
        for rev in (None, 0, True, 1.0, "1", 2**63):
            with self.assertRaises(self.c.BudgetContractError):
                self.c.parse_reservation(dict(reservation(), ledger_revision=rev))
        invalid = reservation()
        invalid["secret-input-field"] = "sensitive"
        with self.assertRaises(self.c.BudgetContractError) as caught:
            self.c.parse_reservation(invalid)
        self.assertNotIn("secret-input-field", str(caught.exception))
        self.assertNotIn("sensitive", str(caught.exception))


class BudgetBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.c = importlib.import_module("strata_memory.algorithms.budget_contracts")

    def test_money_128_boundary_and_arithmetic_oracle(self):
        import random
        from fractions import Fraction

        rng = random.Random(20261208)
        for _ in range(150):
            values = []
            for _ in range(2):
                integer = str(rng.randrange(10**45))
                fraction = "".join(str(rng.randrange(10)) for _ in range(rng.randrange(1, 70)))
                values.append(integer + "." + fraction)
            a, b = map(Fraction, values)
            self.assertEqual(self.c.compare_usd(*values), (a > b) - (a < b))
        self.assertEqual(self.c.compare_usd("0." + "0" * 125 + "1", "0"), 1)
        with self.assertRaises(self.c.BudgetContractError):
            self.c.compare_usd("0." + "0" * 126 + "1", "0")
        # Public amount is not silently narrowed to SQLite nano capacity.
        huge = self.c.parse_settlement(dict(settlement(), actual_cost_usd="9" * 128))
        self.assertEqual(huge.actual_cost_usd, "9" * 128)

    def test_all_nullable_keys_are_required(self):
        for key in ("dispatch_ref", "cancellation_ref", "settlement"):
            data = reservation()
            del data[key]
            with self.assertRaises(self.c.BudgetContractError):
                self.c.parse_reservation(data)
        for key in ("actual_model", "provider", "model_revision"):
            data = settlement()
            del data["usage_source"][key]
            with self.assertRaises(self.c.BudgetContractError):
                self.c.parse_settlement(data)
        data = binding()
        del data["scope"]["module_id"]
        with self.assertRaises(self.c.BudgetContractError):
            self.c.BudgetBinding.from_mapping(data)

    def test_dto_reconstruction_no_alias_or_stale_validation(self):
        original = self.c.BudgetBinding.from_mapping(binding())
        mutable_scope = binding()["scope"]
        object.__setattr__(original, "scope", mutable_scope)
        result = self.c.ReservationRequest("strata.budget/1", original, "1.00")
        mutable_scope["user_id"] = "changed"
        self.assertEqual(result.binding.scope.user_id, "user")
        object.__setattr__(result.binding, "principal_revision", 0)
        with self.assertRaises(self.c.BudgetContractError):
            self.c.validate_budget_fields(result)
        record = self.c.parse_reservation(reservation())
        object.__setattr__(record, "state", "settled")
        with self.assertRaises(self.c.BudgetContractError):
            self.c.validate_budget_fields(record)
        with self.assertRaises(self.c.BudgetContractError):
            self.c.validate_budget_fields(object())

    def test_explicit_instance_phase_principal_and_source_retained(self):
        data = binding()
        original = self.c.BudgetBinding.from_mapping(data)
        for field in ("phase_id", "principal_id", "principal_revision", "policy_revision"):
            changed = dict(data, **{field: 2 if field.endswith("revision") else "other"})
            self.assertNotEqual(original, self.c.BudgetBinding.from_mapping(changed))
        record = self.c.parse_reservation(dict(reservation(), ledger_instance_id="other"))
        self.assertEqual(record.ledger_instance_id, "other")
        source = settlement()["usage_source"]
        for field in ("source_id", "source_kind", "actual_model", "provider", "model_revision"):
            value = "reconciliation" if field == "source_kind" else "other"
            self.assertNotEqual(
                self.c.UsageSource.from_mapping(source), self.c.UsageSource.from_mapping(dict(source, **{field: value}))
            )

    def test_input_byte_boundary_cycles_and_custom_values(self):
        payload = json.dumps(reservation(), ensure_ascii=False, separators=(",", ":"))
        padded = payload + " " * (1048576 - len(payload.encode()))
        self.c.parse_reservation(padded.encode())
        with self.assertRaises(self.c.BudgetContractError):
            self.c.parse_reservation((padded + " ").encode())
        data = binding()
        data["scope"] = data
        with self.assertRaises(self.c.BudgetContractError):
            self.c.BudgetBinding.from_mapping(data)
        for bad in ("\ud800", "bad\x00id", " trim ", "x" * 129):
            with self.assertRaises(self.c.BudgetContractError):
                self.c.parse_reservation(dict(reservation(), reservation_id=bad))

        class CustomDict(dict):
            pass

        with self.assertRaises(self.c.BudgetContractError):
            self.c.parse_reservation(CustomDict(reservation()))

    def test_overflow_pending_is_uncertain_not_settlement(self):
        row = self.c.parse_reservation(dict(reservation(), state="uncertain", dispatch_ref="dispatch"))
        result = self.c.BudgetResult("rejected", "NUMERIC_CAPACITY_EXCEEDED", row, False)
        self.assertIsNone(result.reservation.settlement)
        with self.assertRaises(self.c.BudgetContractError):
            self.c.BudgetResult.from_mapping(
                dict(
                    status="rejected",
                    reason="NUMERIC_CAPACITY_EXCEEDED",
                    reservation=row,
                    replay=False,
                    claim_preserved=True,
                )
            )
        for reason in (
            "timeout",
            "cancelled_after_dispatch",
            "transport_unknown",
            "usage_unverified",
            "process_recovery",
        ):
            self.c.MarkUncertainCommand("reservation", "instance", "request", 2**63 - 1, reason)
        with self.assertRaises(self.c.BudgetContractError):
            self.c.MarkUncertainCommand("reservation", "instance", "request", 1, "free")
        self.assertEqual(set(self.c.BudgetState), {"reserved", "dispatched", "settled", "cancelled", "uncertain"})


class BudgetKeyBoundaryTests(unittest.TestCase):
    def test_custom_keys_before_field_set(self):
        from strata_memory.algorithms import budget_contracts as c

        calls = []

        class BadKey:
            def __hash__(self):
                calls.append("hash")
                return hash("gateway")

            def __eq__(self, other):
                calls.append("eq")
                raise RuntimeError("synthetic key callback")

        class BadString(str):
            def __hash__(self):
                calls.append("hash")
                return hash("gateway")

            def __eq__(self, other):
                calls.append("eq")
                raise RuntimeError("synthetic string callback")

        for key in (BadKey(), BadString("gateway")):
            bad = {key: "local", "requested_model": "synthetic"}
            calls.clear()
            with self.assertRaises(c.BudgetContractError) as cm:
                c.BudgetModel.from_mapping(bad)
            self.assertEqual((cm.exception.code, cm.exception.field), ("INVALID_SHAPE", "record"))
            data = binding()
            data["model"] = bad
            with self.assertRaises(c.BudgetContractError):
                c.BudgetBinding.from_mapping(data)
            value = c.BudgetBinding.from_mapping(binding())
            object.__setattr__(value, "model", bad)
            with self.assertRaises(c.BudgetContractError):
                c.validate_budget_fields(value)
            self.assertEqual(calls, [])
