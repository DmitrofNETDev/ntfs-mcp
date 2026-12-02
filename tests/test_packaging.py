"""Plugin, marketplace and package metadata agree with the code."""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from ntfsindex import VERSION  # noqa: E402


def load(*parts):
    with open(os.path.join(HERE, *parts), encoding="utf-8") as f:
        return json.load(f)


class Packaging(unittest.TestCase):
    def test_versions_match(self):
        plugin = load(".claude-plugin", "plugin.json")
        market = load(".claude-plugin", "marketplace.json")
        self.assertEqual(plugin["version"], VERSION)
        entry = [p for p in market["plugins"] if p["name"] == plugin["name"]][0]
        self.assertEqual(entry["version"], VERSION)

    def test_plugin_server_launcher_exists(self):
        plugin = load(".claude-plugin", "plugin.json")
        args = plugin["mcpServers"]["ntfs"]["args"]
        rel = args[-1].replace("${CLAUDE_PLUGIN_ROOT}", "").lstrip("\\/")
        self.assertTrue(os.path.exists(os.path.join(HERE, rel)), rel)

    def test_changelog_has_version(self):
        with open(os.path.join(HERE, "CHANGELOG.md"), encoding="utf-8") as f:
            self.assertIn("## %s " % VERSION, f.read())

    def test_read_only_filter(self):
        from ntfsindex import server
        server.read_only, server._tools = True, None
        try:
            names = set(server.tools())
        finally:
            server.read_only, server._tools = False, None
        self.assertIn("find", names)
        for w in ("write_file", "delete", "move", "batch", "replace_in_files", "open"):
            self.assertNotIn(w, names)


if __name__ == "__main__":
    unittest.main()
