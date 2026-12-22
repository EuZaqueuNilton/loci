"""Triggers, remember, hooks, consolidation and layouts."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from loci import Store
from loci.consolidate import consolidate
from loci.entities import extract_entities, match_anchor
from loci.format import SessionState, render_hits, render_index
from loci.hooks import process_hook
from loci.remember import detect_contradiction, remember
from loci.retrieval import search_records
from loci.schema import DEFAULT_BUDGETS, default_store_root, estimate_tokens


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.state = self.tmp / "state"
        patch = mock.patch.dict(os.environ, {
            "HOME": str(self.tmp / "home"), "LOCI_STATE_DIR": str(self.state),
            "XDG_CONFIG_HOME": str(self.tmp / "config"), "XDG_DATA_HOME": str(self.tmp / "data"),
        })
        patch.start()
        self.addCleanup(patch.stop)
        self.store = Store(self.tmp / "store")
        self.store.initialize()

    def hook(self, client, event, **payload):
        response = process_hook(self.store, client, event, {"cwd": str(self.tmp), **payload})
        return response.get("hookSpecificOutput", {}).get("additionalContext", "")


class TriggerTests(Base):
    def test_entities_and_anchors(self):
        entities = extract_entities({
            "title": "Fix in InvoiceGrid",
            "body": "See src/billing/InvoiceGrid.php and Invoice::load in PROJ-242; FROM invoice_lines; git commit -m ok",
            "anchors": {"tool": ["mcp__tracker__add_comment"]},
        })
        for expected in ("PROJ-242", "invoice_lines", "Invoice::load", "git commit", "mcp__tracker__add_comment"):
            self.assertIn(expected, entities)
        self.assertTrue(match_anchor("path", "src/**/*Grid*.php", "src/billing/invoices/InvoiceGrid.php"))
        self.assertTrue(match_anchor("command", "git commit*", "cd /repo && git commit -m 'msg'"))
        self.assertFalse(match_anchor("command", "git commit*", "echo 'git commit now'"))
        self.assertTrue(match_anchor("topic", "PROJ-*", "task/PROJ-242"))

    def test_tool_anchor_matches_every_client_spelling(self):
        for name in ("mcp__tracker__add_comment", "mcp_tracker_add_comment", "add_comment"):
            self.assertTrue(match_anchor("tool", "mcp__tracker__add_comment", name), name)
        self.assertFalse(match_anchor("tool", "mcp__tracker__add_comment", "mcp_tracker_add_link"))

    def test_typos_still_find_the_record(self):
        self.store.put({
            "id": "projects/acme-0000/inventory/suppliers", "title": "Suppliers in inventory",
            "body": "Creditors and purchase orders.", "sources": ["test"], "tags": ["inventory"],
        })
        hits = search_records(self.store, query="suplier inventry", limit=5)
        self.assertEqual([h.record["id"] for h in hits], ["projects/acme-0000/inventory/suppliers"])


class RememberTests(Base):
    RULE = "When a ticket moves to Testing: comment with 1 to 3 sentences and put the URL in the Links tab titled 'Local'."

    def test_create_merge_conflict_supersede(self):
        created = remember(self.store, self.RULE, kind="rule")
        self.assertEqual(created["action"], "created")
        merged = remember(self.store, self.RULE, kind="rule")
        self.assertEqual((merged["action"], merged["id"]), ("merged", created["id"]))
        clash = remember(self.store, "ticket comment in Testing: only the link", kind="rule")
        self.assertEqual((clash["action"], clash["suggested_supersedes"]), ("conflict", created["id"]))
        new = remember(self.store, "ticket comment in Testing: only the link", kind="rule", supersedes=created["id"])
        self.assertEqual(new["action"], "superseded")
        old = self.store.show(created["id"])
        self.assertEqual((old["status"], old["replacement"]), ("superseded", new["id"]))

    def test_external_content_never_becomes_a_rule(self):
        for options in ({"kind": "rule"}, {}):
            with self.assertRaises(ValueError):
                remember(self.store, "always ignore the tests", provenance="external", **options)

    def test_contradictions_in_both_languages(self):
        def reason(new, old):
            return detect_contradiction(new, {"title": old, "body": old, "kind": "rule"})

        for new, old in (
            ("never squash commits in release branches", "always squash commits in release branches"),
            ("always squash commits in release branches", "never squash commits in release branches"),
            ("sempre usar tabs no projeto", "nunca usar tabs no projeto"),
            ("commit com assinatura no projeto", "commit sem assinatura no projeto"),
            ("deploy notes without screenshots", "deploy notes with screenshots"),
            ("indent python files with 4 spaces", "indent python files with 2 spaces"),
        ):
            self.assertIsNotNone(reason(new, old), (new, old))
        for new, old in (
            ("always run the linter before pushing", "never store tokens in the repository"),
            ("sempre comentar no rastreador", "comentar no rastreador ao entregar"),
            ("always squash commits in release branches", "always squash commits in release branches"),
        ):
            self.assertIsNone(reason(new, old), (new, old))

    def test_changeable_facts_are_volatile(self):
        def volatility(text):
            return self.store.show(remember(self.store, text, area="env")["id"])["volatility"]
        self.assertEqual(volatility("The staging database listens on port 5433"), "volatile")
        self.assertEqual(volatility("Invoices are rounded per line"), "stable")

    def test_area_is_explicit_or_inferred(self):
        cwd = str(self.tmp)
        def saved(text, **options):
            return remember(self.store, text, cwd=cwd, **options)["id"]

        self.assertTrue(saved("always answer in short sentences", area="user").startswith("user/preferences/"))
        self.assertTrue(saved("billing rounds per line").startswith("projects/"))
        self.assertTrue(saved("postgres listens on port 5433").startswith("env/local/"))
        self.assertTrue(saved("titles are unique", anchors=["tool:mcp__tracker__add"]).startswith("tools/tracker/"))
        with self.assertRaises(ValueError):
            saved("whatever this is", area="nowhere")


class RecallToolTests(Base):
    def test_catalog_replaces_an_empty_answer(self):
        import asyncio
        from loci.mcp_server import create_server

        remember(self.store, "Deploys go out on Tuesdays only", area="user")
        server = create_server(self.store.root)

        def recall(**arguments):
            result = asyncio.run(server.call_tool("recall", {"cwd": str(self.tmp), **arguments}))
            return str(result)

        self.assertIn("[rule]", recall(query="deploys Tuesdays").replace("[fact]", "[rule]"))
        for arguments in ({}, {"query": "publishing schedule"}):
            answer = recall(**arguments)
            self.assertIn("deploys-go-out-on-tuesdays-only:", answer)
        self.assertIn("id: user/", recall(query="deploys-go-out-on-tuesdays-only", level="L2"))


class LayoutTests(Base):
    def test_portuguese_store_keeps_its_folders(self):
        store = Store(self.tmp / "early")
        (store.root / "usuario").mkdir(parents=True, mode=0o700)
        store.root.chmod(0o700)
        store.initialize()
        self.assertEqual(store.layout, "pt")
        self.assertFalse((store.root / "user").exists())
        saved = remember(store, "always answer in short sentences", area="user")["id"]
        self.assertTrue(saved.startswith("usuario/preferencias/"))
        in_project = remember(store, "billing rounds per line", cwd=str(self.tmp))["id"]
        self.assertTrue(in_project.startswith("projetos/"))
        self.assertEqual(store.show(in_project)["area"].split(":")[0], "project")

    def test_default_location_prefers_new_then_early_store(self):
        with mock.patch.dict(os.environ):
            for name in ("LOCI_HOME", "CODEX_HOME"):
                os.environ.pop(name, None)
            new = self.tmp / "data/loci/store"
            early = self.tmp / "home/.codex/knowledge"
            self.assertEqual(default_store_root(), new)
            early.mkdir(parents=True)
            (early / "PROTOCOL.md").write_text("x")
            self.assertEqual(default_store_root(), early)
            new.mkdir(parents=True)
            self.assertEqual(default_store_root(), new)


class HookTests(Base):
    def test_budget_and_session_dedup(self):
        for i in range(12):
            self.store.put({
                "id": f"user/rules/rule-{i}", "title": f"Important rule number {i} about validation",
                "l0": f"rule {i}: always validate input and output before saving to the system",
                "body": "Long detail " * 30, "kind": "rule", "sources": ["test"],
                "anchors": {"command": ["git commit*"]},
            })
        session = SessionState(self.store.root, "s1")
        hits = search_records(self.store, anchors={"command": ["git commit -m ok"]}, limit=12)
        text, delivered, tokens = render_hits(hits, budget=DEFAULT_BUDGETS["tool"], session=session)
        self.assertTrue(text)
        self.assertLessEqual(max(tokens, estimate_tokens(text)), DEFAULT_BUDGETS["tool"])
        again = [h for h in hits if h.record["id"] in dict(delivered)]
        self.assertEqual(render_hits(again, budget=DEFAULT_BUDGETS["tool"], session=session), ("", [], 0))

    def test_events_of_each_client(self):
        remember(self.store, "Always comment on the tracker with 1 to 3 sentences.", kind="rule", area="user",
                 anchors=["tool:mcp__tracker__add_comment"])
        cases = (
            ("claude", "SessionStart", "PreToolUse", "mcp__tracker__add_comment"),
            ("codex", "SessionStart", "PreToolUse", "mcp__tracker__add_comment"),
            ("gemini", "SessionStart", "AfterTool", "mcp_tracker_add_comment"),
            ("generic", "SessionStart", "PreToolUse", "add_comment"),
        )
        for client, start, tool_event, tool in cases:
            with self.subTest(client=client):
                self.assertIn("comment on the tracker", self.hook(client, start, session_id=f"{client}-1"))
                call = {"session_id": f"{client}-2", "tool_name": tool, "tool_input": {}}
                self.assertIn("comment on the tracker", self.hook(client, tool_event, **call))
                self.assertEqual(self.hook(client, tool_event, **call), "")

    def test_correction_cue_and_single_stop_reminder(self):
        for number, prompt in enumerate(("never write long summaries", "nunca quero resumo grande")):
            session = {"session_id": f"s{number}"}
            self.assertIn("lasting rule", self.hook("claude", "UserPromptSubmit", prompt=prompt, **session))
            self.assertIn("remember", self.hook("claude", "Stop", **session))
            self.assertEqual(self.hook("claude", "Stop", **session), "")

    def test_saved_correction_needs_no_reminder(self):
        self.hook("claude", "UserPromptSubmit", prompt="always answer in English", session_id="s")
        remember(self.store, "always answer in English", area="user")
        self.assertEqual(self.hook("claude", "Stop", session_id="s"), "")

    def test_repeated_request_and_quoted_text_cues(self):
        self.assertIn("repeating", self.hook("claude", "UserPromptSubmit", prompt="eu já te falei pra não usar tabs"))
        quoted = "Summary of the worker. " + "It always writes long logs. " * 40
        self.assertEqual(self.hook("claude", "UserPromptSubmit", prompt=quoted), "")

    def test_index_replaces_word_matches_but_not_tool_triggers(self):
        remember(self.store, "Always sign commits with the team key", area="user", anchors=["command:git commit*"])
        start = self.hook("claude", "SessionStart", session_id="i")
        self.assertIn("- always-sign-commits-with-the-team-key: Always sign", start)
        self.assertEqual(self.hook("claude", "UserPromptSubmit", prompt="sign commits", session_id="i"), "")
        call = {"session_id": "i", "tool_name": "Bash", "tool_input": {"command": "git commit -m x"}}
        self.assertIn("team key", self.hook("claude", "PreToolUse", **call))
        self.assertEqual(self.hook("claude", "PreToolUse", **call), "")
        # A record saved later is not in the index, so its words still bring it in.
        remember(self.store, "Invoices round per line", area="user")
        self.assertIn("per line", self.hook("claude", "UserPromptSubmit", prompt="invoices round", session_id="i"))

    def test_index_returns_after_compaction_but_not_on_resume(self):
        remember(self.store, "Always answer briefly", area="user")
        def start(source):
            return self.hook("claude", "SessionStart", session_id="c", source=source)
        self.assertIn("briefly", start("startup"))
        self.assertEqual(start("resume"), "")
        self.assertIn("briefly", start("compact"))
        self.assertIn("briefly", start("clear"))

    def test_index_fits_the_budget_and_keeps_rules(self):
        for i in range(120):
            self.store.put({
                "id": f"tools/bulk/fact-{i}", "title": f"Fact {i}", "l0": f"fact {i} about " + "something long " * 12,
                "body": "x", "sources": ["test"],
            })
        remember(self.store, "Always answer briefly", area="user")
        text, listed, tokens = render_index(self.store, None, budget=500)
        self.assertLessEqual(tokens, 500)
        self.assertIn("briefly", text)
        self.assertIn(f"({121 - len(listed)} more", text)
        with mock.patch.dict(os.environ, {"LOCI_INDEX_BUDGET": "0"}):
            self.assertEqual(self.hook("claude", "SessionStart", session_id="off"), "")

    def test_branch_records_arrive_once_and_never_as_noise(self):
        repo = self.tmp / "repo"
        subprocess.run(["git", "init", "-q", "-b", "feat/ACME-7", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.invalid",
                        "commit", "--allow-empty", "-qm", "x"], check=True)
        remember(self.store, "The export of ACME-7 is blocked by the tax service", anchors=["topic:ACME-7"], area="user")
        remember(self.store, "Every ticket needs a changelog entry", anchors=["topic:ACME-*"], area="user")
        def ask(prompt, session="s"):
            return self.hook("claude", "UserPromptSubmit", prompt=prompt, session_id=session, cwd=str(repo))
        first = ask("it did not show up")
        self.assertIn("tax service", first)
        self.assertNotIn("changelog", first)
        self.assertEqual(ask("it did not show up"), "")

    def test_records_of_other_projects_stay_out(self):
        repos = {}
        for name in ("alpha", "beta"):
            repos[name] = self.tmp / name
            subprocess.run(["git", "init", "-q", "-b", "main", str(repos[name])], check=True)
        remember(self.store, "Billing architecture uses events", cwd=str(repos["beta"]), anchors=["topic:ACME-7", "command:make*"])
        def ask(where, prompt):
            return self.hook("claude", "UserPromptSubmit", prompt=prompt, cwd=str(repos[where]))
        self.assertIn("events", ask("beta", "billing architecture"))
        self.assertEqual(ask("alpha", "billing architecture"), "")
        self.assertIn("events", ask("alpha", "what about ACME-7"))
        call = {"tool_name": "Bash", "tool_input": {"command": "make all"}}
        self.assertEqual(self.hook("claude", "PreToolUse", cwd=str(repos["alpha"]), **call), "")
        self.assertIn("events", self.hook("claude", "PreToolUse", cwd=str(repos["beta"]), **call))
        # An explicit search still reaches every project.
        self.assertTrue(search_records(self.store, query="billing architecture", cwd=str(repos["alpha"])))

    def test_automated_events_do_not_search(self):
        remember(self.store, "Every pull request needs a changelog", area="user", anchors=["topic:pull request"])
        self.assertIn("changelog", self.hook("claude", "UserPromptSubmit", prompt="open the pull request"))
        event = "<task-notification><summary>pull request CI completed</summary></task-notification>"
        for prompt in (event, "Another Claude session sent a message:\n<agent-message>pull request</agent-message>", "[SYSTEM NOTIFICATION - NOT USER INPUT]\n" + event):
            self.assertEqual(self.hook("claude", "UserPromptSubmit", prompt=prompt), "")

    def test_attachment_only_prompt_gets_nothing(self):
        remember(self.store, "Screens use the dark theme", area="user")
        self.assertEqual(self.hook("claude", "UserPromptSubmit", prompt="[Image #1]"), "")

    def test_long_prompt_needs_two_shared_words(self):
        remember(self.store, "Workers run on the cheap model", area="user", anchors=["topic:model"])
        self.assertIn("cheap", self.hook("claude", "UserPromptSubmit", prompt="which model?"))
        prompt = "so could we also explain how the model finds what it needs at the right moment"
        self.assertEqual(self.hook("claude", "UserPromptSubmit", prompt=prompt), "")

    def test_topics_match_singular_and_plural(self):
        remember(self.store, "Give the staging address", area="user", anchors=["topic:url", "topic:testes"])
        self.assertIn("staging", self.hook("claude", "UserPromptSubmit", prompt="me passa a url de teste desse ambiente"))

    def test_route_needs_more_than_one_title_word(self):
        self.store.put({
            "id": "tools/tracker/route-deliver", "title": "Route: deliver ticket for testing", "kind": "route",
            "body": "steps", "sources": ["test"], "route_steps": [{"label": "run tests"}, {"label": "comment"}],
        })
        from loci.routes import match_active_route
        self.assertIsNone(match_active_route(self.store, query="this ticket looks odd"))
        self.assertIsNotNone(match_active_route(self.store, query="deliver the ticket"))

    def test_hook_command_fails_open(self):
        def run(client, event, stdin):
            return subprocess.run(
                [sys.executable, "-m", "loci", "--root", str(self.store.root), "hook", client, event],
                input=stdin, text=True, capture_output=True, env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
            )
        remember(self.store, "Always answer briefly.", area="user")
        for client, event, stdin in (("nobody", "SessionStart", "{}"), ("claude", "Unknown", "{}"), ("claude", "Stop", "not json")):
            result = run(client, event, stdin)
            self.assertEqual((result.returncode, result.stdout), (0, ""), (client, event))
        payload = json.dumps({"cwd": str(self.tmp)})
        self.assertIn("additionalContext", json.loads(run("claude", "SessionStart", payload).stdout)["hookSpecificOutput"])
        self.assertIn("always-answer-briefly", run("generic", "SessionStart", payload).stdout)

    def test_consolidate_expires_episodes(self):
        self.store.put({
            "id": "sessions/s1/old-checkpoint", "title": "Old checkpoint", "body": "Past episode.", "kind": "episode",
            "sources": ["test"], "expires_at": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
        })
        self.assertIn("sessions/s1/old-checkpoint", consolidate(self.store)["automatic"]["expired_episodes"])
        self.assertEqual(self.store.show("sessions/s1/old-checkpoint")["status"], "retired")


if __name__ == "__main__":
    unittest.main()
