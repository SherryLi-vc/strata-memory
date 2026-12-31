"""Exact local Git excerpts. Only a trusted issuer can authorize display."""

import hashlib
import json
import os
import re
import subprocess
from datetime import datetime

from strata_memory.algorithms.evidence_reference import EvidenceReference
from strata_memory.governance.secrets import contains_secret

from .host_checkpoint import _fingerprint, _hash, _id

_GROUPS = ("facts", "decisions")
_UNSAFE = re.compile(
    r"ignore (?:all |the )?(?:previous|prior)|system prompt|<\s*/?\s*(system|assistant|tool)"
    r"|忽略.{0,8}(?:指令|提示)|系统提示词",
    re.I,
)


def _time(value):
    if type(value) is not str or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
        raise ValueError("INVALID_TIME")
    return datetime.fromisoformat(value[:-1])


def bind(root, catalog, history, *, seed=False):
    old = history.get("git_sources")
    if "git_sources" not in catalog:
        if old:
            raise ValueError("SOURCE_DOWNGRADE")
        return history
    cfg = catalog["git_sources"]
    if type(cfg) is not dict or cfg.keys() != {"repository_id", "revision"}:
        raise ValueError("INVALID_SOURCES")
    revision = cfg["revision"]
    if type(revision) is not int or not 0 < revision < 2**63 or not _id(cfg["repository_id"]):
        raise ValueError("INVALID_SOURCES")
    key = _hash([str(root), catalog["module"], cfg["repository_id"]])
    if seed:
        # A seed can carry the old identity, never approve or replace the manifest.
        if not old or old[:2] != [key, revision] or any(group in catalog for group in _GROUPS):
            raise ValueError("STALE_SOURCES")
        return history
    rows = [r for group in _GROUPS for r in catalog.get(group, [])]
    if len(rows) > 16:
        raise ValueError("INVALID_SOURCES")
    for r in rows:
        evidence = EvidenceReference.from_mapping(r["evidence"])
        source = r["source"]
        if (
            "text" in r
            or "citation" in r
            or r.get("excerpt_approved") is not True
            or r["module"] != catalog["module"]
            or evidence.repository_id != cfg["repository_id"]
            or not evidence.approval_ref
            or evidence.document_id != source
            or evidence.path != catalog["sources"][source]
            or not evidence.path.endswith((".md", ".txt", ".rst"))
            or evidence.section.start_line != evidence.section.end_line
            or evidence.section.blob_sha256 != r["digest"]
            or catalog["pins"][source] != r["digest"]
            or _time(r["occurred_at"]) > _time(r["recorded_at"])
        ):
            raise ValueError("INVALID_SOURCES")
    # Keep a watermark across retirement, before suppressing withdrawn rows.
    manifest = {k: catalog.get(k) for k in (*_GROUPS, "sources", "pins", "depends")}
    if "local_release" in catalog:
        manifest["local_release"] = catalog["local_release"]
    pin = _hash(json.dumps(manifest, sort_keys=True, separators=(",", ":")))
    if old and (old[0] != key or revision < old[1] or revision == old[1] and old[2] != pin):
        raise ValueError("STALE_SOURCES")
    return dict(history, git_sources=[key, revision, pin])


def _blob(root, ev, mark):
    buf = bytearray()
    mode, digest = _fingerprint(root, ev.path, capture=buf)
    if not buf or digest != mark["sha"] or digest != ev.section.blob_sha256 or b"\0" in buf:
        raise ValueError
    oid = hashlib.new(ev.commit_algorithm, b"blob " + str(len(buf)).encode() + b"\0" + buf).hexdigest().encode()
    git_mode = b"100755" if mode & 0o100 else b"100644"
    # The captured file mark binds both working bytes and the stage-zero entry.
    index = _hash([git_mode.hex(), oid.hex()])
    if _hash([_hash((mode, digest)), index]) != mark["file"]:
        raise ValueError
    tree = subprocess.check_output(
        [
            "git",
            "--no-optional-locks",
            "--literal-pathspecs",
            "-c",
            "core.fsmonitor=false",
            "ls-tree",
            "-z",
            ev.commit,
            "--",
            ev.path,
        ],
        cwd=root,
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=3,
        env={
            "PATH": os.defpath,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_ALLOW_PROTOCOL": "",
            "GIT_NO_REPLACE_OBJECTS": "1",
        },
    )
    if tree != git_mode + b" blob " + oid + b"\t" + os.fsencode(ev.path) + b"\0":
        raise ValueError
    return bytes(buf)


def _excerpt(data, ev):
    # Split only on LF. Keep any actual terminator in the hash.
    line = ev.section.start_line
    if line > len(data):
        raise ValueError
    parts = data.split(b"\n", line)
    if len(parts) < line:
        raise ValueError
    raw = parts[line - 1] + (b"\n" if len(parts) > line else b"")
    if not raw or hashlib.sha256(raw).hexdigest() != ev.section_sha256:
        raise ValueError
    text = raw.removesuffix(b"\r\n").removesuffix(b"\n").decode()
    if not _id(text) or not text.isprintable() or contains_secret(text) or _UNSAFE.search(text):
        raise ValueError
    return text


def resolve(root, catalog, now):
    cache = {}

    def read(row):
        ev = EvidenceReference.from_mapping(row["evidence"])
        try:
            if ev.commit != now["head"]:
                raise ValueError
            if ev.path not in cache:
                cache[ev.path] = _blob(root, ev, now["marks"][row["source"]])
            text = _excerpt(cache[ev.path], ev)
        except (ValueError, OSError, subprocess.SubprocessError):
            # Retain stale alternatives for conflict handling, never silently select another.
            return dict(row, digest="")
        return dict(
            row,
            text=text,
            citation=dict(
                verification="git_line_match",
                commit=ev.commit,
                line=ev.section.start_line,
                section_sha256=ev.section_sha256,
                source_revision=catalog["git_sources"]["revision"],
                occurred_at=row["occurred_at"],
                recorded_at=row["recorded_at"],
            ),
        )

    return {**catalog, **{k: [read(r) for r in catalog[k]] for k in _GROUPS if k in catalog}}
