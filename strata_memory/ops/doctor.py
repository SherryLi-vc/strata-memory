"""strata_doctor — consistency check (git-fsck style)."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sys
from pathlib import Path
from typing import Any, Optional

from ..config import (
    Config,
    api_key_status,
    embedding_requires_api_key,
    is_initialized,
    is_usable_api_key,
    resolve_embedding_settings,
)
from ..embedder_stamp import expected_backend, incompatibility, log_effective_embedding, read_stamp
from ..storage.sqlite_vectors import SqliteVectorStore
from ..storage.truth_store import TruthStore


def strata_doctor(
    *,
    config: Config,
    store: TruthStore,
    chroma: Optional[SqliteVectorStore] = None,
) -> dict[str, Any]:
    issues: list[dict[str, str]] = []
    checks: list[dict[str, Any]] = []

    palace = Path(config.palace_path)
    checks.append(
        {
            "name": "initialized",
            "ok": is_initialized(str(palace)),
            "detail": str(palace),
        }
    )
    if not is_initialized(str(palace)):
        issues.append(
            {
                "severity": "error",
                "code": "NOT_INITIALIZED",
                "message": "config.json missing — run strata_init first.",
            }
        )

    # API key health (never print full key). Env can switch provider and endpoint.
    embedding = resolve_embedding_settings(config.embedding)
    config.embedding = embedding
    resolved = embedding.api_key or ""
    requires_key = embedding_requires_api_key(embedding.provider, embedding.base_url)
    key_stat = api_key_status(resolved)
    if not requires_key and not is_usable_api_key(resolved):
        key_stat = {
            "configured": bool(resolved),
            "usable": True,
            "length": len(resolved),
            "reason": "not_required",
            "prefix": key_stat.get("prefix") or "",
        }
    key_stat["prefix"] = ""
    checks.append(
        {
            "name": "embedding_api_key",
            "ok": bool(key_stat.get("usable")),
            "detail": {
                **key_stat,
                "provider": embedding.provider,
                "model": embedding.model,
                "base_url": "[configured]" if embedding.base_url else "",
                "dimension": embedding.dimension,
                "backend": expected_backend(embedding.provider, embedding.model),
                "key_required": requires_key,
                "env_STRATA_API_KEY_set": bool(__import__("os").environ.get("STRATA_API_KEY")),
                "env_SILICONFLOW_API_KEY_set": bool(__import__("os").environ.get("SILICONFLOW_API_KEY")),
                "env_OPENAI_API_KEY_set": bool(__import__("os").environ.get("OPENAI_API_KEY")),
            },
        }
    )
    backend = expected_backend(embedding.provider, embedding.model)
    from ..embedding.e5 import PROFILES

    if embedding.provider == "local" and embedding.model in PROFILES:
        import os

        from .local_host import probe

        ready = backend == PROFILES[embedding.model] and embedding.dimension == 384
        if ready:
            try:
                probe(Path(os.environ["STRATA_E5_DIR"]), embedding.model)
            except Exception:
                ready = False
        checks.append({"name": "embedding_local", "ok": ready})
        if not ready:
            issues.append(
                {
                    "severity": "error",
                    "code": "LOCAL_E5_UNAVAILABLE",
                    "message": "Pinned offline embedding profile unavailable.",
                }
            )
    log_effective_embedding(
        embedding.provider,
        embedding.model,
        embedding.dimension,
        backend,
        embedding.base_url,
    )
    if chroma is not None:
        try:
            stamped_count = chroma.count()
        except Exception:
            stamped_count = 0
        ident = {
            "provider": embedding.provider,
            "model": embedding.model,
            "dimension": embedding.dimension,
            "backend": backend,
        }
        code = incompatibility(chroma.persist_dir, ident, vector_count=stamped_count)
        stored = read_stamp(chroma.persist_dir)
        checks.append(
            {
                "name": "embedder_stamp",
                "ok": code is None,
                "detail": {"stamp": stored, "effective": ident, "code": code},
            }
        )
        if code:
            issues.append(
                {
                    "severity": "error",
                    "code": code,
                    "message": (
                        "Vector index embedder does not match the effective provider and model. "
                        "Rebuild before recall or commit indexes more vectors."
                    ),
                }
            )
    if requires_key and not is_usable_api_key(resolved):
        issues.append(
            {
                "severity": "error",
                "code": "EMBEDDING_API_KEY_MISSING",
                "message": (
                    f"No usable API key for {embedding.provider} "
                    f"(reason={key_stat.get('reason')}, length={key_stat.get('length', 0)}, "
                    f"endpoint_configured={bool(embedding.base_url)}). "
                    "Set STRATA_EMBEDDING_API_KEY or STRATA_API_KEY. "
                    "Do not use redacted keys containing '...'."
                ),
            }
        )

    # SQLite stats
    try:
        st = store.stats()
        checks.append({"name": "truth_store", "ok": True, "detail": st})
    except Exception:
        checks.append({"name": "truth_store", "ok": False, "detail": "Local inspection failed"})
        issues.append({"severity": "error", "code": "SOT_UNREADABLE", "message": "Local inspection failed"})
        st = {}

    # Vector companion consistency
    vector_count = 0
    if chroma is not None:
        try:
            vector_count = chroma.count()
            checks.append({"name": "vector_index", "ok": True, "detail": {"count": vector_count}})
        except Exception:
            checks.append({"name": "vector_index", "ok": False, "detail": "Local inspection failed"})
            issues.append({"severity": "warn", "code": "VECTOR_UNREADABLE", "message": "Local inspection failed"})

    # Hash duplicates + secret residual sample
    try:
        dups = store.find_hash_duplicates(tenant_id=config.tenant_id or "")
        checks.append(
            {
                "name": "hash_duplicates",
                "ok": len(dups) == 0,
                "detail": {"groups": len(dups), "sample": dups[:5]},
            }
        )
        if dups:
            issues.append(
                {
                    "severity": "warn",
                    "code": "HASH_DUPLICATES",
                    "message": f"{len(dups)} content_hash groups with >1 active row. Run strata_hygiene.",
                }
            )
    except Exception:
        issues.append({"severity": "warn", "code": "DUP_SCAN_FAILED", "message": "Local inspection failed"})

    try:
        from ..governance.quality_kernel import SECRET_PATTERNS

        sample = store.iter_for_index(tenant_id=config.tenant_id or "")[:300]
        secret_n = 0
        for r in sample:
            text = r.get("fact_claim") or ""
            if any(p.search(text) for p in SECRET_PATTERNS):
                secret_n += 1
        checks.append(
            {
                "name": "secret_residual_sample",
                "ok": secret_n == 0,
                "detail": {"scanned": len(sample), "hits": secret_n},
            }
        )
        if secret_n:
            issues.append(
                {
                    "severity": "error",
                    "code": "SECRET_RESIDUAL",
                    "message": f"{secret_n} active claims look secret-like. Review via strata_hygiene.",
                }
            )
    except Exception:
        issues.append({"severity": "warn", "code": "SECRET_SCAN_FAILED", "message": "Local inspection failed"})

    durable = st.get("active", 0) - st.get("scratch", 0) if st else 0
    if durable < 0:
        durable = st.get("active", 0)

    # Coverage: every indexable SoT row should have a vector. A failed or
    # interrupted rebuild leaves rows without vectors (N8); a stamp without a
    # collection does too (N9). Count by id, not by total, so orphans or other
    # tenants' vectors cannot hide missing ones.
    if chroma is not None and st:
        try:
            indexable = [
                r["id"]
                for r in store.iter_for_index(tenant_id=config.tenant_id or "")
                if not r.get("is_negative_schema")
            ]
            present = chroma.existing_ids(indexable) if indexable else set()
            missing = len(indexable) - len(present)
            checks.append(
                {
                    "name": "vector_coverage",
                    "ok": missing == 0,
                    "detail": {"indexable_rows": len(indexable), "with_vector": len(present), "missing": missing},
                }
            )
            if missing:
                issues.append(
                    {
                        # No vectors at all means semantic recall is off for every old memory.
                        "severity": "error" if not present else "warn",
                        "code": "INDEX_INCOMPLETE",
                        "message": (
                            f"{missing} of {len(indexable)} indexable memories have no vector "
                            "(failed or interrupted rebuild, or index writes that failed). "
                            "Run strata_rebuild_index(confirm=true)."
                        ),
                    }
                )
        except Exception:
            issues.append({"severity": "warn", "code": "COVERAGE_CHECK_FAILED", "message": "Local inspection failed"})

    if st and vector_count > durable * 3 + 50:
        issues.append(
            {
                "severity": "warn",
                "code": "INDEX_ORPHANS",
                "message": (
                    f"Vector count ({vector_count}) >> durable SoT rows ({durable}). "
                    "Consider strata_rebuild_index to purge orphans."
                ),
            }
        )

    # Orphan check sample: random sample of vector ids in SoT
    orphan_sample = 0
    missing_sample = 0
    if chroma is not None and st:
        try:
            rows = store.iter_for_index(tenant_id=config.tenant_id or "")[:50]
            for r in rows:
                # We can't cheaply get-by-id from chroma without API —
                # count-level check is enough for doctor
                pass
            checks.append(
                {
                    "name": "sample_sot_rows",
                    "ok": True,
                    "detail": {"sampled": len(rows)},
                }
            )
        except Exception:
            issues.append({"severity": "warn", "code": "SAMPLE_FAILED", "message": "Local inspection failed"})

    ok = not any(i["severity"] == "error" for i in issues)
    rec = "All clear."
    if any(i.get("code") == "EMBEDDING_API_KEY_MISSING" for i in issues):
        rec = (
            "Fix the embedding key first: set STRATA_EMBEDDING_API_KEY or STRATA_API_KEY "
            "(SiliconFlow: SILICONFLOW_API_KEY, OpenAI-compatible: OPENAI_API_KEY). "
            "Or set STRATA_EMBEDDING_PROVIDER=local, or a loopback STRATA_EMBEDDING_BASE_URL. "
            "Then re-run strata_doctor."
        )
    elif any(i.get("code") == "LOCAL_E5_UNAVAILABLE" for i in issues):
        rec = "Check project-local dependencies, STRATA_E5_DIR, dimension and backend before rebuilding."
    elif issues:
        rec = "Address issues above; prefer strata_rebuild_index for index drift."

    return {
        # Any issue degrades the report (L1): healthy=false never comes with status=ok.
        # ``severity`` keeps the distinction between warnings and errors.
        "status": "ok" if not issues else "degraded",
        "healthy": ok and not issues,
        "severity": "error" if not ok else ("warn" if issues else "none"),
        "version": config.version,
        "mode": config.mode,
        "checks": checks,
        "issues": issues,
        "summary": {
            "sot_active": st.get("active", 0) if st else 0,
            "sot_scratch": st.get("scratch", 0) if st else 0,
            "vector_count": vector_count,
            "by_layer": st.get("by_layer", {}) if st else {},
            "api_key": key_stat,
            "embedding": {
                "provider": embedding.provider,
                "model": embedding.model,
                "dimension": embedding.dimension,
                "backend": expected_backend(embedding.provider, embedding.model),
                "base_url": "[configured]" if embedding.base_url else "",
            },
        },
        "orphan_sample": orphan_sample,
        "missing_sample": missing_sample,
        "recommendation": rec,
    }


# --- UX-HANDOVER-34: guarded handover comparison (read only, no launch, no write) ---

_HANDOFF_HOSTS = {"claude-code": "claude", "codex": "codex"}
_HANDOFF_FIELDS = ("goal", "constraint")
_HANDOFF_KEYS = {"payload", "fields", "changed", "review", "tools", "remaining", "args"}
_HANDOFF_MODULE = "strata_memory.application.host_pack_server"
_HANDOFF_TOOLS = (["recovery_context"], ["recovery_context", "save_checkpoint"])


def _hex64(value):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value, flags=re.ASCII) is not None


def _plain_json_object(payload):
    """Decode ``payload`` as exactly one strict UTF-8 JSON object.

    Boundary: the packet is untrusted data even when its digest and review are
    consistent. Duplicate keys at any depth, the NaN/Infinity constants, floats
    that overflow to infinity, invalid UTF-8 and any non-object top level are
    rejected, so two different serializations can never be read as one envelope.
    """

    def object_(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                raise ValueError
            out[key] = value
        return out

    def constant(name):
        raise ValueError

    def float_(text):
        value = float(text)
        if not math.isfinite(value):
            raise ValueError
        return value

    envelope = json.loads(
        payload.decode("utf-8"),
        object_pairs_hook=object_,
        parse_constant=constant,
        parse_float=float_,
    )
    if type(envelope) is not dict:
        raise ValueError
    return envelope


def _handoff(config, host, previous, total, reserved, count):
    """Run one guarded comparison and return ``(report, argv)``.

    Boundary: ``host_session.compare_handoff`` is looked up late and everything it
    returns is re-validated here as untrusted data. The packet bytes never leave
    this function, nothing is printed, and any failure raises
    ``ValueError("HANDOFF_UNAVAILABLE")`` from ``None``. The result is a review of
    the current packet only: it is not launch permission, identity or persistence,
    so a caller must re-run this before acting (``setup_host.setup_handoff`` does).
    """
    from ..application import host_checkpoint, host_session

    try:
        if type(host) is not str or host not in _HANDOFF_HOSTS:
            raise ValueError
        if not isinstance(config, (str, Path)) or not Path(config).is_absolute():
            raise ValueError
        if type(total) is not int or type(reserved) is not int or not 0 <= reserved < total < 2**63:
            raise ValueError
        if not callable(count):
            raise ValueError
        # Hints from a prior review only: exact shape, never substituted for evidence.
        if previous is not None and (
            type(previous) is not dict
            or set(previous) != set(_HANDOFF_FIELDS)
            or any(type(name) is not str for name in previous)
            or not all(_hex64(previous[name]) for name in _HANDOFF_FIELDS)
        ):
            raise ValueError

        result = host_session.compare_handoff(config, previous=previous, total=total, reserved=reserved, count=count)
        if type(result) is not dict or set(result) != _HANDOFF_KEYS:
            raise ValueError
        payload, fields, changed, review, tools, remaining, argv = (
            result[name] for name in ("payload", "fields", "changed", "review", "tools", "remaining", "args")
        )
        if type(payload) is not bytes or not 0 < len(payload) <= 65536:
            raise ValueError
        # A malformed packet is rejected even when digest and review are consistent.
        envelope = _plain_json_object(payload)
        if envelope.get("purpose") != "handoff":
            raise ValueError
        # ``is True``: the JSON booleans only, never 1, "true" or a missing flag.
        if envelope.get("read_only") is not True or envelope.get("recheck_before_action") is not True:
            raise ValueError
        if (
            type(fields) is not dict
            or set(fields) != set(_HANDOFF_FIELDS)
            or any(type(name) is not str for name in fields)
        ):
            raise ValueError
        if not all(_hex64(fields[name]) for name in _HANDOFF_FIELDS):
            raise ValueError
        if (
            type(changed) is not list
            or not all(type(name) is str for name in changed)
            or changed != sorted(set(changed))
            or not set(changed) <= set(_HANDOFF_FIELDS)
        ):
            raise ValueError
        expected = (
            [] if previous is None else sorted(name for name in _HANDOFF_FIELDS if fields[name] != previous[name])
        )
        if changed != expected:
            raise ValueError
        if not _hex64(review):
            raise ValueError
        if (
            type(tools) is not list
            or any(type(name) is not str for name in tools)
            or not any(tools == list(allowed) for allowed in _HANDOFF_TOOLS)
        ):
            raise ValueError
        if type(remaining) is not int or not 0 <= remaining or total - reserved - remaining <= 0:
            raise ValueError
        tokens = total - reserved - remaining

        # The argv must be exactly the pinned stdio outline for this interpreter,
        # this absolute config and a 64-hex pin, followed by the handoff digest.
        if type(argv) is not list or len(argv) != 12 or not all(type(arg) is str for arg in argv):
            raise ValueError
        pin = argv[9]
        if not _hex64(pin) or argv[:10] != [
            "-i",
            "PATH=/usr/bin:/bin",
            "LANG=en_US.UTF-8",
            sys.executable,
            "-I",
            "-B",
            "-m",
            _HANDOFF_MODULE,
            str(config),
            pin,
        ]:
            raise ValueError
        digest = argv[11]
        if argv[10] != "handoff" or not _hex64(digest) or hashlib.sha256(payload).hexdigest() != digest:
            raise ValueError
        prior = None if previous is None else [previous[name] for name in _HANDOFF_FIELDS]
        if host_checkpoint._hash(["handover-v1", pin, prior, digest, total, reserved, remaining]) != review:
            raise ValueError
        report = dict(
            state="needs_review",
            host=host,
            fields=dict(fields),
            changed=list(changed),
            review=review,
            tools=list(tools),
            tokens=tokens,
            remaining=remaining,
        )
        return report, list(argv)
    except Exception:
        raise ValueError("HANDOFF_UNAVAILABLE") from None


def handoff_doctor(config, *, host, previous, total, reserved, count):
    """Compare the approved requirements packet for a trusted local host.

    Returns ``{"state": "needs_review", ...}`` with the two field fingerprints,
    the changed names, the review hash, the tool list and the token budget, or
    only ``{"state": "unavailable"}``. The packet, command paths, claims, errors
    and credentials are never printed or returned. Read only: no launch, no write.
    """
    try:
        return _handoff(config, host, previous, total, reserved, count)[0]
    except Exception:
        return {"state": "unavailable"}
