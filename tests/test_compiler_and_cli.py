#!/usr/bin/env python3
"""Unit tests for clash-kit compiler, controller (Unix socket), and rollback."""
from __future__ import annotations

import http.server
import json
import os
import socket
import socketserver
import tempfile
import threading
import unittest
from unittest import mock

import yaml

from lib.common import default_profile, deep_merge
from lib.compiler import CompileError, compile_config
from lib.controller import MihomoController
from lib.updater import UpdateError, apply_config


def _make_sample_sub_cn():
    """Generic airport A: Chinese group names, MATCH -> 节点选择, separate ChatGPT group."""
    return {
        "port": 7890,
        "socks-port": 7891,
        "mode": "rule",
        "dns": {"enable": True, "ipv6": True, "nameserver": ["223.5.5.5"]},
        "proxies": [
            {"name": "剩余流量：120 GB", "type": "ss", "server": "1.1.1.1", "port": 443},
            {"name": "套餐到期：2027-01-01", "type": "ss", "server": "1.1.1.1", "port": 443},
            {"name": "香港-01", "type": "trojan", "server": "hk1.example", "port": 443},
            {"name": "日本-01", "type": "anytls", "server": "jp1.example", "port": 443},
            {"name": "日本-hy2", "type": "hysteria2", "server": "jp2.example", "port": 443},
            {"name": "新加坡-01", "type": "anytls", "server": "sg1.example", "port": 443},
            {"name": "韩国-01", "type": "vmess", "server": "kr1.example", "port": 443},
            {"name": "美国-01", "type": "vless", "server": "us1.example", "port": 443},
        ],
        "proxy-groups": [
            {
                "name": "节点选择",
                "type": "select",
                "proxies": ["香港-01", "日本-01", "新加坡-01", "韩国-01", "美国-01"],
            },
            {
                "name": "ChatGPT",
                "type": "select",
                "proxies": ["日本-01", "美国-01", "香港-01"],
            },
        ],
        "rules": [
            "DOMAIN-SUFFIX,openai.com,ChatGPT",
            "DOMAIN-SUFFIX,anthropic.com,ChatGPT",
            "DOMAIN-SUFFIX,cdn.hf.co,节点选择",
            "GEOIP,CN,DIRECT",
            "MATCH,节点选择",
        ],
    }


def _make_sample_sub_en():
    """Generic airport B: English group names, no AI group."""
    return {
        "proxies": [
            {"name": "Expire: 2027-05-01", "type": "ss", "server": "1.1.1.1", "port": 443},
            {"name": "HK-Node-1", "type": "ss", "server": "hk.example", "port": 443},
            {"name": "JP-Tokyo-1", "type": "vless", "server": "jp.example", "port": 443},
            {"name": "SG-1", "type": "vless", "server": "sg.example", "port": 443},
            {"name": "US-West-1", "type": "vless", "server": "us.example", "port": 443},
        ],
        "proxy-groups": [
            {"name": "PROXY", "type": "select", "proxies": ["HK-Node-1", "JP-Tokyo-1", "SG-1", "US-West-1"]},
        ],
        "rules": [
            "GEOIP,CN,DIRECT",
            "MATCH,PROXY",
        ],
    }


class CompilerTests(unittest.TestCase):
    def test_provider_a_auto_detect_and_rules(self):
        with tempfile.TemporaryDirectory() as td:
            profile = deep_merge(
                default_profile(),
                {
                    "_profile_dir": td,
                    "controller": {"mode": "tcp", "listen": "127.0.0.1:9097", "secret_file": os.path.join(td, "sec")},
                },
            )
            compiled, meta = compile_config(_make_sample_sub_cn(), profile)
            self.assertEqual(meta["main_select"], "节点选择")
            self.assertEqual(meta["ai_select"], "ChatGPT")
            self.assertEqual(compiled["mixed-port"], 7890)
            self.assertNotIn("port", compiled)
            self.assertFalse(compiled["ipv6"])
            self.assertFalse(compiled["dns"]["ipv6"])
            self.assertEqual(compiled["external-controller"], "127.0.0.1:9097")
            self.assertTrue(len(compiled["secret"]) >= 16)

            gmap = {g["name"]: g for g in compiled["proxy-groups"]}
            # Main select starts with fallback group
            self.assertEqual(gmap["节点选择"]["proxies"][0], "主出口-故障转移")
            self.assertEqual(gmap["ChatGPT"]["proxies"][0], "AI出口-故障转移")

            main_fb = gmap["主出口-故障转移"]
            self.assertEqual(main_fb["type"], "fallback")
            self.assertEqual(main_fb["interval"], 300)
            self.assertTrue(main_fb["lazy"])
            # Info nodes excluded, JP/SG/KR ahead of HK, hy2 deprioritized to the end
            self.assertNotIn("剩余流量：120 GB", main_fb["proxies"])
            self.assertNotIn("套餐到期：2027-01-01", main_fb["proxies"])
            self.assertEqual(main_fb["proxies"][0], "日本-01")
            self.assertEqual(main_fb["proxies"][-1], "日本-hy2")

            # AI group excludes HK
            ai_fb = gmap["AI出口-故障转移"]
            self.assertNotIn("香港-01", ai_fb["proxies"])
            self.assertIn("日本-01", ai_fb["proxies"])

            # HF direct rules prepended & deduplicated over upstream cdn.hf.co rule
            rules = compiled["rules"]
            self.assertIn("DOMAIN-SUFFIX,cdn.hf.co,DIRECT", rules[:10])
            self.assertIn("DOMAIN-SUFFIX,xethub.hf.co,DIRECT", rules[:10])
            self.assertNotIn("DOMAIN-SUFFIX,cdn.hf.co,节点选择", rules)
            # huggingface.co is NOT forced DIRECT
            self.assertFalse(any("huggingface.co,DIRECT" in r for r in rules))

            # Strict idempotency: compile output a second time
            compiled2, _ = compile_config(compiled, profile)
            self.assertEqual(compiled["proxy-groups"], compiled2["proxy-groups"])
            self.assertEqual(compiled["rules"], compiled2["rules"])

    def test_provider_b_creates_ai_group_and_unix_controller(self):
        profile = deep_merge(
            default_profile(),
            {
                "_profile_dir": "/tmp",
                "network": {"mixed_port": 7897},
                "controller": {"mode": "unix", "unix_socket": "/tmp/mihomo.sock"},
                "failover": {
                    "ai": {
                        "create_select_if_missing": True,
                        "create_select_name": "AI-Select",
                        "inject_ai_rules_if_missing": True,
                    }
                },
            },
        )
        compiled, meta = compile_config(_make_sample_sub_en(), profile)
        self.assertEqual(meta["main_select"], "PROXY")
        self.assertEqual(meta["ai_select"], "AI-Select")
        self.assertEqual(compiled["mixed-port"], 7897)
        self.assertNotIn("external-controller", compiled)
        self.assertNotIn("secret", compiled)
        self.assertIn("DOMAIN-SUFFIX,anthropic.com,AI-Select", compiled["rules"])
        gmap = {g["name"]: g for g in compiled["proxy-groups"]}
        self.assertEqual(gmap["PROXY"]["proxies"][0], "主出口-故障转移")
        self.assertEqual(gmap["AI-Select"]["proxies"][0], "AI出口-故障转移")
        self.assertNotIn("HK-Node-1", gmap["AI出口-故障转移"]["proxies"])

    def test_extra_groups_and_listeners(self):
        profile = deep_merge(
            default_profile(),
            {
                "_profile_dir": "/tmp",
                "controller": {"mode": "none"},
                "extra_groups": [
                    {
                        "name": "custom-fb",
                        "type": "fallback",
                        "url": "https://example.org/check",
                        "expected_status": "403",
                        "interval": 300,
                        "lazy": True,
                        "priority_patterns": ["韩国", "新加坡"],
                    },
                    {
                        "name": "worker-2",
                        "type": "select",
                        "source_pool": "main_fallback",
                        "first_node": "韩国-01",
                        "exclude_names": ["香港-01"],
                    },
                ],
                "extra_listeners": [
                    {"name": "worker-7892", "port": 7892, "proxy": "worker-2"},
                ],
                "rules": {"extra": ["DOMAIN,internal.example.test,custom-fb"]},
            },
        )
        compiled, meta = compile_config(_make_sample_sub_cn(), profile)
        gmap = {g["name"]: g for g in compiled["proxy-groups"]}
        self.assertEqual(gmap["custom-fb"]["expected-status"], "403")
        self.assertEqual(gmap["custom-fb"]["proxies"][0], "韩国-01")
        self.assertEqual(gmap["worker-2"]["proxies"][0], "韩国-01")
        self.assertNotIn("香港-01", gmap["worker-2"]["proxies"])
        self.assertEqual(compiled["listeners"][0]["port"], 7892)
        self.assertEqual(compiled["rules"][0], "DOMAIN,internal.example.test,custom-fb")
        self.assertIn("custom-fb", meta["fallback_groups"])

    def test_minimal_raw_proxies_only(self):
        raw = {
            "proxies": [
                {"name": "JP-1", "type": "ss", "server": "a", "port": 1},
                {"name": "SG-1", "type": "ss", "server": "b", "port": 2},
            ]
        }
        profile = deep_merge(default_profile(), {"_profile_dir": "/tmp", "controller": {"mode": "none"}})
        compiled, meta = compile_config(raw, profile)
        self.assertEqual(meta["main_select"], "Proxy")
        self.assertIn("MATCH,Proxy", compiled["rules"])

    def test_empty_proxies_raises(self):
        with self.assertRaises(CompileError):
            compile_config({"proxies": []}, default_profile())


class UnixControllerTests(unittest.TestCase):
    def test_unix_socket_controller_roundtrip(self):
        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/version":
                    body = json.dumps({"version": "v1.19.35", "meta": True}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_DELETE(self):
                self.send_response(204)
                self.end_headers()

            def do_PUT(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode())
                if "path" in body:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b'{"message":"path outside home dir"}')
                elif "payload" in body:
                    self.send_response(204)
                    self.end_headers()
                else:
                    self.send_response(400)
                    self.end_headers()

            def log_message(self, fmt, *args):
                return

        class _UnixServer(socketserver.UnixStreamServer):
            pass

        with tempfile.TemporaryDirectory() as td:
            sock_path = os.path.join(td, "mihomo.sock")
            cfg_path = os.path.join(td, "outside.yaml")
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write("mixed-port: 7897\n")
            srv = _UnixServer(sock_path, _Handler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                ctl = MihomoController(unix_socket=sock_path, timeout=5)
                self.assertTrue(ctl.is_alive())
                self.assertEqual(ctl.version()["version"], "v1.19.35")
                self.assertTrue(ctl.unpin_fallback("主出口-故障转移"))
                # Should transparently fall back from 'path' (400) to 'payload' (204)
                ctl.reload_config(cfg_path, force=True)
            finally:
                srv.shutdown()
                srv.server_close()


class RollbackTests(unittest.TestCase):
    def test_apply_rolls_back_on_smoke_test_failure(self):
        with tempfile.TemporaryDirectory() as td:
            out_cfg = os.path.join(td, "config.yaml")
            src_cfg = os.path.join(td, "sub.yaml")
            orig_content = "mixed-port: 7890\n# original-good-config\n"
            with open(out_cfg, "w", encoding="utf-8") as f:
                f.write(orig_content)
            with open(src_cfg, "w", encoding="utf-8") as f:
                yaml.safe_dump(_make_sample_sub_cn(), f, allow_unicode=True)
            fake_bin = os.path.join(td, "mihomo")
            with open(fake_bin, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\nexit 0\n")
            os.chmod(fake_bin, 0o755)

            profile = deep_merge(
                default_profile(),
                {
                    "_profile_dir": td,
                    "mihomo_bin": fake_bin,
                    "workdir": td,
                    "source_config": src_cfg,
                    "output_config": out_cfg,
                    "controller": {"mode": "none"},
                },
            )

            fake_ctl = mock.MagicMock()
            fake_ctl.is_alive.return_value = True
            with mock.patch("lib.updater.MihomoController.from_profile", return_value=fake_ctl), mock.patch(
                "lib.updater.run_smoke_test", return_value=(False, ["[proxy ERR] simulated"])
            ), mock.patch("lib.updater.time.sleep", return_value=None):
                with self.assertRaises(UpdateError):
                    apply_config(profile, source_path=src_cfg, reload_live=True, run_test=True)

            # Original config must be restored after rollback
            with open(out_cfg, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), orig_content)
            self.assertEqual(fake_ctl.reload_config.call_count, 2)


if __name__ == "__main__":
    unittest.main()
