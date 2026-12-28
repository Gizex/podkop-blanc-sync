#!/usr/bin/env python3
"""Тесты чистой логики podkop-blanc-sync. Без сети, UCI и роутера.

Запуск из корня репозитория: python3 -m unittest test_podkop_blanc_sync.py
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).with_name("podkop-blanc-sync.py")


def load_module():
    loader = importlib.machinery.SourceFileLoader("podkop_blanc_sync", str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


sync = load_module()


def uri(name: str, host: str = "h", extra: str = "") -> str:
    return f"vless://u@{host}:443?security=reality&type=tcp&sni=x&sid=1{extra}#" + urllib.parse.quote(name)


class ClashConfigTest(unittest.TestCase):
    def test_custom_path_and_authenticated_clash(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "custom.json"
            config.write_text(json.dumps({"experimental": {"clash_api": {
                "external_controller": "0.0.0.0:9090", "secret": "test-secret"
            }}}))
            def response(request, timeout):
                self.assertEqual(request.get_header("Authorization"), "Bearer test-secret")
                self.assertTrue(request.full_url.startswith("http://127.0.0.1:9090/"))
                value = mock.MagicMock()
                value.__enter__.return_value = value
                value.read.return_value = b'{"delay": 120, "proxies": {}}'
                value.status = 204
                return value
            with (mock.patch.object(sync, "uci", return_value=str(config)) as uci,
                  mock.patch.object(sync.urllib.request, "urlopen", side_effect=response)):
                self.assertEqual(sync.clash_base(), "http://127.0.0.1:9090")
                uci.assert_called_with("get", "sing-box.main.conffile")
                self.assertEqual(sync.clash_proxies()["proxies"], {})
                self.assertEqual(sync.probe_delays(sync.clash_base(), ["main-1-out"]), {"main-1-out": 120})
                self.assertTrue(sync.set_selector("main-1-out"))

    def test_default_config_without_uci(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.json"
            config.write_text('{"experimental":{"clash_api":{"external_controller":":9090"}}}')
            with (mock.patch.object(sync, "SING_BOX_CONFIG", config),
                  mock.patch.object(sync, "uci", side_effect=sync.SyncError("missing"))):
                self.assertEqual(sync.clash_base(), "http://127.0.0.1:9090")
                self.assertEqual(sync.clash_headers(), {})


class SelectorNameTest(unittest.TestCase):
    links = [uri("HoneyHole · FI"), uri("BlancVPN · Цюрих"), uri("SiriusVPN · One")]

    def test_tag_to_name(self) -> None:
        self.assertEqual(sync.name_for_tag("main-urltest-out", self.links), "main-urltest-out")
        self.assertEqual(sync.name_for_tag("main-2-out", self.links), "BlancVPN · Цюрих")

    def test_tag_out_of_range_or_empty(self) -> None:
        self.assertIsNone(sync.name_for_tag("main-9-out", self.links))
        self.assertIsNone(sync.name_for_tag("main-0-out", self.links))
        self.assertIsNone(sync.name_for_tag("garbage", self.links))
        self.assertIsNone(sync.name_for_tag(None, self.links))

    def test_name_survives_reorder(self) -> None:
        shifted = [uri("HoneyHole · FI"), uri("BlancVPN · Берлин"), uri("BlancVPN · Цюрих")]
        self.assertEqual(sync.tag_for_saved("BlancVPN · Цюрих", shifted), "main-3-out")
        self.assertEqual(sync.tag_for_saved("main-urltest-out", shifted), "main-urltest-out")

    def test_missing_name(self) -> None:
        self.assertIsNone(sync.tag_for_saved("BlancVPN · нет такого", self.links))
        self.assertIsNone(sync.tag_for_saved(None, self.links))


class ProbeHostsTest(unittest.TestCase):
    links = [
        uri("HoneyHole · FI", host="9.9.9.9"),
        uri("BlancVPN · A", host="1.1.1.1"),
        uri("BlancVPN · B", host="1.1.1.1"),
        uri("BlancVPN · C", host="2.2.2.2"),
        uri("SiriusVPN · One", host="3.3.3.3"),
    ]

    def run_probe(self, alive_tags: set[str]):
        class Response:
            def __init__(self, delay: int) -> None:
                self.delay = delay

            def __enter__(self):
                return self

            def __exit__(self, *exc) -> None:
                return None

            def read(self) -> bytes:
                return ('{"delay": %d}' % self.delay).encode()

        def fake_urlopen(request, timeout=None):
            tag = request.full_url.split("/proxies/")[1].split("/")[0]
            if tag not in alive_tags:
                raise sync.urllib.error.URLError("timeout")
            return Response(120)

        with (
            mock.patch.object(sync, "clash_base", return_value="http://clash"),
            mock.patch.object(sync, "clash_proxies", return_value={"proxies": {"x": {}}}),
            mock.patch.object(sync.urllib.request, "urlopen", fake_urlopen),
        ):
            return sync.probe_hosts(self.links)

    def test_one_probe_per_host(self) -> None:
        # main-2 и main-3 на одном host: считается один адрес. HoneyHole и Sirius не считаются.
        self.assertEqual(self.run_probe({"main-2-out", "main-4-out"}), (2, 2))

    def test_dead_hosts(self) -> None:
        self.assertEqual(self.run_probe({"main-2-out"}), (1, 2))
        self.assertEqual(self.run_probe(set()), (0, 2))

    def test_clash_down_is_unknown(self) -> None:
        with mock.patch.object(sync, "clash_base", return_value=None):
            self.assertIsNone(sync.probe_hosts(self.links))
        with (
            mock.patch.object(sync, "clash_base", return_value="http://clash"),
            mock.patch.object(sync, "clash_proxies", return_value=None),
        ):
            self.assertIsNone(sync.probe_hosts(self.links))

    def test_no_blanc_nodes(self) -> None:
        with (
            mock.patch.object(sync, "clash_base", return_value="http://clash"),
            mock.patch.object(sync, "clash_proxies", return_value={"proxies": {"x": {}}}),
        ):
            self.assertIsNone(sync.probe_hosts([uri("HoneyHole · FI")]))

    def test_unhealthy_threshold(self) -> None:
        self.assertFalse(sync.is_unhealthy(None))
        self.assertFalse(sync.is_unhealthy((3, 6)))
        self.assertTrue(sync.is_unhealthy((2, 6)))
        self.assertTrue(sync.is_unhealthy((0, 1)))


class FilterTest(unittest.TestCase):
    def test_extra_only_and_dedup(self) -> None:
        good = uri("Blanc Extra · Цюрих", host="1.1.1.1")
        dup = uri("Blanc Extra · Цюрих копия", host="1.1.1.1")
        plain = uri("Blanc · Цюрих обычный", host="2.2.2.2")
        kept, dropped = sync.filter_extra([good, dup, plain])
        self.assertEqual([sync.name_of(u) for u in kept], ["BlancVPN · Blanc Extra · Цюрих"])
        self.assertEqual(len(dropped), 2)

    def test_city_allowlist(self) -> None:
        keep = uri("Blanc Extra · Милан", host="3.3.3.3")
        other = uri("Blanc Extra · Токио", host="4.4.4.4")
        kept, dropped = sync.filter_extra([keep, other])
        self.assertEqual(len(kept), 1)
        self.assertEqual(dropped, ["не в списке: Blanc Extra · Токио"])

    def test_xhttp_kept_whitelist_dropped(self) -> None:
        xhttp = uri("Blanc Extra · Цюрих", host="4.4.4.4").replace("type=tcp", "type=xhttp")
        split = uri("Blanc Extra · Милан", host="6.6.6.6").replace("type=tcp", "type=splithttp")
        tokyo = uri("Blanc Extra · Токио", host="7.7.7.7").replace("type=tcp", "type=xhttp")
        white = uri("Blanc Extra Whitelist · Цюрих", host="5.5.5.5")
        kept, dropped = sync.filter_extra([xhttp, split, tokyo, white])
        self.assertEqual(
            [sync.name_of(item) for item in kept],
            ["BlancVPN · Blanc Extra · Цюрих", "BlancVPN · Blanc Extra · Милан"],
        )
        self.assertEqual(
            dropped,
            ["не в списке: Blanc Extra · Токио", "whitelist: Blanc Extra Whitelist · Цюрих"],
        )

    def test_fingerprint_ignores_sni_and_sid(self) -> None:
        a = uri("Blanc Extra · A", host="1.1.1.1")
        b = a.replace("sni=x", "sni=y").replace("sid=1", "sid=2")
        self.assertEqual(sync.fingerprint([a]), sync.fingerprint([b]))

    def test_fingerprint_sees_host_and_city_set(self) -> None:
        a = uri("Blanc Extra · A", host="1.1.1.1")
        self.assertNotEqual(sync.fingerprint([a]), sync.fingerprint([a.replace("1.1.1.1", "1.1.1.2")]))
        self.assertNotEqual(sync.fingerprint([a]), sync.fingerprint([a, a.replace("u@", "v@")]))
        self.assertNotEqual(sync.fingerprint([a]), sync.fingerprint([a.replace("u@", "v@")]))


class MetricsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        patches = [
            mock.patch.object(sync, "TEXTFILE_DIR", base),
            mock.patch.object(sync, "PROM_FILE", base / "podkop_blanc_sync.prom"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_failure_keeps_previous_counts(self) -> None:
        sync.write_state(ok=True, changed=True, kept=38, dropped=5, next_fetch=123)
        sync.write_state(ok=False, changed=False)
        values = sync._read_gauges()
        self.assertEqual(values["podkop_blanc_sync_ok"], 0)
        self.assertEqual(values["podkop_blanc_sync_extra_kept"], 38)
        self.assertEqual(values["podkop_blanc_sync_extra_dropped"], 5)
        self.assertEqual(values["podkop_blanc_sync_next_fetch_unixtime"], 123)
        self.assertGreater(values["podkop_blanc_sync_last_success_unixtime"], 0)

    def test_probe_writes_liveness_and_timestamp(self) -> None:
        sync.write_liveness((5, 6))
        values = sync._read_gauges()
        self.assertEqual(values["podkop_blanc_sync_hosts_alive"], 5)
        self.assertEqual(values["podkop_blanc_sync_hosts_total"], 6)
        self.assertGreater(values["podkop_blanc_sync_probe_unixtime"], 0)

    def test_probe_without_data_does_not_touch_file(self) -> None:
        with (
            mock.patch.object(sync, "read_uci_links", return_value=[]),
            mock.patch.object(sync, "probe_hosts", return_value=None),
        ):
            self.assertEqual(sync.run_probe(), 0)
        self.assertFalse(sync.PROM_FILE.exists())

    def test_unknown_gauges_are_dropped(self) -> None:
        sync.PROM_FILE.write_text("podkop_blanc_sync_alive 46\npodkop_blanc_sync_ok 1\n", encoding="utf-8")
        sync._write_gauges(sync._read_gauges())
        text = sync.PROM_FILE.read_text(encoding="utf-8")
        self.assertNotIn("podkop_blanc_sync_alive ", text)
        self.assertIn("podkop_blanc_sync_ok 1", text)


class TickTest(unittest.TestCase):
    def run_tick(self, *, snap, due, attempt_age=10**6, check=False, force=False):
        now = 1_000_000
        calls: list[bool] = []

        def fake_fetch(*args, **kwargs):
            calls.append(sync.is_unhealthy(snap) and not check)
            return uri("Extra Милан"), 1, {}

        fd, name = tempfile.mkstemp()
        os.close(fd)
        url_path = Path(name)
        url_path.write_text("https://example.invalid/s/token\n", encoding="utf-8")
        try:
            with (
                mock.patch.object(sync.time, "time", return_value=now),
                mock.patch.object(sync, "URL_FILE", url_path),
                mock.patch.object(sync, "SIRIUS_URL", Path("/nonexistent/sirius.url")),
                mock.patch.object(sync, "read_uci_links", return_value=[]),
                mock.patch.object(sync, "probe_hosts", return_value=snap),
                mock.patch.object(sync, "write_liveness"),
                mock.patch.object(sync, "read_provider_schedule", return_value=due),
                mock.patch.object(sync, "read_ts", return_value=now - attempt_age),
                mock.patch.object(sync, "fetch_subscription", fake_fetch),
                mock.patch.object(sync, "write_ts"),
                mock.patch.object(sync, "load_profile", return_value={}),
                mock.patch.object(sync, "record_result"),
                mock.patch.object(sync, "clash_proxies", return_value=None),
                mock.patch.object(sync, "log"),
            ):
                sync.tick(check=check, force=force)
        finally:
            url_path.unlink(missing_ok=True)
        return calls

    def test_healthy_and_not_due_does_nothing(self) -> None:
        self.assertEqual(self.run_tick(snap=(6, 6), due=1_000_100), [])

    def test_due_runs_normal_sync(self) -> None:
        self.assertEqual(self.run_tick(snap=(6, 6), due=999_000), [False])

    def test_no_schedule_runs_sync(self) -> None:
        self.assertEqual(self.run_tick(snap=(6, 6), due=None), [False])

    def test_unhealthy_triggers_urgent_repair(self) -> None:
        self.assertEqual(self.run_tick(snap=(0, 6), due=1_100_000), [True])

    def test_unhealthy_respects_attempt_gap(self) -> None:
        self.assertEqual(self.run_tick(snap=(0, 6), due=1_100_000, attempt_age=60), [])

    def test_clash_down_follows_schedule(self) -> None:
        self.assertEqual(self.run_tick(snap=None, due=1_100_000), [])
        self.assertEqual(self.run_tick(snap=None, due=999_000), [False])

    def test_force_ignores_schedule(self) -> None:
        self.assertEqual(self.run_tick(snap=(6, 6), due=1_100_000, force=True), [False])

    def test_check_never_repairs(self) -> None:
        self.assertEqual(self.run_tick(snap=(0, 6), due=1_100_000, check=True), [False])


class ScheduleTest(unittest.TestCase):
    def test_hourly_profile_is_aligned_after_rotation(self) -> None:
        for now in (10 * 3600 + 5 * 60, 10 * 3600 + 20 * 60, 10 * 3600 + 11 * 60 + 30):
            for _ in range(30):
                nxt = sync.plan_next(now, 1, failed=False)
                minute = (nxt % 3600) // 60
                self.assertTrue(12 <= minute <= 15, (now, nxt))
                self.assertGreater(nxt, now)
                self.assertLess(nxt - now, 3600 + 16 * 60)

    def test_other_profile_interval_with_jitter(self) -> None:
        for _ in range(50):
            nxt = sync.plan_next(1000, 6, failed=False)
            self.assertLessEqual(abs(nxt - (1000 + 6 * 3600)), 6 * 3600 * 15 // 100)

    def test_no_interval_uses_poll_window(self) -> None:
        nxt = sync.plan_next(0, None, failed=False)
        self.assertTrue(sync.POLL_MIN_S <= nxt <= sync.POLL_MAX_S)

    def test_failed_retry_window(self) -> None:
        for _ in range(50):
            nxt = sync.plan_next(0, None, failed=True)
            self.assertTrue(sync.RETRY_MIN_S <= nxt <= sync.RETRY_MAX_S)


class OtherProvidersTest(unittest.TestCase):
    def test_sirius_distinguishes_xhttp_paths(self):
        first = uri("A", extra="&path=%2Fa").replace("type=tcp", "type=xhttp")
        second = first.replace("%2Fa", "%2Fb")
        kept, dropped = sync.filter_links([first, second, first], sync.sirius_provider())
        self.assertEqual(len(kept), 2)
        self.assertEqual(dropped, ["дубль: A"])
        self.assertNotEqual(sync.fingerprint([first]), sync.fingerprint([second]))

    def test_sirius_keeps_tls_and_drops_rf_word(self) -> None:
        def tls(name: str, host: str) -> str:
            return uri(name, host=host).replace("security=reality", "security=tls")

        kept, dropped = sync.filter_links(
            [tls("Germany", "1.1.1.1"), tls("РФ", "2.2.2.2"), tls("Серфинг", "3.3.3.3")],
            sync.sirius_provider(),
        )
        self.assertEqual(
            [sync.name_of(item) for item in kept],
            ["SiriusVPN · Germany", "SiriusVPN · Серфинг"],
        )
        self.assertEqual(dropped, ["рф: РФ"])

    def test_merge_replaces_only_updated_providers(self) -> None:
        hh = uri("HoneyHole · FI")
        blanc = uri("BlancVPN · A", host="1.1.1.1")
        sirius = uri("SiriusVPN · One", host="2.2.2.2")
        new_blanc = uri("BlancVPN · B", host="9.9.9.9")
        merged = sync.merge_links([hh, blanc, sirius], {"blanc": [new_blanc]})
        self.assertEqual(merged, [hh, new_blanc, sirius])

    def test_build_next_does_not_require_sirius(self) -> None:
        current = [uri("HoneyHole · FI"), uri("BlancVPN · old", host="1.1.1.1")]
        extra = [uri(f"BlancVPN · {index}", host=f"10.0.0.{index}") for index in range(5)]
        nxt, hh, _other, sirius = sync.build_next(current, extra)
        self.assertEqual(len(hh), 1)
        self.assertEqual(sirius, [])
        self.assertEqual(len(nxt), 6)

    def test_overlay_adds_provider_and_fetch_servers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "providers.json"
            path.write_text(
                json.dumps(
                    {
                        "fetch_servers": ["203.0.113.5"],
                        "providers": [
                            {
                                "id": "example",
                                "prefix": "ExampleVPN",
                                "url_file": "/etc/podkop-sub/example.url",
                                "min_kept": 2,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(sync, "PROVIDERS_FILE", path):
                specs = sync.load_providers()
                self.assertEqual([spec.id for spec in specs], ["blanc", "sirius", "example"])
                self.assertEqual(specs[2].min_kept, 2)
                self.assertEqual(sync.provider(uri("ExampleVPN · A")), "example")
                self.assertEqual(sync.provider(uri("HoneyHole · FI")), "hh")
                self.assertEqual(sync.load_fetch_servers(), frozenset({"203.0.113.5"}))

    def test_schedule_keeps_other_providers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "schedule.json"
            sync.write_provider_schedule("sirius", 50, path)
            sync.write_schedule(10, path)
            self.assertEqual(sync.read_schedule(path), 10)
            self.assertEqual(sync.read_provider_schedule("sirius", path), 50)


class SubscriptionTest(unittest.TestCase):
    config = {"id": "work", "preset": "blanc", "prefix": "Work", "min_kept": 1,
              "url_file": "/tmp/work.url", "keep_cities": ["Токио"], "section": "office"}

    def setUp(self):
        for name, value in {
            "read_url": "https://example.invalid/secret", "load_profile": {}, "clash_proxies": None,
            "probe_hosts": None, "write_ts": None, "record_result": None, "read_ts": 0,
            "read_provider_schedule": None, "apply_uci_and_reload": None, "read_uci_links": [],
            "fetch_subscription": (uri("Extra Токио"), 1, {"used": 42}),
        }.items():
            patch = mock.patch.object(sync, name, return_value=value)
            setattr(self, name, patch.start())
            self.addCleanup(patch.stop)

    def test_conversion_requires_explicit_apply(self):
        config = dict(self.config, convert=True)
        self.read_ts.return_value = int(sync.time.time())
        result = sync.sync_subscription(config, "apply")
        self.assertTrue(result["changed"])
        self.assertEqual(self.apply_uci_and_reload.call_args.args[2], {"office"})

    def test_failed_first_filter_preserves_single_connection(self):
        config = dict(self.config, convert=True, min_kept=10)
        self.assertFalse(sync.sync_subscription(config, "apply")["ok"])
        self.apply_uci_and_reload.assert_not_called()

    def test_preview_honors_custom_blanc_filter_and_hides_secrets(self):
        data = sync.sync_subscription(self.config, "preview")
        self.assertTrue(data["ok"])
        self.assertEqual(data["kept"], 1)
        self.assertEqual(data["usage"]["used"], 42)
        self.assertEqual(data["added"], ["Work · Extra Токио"])
        self.assertNotIn("secret", json.dumps(data))
        self.assertNotIn("vless://", json.dumps(data))
        self.read_uci_links.assert_called_once_with("office", convert=True)
        self.apply_uci_and_reload.assert_not_called()
        self.record_result.assert_not_called()
        self.write_ts.assert_not_called()

    def test_excluding_last_server_cannot_erase_list(self):
        config = dict(self.config, exclude_names=["Extra Токио"])
        data = sync.sync_subscription(config, "apply")
        self.assertFalse(data["ok"])
        self.assertEqual(data["servers"][0]["reason"], "excluded")
        self.apply_uci_and_reload.assert_not_called()

    def test_multiple_sections_one_transaction_preserves_manual_and_other_protocols(self):
        old = [uri("Work · OLD", "old"), uri("Workshop"), "ss://example#Work"]
        self.read_uci_links.return_value = old
        configs = [self.config, dict(self.config, section="main", id="home")]
        data = sync.sync_subscriptions(configs, "apply")
        self.assertTrue(data["home"]["ok"])
        self.apply_uci_and_reload.assert_called_once()
        changes, _, conversions = self.apply_uci_and_reload.call_args.args
        self.assertFalse(conversions)
        self.assertEqual(set(changes), {"main", "office"})
        self.assertEqual(changes["office"][1:], old[1:])
        self.assertEqual(data["work"]["removed"], ["Work · OLD"])

    def test_missing_or_invalid_subscription_produces_nonzero(self):
        self.fetch_subscription.side_effect = ValueError("private")
        with (
            mock.patch.object(sync, "legacy_configs", return_value=[dict(self.config, url_file=SCRIPT)]),
            mock.patch.object(sync, "log") as log,
        ):
            self.assertEqual(sync.tick(True, False), 1)
            self.assertNotIn("private", str(log.call_args))

    def test_multiple_subscriptions_partial_failure(self):
        bad = dict(self.config, id="personal", prefix="Personal", min_kept=2)
        result = sync.sync_subscriptions([self.config, bad], "apply")
        self.assertTrue(result["work"]["ok"])
        self.assertFalse(result["personal"]["ok"])
        self.assertEqual(len(self.apply_uci_and_reload.call_args.args[0]["office"]), 1)

    def test_disabled_skipped(self):
        result = sync.sync_subscription(dict(self.config, enabled=False), "tick")
        self.assertTrue(result["skipped"])
        self.fetch_subscription.assert_not_called()


class BridgeIntegrationTest(unittest.TestCase):
    def test_cli_prefers_managed_config_and_skips_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bridge = root / "podkop.subscriptions"
            bridge.write_text(
                "def configs():\n"
                "    return {'off': {'enabled': False}, 'home': {'enabled': True, 'id': 'home'}}\n"
                "def url_file(key):\n"
                "    return key + '.url'\n"
            )
            with (
                mock.patch.object(sync, "MANAGED_CONFIG", bridge),
                mock.patch.object(sync, "RPC_BRIDGE", str(bridge)),
                mock.patch.object(sync, "legacy_configs") as legacy,
            ):
                self.assertEqual(sync.cli_configs(), [{"id": "home", "enabled": True, "url_file": "home.url"}])
                legacy.assert_not_called()

    def test_preview_does_not_switch_selector_on_two_failed_downloads(self):
        with (
            mock.patch.object(sync, "clash_proxies", return_value={"proxies": {"main-out": {"now": "old"}}}),
            mock.patch.object(sync, "mixed_proxy", return_value="http://127.0.0.1:8080"),
            mock.patch.object(sync, "fetch_once", side_effect=sync.SyncError("offline")) as fetch,
            mock.patch.object(sync, "set_selector") as change,
            mock.patch.object(sync, "log"),
        ):
            with self.assertRaises(sync.SyncError):
                sync.fetch_subscription("https://example.invalid", {}, allow_switch=False)
            self.assertEqual(fetch.call_count, 2)
            change.assert_not_called()

    def test_subscription_usage_from_headers(self):
        response = mock.Mock()
        response.read.return_value = b"response"
        response.headers = {"subscription-userinfo": "upload=1; download=2; total=50; expire=999"}
        self.assertEqual(sync._read_response(response)[3], {"used": 3, "total": 50, "expire": 999})

    def test_single_proxy_is_readable_for_preview_only(self):
        raw = "podkop.main.connection_type='proxy'\npodkop.main.proxy_config_type='url'"
        with mock.patch.object(sync, "uci", return_value=raw):
            read = sync.read_uci_links
            self.assertEqual(read("main", convert=True), [])
            with self.assertRaises(sync.SyncError):
                read("main")

    def test_first_batch_verifies_persisted_file_without_pending_delta(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "podkop"
            config.write_text("initial")
            with (
                mock.patch.object(sync, "PODKOP_UCI", config),
                mock.patch.object(sync, "uci", side_effect=["", "", ""]) as uci,
                mock.patch.object(sync, "write_ts") as marker,
            ):
                with self.assertRaises(sync.SyncError):
                    sync.write_uci({"main": ["new"]}, {"main": []}, {"main"})
                batch, check = uci.call_args_list[1:]
                self.assertIn("-t", batch.args)
                self.assertNotEqual(batch.args[3], check.args[3])
                self.assertIn("set podkop.main.proxy_config_type='urltest'", batch.kwargs["input_text"])
                self.assertNotIn("delete", batch.kwargs["input_text"])
                marker.assert_not_called()
                self.assertEqual(config.read_text(), "initial")

    def test_reject_concurrent_uci_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "podkop"
            config.write_text("initial")
            with (
                mock.patch.object(sync, "PODKOP_UCI", config),
                mock.patch.object(sync, "uci", side_effect=["", "", "new"]),
                mock.patch.object(sync, "read_uci_links", return_value=["concurrent"]),
                mock.patch.object(sync, "write_ts") as marker,
            ):
                with self.assertRaises(sync.SyncError):
                    sync.write_uci({"test": ["new"]}, {"test": ["before"]})
                marker.assert_not_called()
                self.assertEqual(config.read_text(), "initial")


class ReloadRecoveryTest(unittest.TestCase):
    def test_failed_reload_restores_original_and_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pending = root / "pending_reload"
            pending.write_text("42")
            config = root / "podkop"
            config.write_text("broken")
            backup = root / "backup"
            backup.write_text("working")
            with (
                mock.patch.object(sync, "PODKOP_UCI", config),
                mock.patch.object(sync, "PENDING_RELOAD_FILE", pending),
                mock.patch.object(sync, "RELOAD_FILE", root / "last_reload"),
                mock.patch.object(sync, "reload_podkop", side_effect=[subprocess.CalledProcessError(1, "reload"), None]) as reload,
            ):
                with self.assertRaises(sync.SyncError):
                    sync.reload_or_restore(backup)
                self.assertEqual(config.read_text(), "working")
                self.assertFalse(pending.exists())
                self.assertEqual(reload.call_count, 2)

    def test_reload_interruption_keeps_marker_and_retry_skips_fetch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pending = root / "pending_reload"
            pending.write_text("1")
            config = [{"id": "blanc", "url_file": SCRIPT, "enabled": False}]
            with (
                mock.patch.object(sync, "PENDING_RELOAD_FILE", pending),
                mock.patch.object(sync, "RELOAD_FILE", root / "last_reload"),
                mock.patch.object(sync, "reload_podkop", side_effect=subprocess.CalledProcessError(1, "reload")) as reload,
                mock.patch.object(sync, "fetch_subscription") as fetch,
            ):
                self.assertFalse(sync.sync_subscriptions(config, "tick")["blanc"]["ok"])
                self.assertTrue(pending.exists())
                self.assertFalse(sync.sync_subscriptions(config, "tick")["blanc"]["ok"])
                fetch.assert_not_called()
                reload.assert_called_once()
                sync.sync_subscriptions([], "preview")
                self.assertTrue(pending.exists())
                reload.assert_called_once()
                sync.write_ts(root / "last_reload", 0)
                reload.side_effect = None
                sync.sync_subscriptions(config, "tick")
                self.assertFalse(pending.exists())
                self.assertEqual(reload.call_count, 2)


if __name__ == "__main__":
    unittest.main()
