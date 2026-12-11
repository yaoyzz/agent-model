"""Checks catalog/agent-model.yaml with Hermes' own catalog loader.

Needs Hermes importable (``hermes_cli.plugin_catalog``); skipped otherwise. The pinned ``sha`` is
checked against this checkout when git is available (the commit must exist and be an ancestor).
"""

import logging
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "catalog" / "agent-model.yaml"

try:
    import hermes_yaml as yaml
    from hermes_cli.plugin_catalog import entry_from_mapping, load_catalog
    HAVE_HERMES = True
except Exception:  # pragma: no cover - depends on the environment
    HAVE_HERMES = False


def _manifest() -> dict:
    out = {}
    for line in (ROOT / "plugin.yaml").read_text(encoding="utf-8").splitlines():
        m = re.match(r'^(\w+):\s*"?([^"#]*?)"?\s*$', line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


@unittest.skipUnless(HAVE_HERMES, "Hermes (hermes_cli.plugin_catalog) is not importable")
class CatalogEntryTests(unittest.TestCase):
    def setUp(self):
        self.raw = yaml.safe_load(ENTRY.read_text(encoding="utf-8"))

    def test_hermes_loader_accepts_it_without_warnings(self):
        with self.assertNoLogs("hermes_cli.plugin_catalog", level=logging.WARNING):
            entry = entry_from_mapping(self.raw, ENTRY.name)
        self.assertIsNotNone(entry)
        assert entry is not None
        # Every optional field survived validation (nothing was silently dropped).
        self.assertEqual(entry.version, self.raw["version"])
        self.assertEqual(entry.image, self.raw["image"])
        self.assertEqual(entry.screenshots, self.raw["screenshots"])
        self.assertEqual(entry.category, "models")
        self.assertEqual(entry.tier, "community")
        # ...and the directory loader picks it up the way hermes-agent/plugin-catalog/ would.
        tmp = Path(tempfile.mkdtemp())
        try:
            shutil.copy(ENTRY, tmp / ENTRY.name)
            self.assertEqual([e.name for e in load_catalog(tmp)], ["agent-model"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_matches_the_plugin(self):
        manifest = _manifest()
        self.assertEqual(self.raw["name"], manifest["name"])
        self.assertEqual(self.raw["requires_hermes"], manifest["requires_hermes"])
        caps = self.raw["capabilities"]
        # plugin.yaml declares no tools / hooks / env, and __init__.register adds nothing.
        self.assertEqual(caps, {"provides_tools": [], "provides_hooks": [], "provides_middleware": [], "requires_env": []})
        self.assertLessEqual(len(self.raw["screenshots"]), 6)

    def test_urls_pinned_to_the_entry_sha(self):
        sha = self.raw["sha"]
        for url in [self.raw["image"], self.raw["docs_url"], *self.raw["screenshots"]]:
            self.assertIn(f"/{sha}/", url)

    def test_sha_is_in_this_history_with_its_files(self):
        if shutil.which("git") is None or not (ROOT / ".git").exists():
            self.skipTest("git checkout not available")
        sha = self.raw["sha"]
        git = ["git", "-C", str(ROOT)]
        ok = subprocess.run(git + ["merge-base", "--is-ancestor", sha, "HEAD"], capture_output=True)
        self.assertEqual(ok.returncode, 0, f"{sha} is not an ancestor of HEAD")
        files = subprocess.run(git + ["ls-tree", "-r", "--name-only", sha], capture_output=True, text=True).stdout.split()
        for url in [self.raw["image"], *self.raw["screenshots"]]:
            self.assertIn(url.split(f"/{sha}/", 1)[1], files)
        # The entry's version label is the plugin.yaml version AT the pinned commit.
        pinned = subprocess.run(git + ["show", f"{sha}:plugin.yaml"], capture_output=True, text=True).stdout
        self.assertIn(f'version: "{self.raw["version"]}"', pinned)
        self.assertIn(f"name: {self.raw['name']}", pinned)


if __name__ == "__main__":
    unittest.main()
