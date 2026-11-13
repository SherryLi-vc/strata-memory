"""Deterministic document-pointer helpers (schema v3 provenance fixed keys).

Pointer keys live in memories.provenance and must stay partitioned from
write-context keys such as session_id, pipeline, supersede_of, near_jaccard.
source_anchor / source_kind / source_logic_key are optional and do not count
toward a "complete" pointer.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Optional

from .errors import ToolError

POINTER_KEYS = ("source_repo", "source_path", "source_rev")
OPTIONAL_POINTER_KEYS = ("source_anchor", "source_kind", "source_logic_key")
ALL_POINTER_KEYS = POINTER_KEYS + OPTIONAL_POINTER_KEYS
CONTEXT_KEYS = frozenset({"session_id", "pipeline", "supersede_of", "near_jaccard"})
POINTER_REQUIRED_TYPES = frozenset({"decision_record", "procedure_rule"})

COMPLETE_POINTER_WARNING = "指针可能过期"

_SHA1_FULL = re.compile(r"^[0-9a-fA-F]{40}$")
_GIT_TIMEOUT_SEC = 2.0


def _blank(value: Any) -> bool:
    return value is None or not str(value).strip()


def normalize_pointer_value(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def normalize_source_rev(value: Any) -> Optional[str]:
    text = normalize_pointer_value(value)
    if text is None:
        return None
    if _SHA1_FULL.fullmatch(text):
        return text.lower()
    return text


def parse_provenance(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return {}
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return {}
        return dict(data) if isinstance(data, dict) else {}
    return {}


def row_provenance(row: Optional[dict[str, Any]]) -> dict[str, Any]:
    if not row:
        return {}
    return parse_provenance(row.get("provenance"))


def extract_pointer_fields(provenance: Any) -> dict[str, Optional[str]]:
    prov = parse_provenance(provenance)
    fields: dict[str, Optional[str]] = {}
    for key in POINTER_KEYS:
        if key == "source_rev":
            fields[key] = normalize_source_rev(prov.get(key))
        else:
            fields[key] = normalize_pointer_value(prov.get(key))
    for key in OPTIONAL_POINTER_KEYS:
        fields[key] = normalize_pointer_value(prov.get(key))
    return fields


def is_complete_pointer(provenance: Any) -> bool:
    fields = extract_pointer_fields(provenance)
    if any(_blank(fields[key]) for key in POINTER_KEYS):
        return False
    return is_valid_source_rev(fields["source_rev"] or "")


def is_valid_source_rev(value: str) -> bool:
    text = (value or "").strip()
    if _SHA1_FULL.fullmatch(text):
        return True
    if text.startswith("tag:") and text[4:].strip():
        return True
    return False


def source_rev_short(value: Optional[str]) -> Optional[str]:
    text = normalize_source_rev(value)
    if not text:
        return None
    if _SHA1_FULL.fullmatch(text):
        return text[:7]
    return text


def pointers_equal(left: Any, right: Any) -> bool:
    a = extract_pointer_fields(left)
    b = extract_pointer_fields(right)
    return all((a[key] or "") == (b[key] or "") for key in POINTER_KEYS)


def pointer_metadata(provenance: Any) -> dict[str, str]:
    """Pointer keys for the rebuildable vector companion; omit empty values."""
    fields = extract_pointer_fields(provenance)
    return {key: value for key, value in fields.items() if value}


def partition_write_provenance(
    *,
    session_id: str = "",
    pipeline: str = "commit_memory",
    pointer: Optional[dict[str, Any]] = None,
    supersede_of: Optional[str] = None,
    near_jaccard: Any = None,
) -> dict[str, Any]:
    prov: dict[str, Any] = {
        "session_id": session_id or "",
        "pipeline": pipeline or "commit_memory",
    }
    fields = extract_pointer_fields(pointer or {})
    for key in ALL_POINTER_KEYS:
        if fields.get(key):
            prov[key] = fields[key]
    if supersede_of:
        prov["supersede_of"] = supersede_of
    if near_jaccard is not None:
        prov["near_jaccard"] = near_jaccard
    return prov


def collect_provided_pointer_params(
    *,
    source_repo: Any = None,
    source_path: Any = None,
    source_rev: Any = None,
    source_anchor: Any = None,
    source_kind: Any = None,
    source_logic_key: Any = None,
) -> dict[str, str]:
    raw = {
        "source_repo": source_repo,
        "source_path": source_path,
        "source_rev": source_rev,
        "source_anchor": source_anchor,
        "source_kind": source_kind,
        "source_logic_key": source_logic_key,
    }
    out: dict[str, str] = {}
    for key, value in raw.items():
        if key == "source_rev":
            normalized = normalize_source_rev(value)
        else:
            normalized = normalize_pointer_value(value)
        if normalized:
            out[key] = normalized
    return out


def validate_write_pointers(*, memory_type: str, pointer: dict[str, str]) -> dict[str, str]:
    """Quality-Kernel-adjacent deterministic check. Rejects with ToolError."""
    present = {key: pointer[key] for key in POINTER_KEYS if pointer.get(key)}
    optional = {key: pointer[key] for key in OPTIONAL_POINTER_KEYS if pointer.get(key)}
    required = memory_type in POINTER_REQUIRED_TYPES
    if required and len(present) < 3:
        missing = [key for key in POINTER_KEYS if key not in present]
        raise ToolError(
            "INCOMPLETE_SOURCE_POINTER",
            f"{memory_type} new writes require a complete document pointer.",
            fix=(
                "Pass non-empty source_repo, source_path, and source_rev "
                "(40-hex commit or tag: prefix). Example: "
                "source_repo='https://git.example/repo', "
                "source_path='docs/design/decision.md', "
                "source_rev='tag:v1.0'."
            ),
            fields={"missing": missing, "memory_type": memory_type},
        )
    if present and len(present) < 3:
        missing = [key for key in POINTER_KEYS if key not in present]
        raise ToolError(
            "INCOMPLETE_SOURCE_POINTER",
            "Partial document pointers are rejected; all three fields are required once any is set.",
            fix=(
                "Either omit source_repo, source_path, and source_rev together, "
                "or provide all three. source_anchor / source_kind / source_logic_key "
                "are optional and do not complete a pointer."
            ),
            fields={"missing": missing},
        )
    if "source_rev" in present and not is_valid_source_rev(present["source_rev"]):
        raise ToolError(
            "INVALID_SOURCE_REV",
            f"source_rev={present['source_rev']!r} failed format checks.",
            fix=(
                "Use a 40-character hexadecimal commit, or an explicit tag prefix "
                "such as tag:v1.2. Write path does not look up Git objects."
            ),
            fields={"source_rev": present["source_rev"]},
        )
    return {**present, **optional}


def reject_free_provenance(provenance: Any) -> None:
    if provenance is None:
        return
    raise ToolError(
        "PROVENANCE_OBJECT_NOT_ALLOWED",
        "Unpartitioned provenance objects cannot be used to write document pointers.",
        fix=(
            "Pass source_repo, source_path, source_rev (and optional source_anchor, "
            "source_kind, source_logic_key) as dedicated parameters. Do not send a "
            "free provenance object."
        ),
        retry_safe=True,
    )


def git_rev_spec(source_rev: str) -> str:
    text = (source_rev or "").strip()
    if text.startswith("tag:"):
        return text[4:].strip()
    return text


def resolve_local_git_repo(source_repo: str) -> Optional[Path]:
    """Resolve source_repo to an already-present local work tree. Never fetches."""
    raw = (source_repo or "").strip()
    if not raw:
        return None
    candidates: list[Path] = []
    path = Path(raw).expanduser()
    if path.exists():
        candidates.append(path)
    cwd = Path.cwd()
    if _is_local_git_repo(cwd) and _repo_identity_matches(cwd, raw):
        candidates.append(cwd)
    for cand in candidates:
        resolved = _is_local_git_repo(cand)
        if resolved is not None:
            return resolved
    return None


def _is_local_git_repo(path: Path) -> Optional[Path]:
    try:
        if not path.exists() or not path.is_dir():
            return None
    except OSError:
        return None
    try:
        proc = _run_git(path, ["rev-parse", "--is-inside-work-tree"], timeout=1.0)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode == 0 and proc.stdout.strip() == "true":
        try:
            return path.resolve()
        except OSError:
            return None
    return None


def _repo_identity_matches(repo: Path, source_repo: str) -> bool:
    raw = source_repo.strip()
    try:
        if path_equal(repo, Path(raw).expanduser()):
            return True
    except OSError:
        pass
    if repo.name == raw or repo.as_posix().rstrip("/") == raw.rstrip("/"):
        return True
    try:
        proc = _run_git(repo, ["remote", "-v"], timeout=1.0)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if proc.returncode != 0:
        return False
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and _remote_url_matches(parts[1], raw):
            return True
    return False


def path_equal(left: Path, right: Path) -> bool:
    try:
        return left.expanduser().resolve() == right.expanduser().resolve()
    except OSError:
        return False


def _remote_url_matches(remote: str, source_repo: str) -> bool:
    def _norm(url: str) -> str:
        text = url.strip()
        if text.endswith(".git"):
            text = text[:-4]
        text = text.rstrip("/")
        for prefix in ("git@", "https://", "http://", "ssh://git@"):
            if text.startswith(prefix):
                text = text[len(prefix) :]
                break
        return text.replace(":", "/")

    return _norm(remote) == _norm(source_repo) or remote == source_repo


def _run_git(repo: Path, args: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "1"
    env.pop("GIT_ASKPASS", None)
    return subprocess.run(
        ["git", "--no-replace-objects", "-C", str(repo), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=timeout,
        text=True,
        env=env,
    )


def detect_pointer_staleness(
    *,
    source_repo: Optional[str],
    source_path: Optional[str],
    source_rev: Optional[str],
    timeout: float = _GIT_TIMEOUT_SEC,
) -> Optional[str]:
    """Return COMPLETE_POINTER_WARNING only when stale is locally detectable.

    Otherwise return None (cannot judge). Never raises; never fetches remotes.
    """
    try:
        return _detect_pointer_staleness(
            source_repo=source_repo,
            source_path=source_path,
            source_rev=source_rev,
            timeout=timeout,
        )
    except Exception:
        return None


def _detect_pointer_staleness(
    *,
    source_repo: Optional[str],
    source_path: Optional[str],
    source_rev: Optional[str],
    timeout: float,
) -> Optional[str]:
    repo_name = normalize_pointer_value(source_repo)
    path = normalize_pointer_value(source_path)
    rev = normalize_source_rev(source_rev)
    if not repo_name or not path or not rev or not is_valid_source_rev(rev):
        return None
    repo = resolve_local_git_repo(repo_name)
    if repo is None:
        return None
    spec = git_rev_spec(rev)
    if not spec:
        return None
    try:
        has_obj = _run_git(repo, ["cat-file", "-t", f"{spec}^{{commit}}"], timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    # Alternative form if ^{commit} is unhappy with a raw tag
    if has_obj.returncode != 0:
        try:
            has_obj = _run_git(repo, ["cat-file", "-t", spec], timeout=timeout)
        except (OSError, subprocess.TimeoutExpired):
            return None
    if has_obj.returncode != 0:
        # Object not present locally (including shallow misses): no conclusion.
        return None
    kind = has_obj.stdout.strip()
    if kind not in {"commit", "tag"}:
        return None
    try:
        path_type = _run_git(repo, ["cat-file", "-t", f"{spec}:{path}"], timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if path_type.returncode == 0 and path_type.stdout.strip() == "blob":
        return None
    # Path missing or not a file at that revision: warn, then confirm we cannot open it.
    try:
        show = _run_git(repo, ["cat-file", "-p", f"{spec}:{path}"], timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if show.returncode == 0 and path_type.returncode == 0 and path_type.stdout.strip() == "blob":
        return None
    if show.returncode == 0 and not path_type.stdout.strip():
        # Could open after all: misjudgment → cannot judge.
        return None
    if path_type.returncode == 0 and path_type.stdout.strip() == "blob":
        return None
    if path_type.returncode != 0 or path_type.stdout.strip() != "blob":
        return COMPLETE_POINTER_WARNING
    return None
