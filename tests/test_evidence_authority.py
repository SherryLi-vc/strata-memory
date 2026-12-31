"""Synthetic scope only; no production authority or resolver is exercised."""

import asyncio
import contextlib
import copy
import dataclasses
import hashlib
import importlib
import itertools
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

try:
    e = importlib.import_module("strata_memory.algorithms.evidence")
except ModuleNotFoundError:
    e = None

# Independent fixture names include every binding component required by E11.
TOKENS = dict(
    record_id="record",
    record_revision="r1",
    content_digest="content",
    evidence_digest="evidence",
    evidence_revision="e1",
    tenant="tenant",
    user="user",
    binding="binding",
    project="project",
    memory_space="space",
    module="module",
    principal_id="principal",
    question_claim="question",
    use_mode="formal",
    purpose="decision",
    as_of="2026-12-08T00:00:00Z",
    known_at="2026-12-07T00:00:00Z",
    activation_id="activation",
    canonical_instance_id="instance",
)
VERSIONS = dict.fromkeys(
    (
        "principal_version",
        "policy_version",
        "canonical_version",
        "deletion_version",
        "registration_version",
        "approval_version",
        "conflict_version",
        "verifier_version",
        "use_rule_version",
    ),
    1,
)


class EvidenceAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(e, "approved private evidence slice is not implemented")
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
                want = e._Gate.ALLOW if (v.value, u.value) == ("verified", "eligible") else e._Gate.UNAVAILABLE
                self.assertIs(self.gate(e._Channel(v, self.binding), e._Channel(u, self.binding)), want)

    def test_every_binding_component_missing_or_changed_is_rejected(self):
        for name, original in {**TOKENS, **VERSIONS}.items():
            for changed in (None, "", 2 if type(original) is int else original + "-changed"):
                altered = dataclasses.replace(self.binding, **{name: changed})
                for side in ("verification", "eligibility", "expected"):
                    with self.subTest(field=name, change=changed, side=side):
                        args = {
                            side: altered
                            if side == "expected"
                            else e._Channel(
                                e._Verification.VERIFIED if side == "verification" else e._Eligibility.ELIGIBLE, altered
                            )
                        }
                        self.assertIs(self.gate(**args), e._Gate.UNAVAILABLE)
                # Identically malformed bindings must not pass merely by equality.
                if changed in (None, ""):
                    self.assertIs(
                        e._formal_gate(
                            e._Channel(e._Verification.VERIFIED, altered),
                            e._Channel(e._Eligibility.ELIGIBLE, altered),
                            altered,
                            self.current,
                        ),
                        e._Gate.UNAVAILABLE,
                    )

    def test_versions_reject_bool_zero_negative_and_unknown_even_when_equal(self):
        for name in VERSIONS:
            for value in (True, False, 0, -1, "1", (), float("nan")):
                binding = dataclasses.replace(self.binding, **{name: value})
                self.assertIs(
                    e._formal_gate(
                        e._Channel(e._Verification.VERIFIED, binding),
                        e._Channel(e._Eligibility.ELIGIBLE, binding),
                        binding,
                        self.current,
                    ),
                    e._Gate.UNAVAILABLE,
                )

    def test_tokens_reject_mutable_or_non_string_even_when_equal(self):
        for name in TOKENS:
            for value in ([], {}, 1, True, "   "):
                binding = dataclasses.replace(self.binding, **{name: value})
                self.assertIs(
                    e._formal_gate(
                        e._Channel(e._Verification.VERIFIED, binding),
                        e._Channel(e._Eligibility.ELIGIBLE, binding),
                        binding,
                        self.current,
                    ),
                    e._Gate.UNAVAILABLE,
                )

    def test_known_at_unused_is_explicit_and_does_not_override_current_revocation(self):
        binding = dataclasses.replace(self.binding, known_at=e._Unused.KNOWN_AT)
        for allowed in (True, False):
            result = e._formal_gate(
                e._Channel(e._Verification.VERIFIED, binding),
                e._Channel(e._Eligibility.ELIGIBLE, binding),
                binding,
                dataclasses.replace(self.current, authorized=allowed),
            )
            self.assertIs(result, e._Gate.ALLOW if allowed else e._Gate.UNAVAILABLE)

    def test_unknown_cross_channel_enums_and_truthy_strings_fail(self):
        for value in (None, "", "verified", "eligible", "unknown", True, 1, [], {}):
            self.assertIs(self.gate(verification=e._Channel(value, self.binding)), e._Gate.UNAVAILABLE)
            self.assertIs(self.gate(eligibility=e._Channel(value, self.binding)), e._Gate.UNAVAILABLE)
        self.assertIs(self.gate(verification=e._Channel(e._Eligibility.ELIGIBLE, self.binding)), e._Gate.UNAVAILABLE)
        self.assertIs(self.gate(eligibility=e._Channel(e._Verification.VERIFIED, self.binding)), e._Gate.UNAVAILABLE)

    def test_current_authorization_delete_validity_require_exact_true(self):
        for field in ("authorized", "not_deleted", "valid"):
            for value in (False, None, 1, "true", [], {}):
                self.assertIs(
                    self.gate(current=dataclasses.replace(self.current, **{field: value})), e._Gate.UNAVAILABLE
                )

    def test_conflict_policy_is_internal_and_all_failures_share_public_result(self):
        cases = (
            (e._Coverage.COMPLETE_CLEAR, "verified", "eligible", e._Gate.ALLOW),
            (e._Coverage.VISIBLE_CONFLICT, "disputed", "needs_verification", e._Gate.UNAVAILABLE),
            (e._Coverage.OPAQUE_FAILURE, "unavailable", "needs_verification", e._Gate.UNAVAILABLE),
            (e._Coverage.INCOMPLETE, "unavailable", "needs_verification", e._Gate.UNAVAILABLE),
        )
        for coverage, verification, eligibility, gate in cases:
            conditions = dataclasses.replace(self.current, coverage=coverage)
            internal = e._policy(conditions)
            self.assertEqual(tuple(v.value for v in internal), (verification, eligibility))
            self.assertIs(self.gate(current=conditions), gate)
        for coverage in (None, "", "complete_clear", True, [], {}):
            self.assertIs(self.gate(current=dataclasses.replace(self.current, coverage=coverage)), e._Gate.UNAVAILABLE)
        for field in ("authorized", "not_deleted"):
            self.assertEqual(
                tuple(v.value for v in e._policy(dataclasses.replace(self.current, **{field: False}))),
                ("denied", "denied"),
            )
        self.assertEqual(
            tuple(v.value for v in e._policy(dataclasses.replace(self.current, valid=False))),
            ("unavailable", "needs_verification"),
        )

    def test_hidden_metadata_never_enters_policy_or_public_result(self):
        # Hidden metadata is deliberately outside the approved function signature.
        outputs = []
        for hidden in ((), ("hidden-a",), ("hidden-b", "hidden-c")):
            fixture = {
                "hidden": hidden,
                "conditions": dataclasses.replace(self.current, coverage=e._Coverage.OPAQUE_FAILURE),
            }
            outputs.append(self.gate(current=fixture["conditions"]))
        outputs.append(self.gate(current=dataclasses.replace(self.current, coverage=e._Coverage.INCOMPLETE)))
        self.assertEqual(outputs, [e._Gate.UNAVAILABLE] * 4)

    def test_invalid_containers_fail_closed(self):
        good_v = e._Channel(e._Verification.VERIFIED, self.binding)
        good_u = e._Channel(e._Eligibility.ELIGIBLE, self.binding)
        for invalid in (None, {}, (), True, "verified"):
            for position in range(4):
                args = [good_v, good_u, self.binding, self.current]
                args[position] = invalid
                self.assertIs(e._formal_gate(*args), e._Gate.UNAVAILABLE)

    def test_gate_has_no_io_clock_or_log_side_effects(self):
        # Tripwires at external boundaries; real gate and policy run unchanged.
        targets = (
            "builtins.open",
            "os.open",
            "os.getenv",
            "socket.socket",
            "sqlite3.connect",
            "subprocess.Popen",
            "time.time",
            "time.monotonic",
            "logging.Logger._log",
        )
        with contextlib.ExitStack() as stack:
            for target in targets:
                stack.enter_context(patch(target, side_effect=AssertionError("forbidden side effect")))
            self.assertIs(self.gate(), e._Gate.ALLOW)
            for coverage in e._Coverage:
                self.gate(current=dataclasses.replace(self.current, coverage=coverage))


# Fixture loader tests exercise actual /usr/bin/git except explicit pipe faults.


class FixtureGitTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(hasattr(e, "_load_fixture_git"), "approved fixture loader not implemented")
        self.tmp = tempfile.TemporaryDirectory(prefix="e08-fixture-")
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name).resolve() / "repo"
        self.root.mkdir()
        self.home = pathlib.Path(self.tmp.name).resolve() / "home"
        self.home.mkdir()
        self.env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(self.home),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_AUTHOR_NAME": "fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        }
        self.git("init", "-q")
        (self.root / ".git/config").write_text("[core]\nrepositoryformatversion = 0\nbare = false\n")
        self.cancel = threading.Event()
        self.data = "一行\r\nsecond\nlast".encode()
        self.req = self.request(self.data)

    def git(self, *args, data=None):
        return subprocess.check_output(
            ["/usr/bin/git", *args], cwd=self.root, env=self.env, input=data, stderr=subprocess.PIPE
        ).strip()

    def request(self, data, path="docs/evidence.md", mode="100644"):
        oid = self.git("hash-object", "-w", "--stdin", data=data).decode()
        self.git("update-index", "--add", "--cacheinfo", mode, oid, path)
        tree = self.git("write-tree").decode()
        commit = self.git("commit-tree", tree, data=b"fixture\n").decode()
        return e._FixtureRequest(str(self.root), commit, path, hashlib.sha256(data).hexdigest(), 1, 1)

    def load(self, req=None):
        return e._load_fixture_git(self.req if req is None else req, self.cancel)

    def reject(self, req=None):
        self.assertIs(self.load(req), e._LoadUnavailable.VALUE)

    def test_real_git_fixed_commit_crlf_and_no_worktree_fallback(self):
        (self.root / "docs").mkdir()
        (self.root / self.req.path).write_text("uncommitted forgery")
        result = self.load(dataclasses.replace(self.req, last_line=2))
        self.assertIsInstance(result, e._LoadedFixture)
        self.assertEqual(result.text, "一行\r\nsecond\n")
        self.assertEqual(result.blob_sha256, hashlib.sha256(self.data).hexdigest())
        self.assertEqual(result.commit, self.req.commit)
        self.assertEqual(self.load(dataclasses.replace(self.req, first_line=3, last_line=3)).text, "last")
        self.assertFalse(hasattr(result, "eligibility"))
        # Ambient transport/config/replace state must not influence this read.
        with patch.dict(
            os.environ,
            {
                "GIT_DIR": "/nonexistent",
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "include.path",
                "GIT_CONFIG_VALUE_0": "/bad",
            },
        ):
            self.assertIsInstance(self.load(), e._LoadedFixture)

    def test_invalid_references_are_rejected_before_git(self):
        values = {
            "commit": ("HEAD", "a" * 39, "-" + "a" * 39, "A" * 40),
            "path": ("/abs", "../x", "a//b", "a/./b", "a\\b", "a\x00b", "a\nb", "a\x85b", "界" * 1400, "x" * 4097),
            "first_line": (0, -1, True, "1"),
            "last_line": (0, True),
            "expected_blob_sha256": ("", "x" * 64),
        }
        for field, invalids in values.items():
            for value in invalids:
                with (
                    self.subTest(field=field, value=repr(value)),
                    patch.object(e._subprocess, "Popen", side_effect=AssertionError("invalid input reached Git")),
                ):
                    self.reject(dataclasses.replace(self.req, **{field: value}))
        self.reject(dataclasses.replace(self.req, first_line=2, last_line=1))
        self.reject(dataclasses.replace(self.req, last_line=4))
        self.reject(dataclasses.replace(self.req, expected_blob_sha256="0" * 64))
        self.reject(dataclasses.replace(self.req, commit="0" * 40))

    def test_blob_and_section_actual_byte_boundaries(self):
        small = self.request(b"a" * 65536)
        self.assertEqual(len(self.load(small).text), 65536)
        self.reject(self.request(b"a" * 65537))
        full = b"x\n" * (1048576 // 2)
        self.assertEqual(self.load(self.request(full)).text, "x\n")
        self.reject(self.request(full + b"x"))
        for data in (b"", b"bad\xff", b"null\x00\n"):
            self.reject(self.request(data))

    def test_literal_names_no_glob_or_percent_decode(self):
        for path in ("literal*.md", "%2e%2e.md", "nested/a b.md"):
            req = self.request(b"literal\n", path)
            self.assertEqual(self.load(req).text, "literal\n")
        self.reject(dataclasses.replace(self.req, path="docs/*.md"))

    def test_symlink_and_submodule_tree_modes_rejected(self):
        self.reject(self.request(b"/etc/passwd", "link.md", "120000"))
        self.git("update-index", "--add", "--cacheinfo", "160000", self.req.commit, "sub")
        tree = self.git("write-tree").decode()
        commit = self.git("commit-tree", tree, data=b"sub\n").decode()
        self.reject(dataclasses.replace(self.req, commit=commit, path="sub"))

    def test_unsafe_metadata_rejected_before_git(self):
        for path, data in (
            ("objects/info/alternates", b""),
            ("objects/info/http-alternates", b""),
            ("objects/pack/x.promisor", b""),
            ("shallow", b""),
            ("info/grafts", b""),
            ("commondir", b"../other"),
            ("refs/replace/test", b"bad"),
            ("packed-refs", b"a" * 40 + b" refs/replace/" + b"b" * 40 + b"\n"),
        ):
            p = self.root / ".git" / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
            try:
                with (
                    self.subTest(path=path),
                    patch.object(e._subprocess, "Popen", side_effect=AssertionError("unsafe metadata reached Git")),
                ):
                    self.reject()
            finally:
                p.unlink()
        config = self.root / ".git/config"
        original = config.read_bytes()
        for addition in (
            b"[include]\npath=/bad\n",
            b"[extensions]\npartialClone=x\n",
            b'[remote "origin"]\npromisor=true\n',
            b"[core]\nfsmonitor=x\n",
            b"[core]\nbare=false\n",
            b"x" * 16385,
        ):
            config.write_bytes(original + addition)
            with patch.object(e._subprocess, "Popen", side_effect=AssertionError("unsafe config reached Git")):
                self.reject()
        config.write_bytes(original)

    def test_symlink_gitdir_objects_config_and_root_rejected(self):
        for relative in (".git/objects", ".git/config", ".git/info", ".git/refs", ".git"):
            p = self.root / relative
            backup = p.with_name(p.name + "-saved")
            p.rename(backup)
            p.symlink_to(backup, target_is_directory=backup.is_dir())
            try:
                with patch.object(e._subprocess, "Popen", side_effect=AssertionError("symlink reached Git")):
                    self.reject()
            finally:
                p.unlink()
                backup.rename(p)
        alias = self.root.with_name("alias")
        alias.symlink_to(self.root, target_is_directory=True)
        self.reject(dataclasses.replace(self.req, fixture_root=str(alias)))
        gitdir = self.root / ".git"
        saved = self.root / "saved-git"
        gitdir.rename(saved)
        gitdir.write_text("gitdir: saved-git\n")
        self.reject()
        gitdir.unlink()
        saved.rename(gitdir)

    def test_missing_objects_and_config_changes_during_read_rejected(self):
        original = e._run_git

        def changed(*args, **kwargs):
            result = original(*args, **kwargs)
            (self.root / ".git/config").write_text("[core]\nrepositoryformatversion=0\nbare=false\nfilemode=true\n")
            return result

        with patch.object(e, "_run_git", side_effect=changed):
            self.reject()
        oid = self.git("rev-parse", self.req.commit + ":" + self.req.path).decode()
        (self.root / ".git/objects" / oid[:2] / oid[2:]).unlink()
        self.reject()

    def test_size_check_does_not_replace_actual_output_limit(self):
        original = e._run_git

        def false_size(context, args, cap, *, blob=False):
            if args[0] == "cat-file" and args[1] == "-s":
                return b"1\n"
            return original(context, args, cap, blob=blob)

        with patch.object(e, "_run_git", side_effect=false_size):
            self.reject()

    def test_pre_cancelled_request_never_starts_git(self):
        self.cancel.set()
        with patch.object(e._subprocess, "Popen", side_effect=AssertionError("cancelled request started Git")):
            self.reject()

    def fault(self, script, *, cap=64, timeout=0.5, cancel_after=None, control_bytes=0, stderr_bytes=0):
        # Replace only the launch boundary; the selector/budgets/cleanup are real.
        real_popen = subprocess.Popen
        launched = []

        def launch(argv, **kwargs):
            proc = real_popen([sys.executable, "-c", script], **kwargs)
            launched.append(proc)
            return proc

        context = e._GitContext(
            str(self.root),
            str(self.home),
            self.cancel,
            time.monotonic() + timeout,
            control_bytes=control_bytes,
            stderr_bytes=stderr_bytes,
        )
        timer = None
        if cancel_after is not None:
            timer = threading.Timer(cancel_after, self.cancel.set)
            timer.start()
        try:
            with patch.object(e._subprocess, "Popen", side_effect=launch):
                with self.assertRaises(e._ReadFailure):
                    e._run_git(context, ["fault"], cap, blob=(cap == 1048576))
        finally:
            if timer:
                timer.cancel()
                timer.join()
        self.assertEqual(len(launched), 1)
        proc = launched[0]
        self.assertIsNotNone(proc.returncode)
        self.assertTrue(proc.stdout.closed)
        self.assertTrue(proc.stderr.closed)
        with self.assertRaises(ProcessLookupError):
            os.killpg(proc.pid, 0)

    def test_stdout_stderr_limits_nonzero_and_actual_blob_overflow_cleanup(self):
        self.fault("import os;os.write(1,b'x'*65)")
        self.fault("import os;os.write(2,b'x'*8193)")
        self.fault("raise SystemExit(7)")
        self.fault("import os;os.write(1,b'x'*1048577)", cap=1048576)

    def test_timeout_and_reading_cancellation_reap_owned_group(self):
        self.fault("import time;time.sleep(5)", timeout=0.15)
        self.fault(
            "import os,time\nfor _ in range(100):\n os.write(1,b'x');time.sleep(.01)", timeout=2, cancel_after=0.05
        )

    def test_leader_exit_does_not_skip_descendant_cleanup(self):
        # Child retains the pipes after leader exit; ignores TERM to force KILL.
        self.fault(
            "import os,signal,time\npid=os.fork()\nif pid:\n os._exit(0)\n"
            "signal.signal(signal.SIGTERM,signal.SIG_IGN)\ntime.sleep(5)",
            timeout=0.2,
        )

    def test_tree_and_cumulative_output_budgets(self):
        self.fault("import os;os.write(1,b'x'*65537)", cap=65536)
        self.fault("import os;os.write(1,b'xx')", control_bytes=131071)
        self.fault("import os;os.write(2,b'xx')", stderr_bytes=8191)

    def test_metadata_depth_entries_and_symlink_files_are_bounded(self):
        deep = self.root / ".git/objects/a/b/c/d/e"
        deep.mkdir(parents=True)
        self.reject()
        deep.rmdir()
        # Remove the complete synthetic branch before the next independent case.
        for parent in (deep.parent, deep.parent.parent, deep.parent.parent.parent, deep.parent.parent.parent.parent):
            parent.rmdir()
        objects = self.root / ".git/objects"
        link = objects / "unsafe-link"
        link.symlink_to(self.root / ".git/config")
        self.reject()
        link.unlink()
        crowded = objects / "crowded"
        crowded.mkdir()
        for i in range(4097):
            (crowded / str(i)).touch()
        with patch.object(e._subprocess, "Popen", side_effect=AssertionError("oversized inventory reached Git")):
            self.reject()

    def test_root_identity_change_during_read_rejected(self):
        original = e._run_git
        saved = self.root.with_name("saved-root")
        changed = False

        def replace_root(*args, **kwargs):
            nonlocal changed
            result = original(*args, **kwargs)
            if not changed:
                self.root.rename(saved)
                self.root.mkdir()
                changed = True
            return result

        with patch.object(e, "_run_git", side_effect=replace_root):
            self.reject()

    def test_unconfirmed_group_release_is_not_safe_unavailability(self):
        real_popen = subprocess.Popen
        launched = []

        def launch(argv, **kwargs):
            proc = real_popen([sys.executable, "-c", "pass"], **kwargs)
            launched.append(proc)
            return proc

        context = e._GitContext(str(self.root), str(self.home), self.cancel, time.monotonic() + 2)
        with (
            patch.object(e._subprocess, "Popen", side_effect=launch),
            patch.object(e, "_group_alive", return_value=True),
        ):
            with self.assertRaises(e._CleanupFailure):
                e._run_git(context, ["fault"], 64)
        self.assertIsNotNone(launched[0].returncode)
        self.assertTrue(launched[0].stdout.closed)
        self.assertTrue(launched[0].stderr.closed)
        with self.assertRaises(ProcessLookupError):
            os.killpg(launched[0].pid, 0)


class DeclarationMatchTests(unittest.TestCase):
    """Run only against fixed real E05 implementations; never substitute DTOs."""

    @classmethod
    def setUpClass(cls):
        cls.b = importlib.import_module("strata_memory.algorithms.evidence_binding")
        cls.a = importlib.import_module("strata_memory.algorithms.evidence_assessment")
        cls.r = importlib.import_module("strata_memory.algorithms.evidence_reference")

    def setUp(self):
        self.assertTrue(hasattr(e, "_match_declared_formal_use"), "declaration consumer not implemented")
        instant = {"kind": "instant", "value": "2026-12-08T00:00:00.000000Z"}
        self.context = {
            "schema_version": 2,
            "context_id": "66666666-6666-4666-8666-666666666666",
            "request_id": "77777777-7777-4777-8777-777777777777",
            "question_sha256": "a" * 64,
            "evidence_rules": {
                "reference_encoding": "evidence-reference-json/1",
                "binding_encoding": "evidence-binding-json/2",
                "trust_rule": "synthetic.trust/1",
                "coverage_rule": "synthetic.coverage/1",
            },
            "control_snapshot": {
                "schema_version": 1,
                "scope": {
                    "tenant_id": "",
                    "user_id": "u",
                    "binding_id": "b",
                    "project_id": "p",
                    "memory_space_id": "m",
                    "module_id": None,
                },
                "use": {
                    "use_mode": "formal",
                    "purpose_id": "synthetic.purpose/1",
                    "purpose_revision": 1,
                    "question_digest": "b" * 64,
                    "claim_digest": None,
                    "as_of": copy.deepcopy(instant),
                    "known_at": copy.deepcopy(instant),
                },
                "versions": {
                    "schema_version": 1,
                    "authority_id": "11111111-1111-4111-8111-111111111111",
                    "activation_id": "22222222-2222-4222-8222-222222222222",
                    "canonical_instance_id": "33333333-3333-4333-8333-333333333333",
                    "principal_id": "44444444-4444-4444-8444-444444444444",
                    "release_id": "55555555-5555-4555-8555-555555555555",
                    "release_manifest_digest": "c" * 64,
                    "trust_state": "active",
                    **dict.fromkeys(
                        (
                            "activation_generation",
                            "purpose_revision",
                            "principal_revision",
                            "policy_revision",
                            "canonical_epoch",
                            "deletion_epoch",
                            "graph_epoch",
                            "trust_revision",
                            "approval_config_revision",
                            "registration_revision",
                            "approval_revision",
                            "conflict_revision",
                        ),
                        1,
                    ),
                    "rules": {
                        "control_rule": "synthetic.control/1",
                        "context_encoding": "strata.control-json/1",
                        "purpose_rule": "synthetic.purpose/1",
                        "verifier_rule": "synthetic.verifier/1",
                        "eligibility_rule": "synthetic.eligibility/1",
                        "delivery_rule": "synthetic.delivery/1",
                        "graph_rule": None,
                        "recovery_rule": None,
                    },
                },
                "checked_at": "2026-12-08T00:00:01.000000Z",
                "credential_valid_until": "2026-12-08T01:00:00.000000Z",
                "binding_valid_until": "2026-12-08T01:00:00.000000Z",
            },
        }
        self.source = self.r.EvidenceReference.from_mapping(
            {
                "repository_id": "repo",
                "document_id": "doc",
                "path": "docs/evidence.md",
                "commit_algorithm": "sha1",
                "commit": "a" * 40,
                "approval_ref": "approval",
                "section": {"kind": "line_range", "blob_sha256": "b" * 64, "start_line": 1, "end_line": 2},
                "section_sha256": "c" * 64,
            }
        )
        self.binding = self.build(self.context)
        self.receipt, self.eligibility = self.pair(self.binding)

    def build(self, context, *, target=None, content=None, sources=None):
        return self.b.build_binding(
            schema_version=2,
            context=self.b.parse_evidence_context(context),
            target=self.r.TargetRef.from_mapping(
                target or {"kind": "canonical", "id": "record", "revision": {"state": "known", "value": 1}}
            ),
            content_sha256=content or "d" * 64,
            sources=[self.source] if sources is None else sources,
        )

    def pair(self, binding):
        raw = json.loads(self.b.canonical_binding_bytes(binding))
        receipt = self.a.parse_verification_receipt(
            {
                "schema_version": 2,
                "receipt_id": "receipt",
                "binding": raw,
                "status": "verified",
                "coverage": {
                    "schema_version": 2,
                    "binding": raw,
                    "domain_id": "domain",
                    "domain_revision": {"state": "known", "value": 1},
                    "coverage_rule": "synthetic.coverage/1",
                    "outcome": "complete_clear",
                    "checked_at": "2026-12-08T00:00:02.000000Z",
                    "reason": "OK",
                },
                "assessed_at": "2026-12-08T00:00:03.000000Z",
                "verified_at": "2026-12-08T00:00:03.000000Z",
                "valid_until": {"kind": "instant", "value": "2026-12-08T00:30:00.000000Z"},
                "reason": "OK",
            }
        )
        eligibility = self.a.parse_eligibility(
            {
                "schema_version": 2,
                "eligibility_id": "eligibility",
                "binding": raw,
                "receipt_id": "receipt",
                "status": "eligible",
                "evaluated_at": "2026-12-08T00:00:04.000000Z",
                "valid_until": {"kind": "instant", "value": "2026-12-08T00:30:00.000000Z"},
                "reason": "OK",
            },
            receipt=receipt,
        )
        return receipt, eligibility

    def match(self, **changes):
        args = {"expected_binding": self.binding, "receipt": self.receipt, "eligibility": self.eligibility}
        args.update(changes)
        return e._match_declared_formal_use(**args)

    def test_positive_real_dtos_are_only_declaration_match(self):
        self.assertIs(self.match(), e._DeclarationMatch.MATCH)
        self.assertNotIsInstance(self.match(), self.a.EligibilityResultV2)

    def test_every_snapshot_binding_axis_differs_with_valid_recomputed_digest(self):
        # Compare entire canonical binding; do not test broken self-digests here.
        leaves = []

        def walk(value, path=()):
            for key, item in value.items():
                if type(item) is dict:
                    walk(item, path + (key,))
                elif key not in (
                    "schema_version",
                    "kind",
                    "use_mode",
                    "trust_state",
                    "context_encoding",
                    "reference_encoding",
                    "binding_encoding",
                ):
                    leaves.append((path + (key,), item))

        walk(self.context)
        for path, old in leaves:
            changed = copy.deepcopy(self.context)
            parent = changed
            for key in path[:-1]:
                parent = parent[key]
            if type(old) is int:
                new = old + 1
            elif old is None:
                new = "f" * 64 if path[-1] == "claim_digest" else "synthetic.changed/1"
            elif old.endswith("Z"):
                new = old.replace("00:00:", "00:01:").replace("01:00:", "02:00:")
            elif len(old) == 36:
                new = "88888888-8888-4888-8888-888888888888"
            elif len(old) == 64:
                new = "f" * 64
            else:
                new = old + "-changed"
            parent[path[-1]] = new
            if path[-1] == "purpose_revision":
                changed["control_snapshot"]["use"]["purpose_revision"] = new
                changed["control_snapshot"]["versions"]["purpose_revision"] = new
            with self.subTest(path=path):
                expected = self.build(changed)  # upstream performs real digest generation/validation
                self.assertNotEqual(
                    self.b.canonical_binding_bytes(expected), self.b.canonical_binding_bytes(self.binding)
                )
                self.assertIs(self.match(expected_binding=expected), e._DeclarationMatch.UNAVAILABLE)

    def test_target_content_and_sources_differ_with_valid_digests(self):
        changed_source = dataclasses.replace(self.source, path="docs/other.md")
        candidates = (
            self.build(
                self.context, target={"kind": "canonical", "id": "other", "revision": {"state": "known", "value": 1}}
            ),
            self.build(
                self.context, target={"kind": "canonical", "id": "record", "revision": {"state": "known", "value": 2}}
            ),
            self.build(self.context, content="f" * 64),
            self.build(self.context, sources=[changed_source]),
        )
        for expected in candidates:
            self.assertIs(self.match(expected_binding=expected), e._DeclarationMatch.UNAVAILABLE)

    def test_receipt_identity_and_nested_tampering_rechecked_each_call(self):
        for object_name, field, value in (
            ("eligibility", "receipt_id", "wrong"),
            ("receipt", "receipt_id", "wrong"),
            ("eligibility", "status", "unknown"),
            ("receipt", "status", "unknown"),
            ("expected_binding", "binding_sha256", "0" * 64),
        ):
            receipt, eligibility = self.pair(self.binding)
            args = {"expected_binding": copy.deepcopy(self.binding), "receipt": receipt, "eligibility": eligibility}
            object.__setattr__(args[object_name], field, value)
            with self.subTest(object_name=object_name, field=field):
                self.assertIs(e._match_declared_formal_use(**args), e._DeclarationMatch.UNAVAILABLE)
        self.assertIs(self.match(), e._DeclarationMatch.MATCH)
        object.__setattr__(self.eligibility.binding.context.control_snapshot, "wire", b"{}")
        self.assertIs(self.match(), e._DeclarationMatch.UNAVAILABLE)

    def test_receipt_explicitly_supplied_on_every_eligibility_revalidation(self):
        # Wrap the real implementation, never replace its validation result.
        real = self.a.validate_assessment_fields
        calls = []

        def record(value, **kwargs):
            if type(value) is self.a.EligibilityResultV2:
                calls.append(kwargs.get("receipt"))
            return real(value, **kwargs)

        with patch.object(self.a, "validate_assessment_fields", side_effect=record):
            self.assertIs(self.match(), e._DeclarationMatch.MATCH)
            self.assertIs(self.match(), e._DeclarationMatch.MATCH)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(value is self.receipt for value in calls))
        with self.assertRaises(self.a.EvidenceAssessmentError):
            real(self.eligibility)  # proves this real validator requires explicit linkage

    def test_control_only_snapshot_and_raw_objects_never_enter_formal_match(self):
        raw = copy.deepcopy(self.context["control_snapshot"])
        raw["use"]["use_mode"] = "control_only"
        declaration = self.b.parse_snapshot_declaration(raw)
        for invalid in (declaration, raw, declaration.wire, None, object()):
            self.assertIs(self.match(expected_binding=invalid), e._DeclarationMatch.UNAVAILABLE)
        context = copy.deepcopy(self.context)
        context["control_snapshot"] = raw
        with self.assertRaises(self.b.EvidenceBindingError):
            self.b.parse_evidence_context(context)
        # Even if normal construction was bypassed, the consumer must revalidate.
        object.__setattr__(self.binding.context, "control_snapshot", declaration)
        self.assertIs(self.match(), e._DeclarationMatch.UNAVAILABLE)

    def test_well_formed_nonpositive_pairs_do_not_match(self):
        for status, reason in (
            ("denied", "AUTHZ_DENIED"),
            ("stale", "VERSION_CHANGED"),
            ("unavailable", "SOURCE_UNAVAILABLE"),
        ):
            raw = json.loads(self.a.canonical_assessment_bytes(self.receipt))
            raw.update(status=status, reason=reason, verified_at=None, valid_until={"kind": "unknown"})
            raw["coverage"].update(
                outcome="incomplete",
                reason=reason,
                domain_id=None,
                domain_revision={"state": "missing"},
                checked_at=None,
            )
            receipt = self.a.parse_verification_receipt(raw)
            eligible = json.loads(self.a.canonical_assessment_bytes(self.eligibility, receipt=self.receipt))
            eligible.update(
                status="denied" if status == "denied" else "needs_verification",
                reason=reason,
                valid_until={"kind": "unknown"},
            )
            result = self.a.parse_eligibility(eligible, receipt=receipt)
            self.assertIs(self.match(receipt=receipt, eligibility=result), e._DeclarationMatch.UNAVAILABLE)
        raw = json.loads(self.a.canonical_assessment_bytes(self.eligibility, receipt=self.receipt))
        for status in ("excluded", "needs_verification"):
            raw.update(status=status, reason="USE_INELIGIBLE", valid_until={"kind": "unknown"})
            result = self.a.parse_eligibility(raw, receipt=self.receipt)
            self.assertIs(self.match(eligibility=result), e._DeclarationMatch.UNAVAILABLE)

    def test_disputed_and_background_history_declarations_do_not_match(self):
        raw = json.loads(self.a.canonical_assessment_bytes(self.receipt))
        raw.update(status="disputed", reason="DISCLOSABLE_CONFLICT", verified_at=None, valid_until={"kind": "unknown"})
        raw["coverage"].update(outcome="complete_disclosable_conflict", reason="DISCLOSABLE_CONFLICT")
        receipt = self.a.parse_verification_receipt(raw)
        value = json.loads(self.a.canonical_assessment_bytes(self.eligibility, receipt=self.receipt))
        value.update(status="needs_verification", reason="DISCLOSABLE_CONFLICT", valid_until={"kind": "unknown"})
        eligibility = self.a.parse_eligibility(value, receipt=receipt)
        self.assertIs(self.match(receipt=receipt, eligibility=eligibility), e._DeclarationMatch.UNAVAILABLE)
        for mode, status in (("background", "background_only"), ("history", "history_only")):
            context = copy.deepcopy(self.context)
            context["control_snapshot"]["use"]["use_mode"] = mode
            binding = self.build(context)
            raw_binding = json.loads(self.b.canonical_binding_bytes(binding))
            raw = json.loads(self.a.canonical_assessment_bytes(self.receipt))
            raw["binding"] = raw_binding
            raw["coverage"]["binding"] = raw_binding
            receipt = self.a.parse_verification_receipt(raw)
            value = json.loads(self.a.canonical_assessment_bytes(self.eligibility, receipt=self.receipt))
            value.update(binding=raw_binding, status=status, reason="USE_INELIGIBLE")
            eligibility = self.a.parse_eligibility(value, receipt=receipt)
            self.assertIs(
                self.match(expected_binding=binding, receipt=receipt, eligibility=eligibility),
                e._DeclarationMatch.UNAVAILABLE,
            )

    def test_interrupt_exit_cancellation_and_programmer_errors_are_not_swallowed(self):
        for error in (KeyboardInterrupt(), SystemExit(), asyncio.CancelledError(), RuntimeError("bug")):
            with (
                self.subTest(error=type(error).__name__),
                patch.object(self.a, "validate_assessment_fields", side_effect=error),
            ):
                with self.assertRaises(type(error)):
                    self.match()

    def test_matching_has_no_io_clock_or_diagnostic_logging(self):
        targets = (
            "builtins.open",
            "os.open",
            "os.getenv",
            "socket.socket",
            "sqlite3.connect",
            "subprocess.Popen",
            "time.time",
            "time.monotonic",
            "logging.Logger._log",
        )
        with contextlib.ExitStack() as stack:
            for target in targets:
                stack.enter_context(patch(target, side_effect=AssertionError("forbidden side effect")))
            self.assertIs(self.match(), e._DeclarationMatch.MATCH)
            self.assertIs(self.match(receipt=None), e._DeclarationMatch.UNAVAILABLE)


if __name__ == "__main__":
    unittest.main()
