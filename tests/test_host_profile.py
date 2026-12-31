import json
import unittest

try:
    import tomllib
except ImportError:
    tomllib = None

from strata_memory.ops.host_profile import capabilities, render_hash

EXE = "/usr/bin/python3"
PAL = "/var/palace/root"
ARGV = ["-I", "-m", "strata_memory.ops.hash_host"]


def _loads_codex(text):
    dec = json.JSONDecoder()
    head = "[mcp_servers.strata-memory]\ncommand = "
    if not text.startswith(head) or text.endswith("\n"):
        raise AssertionError(text)
    cmd, index = dec.raw_decode(text, len(head))
    mid = "\nargs = "
    if text[index : index + len(mid)] != mid:
        raise AssertionError(text[index:])
    args, end = dec.raw_decode(text, index + len(mid))
    if end != len(text):
        raise AssertionError(text[end:])
    return cmd, args


class HostProfileTests(unittest.TestCase):
    def _err(self, fn):
        with self.assertRaises(ValueError) as caught:
            fn()
        self.assertEqual(caught.exception.args, ("HASH_HOST_UNAVAILABLE",))
        self.assertIsNone(caught.exception.__cause__)

    def test_argv_roundtrip_both_hosts(self):
        claude = render_hash("claude-code", executable=EXE, palace=PAL)
        self.assertFalse(claude.endswith("\n"))
        block = json.loads(claude)["mcpServers"]["strata-memory"]
        self.assertEqual(list(block), ["command", "args"])
        self.assertEqual(block["command"], EXE)
        self.assertEqual(block["args"], ARGV + [PAL])
        codex = render_hash("codex", executable=EXE, palace=PAL)
        self.assertEqual(_loads_codex(codex), (EXE, ARGV + [PAL]))
        if tomllib is not None:
            table = tomllib.loads(codex)["mcp_servers"]["strata-memory"]
            self.assertEqual(table["command"], EXE)
            self.assertEqual(list(table["args"]), ARGV + [PAL])
            self.assertEqual(set(table), {"command", "args"})

    def test_preserve_injection_and_non_bmp(self):
        exe = '/opt/My Tools/py"thon\\3'
        pal = "/p/pa lace/\u00e9/\U0001f600"
        for host in ("claude-code", "codex"):
            text = render_hash(host, executable=exe, palace=pal)
            self.assertIn("\U0001f600", text)
            self.assertNotIn("\\u", text)
            self.assertFalse(text.endswith("\n"))
            if host == "claude-code":
                block = json.loads(text)["mcpServers"]["strata-memory"]
                got = (block["command"], block["args"])
            else:
                got = _loads_codex(text)
                if tomllib is not None:
                    table = tomllib.loads(text)["mcp_servers"]["strata-memory"]
                    self.assertEqual(table["command"], exe)
                    self.assertEqual(table["args"][-1], pal)
            self.assertEqual(got, (exe, ARGV + [pal]))
        tricky = "/tmp/a;|b&c'quote"
        block = json.loads(render_hash("claude-code", executable=tricky, palace=PAL))
        self.assertEqual(block["mcpServers"]["strata-memory"]["command"], tricky)

    def test_reject_paths_types_and_hosts(self):
        bad_paths = (
            "/",
            "",
            "rel",
            "a/b",
            "/a/../b",
            "/a/./b",
            "/a//b",
            "//a",
            "/a/",
            "/.",
            "/..",
            "/a/..",
            "/a/.",
            "/tmp/$x",
            "/tmp/a$b",
            "/a\nb",
            "/a\tb",
            "/a\x00b",
            "/a\x7fb",
            "/\ud800",
            b"/usr/bin/python3",
            None,
            3,
            ["/" + "usr"],
        )
        for path in bad_paths:
            self._err(lambda path=path: render_hash("claude-code", executable=path, palace=PAL))
            self._err(lambda path=path: render_hash("codex", executable=EXE, palace=path))
        for host in (None, "", "Codex", "claude", "cursor", b"codex", 1, ["codex"]):
            self._err(lambda host=host: render_hash(host, executable=EXE, palace=PAL))
            self._err(lambda host=host: capabilities(host))

    def test_capabilities_are_fresh(self):
        shared = {
            "schema": "personal-hash/1",
            "transport": "stdio",
            "profile": "personal",
            "backend": "hashing",
            "semantic": False,
            "model_calls": False,
            "automatic_setup": False,
            "per_action_interception": False,
            "requires": ["installed_package", "private_palace", "posix"],
        }
        left = capabilities("claude-code")
        right = capabilities("codex")
        self.assertEqual(left["host"], "claude-code")
        self.assertEqual(right["host"], "codex")
        self.assertEqual(left["format"], "json")
        self.assertEqual(right["format"], "toml")
        for fresh in (left, right):
            for key, val in shared.items():
                self.assertEqual(fresh[key], val)
            self.assertIsInstance(fresh["requires"], list)
        left["requires"].append("x")
        left["semantic"] = True
        again = capabilities("claude-code")
        self.assertIsNot(again, left)
        self.assertIsNot(again["requires"], left["requires"])
        self.assertEqual(again["requires"], shared["requires"])
        self.assertIs(again["semantic"], False)

    def test_dot_names_and_no_env(self):
        exe = "/.hidden/bin/python3"
        pal = "/var/foo.bar/baz..qux"
        block = json.loads(render_hash("claude-code", executable=exe, palace=pal))
        body = block["mcpServers"]["strata-memory"]
        self.assertEqual(body["command"], exe)
        self.assertEqual(body["args"], ARGV + [pal])
        self.assertNotIn("env", body)
        self.assertNotIn("env", render_hash("codex", executable=EXE, palace=PAL))
