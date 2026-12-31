import hashlib
import json
import sqlite3
import sys
from contextlib import closing

import pytest

from strata_memory import cli
from strata_memory.config import Config, save_config, truth_db_path
from strata_memory.storage.sqlite_vectors import SqliteVectorStore
from strata_memory.storage.truth_store import TruthStore


def signature(root):
    return {
        str(p.relative_to(root)): (
            p.stat().st_mtime_ns,
            hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None,
        )
        for p in root.rglob("*")
    }


@pytest.fixture
def palace(tmp_path, monkeypatch):
    root = tmp_path / "palace"
    monkeypatch.setenv("STRATA_PALACE", str(root))
    monkeypatch.setenv("STRATA_EMBEDDING_PROVIDER", "local")
    return root


def init(root):
    save_config(Config(palace_path=str(root)))
    store = TruthStore(truth_db_path(root))
    with store._conn() as db:
        db.execute(
            "INSERT INTO audit_log(action,agent_id,target,summary,created_at) "
            "VALUES ('recall_context','local','test','q=old hits=1','now')"
        )
    return store


def call(name, capsys, *flags):
    argv = sys.argv
    try:
        sys.argv = ["strata-memory-mcp", name, *flags]
        try:
            getattr(cli, "cmd_" + name)()
        except SystemExit as e:
            assert e.code == 1 and name != "doctor"
        return json.loads(capsys.readouterr().out)
    finally:
        sys.argv = argv


@pytest.mark.parametrize("action", ["doctor", "stats", "digest"])
def test_missing(palace, capsys, action):
    report = call(action, capsys)
    assert not palace.exists()
    assert report["healthy"] is False and report["issues"][0]["code"] == "NOT_INITIALIZED"


@pytest.mark.parametrize("action", ["doctor", "stats", "digest"])
def test_quiet(palace, capsys, action):
    init(palace)
    vec = SqliteVectorStore(palace / "l2_vector")
    vec._db.close()
    before = signature(palace)
    report = call(action, capsys)
    assert signature(palace) == before
    if action == "digest":
        assert report["dry_run"] is True
    elif action == "stats":
        assert report["truth_store"]["active"] == 0
    else:
        assert any(row["name"] == "truth_store" and row["ok"] for row in report["checks"])


def test_live_wal(palace, capsys):
    init(palace)
    with closing(sqlite3.connect(truth_db_path(palace))) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("INSERT INTO trajectory(tool_name,result_status,created_at) VALUES ('approved','ok','now')")
        db.commit()
        before = signature(palace)
        report = call("stats", capsys)
        assert signature(palace) == before
        assert "approved" in str(report)


def test_drift(palace, capsys, monkeypatch):
    from strata_memory.ops import stats

    init(palace)
    original = stats.strata_stats

    def change(**kwargs):
        report = original(**kwargs)
        config = palace / "config.json"
        config.write_bytes(config.read_bytes() + b" ")
        return report

    monkeypatch.setattr(stats, "strata_stats", change)
    report = call("stats", capsys)
    assert report["issues"][0]["code"] == "INSPECTION_CHANGED" and "truth_store" not in report


def test_symlink(palace, capsys):
    init(palace)
    outside = palace.parent / "other"
    truth_db_path(palace).rename(outside)
    truth_db_path(palace).symlink_to(outside)
    before = signature(palace.parent)
    assert call("stats", capsys)["issues"][0]["code"] == "INSPECTION_UNAVAILABLE"
    assert signature(palace.parent) == before


def test_redaction(palace, capsys, monkeypatch, caplog):
    init(palace)
    monkeypatch.setenv("STRATA_EMBEDDING_PROVIDER", "siliconflow")
    monkeypatch.setenv("STRATA_EMBEDDING_API_KEY", "sk-PRIVATE_SENTINEL_00000000000")
    monkeypatch.setenv("STRATA_EMBEDDING_BASE_URL", "https://example.invalid/v1?key=PRIVATE_SENTINEL")
    caplog.set_level("INFO")
    report = call("doctor", capsys)
    assert report["summary"]["api_key"]["prefix"] == ""
    assert "PRIVATE_SENTINEL" not in str(report) + caplog.text
    assert report["vector_store_present"] is False
    assert not (palace / "l2_vector").exists()


def test_apply_flags(palace, capsys, monkeypatch):
    init(palace)
    before = signature(palace)
    for flags in (["--dry-run", "--apply"], ["--apply", "--apply"], ["--apply", "--unknown"]):
        monkeypatch.setattr(sys, "argv", ["strata-memory-mcp", "digest", *flags])
        with pytest.raises(SystemExit) as exc:
            cli.cmd_digest()
        assert exc.value.code == 2
    assert call("digest", capsys, "--dry-run")["dry_run"]
    assert signature(palace) == before
    assert not call("digest", capsys, "--apply")["dry_run"]
    assert signature(palace) != before


def test_wal_vector(palace, capsys):
    init(palace)
    vec = SqliteVectorStore(palace / "l2_vector")
    try:
        vec._db.execute("PRAGMA wal_autocheckpoint=0")
        vec._db.execute("INSERT INTO vectors VALUES('id','doc','{}',?,1)", (bytes(4),))
        vec._db.commit()
        before = signature(palace)
        report = call("stats", capsys)
        assert report["vector_count"] == 1
        assert signature(palace) == before
    finally:
        vec.close()


# --- UX-INIT-38: cli.cmd_init (interactive, no key prompt, exclusive first publish) ---


class _UnexpectedPrompt(BaseException):
    """Raised by a prompt that must never appear; bypasses cmd_init's ``except Exception``."""


@pytest.fixture
def init_input(monkeypatch):
    """Feed scripted answers to ``input``; any extra prompt (e.g. a key prompt) fails the run."""

    def install(answers, forbid=False):
        import builtins

        queue = list(answers)

        def fake_input(prompt=""):
            if forbid:
                raise _UnexpectedPrompt(prompt)
            assert queue, "unexpected prompt: " + prompt
            return queue.pop(0)

        monkeypatch.setattr(builtins, "input", fake_input)
        return queue

    return install


@pytest.fixture
def init_create(monkeypatch):
    """Fake config.create_config (the SOLO stand-in for the not-yet-merged exclusive create API)."""

    def install(*, fail=None, before_publish=None):
        import os
        from pathlib import Path

        from strata_memory import config as config_module

        calls = []

        def create_config(cfg):
            calls.append(cfg)
            if before_publish is not None:
                before_publish(Path(cfg.palace_path))
            if fail is not None:
                raise fail
            target = Path(cfg.palace_path) / "config.json"
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(cfg.model_dump(exclude={"palace_path"}), stream)
            return None

        monkeypatch.setattr(config_module, "create_config", create_config, raising=False)
        return calls

    return install


@pytest.fixture
def run_init(capsys):
    def run():
        code = 0
        try:
            cli.cmd_init()
        except SystemExit as exc:
            code = exc.code
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    return run


def _published_config(root):
    return json.loads((root / "config.json").read_text())


def _lstat_snapshot(root):
    """Like ``signature`` but never follows links, so broken links are captured too."""
    import os

    return {
        str(p.relative_to(root)): (
            os.lstat(p).st_mode,
            os.lstat(p).st_mtime_ns,
            hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() and not p.is_symlink() else None,
            os.readlink(p) if p.is_symlink() else None,
        )
        for p in root.rglob("*")
    }


def test_init_publishes_without_key_and_refuses_replay(palace, monkeypatch, init_input, init_create, run_init):
    import os

    from strata_memory import __version__
    from strata_memory.config import load_config

    monkeypatch.setenv("STRATA_API_KEY", "sk-ENV_SENTINEL_0000000000000000")
    monkeypatch.setenv("STRATA_EMBEDDING_API_KEY", "sk-EMBED_SENTINEL_00000000000000")
    init_create()
    leftover = init_input(["personal"])
    code, out, err = run_init()
    assert code == 0 and leftover == [] and "SENTINEL" not in out + err
    report = json.loads(out[out.index("{") :])
    assert report == {
        "status": "ok",
        "version": __version__,
        "palace": str(palace),
        "truth_db": str(truth_db_path(palace)),
        "mode": "personal",
    }
    assert truth_db_path(palace).is_file()
    data = _published_config(palace)
    assert data["mode"] == "personal" and data["tenant_id"] == ""
    assert data["embedding"].get("api_key", "") == "" and "api_key_prefix" not in data["embedding"]
    assert "SENTINEL" not in json.dumps(data)
    assert os.environ["STRATA_API_KEY"] == "sk-ENV_SENTINEL_0000000000000000"
    assert os.environ["STRATA_EMBEDDING_API_KEY"] == "sk-EMBED_SENTINEL_00000000000000"
    # Prior binary compatibility: the same JSON loads; the key comes from the environment only.
    loaded = load_config(str(palace))
    assert loaded.mode == "personal"
    assert loaded.embedding.api_key == "sk-EMBED_SENTINEL_00000000000000"
    before = signature(palace)
    init_input([], forbid=True)
    code, out, err = run_init()
    assert code not in (0, None) and err.strip() and "SENTINEL" not in out + err and '"status"' not in out
    assert signature(palace) == before


def test_init_company_path(palace, init_input, init_create, run_init):
    calls = init_create()
    leftover = init_input(["  company ", " acme "])
    code, out, err = run_init()
    assert code == 0 and leftover == []
    assert json.loads(out[out.index("{") :])["mode"] == "company"
    data = _published_config(palace)
    assert data["mode"] == "company" and data["tenant_id"] == "acme"
    assert data["cbt"] == {**data["cbt"], "enabled": False, "mode": "off"}
    assert data["audit"]["enabled"] is True and data["audit"]["log_to_db"] is True
    assert calls[0].palace_path == str(palace) and calls[0].embedding.api_key == ""


def test_init_blank_mode_defaults_to_personal(palace, init_input, init_create, run_init):
    init_create()
    leftover = init_input(["", "  "])
    code, out, err = run_init()
    assert code == 0 and leftover == ["  "]
    assert _published_config(palace)["mode"] == "personal"


@pytest.mark.parametrize(
    "answers",
    [["bogus"], ["Personal"], ["PERSONAL", "x"], ["company"], ["company", "   "], ["company", "\t"]],
)
def test_init_invalid_input_creates_nothing(palace, tmp_path, monkeypatch, init_input, init_create, run_init, answers):
    calls = init_create()
    init_input(answers)
    before = signature(tmp_path)
    code, out, err = run_init()
    assert code not in (0, None) and err.strip() and '"status"' not in out
    assert calls == [] and signature(tmp_path) == before and not palace.exists()


@pytest.mark.parametrize(
    "kind",
    [
        "config",
        "truth_db",
        "broken_config_link",
        "broken_truth_link",
        "legacy_markdown",
        "partial_truth_dir",
        "stray_file",
    ],
)
def test_init_refuses_existing_store_before_prompts(palace, tmp_path, init_input, run_init, kind):
    outside = tmp_path / "outside"
    outside.mkdir()
    if kind == "config":
        save_config(Config(palace_path=str(palace)))
    elif kind == "truth_db":
        palace.mkdir()
        palace.joinpath("truth").mkdir()
        truth_db_path(palace).write_bytes(b"SQLite format 3\x00old")
    elif kind == "broken_config_link":
        palace.mkdir()
        (palace / "config.json").symlink_to(outside / "missing.json")
    elif kind == "broken_truth_link":
        palace.joinpath("truth").mkdir(parents=True)
        truth_db_path(palace).symlink_to(outside / "missing.db")
    elif kind == "legacy_markdown":
        palace.joinpath("wings").mkdir(parents=True)
        (palace / "wings" / "l0.md").write_text("# legacy\n")
    elif kind == "partial_truth_dir":
        palace.joinpath("truth").mkdir(parents=True)
    else:
        palace.mkdir()
        (palace / "notes.txt").write_text("user data\n")
    before = _lstat_snapshot(tmp_path)
    init_input([], forbid=True)
    code, out, err = run_init()
    assert code not in (0, None) and err.strip() and '"status"' not in out
    assert _lstat_snapshot(tmp_path) == before


@pytest.mark.parametrize("kind", ["symlink_dir", "broken_symlink", "file"])
def test_init_refuses_link_or_non_directory_palace(palace, tmp_path, init_input, run_init, kind):
    outside = tmp_path / "outside"
    outside.mkdir()
    if kind == "symlink_dir":
        palace.symlink_to(outside, target_is_directory=True)
    elif kind == "broken_symlink":
        palace.symlink_to(tmp_path / "nowhere")
    else:
        palace.write_text("not a directory\n")
    before = _lstat_snapshot(tmp_path)
    init_input([], forbid=True)
    code, out, err = run_init()
    assert code not in (0, None) and err.strip() and '"status"' not in out
    assert _lstat_snapshot(tmp_path) == before


def test_init_accepts_missing_or_empty_directory(palace, monkeypatch, init_input, init_create, run_init):
    init_create()
    init_input(["personal"])
    code, _, _ = run_init()
    assert code == 0 and (palace / "config.json").is_file()
    empty = palace.parent / "empty-palace"
    empty.mkdir()
    monkeypatch.setenv("STRATA_PALACE", str(empty))
    init_create()
    init_input(["personal"])
    code, out, err = run_init()
    assert code == 0 and (empty / "config.json").is_file() and truth_db_path(empty).is_file()
    assert json.loads(out[out.index("{") :])["palace"] == str(empty)


def test_init_uses_expanduser_default(monkeypatch, tmp_path, init_input, init_create, run_init):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    calls = init_create()
    monkeypatch.delenv("STRATA_PALACE", raising=False)
    init_input(["personal"])
    code, out, _ = run_init()
    assert code == 0 and calls[0].palace_path == str(home / ".strata" / "palace")
    assert json.loads(out[out.index("{") :])["palace"] == str(home / ".strata" / "palace")
    monkeypatch.setenv("STRATA_PALACE", "~/tilde-palace")
    init_create()
    init_input(["personal"])
    code, out, _ = run_init()
    assert code == 0 and (home / "tilde-palace" / "config.json").is_file()


def test_init_missing_create_config_api_fails_safely(palace, monkeypatch, init_input, run_init):
    from strata_memory import config as config_module

    monkeypatch.delattr(config_module, "create_config", raising=False)
    init_input(["personal"])
    code, out, err = run_init()
    assert code not in (0, None) and err.strip() and '"status"' not in out
    assert not (palace / "config.json").exists() and not truth_db_path(palace).exists()
    assert not (palace / "truth").exists()


def test_init_concurrent_loser_never_initializes_store(palace, init_input, init_create, run_init):
    winner = palace.parent / "winner"

    def other_process_wins(root):
        # The other initializer publishes between preflight and our exclusive create.
        root.joinpath("config.json").write_text('{"mode": "company", "tenant_id": "them"}')
        winner.mkdir()

    calls = init_create(fail=FileExistsError("config.json"), before_publish=other_process_wins)
    init_input(["personal"])
    code, out, err = run_init()
    assert code not in (0, None) and err.strip() and '"status"' not in out
    assert len(calls) == 1 and winner.is_dir()
    assert (palace / "config.json").read_text() == '{"mode": "company", "tenant_id": "them"}'
    assert sorted(p.name for p in palace.iterdir()) == ["config.json"]
    assert not truth_db_path(palace).exists()


def test_init_keeps_published_state_when_later_init_fails(palace, monkeypatch, init_input, init_create, run_init):
    from strata_memory.storage import truth_store

    init_create()
    init_input(["company", "acme"])

    def broken_store(*args, **kwargs):
        raise RuntimeError("SECRET_STORE_DETAIL_SENTINEL")

    monkeypatch.setattr(truth_store, "TruthStore", broken_store)
    code, out, err = run_init()
    assert code not in (0, None) and err.strip() and '"status"' not in out
    assert "SENTINEL" not in out + err and str(palace) not in err
    assert _published_config(palace)["tenant_id"] == "acme"
    for name in ("truth", "wings", "system"):
        assert (palace / name).is_dir()


def test_init_path_error_leaves_user_data_untouched(tmp_path, monkeypatch, init_input, init_create, run_init):
    blocker = tmp_path / "blocker"
    blocker.write_text("user original\n")
    monkeypatch.setenv("STRATA_PALACE", str(blocker / "palace"))
    calls = init_create()
    init_input(["personal"])
    code, out, err = run_init()
    assert code not in (0, None) and err.strip() and '"status"' not in out and "SENTINEL" not in out + err
    assert calls == [] and blocker.read_text() == "user original\n"


# --- JOIN-38: real cmd_init + real config.create_config, no product mocks ---


def test_join38_private_init(palace, monkeypatch, capsys):
    """Real cmd_init against the real exclusive create_config: private config, no key prompt."""
    import builtins
    import os
    import stat

    from strata_memory.config import load_config

    secret = "sk-JOIN38_SENTINEL_9f3c1a7e5b2d"
    monkeypatch.setenv("STRATA_EMBEDDING_API_KEY", secret)
    monkeypatch.setenv("STRATA_EMBEDDING_PROVIDER", "siliconflow")
    env_before = dict(os.environ)

    # Simulate stdin only: one blank answer selects the personal default.
    answers = [""]
    prompts = []

    def fake_input(prompt=""):
        prompts.append(prompt)
        return answers.pop(0)

    monkeypatch.setattr(builtins, "input", fake_input)

    def run_init():
        code = 0
        try:
            cli.cmd_init()
        except SystemExit as exc:
            code = exc.code
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    code, out, err = run_init()
    assert code == 0

    # No key prompt ever appeared; only the mode prompt was asked and answered.
    assert prompts == ["Mode [personal/company] (default: personal): "] and answers == []

    # Private config on disk: regular 0600 file, no key fragment, no prefix.
    config_path = palace / "config.json"
    assert config_path.is_file() and not config_path.is_symlink()
    assert stat.S_IMODE(config_path.lstat().st_mode) == 0o600
    raw = config_path.read_text(encoding="utf-8")
    data = json.loads(raw)
    assert "JOIN38_SENTINEL" not in raw and "api_key_prefix" not in raw
    assert data["embedding"]["api_key"] == "" and "api_key_prefix" not in data["embedding"]
    assert data["mode"] == "personal" and data["tenant_id"] == ""
    assert truth_db_path(palace).is_file()
    assert not [p for p in palace.iterdir() if p.name.startswith(".config.")]

    # Init never mutated the environment and never echoed the secret.
    assert dict(os.environ) == env_before
    assert "JOIN38_SENTINEL" not in out + err
    report = json.loads(out[out.index("{") :])
    assert report["status"] == "ok" and report["mode"] == "personal" and report["palace"] == str(palace)

    # Local read-only doctor inspects the real store without changing it.
    before = signature(palace)
    argv = sys.argv
    try:
        sys.argv = ["strata-memory-mcp", "doctor"]
        cli.cmd_doctor()
    finally:
        sys.argv = argv
    doctor = json.loads(capsys.readouterr().out)
    assert any(row["name"] == "truth_store" and row["ok"] for row in doctor["checks"])
    assert signature(palace) == before

    # A duplicate init is refused before any prompt and changes nothing.
    def forbidden_input(prompt=""):
        raise AssertionError("unexpected prompt: " + prompt)

    monkeypatch.setattr(builtins, "input", forbidden_input)
    code, out, err = run_init()
    assert code not in (0, None) and err.strip() and '"status"' not in out
    assert "JOIN38_SENTINEL" not in out + err
    assert signature(palace) == before

    # Legacy loader still reads the same JSON; the key comes only from the environment.
    loaded = load_config(str(palace))
    assert loaded.mode == "personal" and loaded.embedding.api_key == secret
