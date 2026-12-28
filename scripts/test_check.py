"""Exercise the release gate without creating a real tag or a live integration."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import check


class ReleaseGate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patched = patch.object(check, "ROOT", self.root)
        patched.start()
        self.addCleanup(patched.stop)
        for file in ("LICENSE", "README.md", "SECURITY.md", "THIRD_PARTY.md", "docs/RELEASES.md"):
            self.write(file, "sample")
        self.write("hacs.json", '{"name":"Test","homeassistant":"2026.11.0"}')

    def write(self, name, data):
        file = self.root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(data, encoding="utf-8")

    def fixture(self):
        folder = f"custom_components/{check.DOMAIN}/"
        manifest = {
            "domain": check.DOMAIN,
            "name": "Test",
            "version": "1.2.3",
            "documentation": "example",
            "issue_tracker": "example",
            "codeowners": ["@example"],
            "config_flow": True,
        }
        self.write(folder + "manifest.json", json.dumps(manifest))
        for file in ("__init__.py", "config_flow.py", "translations/en.json",
                     "translations/es.json", "brand/icon.png"):
            self.write(folder + file, "{}")
        for file in ("requirements-test.txt", "releases/1.2.3.md", "tests/test_sample.py"):
            self.write(file, "sample")

    def test_bootstrap_cannot_ship(self):
        check.check()
        with self.assertRaises(SystemExit):
            check.check("1.2.3")

    def test_version(self):
        self.fixture()
        check.check("1.2.3")
        for invalid in ("1.2.4", "v1.2.3", "", "1.2.3b1"):
            with self.subTest(version=invalid), self.assertRaises(SystemExit):
                check.check(invalid)

    def test_no_notes(self):
        self.fixture()
        (self.root / "releases/1.2.3.md").unlink()
        with self.assertRaises(SystemExit):
            check.check("1.2.3")

    def test_second_domain(self):
        self.fixture()
        self.write("custom_components/other/__init__.py", "{}")
        with self.assertRaises(SystemExit):
            check.check("1.2.3")


if __name__ == "__main__":
    unittest.main()
