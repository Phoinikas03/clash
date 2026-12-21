#!/usr/bin/env python3
"""Unit tests for server-agnostic VPS support, Shadowrocket URIs, and WgetCloud template."""
from __future__ import annotations

import base64
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout

import yaml

from lib.cli import main as cli_main
from lib.common import default_profile, deep_merge, load_yaml
from lib.compiler import compile_config
from lib.vps import (WGETCLOUD_TEMPLATE_PATH, VpsError, build_mihomo_proxies,
                     build_shadowrocket_links, build_shadowrocket_subscription,
                     build_singbox_server_config, load_vps_nodes,
                     render_clash_yaml)


def _sample_server(name: str = "US-VPS", host: str = "198.51.100.10") -> dict:
    return {
        "schema_version": 1,
        "name": name,
        "host": host,
        "protocols": {
            "vless_reality": {
                "enabled": True,
                "port": 443,
                "uuid": "11111111-2222-3333-4444-555555555555",
                "flow": "xtls-rprx-vision",
                "sni": "www.apple.com",
                "fingerprint": "chrome",
                "public_key": "PUBKEY_EXAMPLE_BASE64",
                "private_key": "PRIVKEY_EXAMPLE_BASE64",
                "short_id": "0123456789abcdef",
            },
            "hysteria2": {
                "enabled": True,
                "port": 443,
                "password": "hy2pass1234567890",
                "sni": "bing.com",
                "insecure": True,
                "certificate_path": "/etc/clash-kit-vps/hy2-cert.pem",
                "key_path": "/etc/clash-kit-vps/hy2-key.pem",
            },
            "shadowsocks": {
                "enabled": True,
                "port": 24443,
                "method": "2022-blake3-aes-128-gcm",
                "password": "AAAAAAAAAAAAAAAAAAAAAA==",
            },
        },
    }


class WgetCloudTemplateTests(unittest.TestCase):
    def test_template_has_no_proxies_or_secrets(self):
        self.assertTrue(os.path.exists(WGETCLOUD_TEMPLATE_PATH))
        with open(WGETCLOUD_TEMPLATE_PATH, encoding="utf-8") as f:
            raw = f.read()
        self.assertNotIn("MANAGED-CONFIG", raw)
        self.assertNotIn("wgetcloud.online", raw)
        cfg = load_yaml(WGETCLOUD_TEMPLATE_PATH)
        self.assertEqual(cfg["proxies"], [])
        gnames = [g["name"] for g in cfg["proxy-groups"]]
        self.assertEqual(gnames, ["🚀 节点选择", "🎯 全球直连", "🐟 漏网之鱼"])
        self.assertEqual(cfg["rules"][-1], "MATCH,🐟 漏网之鱼")
        self.assertGreater(len(cfg["rules"]), 5000)

    def test_render_single_and_multi_vps_with_wgetcloud_template(self):
        s1 = _sample_server("US-VPS", "198.51.100.10")
        s2 = _sample_server("JP-VPS", "203.0.113.20")
        cfg, meta = render_clash_yaml([s1, s2], template="wgetcloud")
        self.assertEqual(meta["servers_count"], 2)
        self.assertEqual(meta["proxies_count"], 6)
        self.assertEqual(meta["main_select"], "🚀 节点选择")

        gmap = {g["name"]: g for g in cfg["proxy-groups"]}
        self.assertEqual(
            gmap["🚀 节点选择"]["proxies"],
            [
                "US-VPS-VLESS-REALITY",
                "US-VPS-SS",
                "US-VPS-Hysteria2",
                "JP-VPS-VLESS-REALITY",
                "JP-VPS-SS",
                "JP-VPS-Hysteria2",
            ],
        )
        self.assertEqual(gmap["🎯 全球直连"]["proxies"], ["DIRECT", "🚀 节点选择"])
        self.assertEqual(gmap["🐟 漏网之鱼"]["proxies"], ["🚀 节点选择", "DIRECT"])

        # Compile rendered WgetCloud config with clash-kit compiler -> unwraps 🐟 漏网之鱼 to 🚀 节点选择
        profile = deep_merge(
            default_profile(),
            {
                "_profile_dir": "/tmp",
                "controller": {"mode": "none"},
                "failover": {"ai": {"enabled": False}},
            },
        )
        compiled, cmeta = compile_config(cfg, profile)
        self.assertEqual(cmeta["main_select"], "🚀 节点选择")
        cgmap = {g["name"]: g for g in compiled["proxy-groups"]}
        self.assertEqual(cgmap["🚀 节点选择"]["proxies"][0], "主出口-故障转移")
        # Strict idempotency
        compiled2, _ = compile_config(compiled, profile)
        self.assertEqual(compiled["proxy-groups"], compiled2["proxy-groups"])
        self.assertEqual(compiled["rules"], compiled2["rules"])


class VpsProtocolAndCliTests(unittest.TestCase):
    def test_shadowrocket_links_and_subscription(self):
        srv = _sample_server("SG-VPS", "198.51.100.42")
        links = build_shadowrocket_links([srv])
        self.assertEqual(len(links), 3)
        uri_map = dict(links)
        self.assertTrue(uri_map["SG-VPS-VLESS-REALITY"].startswith("vless://11111111-2222-3333-4444-555555555555@198.51.100.42:443?"))
        self.assertIn("security=reality", uri_map["SG-VPS-VLESS-REALITY"])
        self.assertIn("flow=xtls-rprx-vision", uri_map["SG-VPS-VLESS-REALITY"])
        self.assertIn("pbk=PUBKEY_EXAMPLE_BASE64", uri_map["SG-VPS-VLESS-REALITY"])
        self.assertTrue(uri_map["SG-VPS-Hysteria2"].startswith("hysteria2://hy2pass1234567890@198.51.100.42:443?"))
        self.assertIn("insecure=1", uri_map["SG-VPS-Hysteria2"])
        self.assertTrue(uri_map["SG-VPS-SS"].startswith("ss://"))

        sub = build_shadowrocket_subscription([srv])
        decoded = base64.b64decode(sub).decode("utf-8").strip().splitlines()
        self.assertEqual(len(decoded), 3)
        self.assertEqual(decoded[0], uri_map["SG-VPS-VLESS-REALITY"])

    def test_ipv6_host_brackets_in_uri(self):
        srv = _sample_server("V6", "2001:db8::1")
        links = dict(build_shadowrocket_links([srv]))
        self.assertIn("@[2001:db8::1]:443", links["V6-VLESS-REALITY"])
        self.assertIn("@[2001:db8::1]:24443", links["V6-SS"])

    def test_singbox_server_config_builder(self):
        sb = build_singbox_server_config(_sample_server())
        self.assertEqual([i["type"] for i in sb["inbounds"]], ["vless", "hysteria2", "shadowsocks"])
        self.assertEqual(sb["route"]["rules"][0], {"action": "sniff"})
        self.assertEqual(sb["route"]["final"], "direct")

    def test_cli_vps_render_and_links(self):
        with tempfile.TemporaryDirectory() as td:
            npath = os.path.join(td, "us.nodes.json")
            with open(npath, "w", encoding="utf-8") as f:
                json.dump(_sample_server("US-VPS", "198.51.100.99"), f)

            out_yaml = os.path.join(td, "out.yaml")
            rc = cli_main(["vps", "render", "--nodes", td, "--template", "wgetcloud", "--out", out_yaml])
            self.assertEqual(rc, 0)
            with open(out_yaml, encoding="utf-8") as f:
                rendered = yaml.safe_load(f)
            self.assertEqual(len(rendered["proxies"]), 3)
            self.assertEqual(rendered["proxies"][0]["server"], "198.51.100.99")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc2 = cli_main(["vps", "links", "--nodes", npath, "--format", "uri"])
            self.assertEqual(rc2, 0)
            lines = buf.getvalue().strip().splitlines()
            self.assertEqual(len(lines), 3)
            self.assertTrue(lines[0].startswith("vless://"))

    def test_no_enabled_protocols_raises(self):
        srv = {"name": "Empty", "host": "198.51.100.1", "protocols": {}}
        with self.assertRaises(VpsError):
            build_mihomo_proxies([srv])
        with self.assertRaises(VpsError):
            load_vps_nodes(["/nonexistent/path/nodes.json"])


if __name__ == "__main__":
    unittest.main()
