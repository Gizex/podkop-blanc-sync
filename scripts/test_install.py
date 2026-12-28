"""Exercise the installer against a temporary OpenWrt filesystem."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import manage


class Installation(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.tab = self.root / manage.CRONTAB
        self.legacy = self.root / manage.CLI
        self.profile = self.root / manage.DATA / "client.json"
        self.plugin = self.root / manage.PLUGIN
        self.config = self.root / manage.CONFIG
        self.original = "0 0 * * * /bin/backup\n*/5 * * * * /usr/bin/podkop-blanc-sync\n"
        for path, data in ((self.tab, self.original), (self.legacy, "legacy script"),
                           (self.profile, "profile"), (self.config, "existing")):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(data)
        for service in ["cron", "rpcd"]:
            manage.atomic_write(self.root / "etc/init.d" / service, b"#!/bin/sh\nexit 0\n", 0o755)
        manage.atomic_write(self.root / "ubus", b"#!/bin/sh\necho podkop.subscriptions\n", 0o755)
        env = patch.dict(os.environ, PATH=str(self.root) + ":" + os.environ["PATH"])
        env.start()
        self.addCleanup(env.stop)

    def test_lifecycle(self):
        with patch.object(manage, "subprocess", wraps=subprocess) as processes:
            processes.run.return_value = subprocess.CompletedProcess([], 0, b"podkop.subscriptions\n")
            manage.run(self.root, "install", defer=True)
            processes.run.assert_any_call([self.plugin, "migrate"], timeout=30, check=True)
        self.assertEqual(self.plugin.stat().st_mode & 0o777, 0o755)
        self.assertEqual(self.tab.read_text(), "0 0 * * * /bin/backup\n")
        for _ in range(2):
            manage.run(self.root, "enable")
        self.assertEqual(self.tab.read_text().count(manage.CRON), 1)
        self.config.write_text("modified")
        with self.tab.open("a") as tab:
            tab.write("0 1 * * * /bin/other\n")
        manage.run(self.root, "rollback")
        self.assertEqual(self.legacy.read_text(), "legacy script")
        self.assertEqual(self.config.read_text(), "existing")
        self.assertIn("/bin/other", self.tab.read_text())
        self.assertIn("/usr/bin/podkop-blanc-sync", self.tab.read_text())
        self.assertFalse(self.plugin.exists())
        self.assertEqual(self.profile.read_text(), "profile")

    def test_migration_failure_restores_legacy(self):
        def failure(*args):
            self.config.write_text("partial")
            raise RuntimeError("migration failed")

        with patch.object(manage, "activate", side_effect=failure):
            with self.assertRaisesRegex(RuntimeError, "migration failed"):
                manage.run(self.root, "install")
        self.assertEqual(self.tab.read_text(), self.original)
        self.assertEqual(self.config.read_text(), "existing")
        self.assertEqual(self.legacy.read_text(), "legacy script")
        self.assertFalse(self.plugin.exists())

    def test_reinstall_uninstall(self):
        with patch.object(manage.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"podkop.subscriptions\n")):
            for _ in range(2):
                manage.run(self.root, "install")
            self.assertEqual(self.tab.read_text().count(manage.CRON), 1)
        manage.run(self.root, "uninstall")
        self.assertEqual(self.tab.read_text(), "0 0 * * * /bin/backup\n")
        self.assertFalse(self.plugin.exists())
        self.assertEqual(self.profile.read_text(), "profile")
        self.assertEqual(self.config.read_text(), "existing")


if __name__ == "__main__":
    unittest.main()
