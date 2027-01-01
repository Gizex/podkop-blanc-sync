"""Runtime selection regressions. Synthetic files only; no router or network."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from test_podkop_blanc_sync import load_module

sync = load_module()


def fixture(port=19090, secret="synthetic-clash-secret"):
    # Podkop generates a JSON file, not a directory, including credentials.
    return {
        "dns": {"servers": [{"type": "fakeip", "tag": "fakeip-server",
                              "inet4_range": "198.18.0.0/15", "inet6_range": "fc00::/18"}],
                "rules": [{"query_type": ["A", "AAAA"], "server": "fakeip-server"}]},
        "inbounds": [{"type": "mixed", "tag": "service-mixed-in",
                      "listen": "127.0.0.1", "listen_port": 4534}],
        "outbounds": [{"type": "vless", "tag": "main-1-out",
                       "server": "node.example.invalid", "server_port": 443,
                       "uuid": "00000000-0000-0000-0000-000000000001"},
                      {"type": "selector", "tag": "main-out", "outbounds": ["main-1-out"]}],
        "route": {"rules": [{"outbound": "main-out"}], "rule_set": [
            {"type": "remote", "tag": "test", "format": "binary",
             "url": "https://example.invalid/private-rule-token"}]},
        "experimental": {"clash_api": {"external_controller": f"0.0.0.0:{port}",
                                        "secret": secret}},
    }


class RuntimeConfigTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.first = self.root / "service.json"
        self.second = self.root / "podkop.json"
        self.default = self.root / "stale.json"
        self.data = fixture()
        self.second.write_text(json.dumps(self.data), encoding="utf-8")
        self.default.write_text(json.dumps(fixture(29090, "stale-secret")), encoding="utf-8")
        self.values = {"sing-box.main.conffile": str(self.first),
                       "podkop.settings.config_path": str(self.second)}
        self.uci = mock.Mock(side_effect=lambda *args: self.values.get(args[-1], ""))
        for patcher in (mock.patch.object(sync, "uci", self.uci),
                        mock.patch.object(sync, "SING_BOX_CONFIG", self.default)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_missing_first_uses_second_file_and_all_consumers(self):
        self.assertEqual(sync.runtime_config(), self.data)
        self.assertEqual(sync.mixed_proxy(), "http://127.0.0.1:4534")
        self.assertEqual(sync.outbound_servers(), {"main-1-out": "node.example.invalid"})
        self.assertEqual(sync.clash_base(), "http://127.0.0.1:19090")
        self.assertEqual(sync.clash_headers(), {"Authorization": "Bearer synthetic-clash-secret"})
        self.assertEqual(self.uci.call_args_list[:2], [
            mock.call("get", "sing-box.main.conffile"), mock.call("get", "podkop.settings.config_path")])

    def test_unreadable_first_uses_second_without_logging_exception(self):
        read_text = Path.read_text
        def read(path, *args, **kwargs):
            if path == self.first:
                raise PermissionError("synthetic-secret-in-exception")
            return read_text(path, *args, **kwargs)
        self.first.write_text("{}")
        output = io.StringIO()
        with (mock.patch.object(Path, "read_text", read),
              redirect_stdout(output), redirect_stderr(output)):
            self.assertEqual(sync.runtime_config(), self.data)
        self.assertEqual(output.getvalue(), "")

    def test_fallback_authenticates_get_put_and_delay_requests(self):
        def respond(request, timeout):
            self.assertTrue(request.full_url.startswith("http://127.0.0.1:19090/"))
            self.assertEqual(request.get_header("Authorization"), "Bearer synthetic-clash-secret")
            response = mock.MagicMock()
            response.__enter__.return_value = response
            response.read.return_value = b'{"proxies": {}, "delay": 42}'
            response.status = 204
            return response
        with mock.patch.object(sync.urllib.request, "urlopen", side_effect=respond) as request:
            self.assertEqual(sync.clash_proxies(), {"proxies": {}, "delay": 42})
            self.assertTrue(sync.set_selector("main-1-out"))
            self.assertEqual(sync.probe_delays(sync.clash_base(), ["main-1-out"]), {"main-1-out": 42})
            self.assertEqual(request.call_count, 3)

    def test_directory_and_broken_symlink_are_skipped(self):
        self.first.mkdir()
        self.assertEqual(sync.runtime_config(), self.data)
        self.first.rmdir()
        self.first.symlink_to(self.root / "missing-target")
        self.assertEqual(sync.runtime_config(), self.data)

    def test_fifo_is_not_opened(self):
        os.mkfifo(self.first)
        read_text = Path.read_text
        def read(path, *args, **kwargs):
            if path == self.first:
                self.fail("must not open a FIFO")
            return read_text(path, *args, **kwargs)
        with mock.patch.object(Path, "read_text", read):
            self.assertEqual(sync.runtime_config(), self.data)

    def test_valid_first_wins_and_does_not_query_second(self):
        first_data = fixture(39090, "first-secret")
        self.first.write_text(json.dumps(first_data))
        self.assertEqual(sync.runtime_config(), first_data)
        self.uci.assert_called_once_with("get", "sing-box.main.conffile")

    def test_empty_object_is_authoritative(self):
        self.first.write_text("{}")
        self.assertEqual(sync.runtime_config(), {})
        self.uci.assert_called_once_with("get", "sing-box.main.conffile")

    def test_corrupt_readable_first_fails_closed(self):
        for data in (b'{"secret":"synthetic-secret",', b'\xff', b'[]', b'null', b'"text"', b'42'):
            with self.subTest(data=data):
                self.first.write_bytes(data)
                self.uci.reset_mock()
                self.assertEqual(sync.runtime_config(), {})
                self.uci.assert_called_once_with("get", "sing-box.main.conffile")

    def test_explicit_missing_paths_never_use_stale_default(self):
        self.second.unlink()
        self.assertEqual(sync.runtime_config(), {})
        self.assertIsNone(sync.clash_base())
        self.assertEqual(sync.clash_headers(), {})
        with mock.patch.object(sync.urllib.request, "urlopen") as request:
            self.assertIsNone(sync.clash_proxies())
            self.assertFalse(sync.set_selector("main-1-out"))
            request.assert_not_called()

    def test_only_first_configured_and_missing_does_not_use_default(self):
        self.values.pop("podkop.settings.config_path")
        self.assertEqual(sync.runtime_config(), {})

    def test_invalid_paths_are_skipped_but_block_default(self):
        for value in ("relative.json", "~/config.json", "/tmp/bad\0path"):
            with self.subTest(value=value):
                self.values["sing-box.main.conffile"] = value
                self.values["podkop.settings.config_path"] = str(self.second)
                self.assertEqual(sync.runtime_config(), self.data)
                self.values["podkop.settings.config_path"] = ""
                self.assertEqual(sync.runtime_config(), {})

    def test_corrupt_second_and_default_are_not_exposed(self):
        output = io.StringIO()
        self.second.write_text('{"secret":"synthetic-secret",')
        with redirect_stdout(output), redirect_stderr(output):
            self.assertEqual(sync.runtime_config(), {})
            self.values.clear()
            for contents in (b'{"secret":"synthetic-secret",', b'\xff', b'[]'):
                self.default.write_bytes(contents)
                self.assertEqual(sync.runtime_config(), {})
            self.default.unlink()
            self.assertEqual(sync.runtime_config(), {})
        self.assertEqual(output.getvalue(), "")

    def test_default_used_only_without_configured_paths(self):
        self.values.clear()
        self.assertEqual(sync.runtime_config(), json.loads(self.default.read_text()))

    def test_uci_failures_allow_second_or_legacy_default(self):
        for error in (sync.SyncError("missing"), FileNotFoundError(), subprocess.TimeoutExpired("uci", 20)):
            with self.subTest(error=type(error).__name__):
                self.uci.side_effect = [error, str(self.second)]
                self.assertEqual(sync.runtime_config(), self.data)
                self.uci.side_effect = [error, error]
                self.assertEqual(sync.runtime_config(), json.loads(self.default.read_text()))

    def test_duplicate_path_is_not_read_again_after_failure(self):
        self.first.write_text("{}")
        self.values["podkop.settings.config_path"] = str(self.first)
        with mock.patch.object(Path, "read_text", side_effect=[OSError("unavailable"), json.dumps(self.data)]) as read:
            self.assertEqual(sync.runtime_config(), {})
            read.assert_called_once()

    def test_path_with_spaces_and_valid_symlink(self):
        target = self.root / "config with spaces.json"
        target.write_text(json.dumps(self.data))
        self.first.symlink_to(target)
        self.assertEqual(sync.runtime_config(), self.data)

    def test_no_cache_after_file_removed_or_changed(self):
        self.first.write_text(json.dumps(fixture(39090)))
        self.assertEqual(sync.clash_base(), "http://127.0.0.1:39090")
        self.first.unlink()
        self.assertEqual(sync.clash_base(), "http://127.0.0.1:19090")
        self.second.unlink()
        self.assertEqual(sync.runtime_config(), {})

    def test_missing_clash_settings_do_not_fall_back_to_another_config(self):
        for contents in ({"inbounds": []}, {"experimental": []},
                         {"experimental": {"clash_api": []}}):
            with self.subTest(contents=contents):
                self.first.write_text(json.dumps(contents))
                self.assertIsNone(sync.clash_base())
                self.assertEqual(sync.clash_headers(), {})


class ClashSnapshotTest(unittest.TestCase):
    def response(self):
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = b'{"proxies": {}, "delay": 42}'
        response.status = 204
        return response

    def test_each_request_uses_one_config_for_address_and_secret(self):
        for operation in (sync.clash_proxies, lambda: sync.set_selector("main-1-out"),
                          lambda: sync.probe_delays("http://127.0.0.1:19090", ["main-1-out"])):
            with self.subTest(operation=operation):
                with (mock.patch.object(sync, "runtime_config", side_effect=[fixture(), fixture(29090, "wrong-secret")]) as config,
                      mock.patch.object(sync.urllib.request, "urlopen", return_value=self.response()) as request):
                    operation()
                    config.assert_called_once_with()
                    sent = request.call_args.args[0]
                    self.assertTrue(sent.full_url.startswith("http://127.0.0.1:19090/"))
                    self.assertEqual(sent.get_header("Authorization"), "Bearer synthetic-clash-secret")

    def test_probe_does_not_send_new_secret_to_old_address(self):
        with (mock.patch.object(sync, "runtime_config", return_value=fixture(29090, "new-secret")),
              mock.patch.object(sync.urllib.request, "urlopen") as request):
            self.assertEqual(sync.probe_delays("http://127.0.0.1:19090", ["main-1-out"]), {})
            request.assert_not_called()

    def test_no_config_and_empty_tags_do_not_send_requests(self):
        with (mock.patch.object(sync, "runtime_config", return_value={}),
              mock.patch.object(sync.urllib.request, "urlopen") as request):
            self.assertEqual(sync.probe_delays("http://127.0.0.1:19090", ["main-1-out"]), {})
            self.assertEqual(sync.probe_delays("http://127.0.0.1:19090", []), {})
            request.assert_not_called()

    def test_changed_endpoint_is_unknown_not_dead_in_health_probe(self):
        with (mock.patch.object(sync, "clash_base", return_value="http://127.0.0.1:19090"),
              mock.patch.object(sync, "clash_proxies", return_value={"proxies": {"main-1-out": {}}}),
              mock.patch.object(sync, "probe_delays", return_value={})):
            self.assertIsNone(sync.probe_hosts([
                "vless://synthetic@node.example.invalid:443#BlancVPN%20%C2%B7%20Test"]))

    def test_wildcard_and_ipv6_controller_addresses(self):
        for listen, expected in ((":9090", "127.0.0.1:9090"),
                                 ("0.0.0.0:9090", "127.0.0.1:9090"),
                                 ("[::]:9090", "[::1]:9090"),
                                 ("[::1]:9090", "[::1]:9090")):
            with self.subTest(listen=listen):
                config = {"experimental": {"clash_api": {"external_controller": listen}}}
                self.assertEqual(sync.clash_base(config), "http://" + expected)
                self.assertEqual(sync.clash_headers(config), {})


if __name__ == "__main__":
    unittest.main()
