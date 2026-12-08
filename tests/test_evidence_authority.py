"""Synthetic scope only; no production authority or resolver is exercised."""
import contextlib
import dataclasses
import importlib
import itertools
import unittest
from unittest.mock import patch

try:
    e = importlib.import_module('strata_memory.algorithms.evidence')
except ModuleNotFoundError:
    e = None

# Independent fixture names include every binding component required by E11.
TOKENS = dict(
    record_id='record', record_revision='r1', content_digest='content',
    evidence_digest='evidence', evidence_revision='e1', tenant='tenant',
    user='user', binding='binding', project='project', memory_space='space',
    module='module', principal_id='principal', question_claim='question',
    use_mode='formal', purpose='decision', as_of='2026-12-08T00:00:00Z',
    known_at='2026-12-07T00:00:00Z', activation_id='activation',
    canonical_instance_id='instance',
)
VERSIONS = dict.fromkeys((
    'principal_version', 'policy_version', 'canonical_version', 'deletion_version',
    'registration_version', 'approval_version', 'conflict_version',
    'verifier_version', 'use_rule_version',
), 1)


class EvidenceAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(e, 'approved private evidence slice is not implemented')
        self.binding = e._Binding(**TOKENS, **VERSIONS)
        self.current = e._Conditions(True, True, True, e._Coverage.COMPLETE_CLEAR)

    def gate(self, verification=None, eligibility=None, expected=None, current=None):
        return e._formal_gate(
            verification or e._Channel(e._Verification.VERIFIED, self.binding),
            eligibility or e._Channel(e._Eligibility.ELIGIBLE, self.binding),
            self.binding if expected is None else expected,
            self.current if current is None else current,
        )

    def test_only_verified_and_eligible_pass_all_thirty_pairs(self):
        for v, u in itertools.product(e._Verification, e._Eligibility):
            with self.subTest(verification=v, eligibility=u):
                want = e._Gate.ALLOW if (v.value, u.value) == ('verified', 'eligible') else e._Gate.UNAVAILABLE
                self.assertIs(self.gate(e._Channel(v, self.binding), e._Channel(u, self.binding)), want)

    def test_every_binding_component_missing_or_changed_is_rejected(self):
        for name, original in {**TOKENS, **VERSIONS}.items():
            for changed in (None, '', 2 if type(original) is int else original + '-changed'):
                altered = dataclasses.replace(self.binding, **{name: changed})
                for side in ('verification', 'eligibility', 'expected'):
                    with self.subTest(field=name, change=changed, side=side):
                        args = {side: altered if side == 'expected' else e._Channel(
                            e._Verification.VERIFIED if side == 'verification' else e._Eligibility.ELIGIBLE, altered)}
                        self.assertIs(self.gate(**args), e._Gate.UNAVAILABLE)
                # Identically malformed bindings must not pass merely by equality.
                if changed in (None, ''):
                    self.assertIs(e._formal_gate(e._Channel(e._Verification.VERIFIED, altered),
                        e._Channel(e._Eligibility.ELIGIBLE, altered), altered, self.current), e._Gate.UNAVAILABLE)

    def test_versions_reject_bool_zero_negative_and_unknown_even_when_equal(self):
        for name in VERSIONS:
            for value in (True, False, 0, -1, '1', (), float('nan')):
                binding = dataclasses.replace(self.binding, **{name: value})
                self.assertIs(e._formal_gate(e._Channel(e._Verification.VERIFIED, binding),
                    e._Channel(e._Eligibility.ELIGIBLE, binding), binding, self.current), e._Gate.UNAVAILABLE)

    def test_tokens_reject_mutable_or_non_string_even_when_equal(self):
        for name in TOKENS:
            for value in ([], {}, 1, True, '   '):
                binding = dataclasses.replace(self.binding, **{name: value})
                self.assertIs(e._formal_gate(e._Channel(e._Verification.VERIFIED, binding),
                    e._Channel(e._Eligibility.ELIGIBLE, binding), binding, self.current), e._Gate.UNAVAILABLE)

    def test_known_at_unused_is_explicit_and_does_not_override_current_revocation(self):
        binding = dataclasses.replace(self.binding, known_at=e._Unused.KNOWN_AT)
        for allowed in (True, False):
            result = e._formal_gate(e._Channel(e._Verification.VERIFIED, binding),
                e._Channel(e._Eligibility.ELIGIBLE, binding), binding,
                dataclasses.replace(self.current, authorized=allowed))
            self.assertIs(result, e._Gate.ALLOW if allowed else e._Gate.UNAVAILABLE)

    def test_unknown_cross_channel_enums_and_truthy_strings_fail(self):
        for value in (None, '', 'verified', 'eligible', 'unknown', True, 1, [], {}):
            self.assertIs(self.gate(verification=e._Channel(value, self.binding)), e._Gate.UNAVAILABLE)
            self.assertIs(self.gate(eligibility=e._Channel(value, self.binding)), e._Gate.UNAVAILABLE)
        self.assertIs(self.gate(verification=e._Channel(e._Eligibility.ELIGIBLE, self.binding)), e._Gate.UNAVAILABLE)
        self.assertIs(self.gate(eligibility=e._Channel(e._Verification.VERIFIED, self.binding)), e._Gate.UNAVAILABLE)

    def test_current_authorization_delete_validity_require_exact_true(self):
        for field in ('authorized', 'not_deleted', 'valid'):
            for value in (False, None, 1, 'true', [], {}):
                self.assertIs(self.gate(current=dataclasses.replace(self.current, **{field: value})),
                              e._Gate.UNAVAILABLE)

    def test_conflict_policy_is_internal_and_all_failures_share_public_result(self):
        cases = (
            (e._Coverage.COMPLETE_CLEAR, 'verified', 'eligible', e._Gate.ALLOW),
            (e._Coverage.VISIBLE_CONFLICT, 'disputed', 'needs_verification', e._Gate.UNAVAILABLE),
            (e._Coverage.OPAQUE_FAILURE, 'unavailable', 'needs_verification', e._Gate.UNAVAILABLE),
            (e._Coverage.INCOMPLETE, 'unavailable', 'needs_verification', e._Gate.UNAVAILABLE),
        )
        for coverage, verification, eligibility, gate in cases:
            conditions = dataclasses.replace(self.current, coverage=coverage)
            internal = e._policy(conditions)
            self.assertEqual(tuple(v.value for v in internal), (verification, eligibility))
            self.assertIs(self.gate(current=conditions), gate)
        for coverage in (None, '', 'complete_clear', True, [], {}):
            self.assertIs(self.gate(current=dataclasses.replace(self.current, coverage=coverage)), e._Gate.UNAVAILABLE)
        for field in ('authorized', 'not_deleted'):
            self.assertEqual(tuple(v.value for v in e._policy(dataclasses.replace(self.current, **{field: False}))),
                             ('denied', 'denied'))
        self.assertEqual(tuple(v.value for v in e._policy(dataclasses.replace(self.current, valid=False))),
                         ('unavailable', 'needs_verification'))

    def test_hidden_metadata_never_enters_policy_or_public_result(self):
        # Hidden metadata is deliberately outside the approved function signature.
        outputs = []
        for hidden in ((), ('hidden-a',), ('hidden-b', 'hidden-c')):
            fixture = {'hidden': hidden, 'conditions': dataclasses.replace(
                self.current, coverage=e._Coverage.OPAQUE_FAILURE)}
            outputs.append(self.gate(current=fixture['conditions']))
        outputs.append(self.gate(current=dataclasses.replace(self.current, coverage=e._Coverage.INCOMPLETE)))
        self.assertEqual(outputs, [e._Gate.UNAVAILABLE] * 4)

    def test_invalid_containers_fail_closed(self):
        good_v = e._Channel(e._Verification.VERIFIED, self.binding)
        good_u = e._Channel(e._Eligibility.ELIGIBLE, self.binding)
        for invalid in (None, {}, (), True, 'verified'):
            for position in range(4):
                args = [good_v, good_u, self.binding, self.current]
                args[position] = invalid
                self.assertIs(e._formal_gate(*args), e._Gate.UNAVAILABLE)

    def test_gate_has_no_io_clock_or_log_side_effects(self):
        # Tripwires at external boundaries; real gate and policy run unchanged.
        targets = ('builtins.open', 'os.open', 'os.getenv', 'socket.socket', 'sqlite3.connect',
                   'subprocess.Popen', 'time.time', 'time.monotonic', 'logging.Logger._log')
        with contextlib.ExitStack() as stack:
            for target in targets:
                stack.enter_context(patch(target, side_effect=AssertionError('forbidden side effect')))
            self.assertIs(self.gate(), e._Gate.ALLOW)
            for coverage in e._Coverage:
                self.gate(current=dataclasses.replace(self.current, coverage=coverage))


if __name__ == '__main__':
    unittest.main()
