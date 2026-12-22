"""Client registry, setup, uninstall and doctor, all inside a throwaway home."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from loci import Store
from loci.clients import load_clients
from loci.setup import BLOCK_START, run_doctor, run_setup, run_uninstall, select_clients


class SetupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        patch = mock.patch.dict(os.environ, {
            # An empty PATH guarantees no real client CLI is ever called.
            "HOME": str(self.home), "PATH": str(self.home / "bin"),
            "XDG_CONFIG_HOME": str(self.home / ".config"), "XDG_DATA_HOME": str(self.home / ".local/share"),
        })
        patch.start()
        self.addCleanup(patch.stop)
        for name in ("LOCI_HOME", "LOCI_STATE_DIR", "CODEX_HOME"):
            os.environ.pop(name, None)
        self.store = Store()

    def write(self, relative, content):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content))
        return path

    def test_only_detected_clients_are_selected(self):
        self.assertEqual(select_clients(), [])
        (self.home / ".cursor").mkdir()
        self.assertEqual([c.id for c in select_clients()], ["cursor"])
        with self.assertRaises(ValueError):
            select_clients("cursor,nope")

    def test_round_trip_restores_every_file(self):
        originals = {
            ".claude.json": {"mcpServers": {"tracker": {"headers": {"Authorization": "Bearer dummy"}}}},
            ".claude/settings.json": {"model": "x", "hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "other.sh"}]}]}},
            ".gemini/settings.json": {"theme": "dark", "mcpServers": {"a": {"command": "a"}}},
            ".config/opencode/opencode.json": {"mcp": {"a": {"type": "local"}}},
            ".config/Code/User/mcp.json": {"servers": {"a": {}}},
            ".cursor/mcp.json": {"mcpServers": {"a": {}}},
        }
        paths = {name: self.write(name, content) for name, content in originals.items()}
        notes = self.write(".claude/CLAUDE.md", "# Mine\nKeep this.\n")
        clients = select_clients("claude,gemini,opencode,vscode,cursor")

        dry = run_setup(self.store, clients, dry_run=True)
        self.assertEqual(dry["clients"]["claude"], {"mcp": "updated", "hooks": "updated", "instructions": "updated"})
        self.assertFalse(self.store.root.exists())
        self.assertEqual(json.loads(paths[".claude.json"].read_text()), originals[".claude.json"])

        first = run_setup(self.store, clients)
        self.assertTrue((Path(first["backup"]) / "files/.claude.json").exists())
        for steps in first["clients"].values():
            self.assertFalse([s for s in steps.values() if s.startswith("error")], first)
        settings = json.loads(paths[".claude/settings.json"].read_text())
        self.assertEqual(settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"], "other.sh")
        self.assertEqual(len(settings["hooks"]["PreToolUse"]), 2)
        self.assertEqual(notes.read_text().count(BLOCK_START), 1)
        gemini = json.loads(paths[".gemini/settings.json"].read_text())
        self.assertIn("hook gemini AfterTool", gemini["hooks"]["AfterTool"][0]["hooks"][0]["command"])
        self.assertIn("loci", gemini["mcpServers"])

        second = run_setup(self.store, clients)
        self.assertIsNone(second["backup"])
        self.assertEqual({s for steps in second["clients"].values() for s in steps.values()}, {"unchanged", "not supported"})
        report = run_doctor(self.store)
        self.assertTrue(report["ok"], report)

        run_uninstall(clients)
        for name, content in originals.items():
            self.assertEqual(json.loads(paths[name].read_text()), content, name)
        self.assertEqual(notes.read_text(), "# Mine\nKeep this.\n")
        self.assertTrue(self.store.root.exists())

    def test_broken_files_are_reported_and_left_alone(self):
        cursor = self.write(".cursor/mcp.json", '{\n  // comment\n  "mcpServers": {}\n}')
        notes = self.write(".claude/CLAUDE.md", f"Keep\n{BLOCK_START}\nunfinished")
        before = cursor.read_bytes(), notes.read_bytes()
        report = run_setup(self.store, select_clients("cursor,claude,vscode"))["clients"]
        self.assertTrue(report["cursor"]["mcp"].startswith("error"))
        self.assertTrue(report["claude"]["instructions"].startswith("error"))
        self.assertEqual(report["vscode"]["mcp"], "updated")
        self.assertEqual((cursor.read_bytes(), notes.read_bytes()), before)

    def test_symlinked_config_stays_a_symlink(self):
        real = self.write("dotfiles/mcp.json", {"mcpServers": {}})
        link = self.home / ".cursor/mcp.json"
        link.parent.mkdir()
        link.symlink_to(real)
        run_setup(self.store, select_clients("cursor"))
        self.assertTrue(link.is_symlink())
        self.assertIn("loci", json.loads(real.read_text())["mcpServers"])

    def test_user_defined_client(self):
        self.write(".config/loci/clients.json", [{
            "id": "myagent", "name": "My Agent", "detect": ["~/.myagent"],
            "mcp": {"file": "~/.myagent/mcp.json", "key": "servers", "entry": {"cmd": ["{loci}", "mcp"]}},
            "hooks": {"file": "~/.myagent/hooks.json", "events": {"begin": "SessionStart"}},
            "output": "text",
        }])
        (self.home / ".myagent").mkdir()
        self.assertEqual([c.id for c in select_clients()], ["myagent"])
        run_setup(self.store, select_clients())
        hooks = json.loads((self.home / ".myagent/hooks.json").read_text())
        self.assertTrue(hooks["hooks"]["begin"][0]["hooks"][0]["command"].endswith("loci hook myagent begin"))
        self.assertEqual(json.loads((self.home / ".myagent/mcp.json").read_text())["servers"]["loci"]["cmd"][1], "mcp")

    def test_invalid_user_client_is_explained(self):
        for spec in ([{"id": "x", "typo": 1}], [{"id": "x", "hooks": {"file": "f", "events": {"a": "Nope"}}}], {"id": "x"}):
            self.write(".config/loci/clients.json", spec)
            with self.assertRaises(ValueError):
                load_clients()


if __name__ == "__main__":
    unittest.main()
