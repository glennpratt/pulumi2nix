"""Tests for provider origins (Pulumi.yaml) and source locking.

No network, git or Go: resolve_source's own steps are tested on local trees,
and the runs through main() replace it.
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pulumi2nix_lock as lock
from pulumi2nix_lock import settings, source


class TempDirTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def write(self, name, text=""):
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path


class SettingsTests(TempDirTests):
    def load(self, text):
        return settings.load_origins(self.write("Pulumi.yaml", text))

    def test_reads_origin_per_provider(self):
        self.assertEqual(self.load(
            "name: x\nruntime: python\npulumi2nix:\n  providers:\n"
            "    random:\n      from: source\n    internal: {from: nix}\n"
            "    aws: {}\n"), {"random": "source", "internal": "nix"})

    def test_no_settings(self):
        self.assertEqual(self.load("name: x\nruntime: python\n"), {})

    def test_mistakes_are_errors(self):
        for text in ("pulumi2nix: {provider: {}}",
                     "pulumi2nix: {providers: {random: {form: source}}}",
                     "pulumi2nix: {providers: {random: {from: sdist}}}",
                     "pulumi2nix: {providers: {random: source}}",
                     "pulumi2nix: {providers: [random]}",
                     "pulumi2nix: {"):
            with self.subTest(text), self.assertRaises(settings.SettingsError):
                self.load(text)


class SourceTests(TempDirTests):
    def test_nar_hash_matches_nix(self):
        # From `nix hash path` on this same tree.
        self.write("d/b", "hi\n")
        self.write("a", "x").chmod(0o755)
        self.write("empty")
        (self.dir / "l").symlink_to("d/b")
        self.assertEqual(source.nar_hash(self.dir),
                         "sha256-RlPKv+0pC7+f2lrDJvgavQVTpOHXnH6J4clNxYN7QoY=")

    def test_github_repo(self):
        self.assertEqual(
            source.github_repo("https://github.com/o/pulumi-r/releases/download/v1.0.0"),
            ("o", "pulumi-r"))
        with self.assertRaises(source.SourceError):
            source.github_repo("https://plugins.example.com")

    def needs_submodules(self, go_mod):
        self.write("provider/go.mod", go_mod)
        return source.needs_submodules(self.dir)

    def test_submodules_needed_when_go_mod_uses_a_missing_one(self):
        self.write(".gitmodules")
        (self.dir / "upstream").mkdir()
        self.assertTrue(self.needs_submodules("replace example.com/a => ../upstream\n"))
        self.assertTrue(self.needs_submodules(
            "replace (\n\texample.com/a v1.0.0 => ../upstream\n)\n"))

    def test_submodules_not_needed(self):
        self.write("provider/shim/go.mod")
        local = "replace example.com/a => ./shim\n"
        self.assertFalse(self.needs_submodules("replace example.com/a => ../upstream\n"),
                         "no .gitmodules")
        self.write(".gitmodules")
        self.assertFalse(self.needs_submodules(local), "present in the archive")
        self.assertFalse(self.needs_submodules(
            local + "require example.com/b v1.0.0 // => ../upstream\n"), "only a comment")
        self.assertFalse(self.needs_submodules(
            "replace example.com/a => example.com/fork v1.0.0\n"), "not a path")


class LockSourceTests(TempDirTests):
    SOURCE = {"owner": "pulumi", "repo": "pulumi-aaa", "rev": "v2.0.0",
              "fetchSubmodules": False, "hash": "sha256-S", "vendorHash": "sha256-V"}

    def setUp(self):
        super().setUp()
        self.write("uv.lock", "version = 1\n")
        self.version = "2.0.0"

    def run_lock(self, origin, *flags, resolved=None):
        self.write("Pulumi.yaml", "name: x\n" + (
            f"pulumi2nix: {{providers: {{aaa: {{from: {origin}}}}}}}\n" if origin else ""))
        spec = lock.PluginSpec("pulumi-aaa", self.version, "aaa", self.version)
        with mock.patch.object(lock, "resolve_plugin_specs", return_value=[spec]), \
                mock.patch.object(lock, "resolve_hashes") as self.release, \
                mock.patch.object(lock, "resolve_source",
                                  return_value=resolved or self.SOURCE) as self.source:
            return lock.main(["--uv-lock", str(self.dir / "uv.lock"), "--no-index",
                              "-o", str(self.dir / "pulumi-lock.json"), *flags])

    def locked(self):
        return json.loads((self.dir / "pulumi-lock.json").read_text())["plugins"]["aaa"]

    def test_unset_locks_the_release_and_records_no_origin(self):
        self.assertEqual(self.run_lock(None), 0)
        self.release.assert_called_once()
        self.assertNotIn("from", self.locked())
        self.assertNotIn("source", self.locked())

    def test_source_locks_source_only(self):
        self.assertEqual(self.run_lock("source"), 0)
        self.release.assert_not_called()
        self.assertEqual(self.locked()["from"], "source")
        self.assertEqual(self.locked()["source"], self.SOURCE)

    def test_nix_locks_no_hashes(self):
        self.assertEqual(self.run_lock("nix"), 0)
        self.release.assert_not_called()
        self.source.assert_not_called()
        self.assertEqual(self.locked()["from"], "nix")

    def test_source_is_kept_for_the_same_version(self):
        self.run_lock("source")
        self.assertEqual(self.run_lock("source"), 0)
        self.source.assert_not_called()
        self.assertEqual(self.run_lock("source", "--refresh-source"), 0)
        self.source.assert_called_once()

    def test_source_is_recomputed_for_a_new_version(self):
        self.run_lock("source")
        self.version = "2.1.0"
        new = {**self.SOURCE, "rev": "v2.1.0", "hash": "sha256-NEW"}
        self.assertEqual(self.run_lock("source", resolved=new), 0)
        self.assertEqual(self.locked()["source"], new)

    def test_check_never_computes_source(self):
        self.assertEqual(self.run_lock("source", "--check"), 1)
        self.source.assert_not_called()
        self.run_lock("source")
        self.assertEqual(self.run_lock("source", "--check"), 0)
        self.source.assert_not_called()

    def test_check_with_refresh_verifies_source(self):
        self.run_lock("source")
        changed = {**self.SOURCE, "hash": "sha256-OTHER"}
        self.assertEqual(self.run_lock("source", "--check", "--refresh-source",
                                       resolved=changed), 1)

    def test_check_detects_changed_origin(self):
        self.run_lock("source")
        self.assertEqual(self.run_lock("nix", "--check"), 1)

    def test_unknown_provider_is_an_error(self):
        self.write("Pulumi.yaml", "pulumi2nix: {providers: {typo: {from: nix}}}")
        with mock.patch.object(lock, "resolve_plugin_specs", return_value=[]):
            self.assertEqual(lock.main(["--uv-lock", str(self.dir / "uv.lock"),
                                        "-o", str(self.dir / "out.json")]), 2)
        self.assertFalse((self.dir / "out.json").exists())


if __name__ == "__main__":
    unittest.main()
