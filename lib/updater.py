#!/usr/bin/env python3
"""Subscription refresh, mihomo core/geodata update checker, validation & rollback."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from .common import (REPO_ROOT, atomic_write_yaml, backup_file, ensure_dir,
                     expand_path, load_yaml, read_secret_line)
from .compiler import compile_config
from .controller import ControllerError, MihomoController

MIHOMO_LATEST_API = "https://api.github.com/repos/MetaCubeX/mihomo/releases/latest"
COUNTRY_MMDB_URL = "https://github.com/MetaCubeX/meta-rules-dat/releases/download/latest/country.mmdb"


class UpdateError(RuntimeError):
    """Raised when apply/update fails."""


def _build_opener(
    use_proxy: bool,
    proxy_port: Optional[int] = None,
    respect_env_when_direct: bool = False,
) -> urllib.request.OpenerDirector:
    if use_proxy and proxy_port:
        proxy_url = f"http://127.0.0.1:{proxy_port}"
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        )
    if use_proxy or respect_env_when_direct:
        return urllib.request.build_opener()
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_get_bytes(
    url: str,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 30,
    use_proxy: bool = False,
    proxy_port: Optional[int] = None,
    respect_env_when_direct: bool = False,
) -> bytes:
    req = urllib.request.Request(url, headers=headers or {})
    opener = _build_opener(
        use_proxy=use_proxy,
        proxy_port=proxy_port,
        respect_env_when_direct=respect_env_when_direct,
    )
    with opener.open(req, timeout=timeout) as resp:
        return resp.read()


def validate_config_with_mihomo(mihomo_bin: str, workdir: str, config_path: str) -> Tuple[bool, str]:
    if not os.path.exists(mihomo_bin):
        return False, f"mihomo binary not found: {mihomo_bin}"
    proc = subprocess.run(
        [mihomo_bin, "-t", "-d", workdir, "-f", config_path],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=30,
    )
    return proc.returncode == 0, (proc.stdout or "").strip()


def fetch_subscription(profile: Dict[str, Any], out_source_path: str) -> str:
    sub = profile.get("subscription") or {}
    pdir = profile.get("_profile_dir")
    url_file = expand_path(sub.get("url_file"), pdir)
    if not url_file or not os.path.exists(url_file):
        raise UpdateError(f"Subscription URL file not found: {url_file}")
    sub_url = read_secret_line(url_file)
    ua = str(sub.get("user_agent", "clash.meta/v1.19.35"))
    timeout = int(sub.get("timeout", 30))
    use_proxy = bool(sub.get("use_proxy_for_fetch", False))
    mixed_port = int((profile.get("network") or {}).get("mixed_port", 7890))

    try:
        raw = _http_get_bytes(
            sub_url,
            headers={"User-Agent": ua},
            timeout=timeout,
            use_proxy=use_proxy,
            proxy_port=mixed_port if use_proxy else None,
        )
    except Exception as exc:
        # Retry via proxy if direct failed and proxy is alive
        if not use_proxy:
            ctl = MihomoController.from_profile(profile, timeout=5)
            if ctl.is_alive():
                raw = _http_get_bytes(
                    sub_url,
                    headers={"User-Agent": ua},
                    timeout=timeout,
                    use_proxy=True,
                    proxy_port=mixed_port,
                )
            else:
                raise UpdateError(f"Failed to fetch subscription: {exc}") from exc
        else:
            raise UpdateError(f"Failed to fetch subscription via proxy: {exc}") from exc

    text = raw.decode("utf-8", errors="strict")
    import yaml

    parsed = yaml.safe_load(text)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("proxies"), list):
        raise UpdateError("Fetched subscription is not valid Clash/mihomo YAML (missing 'proxies')")
    min_proxies = int(sub.get("min_proxies", 1))
    if len(parsed["proxies"]) < min_proxies:
        raise UpdateError(
            f"Fetched subscription has only {len(parsed['proxies'])} proxies (min_proxies={min_proxies})"
        )
    atomic_write_yaml(out_source_path, parsed, mode=0o600)
    return out_source_path


def run_smoke_test(profile: Dict[str, Any]) -> Tuple[bool, List[str]]:
    st = profile.get("smoke_test") or {}
    if not st.get("enabled", True):
        return True, ["smoke test disabled"]
    port = int((profile.get("network") or {}).get("mixed_port", 7890))
    timeout = int(st.get("timeout", 12))
    lines: List[str] = []
    all_ok = True

    for url in st.get("proxy_urls") or []:
        t0 = time.monotonic()
        try:
            opener = _build_opener(use_proxy=True, proxy_port=port)
            req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "clash-kit/1.0"})
            with opener.open(req, timeout=timeout) as resp:
                code = resp.status
            dt = time.monotonic() - t0
            lines.append(f"[proxy  OK] {url} -> HTTP {code} ({dt:.2f}s)")
        except urllib.error.HTTPError as he:
            dt = time.monotonic() - t0
            if he.code < 500:
                lines.append(f"[proxy  OK] {url} -> HTTP {he.code} ({dt:.2f}s)")
            else:
                all_ok = False
                lines.append(f"[proxy ERR] {url} -> HTTP {he.code} ({dt:.2f}s)")
        except Exception as exc:
            dt = time.monotonic() - t0
            all_ok = False
            lines.append(f"[proxy ERR] {url} -> {exc} ({dt:.2f}s)")

    for url in st.get("direct_urls") or []:
        t0 = time.monotonic()
        try:
            opener = _build_opener(use_proxy=False)
            req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "clash-kit/1.0"})
            with opener.open(req, timeout=timeout) as resp:
                code = resp.status
            dt = time.monotonic() - t0
            lines.append(f"[direct OK] {url} -> HTTP {code} ({dt:.2f}s)")
        except urllib.error.HTTPError as he:
            dt = time.monotonic() - t0
            if he.code < 500:
                lines.append(f"[direct OK] {url} -> HTTP {he.code} ({dt:.2f}s)")
            else:
                lines.append(f"[direct WARN] {url} -> HTTP {he.code} ({dt:.2f}s)")
        except Exception as exc:
            dt = time.monotonic() - t0
            lines.append(f"[direct WARN] {url} -> {exc} ({dt:.2f}s)")

    return all_ok, lines


def apply_config(
    profile: Dict[str, Any],
    source_path: Optional[str] = None,
    reload_live: bool = True,
    run_test: bool = True,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Compile, validate, atomically replace, hot-reload, and auto-rollback on failure."""
    pdir = profile.get("_profile_dir")
    out_path = expand_path(profile["output_config"], pdir)
    workdir = expand_path(profile["workdir"], pdir)
    mihomo_bin = expand_path(profile["mihomo_bin"], pdir)
    assert out_path and workdir and mihomo_bin

    ensure_dir(os.path.dirname(os.path.abspath(out_path)), mode=0o700)
    ensure_dir(workdir, mode=0o700)

    if source_path:
        src_path = expand_path(source_path, pdir)
    else:
        cand_source = expand_path(profile.get("source_config"), pdir)
        if cand_source and os.path.exists(cand_source):
            src_path = cand_source
        elif os.path.exists(out_path):
            src_path = out_path
        else:
            raise UpdateError(
                f"No source config found (checked {cand_source} and {out_path}). "
                "Provide --source or run 'clashctl update-sub'."
            )
    assert src_path

    src_cfg = load_yaml(src_path)
    compiled, meta = compile_config(src_cfg, profile)

    # Write candidate temp file in same dir for validation and atomic replace
    tmp_path = f"{out_path}.new"
    atomic_write_yaml(tmp_path, compiled, mode=0o600)
    try:
        ok, val_out = validate_config_with_mihomo(mihomo_bin, workdir, tmp_path)
        if not ok:
            raise UpdateError(f"mihomo -t validation failed:\n{val_out}")

        if dry_run:
            os.unlink(tmp_path)
            meta["dry_run"] = True
            meta["validated"] = True
            return meta

        bak_path = backup_file(out_path, keep=int(profile.get("backups_keep", 10)))
        os.replace(tmp_path, out_path)
        os.chmod(out_path, 0o600)
        meta["backup_path"] = bak_path
        meta["output_config"] = out_path
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise

    ctl = MihomoController.from_profile(profile, timeout=20)
    reloaded = False
    if reload_live and ctl.is_alive():
        try:
            ctl.reload_config(out_path, force=True)
            time.sleep(2.0)
            for sel, fb in meta.get("select_bindings") or []:
                try:
                    ctl.select_proxy(sel, fb)
                except ControllerError:
                    pass
            for fb in meta.get("fallback_groups") or []:
                try:
                    ctl.unpin_fallback(fb)
                except ControllerError:
                    pass
            reloaded = True
        except Exception as exc:
            # Automatic rollback to backup if live reload failed
            if bak_path and os.path.exists(bak_path):
                shutil.copy2(bak_path, out_path)
                os.chmod(out_path, 0o600)
                try:
                    ctl.reload_config(out_path, force=True)
                except Exception:
                    pass
            raise UpdateError(f"Hot-reload failed (rolled back to backup): {exc}") from exc

    meta["reloaded"] = reloaded

    if reload_live and reloaded and run_test:
        time.sleep(3.0)
        ok, test_lines = run_smoke_test(profile)
        meta["smoke_test_ok"] = ok
        meta["smoke_test_lines"] = test_lines
        if not ok and bak_path and os.path.exists(bak_path):
            shutil.copy2(bak_path, out_path)
            os.chmod(out_path, 0o600)
            try:
                ctl.reload_config(out_path, force=True)
            except Exception:
                pass
            raise UpdateError(
                "Smoke test failed after reload (automatically rolled back):\n" + "\n".join(test_lines)
            )

    return meta


def get_local_mihomo_version(mihomo_bin: str) -> Optional[str]:
    if not os.path.exists(mihomo_bin):
        return None
    try:
        proc = subprocess.run(
            [mihomo_bin, "-v"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=10,
        )
        first = (proc.stdout or "").splitlines()[0] if proc.stdout else ""
        for tok in first.split():
            if tok.startswith("v") and tok[1:2].isdigit():
                return tok
        return first or None
    except Exception:
        return None


def _detect_mihomo_asset_name(tag: str) -> str:
    sys_name = platform.system().lower()
    mach = platform.machine().lower()
    if sys_name == "linux":
        if mach in ("x86_64", "amd64"):
            return f"mihomo-linux-amd64-{tag}.gz"
        if mach in ("aarch64", "arm64"):
            return f"mihomo-linux-arm64-{tag}.gz"
    elif sys_name == "darwin":
        if mach in ("arm64", "aarch64"):
            return f"mihomo-darwin-arm64-{tag}.gz"
        if mach in ("x86_64", "amd64"):
            return f"mihomo-darwin-amd64-{tag}.gz"
    raise UpdateError(f"Unsupported platform/arch for mihomo auto-download: {sys_name}/{mach}")


def check_updates(profile: Dict[str, Any]) -> Dict[str, Any]:
    pdir = profile.get("_profile_dir")
    mihomo_bin = expand_path(profile["mihomo_bin"], pdir) or ""
    workdir = expand_path(profile["workdir"], pdir) or ""
    port = int((profile.get("network") or {}).get("mixed_port", 7890))
    ctl = MihomoController.from_profile(profile, timeout=5)
    use_proxy = ctl.is_alive()

    result: Dict[str, Any] = {
        "mihomo_local": get_local_mihomo_version(mihomo_bin),
        "mihomo_latest": None,
        "mihomo_update_available": False,
        "country_mmdb_exists": os.path.exists(os.path.join(workdir, "Country.mmdb")),
        "repo_behind": None,
        "repo_status": "unknown",
    }

    # 1. Check latest mihomo release on GitHub
    try:
        raw = _http_get_bytes(
            MIHOMO_LATEST_API,
            headers={"User-Agent": "clash-kit/1.0", "Accept": "application/vnd.github+json"},
            timeout=15,
            use_proxy=use_proxy,
            proxy_port=port if use_proxy else None,
            respect_env_when_direct=True,
        )
        rel = json.loads(raw.decode("utf-8"))
        tag = rel.get("tag_name")
        result["mihomo_latest"] = tag
        if tag and result["mihomo_local"] and tag != result["mihomo_local"]:
            result["mihomo_update_available"] = True
    except Exception as exc:
        result["mihomo_check_error"] = str(exc)

    # 2. Check clash-kit git repo status if inside git checkout
    if os.path.isdir(os.path.join(REPO_ROOT, ".git")):
        try:
            env = os.environ.copy()
            if use_proxy:
                env.setdefault("https_proxy", f"http://127.0.0.1:{port}")
                env.setdefault("http_proxy", f"http://127.0.0.1:{port}")
            subprocess.run(
                ["git", "-C", REPO_ROOT, "fetch", "--quiet", "origin"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=20,
            )
            cnt = subprocess.run(
                ["git", "-C", REPO_ROOT, "rev-list", "--count", "HEAD..@{u}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=10,
            )
            if cnt.returncode == 0 and cnt.stdout.strip().isdigit():
                behind = int(cnt.stdout.strip())
                result["repo_behind"] = behind
                result["repo_status"] = "up-to-date" if behind == 0 else f"{behind} commit(s) behind"
        except Exception as exc:
            result["repo_status"] = f"check failed: {exc}"

    return result


def upgrade_mihomo_core(profile: Dict[str, Any], target_version: Optional[str] = None) -> Dict[str, Any]:
    pdir = profile.get("_profile_dir")
    mihomo_bin = expand_path(profile["mihomo_bin"], pdir)
    assert mihomo_bin
    port = int((profile.get("network") or {}).get("mixed_port", 7890))
    ctl = MihomoController.from_profile(profile, timeout=5)
    use_proxy = ctl.is_alive()

    api_url = (
        f"https://api.github.com/repos/MetaCubeX/mihomo/releases/tags/{target_version}"
        if target_version
        else MIHOMO_LATEST_API
    )
    raw = _http_get_bytes(
        api_url,
        headers={"User-Agent": "clash-kit/1.0", "Accept": "application/vnd.github+json"},
        timeout=20,
        use_proxy=use_proxy,
        proxy_port=port if use_proxy else None,
        respect_env_when_direct=True,
    )
    rel = json.loads(raw.decode("utf-8"))
    tag = rel["tag_name"]
    asset_name = _detect_mihomo_asset_name(tag)
    asset = next((a for a in rel.get("assets", []) if a.get("name") == asset_name), None)
    if not asset:
        raise UpdateError(f"Release {tag} missing expected asset: {asset_name}")

    dl_url = asset["browser_download_url"]
    expected_digest = asset.get("digest")  # e.g. "sha256:..." when GitHub provides it
    gz_bytes = _http_get_bytes(
        dl_url,
        headers={"User-Agent": "clash-kit/1.0"},
        timeout=120,
        use_proxy=use_proxy,
        proxy_port=port if use_proxy else None,
        respect_env_when_direct=True,
    )
    actual_sha = hashlib.sha256(gz_bytes).hexdigest()
    if expected_digest and expected_digest.startswith("sha256:"):
        want_sha = expected_digest.split(":", 1)[1].strip().lower()
        if actual_sha != want_sha:
            raise UpdateError(f"SHA256 mismatch for {asset_name}: got {actual_sha}, want {want_sha}")

    bin_bytes = gzip.decompress(gz_bytes)
    parent = os.path.dirname(os.path.abspath(mihomo_bin))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_bin = tempfile.mkstemp(prefix=".mihomo-new-", dir=parent)
    try:
        os.fchmod(fd, 0o755)
        with os.fdopen(fd, "wb") as f:
            f.write(bin_bytes)
        ver = get_local_mihomo_version(tmp_bin)
        if not ver:
            raise UpdateError("Downloaded mihomo binary failed '-v' sanity check")
        if os.path.exists(mihomo_bin):
            backup_file(mihomo_bin, keep=3)
        os.replace(tmp_bin, mihomo_bin)
        os.chmod(mihomo_bin, 0o755)
    except Exception:
        if os.path.exists(tmp_bin):
            os.unlink(tmp_bin)
        raise

    return {"version": ver, "path": mihomo_bin, "sha256_gz": actual_sha}


def ensure_country_mmdb(profile: Dict[str, Any], force: bool = False) -> str:
    pdir = profile.get("_profile_dir")
    workdir = expand_path(profile["workdir"], pdir)
    assert workdir
    ensure_dir(workdir, mode=0o700)
    target = os.path.join(workdir, "Country.mmdb")
    if os.path.exists(target) and os.path.getsize(target) > 100_000 and not force:
        return target
    port = int((profile.get("network") or {}).get("mixed_port", 7890))
    ctl = MihomoController.from_profile(profile, timeout=5)
    use_proxy = ctl.is_alive()
    data = _http_get_bytes(
        COUNTRY_MMDB_URL,
        headers={"User-Agent": "clash-kit/1.0"},
        timeout=120,
        use_proxy=use_proxy,
        proxy_port=port if use_proxy else None,
        respect_env_when_direct=True,
    )
    if len(data) < 100_000:
        raise UpdateError("Downloaded Country.mmdb looks truncated")
    fd, tmp = tempfile.mkstemp(prefix=".mmdb-", dir=workdir)
    try:
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, target)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return target
