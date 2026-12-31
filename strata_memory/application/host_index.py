"""Checkpoint-bound change baselines. Private host only, no source text."""

import json
import sqlite3

from .host_checkpoint import _hash
from .host_python import version
from .project_view import _catalog, capture_baseline


def _structure(catalog, paths):
    sources, graph = _catalog(catalog, paths)
    return _hash([catalog["module"], sorted(sources.items()), sorted(graph.items()), *version(catalog)])


def capture(config, snapshot, *, local=None):
    if not config.get("track"):
        return None
    catalog = config["catalog"]
    paths = tuple(config["paths"])
    baseline = capture_baseline(
        root=config["root"],
        scope=tuple(config["scope"]),
        paths=paths,
        revision=config["revision"],
        policy=config["policy"],
        deletion=config["deletion"],
        epoch=config["epoch"],
        catalog=catalog,
        _local=local,
    )
    if (baseline["head"], baseline["snapshot"]) != (snapshot[0], snapshot[2]):
        raise ValueError("RECHECK")
    pair = _structure(catalog, paths), baseline
    if "forward" in catalog and "previous_index_pin" in config:
        return (*pair, config["previous_index_pin"])
    return pair


def store_index(db, stream, seq, event_digest, index, *, replay):
    if not db.in_transaction:
        raise ValueError("NO_TRANSACTION")
    structure, baseline = index[:2]
    payload = json.dumps(baseline, separators=(",", ":"), sort_keys=True)
    if len(payload) > 262144:
        raise ValueError("INDEX_LIMIT")
    digest = _hash([stream, seq, event_digest, structure, payload])
    if replay:
        existing = db.execute(
            "SELECT digest,payload FROM checkpoint_index_v1 WHERE stream=? AND seq=?", (stream, seq)
        ).fetchone()
        if existing != (digest, payload):
            raise ValueError("INDEX_CONFLICT")
        return
    db.execute("""CREATE TABLE IF NOT EXISTS checkpoint_index_v1(
        stream TEXT NOT NULL, seq INTEGER NOT NULL, digest TEXT NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY(stream,seq))""")
    db.execute("INSERT INTO checkpoint_index_v1 VALUES(?,?,?,?)", (stream, seq, digest, payload))
    # The immediately preceding snapshot is needed to replay a confirmation.
    oldest = seq - 1
    # Post-save reconciliation still needs the original grant until activation.
    if len(index) > 4:
        raise ValueError("INDEX_LIMIT")
    for pin in index[2:]:
        oldest -= 1
        prior = db.execute(
            "SELECT digest FROM checkpoint_index_v1 WHERE stream=? AND seq=?", (stream, oldest)
        ).fetchone()
        if prior != (pin,):
            raise ValueError("INDEX_MISMATCH")
    db.execute("DELETE FROM checkpoint_index_v1 WHERE stream=? AND seq<?", (stream, oldest))


def load_index(db, stream, seq, catalog, paths):
    if "transition" in catalog:
        prior = catalog["transition"]
        if type(prior) is not dict or type(prior.get("sources")) is not dict:
            raise ValueError("INVALID_TRANSITION")
        paths = tuple(prior["sources"].values())
        catalog = dict(prior, module=catalog["module"])
    structure = _structure(catalog, paths)
    try:
        row = db.execute(
            """SELECT i.digest,i.payload,e.digest,e.body FROM checkpoint_index_v1 i
            JOIN host_events_v1 e ON i.stream=e.stream AND i.seq=e.seq
            WHERE i.stream=? AND i.seq=? AND length(i.payload)<=262144""",
            (stream, seq),
        ).fetchone()
    except sqlite3.Error:
        raise ValueError("INDEX_UNAVAILABLE") from None
    if row is None:
        raise ValueError("INDEX_UNAVAILABLE")
    digest, payload, event_digest, body = row
    if digest != _hash([stream, seq, event_digest, structure, payload]):
        raise ValueError("INDEX_MISMATCH")
    baseline = json.loads(payload)
    saved = json.loads(body)[0]
    if (baseline["head"], baseline["snapshot"]) != (saved[0], saved[2]):
        raise ValueError("INDEX_MISMATCH")
    return digest, baseline


def previous_change(db, stream, config):
    """Compare only adjacent saved snapshots under explicit, unchanged visibility."""
    from .project_view import _compare, _retest

    seq = config["upper"]
    catalog = config["catalog"]
    paths = tuple(config["paths"])
    if config["role"] not in ("read", "continue") or seq < 2 or config.get("track") is not True:
        raise ValueError("INVALID_HISTORY")
    pin, prior = load_index(db, stream, seq - 1, catalog, paths)
    current, now = load_index(db, stream, seq, catalog, paths)
    if pin != config["previous_index_pin"] or current != config["index_pin"]:
        raise ValueError("INDEX_MISMATCH")
    _, graph = _catalog(catalog, paths)
    forward = None
    if "forward" in catalog:
        from .host_forward import prove

        forward = prove(config["root"], catalog, prior, now)
    _, changes, _ = _compare(catalog, prior, now, graph, forward=forward)
    report = dict(from_sequence=seq - 1, to_sequence=seq, changes=changes)
    if "test_sources" in catalog:
        report["retest"] = _retest(catalog, config["actions"], changes)
    return report
