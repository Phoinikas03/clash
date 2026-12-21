#!/usr/bin/env python3
"""Provider-agnostic mihomo/Clash configuration compiler.

Compiles any upstream Clash/mihomo subscription YAML + local profile into a
hardened, failover-enabled, rule-enhanced mihomo configuration.
"""
from __future__ import annotations

import copy
import os
import re
import sys
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .common import (REPO_ROOT, ensure_secret, expand_path, load_rule_lines,
                     load_yaml)

AI_RULE_HINTS = (
    "openai.com",
    "chatgpt.com",
    "anthropic.com",
    "claude.ai",
    "gemini.google.com",
)

BUILTIN_TARGETS = {"DIRECT", "REJECT", "PASS", "COMPATIBLE"}


class CompileError(RuntimeError):
    """Raised when a subscription cannot be safely compiled."""


def _compile_regexes(patterns: Sequence[str]) -> List[re.Pattern]:
    return [re.compile(p) for p in patterns if p]


def _matches_any(text: str, regexes: Sequence[re.Pattern]) -> bool:
    return any(r.search(text) for r in regexes)


def _first_match_index(text: str, regexes: Sequence[re.Pattern]) -> int:
    for idx, r in enumerate(regexes):
        if r.search(text):
            return idx
    return len(regexes)


def _rule_key(rule: str) -> str:
    parts = [p.strip() for p in rule.split(",")]
    if len(parts) >= 3:
        return f"{parts[0].upper()},{parts[1].lower()},"
    return rule.strip().upper()


def _detect_main_select(
    groups: List[Dict[str, Any]], rules: List[str]
) -> Optional[str]:
    select_names = [g["name"] for g in groups if g.get("type") == "select"]
    select_by_name = {g["name"]: g for g in groups if g.get("type") == "select"}
    group_names = {g["name"] for g in groups if "name" in g}

    def _unwrap(target: str) -> str:
        visited: Set[str] = set()
        curr = target
        while curr in select_by_name and curr not in visited:
            visited.add(curr)
            members = [str(m) for m in (select_by_name[curr].get("proxies") or [])]
            has_leaf_node = any(
                m not in group_names and m not in BUILTIN_TARGETS for m in members
            )
            if has_leaf_node:
                return curr
            nested = next(
                (m for m in members if m in select_by_name and m not in visited), None
            )
            if not nested:
                return curr
            curr = nested
        return curr

    for raw in reversed(rules):
        parts = [p.strip() for p in str(raw).split(",")]
        if len(parts) >= 2 and parts[0].upper() == "MATCH":
            target = parts[1]
            if target in select_by_name:
                return _unwrap(target)
    for name in select_names:
        low = name.lower()
        if not any(k in low for k in ("chatgpt", "openai", "claude", "ai", "reject", "ad")):
            return _unwrap(name)
    return _unwrap(select_names[0]) if select_names else None


def _detect_ai_select(
    groups: List[Dict[str, Any]], rules: List[str], main_select: Optional[str]
) -> Optional[str]:
    select_names = {g["name"] for g in groups if g.get("type") == "select"}
    counts: Dict[str, int] = {}
    for raw in rules:
        parts = [p.strip() for p in str(raw).split(",")]
        if len(parts) >= 3:
            domain = parts[1].lower()
            target = parts[2]
            if (
                target in select_names
                and target != main_select
                and target not in BUILTIN_TARGETS
                and any(h in domain for h in AI_RULE_HINTS)
            ):
                counts[target] = counts.get(target, 0) + 1
    if counts:
        return max(counts.items(), key=lambda kv: kv[1])[0]
    for g in groups:
        if g.get("type") == "select" and g["name"] != main_select:
            low = g["name"].lower()
            if any(k in low for k in ("chatgpt", "openai", "claude", "ai")):
                return g["name"]
    return None


def select_nodes(
    proxies: List[Dict[str, Any]],
    spec: Dict[str, Any],
    info_exclude_res: Sequence[re.Pattern],
    warnings: List[str],
    label: str,
    pool_names: Optional[Sequence[str]] = None,
) -> List[str]:
    """Filter and rank proxy nodes in a provider-agnostic way."""
    proxy_by_name = {p["name"]: p for p in proxies if isinstance(p, dict) and "name" in p}
    if pool_names is not None:
        candidates = [proxy_by_name[n] for n in pool_names if n in proxy_by_name]
    else:
        candidates = [p for p in proxies if isinstance(p, dict) and "name" in p]

    exclude_res = list(info_exclude_res) + _compile_regexes(spec.get("exclude_patterns") or [])
    exclude_types = {str(t).lower() for t in (spec.get("exclude_types") or [])}
    explicit_exclude = set(spec.get("exclude_names") or [])

    filtered: List[Dict[str, Any]] = []
    for p in candidates:
        name = str(p["name"])
        ptype = str(p.get("type", "")).lower()
        if name in explicit_exclude:
            continue
        if ptype in exclude_types:
            continue
        if _matches_any(name, exclude_res):
            continue
        filtered.append(p)

    filtered_names = [str(p["name"]) for p in filtered]
    filtered_set = set(filtered_names)
    filtered_type = {str(p["name"]): str(p.get("type", "")).lower() for p in filtered}

    ordered: List[str] = []
    seen: Set[str] = set()

    # 1. Explicit benchmarked order (optional, gracefully skips renamed/removed nodes)
    explicit_order = spec.get("explicit_order") or []
    missing_explicit: List[str] = []
    for name in explicit_order:
        if name in filtered_set and name not in seen:
            ordered.append(name)
            seen.add(name)
        elif name not in proxy_by_name:
            missing_explicit.append(name)
    if missing_explicit:
        warnings.append(
            f"{label}: {len(missing_explicit)} node(s) from explicit_order absent in subscription (skipped)"
        )

    # 2. Pattern-ranked remaining nodes (works across ANY airport provider)
    include_remaining = spec.get("include_remaining", True)
    priority_res = _compile_regexes(spec.get("priority_patterns") or [])
    deprio_res = _compile_regexes(spec.get("deprioritize_patterns") or [])
    deprio_types = {str(t).lower() for t in (spec.get("deprioritize_types") or [])}

    remaining = [n for n in filtered_names if n not in seen]
    if include_remaining or not ordered:
        scored: List[Tuple[int, int, int, str]] = []
        for idx, name in enumerate(remaining):
            is_deprio = (
                1
                if (_matches_any(name, deprio_res) or filtered_type.get(name, "") in deprio_types)
                else 0
            )
            rank = _first_match_index(name, priority_res)
            if not include_remaining and priority_res and rank == len(priority_res):
                continue
            scored.append((is_deprio, rank, idx, name))
        scored.sort(key=lambda item: (item[0], item[1], item[2]))
        for _, _, _, name in scored:
            if name not in seen:
                ordered.append(name)
                seen.add(name)

    # Optional first_node pin for select groups (e.g. dedicated multi-line ports)
    first_node = spec.get("first_node")
    if first_node:
        if first_node in ordered:
            ordered = [first_node] + [n for n in ordered if n != first_node]
        elif first_node in filtered_set:
            ordered = [first_node] + ordered
        else:
            warnings.append(
                f"{label}: preferred first_node '{first_node}' not in available nodes; falling back to first candidate"
            )

    return ordered


def _build_health_fields(base_hc: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    hc = {
        "url": override.get("url", base_hc.get("url", "http://www.gstatic.com/generate_204")),
        "interval": int(override.get("interval", base_hc.get("interval", 300))),
        "timeout": int(override.get("timeout", base_hc.get("timeout", 5000))),
        "lazy": bool(override.get("lazy", base_hc.get("lazy", True))),
    }
    exp = override.get("expected_status", base_hc.get("expected_status"))
    if exp is not None:
        hc["expected-status"] = str(exp)
    return hc


def compile_config(
    source_cfg: Dict[str, Any],
    profile: Dict[str, Any],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Compile upstream subscription dict + profile into final mihomo dict.

    Returns (compiled_config, metadata_summary).
    """
    if not isinstance(source_cfg, dict):
        raise CompileError("Upstream subscription is not a valid YAML mapping")

    cfg = copy.deepcopy(source_cfg)
    proxies = cfg.get("proxies") or []
    if not isinstance(proxies, list) or not proxies:
        raise CompileError("Subscription contains no 'proxies' entries")

    groups: List[Dict[str, Any]] = list(cfg.get("proxy-groups") or [])
    rules: List[str] = [str(r) for r in (cfg.get("rules") or [])]
    warnings: List[str] = []

    pdir = profile.get("_profile_dir")
    net = profile.get("network") or {}
    ctl = profile.get("controller") or {}
    hc_default = profile.get("health_check") or {}
    fo = profile.get("failover") or {}

    # 1. Network / core hardening settings
    ipv6 = bool(net.get("ipv6", False))
    cfg["ipv6"] = ipv6
    if isinstance(cfg.get("dns"), dict):
        cfg["dns"]["ipv6"] = ipv6
    elif not net.get("keep_existing_dns", True):
        cfg["dns"] = {"enable": True, "ipv6": ipv6, "enhanced-mode": "fake-ip"}

    mixed_port = int(net.get("mixed_port", 7890))
    cfg["mixed-port"] = mixed_port
    for legacy_key in ("port", "socks-port"):
        if cfg.get(legacy_key) == mixed_port or net.get("clear_legacy_ports", False):
            cfg.pop(legacy_key, None)

    cfg["allow-lan"] = bool(net.get("allow_lan", False))
    cfg["bind-address"] = str(net.get("bind_address", "127.0.0.1"))
    cfg["mode"] = str(net.get("mode", "rule"))
    cfg.setdefault("profile", {})["store-selected"] = bool(net.get("store_selected", True))
    cfg.setdefault("tun", {})["enable"] = bool(net.get("tun_enable", False))

    # 2. Controller settings (TCP / Unix / both / none)
    ctl_mode = str(ctl.get("mode", "tcp")).lower()
    if ctl_mode in ("tcp", "both"):
        listen = ctl.get("listen") or "127.0.0.1:9097"
        cfg["external-controller"] = str(listen)
        secret_file = expand_path(ctl.get("secret_file"), pdir)
        if secret_file:
            cfg["secret"] = ensure_secret(secret_file)
    elif ctl_mode == "unix":
        # Unix socket is passed via `-ext-ctl-unix` on CLI; keep TCP controller off
        if ctl.get("disable_tcp_when_unix", True):
            cfg.pop("external-controller", None)
            cfg.pop("secret", None)

    # 3. Managed failover & extra groups
    info_exclude_res = _compile_regexes(fo.get("info_node_exclude_patterns") or [])
    min_nodes_global = int(fo.get("min_nodes", 1))

    main_spec = fo.get("main") or {}
    ai_spec = fo.get("ai") or {}
    extra_groups_specs: List[Dict[str, Any]] = list(profile.get("extra_groups") or [])

    managed_names: Set[str] = set()
    if fo.get("enabled", True):
        if main_spec.get("enabled", True):
            managed_names.add(str(main_spec.get("fallback_group", "主出口-故障转移")))
        if ai_spec.get("enabled", True):
            managed_names.add(str(ai_spec.get("fallback_group", "AI出口-故障转移")))
    for eg in extra_groups_specs:
        if eg.get("name"):
            managed_names.add(str(eg["name"]))

    # Strip previously generated managed groups for strict idempotency
    groups = [g for g in groups if g.get("name") not in managed_names]

    # Detect or resolve main & AI select groups
    main_select: Optional[str] = None
    ai_select: Optional[str] = None
    if fo.get("enabled", True) and main_spec.get("enabled", True):
        req_main = str(main_spec.get("select_group", "auto"))
        if req_main == "auto":
            main_select = _detect_main_select(groups, rules)
        else:
            main_select = req_main if any(g.get("name") == req_main for g in groups) else _detect_main_select(groups, rules)
            if main_select != req_main:
                warnings.append(f"Configured main select_group '{req_main}' not found; auto-detected '{main_select}'")
        if not main_select:
            main_select = "Proxy"
            groups.insert(0, {"name": main_select, "type": "select", "proxies": ["DIRECT"]})
            if not any(r.upper().startswith("MATCH,") for r in rules):
                rules.append(f"MATCH,{main_select}")

    if fo.get("enabled", True) and ai_spec.get("enabled", True):
        req_ai = str(ai_spec.get("select_group", "auto"))
        if req_ai == "auto":
            ai_select = _detect_ai_select(groups, rules, main_select)
        else:
            ai_select = req_ai if any(g.get("name") == req_ai for g in groups) else _detect_ai_select(groups, rules, main_select)
            if req_ai != "auto" and ai_select != req_ai:
                warnings.append(f"Configured AI select_group '{req_ai}' not found; auto-detected '{ai_select}'")
        if not ai_select and ai_spec.get("create_select_if_missing", False):
            ai_select = str(ai_spec.get("create_select_name", "AI-Select"))
            if not any(g.get("name") == ai_select for g in groups):
                groups.append({"name": ai_select, "type": "select", "proxies": ["DIRECT"]})

    inserted_groups: List[Dict[str, Any]] = []
    select_bindings: List[Tuple[str, str]] = []
    fallback_groups: List[str] = []
    resolved_pools: Dict[str, List[str]] = {}

    if fo.get("enabled", True) and main_spec.get("enabled", True) and main_select:
        fb_name = str(main_spec.get("fallback_group", "主出口-故障转移"))
        main_nodes = select_nodes(proxies, main_spec, info_exclude_res, warnings, fb_name)
        min_req = int(main_spec.get("min_nodes", min_nodes_global))
        if len(main_nodes) < min_req:
            raise CompileError(f"{fb_name}: only {len(main_nodes)} usable node(s) found (min_nodes={min_req})")
        resolved_pools["main_fallback"] = main_nodes
        resolved_pools[fb_name] = main_nodes
        fb_group: Dict[str, Any] = {
            "name": fb_name,
            "type": "fallback",
            "proxies": main_nodes,
        }
        fb_group.update(_build_health_fields(hc_default, main_spec.get("health_check") or {}))
        inserted_groups.append(fb_group)
        fallback_groups.append(fb_name)
        for g in groups:
            if g.get("name") == main_select:
                g["proxies"] = [fb_name] + [p for p in (g.get("proxies") or []) if p != fb_name]
                select_bindings.append((main_select, fb_name))
                break

    if fo.get("enabled", True) and ai_spec.get("enabled", True) and ai_select:
        fb_name = str(ai_spec.get("fallback_group", "AI出口-故障转移"))
        ai_nodes = select_nodes(proxies, ai_spec, info_exclude_res, warnings, fb_name)
        min_req = int(ai_spec.get("min_nodes", min_nodes_global))
        if len(ai_nodes) < min_req:
            warnings.append(f"{fb_name}: only {len(ai_nodes)} AI-eligible node(s); falling back to all non-info nodes")
            fallback_spec = dict(ai_spec, exclude_patterns=[])
            ai_nodes = select_nodes(proxies, fallback_spec, info_exclude_res, warnings, fb_name)
        if len(ai_nodes) < min_req:
            raise CompileError(f"{fb_name}: only {len(ai_nodes)} usable node(s) found (min_nodes={min_req})")
        resolved_pools["ai_fallback"] = ai_nodes
        resolved_pools[fb_name] = ai_nodes
        fb_group = {
            "name": fb_name,
            "type": "fallback",
            "proxies": ai_nodes,
        }
        fb_group.update(_build_health_fields(hc_default, ai_spec.get("health_check") or {}))
        inserted_groups.append(fb_group)
        fallback_groups.append(fb_name)
        for g in groups:
            if g.get("name") == ai_select:
                g["proxies"] = [fb_name] + [p for p in (g.get("proxies") or []) if p != fb_name]
                select_bindings.append((ai_select, fb_name))
                break

    # Build custom extra_groups (e.g. ssh-failover, multi-line select groups, etc.)
    for eg in extra_groups_specs:
        name = str(eg["name"])
        gtype = str(eg.get("type", "fallback"))
        pool_names: Optional[List[str]] = None
        src_pool = eg.get("source_pool")
        if isinstance(src_pool, str) and src_pool != "all":
            if src_pool in resolved_pools:
                pool_names = list(resolved_pools[src_pool])
        elif isinstance(src_pool, list):
            merged_pool: List[str] = []
            for sp in src_pool:
                for n in resolved_pools.get(str(sp), []):
                    if n not in merged_pool:
                        merged_pool.append(n)
            pool_names = merged_pool if merged_pool else None

        nodes = select_nodes(proxies, eg, info_exclude_res, warnings, name, pool_names=pool_names)
        min_req = int(eg.get("min_nodes", 1))
        if len(nodes) < min_req:
            raise CompileError(f"{name}: only {len(nodes)} usable node(s) found (min_nodes={min_req})")
        resolved_pools[name] = nodes
        entry: Dict[str, Any] = {"name": name, "type": gtype, "proxies": nodes}
        if gtype in ("fallback", "url-test", "load-balance"):
            entry.update(_build_health_fields(hc_default, eg.get("health_check") or eg))
        if gtype == "fallback":
            fallback_groups.append(name)
        inserted_groups.append(entry)

    # Insert managed groups right after main/AI select groups for tidy UI ordering
    anchor_idx = 0
    for idx, g in enumerate(groups):
        if g.get("name") in (main_select, ai_select):
            anchor_idx = idx + 1
    groups[anchor_idx:anchor_idx] = inserted_groups
    cfg["proxy-groups"] = groups

    # 4. Extra listeners (multi-port / bound-group listeners)
    extra_listeners: List[Dict[str, Any]] = list(profile.get("extra_listeners") or [])
    if extra_listeners:
        ours_l = {str(l["name"]) for l in extra_listeners if l.get("name")}
        existing_l = [l for l in (cfg.get("listeners") or []) if l.get("name") not in ours_l]
        built_l: List[Dict[str, Any]] = []
        for l in extra_listeners:
            built_l.append(
                {
                    "name": str(l["name"]),
                    "type": str(l.get("type", "mixed")),
                    "port": int(l["port"]),
                    "listen": str(l.get("listen", "127.0.0.1")),
                    "udp": bool(l.get("udp", False)),
                    "proxy": str(l["proxy"]),
                }
            )
        cfg["listeners"] = existing_l + built_l

    # 5. Modular rules composition (prepend & idempotently deduplicate)
    rules_cfg = profile.get("rules") or {}
    vars_map = {
        "MAIN_GROUP": main_select or "DIRECT",
        "AI_GROUP": ai_select or main_select or "DIRECT",
    }
    prepended_rules: List[str] = []

    # 5a. Inline extra_rules (highest priority, e.g. host-specific exceptions)
    for r in rules_cfg.get("extra") or []:
        line = str(r).strip()
        if not line or line.startswith("#"):
            continue
        for k, v in vars_map.items():
            line = line.replace("{" + k + "}", v)
        prepended_rules.append(line)

    # 5b. Built-in presets from repo rules/<preset>.list
    presets = list(rules_cfg.get("presets") or [])
    if ai_select and ai_spec.get("inject_ai_rules_if_missing", False) and "ai-services" not in presets:
        presets.append("ai-services")
    for preset in presets:
        preset_file = os.path.join(REPO_ROOT, "rules", f"{preset}.list")
        if not os.path.exists(preset_file):
            warnings.append(f"Rule preset not found: {preset} ({preset_file})")
            continue
        prepended_rules.extend(load_rule_lines(preset_file, vars_map))

    # 5c. Local custom rule files
    for rf in rules_cfg.get("files") or []:
        rpath = expand_path(rf, pdir)
        if rpath and os.path.exists(rpath):
            prepended_rules.extend(load_rule_lines(rpath, vars_map))
        else:
            warnings.append(f"Custom rule file not found: {rf}")

    # Deduplicate prepended rules preserving first occurrence
    dedup_prepended: List[str] = []
    prepended_keys: Set[str] = set()
    for r in prepended_rules:
        k = _rule_key(r)
        if k not in prepended_keys:
            dedup_prepended.append(r)
            prepended_keys.add(k)

    filtered_upstream = [r for r in rules if _rule_key(r) not in prepended_keys]
    cfg["rules"] = dedup_prepended + filtered_upstream

    meta = {
        "total_proxies": len(proxies),
        "main_select": main_select,
        "ai_select": ai_select,
        "select_bindings": select_bindings,
        "fallback_groups": fallback_groups,
        "group_node_counts": {g["name"]: len(g.get("proxies") or []) for g in inserted_groups},
        "prepended_rules_count": len(dedup_prepended),
        "listeners_count": len(cfg.get("listeners") or []),
        "mixed_port": mixed_port,
        "warnings": warnings,
    }
    return cfg, meta


def compile_file(src_path: str, profile: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    src_cfg = load_yaml(src_path)
    return compile_config(src_cfg, profile)
