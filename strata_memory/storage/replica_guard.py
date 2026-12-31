"""Opt-in, durable write fence for the local source-loss controller."""

import asyncio
import os
import re
import threading
from contextlib import contextmanager
from contextvars import ContextVar

_CURRENT = ContextVar("replica_writer", default=None)
_TABLES = ("memories", "memory_annotations", "project_identity", "idempotency_ledger", "memory_tombstones")


def definitions(series):
    if not re.fullmatch("[0-9a-f]{32}", series):
        raise ValueError
    for table in _TABLES:
        for op in ("INSERT", "UPDATE", "DELETE"):
            name = f"strata_guard_{table}_{op}"
            yield (
                name,
                (
                    f"CREATE TRIGGER {name} BEFORE {op} ON {table} "
                    f"WHEN strata_replica_writer('{series}') IS NOT 1 "
                    "BEGIN SELECT RAISE(ABORT,'PROTECTED_WRITE_REQUIRED'); END"
                ),
            )


def _owner():
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    return os.getpid(), threading.get_ident(), task


@contextmanager
def permit(path, series):
    if _CURRENT.get() is not None:
        raise RuntimeError("NESTED_PROTECTION")
    owner = _owner()
    active = True

    def allowed(db_path, expected):
        return active and owner == _owner() and series == expected and db_path == path

    marker = _CURRENT.set(allowed)
    try:
        yield
    finally:
        # Copied contexts and previously opened connections cannot retain the grant.
        active = False
        _CURRENT.reset(marker)


def attach(conn, path):
    current = _CURRENT.get()
    if current is not None:
        conn.create_function("strata_replica_writer", 1, lambda series: int(current(path, series)))
