"""Exercise the installer against a temporary OpenWrt filesystem."""
import fcntl
import hashlib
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
        self.binary = self.root / "usr/bin/podkop"
        self.native = self.root / "www/luci-static/resources/view/podkop/main.js"
        self.podkop_config = self.root / "etc/config/podkop"
        manage.atomic_write(self.binary, b"existing Podkop", 0o755)
        manage.atomic_write(self.native, b"native view", 0o644)
        manage.atomic_write(self.podkop_config, b"Podkop settings", 0o600)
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

    def test_fresh_podkop_install(self):
        self.binary.unlink()
        self.podkop_config.unlink()
        script = b"#!/bin/sh\n"

        def simulate(args, **kwargs):
            if args[0] == "wget":
                self.assertEqual(args[-1], manage.PODKOP_INSTALLER)
                args[2].write_bytes(script)
            else:
                self.assertEqual(args[0], "sh")
                self.assertEqual(args[1].read_bytes(), script)
                manage.atomic_write(self.binary, b"installed", 0o755)

        with (
            patch.object(manage, "PODKOP_SHA256", hashlib.sha256(script).hexdigest()),
            patch.object(manage.subprocess, "run", side_effect=simulate) as run,
        ):
            manage.ensure_podkop(self.root)
            manage.ensure_podkop(self.root)
            self.assertEqual(run.call_count, 2)

    def test_podkop_bootstrap_guard(self):
        self.binary.unlink()
        with patch.object(manage.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "Incomplete"):
                manage.ensure_podkop(self.root)
            run.assert_not_called()
            self.podkop_config.unlink()
            run.side_effect = lambda args, **kwargs: args[2].write_bytes(b"unexpected")
            with self.assertRaisesRegex(RuntimeError, "checksum"):
                manage.ensure_podkop(self.root)
            run.assert_called_once()

    def test_lifecycle(self):
        with patch.object(manage, "subprocess", wraps=subprocess) as processes:
            processes.run.return_value = subprocess.CompletedProcess([], 0, b"podkop.subscriptions\n")
            manage.run(self.root, "install", defer=True)
            processes.run.assert_any_call([self.plugin, "migrate"], timeout=30, check=True)
        self.assertEqual(self.plugin.stat().st_mode & 0o777, 0o755)
        self.assertTrue((self.root / manage.SHARE / "routes.py").is_file())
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
        self.assertFalse((self.root / manage.SHARE / "routes.py").exists())
        self.assertEqual(self.binary.read_bytes(), b"existing Podkop")
        self.assertEqual(self.native.read_bytes(), b"native view")
        self.assertEqual(self.podkop_config.read_bytes(), b"Podkop settings")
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

    def prepare_upgrade(self):
        (self.root / manage.INSTALL_LOCK).parent.mkdir(parents=True)
        manage.payload(self.root)
        (self.root / manage.VERSION).write_text("v1.1.0\n")
        files = {item: (self.root / item).read_bytes() for item in manage.FILES}
        files[manage.VERSION] = b"v1.2.0\n"
        files[manage.PLUGIN] += b"\n# updated\n"
        manage.atomic_write(self.root / "ubus", b"""#!/bin/sh
case "$1 $2 $3" in
  "list podkop.subscriptions ") echo podkop.subscriptions ;;
  "call podkop.subscriptions status")
    version=${TEST_RPC_VERSION:-$(cat "$(dirname "$0")/usr/share/podkop-subscriptions/VERSION")}
    printf '{"ok":true,"busy":true,"software":{"current":"%s"}}' "$version" ;;
  *) exit 1 ;;
esac
""", 0o755)
        return files

    def test_upgrade_only_changes_code(self):
        files = self.prepare_upgrade()
        old = self.plugin.read_bytes()
        with patch.object(manage, "service") as service:
            manage.upgrade(self.root, files, "v1.2.0")
            service.assert_called_once_with(self.root, "rpcd", "reload")
        self.assertEqual(self.plugin.read_bytes(), files[manage.PLUGIN])
        self.assertEqual(self.plugin.stat().st_mode & 0o777, 0o755)
        saved = self.root / manage.DATA / ".code-rollback"
        self.assertEqual((saved / manage.PLUGIN).read_bytes(), old)
        self.assertFalse((saved / manage.CONFIG).exists())
        self.assertEqual(self.config.read_text(), "existing")
        self.assertEqual(self.profile.read_text(), "profile")
        self.assertEqual(self.tab.read_text(), self.original)
        self.assertEqual(self.binary.read_bytes(), b"existing Podkop")
        self.assertEqual(self.native.read_bytes(), b"native view")
        self.assertEqual(self.podkop_config.read_bytes(), b"Podkop settings")

    def test_upgrade_validation(self):
        files = self.prepare_upgrade()
        old = self.plugin.read_bytes()
        for invalid in [
            {**files, manage.CONFIG: b"replace"},
            {**files, manage.VERSION: b"v0.1.0"},
            {**files, manage.PLUGIN: b"def"},
            {**files, f"{manage.SHARE}/presets/blanc.json": b"{"},
            {k: v for k, v in files.items() if k != manage.CLI},
        ]:
            with self.assertRaises((ValueError, SyntaxError)):
                manage.upgrade(self.root, invalid, "v1.2.0")
        with (self.root / manage.INSTALL_LOCK).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                manage.upgrade(self.root, files, "v1.2.0")
        self.legacy.unlink()
        self.legacy.symlink_to(self.binary)
        with self.assertRaisesRegex(ValueError, "Invalid installation"):
            manage.upgrade(self.root, files, "v1.2.0")
        self.assertEqual(self.plugin.read_bytes(), old)
        self.assertEqual(self.binary.read_bytes(), b"existing Podkop")

    def test_upgrade_rolls_back_unhealthy_rpc(self):
        files = self.prepare_upgrade()
        old = {item: (self.root / item).read_bytes() for item in manage.FILES}
        with patch.dict(os.environ, TEST_RPC_VERSION="v1.1.0"), self.assertRaisesRegex(RuntimeError, "health check"):
            manage.upgrade(self.root, files, "v1.2.0")
        self.assertEqual({item: (self.root / item).read_bytes() for item in manage.FILES}, old)
        self.assertEqual(self.tab.read_text(), self.original)
        with patch.object(manage, "service", side_effect=OSError("rpcd unavailable")):
            with self.assertRaises(manage.RollbackError):
                manage.upgrade(self.root, files, "v1.2.0")
        self.assertEqual(self.plugin.read_bytes(), old[manage.PLUGIN])

    def test_rollback_continues_after_one_failed_restore(self):
        files = self.prepare_upgrade()
        old = self.plugin.read_bytes()
        replace = Path.replace

        def fail_restore(path, target):
            if ".backup-" in str(path) and target == self.root / next(reversed(manage.FILES)):
                raise OSError("restore failed")
            return replace(path, target)

        with patch.object(Path, "replace", fail_restore), patch.dict(os.environ, TEST_RPC_VERSION="v1.1.0"):
            with self.assertRaises(manage.RollbackError):
                manage.upgrade(self.root, files, "v1.2.0")
        self.assertEqual(self.plugin.read_bytes(), old)
        self.assertEqual((self.root / manage.VERSION).read_text().strip(), "v1.1.0")

    def test_upgrade_rolls_back_partial_write(self):
        files = self.prepare_upgrade()
        old = self.plugin.read_bytes()
        replace = Path.replace

        def fail_version(path, target):
            if target == self.root / manage.VERSION:
                self.assertEqual(self.plugin.read_bytes(), files[manage.PLUGIN])
                raise OSError("write failed")
            return replace(path, target)

        with patch.object(Path, "replace", fail_version), self.assertRaisesRegex(OSError, "write failed"):
            manage.upgrade(self.root, files, "v1.2.0")
        self.assertEqual(self.plugin.read_bytes(), old)
        self.assertEqual((self.root / manage.VERSION).read_text(), "v1.1.0\n")
        self.assertEqual(self.config.read_text(), "existing")


if __name__ == "__main__":
    unittest.main()
