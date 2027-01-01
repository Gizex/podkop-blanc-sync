import fcntl
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch


class BridgeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        loader = SourceFileLoader("bridge", "backend/podkop.subscriptions")
        self.api = api = module_from_spec(spec_from_loader("bridge", loader))
        loader.exec_module(api)
        api.ROOT = root
        api.PRESETS = Path("presets")
        api.software = Mock()
        api.software.return_value.status.return_value = {"current": "v1.2.0-dev", "available": False}
        api.CONFIG = root / "config"
        api.LOCK = root / "lock"
        api.STATE = root / "status"
        api.section_modes = lambda: {"main": "urltest"}
        api.ENGINE = Path("podkop-blanc-sync.py")
        self.engine = api.load_engine()
        api.load_engine = lambda: self.engine
        self.engine.read_uci_links = Mock(return_value=[])
        self.engine.clash_proxies = Mock(return_value={})
        api.configs = lambda: {}
        self.item = {"id": "blanc", "url": "https://example.invalid/private"}

    def test_url_is_private(self):
        api = self.api
        api.dispatch("save", self.item)
        self.assertEqual(api.url_file("blanc").stat().st_mode & 0o777, 0o600)
        self.assertNotIn("private", api.CONFIG.read_text())
        api.configs = lambda: {"blanc": api.validate(self.item)}
        result = api.dispatch("status", {})
        self.assertTrue(result["subscriptions"][0]["has_url"])
        self.assertNotIn("private", json.dumps(result))
        api.dispatch("save", {"id": "blanc", "url": ""})
        self.assertEqual(api.url_file("blanc").read_text().strip(), self.item["url"])

    def test_rejects_bad_input_before_writes(self):
        for change in ({"id": "../test"}, {"url": "http://example.invalid"},
                       {"section": "test"}, {"min_kept": 0}, {"prefix": "HoneyHole"},
                       {"interval_minutes": 1}, {"transports": ["invalid"]}):
            with self.subTest(change=change), self.assertRaises(self.api.Invalid):
                self.api.dispatch("save", {**self.item, **change})
        self.assertFalse(self.api.CONFIG.exists())

    def test_lock_covers_mutations(self):
        with self.api.LOCK.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertTrue(self.api.dispatch("status", {})["busy"])
            with self.assertRaises(self.api.Invalid):
                self.api.dispatch("save", self.item)

    def test_import_no_secret_and_duplicate_prefix(self):
        api = self.api
        api.dispatch("import_config", {"subscriptions": [self.item]})
        self.assertFalse(api.url_file("blanc").exists())
        self.assertIn('"enabled":false', api.CONFIG.read_text())
        with self.assertRaises(api.Invalid):
            api.dispatch("import_config", {"subscriptions": [self.item, {"id": "other2"}]})

    def test_migrate_once(self):
        api = self.api
        api.url_file("blanc").write_text(self.item["url"])
        api.migrate()
        first = api.CONFIG.read_text()
        self.assertIn("BlancVPN", first)
        self.assertNotIn("SiriusVPN", first)
        api.url_file("sirius").write_text(self.item["url"])
        api.migrate()
        self.assertEqual(api.CONFIG.read_text(), first)

    def test_preview_is_ephemeral(self):
        api = self.api
        def inspect(rows, method):
            self.assertEqual(method, "preview")
            self.assertEqual(Path(rows[0]["url_file"]).read_text().strip(), self.item["url"])
            return {"blanc": {"ok": True, "kept": 7}}
        engine = Mock()
        engine.sync_subscriptions.side_effect = inspect
        api.load_engine = lambda: engine
        self.assertTrue(api.worker({"rows": [{"id": "blanc"}], "method": "preview",
                                    "url": self.item["url"]}))
        self.assertFalse(api.url_file("blanc").exists())
        self.assertNotIn("private", api.STATE.read_text())
        self.assertEqual(api.state()["previews"]["blanc"]["kept"], 7)

    def test_existing_groups_and_stale_selection(self):
        engine = self.engine
        names = ["BlancVPN", "SiriusVPN", "HoneyHole"]
        links = ["vless://private@example.invalid:443#" + name + " · City" for name in names]
        engine.read_uci_links.return_value = links
        engine.clash_proxies.return_value = {"proxies": {
            "main-out": {"now": "main-urltest-out", "all": ["main-2-out", "main-urltest-out"]},
            "main-urltest-out": {"now": "main-2-out"},
            "main-2-out": {"history": [{"delay": 43}]},
        }}
        groups = self.api.inventory(["main"], [self.api.validate(self.item)], engine, engine.clash_proxies())
        self.assertEqual([g["prefix"] for g in groups], names)
        self.assertEqual([g["subscription"] for g in groups], ["blanc", "", ""])
        self.assertNotIn("private", json.dumps(groups))
        node = groups[1]["servers"][0]
        self.assertTrue(node["active"])
        self.assertEqual(node["delay"], 43)
        engine.set_selector = Mock(return_value=True)
        engine.selector_now = Mock(return_value=node["tag"])
        self.api.select_server({**node, "section": "main"})
        engine.set_selector.assert_called_once_with("main-2-out", "main")
        links.pop(0)
        with self.assertRaises(self.api.Invalid):
            self.api.select_server({**node, "section": "main"})
        self.assertEqual(engine.set_selector.call_count, 1)

    def test_dns_server_address_is_not_an_answer(self):
        config = {"inbounds": [{"listen": "127.0.0.42", "listen_port": 53}]}
        with patch.object(self.api.subprocess, "run") as run:
            run.return_value = Mock(returncode=0, stdout=b"Address: 127.0.0.42:53\n")
            self.assertFalse(self.api.check_dns(config))
            run.return_value.stdout += b"Name: example.org\nAddress: 192.0.2.1\n"
            self.assertTrue(self.api.check_dns(config))

    def test_status_diagnostics_are_local_and_redacted(self):
        job = "*/5 * * * * /usr/libexec/rpcd/podkop.subscriptions tick\n"
        files = {"/lib/apk/db/installed": "P:podkop\nV:0.7-r1\nP:podkop-engine\nV:1.14-r2\n",
                 "/etc/os-release": 'VERSION_ID="25.12.7"\n', "/proc/uptime": "42.39 23.00",
                 "/proc/meminfo": "MemTotal:  512 kB\nMemAvailable: 200 kB\n",
                 "/var/run/crond.pid": "39\n", "/proc/39/comm": "crond\n", "/etc/crontabs/root": job}
        config = {"dns": {"servers": [{"type": "fakeip"}], "rules": [{}]},
                  "route": {"rules": [{}, {}], "rule_set": [{"url": "private"}]}}
        self.engine.read_uci_links.return_value = [
            "vless://private@example.invalid:443?type=splithttp&security=reality#City",
            "vless://private@example.invalid:443?type=private&security=private#City"]
        with patch.object(self.api, "read_optional", lambda path: files.get(path, "")), \
                patch.object(self.api, "runtime", return_value=config) as runtime:
            status = self.api.dispatch("status", {})
            runtime.assert_called_once()
            self.assertEqual(status["diagnostics"], {
                "openwrt": "25.12.7", "podkop": "0.7-r1", "engine": "1.14-r2", "uptime": 42,
                "memory_total": 524288, "memory_available": 204800, "cron": True, "proxy_mode": "urltest",
                "dns_mode": "FakeIP", "dns_rules": 1, "route_rules": 2, "rule_sets": 1})
            self.assertEqual([s["transport"] for s in status["groups"][0]["servers"]], ["XHTTP · Reality", ""])
            self.assertNotIn("private", json.dumps(status))
            files["/etc/crontabs/root"] = job * 2
            self.assertFalse(self.api.diagnostic_summary({}, None)["cron"])
            files.clear()
            missing = self.api.diagnostic_summary({}, None)
            self.assertFalse(missing.pop("cron"))
            self.assertTrue(all(value is None for value in missing.values()))

    def test_diagnostics_include_manual_servers(self):
        engine = self.engine
        engine.read_uci_links.return_value = ["vless://private@example.invalid:443#Manual"]
        engine.clash_proxies.return_value = {"proxies": {
            "main-out": {"now": "main-1-out", "all": ["main-1-out"]}}}
        engine.clash_base = Mock(return_value="http://localhost")
        engine.probe_delays = Mock(return_value={"main-1-out": 28})
        self.assertTrue(self.api.worker({"method": "probe", "rows": []}))
        status = self.api.dispatch("status", {})
        self.assertEqual(status["overview"]["healthy"], 1)
        self.assertEqual(status["overview"]["delay"], 28)
        self.assertNotIn("private", json.dumps(status))
        with patch.object(self.api, "check_dns", return_value=False):
            self.assertFalse(self.api.worker({"method": "probe", "rows": []}))
        self.assertIn("DNS FAIL · HTTPS 1/1", self.api.state()["events"][0]["message"])

    def test_runtime_fallback_diagnostics_do_not_expose_config_secrets(self):
        from test_runtime_config import fixture
        engine = self.engine
        config = fixture()
        current = self.api.ROOT / "current.json"
        current.write_text(json.dumps(config))
        stale = self.api.ROOT / "stale.json"
        stale.write_text(json.dumps({"dns": {"rules": [{}] * 9}}))
        paths = {"sing-box.main.conffile": str(self.api.ROOT / "missing.json"),
                 "podkop.settings.config_path": str(current)}
        with (patch.object(engine, "uci", side_effect=lambda *args: paths[args[-1]]),
              patch.object(engine, "SING_BOX_CONFIG", stale),
              patch.object(self.api, "read_optional", return_value=""),
              patch.object(self.api, "load_routes") as routes):
            routes.return_value.status.return_value = {"available": False}
            self.assertEqual(self.api.runtime(engine), config)
            status = self.api.dispatch("status", {})
            self.assertEqual(status["diagnostics"]["dns_mode"], "FakeIP")
            self.assertEqual(status["diagnostics"]["dns_rules"], 1)
            self.assertEqual(status["diagnostics"]["route_rules"], 1)
            self.assertEqual(status["diagnostics"]["rule_sets"], 1)
            serialized = json.dumps(status)
            for value in (config["experimental"]["clash_api"]["secret"],
                          config["outbounds"][0]["uuid"], config["outbounds"][0]["server"],
                          config["route"]["rule_set"][0]["url"], str(current)):
                self.assertNotIn(value, serialized)
            current.unlink()
            status = self.api.dispatch("status", {})
            self.assertIsNone(status["diagnostics"]["dns_rules"])

    def test_update_requires_advertised_version(self):
        with patch.object(self.api.subprocess, "Popen") as spawn:
            with self.assertRaises(self.api.Invalid):
                self.api.dispatch("update", {"version": "v1.2.0"})
            self.api.software.return_value.status.return_value.update(available=True, latest="v1.2.0", digest="confirmed")
            for payload in ({}, {"version": "v1.1.0"}, {"version": "v1.2.0", "digest": "changed"},
                            {"version": "v1.2.0", "digest": "confirmed", "url": "https://example.org"}):
                with self.assertRaises(self.api.Invalid):
                    self.api.dispatch("update", payload)
            spawn.assert_not_called()
            self.assertTrue(self.api.dispatch("update", {"version": "v1.2.0", "digest": "confirmed"})["ok"])
            spawn.assert_called_once()
