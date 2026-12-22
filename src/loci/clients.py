"""Declarative registry of the agents Loci plugs into.

A client is plain data: where its MCP servers, hooks and global instructions live, and how its
hook events map to Loci's canonical events. Built-ins are below; users add or override entries in
~/.config/loci/clients.json (a list of the same objects) without touching this package.

Spec fields (all but id optional):
  name          label shown to people
  binaries      executables that reveal the client is installed
  detect        paths that reveal the client is installed
  mcp           {"file", "key", "entry"} patches a JSON file, and/or
                {"add", "remove", "list"} runs the client's own CLI (preferred when installed)
  hooks         {"file", "events", "timeout", "matcher"}; events maps native name -> canonical
  output        "json" (hookSpecificOutput.additionalContext) or "text"
  instructions  global instruction file that receives the Loci block

Strings accept "~", "{config}" (XDG config dir) and "{loci}" (path of the loci executable).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil

from .schema import config_dir


# What the hook engine understands; every native event maps to one of these.
CANONICAL_EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PreCompact", "Stop")

_STDIO = {"command": "{loci}", "args": ["mcp"]}

BUILTIN_CLIENTS: list[dict] = [
    {
        "id": "claude",
        "name": "Claude Code",
        "binaries": ["claude"],
        "detect": ["~/.claude"],
        "mcp": {
            "add": ["claude", "mcp", "add", "--scope", "user", "loci", "--", "{loci}", "mcp"],
            "remove": ["claude", "mcp", "remove", "--scope", "user", "loci"],
            "file": "~/.claude.json",
            "key": "mcpServers",
            "entry": {"type": "stdio", **_STDIO},
        },
        "hooks": {
            "file": "~/.claude/settings.json",
            "events": {event: event for event in CANONICAL_EVENTS},
            "matcher": {"PreToolUse": "*"},
            "timeout": 2,
        },
        "instructions": "~/.claude/CLAUDE.md",
    },
    {
        # config.toml can hold credentials, so Loci only goes through the codex CLI.
        "id": "codex",
        "name": "Codex CLI",
        "binaries": ["codex"],
        "detect": ["~/.codex"],
        "mcp": {
            "list": ["codex", "mcp", "list"],
            "add": ["codex", "mcp", "add", "loci", "--", "{loci}", "mcp"],
            "remove": ["codex", "mcp", "remove", "loci"],
        },
        "hooks": {
            "file": "~/.codex/hooks.json",
            "events": {event: event for event in CANONICAL_EVENTS if event != "PreCompact"},
            "timeout": 2,
        },
        "instructions": "~/.codex/AGENTS.md",
    },
    {
        "id": "gemini",
        "name": "Gemini CLI",
        "binaries": ["gemini"],
        "detect": ["~/.gemini/settings.json"],
        "mcp": {"file": "~/.gemini/settings.json", "key": "mcpServers", "entry": _STDIO},
        "hooks": {
            "file": "~/.gemini/settings.json",
            # BeforeTool cannot add context, so tool anchors are served right after the first use.
            "events": {
                "SessionStart": "SessionStart",
                "BeforeAgent": "UserPromptSubmit",
                "AfterTool": "PreToolUse",
                "PreCompress": "PreCompact",
            },
            "timeout": 2000,
        },
        "instructions": "~/.gemini/GEMINI.md",
    },
    {
        "id": "antigravity",
        "name": "Antigravity",
        "binaries": ["agy", "antigravity"],
        "detect": ["~/.gemini/antigravity-cli", "~/.gemini/config/mcp_config.json"],
        "mcp": {
            "file": "~/.gemini/config/mcp_config.json",
            "key": "mcpServers",
            "entry": {**_STDIO, "disabled": False},
        },
        "instructions": "~/.gemini/GEMINI.md",
    },
    {
        "id": "cursor",
        "name": "Cursor",
        "binaries": ["cursor", "cursor-agent"],
        "detect": ["~/.cursor"],
        "mcp": {"file": "~/.cursor/mcp.json", "key": "mcpServers", "entry": _STDIO},
    },
    {
        "id": "opencode",
        "name": "OpenCode",
        "binaries": ["opencode"],
        "detect": ["{config}/opencode"],
        "mcp": {
            "file": "{config}/opencode/opencode.json",
            "key": "mcp",
            "entry": {"type": "local", "command": ["{loci}", "mcp"], "enabled": True},
        },
        "instructions": "{config}/opencode/AGENTS.md",
    },
    {
        "id": "vscode",
        "name": "VS Code",
        "binaries": ["code"],
        "detect": ["{config}/Code/User"],
        "mcp": {
            "file": "{config}/Code/User/mcp.json",
            "key": "servers",
            "entry": {"type": "stdio", **_STDIO},
        },
    },
]

# For scripts and agents without an adapter: canonical event names in, plain text out.
GENERIC_CLIENT = {"id": "generic", "name": "Generic", "output": "text"}


@dataclass(frozen=True)
class Client:
    id: str
    name: str = ""
    binaries: list[str] = field(default_factory=list)
    detect: list[str] = field(default_factory=list)
    mcp: dict = field(default_factory=dict)
    hooks: dict = field(default_factory=dict)
    output: str = "json"
    instructions: str | None = None

    @property
    def detected(self) -> bool:
        return any(shutil.which(b) for b in self.binaries) or any(expand_path(p).exists() for p in self.detect)

    @property
    def events(self) -> dict[str, str]:
        return self.hooks.get("events") or {}

    def canonical_event(self, native: str) -> str | None:
        if native in self.events:
            return self.events[native]
        return native if native in CANONICAL_EVENTS else None


def expand_path(value: str) -> Path:
    config = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(value.replace("{config}", config)).expanduser()


def _parse(spec: object) -> Client:
    allowed = set(Client.__dataclass_fields__)
    if not isinstance(spec, dict) or not isinstance(spec.get("id"), str) or not spec["id"]:
        raise ValueError("Each client needs a text id.")
    unknown = sorted(set(spec) - allowed)
    if unknown:
        raise ValueError(f"Client {spec['id']}: unknown fields {', '.join(unknown)}.")
    client = Client(**{"name": spec["id"], **spec})
    bad = sorted(set(client.events.values()) - set(CANONICAL_EVENTS))
    if bad:
        raise ValueError(f"Client {client.id}: events must map to {', '.join(CANONICAL_EVENTS)}; got {', '.join(bad)}.")
    if client.hooks and not (client.hooks.get("file") and client.events):
        raise ValueError(f"Client {client.id}: hooks needs file and events.")
    if client.mcp and not (client.mcp.get("add") or {"file", "key", "entry"} <= set(client.mcp)):
        raise ValueError(f"Client {client.id}: mcp needs file, key and entry, or an add command.")
    if client.output not in {"json", "text"}:
        raise ValueError(f"Client {client.id}: output must be json or text.")
    return client


def load_clients() -> dict[str, Client]:
    """Built-in clients, then the user's; an entry with the same id replaces the built-in."""
    clients = {spec["id"]: _parse(spec) for spec in BUILTIN_CLIENTS}
    path = config_dir() / "clients.json"
    if path.exists():
        try:
            specs = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ValueError(f"{path} is not valid JSON.") from exc
        if not isinstance(specs, list):
            raise ValueError(f"{path} must hold a list of clients.")
        for spec in specs:
            client = _parse(spec)
            clients[client.id] = client
    return clients


def get_client(client_id: str) -> Client:
    if client_id == "generic":
        return _parse(GENERIC_CLIENT)
    clients = load_clients()
    if client_id not in clients:
        raise ValueError(f"Unknown client: {client_id}. Known: {', '.join(clients)}, generic.")
    return clients[client_id]
