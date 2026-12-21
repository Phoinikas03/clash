#!/usr/bin/env python3
"""Server-agnostic VPS proxy provisioning & client config renderer.

Supports deploying multi-protocol sing-box nodes (VLESS+Vision+REALITY,
Hysteria2, Shadowsocks-2022) on any Linux VPS and rendering:
  - Clash / mihomo YAML using the sanitized WgetCloud strategy template
  - Shadowrocket share URIs (vless://, hysteria2://, ss://) and Base64 subscription

No VPS host, port, or credential is ever hardcoded in the repository.
"""
from __future__ import annotations

import base64
import copy
import glob
import json
import os
import shlex
import subprocess
import tarfile
import tempfile
import urllib.parse
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .common import (REPO_ROOT, atomic_write_text, atomic_write_yaml,
                     ensure_dir, expand_path, load_yaml)
from .compiler import _detect_main_select, compile_config

WGETCLOUD_TEMPLATE_PATH = os.path.join(REPO_ROOT, "templates", "wgetcloud-strategy.yaml")
VPS_INSTALL_SCRIPT_PATH = os.path.join(REPO_ROOT, "vps", "install-vps.sh")


class VpsError(RuntimeError):
    """Raised when VPS deployment or config rendering fails."""


def _fmt_host_for_uri(host: str) -> str:
    h = host.strip()
    if ":" in h and not (h.startswith("[") and h.endswith("]")):
        return f"[{h}]"
    return h


def _normalize_node_entries(data: Any) -> List[Dict[str, Any]]:
    if isinstance(data, dict):
        if isinstance(data.get("servers"), list):
            return [s for s in data["servers"] if isinstance(s, dict)]
        if "host" in data and "protocols" in data:
            return [data]
    elif isinstance(data, list):
        return [s for s in data if isinstance(s, dict)]
    raise VpsError("Unsupported VPS nodes JSON format (expected server object or list)")


def load_vps_nodes(paths: Sequence[str]) -> List[Dict[str, Any]]:
    """Load one or more VPS node descriptor JSON files (or directories of *.json)."""
    resolved_files: List[str] = []
    for raw in paths:
        p = expand_path(raw)
        if not p:
            continue
        if os.path.isdir(p):
            resolved_files.extend(sorted(glob.glob(os.path.join(p, "*.json"))))
        elif any(ch in p for ch in "*?["):
            resolved_files.extend(sorted(glob.glob(p)))
        elif os.path.exists(p):
            resolved_files.append(p)
        else:
            raise VpsError(f"VPS nodes file not found: {raw}")

    if not resolved_files:
        raise VpsError("No VPS nodes JSON files found")

    servers: List[Dict[str, Any]] = []
    for fp in resolved_files:
        with open(fp, "r", encoding="utf-8") as f:
            data = json.load(f)
        servers.extend(_normalize_node_entries(data))
    if not servers:
        raise VpsError("Loaded VPS JSON files contain no server definitions")
    return servers


def build_singbox_server_config(server: Dict[str, Any]) -> Dict[str, Any]:
    """Build a modern sing-box 1.12+ server config JSON from a server spec."""
    protos = server.get("protocols") or {}
    inbounds: List[Dict[str, Any]] = []

    vless = protos.get("vless_reality") or {}
    if vless.get("enabled", False):
        sni = str(vless.get("sni") or "www.apple.com")
        handshake_port = int(vless.get("handshake_port", 443))
        inbounds.append(
            {
                "type": "vless",
                "tag": "vless-reality-in",
                "listen": "::",
                "listen_port": int(vless["port"]),
                "users": [
                    {
                        "uuid": str(vless["uuid"]),
                        "flow": str(vless.get("flow") or "xtls-rprx-vision"),
                    }
                ],
                "tls": {
                    "enabled": True,
                    "server_name": sni,
                    "reality": {
                        "enabled": True,
                        "handshake": {
                            "server": sni,
                            "server_port": handshake_port,
                        },
                        "private_key": str(vless["private_key"]),
                        "short_id": [str(vless["short_id"])],
                    },
                },
            }
        )

    hy2 = protos.get("hysteria2") or {}
    if hy2.get("enabled", False):
        hy2_inbound: Dict[str, Any] = {
            "type": "hysteria2",
            "tag": "hy2-in",
            "listen": "::",
            "listen_port": int(hy2["port"]),
            "users": [{"password": str(hy2["password"])}],
            "tls": {
                "enabled": True,
                "alpn": ["h3"],
                "certificate_path": str(hy2["certificate_path"]),
                "key_path": str(hy2["key_path"]),
            },
        }
        if hy2.get("up_mbps"):
            hy2_inbound["up_mbps"] = int(hy2["up_mbps"])
        if hy2.get("down_mbps"):
            hy2_inbound["down_mbps"] = int(hy2["down_mbps"])
        inbounds.append(hy2_inbound)

    ss = protos.get("shadowsocks") or {}
    if ss.get("enabled", False):
        inbounds.append(
            {
                "type": "shadowsocks",
                "tag": "ss-in",
                "listen": "::",
                "listen_port": int(ss["port"]),
                "method": str(ss.get("method") or "2022-blake3-aes-128-gcm"),
                "password": str(ss["password"]),
            }
        )

    if not inbounds:
        raise VpsError("At least one protocol must be enabled to build sing-box server config")

    return {
        "log": {
            "level": str(server.get("log_level") or "warn"),
            "timestamp": True,
        },
        "inbounds": inbounds,
        "outbounds": [
            {"type": "direct", "tag": "direct"},
        ],
        "route": {
            "rules": [
                {"action": "sniff"},
                {"ip_is_private": True, "action": "reject"},
            ],
            "final": "direct",
        },
    }


def build_mihomo_proxies(servers: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Convert one or more VPS node descriptors into mihomo/Clash Meta proxy entries."""
    proxies: List[Dict[str, Any]] = []
    used_names: Dict[str, int] = {}

    def _unique_name(base: str) -> str:
        count = used_names.get(base, 0) + 1
        used_names[base] = count
        return base if count == 1 else f"{base}-{count}"

    for srv in servers:
        host = str(srv.get("host") or "").strip()
        if not host:
            raise VpsError("VPS server entry is missing 'host'")
        label = str(srv.get("name") or "VPS").strip()
        protos = srv.get("protocols") or {}

        vless = protos.get("vless_reality") or {}
        if vless.get("enabled", False):
            proxies.append(
                {
                    "name": _unique_name(f"{label}-VLESS-REALITY"),
                    "type": "vless",
                    "server": host,
                    "port": int(vless["port"]),
                    "uuid": str(vless["uuid"]),
                    "network": "tcp",
                    "tls": True,
                    "udp": True,
                    "flow": str(vless.get("flow") or "xtls-rprx-vision"),
                    "servername": str(vless.get("sni") or "www.apple.com"),
                    "client-fingerprint": str(vless.get("fingerprint") or "chrome"),
                    "reality-opts": {
                        "public-key": str(vless["public_key"]),
                        "short-id": str(vless["short_id"]),
                    },
                }
            )

        ss = protos.get("shadowsocks") or {}
        if ss.get("enabled", False):
            proxies.append(
                {
                    "name": _unique_name(f"{label}-SS"),
                    "type": "ss",
                    "server": host,
                    "port": int(ss["port"]),
                    "cipher": str(ss.get("method") or "2022-blake3-aes-128-gcm"),
                    "password": str(ss["password"]),
                    "udp": True,
                }
            )

        hy2 = protos.get("hysteria2") or {}
        if hy2.get("enabled", False):
            entry: Dict[str, Any] = {
                "name": _unique_name(f"{label}-Hysteria2"),
                "type": "hysteria2",
                "server": host,
                "port": int(hy2["port"]),
                "password": str(hy2["password"]),
                "sni": str(hy2.get("sni") or "bing.com"),
                "skip-cert-verify": bool(hy2.get("insecure", True)),
            }
            if hy2.get("up_mbps"):
                entry["up"] = f"{int(hy2['up_mbps'])} Mbps"
            if hy2.get("down_mbps"):
                entry["down"] = f"{int(hy2['down_mbps'])} Mbps"
            proxies.append(entry)

    if not proxies:
        raise VpsError("No enabled protocols found in VPS node descriptors")
    return proxies


def build_shadowrocket_links(servers: Sequence[Dict[str, Any]]) -> List[Tuple[str, str]]:
    """Return list of (node_name, uri) for Shadowrocket / universal import."""
    links: List[Tuple[str, str]] = []
    used_names: Dict[str, int] = {}

    def _unique_name(base: str) -> str:
        count = used_names.get(base, 0) + 1
        used_names[base] = count
        return base if count == 1 else f"{base}-{count}"

    for srv in servers:
        host = str(srv.get("host") or "").strip()
        if not host:
            raise VpsError("VPS server entry is missing 'host'")
        host_uri = _fmt_host_for_uri(host)
        label = str(srv.get("name") or "VPS").strip()
        protos = srv.get("protocols") or {}

        vless = protos.get("vless_reality") or {}
        if vless.get("enabled", False):
            name = _unique_name(f"{label}-VLESS-REALITY")
            params = urllib.parse.urlencode(
                {
                    "encryption": "none",
                    "flow": str(vless.get("flow") or "xtls-rprx-vision"),
                    "security": "reality",
                    "sni": str(vless.get("sni") or "www.apple.com"),
                    "fp": str(vless.get("fingerprint") or "chrome"),
                    "pbk": str(vless["public_key"]),
                    "sid": str(vless["short_id"]),
                    "type": "tcp",
                }
            )
            uri = (
                f"vless://{vless['uuid']}@{host_uri}:{int(vless['port'])}"
                f"?{params}#{urllib.parse.quote(name, safe='')}"
            )
            links.append((name, uri))

        hy2 = protos.get("hysteria2") or {}
        if hy2.get("enabled", False):
            name = _unique_name(f"{label}-Hysteria2")
            pw_q = urllib.parse.quote(str(hy2["password"]), safe="")
            params = urllib.parse.urlencode(
                {
                    "sni": str(hy2.get("sni") or "bing.com"),
                    "insecure": "1" if bool(hy2.get("insecure", True)) else "0",
                }
            )
            uri = (
                f"hysteria2://{pw_q}@{host_uri}:{int(hy2['port'])}"
                f"?{params}#{urllib.parse.quote(name, safe='')}"
            )
            links.append((name, uri))

        ss = protos.get("shadowsocks") or {}
        if ss.get("enabled", False):
            name = _unique_name(f"{label}-SS")
            method = str(ss.get("method") or "2022-blake3-aes-128-gcm")
            password = str(ss["password"])
            userinfo = base64.b64encode(f"{method}:{password}".encode("utf-8")).decode("ascii")
            uri = (
                f"ss://{userinfo}@{host_uri}:{int(ss['port'])}"
                f"#{urllib.parse.quote(name, safe='')}"
            )
            links.append((name, uri))

    if not links:
        raise VpsError("No enabled protocols found in VPS node descriptors")
    return links


def build_shadowrocket_subscription(servers: Sequence[Dict[str, Any]]) -> str:
    """Return standard Base64-encoded URI bundle for Shadowrocket batch/subscription import."""
    uris = [uri for _, uri in build_shadowrocket_links(servers)]
    raw = ("\n".join(uris) + "\n").encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def resolve_template_path(template: str = "wgetcloud") -> str:
    if not template or template == "wgetcloud":
        return WGETCLOUD_TEMPLATE_PATH
    resolved = expand_path(template)
    if not resolved or not os.path.exists(resolved):
        raise VpsError(f"Strategy template not found: {template}")
    return resolved


def render_clash_yaml(
    servers: Sequence[Dict[str, Any]],
    template: str = "wgetcloud",
    profile: Optional[Dict[str, Any]] = None,
    compile_with_profile: bool = False,
    mixed_port: Optional[int] = None,
    allow_lan: Optional[bool] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Render a complete Clash/mihomo YAML by injecting VPS nodes into a strategy template.

    Defaults to the sanitized WgetCloud proxy strategy template (🚀 节点选择 / 🎯 全球直连 / 🐟 漏网之鱼).
    """
    tmpl_path = resolve_template_path(template)
    base = load_yaml(tmpl_path)
    if not isinstance(base, dict):
        raise VpsError(f"Invalid strategy template YAML: {tmpl_path}")

    cfg = copy.deepcopy(base)
    proxies = build_mihomo_proxies(servers)
    proxy_names = [p["name"] for p in proxies]
    cfg["proxies"] = proxies

    if mixed_port is not None:
        cfg["mixed-port"] = int(mixed_port)
    if allow_lan is not None:
        cfg["allow-lan"] = bool(allow_lan)
        if allow_lan:
            cfg["bind-address"] = "*"

    groups: List[Dict[str, Any]] = list(cfg.get("proxy-groups") or [])
    rules: List[str] = [str(r) for r in (cfg.get("rules") or [])]
    main_select = _detect_main_select(groups, rules)

    if not main_select:
        main_select = "🚀 节点选择"
        groups.insert(0, {"name": main_select, "type": "select", "proxies": list(proxy_names)})
        if not any(r.upper().startswith("MATCH,") for r in rules):
            rules.append(f"MATCH,{main_select}")
    else:
        for g in groups:
            if g.get("name") == main_select:
                existing = [p for p in (g.get("proxies") or []) if p not in proxy_names]
                g["proxies"] = list(proxy_names) + existing
                break

    cfg["proxy-groups"] = groups
    cfg["rules"] = rules

    meta: Dict[str, Any] = {
        "template": tmpl_path,
        "servers_count": len(servers),
        "proxies_count": len(proxies),
        "proxy_names": proxy_names,
        "main_select": main_select,
        "rules_count": len(rules),
        "compiled": False,
    }

    if compile_with_profile and profile is not None:
        compiled, cmeta = compile_config(cfg, profile)
        meta["compiled"] = True
        meta["compile_meta"] = cmeta
        return compiled, meta

    return cfg, meta


def deploy_vps_via_ssh(
    host: str,
    ssh_port: int = 22,
    user: str = "root",
    name: str = "VPS",
    public_host: Optional[str] = None,
    vless_port: int = 443,
    hy2_port: int = 443,
    ss_port: int = 24443,
    ss_method: str = "2022-blake3-aes-128-gcm",
    sni: str = "www.apple.com",
    hy2_sni: str = "bing.com",
    service_name: str = "clash-kit-vps",
    disable_vless: bool = False,
    disable_hy2: bool = False,
    disable_ss: bool = False,
    rotate_secrets: bool = False,
    sing_box_bin: Optional[str] = None,
    ssh_identity: Optional[str] = None,
    ssh_password_env: str = "CLASH_KIT_SSH_PASS",
    out_dir: str = "~/.config/clash-kit/vps",
) -> Dict[str, Any]:
    """Upload & run vps/install-vps.sh on any remote Linux VPS and pull back 0600 client artifacts."""
    if not os.path.exists(VPS_INSTALL_SCRIPT_PATH):
        raise VpsError(f"Missing VPS installer script: {VPS_INSTALL_SCRIPT_PATH}")

    target = f"{user}@{host}"
    ssh_base = [
        "ssh",
        "-p", str(int(ssh_port)),
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=15",
    ]
    if ssh_identity:
        ssh_base.extend(["-i", expand_path(ssh_identity) or ssh_identity])

    env = os.environ.copy()
    askpass_path: Optional[str] = None
    password = env.get(ssh_password_env)
    if password:
        fd, askpass_path = tempfile.mkstemp(prefix=".clash-kit-askpass-")
        os.fchmod(fd, 0o700)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f"#!/bin/sh\nprintf '%s\\n' \"${ssh_password_env}\"\n")
        env["SSH_ASKPASS"] = askpass_path
        env["SSH_ASKPASS_REQUIRE"] = "force"
        env.setdefault("DISPLAY", ":0")
        ssh_base.extend([
            "-o", "PubkeyAuthentication=no",
            "-o", "PreferredAuthentications=password,keyboard-interactive",
        ])

    install_args = [
        "--name", name,
        "--host", public_host or host,
        "--vless-port", str(int(vless_port)),
        "--hy2-port", str(int(hy2_port)),
        "--ss-port", str(int(ss_port)),
        "--ss-method", ss_method,
        "--sni", sni,
        "--hy2-sni", hy2_sni,
        "--service-name", service_name,
    ]
    if disable_vless:
        install_args.append("--disable-vless")
    if disable_hy2:
        install_args.append("--disable-hy2")
    if disable_ss:
        install_args.append("--disable-ss")
    if rotate_secrets:
        install_args.append("--rotate-secrets")
    if sing_box_bin:
        install_args.extend(["--sing-box-bin", sing_box_bin])

    bundle_fd, bundle_path = tempfile.mkstemp(prefix="clash-kit-vps-bundle-", suffix=".tar.gz")
    os.close(bundle_fd)
    try:
        with tarfile.open(bundle_path, "w:gz") as tf:
            tf.add(VPS_INSTALL_SCRIPT_PATH, arcname="vps/install-vps.sh")
            tf.add(WGETCLOUD_TEMPLATE_PATH, arcname="templates/wgetcloud-strategy.yaml")
            tf.add(os.path.join(REPO_ROOT, "lib", "__init__.py"), arcname="lib/__init__.py")
            tf.add(os.path.join(REPO_ROOT, "lib", "common.py"), arcname="lib/common.py")
            tf.add(os.path.join(REPO_ROOT, "lib", "compiler.py"), arcname="lib/compiler.py")
            tf.add(os.path.join(REPO_ROOT, "lib", "vps.py"), arcname="lib/vps.py")

        remote_cmd = (
            "set -euo pipefail; "
            "TD=$(mktemp -d /tmp/clash-kit-vps.XXXXXX); "
            "trap 'rm -rf \"$TD\"' EXIT; "
            "tar -xzf - -C \"$TD\"; "
            "chmod +x \"$TD/vps/install-vps.sh\"; "
            f"\"$TD/vps/install-vps.sh\" {' '.join(shlex.quote(a) for a in install_args)}"
        )

        with open(bundle_path, "rb") as bf:
            proc = subprocess.run(
                ssh_base + [target, "bash -c " + shlex.quote(remote_cmd)],
                stdin=bf,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
                timeout=300,
            )
        out_text = proc.stdout.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            raise VpsError(f"Remote VPS install failed (rc={proc.returncode}):\n{out_text}")

        # Fetch generated nodes.json over SSH (never leaves credentials in repo)
        fetch_proc = subprocess.run(
            ssh_base + [target, f"cat /etc/{shlex.quote(service_name)}/client/nodes.json"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=30,
        )
        if fetch_proc.returncode != 0:
            raise VpsError(
                f"Failed to fetch nodes.json from VPS: "
                f"{fetch_proc.stderr.decode('utf-8', errors='replace')}"
            )
        nodes_raw = fetch_proc.stdout.decode("utf-8")
        server_obj = json.loads(nodes_raw)

        local_dir = expand_path(out_dir) or os.path.expanduser("~/.config/clash-kit/vps")
        ensure_dir(local_dir, mode=0o700)
        safe_slug = "".join(c if (c.isalnum() or c in "-_.") else "-" for c in name).strip("-") or "vps"
        nodes_path = os.path.join(local_dir, f"{safe_slug}.nodes.json")
        atomic_write_text(nodes_path, json.dumps(server_obj, indent=2, ensure_ascii=False) + "\n", mode=0o600)

        links = build_shadowrocket_links([server_obj])
        links_text = "\n".join(f"# {n}\n{u}" for n, u in links) + "\n"
        links_path = os.path.join(local_dir, f"{safe_slug}.shadowrocket.txt")
        atomic_write_text(links_path, links_text, mode=0o600)

        sub_b64 = build_shadowrocket_subscription([server_obj])
        sub_path = os.path.join(local_dir, f"{safe_slug}.shadowrocket.b64")
        atomic_write_text(sub_path, sub_b64 + "\n", mode=0o600)

        clash_cfg, rmeta = render_clash_yaml([server_obj], template="wgetcloud")
        clash_path = os.path.join(local_dir, f"{safe_slug}.clash-wgetcloud.yaml")
        atomic_write_yaml(clash_path, clash_cfg, mode=0o600)

        return {
            "install_log": out_text,
            "server": server_obj,
            "nodes_path": nodes_path,
            "links_path": links_path,
            "sub_path": sub_path,
            "clash_path": clash_path,
            "links": links,
            "render_meta": rmeta,
        }
    finally:
        if os.path.exists(bundle_path):
            os.unlink(bundle_path)
        if askpass_path and os.path.exists(askpass_path):
            os.unlink(askpass_path)
