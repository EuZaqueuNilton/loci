import concurrent.futures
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
from loci.store import Store, encode_record
from loci.schema import Conflict, project_identity
from loci.vault import Vault, VaultError, Redactor


def payload(identifier="env/example", **kwargs):
    return {"id": identifier, "title": "Connection finding", "body": "Verified way to test the connexión.",
            "kind": "fact", "sources": ["local test"], "tags": ["connexión"], **kwargs}


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "data/store"
        self.store = Store(self.root)

    def snapshot(self):
        return {str(p.relative_to(self.root)): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in self.root.rglob("*") if p.is_file()}

    def test_absent_base_reads_do_not_create_state(self):
        self.assertEqual(self.store.search("missing"), [])
        self.assertFalse(self.root.parent.exists())

    def test_round_trip_index_and_private_permissions(self):
        self.store.initialize()
        record = self.store.put(payload())
        self.assertEqual(record, self.store.show(record["id"]))
        self.assertEqual(record["revision"], 1)
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.store.path(record["id"]).stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.root / "index.sqlite3").stat().st_mode & 0o777, 0o600)
        self.assertTrue((self.root / "INDEX.md").exists())
        self.assertIn("(example.md)", (self.root / "env/INDEX.md").read_text())
        self.assertEqual([r["id"] for r in self.store.search("connexion")], [record["id"]])

    def test_reads_do_not_write_in_any_index_state(self):
        self.store.put(payload())
        for mode in ("fresh", "missing", "corrupt", "stale"):
            with self.subTest(mode=mode):
                self.store.reindex()
                if mode == "missing": (self.root / "index.sqlite3").unlink()
                if mode == "corrupt": (self.root / "index.sqlite3").write_text("invalid db")
                if mode == "stale":
                    record = self.store.show("env/example")
                    record["title"] = "Connexión edited by hand"
                    self.store.path(record["id"]).write_text(encode_record(record))
                before = self.snapshot()
                self.assertEqual(len(self.store.search("connexion")), 1)
                self.store.show("env/example")
                self.assertEqual(before, self.snapshot())

    def test_revision_conflict_does_not_clobber_correction(self):
        original = self.store.put(payload())
        changed = self.store.put(payload(body="User correction, only here.",
                                         kind="decision", expected_revision=1))
        self.assertEqual(changed["revision"], 2)
        history = self.root / ".history/env/example/1.md"
        self.assertIn(original["body"], history.read_text())
        with self.assertRaises(Conflict):
            self.store.put(payload(body="Other work", expected_revision=1))
        self.assertEqual(self.store.show(original["id"])["body"], changed["body"])

    def test_superseded_records_are_traceable_and_not_active(self):
        self.store.put(payload())
        with self.assertRaises(ValueError):
            self.store.retire({"id": "env/example", "expected_revision": True, "reason": "Invalid"})
        self.store.put(payload("env/replacement", body="New procedure."))
        self.store.retire({"id": "env/example", "expected_revision": 1,
                           "replacement": "env/replacement", "reason": "Confirmed correction"})
        self.assertEqual([r["id"] for r in self.store.search()], ["env/replacement"])
        self.assertEqual(len(self.store.search(include_inactive=True)), 2)
        self.assertEqual(self.store.show("env/example")["replacement"], "env/replacement")
        with self.assertRaises(Conflict):
            self.store.put(payload(expected_revision=2))

    def test_scope_isolation_and_tags(self):
        project = project_identity(self.temp.name)
        self.store.put(payload(project["scope"] + "/conventions"))
        self.store.put(payload("projects/other/conventions", body="Do not load elsewhere."))
        self.store.put(payload("sessions/abc/checkpoint", kind="hypothesis"))
        self.assertEqual(len(self.store.search(scope=project["scope"])), 1)
        self.assertEqual(self.store.search(scope="projects/oth"), [])
        self.assertEqual(len(self.store.search(tag="connexión")), 3)
        self.assertEqual(self.store.search(tag="no-such-tag"), [])

    def test_project_identity_survives_the_first_commit(self):
        repo = Path(self.temp.name) / "fresh"
        subprocess.run(["git", "init", "-q", "-b", "start", str(repo)], check=True)
        before = project_identity(repo)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "--allow-empty", "-qm", "first"], check=True)
        self.assertEqual((before["id"], before["branch"]), (project_identity(repo)["id"], "start"))
        self.assertIsNotNone(before["git_common_dir"])

    def test_git_worktrees_share_project_identity(self):
        root = Path(self.temp.name)
        subprocess.run(["git", "init", "-q", "-b", "main", str(root / "repo")], check=True)
        subprocess.run(["git", "-C", str(root / "repo"), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "--allow-empty", "-qm", "fixture"], check=True)
        subprocess.run(["git", "-C", str(root / "repo"), "worktree", "add", "-qb", "feature", str(root / "tree")], check=True)
        identity = project_identity(root / "repo")
        tree_identity = project_identity(root / "tree")
        for key in ("id", "scope", "area", "root", "git_common_dir"):
            self.assertEqual(identity[key], tree_identity[key])

    def test_path_traversal_symlinks_and_input_validation(self):
        for identifier in ("../env/no", "env/../no", "env/X", "env", "projects/x"):
            with self.subTest(identifier=identifier), self.assertRaises(ValueError):
                self.store.put(payload(identifier))
        self.store.initialize()
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        (self.root / "env/link").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.store.put(payload("env/link/no"))
        self.assertFalse((outside / "no.md").exists())
        for fields in ({"password": "hidden"}, {"sources": []}, {"kind": "wrong"},
                       {"expected_revision": True}, {"verified_at": "not a date"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.store.put(payload(**fields))

    def test_recognizable_plaintext_secrets_are_rejected_without_writes(self):
        for body in ("password=do-not-save-this", "https://user:password@example.com", "-----BEGIN PRIVATE KEY-----"):
            with self.assertRaises(ValueError):
                self.store.put(payload(body=body))
        self.assertFalse(self.root.exists())

    def test_unicode_search_preserves_meaning_without_index(self):
        self.store.put(payload(body="中文検索"))
        self.assertEqual(len(self.store.search("中文")), 1)
        (self.root / "index.sqlite3").unlink()
        self.assertEqual(len(self.store.search("中文")), 1)
        self.assertEqual(self.store.search("不存在"), [])

    def test_partial_rank_filters_and_index_fallback_agree(self):
        self.store.put(payload("env/a", title="Patterns of the Laravel system", body="General guidance.", tags=["laravel"]))
        self.store.put(payload("env/b", title="Laravel", body="Another subject.", tags=["framework"]))
        self.store.put(payload("user/c", title="System", body="Patterns in other projects.", tags=["other"]))
        self.store.put(payload("env/d", title="Old Laravel", tags=["framework"]))
        self.store.retire({"id": "env/d", "expected_revision": 1, "reason": "Replaced"})
        query = "patt system Laravel nonexistent"
        expected = ["env/a", "user/c", "env/b"]
        for mode in ("fresh", "missing", "corrupt", "stale"):
            with self.subTest(mode=mode):
                self.store.reindex()
                if mode == "missing": (self.root / "index.sqlite3").unlink()
                if mode == "corrupt": (self.root / "index.sqlite3").write_text("invalid")
                if mode == "stale":
                    path = self.store.path("env/a")
                    os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 1000000))
                before = self.snapshot()
                self.assertEqual([r["id"] for r in self.store.search(query)], expected)
                self.assertEqual([r["id"] for r in self.store.search(query, scope="env", tag="framework", limit=1)], ["env/b"])
                self.assertEqual(len(self.store.search("laravel", include_inactive=True)), 3)
                self.assertEqual(before, self.snapshot())

    def test_concurrent_processes_keep_records_and_index_consistent(self):
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        command = [sys.executable, "-m", "loci", "--root", str(self.root), "update"]
        def write(index):
            return subprocess.run(command, input=json.dumps(payload(f"env/item-{index}")), text=True, capture_output=True, env=env)
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(write, range(10)))
        self.assertTrue(all(p.returncode == 0 for p in results), [p.stderr for p in results])
        self.assertEqual(len(self.store.records()), 10)
        self.assertEqual(len(self.store.search(limit=100)), 10)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(subprocess.run, command, input=json.dumps(payload("env/item-0", body=str(i), expected_revision=1)),
                                   text=True, capture_output=True, env=env) for i in range(2)]
        self.assertEqual(sorted(f.result().returncode for f in futures), [0, 1])


class VaultTests(unittest.TestCase):
    def test_credentials_never_enter_arguments_or_errors(self):
        calls = []
        envelope = None
        def backend(argv, input=None, **kwargs):
            nonlocal envelope
            calls.append(argv)
            if argv[1] == "store":
                envelope = input
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            return subprocess.CompletedProcess(argv, 0, envelope + b"\n", b"")
        vault = Vault(Path("/tmp/test-base"))
        secret = "dummy-value\nsecond line"
        with mock.patch("loci.vault.shutil.which", return_value="/bin/secret-tool"), \
             mock.patch("loci.vault.subprocess.run", side_effect=backend):
            vault.set("tests/dummy", secret)
            self.assertEqual(vault._lookup("tests/dummy"), secret)
        self.assertNotIn("dummy-value", str(calls))
        self.assertNotIn(secret.encode(), envelope)

    def test_locked_missing_and_unavailable_vault_do_not_dump_values(self):
        vault = Vault(Path("/tmp/test-base"))
        with mock.patch("loci.vault.shutil.which", return_value=None), self.assertRaises(VaultError):
            vault.set("test", "do-not-leak")
        with mock.patch("loci.vault.shutil.which", return_value="/bin/secret-tool"), \
             mock.patch("loci.vault.subprocess.run", return_value=subprocess.CompletedProcess([], 1, b"", b"do-not-leak")):
            with self.assertRaises(VaultError) as error:
                vault.set("test", "do-not-leak")
            self.assertNotIn("do-not-leak", str(error.exception))

    def test_redaction_handles_all_chunk_boundaries(self):
        raw = b"prefix ABC-secret-value suffix\nshort abc and ABC-secret-value"
        expected = raw.replace(b"ABC-secret-value", b"[REDACTED]").replace(b"abc", b"[REDACTED]")
        for size in range(1, len(raw) + 1):
            redactor = Redactor(["ABC-secret-value", "abc"])
            output = b"".join(redactor.feed(raw[i:i+size]) for i in range(0, len(raw), size)) + redactor.feed(b"", final=True)
            self.assertEqual(output, expected, size)

    def test_secret_run_masks_both_streams_and_preserves_exit_code(self):
        # A fake Secret Service backend keeps the test independent of desktop login.
        with tempfile.TemporaryDirectory() as folder:
            fake = Path(folder) / "secret-tool"
            import base64
            encoded = base64.b64encode(json.dumps({"version": 1, "value": "dummy-private-value"}).encode()).decode()
            fake.write_text("#!/usr/bin/env python3\nprint(" + repr(encoded) + ")\n")
            fake.chmod(0o755)
            code = "import os,sys; v=os.environ['TEST_SECRET']; os.write(1,v[:7].encode()); os.write(1,v[7:].encode()); print(v,file=sys.stderr); sys.exit(9)"
            env = dict(os.environ, PATH=folder + os.pathsep + os.environ["PATH"], PYTHONPATH=str(ROOT / "src"))
            result = subprocess.run([sys.executable, "-m", "loci", "--root", folder + "/absent", "secret", "run",
                                     "--env", "TEST_SECRET=test/dummy", "--", sys.executable, "-c", code], env=env, capture_output=True)
            self.assertEqual(result.returncode, 9, result.stderr)
            self.assertNotIn(b"dummy-private-value", result.stdout + result.stderr)
            self.assertIn(b"[REDACTED]", result.stdout)
            self.assertIn(b"[REDACTED]", result.stderr)
            self.assertFalse((Path(folder) / "absent").exists())


if __name__ == "__main__":
    unittest.main()
