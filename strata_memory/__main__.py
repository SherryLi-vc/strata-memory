"""Entry point for the ``strata-memory-mcp`` command.

No arguments starts the MCP server. ``setup``, ``export``, ``--help``, and the
other subcommands go to the CLI. The PyPI distribution name is
``strata-memory-mcp``. ``uvx strata-memory`` is a different package.
"""

import asyncio
import sys

from .cli import main as cli_main

_CLI_COMMANDS = {
    "init",
    "doctor",
    "stats",
    "digest",
    "consolidate",
    "duplicates",
    "value",
    "project",
    "migrate",
    "serve",
    "setup",
    "context",
    "handoff",
    "ingest",
    "export",
    "help",
    "--help",
    "-h",
}


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in _CLI_COMMANDS:
        cli_main()
        return
    from .server import run

    asyncio.run(run())


if __name__ == "__main__":
    main()
