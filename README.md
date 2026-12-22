# Loci (`loci-mcp`)

Local memory shared by your coding agents. Correct one agent once, and the others know it too.

Loci works with **Claude Code, Codex CLI, Gemini CLI, Antigravity, Cursor, OpenCode, and VS Code**, and with
any other agent you describe in a small JSON file.

- **Your files:** records are Markdown in a folder you own. The SQLite index is disposable.
- **Contextual triggers:** a record can be anchored to a path, command, tool, or topic, and shows up when the agent gets there.
- **Quiet by default:** token budgets, no repeats within a session, and nothing added to a prompt when nothing is relevant.
- **Agents know when to use it:** setup writes clear cues for when to recall and when to remember into each agent's global instruction file.
- **Conflict detection:** a new rule that contradicts an old one is reported, not silently stored. Replaced records keep their history.
- **Guarded:** text from web pages or issues can never become a rule, and credentials are refused in records.
- **Offline:** no network calls, no telemetry, no model needed.

## Quick start

Requires **Python 3.11+** on Linux or macOS.

```bash
git clone https://github.com/EuZaqueuNilton/loci.git
cd loci
uv tool install .
loci setup
loci doctor
```

`loci setup` finds the agents on your machine, asks which ones to use, and backs up each file before changing it.
Restart your agents afterwards. Then tell one of them something like "always use pnpm in this project",
or save it yourself:

```bash
loci remember "Always use pnpm in this project" --why "npm breaks the lockfile" --anchor "command:npm *"
```

## Supported clients

| Client | MCP | Hooks | Global instructions |
| --- | --- | --- | --- |
| Claude Code | yes | yes | `~/.claude/CLAUDE.md` |
| Codex CLI | yes | yes | `~/.codex/AGENTS.md` |
| Gemini CLI | yes | yes | `~/.gemini/GEMINI.md` |
| Antigravity | yes | no | `~/.gemini/GEMINI.md` |
| OpenCode | yes | no | `~/.config/opencode/AGENTS.md` |
| Cursor | yes | no | no |
| VS Code | yes | no | no |

Hooks deliver records automatically. Without them, the agent calls `recall` when it needs context.
In Gemini CLI, records anchored to a tool arrive right after its first use, because `BeforeTool` cannot add context.

### Add your own client

Describe it in `~/.config/loci/clients.json`. An entry with a built-in id replaces that client.

```json
[
  {
    "id": "myagent",
    "name": "My Agent",
    "binaries": ["myagent"],
    "mcp": {
      "file": "~/.myagent/mcp.json",
      "key": "mcpServers",
      "entry": { "command": "{loci}", "args": ["mcp"] }
    },
    "hooks": {
      "file": "~/.myagent/hooks.json",
      "events": { "session_begin": "SessionStart", "before_prompt": "UserPromptSubmit" }
    },
    "instructions": "~/.myagent/AGENTS.md"
  }
]
```

`events` maps the agent's event names to `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PreCompact`, or `Stop`.
All fields are described in [`src/loci/clients.py`](src/loci/clients.py).

`hooks` writes the nested format used by Claude Code. For an agent with another format, call Loci from its own hook:
send JSON on stdin and get plain text back.

```bash
echo '{"cwd": "'"$PWD"'", "session_id": "42", "prompt": "how do I deploy?"}' | loci hook generic UserPromptSubmit
```

## When agents recall and remember

The model chooses by meaning; Loci handles the moments a model would miss.

1. **Index.** A session opens with one line per record that applies here: your rules, this project, tools, and environment.
   The model follows the rules and reads any other record with `recall("<id>")` when a request touches it.
   It costs up to 2,300 tokens once per session, and comes back after the context is compacted.
2. **Triggers.** A record anchored to a command, path, or tool shows up when the agent gets there. Prompts bring in only
   records that are not in the index, such as new ones or those that did not fit, and only on strong evidence.
   Records of another project stay out unless you name their issue key.
3. **Instructions.** The agent's root file (`CLAUDE.md`, `AGENTS.md`, `GEMINI.md`) says when to call `recall` and when to
   call `remember`, such as right after you correct the agent. Without hooks, `recall` with no arguments returns the index.

If you correct an agent and nothing is saved, it gets one reminder, in clients with a stop hook.

## Commands

| Command | What it does |
| --- | --- |
| `loci setup [--clients a,b\|all] [--yes] [--dry-run]` | Plug Loci into your agents. Safe to run again. |
| `loci uninstall [--clients a,b] [--dry-run]` | Remove only what setup added. Your records stay. |
| `loci clients` / `loci doctor` | List supported agents / check the installation. |
| `loci recall "terms" [--path] [--cmd] [--tool] [--topic] [--level L0\|L1\|L2]` | Search within a token budget. |
| `loci show <id>` / `loci trace <id>` | Read a full record / see what replaced it. |
| `loci remember "text" [--why] [--kind] [--area] [--anchor type:pattern] [--supersedes id]` | Save, merge a duplicate, or report a conflict. |
| `loci forget <id> --reason "..."` | Retire a record, keeping its history. |
| `loci map` / `loci route [query]` | The index a session starts with / step-by-step routes. |
| `loci consolidate [--apply]` | Expire checkpoints; list duplicates and contradictions. |
| `loci stats` | Local usage metrics. |
| `loci secret set\|run` | Keep credentials in the system vault. |

Add `--json` before the command for machine-readable output.

The MCP server (`loci mcp`) has three tools: `recall`, `remember`, and `forget`.
From Python, use `from loci import Store`.

## Where things live

| What | Default | Override |
| --- | --- | --- |
| Records | `~/.local/share/loci/store` | `LOCI_HOME` or `--root` |
| Metrics, session state, backups | `~/.local/share/loci` | `LOCI_STATE_DIR` |
| Custom clients | `~/.config/loci/clients.json` | `XDG_CONFIG_HOME` |
| Index size | 2,300 tokens | `LOCI_INDEX_BUDGET` (0 turns it off) |

Backups hold copies of your agents' config files, so treat that folder as private.
A store at the earlier default, `~/.codex/knowledge`, is still used when the new folder does not exist.
See [PROTOCOL.md](src/loci/PROTOCOL.md) for the record format.

## Secrets

```bash
printf '{"id": "acme/db", "value": "%s"}' "$PASSWORD" | loci secret set
loci secret run --env DB_PASSWORD=acme/db -- ./migrate.sh
```

Values go to the Secret Service through `secret-tool`, so this feature is Linux only. The command's output is masked.

## Languages

Text matching (stopwords, correction cues, contradictions) covers English and Portuguese, and ignores accents.
You can add synonyms to `aliases.json` in the store.

## Evaluation

```bash
uv run python eval/run_eval.py
uv run python eval/run_eval.py --root <store> --queries <cases.yaml>   # your store, on a copy
```

It measures recall, token budgets, latency at 1x and 10x, deduplication, conflicts, the external-content guard,
and noise: an unrelated request must inject nothing.

See [CONTRIBUTING.md](CONTRIBUTING.md) to help.

## License

[MIT](LICENSE)
