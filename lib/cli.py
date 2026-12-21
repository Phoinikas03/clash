#!/usr/bin/env python3
"""Command-line interface for clash-kit (clashctl)."""
from __future__ import annotations

import argparse
import os
import shlex
import socket
import subprocess
import sys
from typing import Any, Dict, List, Optional

from . import __version__
from .common import (REPO_ROOT, atomic_write_text, atomic_write_yaml,
                     ensure_dir, expand_path, load_profile, load_yaml)
from .controller import ControllerError, MihomoController
from .updater import (UpdateError, apply_config, check_updates,
                      ensure_country_mmdb, fetch_subscription,
                      get_local_mihomo_version, run_smoke_test,
                      upgrade_mihomo_core)
from .vps import (VpsError, build_shadowrocket_links,
                  build_shadowrocket_subscription, deploy_vps_via_ssh,
                  load_vps_nodes, render_clash_yaml)


def _cmd_status(profile: Dict[str, Any], args: argparse.Namespace) -> int:
    pdir = profile.get("_profile_dir")
    out_cfg = expand_path(profile["output_config"], pdir) or ""
    mihomo_bin = expand_path(profile["mihomo_bin"], pdir) or ""
    ctl = MihomoController.from_profile(profile, timeout=8)
    host = profile.get("name") or socket.gethostname()
    net = profile.get("network") or {}
    port = net.get("mixed_port", 7890)
    ctl_cfg = profile.get("controller") or {}
    ctl_desc = (
        f"unix:{ctl_cfg.get('unix_socket')}"
        if ctl_cfg.get("mode") == "unix"
        else f"tcp:{ctl_cfg.get('listen')}"
    )
    ver_local = get_local_mihomo_version(mihomo_bin) or "missing"
    alive = ctl.is_alive()
    live_ver = ""
    if alive:
        try:
            live_ver = ctl.version().get("version", "")
        except ControllerError:
            pass

    print(f"Host/Profile : {host} ({profile.get('_profile_path')})")
    print(f"Runtime      : {'RUNNING' if alive else 'STOPPED'}  port=127.0.0.1:{port}  ctl={ctl_desc}")
    print(f"Core         : local={ver_local}  live={live_ver or '-'}  config={out_cfg}")

    cfg_groups: Dict[str, Dict[str, Any]] = {}
    if os.path.exists(out_cfg):
        try:
            c = load_yaml(out_cfg) or {}
            for g in c.get("proxy-groups") or []:
                if isinstance(g, dict) and "name" in g:
                    cfg_groups[g["name"]] = g
            listeners = c.get("listeners") or []
            if listeners:
                l_desc = ", ".join(f"{l.get('port')}->{l.get('proxy')}" for l in listeners)
                print(f"Listeners    : {l_desc}")
        except Exception:
            pass

    if not alive:
        print("\n(controller unreachable — start mihomo first to inspect live proxy groups)")
        return 0

    proxies = ctl.get_proxies()
    rows: List[List[str]] = []
    for name, g in cfg_groups.items():
        gtype = str(g.get("type", ""))
        if gtype not in ("select", "fallback", "url-test", "load-balance"):
            continue
        live = proxies.get(name) or {}
        now = str(live.get("now", "-"))
        fixed = live.get("fixed")
        interval = f"{g['interval']}s" if g.get("interval") else "-"
        lazy = str(g.get("lazy")).lower() if "lazy" in g else "-"
        auto_fb = "✅" if (gtype == "fallback" and not fixed) else ("📌fixed" if fixed else "-")
        # Show last latency of active node if available
        delay_s = "-"
        node_info = proxies.get(now) or {}
        hist = node_info.get("history") or []
        if hist:
            d = hist[-1].get("delay", 0)
            delay_s = f"{d}ms" if d else "fail"
        rows.append([name, gtype, interval, lazy, auto_fb, now, delay_s])

    if rows:
        headers = ["Group", "Type", "Interval", "Lazy", "AutoFailover", "Active", "Delay"]
        print()
        print(" | ".join(headers))
        print(" | ".join("-" * len(h) for h in headers))
        for r in rows:
            print(" | ".join(r))
    return 0


def _cmd_apply(profile: Dict[str, Any], args: argparse.Namespace) -> int:
    meta = apply_config(
        profile,
        source_path=args.source,
        reload_live=not args.no_reload,
        run_test=not args.no_test,
        dry_run=args.dry_run,
    )
    for w in meta.get("warnings") or []:
        print(f"[WARN] {w}", file=sys.stderr)
    if meta.get("dry_run"):
        print(
            f"Dry-run OK: {meta['total_proxies']} proxies, "
            f"main={meta['main_select']}, ai={meta['ai_select']}, "
            f"prepended_rules={meta['prepended_rules_count']}, "
            f"groups={meta['group_node_counts']}"
        )
        return 0
    print(
        f"Applied OK -> {meta['output_config']} "
        f"(port={meta['mixed_port']}, proxies={meta['total_proxies']}, "
        f"rules+={meta['prepended_rules_count']}, reloaded={meta['reloaded']})"
    )
    if meta.get("backup_path"):
        print(f"Backup     -> {meta['backup_path']}")
    for line in meta.get("smoke_test_lines") or []:
        print(f"  {line}")
    return 0


def _cmd_update_sub(profile: Dict[str, Any], args: argparse.Namespace) -> int:
    pdir = profile.get("_profile_dir")
    src_path = expand_path(profile["source_config"], pdir)
    assert src_path
    ensure_dir(os.path.dirname(os.path.abspath(src_path)), mode=0o700)
    print("Fetching subscription...")
    fetch_subscription(profile, src_path)
    print(f"Saved upstream source -> {src_path} (0600)")
    args.source = src_path
    return _cmd_apply(profile, args)


def _cmd_check_update(profile: Dict[str, Any], args: argparse.Namespace) -> int:
    res = check_updates(profile)
    print(f"mihomo local  : {res.get('mihomo_local')}")
    print(f"mihomo latest : {res.get('mihomo_latest')}")
    if res.get("mihomo_check_error"):
        print(f"mihomo check  : ERROR ({res['mihomo_check_error']})")
    elif res.get("mihomo_update_available"):
        print("mihomo status : UPDATE AVAILABLE (run 'clashctl upgrade-core')")
    else:
        print("mihomo status : up-to-date")
    print(f"Country.mmdb  : {'present' if res.get('country_mmdb_exists') else 'MISSING'}")
    print(f"clash-kit repo: {res.get('repo_status')}")
    return 0


def _cmd_upgrade_core(profile: Dict[str, Any], args: argparse.Namespace) -> int:
    res = upgrade_mihomo_core(profile, target_version=args.version)
    print(f"Upgraded mihomo -> {res['version']} at {res['path']} (gz sha256={res['sha256_gz'][:16]}...)")
    if args.ensure_mmdb:
        mmdb = ensure_country_mmdb(profile, force=True)
        print(f"Updated Country.mmdb -> {mmdb}")
    print("Note: restart mihomo service/tmux session when convenient to load the new binary.")
    return 0


def _cmd_upgrade_self(profile: Dict[str, Any], args: argparse.Namespace) -> int:
    if not os.path.isdir(os.path.join(REPO_ROOT, ".git")):
        raise UpdateError(f"Not a git checkout: {REPO_ROOT}")
    port = int((profile.get("network") or {}).get("mixed_port", 7890))
    ctl = MihomoController.from_profile(profile, timeout=5)
    env = os.environ.copy()
    if ctl.is_alive():
        env.setdefault("https_proxy", f"http://127.0.0.1:{port}")
        env.setdefault("http_proxy", f"http://127.0.0.1:{port}")
    subprocess.run(["git", "-C", REPO_ROOT, "pull", "--ff-only"], env=env, check=True)
    print("clash-kit updated. Re-run 'clashctl apply' if rules or compiler changed.")
    return 0


def _cmd_switch(profile: Dict[str, Any], args: argparse.Namespace) -> int:
    ctl = MihomoController.from_profile(profile, timeout=10)
    ctl.select_proxy(args.group, args.node)
    print(f"Switched {args.group} -> {args.node}")
    return 0


def _cmd_unpin(profile: Dict[str, Any], args: argparse.Namespace) -> int:
    ctl = MihomoController.from_profile(profile, timeout=10)
    targets = [args.group] if args.group else []
    if not targets:
        pdir = profile.get("_profile_dir")
        out_cfg = expand_path(profile["output_config"], pdir)
        if out_cfg and os.path.exists(out_cfg):
            c = load_yaml(out_cfg) or {}
            targets = [
                g["name"]
                for g in (c.get("proxy-groups") or [])
                if isinstance(g, dict) and g.get("type") == "fallback"
            ]
    for g in targets:
        ok = ctl.unpin_fallback(g)
        print(f"Unpin {g}: {'ok' if ok else 'skipped'}")
    return 0


def _cmd_test(profile: Dict[str, Any], args: argparse.Namespace) -> int:
    ok, lines = run_smoke_test(profile)
    for line in lines:
        print(line)
    return 0 if ok else 1


def _cmd_shell_env(profile: Dict[str, Any], args: argparse.Namespace) -> int:
    port = int((profile.get("network") or {}).get("mixed_port", 7890))
    base_no_proxy = ["localhost", "127.0.0.1", "::1"]
    extras = [str(x) for x in (profile.get("no_proxy_extra") or [])]
    seen = set()
    merged: List[str] = []
    for item in base_no_proxy + extras:
        if item and item not in seen:
            merged.append(item)
            seen.add(item)
    no_proxy_str = ",".join(merged)
    print(f"export CLASH_KIT_PORT={port}")
    print(f"export CLASH_KIT_NO_PROXY={shlex.quote(no_proxy_str)}")
    print(f"export http_proxy=http://127.0.0.1:{port}")
    print(f"export https_proxy=http://127.0.0.1:{port}")
    print(f"export all_proxy=socks5h://127.0.0.1:{port}")
    print(f"export HTTP_PROXY=http://127.0.0.1:{port}")
    print(f"export HTTPS_PROXY=http://127.0.0.1:{port}")
    print(f"export ALL_PROXY=socks5h://127.0.0.1:{port}")
    print(f"export no_proxy={shlex.quote(no_proxy_str)}")
    print(f"export NO_PROXY={shlex.quote(no_proxy_str)}")
    return 0


def _cmd_timer(profile: Dict[str, Any], enable: bool, on_calendar: str) -> int:
    unit_dir = os.path.expanduser("~/.config/systemd/user")
    svc_path = os.path.join(unit_dir, "clash-kit-update.service")
    tmr_path = os.path.join(unit_dir, "clash-kit-update.timer")
    if not enable:
        subprocess.run(
            ["systemctl", "--user", "disable", "--now", "clash-kit-update.timer"],
            check=False,
        )
        print("Disabled clash-kit-update.timer")
        return 0

    os.makedirs(unit_dir, exist_ok=True)
    clashctl_bin = os.path.join(REPO_ROOT, "bin", "clashctl")
    profile_path = profile.get("_profile_path") or ""
    pdir = profile.get("_profile_dir")
    sub_url_file = expand_path((profile.get("subscription") or {}).get("url_file"), pdir)
    has_sub = bool(sub_url_file and os.path.exists(sub_url_file))
    action = "update-sub" if has_sub else "check-update"

    svc_tmpl = open(os.path.join(REPO_ROOT, "templates", "clash-auto-update.service.tmpl"), encoding="utf-8").read()
    tmr_tmpl = open(os.path.join(REPO_ROOT, "templates", "clash-auto-update.timer.tmpl"), encoding="utf-8").read()
    svc_body = (
        svc_tmpl.replace("{{CLASHCTL_BIN}}", clashctl_bin)
        .replace("{{PROFILE_PATH}}", profile_path)
        .replace("{{ACTION}}", action)
    )
    tmr_body = tmr_tmpl.replace("{{ON_CALENDAR}}", on_calendar)
    with open(svc_path, "w", encoding="utf-8") as f:
        f.write(svc_body)
    with open(tmr_path, "w", encoding="utf-8") as f:
        f.write(tmr_body)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", "clash-kit-update.timer"], check=True)
    print(f"Enabled clash-kit-update.timer ({on_calendar}, action={action})")
    return 0


def _cmd_vps(profile: Dict[str, Any], args: argparse.Namespace) -> int:
    if args.vps_cmd == "render":
        servers = load_vps_nodes(args.nodes)
        cfg, meta = render_clash_yaml(
            servers,
            template=args.template,
            profile=profile,
            compile_with_profile=args.compile,
            mixed_port=args.mixed_port,
            allow_lan=True if args.allow_lan else None,
        )
        if args.out == "-":
            import yaml

            sys.stdout.write(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False))
            return 0
        out_path = expand_path(args.out) or args.out
        atomic_write_yaml(out_path, cfg, mode=0o600)
        print(
            f"Rendered Clash YAML -> {out_path} (0600) "
            f"(servers={meta['servers_count']}, proxies={meta['proxies_count']}, "
            f"main={meta['main_select']}, rules={meta['rules_count']}, compiled={meta['compiled']})"
        )
        return 0

    if args.vps_cmd == "links":
        servers = load_vps_nodes(args.nodes)
        if args.format == "base64":
            content = build_shadowrocket_subscription(servers) + "\n"
        elif args.format == "uri":
            links = build_shadowrocket_links(servers)
            content = "\n".join(u for _, u in links) + "\n"
        else:
            links = build_shadowrocket_links(servers)
            content = "\n".join(f"# {n}\n{u}" for n, u in links) + "\n"
        if args.out:
            out_path = expand_path(args.out) or args.out
            atomic_write_text(out_path, content, mode=0o600)
            print(f"Wrote Shadowrocket links -> {out_path} (0600)")
        else:
            sys.stdout.write(content)
        return 0

    if args.vps_cmd == "deploy":
        res = deploy_vps_via_ssh(
            host=args.host,
            ssh_port=args.ssh_port,
            user=args.user,
            name=args.name,
            public_host=args.public_host,
            vless_port=args.vless_port,
            hy2_port=args.hy2_port,
            ss_port=args.ss_port,
            ss_method=args.ss_method,
            sni=args.sni,
            hy2_sni=args.hy2_sni,
            service_name=args.service_name,
            disable_vless=args.disable_vless,
            disable_hy2=args.disable_hy2,
            disable_ss=args.disable_ss,
            rotate_secrets=args.rotate_secrets,
            sing_box_bin=args.sing_box_bin,
            ssh_identity=args.identity,
            out_dir=args.out_dir,
        )
        print(res["install_log"].rstrip())
        print("\nLocal 0600 artifacts saved:")
        print(f"  nodes.json            : {res['nodes_path']}")
        print(f"  Shadowrocket URIs     : {res['links_path']}")
        print(f"  Shadowrocket Base64   : {res['sub_path']}")
        print(f"  Clash WgetCloud YAML  : {res['clash_path']}")
        return 0

    raise VpsError(f"Unknown vps subcommand: {args.vps_cmd}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="clashctl",
        description="Provider-agnostic mihomo/Clash deployment, failover & rules toolkit",
    )
    parser.add_argument("--version", action="version", version=f"clash-kit {__version__}")
    parser.add_argument("-p", "--profile", help="Path to local profile.yaml")

    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show proxy runtime, failover groups, and active nodes")

    p_apply = sub.add_parser("apply", help="Compile config, validate with mihomo -t, and hot-reload")
    p_apply.add_argument("-s", "--source", help="Upstream subscription YAML to compile from")
    p_apply.add_argument("--no-reload", action="store_true", help="Write config without calling controller reload")
    p_apply.add_argument("--no-test", action="store_true", help="Skip post-reload smoke test")
    p_apply.add_argument("--dry-run", action="store_true", help="Compile and validate only; do not overwrite")

    p_usub = sub.add_parser("update-sub", help="Fetch subscription URL, compile, validate, reload & verify")
    p_usub.add_argument("--no-reload", action="store_true")
    p_usub.add_argument("--no-test", action="store_true")
    p_usub.add_argument("--dry-run", action="store_true")

    sub.add_parser("check-update", help="Check for newer mihomo core, Country.mmdb, and clash-kit commits")

    p_ucore = sub.add_parser("upgrade-core", help="Download and verify mihomo core release binary")
    p_ucore.add_argument("--version", help="Specific tag, e.g. v1.19.35 (default: latest)")
    p_ucore.add_argument("--ensure-mmdb", action="store_true", help="Also refresh Country.mmdb")

    sub.add_parser("upgrade-self", help="Fast-forward git pull clash-kit repository")

    p_sw = sub.add_parser("switch", help="Manually switch a select group to a target node/group")
    p_sw.add_argument("group", help="Group name")
    p_sw.add_argument("node", help="Target node or subgroup name")

    p_unpin = sub.add_parser("unpin", help="Clear manual pin on fallback group(s) so auto-failover resumes")
    p_unpin.add_argument("group", nargs="?", help="Optional specific fallback group (default: all fallback groups)")

    sub.add_parser("test", help="Run proxy + direct connectivity smoke test")
    sub.add_parser("shell-env", help="Print shell export statements for proxy & NO_PROXY")

    p_et = sub.add_parser("enable-timer", help="Install and enable systemd --user auto-check/update timer")
    p_et.add_argument("--on-calendar", default="daily", help="systemd OnCalendar expression (default: daily)")
    sub.add_parser("disable-timer", help="Disable systemd --user auto-check/update timer")

    p_vps = sub.add_parser("vps", help="Deploy self-hosted VPS nodes & render WgetCloud Clash YAML / Shadowrocket links")
    vps_sub = p_vps.add_subparsers(dest="vps_cmd", required=True)

    p_vr = vps_sub.add_parser("render", help="Render Clash/mihomo YAML from one or more VPS nodes.json files")
    p_vr.add_argument("--nodes", nargs="+", required=True, help="VPS nodes.json file(s) or directory")
    p_vr.add_argument("--template", default="wgetcloud", help="Strategy template ('wgetcloud' or YAML path)")
    p_vr.add_argument("-o", "--out", default="-", help="Output YAML path (0600) or '-' for stdout")
    p_vr.add_argument("--mixed-port", type=int, help="Override mixed-port in rendered YAML")
    p_vr.add_argument("--allow-lan", action="store_true", help="Set allow-lan: true in rendered YAML")
    p_vr.add_argument("--compile", action="store_true", help="Also run clash-kit compiler (failover + local rules)")

    p_vl = vps_sub.add_parser("links", help="Export Shadowrocket share URIs or Base64 subscription")
    p_vl.add_argument("--nodes", nargs="+", required=True, help="VPS nodes.json file(s) or directory")
    p_vl.add_argument("--format", choices=["text", "uri", "base64"], default="text")
    p_vl.add_argument("-o", "--out", help="Write links to 0600 file instead of stdout")

    p_vd = vps_sub.add_parser("deploy", help="Deploy sing-box multi-protocol server onto any Linux VPS via SSH")
    p_vd.add_argument("--host", required=True, help="VPS SSH host/IP")
    p_vd.add_argument("--ssh-port", type=int, default=22, help="SSH port (default: 22)")
    p_vd.add_argument("--user", default="root", help="SSH user (default: root)")
    p_vd.add_argument("--name", default="VPS", help="Node display prefix, e.g. US-VPS")
    p_vd.add_argument("--public-host", help="Public IP/domain for client configs (default: same as --host)")
    p_vd.add_argument("--vless-port", type=int, default=443)
    p_vd.add_argument("--hy2-port", type=int, default=443)
    p_vd.add_argument("--ss-port", type=int, default=24443)
    p_vd.add_argument("--ss-method", default="2022-blake3-aes-128-gcm")
    p_vd.add_argument("--sni", default="www.apple.com", help="REALITY camouflage SNI")
    p_vd.add_argument("--hy2-sni", default="bing.com", help="Hysteria2 self-signed cert SNI")
    p_vd.add_argument("--service-name", default="clash-kit-vps")
    p_vd.add_argument("--sing-box-bin", help="Reuse an existing sing-box binary path on the VPS")
    p_vd.add_argument("--disable-vless", action="store_true")
    p_vd.add_argument("--disable-hy2", action="store_true")
    p_vd.add_argument("--disable-ss", action="store_true")
    p_vd.add_argument("--rotate-secrets", action="store_true")
    p_vd.add_argument("-i", "--identity", help="SSH private key file")
    p_vd.add_argument("--out-dir", default="~/.config/clash-kit/vps", help="Local dir to store 0600 client artifacts")

    args = parser.parse_args(argv)
    profile = load_profile(args.profile)

    try:
        if args.cmd == "status":
            return _cmd_status(profile, args)
        if args.cmd == "apply":
            return _cmd_apply(profile, args)
        if args.cmd == "update-sub":
            return _cmd_update_sub(profile, args)
        if args.cmd == "check-update":
            return _cmd_check_update(profile, args)
        if args.cmd == "upgrade-core":
            return _cmd_upgrade_core(profile, args)
        if args.cmd == "upgrade-self":
            return _cmd_upgrade_self(profile, args)
        if args.cmd == "switch":
            return _cmd_switch(profile, args)
        if args.cmd == "unpin":
            return _cmd_unpin(profile, args)
        if args.cmd == "test":
            return _cmd_test(profile, args)
        if args.cmd == "shell-env":
            return _cmd_shell_env(profile, args)
        if args.cmd == "enable-timer":
            return _cmd_timer(profile, enable=True, on_calendar=args.on_calendar)
        if args.cmd == "disable-timer":
            return _cmd_timer(profile, enable=False, on_calendar="daily")
        if args.cmd == "vps":
            return _cmd_vps(profile, args)
    except (UpdateError, ControllerError, VpsError, ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
