# Walk through a local engineering checkpoint

Run these commands from the development checkout after `uv sync --locked`. They use a new Git repository, synthetic code and a separate private state directory. No editor, coding agent, model or remote service is launched.

```bash
set -eu
demo="$(mktemp -d)"
demo="$(cd "$demo" && pwd -P)"
mkdir -m 700 "$demo/private"
git init -q "$demo/repo"
printf '%s\n' 'def sample(): pass' > "$demo/repo/main.py"
git -C "$demo/repo" add main.py
git -C "$demo/repo" -c core.hooksPath=/dev/null -c commit.gpgsign=false \
    -c user.name=Developer -c user.email=demo@example.invalid commit -qm seed
printf '%s\n' '# ongoing work' 'def sample(): pass' > "$demo/repo/main.py"
cli=.venv/bin/strata-memory-mcp
"$cli" handoff start --repo "$demo/repo" --state "$demo/private/one" \
    --project demo --task repair --source api=main.py --edit api \
    --completed begin --next implement --decision unverified
"$cli" handoff status --state "$demo/private/one"
```

The two invocations use separate processes. Check that the session path returned by `status` matches the path from `start`. The expected state is `not_started`. It means the baseline is on disk and the editor has not run. The Git working tree still contains the edit. Do not share private state or command output.

## Continuing work

Use `handoff changes --help` to review source changes and `handoff resume --help` to see local lookup options. A host-specific preview needs an authorized workspace and local token-meter inputs. Inspect the selected checkout and review the checkpoint before approving any transfer. Source labels limit the context selected for a packet. They do not sandbox a client that can read a repository. Running a client requires separate approval and may consume a subscription. A session and a saved change are separate events.

For a new trial use another empty directory. To stop using the demo, close any associated processes and discard only the temporary directory created by these commands. Real project state needs its own backup, permission and retention policy. Preserve existing state when changing code versions. Never downgrade a live store in place.
