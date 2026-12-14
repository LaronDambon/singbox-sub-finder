"""Локальные регрессии разбора подписок без сети и внешних процессов."""

import base64
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from script import batch_singbox, core, downloader
from utils.identity import normalize_proxy_key


def vmess(name="test"):
    data = {"ps": name, "add": "example.invalid", "port": "443", "id": "test-id"}
    return "vmess://" + base64.b64encode(json.dumps(data).encode()).decode().rstrip("=")


class ParserTests(unittest.TestCase):
    def test_registry_is_atomic_and_does_not_change_working_directory(self):
        directory = Path.cwd()
        with patch.object(core, "_parsers", None), ThreadPoolExecutor(max_workers=4) as pool:
            registries = list(pool.map(lambda _: core.init_parsers(), range(16)))
            self.assertTrue(all(reg is registries[0] for reg in registries))
            self.assertEqual(Path.cwd(), directory)
            for alias, key in [("hy2", "hysteria2"), ("wireguard", "wg"),
                               ("http2", "http"), ("socks5", "socks")]:
                self.assertIs(core.get_parser(f"{alias}://"), registries[0][key])
            self.assertIsNone(core.get_parser("ssr://unsupported"))
            with self.assertRaises(TypeError):
                registries[0]["extra"] = None

    def test_local_validation_skips_malformed_lines_without_fetching(self):
        uri = vmess() + "#🇫🇮[test][test-best]"
        bad = ["vmess://!", "ssr://unsupported", "https://example.invalid", "junk"]
        with patch.object(core.tool, "getResponse") as fetch:
            self.assertEqual(core.split_parsable_lines([" ", *bad, uri]), ([uri], bad))
            self.assertEqual(core.get_nodes(uri)[0]["tag"], "test[test][test-best]")
            fetch.assert_not_called()

    def test_parser_error_does_not_abort_batch(self):
        text = "vmess://bad-data\n" + vmess()
        self.assertEqual([n["tag"] for n in core.parse_content(text)], ["test"])

    def test_shared_key_ignores_labels_but_distinguishes_servers(self):
        self.assertIs(batch_singbox.normalize_key, normalize_proxy_key)
        self.assertIs(downloader.normalize_proxy_key, normalize_proxy_key)
        self.assertEqual(normalize_proxy_key(vmess("one") + "#tag"),
                         normalize_proxy_key(vmess("two")))
        uri = "vless://id@example.invalid:443"
        self.assertEqual(normalize_proxy_key(uri + "?label=test#tag"), uri)
        self.assertNotEqual(normalize_proxy_key(uri + "?type=ws"), uri)

    def test_filters_respect_group_and_preserve_input_order(self):
        nodes = [{"tag": tag} for tag in ("eu-2", "na-1", "eu-skip", "eu-1")]
        filters = [
            {"action": "include", "keywords": ["^eu-"], "for": ["local"]},
            {"action": "exclude", "keywords": ["skip$"]},
            {"action": "exclude", "keywords": [""]},
        ]
        self.assertEqual(core.nodes_filter(nodes, filters, "local"), [nodes[0], nodes[3]])
        self.assertEqual(core.nodes_filter(nodes, filters, "all"), [nodes[0], nodes[1], nodes[3]])

    def test_config_keeps_endpoint_rules_and_unique_names(self):
        group = {"type": "selector", "tag": "proxy", "outbounds": ["{all}"]}
        template = {
            "outbounds": [group], "endpoints": [{"tag": "home"}],
            "route": {"rules": [{"outbound": "home"}, {"outbound": "absent"}]},
        }
        node = {"type": "vmess", "tag": "same"}
        result = core.build_singbox_config_from_nodes(template, [node, node])
        self.assertEqual(result["route"]["rules"], [{"outbound": "home"}])
        self.assertEqual(result["outbounds"][0]["outbounds"], ["same", "same #2"])
        self.assertEqual(group["outbounds"], ["{all}"])
        self.assertEqual(node["tag"], "same")


class PortTests(unittest.TestCase):
    @patch.object(core, "_RESERVED_PORTS", set())
    @patch.object(core, "_USED_PORTS", set())
    @patch.object(core.socket, "socket")
    @patch("config.settings.get_settings")
    def test_reservation_is_bounded_and_atomic(self, settings, socket_factory):
        settings.return_value.singbox = SimpleNamespace(port_range_start=40001, port_range_end=40003)
        first = core.reserve_ports(1)
        self.assertEqual(first, [40001])
        with self.assertRaises(RuntimeError):
            core.reserve_ports(3)
        self.assertEqual(core._RESERVED_PORTS, {40001})
        core.release_ports(first)
        self.assertEqual(core.reserve_ports(3), [40002, 40003, 40001])
        self.assertLessEqual(socket_factory.call_count, 6)
