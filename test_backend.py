import fcntl
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock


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
        groups = self.api.inventory(["main"], [self.api.validate(self.item)])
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
