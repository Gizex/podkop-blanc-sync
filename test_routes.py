import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from backend import routes


class RoutesTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.engine = Mock()
        self.engine.SyncError = RuntimeError
        self.engine.failure.side_effect = lambda e: {"ok": False, "message": str(e)}
        self.engine.PODKOP_UCI = Path(root.name) / "podkop"
        self.engine.PODKOP_UCI.write_text("original")
        self.engine.backup_config.return_value = self.engine.PODKOP_UCI
        self.rules = (["telegram"], ["example.org"], "text", "example.org")
        self.payload = {"revision": routes._revision(self.rules), "services": ["discord"],
                        "domains": ["new.org"]}
        for name, value in [("_read", self.rules), ("_services", ["telegram", "discord", "youtube", "russia_inside"])]:
            mocker = patch.object(routes, name, return_value=value)
            self.addCleanup(mocker.stop)
            setattr(self, name, mocker.start())

    def test_reject_bad_or_stale_rules_before_write(self):
        for update in ({"revision": "old"}, {"services": ["unknown"]},
                       {"services": ["russia_inside", "youtube"]}, {"domains": ["192.0.2.1"]},
                       {"domains": ["https://sample.org"]}, {"services": [], "domains": []}):
            with self.subTest(update=update):
                self.assertFalse(routes.apply({**self.payload, **update}, self.engine)["ok"])
        self.engine.uci.assert_not_called()
        self.engine.reload_or_restore.assert_not_called()

    def test_protect_unlisted_services_and_inactive_text(self):
        for rules in [(["hidden"], [], "disabled", ""), ([], [], "disabled", "old.example")]:
            self._read.return_value = rules
            payload = dict(self.payload, revision=routes._revision(rules))
            self.assertFalse(routes.apply(payload, self.engine)["ok"])
        self.engine.uci.assert_not_called()

    def test_noop_does_not_reload(self):
        data = dict(self.payload, services=["telegram"], domains=["example.org"])
        self.assertFalse(routes.apply(data, self.engine)["changed"])
        self.engine.backup_config.assert_not_called()

    def test_comments_and_spacing_survive_round_trip(self):
        raw = "// группа\n\nexample.org  // сайт\n"
        current = (["telegram"], ["example.org"], "text", raw)
        self._read.return_value = current
        status = routes.status()
        self.assertEqual(status["domain_text"], raw)
        self.assertEqual(status["domain_mode"], "text")
        payload = dict(revision=status["revision"], services=["telegram"], domain_text=raw)
        self.assertFalse(routes.apply(payload, self.engine)["changed"])
        edited = raw.replace("сайт", "другой комментарий")
        self._read.side_effect = [current, (*current[:3], edited)]
        self.assertTrue(routes.apply(dict(payload, domain_text=edited), self.engine)["changed"])
        self.assertEqual(self.engine.uci.call_args_list[0].args[-1],
                         "podkop.main.user_domains_text=" + edited)

    def test_reject_invalid_text_before_write(self):
        for raw in (None, [], "// нет доменов", "https://site.org", "a.org,b.org/path",
                    "a.org\x00", "a.org\tb.org", "127.0.0.1 // IP"):
            with self.subTest(raw=raw):
                data = dict(revision=self.payload["revision"], services=["telegram"], domain_text=raw)
                self.assertFalse(routes.apply(data, self.engine)["ok"])
        self.engine.uci.assert_not_called()

    def test_dynamic_layout_and_hidden_text(self):
        rules = (["telegram"], ["a.org", "b.org"], "dynamic", "hidden.org")
        self._read.return_value = rules
        self.assertEqual(routes.status()["domain_text"], "a.org\nb.org")
        self.assertEqual(routes._domain_update(rules, {"domain_text": "a.org"}, self.engine),
                         (["a.org"], "dynamic", "hidden.org"))
        data = {"domain_text": "// test\na.org, b.org\n"}
        with self.assertRaises(RuntimeError):
            routes._domain_update(rules, data, self.engine)
        self.assertEqual(routes._domain_update((*rules[:3], ""), data, self.engine),
                         (rules[1], "text", data["domain_text"]))

    def test_legacy_reordered_domains_keep_comments(self):
        rules = ([], ["a.org", "b.org"], "text", "a.org // one\nb.org")
        self.assertEqual(routes._domain_update(rules, {"domains": ["c.org", "a.org"]}, self.engine),
                         (["a.org", "c.org"], "text", "a.org // one\nc.org"))

    def test_verify_before_replacing_config(self):
        # Reading the old list from a clean delta must fail verification.
        self.assertFalse(routes.apply(self.payload, self.engine)["ok"])
        self.engine.replace_config.assert_not_called()

    def test_restore_selection_even_after_failed_reload(self):
        self._read.side_effect = [self.rules, (["discord"], ["new.org"], "text", "new.org")]
        self.engine.selector_now.return_value = "main-3-out"
        self.engine.reload_or_restore.side_effect = RuntimeError("rollback")
        self.assertFalse(routes.apply(self.payload, self.engine)["ok"])
        self.engine.hold_selector.assert_called_once_with("main-3-out", after_reload=True)


class DomainTextTest(unittest.TestCase):
    def test_preserve_comments_on_removal(self):
        text = "// Services\nold.org, keep.org // routes\n\nother.org"
        self.assertEqual(routes._edit_text(text, ["keep.org", "other.org", "new.org"]),
                         "// Services\nkeep.org // routes\n\nother.org\nnew.org")

    def test_read_only_main_rules(self):
        text = ("podkop.main=section\npodkop.main.connection_type='proxy'\n"
                "podkop.main.community_lists='telegram' 'discord'\n"
                "podkop.main.user_domain_list_type='text'\n"
                "podkop.main.user_domains_text='// comment\none.org, two.org // three.org'\n"
                "podkop.main.urltest_proxy_links='secret'\n")
        with patch.object(routes.subprocess, "check_output", return_value=text):
            services, domains, _, raw = routes._read()
        self.assertEqual(services, ["telegram", "discord"])
        self.assertEqual(domains, ["one.org", "two.org"])
        self.assertNotIn("secret", raw)
