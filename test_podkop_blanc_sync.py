#!/usr/bin/env python3
"""Тесты чистой логики podkop-blanc-sync. Без сети, UCI и роутера.

Запуск из корня репозитория: python3 -m unittest test_podkop_blanc_sync.py
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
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

        def fake_sync(check, repair, snap):
            calls.append(repair)
            return 0

        with (
            mock.patch.object(sync.time, "time", return_value=now),
            mock.patch.object(sync, "read_uci_links", return_value=[]),
            mock.patch.object(sync, "probe_hosts", return_value=snap),
            mock.patch.object(sync, "write_liveness"),
            mock.patch.object(sync, "read_schedule", return_value=due),
            mock.patch.object(sync, "read_ts", return_value=now - attempt_age),
            mock.patch.object(sync, "run_sync", fake_sync),
            mock.patch.object(sync, "log"),
        ):
            sync.tick(check=check, force=force)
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
            self.assertTrue(1000 + 6 * 3600 * 0.85 <= nxt <= 1000 + 6 * 3600 * 1.15)

    def test_no_interval_uses_poll_window(self) -> None:
        nxt = sync.plan_next(0, None, failed=False)
        self.assertTrue(sync.POLL_MIN_S <= nxt <= sync.POLL_MAX_S)

    def test_failed_retry_window(self) -> None:
        for _ in range(50):
            nxt = sync.plan_next(0, None, failed=True)
            self.assertTrue(sync.RETRY_MIN_S <= nxt <= sync.RETRY_MAX_S)


if __name__ == "__main__":
    unittest.main()
