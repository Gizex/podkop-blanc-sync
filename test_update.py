import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import manage, update


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for name, path in (("CACHE", self.root / "cache"), ("VERSION", self.root / "VERSION")):
            mock = patch.object(update, name, path)
            mock.start()
            self.addCleanup(mock.stop)
        update.VERSION.write_text("v1.2.0-dev\n")
        package = self.root / "perekop.json"
        subprocess.run([sys.executable, "-B", "scripts/update.py", "v1.2.0", package], check=True)
        self.data = package.read_bytes()
        self.asset = {"name": "perekop.json", "digest": "sha256:" + hashlib.sha256(self.data).hexdigest()}
        self.release = {"tag_name": "v1.2.0", "draft": False, "prerelease": False,
                        "body": "Changes", "assets": [self.asset]}

    def fetch(self, url):
        if url == update.API:
            return json.dumps(self.release).encode()
        self.assertEqual(url, "https://github.com/Gizex/podkop-blanc-sync/releases/download/v1.2.0/perekop.json")
        return self.data

    def test_only_explicit_install(self):
        with patch.object(update, "fetch", side_effect=self.fetch) as fetch, patch.object(manage, "upgrade") as upgrade:
            self.assertTrue(update.run(manage, scheduled=True))
            self.assertTrue(update.run(manage, scheduled=True))
            fetch.assert_called_once_with(update.API)
            upgrade.assert_not_called()
            self.assertTrue(update.status()["available"])
            self.assertTrue(update.run(manage, "v1.2.0"))
            root, files, tag = upgrade.call_args.args
            self.assertEqual(root, Path("/"))
            self.assertEqual(tag, "v1.2.0")
            self.assertEqual(files.keys(), manage.FILES.keys())
            manage.payload(self.root, files)
            self.assertEqual((self.root / manage.VERSION).read_text().strip(), tag)
            update.VERSION.write_text(tag)
            self.assertFalse(update.status()["available"])

    def test_no_downgrade_or_unstable_release(self):
        self.assertGreater(update.number("v1.10.0"), update.number("v1.9.9"))
        with patch.object(update, "fetch", side_effect=self.fetch):
            for tag in ("v1.1.0", "v1.2.0-dev", "v1.3.0-rc1", "../untrusted"):
                self.release["tag_name"] = tag
                update.run(manage)
                self.assertFalse(update.status()["available"])
            self.release.update(tag_name="v2.0.0", prerelease=True)
            self.assertFalse(update.run(manage))
            self.release.update(prerelease=False, assets=[])
            self.assertFalse(update.run(manage))

    def test_unconfirmed_changed_and_corrupt_asset(self):
        with patch.object(update, "fetch", side_effect=self.fetch), patch.object(manage, "upgrade") as upgrade:
            self.assertFalse(update.run(manage, "v1.2.0"))
            self.assertTrue(update.run(manage))
            self.data += b" "
            self.assertFalse(update.run(manage, "v1.2.0"))
            self.asset["digest"] = "sha256:" + hashlib.sha256(self.data).hexdigest()
            self.assertFalse(update.run(manage, "v1.2.0"))
            upgrade.assert_not_called()

    def test_offline(self):
        with patch.object(update, "fetch", side_effect=TimeoutError) as fetch:
            self.assertFalse(update.run(manage))
            self.assertEqual(update.status()["error"], "check")
            update.run(manage, scheduled=True)
            fetch.assert_called_once()

    def test_bad_cache_does_not_block_status(self):
        for data in ([], {"attempt": "bad"}, {"attempt": 1, "digest": "x"}):
            update.CACHE.write_text(json.dumps(data))
            self.assertFalse(update.status()["available"])
