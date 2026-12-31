"""Private synthetic checks under coordination.e08.private-channels/1.

These values carry NO authority. They cannot attest access, coverage, approval,
wall-clock validity or delivery. The synthetic gate does no I/O. The separate
fixture-only Git loader reads test-owned repositories; no public DTO or adapter exists.
"""

import configparser as _configparser
import hashlib as _hashlib
import os as _os
import re as _re
import selectors as _selectors
import signal as _signal
import stat as _stat
import subprocess as _subprocess
import tempfile as _tempfile
import threading as _threading
import time as _time
from dataclasses import dataclass as _dataclass
from dataclasses import fields as _fields
from enum import Enum as _Enum
from pathlib import Path as _Path

__all__ = ()


class _Verification(_Enum):
    VERIFIED = "verified"
    STALE = "stale"
    UNAVAILABLE = "unavailable"
    DENIED = "denied"
    DISPUTED = "disputed"


class _Eligibility(_Enum):
    ELIGIBLE = "eligible"
    BACKGROUND_ONLY = "background_only"
    HISTORY_ONLY = "history_only"
    EXCLUDED = "excluded"
    NEEDS_VERIFICATION = "needs_verification"
    DENIED = "denied"


class _Coverage(_Enum):
    COMPLETE_CLEAR = "complete_clear"
    VISIBLE_CONFLICT = "visible_conflict"
    OPAQUE_FAILURE = "opaque_failure"
    INCOMPLETE = "incomplete"


class _Unused(_Enum):
    KNOWN_AT = "known_at_unused"


class _Gate(_Enum):
    ALLOW = "synthetic_formal_gate_passed"
    UNAVAILABLE = "resource_unavailable"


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
        if field.name == "known_at" and value is _Unused.KNOWN_AT:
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


# The fixture-only loader is separately authorized by coordination.e08.fixture-git/1.
# It never supplies authority to the synthetic channels above.


@_dataclass(frozen=True, slots=True, repr=False)
class _FixtureRequest:
    fixture_root: str
    commit: str
    path: str
    expected_blob_sha256: str
    first_line: int
    last_line: int


@_dataclass(frozen=True, slots=True, repr=False)
class _LoadedFixture:
    commit: str
    path: str
    blob_sha256: str
    first_line: int
    last_line: int
    text: str


class _LoadUnavailable(_Enum):
    VALUE = "resource_unavailable"


class _ReadFailure(Exception):
    """Internal, deliberately contains no diagnostic payload."""


class _CleanupFailure(RuntimeError):
    """Unreleased owned process group: test failure, never safe unavailability."""


@_dataclass(slots=True)
class _GitContext:
    root: str
    home: str
    cancel: _threading.Event
    deadline: float
    control_bytes: int = 0
    stderr_bytes: int = 0

    def check(self):
        if self.cancel.is_set() or _time.monotonic() >= self.deadline:
            raise _ReadFailure()


def _group_alive(pid):
    try:
        _os.killpg(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # macOS can report EPERM for an exited, not-yet-reaped group leader.
        # Treat it as present; only ESRCH proves group absence.
        return True


def _finish_process(proc):
    # Always inspect the *group*, including after the leader has exited.
    end = _time.monotonic() + 1.0
    try:
        try:
            _os.killpg(proc.pid, _signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        grace = _time.monotonic() + 0.1
        while _group_alive(proc.pid) and _time.monotonic() < grace:
            proc.poll()  # reap our direct child while its descendants terminate
            _time.sleep(0.005)
        if _group_alive(proc.pid):
            try:
                _os.killpg(proc.pid, _signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        proc.wait(timeout=max(0.001, end - _time.monotonic()))
        while _group_alive(proc.pid) and _time.monotonic() < end:
            _time.sleep(0.005)
        if _group_alive(proc.pid):
            raise _CleanupFailure()
    except _subprocess.TimeoutExpired:
        raise _CleanupFailure() from None
    finally:
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()


def _run_git(context, args, cap, *, blob=False):
    context.check()
    env = {
        "PATH": "/usr/bin:/bin",
        "LANG": "C",
        "LC_ALL": "C",
        "HOME": context.home,
        "XDG_CONFIG_HOME": context.home,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_PAGER": "cat",
    }
    proc = _subprocess.Popen(
        ["/usr/bin/git", "--no-pager", "--no-replace-objects", "--literal-pathspecs", *args],
        cwd=context.root,
        env=env,
        shell=False,
        stdin=_subprocess.DEVNULL,
        stdout=_subprocess.PIPE,
        stderr=_subprocess.PIPE,
        start_new_session=True,
    )
    output = bytearray()
    try:
        with _selectors.DefaultSelector() as selector:
            for stream in (proc.stdout, proc.stderr):
                _os.set_blocking(stream.fileno(), False)
                selector.register(stream, _selectors.EVENT_READ)
            while selector.get_map() or proc.poll() is None:
                context.check()
                for key, _ in selector.select(min(0.01, max(0, context.deadline - _time.monotonic()))):
                    stream = key.fileobj
                    remaining = cap - len(output) if stream is proc.stdout else 8192 - context.stderr_bytes
                    if stream is proc.stdout and not blob:
                        remaining = min(remaining, 131072 - context.control_bytes)
                    data = _os.read(stream.fileno(), min(65536, remaining + 1))
                    if not data:
                        selector.unregister(stream)
                        continue
                    if stream is proc.stdout:
                        output.extend(data)
                        if not blob:
                            context.control_bytes += len(data)
                        if len(output) > cap or context.control_bytes > 131072:
                            raise _ReadFailure()
                    else:
                        # Count, but never preserve or disclose raw Git diagnostics.
                        context.stderr_bytes += len(data)
                        if context.stderr_bytes > 8192:
                            raise _ReadFailure()
                if not selector.get_map() and proc.poll() is None:
                    _time.sleep(0.001)
            if proc.returncode != 0:
                raise _ReadFailure()
            context.check()
        return bytes(output)
    finally:
        _finish_process(proc)


def _identity(path, *, directory=False):
    s = path.lstat()
    if (directory and not _stat.S_ISDIR(s.st_mode)) or (not directory and not _stat.S_ISREG(s.st_mode)):
        raise _ReadFailure()
    return (s.st_dev, s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def _read_metadata(path, cap, context):
    context.check()
    before = _identity(path)
    if before[3] > cap:
        raise _ReadFailure()
    fd = _os.open(path, _os.O_RDONLY | _os.O_NOFOLLOW | _os.O_NONBLOCK)
    try:
        s = _os.fstat(fd)
        if not _stat.S_ISREG(s.st_mode) or (s.st_dev, s.st_ino) != before[:2]:
            raise _ReadFailure()
        data = bytearray()
        while True:
            context.check()
            chunk = _os.read(fd, min(4096, cap + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > cap:
                raise _ReadFailure()
    finally:
        _os.close(fd)
    if _identity(path) != before:
        raise _ReadFailure()
    return bytes(data)


def _boundaries(context):
    """Bounded lstat-only metadata inventory, before any Git interpretation."""
    context.check()
    root = _Path(context.root)
    if not root.is_absolute() or str(root) != context.root or str(root.resolve()) != context.root:
        raise _ReadFailure()
    gitdir = root / ".git"
    identities = {".": _identity(root, directory=True), ".git": _identity(gitdir, directory=True)}
    for name in ("objects", "info", "refs"):
        identities[name] = _identity(gitdir / name, directory=True)
    for name in ("commondir", "shallow", "info/grafts", "objects/info/alternates", "objects/info/http-alternates"):
        if _os.path.lexists(gitdir / name):
            raise _ReadFailure()
    count = 0
    for base in ("objects", "refs"):
        pending = [(gitdir / base, 0)]
        while pending:
            directory, depth = pending.pop()
            context.check()
            with _os.scandir(directory) as entries:
                for entry in entries:
                    context.check()
                    count += 1
                    if count > 4096 or depth >= 4:
                        raise _ReadFailure()
                    path = _Path(entry.path)
                    s = entry.stat(follow_symlinks=False)
                    relative = str(path.relative_to(gitdir))
                    if _stat.S_ISDIR(s.st_mode):
                        identities[relative] = _identity(path, directory=True)
                        pending.append((path, depth + 1))
                    elif _stat.S_ISREG(s.st_mode):
                        identities[relative] = _identity(path)
                    else:
                        raise _ReadFailure()
                    if entry.name.endswith(".promisor") or relative.startswith("refs/replace/"):
                        raise _ReadFailure()
    config = _read_metadata(gitdir / "config", 16384, context)
    parser = _configparser.ConfigParser(interpolation=None, strict=True, default_section="DEFAULT")
    parser.read_string(config.decode("utf-8"))
    if parser.defaults() or parser.sections() != ["core"]:
        raise _ReadFailure()
    allowed = {
        "repositoryformatversion": {"0"},
        "bare": {"false"},
        "filemode": {"true", "false"},
        "logallrefupdates": {"true", "false"},
        "ignorecase": {"true", "false"},
        "precomposeunicode": {"true", "false"},
    }
    if not {"repositoryformatversion", "bare"} <= set(parser["core"]):
        raise _ReadFailure()
    for key, value in parser["core"].items():
        if key not in allowed or value not in allowed[key]:
            raise _ReadFailure()
    identities["config"] = (_identity(gitdir / "config"), _hashlib.sha256(config).digest())
    packed = gitdir / "packed-refs"
    if _os.path.lexists(packed):
        data = _read_metadata(packed, 65536, context)
        if b"refs/replace" in data:
            raise _ReadFailure()
        identities["packed-refs"] = (_identity(packed), _hashlib.sha256(data).digest())
    context.check()
    return identities


def _valid_request(request, cancel):
    if type(request) is not _FixtureRequest or type(cancel) is not _threading.Event:
        return False
    if type(request.fixture_root) is not str or not request.fixture_root or "\x00" in request.fixture_root:
        return False
    if type(request.commit) is not str or not _re.fullmatch("[0-9a-f]{40}", request.commit):
        return False
    if type(request.expected_blob_sha256) is not str or not _re.fullmatch("[0-9a-f]{64}", request.expected_blob_sha256):
        return False
    if type(request.path) is not str or not 1 <= len(request.path) <= 4096:
        return False
    if len(request.path.encode("utf-8")) > 4096:
        return False
    parts = request.path.split("/")
    if len(parts) > 64 or any(p in ("", ".", "..") for p in parts):
        return False
    if "\\" in request.path or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in request.path):
        return False
    return (
        type(request.first_line) is int
        and type(request.last_line) is int
        and 0 < request.first_line <= request.last_line
    )


def _load_fixture_git(request, cancel):
    """Read a test-owned TemporaryDirectory fixture; NOT a production resolver.

    Ownership is a caller/test precondition, not a claim established by this API.
    No registration, permission, trusted coverage, receipt or eligibility results.
    """
    deadline = _time.monotonic() + 2.0
    try:
        if not _valid_request(request, cancel):
            raise _ReadFailure()
        if cancel.is_set():
            raise _ReadFailure()
        with _tempfile.TemporaryDirectory(prefix="e08-isolated-home-") as home:
            context = _GitContext(request.fixture_root, home, cancel, deadline)
            snapshot = _boundaries(context)

            def run(args, cap=128, *, blob=False):
                if _boundaries(context) != snapshot:
                    raise _ReadFailure()
                result = _run_git(context, args, cap, blob=blob)
                if _boundaries(context) != snapshot:
                    raise _ReadFailure()
                return result

            for option, expected in (
                ("--absolute-git-dir", ".git"),
                ("--git-common-dir", ".git"),
                ("--git-path", ".git/objects"),
            ):
                args = ["rev-parse", option] + (["objects"] if option == "--git-path" else [])
                raw = run(args, 4096)
                if not raw.endswith(b"\n") or raw.count(b"\n") != 1:
                    raise _ReadFailure()
                path = _Path(raw[:-1].decode("utf-8"))
                if not path.is_absolute():
                    path = _Path(context.root) / path
                if path.resolve() != _Path(context.root) / expected:
                    raise _ReadFailure()
            if run(["cat-file", "-t", request.commit]) != b"commit\n":
                raise _ReadFailure()
            oid = run(["rev-parse", "--verify", request.commit + "^{tree}"]).strip().decode("ascii")
            if not _re.fullmatch("[0-9a-f]{40}", oid):
                raise _ReadFailure()
            parts = request.path.split("/")
            for index, segment in enumerate(parts):
                raw = run(["ls-tree", "-z", oid, "--", segment], 65536)
                if not raw.endswith(b"\x00") or raw.count(b"\x00") != 1:
                    raise _ReadFailure()
                metadata, name = raw[:-1].split(b"\t", 1)
                mode, kind, object_id = metadata.split(b" ")
                if name != segment.encode("utf-8") or not _re.fullmatch(b"[0-9a-f]{40}", object_id):
                    raise _ReadFailure()
                final = index == len(parts) - 1
                if (final and (mode not in (b"100644", b"100755") or kind != b"blob")) or (
                    not final and (mode != b"040000" or kind != b"tree")
                ):
                    raise _ReadFailure()
                oid = object_id.decode("ascii")
            raw_size = run(["cat-file", "-s", oid])
            if not _re.fullmatch(b"[0-9]+\n", raw_size):
                raise _ReadFailure()
            size = int(raw_size)
            if size > 1048576:
                raise _ReadFailure()
            data = run(["cat-file", "blob", oid], 1048576, blob=True)
            if len(data) != size or _hashlib.sha256(data).hexdigest() != request.expected_blob_sha256:
                raise _ReadFailure()
            data.decode("utf-8", errors="strict")
            if b"\x00" in data:
                raise _ReadFailure()
            lines = data.split(b"\n")
            if lines[-1] == b"":
                lines.pop()
            if request.last_line > len(lines):
                raise _ReadFailure()
            selected = b"\n".join(lines[request.first_line - 1 : request.last_line])
            if request.last_line < len(lines) or data.endswith(b"\n"):
                selected += b"\n"
            if len(selected) > 65536:
                raise _ReadFailure()
            context.check()
            return _LoadedFixture(
                request.commit,
                request.path,
                request.expected_blob_sha256,
                request.first_line,
                request.last_line,
                selected.decode("utf-8"),
            )
    except (_ReadFailure, OSError, ValueError, _configparser.Error):
        return _LoadUnavailable.VALUE


class _DeclarationMatch(_Enum):
    """Untrusted declaration agreement, never production eligibility."""

    MATCH = "declaration_match"
    UNAVAILABLE = "resource_unavailable"


def _match_declared_formal_use(*, expected_binding, receipt, eligibility) -> _DeclarationMatch:
    """Match three exact E05 declarations without manufacturing trust.

    Dependency imports are deferred so the separately approved fixture/pure
    slices remain importable without E05. Missing dependencies are an environment
    error, not a forged UNAVAILABLE business outcome. No substitute DTOs exist.
    """
    from .evidence_assessment import (
        EligibilityResultV2,
        EvidenceAssessmentError,
        VerificationReceiptV2,
        validate_assessment_fields,
    )
    from .evidence_binding import BindingV2, EvidenceBindingError, canonical_binding_bytes

    if (
        type(expected_binding) is not BindingV2
        or type(receipt) is not VerificationReceiptV2
        or type(eligibility) is not EligibilityResultV2
    ):
        return _DeclarationMatch.UNAVAILABLE
    try:
        expected_bytes = canonical_binding_bytes(expected_binding)
        validate_assessment_fields(receipt)
        # InitVar is not retained: explicitly associate this receipt on EVERY call.
        validate_assessment_fields(eligibility, receipt=receipt)
        if canonical_binding_bytes(receipt.binding) != expected_bytes:
            return _DeclarationMatch.UNAVAILABLE
        if receipt.status != "verified" or eligibility.status != "eligible":
            return _DeclarationMatch.UNAVAILABLE
    except (EvidenceBindingError, EvidenceAssessmentError):
        return _DeclarationMatch.UNAVAILABLE
    # Do not catch TypeError/programmer errors, interrupts, exits or cancellation.
    return _DeclarationMatch.MATCH
