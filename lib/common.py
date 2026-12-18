#!/usr/bin/env python3
"""Shared helpers for clash-kit (Python 3.8+ compatible, stdlib + PyYAML only)."""
from __future__ import annotations

import copy
import datetime
import glob
import os
import secrets
import shutil
import tempfile
from typing import Any, Dict, List, Optional

import yaml

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CONFIG_DIR = os.path.expanduser("~/.config/clash-kit")
DEFAULT_STATE_DIR = os.path.expanduser("~/.local/share/clash-kit")
DEFAULT_PROFILE_PATH = os.path.join(DEFAULT_CONFIG_DIR, "profile.yaml")


def expand_path(path: Optional[str], base: Optional[str] = None) -> Optional[str]:
    if path is None:
        return None
    expanded = os.path.expanduser(os.path.expandvars(str(path)))
    if base and not os.path.isabs(expanded):
        return os.path.normpath(os.path.join(base, expanded))
    return os.path.normpath(expanded)


def ensure_dir(path: str, mode: int = 0o700) -> str:
    os.makedirs(path, mode=mode, exist_ok=True)
    return path


def load_yaml(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def atomic_write_text(path: str, content: str, mode: int = 0o600) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-", dir=parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        os.chmod(path, mode)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def atomic_write_yaml(path: str, data: Any, mode: int = 0o600) -> None:
    dumped = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    atomic_write_text(path, dumped, mode=mode)


def backup_file(path: str, keep: int = 10) -> Optional[str]:
    if not os.path.exists(path):
        return None
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    bak_path = f"{path}.bak-{ts}"
    idx = 1
    while os.path.exists(bak_path):
        bak_path = f"{path}.bak-{ts}-{idx}"
        idx += 1
    shutil.copy2(path, bak_path)
    os.chmod(bak_path, 0o600)
    if keep > 0:
        pattern = f"{path}.bak-*"
        baks = sorted(glob.glob(pattern))
        for old in baks[:-keep]:
            try:
                os.unlink(old)
            except OSError:
                pass
    return bak_path


def read_secret_line(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if line and not line.startswith("#"):
                return line
    raise ValueError(f"Secret file is empty: {path}")


def ensure_secret(path: str) -> str:
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return read_secret_line(path)
    token = secrets.token_urlsafe(24)
    atomic_write_text(path, token + "\n", mode=0o600)
    return token


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    result = copy.deepcopy(base)
    for key, val in (override or {}).items():
        if isinstance(val, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], val)
        else:
            result[key] = copy.deepcopy(val)
    return result


def default_profile() -> Dict[str, Any]:
    return {
        "name": "default",
        "mihomo_bin": os.path.expanduser("~/.local/bin/mihomo"),
        "workdir": DEFAULT_STATE_DIR,
        "source_config": os.path.join(DEFAULT_CONFIG_DIR, "subscription.source.yaml"),
        "output_config": os.path.join(DEFAULT_CONFIG_DIR, "config.yaml"),
        "subscription": {
            "url_file": os.path.join(DEFAULT_CONFIG_DIR, "subscription.url.secret"),
            "user_agent": "clash.meta/v1.19.35",
            "use_proxy_for_fetch": False,
            "min_proxies": 1,
            "timeout": 30,
        },
        "runtime": {
            "mode": "auto",  # auto | systemd-user | tmux | external
            "systemd_unit": "clash-proxy.service",
            "tmux_session": "clash",
        },
        "network": {
            "mixed_port": 7890,
            "bind_address": "127.0.0.1",
            "allow_lan": False,
            "ipv6": False,
            "tun_enable": False,
            "store_selected": True,
            "mode": "rule",
            "keep_existing_dns": True,
        },
        "controller": {
            "mode": "tcp",  # tcp | unix | both | none
            "listen": "127.0.0.1:9097",
            "secret_file": os.path.join(DEFAULT_CONFIG_DIR, "controller-secret"),
            "unix_socket": None,
        },
        "health_check": {
            "url": "http://www.gstatic.com/generate_204",
            "interval": 300,
            "timeout": 5000,
            "lazy": True,
        },
        "failover": {
            "enabled": True,
            "min_nodes": 1,
            "info_node_exclude_patterns": [
                r"剩余|到期|流量|官网|重置|套餐|过期|通知|公告|客服|群组|频道|续费|地址|域名|订阅|请关闭|覆写|教程",
                r"(?i)\b(expire|traffic|remain|reset|website|renew|notice|support)\b",
            ],
            "main": {
                "enabled": True,
                "select_group": "auto",  # auto-detect from MATCH rule or explicit group name
                "fallback_group": "主出口-故障转移",
                "explicit_order": [],
                "priority_patterns": [
                    r"日本|JP|Japan|Tokyo|Osaka",
                    r"新加坡|狮城|SG|Singapore",
                    r"韩国|KR|Korea|Seoul",
                    r"台湾|TW|Taiwan",
                    r"美国|US|United States",
                    r"英国|UK|德国|DE|法国|FR|欧洲",
                    r"香港|HK|Hong Kong",
                ],
                "deprioritize_patterns": [
                    r"(?i)hy2|hysteria",
                ],
                "exclude_patterns": [],
                "include_remaining": True,
            },
            "ai": {
                "enabled": True,
                "select_group": "auto",  # auto-detect from OpenAI/Anthropic rules or create if inject_rules
                "fallback_group": "AI出口-故障转移",
                "create_select_if_missing": False,
                "create_select_name": "AI-Select",
                "inject_ai_rules_if_missing": False,
                "explicit_order": [],
                "priority_patterns": [
                    r"日本|JP|Japan|Tokyo|Osaka",
                    r"新加坡|狮城|SG|Singapore",
                    r"韩国|KR|Korea|Seoul",
                    r"德国|DE|Germany|英国|UK|法国|FR",
                    r"美国|US|United States",
                    r"台湾|TW|Taiwan",
                ],
                "deprioritize_patterns": [
                    r"(?i)hy2|hysteria",
                ],
                "exclude_patterns": [
                    r"香港|HK|Hong Kong|澳门|MO|Macau|中国|CN|China|俄罗斯|RU|Russia",
                ],
                "include_remaining": True,
            },
        },
        "extra_groups": [],
        "extra_listeners": [],
        "rules": {
            "presets": ["hf-direct", "cn-mirrors-direct"],
            "files": [],
            "extra": [],
        },
        "no_proxy_extra": [
            ".cdn.hf.co",
            ".xethub.hf.co",
            "cdn-lfs.hf.co",
            "cdn-lfs-us-1.hf.co",
            "cdn-lfs-eu-1.hf.co",
            ".hf-mirror.com",
            "pypi.tuna.tsinghua.edu.cn",
            "mirrors.tuna.tsinghua.edu.cn",
            "mirrors.nju.edu.cn",
            "mirrors.ustc.edu.cn",
            "mirror.sjtu.edu.cn",
            "mirrors.aliyun.com",
            "modelscope.cn",
        ],
        "smoke_test": {
            "enabled": True,
            "proxy_urls": [
                "http://www.gstatic.com/generate_204",
                "https://github.com/",
            ],
            "direct_urls": [
                "https://us.aws.cdn.hf.co",
            ],
            "timeout": 12,
        },
        "backups_keep": 10,
    }


def resolve_profile_path(explicit: Optional[str] = None) -> str:
    if explicit:
        return expand_path(explicit) or explicit
    env_path = os.environ.get("CLASH_KIT_PROFILE")
    if env_path:
        return expand_path(env_path) or env_path
    if os.path.exists(DEFAULT_PROFILE_PATH):
        return DEFAULT_PROFILE_PATH
    cwd_profile = os.path.abspath("profile.yaml")
    if os.path.exists(cwd_profile):
        return cwd_profile
    return DEFAULT_PROFILE_PATH


def load_profile(path: Optional[str] = None) -> Dict[str, Any]:
    resolved = resolve_profile_path(path)
    base = default_profile()
    if os.path.exists(resolved):
        user_cfg = load_yaml(resolved) or {}
        if not isinstance(user_cfg, dict):
            raise ValueError(f"Profile must be a YAML mapping: {resolved}")
        merged = deep_merge(base, user_cfg)
    else:
        merged = base
    merged["_profile_path"] = resolved
    merged["_profile_dir"] = os.path.dirname(os.path.abspath(resolved))
    return merged


def load_rule_lines(path: str, vars_map: Optional[Dict[str, str]] = None) -> List[str]:
    rules: List[str] = []
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if vars_map:
                for k, v in vars_map.items():
                    line = line.replace("{" + k + "}", v)
            rules.append(line)
    return rules
