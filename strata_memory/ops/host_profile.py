"""Personal hash profiles for Claude Code (JSON) and Codex (TOML)."""

import json

_ERR = "HASH_HOST_UNAVAILABLE"
_FORMAT = {"claude-code": "json", "codex": "toml"}
_MODULE = "strata_memory.ops.hash_host"


def _fail():
    raise ValueError(_ERR) from None


def _host(host):
    if type(host) is not str or host not in _FORMAT:
        _fail()
    return host


def _path(value):
    if type(value) is not str or "$" in value or not value.startswith("/"):
        _fail()
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        _fail()
    if any(not ch.isprintable() for ch in value):
        _fail()
    # Lexical canonical form: no empty, "." or ".." components after the root.
    if any(part in ("", ".", "..") for part in value.split("/")[1:]):
        _fail()
    return value


def _dump(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def render_hash(host, *, executable, palace):
    host = _host(host)
    executable = _path(executable)
    palace = _path(palace)
    args = ["-I", "-m", _MODULE, palace]
    if host == "claude-code":
        body = {"mcpServers": {"strata-memory": {"command": executable, "args": args}}}
        return _dump(body)
    return "[mcp_servers.strata-memory]\ncommand = " + _dump(executable) + "\nargs = " + _dump(args)


def capabilities(host):
    host = _host(host)
    return {
        "schema": "personal-hash/1",
        "host": host,
        "format": _FORMAT[host],
        "transport": "stdio",
        "profile": "personal",
        "backend": "hashing",
        "semantic": False,
        "model_calls": False,
        "automatic_setup": False,
        "per_action_interception": False,
        "requires": ["installed_package", "private_palace", "posix"],
    }
