#!/usr/bin/env bash
# Server-agnostic one-command VPS proxy installer for clash-kit.
# Installs official sing-box (VLESS+Vision+REALITY, Hysteria2, Shadowsocks-2022)
# under a hardened systemd service and exports Shadowrocket URIs + Clash/mihomo YAML.
# Never hardcodes any server IP, port, password, or key.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

SERVICE_NAME="clash-kit-vps"
NODE_NAME=""
PUBLIC_HOST=""
VLESS_PORT="443"
HY2_PORT="443"
SS_PORT="24443"
SS_METHOD="2022-blake3-aes-128-gcm"
REALITY_SNI="www.apple.com"
HY2_SNI="bing.com"
ENABLE_VLESS="1"
ENABLE_HY2="1"
ENABLE_SS="1"
SING_BOX_BIN=""
SING_BOX_VERSION=""
ROTATE_SECRETS="0"
ENABLE_BBR="1"
MANAGE_FIREWALL="1"
DO_UNINSTALL="0"
PURGE_CONFIG="0"

usage() {
  cat <<'EOF'
Usage: sudo ./vps/install-vps.sh [options]

Options:
  --name NAME              Node display prefix (default: auto hostname/VPS)
  --host IP_OR_DOMAIN      Public IPv4/IPv6/domain for client configs (default: auto-detect IPv4)
  --vless-port PORT        VLESS+Vision+REALITY TCP port (default: 443)
  --hy2-port PORT          Hysteria2 UDP port (default: 443; does not conflict with TCP 443)
  --ss-port PORT           Shadowsocks-2022 TCP+UDP port (default: 24443)
  --ss-method METHOD       Shadowsocks cipher (default: 2022-blake3-aes-128-gcm)
  --sni DOMAIN             REALITY camouflage SNI (default: www.apple.com)
  --hy2-sni DOMAIN         Hysteria2 self-signed cert SNI (default: bing.com)
  --disable-vless          Disable VLESS+Vision+REALITY inbound
  --disable-hy2            Disable Hysteria2 inbound
  --disable-ss             Disable Shadowsocks inbound
  --service-name NAME      systemd service name (default: clash-kit-vps)
  --sing-box-bin PATH      Reuse an existing sing-box binary instead of downloading
  --sing-box-version TAG   Install specific sing-box tag, e.g. v1.14.10 (default: latest)
  --rotate-secrets         Regenerate UUID, REALITY keys, passwords, and TLS cert
  --no-bbr                 Skip enabling TCP BBR congestion control
  --no-firewall            Skip ufw/firewalld port rules
  --uninstall              Stop and remove the systemd service and binary
  --purge                  With --uninstall, also delete /etc/<service-name>
  -h, --help               Show this help
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --name) NODE_NAME="$2"; shift 2 ;;
    --host) PUBLIC_HOST="$2"; shift 2 ;;
    --vless-port) VLESS_PORT="$2"; shift 2 ;;
    --hy2-port) HY2_PORT="$2"; shift 2 ;;
    --ss-port) SS_PORT="$2"; shift 2 ;;
    --ss-method) SS_METHOD="$2"; shift 2 ;;
    --sni) REALITY_SNI="$2"; shift 2 ;;
    --hy2-sni) HY2_SNI="$2"; shift 2 ;;
    --disable-vless) ENABLE_VLESS="0"; shift ;;
    --disable-hy2) ENABLE_HY2="0"; shift ;;
    --disable-ss) ENABLE_SS="0"; shift ;;
    --service-name) SERVICE_NAME="$2"; shift 2 ;;
    --sing-box-bin) SING_BOX_BIN="$2"; shift 2 ;;
    --sing-box-version) SING_BOX_VERSION="$2"; shift 2 ;;
    --rotate-secrets) ROTATE_SECRETS="1"; shift ;;
    --no-bbr) ENABLE_BBR="0"; shift ;;
    --no-firewall) MANAGE_FIREWALL="0"; shift ;;
    --uninstall) DO_UNINSTALL="1"; shift ;;
    --purge) PURGE_CONFIG="1"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [ "$(id -u)" -ne 0 ]; then
  echo "ERROR: Please run as root (e.g. sudo $0 ...)" >&2
  exit 1
fi

if ! [[ "$SERVICE_NAME" =~ ^[a-zA-Z0-9._-]+$ ]]; then
  echo "ERROR: Invalid --service-name: $SERVICE_NAME" >&2
  exit 2
fi

OPT_DIR="/opt/$SERVICE_NAME"
ETC_DIR="/etc/$SERVICE_NAME"
CLIENT_DIR="$ETC_DIR/client"
UNIT_FILE="/etc/systemd/system/${SERVICE_NAME}.service"

if [ "$DO_UNINSTALL" = "1" ]; then
  systemctl disable --now "${SERVICE_NAME}.service" 2>/dev/null || true
  rm -f "$UNIT_FILE"
  systemctl daemon-reload 2>/dev/null || true
  rm -rf "$OPT_DIR"
  if [ "$PURGE_CONFIG" = "1" ]; then
    rm -rf "$ETC_DIR"
    echo "Uninstalled $SERVICE_NAME and purged $ETC_DIR"
  else
    echo "Uninstalled $SERVICE_NAME (kept config/secrets in $ETC_DIR; pass --purge to remove)"
  fi
  exit 0
fi

if [ "$ENABLE_VLESS" = "0" ] && [ "$ENABLE_HY2" = "0" ] && [ "$ENABLE_SS" = "0" ]; then
  echo "ERROR: At least one protocol must be enabled" >&2
  exit 2
fi

for cmd in python3 curl tar; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "ERROR: Required command not found: $cmd" >&2
    exit 1
  fi
done

if ! command -v systemctl >/dev/null 2>&1; then
  echo "ERROR: systemd (systemctl) is required" >&2
  exit 1
fi

[ -n "$NODE_NAME" ] || NODE_NAME="VPS-$(hostname -s 2>/dev/null || echo node)"

if [ -z "$PUBLIC_HOST" ]; then
  for ip_url in https://api.ipify.org https://ifconfig.me/ip https://ip.sb; do
    cand="$(curl -4 -fsS --max-time 6 "$ip_url" 2>/dev/null | tr -d '[:space:]' || true)"
    if [ -n "$cand" ]; then
      PUBLIC_HOST="$cand"
      break
    fi
  done
fi
if [ -z "$PUBLIC_HOST" ]; then
  echo "ERROR: Could not auto-detect public IP. Pass --host <IP_OR_DOMAIN>." >&2
  exit 1
fi

# 1. Install or reuse sing-box binary
mkdir -p "$OPT_DIR"
TARGET_BIN="$OPT_DIR/sing-box"

if [ -n "$SING_BOX_BIN" ]; then
  if [ ! -x "$SING_BOX_BIN" ]; then
    echo "ERROR: --sing-box-bin not executable: $SING_BOX_BIN" >&2
    exit 1
  fi
  if [ "$(readlink -f "$SING_BOX_BIN")" != "$(readlink -f "$TARGET_BIN" 2>/dev/null || echo "$TARGET_BIN")" ]; then
    install -m 0755 "$SING_BOX_BIN" "$TARGET_BIN"
  fi
elif [ ! -x "$TARGET_BIN" ] || [ -n "$SING_BOX_VERSION" ]; then
  ARCH_RAW="$(uname -m)"
  case "$ARCH_RAW" in
    x86_64|amd64) SB_ARCH="amd64" ;;
    aarch64|arm64) SB_ARCH="arm64" ;;
    *) echo "ERROR: Unsupported architecture: $ARCH_RAW" >&2; exit 1 ;;
  esac

  echo "Fetching official SagerNet/sing-box release (${SING_BOX_VERSION:-latest}, linux/$SB_ARCH)..."
  TMP_DL="$(mktemp -d)"
  trap 'rm -rf "$TMP_DL"' EXIT
  python3 - "$SING_BOX_VERSION" "$SB_ARCH" "$TMP_DL" <<'PY'
import hashlib, json, os, sys, tarfile, urllib.request

req_ver, arch, out_dir = sys.argv[1], sys.argv[2], sys.argv[3]
api_url = (
    f"https://api.github.com/repos/SagerNet/sing-box/releases/tags/{req_ver}"
    if req_ver
    else "https://api.github.com/repos/SagerNet/sing-box/releases/latest"
)
req = urllib.request.Request(
    api_url,
    headers={"User-Agent": "clash-kit-vps/1.0", "Accept": "application/vnd.github+json"},
)
with urllib.request.urlopen(req, timeout=30) as resp:
    rel = json.loads(resp.read().decode("utf-8"))
tag = rel["tag_name"]
ver = tag[1:] if tag.startswith("v") else tag
asset_name = f"sing-box-{ver}-linux-{arch}.tar.gz"
asset = next((a for a in rel.get("assets", []) if a.get("name") == asset_name), None)
if not asset:
    raise SystemExit(f"Release {tag} missing expected asset: {asset_name}")
dl_url = asset["browser_download_url"]
digest = asset.get("digest") or ""

dreq = urllib.request.Request(dl_url, headers={"User-Agent": "clash-kit-vps/1.0"})
with urllib.request.urlopen(dreq, timeout=180) as resp:
    data = resp.read()
if digest.startswith("sha256:"):
    want = digest.split(":", 1)[1].strip().lower()
    got = hashlib.sha256(data).hexdigest()
    if got != want:
        raise SystemExit(f"SHA256 mismatch for {asset_name}: got {got}, want {want}")
tgz = os.path.join(out_dir, asset_name)
with open(tgz, "wb") as f:
    f.write(data)
with tarfile.open(tgz, "r:gz") as tf:
    member = next((m for m in tf.getmembers() if m.isfile() and os.path.basename(m.name) == "sing-box"), None)
    if not member:
        raise SystemExit("sing-box binary not found in archive")
    src = tf.extractfile(member)
    assert src is not None
    out_bin = os.path.join(out_dir, "sing-box")
    with open(out_bin, "wb") as out_f:
        out_f.write(src.read())
os.chmod(out_bin, 0o755)
print(f"Downloaded sing-box {tag} ({asset_name})")
PY
  install -m 0755 "$TMP_DL/sing-box" "$TARGET_BIN"
  rm -rf "$TMP_DL"
  trap - EXIT
fi

SB_VER_LINE="$("$TARGET_BIN" version | head -n 1)"
echo "Using binary: $TARGET_BIN ($SB_VER_LINE)"

# 2. Generate or reuse server credentials & sing-box config
umask 077
mkdir -p "$ETC_DIR" "$CLIENT_DIR"
chmod 700 "$ETC_DIR" "$CLIENT_DIR"

python3 - "$TARGET_BIN" "$ETC_DIR" "$CLIENT_DIR" "$REPO_ROOT" \
  "$NODE_NAME" "$PUBLIC_HOST" \
  "$ENABLE_VLESS" "$VLESS_PORT" "$REALITY_SNI" \
  "$ENABLE_HY2" "$HY2_PORT" "$HY2_SNI" \
  "$ENABLE_SS" "$SS_PORT" "$SS_METHOD" \
  "$ROTATE_SECRETS" <<'PY'
import base64
import json
import os
import re
import subprocess
import sys
import urllib.parse

(
    sb_bin, etc_dir, client_dir, repo_root,
    node_name, public_host,
    en_vless, vless_port, reality_sni,
    en_hy2, hy2_port, hy2_sni,
    en_ss, ss_port, ss_method,
    rotate_s,
) = sys.argv[1:]

en_vless = en_vless == "1"
en_hy2 = en_hy2 == "1"
en_ss = en_ss == "1"
rotate = rotate_s == "1"

state_path = os.path.join(etc_dir, "state.json")
prev = {}
if not rotate and os.path.exists(state_path):
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            prev = json.load(f) or {}
    except Exception:
        prev = {}

def run_sb(*args):
    return subprocess.check_output([sb_bin, *args], text=True).strip()

prev_vless = (prev.get("protocols") or {}).get("vless_reality") or {}
prev_hy2 = (prev.get("protocols") or {}).get("hysteria2") or {}
prev_ss = (prev.get("protocols") or {}).get("shadowsocks") or {}

# VLESS + Vision + REALITY
if en_vless:
    uuid = prev_vless.get("uuid") or run_sb("generate", "uuid")
    priv = prev_vless.get("private_key")
    pub = prev_vless.get("public_key")
    if not priv or not pub:
        kp = run_sb("generate", "reality-keypair")
        m_priv = re.search(r"PrivateKey:\s*(\S+)", kp)
        m_pub = re.search(r"PublicKey:\s*(\S+)", kp)
        if not m_priv or not m_pub:
            raise SystemExit(f"Failed to parse sing-box reality-keypair output: {kp}")
        priv, pub = m_priv.group(1), m_pub.group(1)
    sid = prev_vless.get("short_id") or run_sb("generate", "rand", "--hex", "8")
    vless_state = {
        "enabled": True,
        "port": int(vless_port),
        "uuid": uuid,
        "flow": "xtls-rprx-vision",
        "sni": reality_sni,
        "fingerprint": "chrome",
        "private_key": priv,
        "public_key": pub,
        "short_id": sid,
    }
else:
    vless_state = {"enabled": False}

# Hysteria2
cert_pem = ""
key_pem = ""
if en_hy2:
    hy2_pass = prev_hy2.get("password") or run_sb("generate", "rand", "--hex", "16")
    cert_path = os.path.join(etc_dir, "hy2-cert.pem")
    key_path = os.path.join(etc_dir, "hy2-key.pem")
    if not rotate and os.path.exists(cert_path) and os.path.exists(key_path):
        cert_pem = open(cert_path, encoding="utf-8").read().strip()
        key_pem = open(key_path, encoding="utf-8").read().strip()
    else:
        tls_out = run_sb("generate", "tls-keypair", hy2_sni, "-m", "120")
        m_key = re.search(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z ]*PRIVATE KEY-----", tls_out)
        m_cert = re.search(r"-----BEGIN CERTIFICATE-----[\s\S]+?-----END CERTIFICATE-----", tls_out)
        if not m_key or not m_cert:
            raise SystemExit("Failed to parse sing-box tls-keypair output")
        key_pem = m_key.group(0).strip()
        cert_pem = m_cert.group(0).strip()
        with open(key_path, "w", encoding="utf-8") as f:
            f.write(key_pem + "\n")
        with open(cert_path, "w", encoding="utf-8") as f:
            f.write(cert_pem + "\n")
        os.chmod(key_path, 0o600)
        os.chmod(cert_path, 0o600)
    hy2_state = {
        "enabled": True,
        "port": int(hy2_port),
        "password": hy2_pass,
        "sni": hy2_sni,
        "insecure": True,
    }
else:
    hy2_state = {"enabled": False}

# Shadowsocks
if en_ss:
    prev_method = prev_ss.get("method")
    ss_pass = prev_ss.get("password") if (prev_method == ss_method and not rotate) else None
    if not ss_pass:
        if ss_method == "2022-blake3-aes-128-gcm":
            ss_pass = run_sb("generate", "rand", "--base64", "16")
        elif ss_method.startswith("2022-"):
            ss_pass = run_sb("generate", "rand", "--base64", "32")
        else:
            ss_pass = run_sb("generate", "rand", "--base64", "24")
    ss_state = {
        "enabled": True,
        "port": int(ss_port),
        "method": ss_method,
        "password": ss_pass,
    }
else:
    ss_state = {"enabled": False}

state = {
    "schema_version": 1,
    "name": node_name,
    "host": public_host,
    "protocols": {
        "vless_reality": vless_state,
        "hysteria2": hy2_state,
        "shadowsocks": ss_state,
    },
}

# Build sing-box server config (inline PEM for Hysteria2 so LoadCredential + DynamicUser works cleanly)
inbounds = []
if en_vless:
    inbounds.append({
        "type": "vless",
        "tag": "vless-reality-in",
        "listen": "::",
        "listen_port": vless_state["port"],
        "users": [{"uuid": vless_state["uuid"], "flow": vless_state["flow"]}],
        "tls": {
            "enabled": True,
            "server_name": vless_state["sni"],
            "reality": {
                "enabled": True,
                "handshake": {"server": vless_state["sni"], "server_port": 443},
                "private_key": vless_state["private_key"],
                "short_id": [vless_state["short_id"]],
            },
        },
    })
if en_hy2:
    inbounds.append({
        "type": "hysteria2",
        "tag": "hy2-in",
        "listen": "::",
        "listen_port": hy2_state["port"],
        "users": [{"password": hy2_state["password"]}],
        "tls": {
            "enabled": True,
            "alpn": ["h3"],
            "certificate": [cert_pem],
            "key": [key_pem],
        },
    })
if en_ss:
    inbounds.append({
        "type": "shadowsocks",
        "tag": "ss-in",
        "listen": "::",
        "listen_port": ss_state["port"],
        "method": ss_state["method"],
        "password": ss_state["password"],
    })

sb_cfg = {
    "log": {"level": "warn", "timestamp": True},
    "inbounds": inbounds,
    "outbounds": [{"type": "direct", "tag": "direct"}],
    "route": {
        "rules": [
            {"action": "sniff"},
            {"ip_is_private": True, "action": "reject"},
        ],
        "final": "direct",
    },
}

def write_0600(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, 0o600)

write_0600(state_path, json.dumps(state, indent=2, ensure_ascii=False) + "\n")
cfg_path = os.path.join(etc_dir, "config.json")
write_0600(cfg_path, json.dumps(sb_cfg, indent=2, ensure_ascii=False) + "\n")

# Export client-safe nodes.json (strips server private_key)
client_nodes = {
    "schema_version": 1,
    "name": node_name,
    "host": public_host,
    "protocols": {
        "vless_reality": {k: v for k, v in vless_state.items() if k != "private_key"},
        "hysteria2": dict(hy2_state),
        "shadowsocks": dict(ss_state),
    },
}
write_0600(
    os.path.join(client_dir, "nodes.json"),
    json.dumps(client_nodes, indent=2, ensure_ascii=False) + "\n",
)

# Export Shadowrocket URIs & Base64 subscription (pure stdlib, works even without PyYAML)
host_uri = f"[{public_host}]" if (":" in public_host and not public_host.startswith("[")) else public_host
links = []
if en_vless:
    nm = f"{node_name}-VLESS-REALITY"
    q = urllib.parse.urlencode({
        "encryption": "none",
        "flow": vless_state["flow"],
        "security": "reality",
        "sni": vless_state["sni"],
        "fp": vless_state["fingerprint"],
        "pbk": vless_state["public_key"],
        "sid": vless_state["short_id"],
        "type": "tcp",
    })
    links.append((nm, f"vless://{vless_state['uuid']}@{host_uri}:{vless_state['port']}?{q}#{urllib.parse.quote(nm, safe='')}"))
if en_hy2:
    nm = f"{node_name}-Hysteria2"
    pw_q = urllib.parse.quote(hy2_state["password"], safe="")
    q = urllib.parse.urlencode({"sni": hy2_state["sni"], "insecure": "1"})
    links.append((nm, f"hysteria2://{pw_q}@{host_uri}:{hy2_state['port']}?{q}#{urllib.parse.quote(nm, safe='')}"))
if en_ss:
    nm = f"{node_name}-SS"
    ui = base64.b64encode(f"{ss_state['method']}:{ss_state['password']}".encode("utf-8")).decode("ascii")
    links.append((nm, f"ss://{ui}@{host_uri}:{ss_state['port']}#{urllib.parse.quote(nm, safe='')}"))

write_0600(
    os.path.join(client_dir, "shadowrocket-links.txt"),
    "\n".join(f"# {n}\n{u}" for n, u in links) + "\n",
)
sub_b64 = base64.b64encode(("\n".join(u for _, u in links) + "\n").encode("utf-8")).decode("ascii")
write_0600(os.path.join(client_dir, "shadowrocket-sub.b64"), sub_b64 + "\n")

# Render Clash YAML using WgetCloud template if repo lib + PyYAML are available
tmpl_path = os.path.join(repo_root, "templates", "wgetcloud-strategy.yaml")
if os.path.exists(tmpl_path):
    try:
        import yaml  # noqa: F401
        sys.path.insert(0, repo_root)
        from lib.common import atomic_write_yaml
        from lib.vps import render_clash_yaml
        clash_cfg, _ = render_clash_yaml([client_nodes], template=tmpl_path)
        atomic_write_yaml(os.path.join(client_dir, "clash-wgetcloud.yaml"), clash_cfg, mode=0o600)
        print(f"Rendered Clash YAML -> {os.path.join(client_dir, 'clash-wgetcloud.yaml')}")
    except Exception as exc:
        print(f"Note: skipped on-VPS Clash YAML render ({exc}); use 'clashctl vps render' locally.")
PY

# 3. Validate sing-box config before touching systemd
"$TARGET_BIN" check -c "$ETC_DIR/config.json"
echo "Validated $ETC_DIR/config.json with sing-box check"

# 4. Optional TCP BBR tuning
if [ "$ENABLE_BBR" = "1" ]; then
  CUR_CC="$(sysctl -n net.ipv4.tcp_congestion_control 2>/dev/null || true)"
  if [ "$CUR_CC" != "bbr" ] && sysctl -n net.ipv4.tcp_available_congestion_control 2>/dev/null | grep -qw bbr; then
    cat > /etc/sysctl.d/99-clash-kit-bbr.conf <<'EOF'
net.core.default_qdisc=fq
net.ipv4.tcp_congestion_control=bbr
EOF
    sysctl -p /etc/sysctl.d/99-clash-kit-bbr.conf >/dev/null 2>&1 || true
    echo "Enabled TCP BBR congestion control"
  fi
fi

# 5. Optional firewall rules (only if an active firewall is already running)
if [ "$MANAGE_FIREWALL" = "1" ]; then
  if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
    [ "$ENABLE_VLESS" = "1" ] && ufw allow "${VLESS_PORT}/tcp" >/dev/null || true
    [ "$ENABLE_HY2" = "1" ] && ufw allow "${HY2_PORT}/udp" >/dev/null || true
    if [ "$ENABLE_SS" = "1" ]; then
      ufw allow "${SS_PORT}/tcp" >/dev/null || true
      ufw allow "${SS_PORT}/udp" >/dev/null || true
    fi
    echo "Opened enabled ports in ufw"
  elif command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then
    [ "$ENABLE_VLESS" = "1" ] && firewall-cmd --permanent --add-port="${VLESS_PORT}/tcp" >/dev/null || true
    [ "$ENABLE_HY2" = "1" ] && firewall-cmd --permanent --add-port="${HY2_PORT}/udp" >/dev/null || true
    if [ "$ENABLE_SS" = "1" ]; then
      firewall-cmd --permanent --add-port="${SS_PORT}/tcp" >/dev/null || true
      firewall-cmd --permanent --add-port="${SS_PORT}/udp" >/dev/null || true
    fi
    firewall-cmd --reload >/dev/null || true
    echo "Opened enabled ports in firewalld"
  fi
fi

# 6. Install hardened systemd unit
cat > "$UNIT_FILE" <<EOF
[Unit]
Description=clash-kit VPS multi-protocol proxy ($SERVICE_NAME)
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
DynamicUser=yes
LoadCredential=config.json:$ETC_DIR/config.json
ExecStart=$TARGET_BIN run -c \${CREDENTIALS_DIRECTORY}/config.json
Restart=on-failure
RestartSec=4
NoNewPrivileges=yes
ProtectHome=yes
ProtectSystem=strict
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
RestrictSUIDSGID=yes
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
UMask=0077
MemoryMax=220M
LimitNOFILE=16384

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now "${SERVICE_NAME}.service"
systemctl restart "${SERVICE_NAME}.service"
sleep 1
if ! systemctl is-active --quiet "${SERVICE_NAME}.service"; then
  journalctl -u "${SERVICE_NAME}.service" -n 30 --no-pager >&2 || true
  echo "ERROR: ${SERVICE_NAME}.service failed to start" >&2
  exit 1
fi

echo "Started ${SERVICE_NAME}.service successfully!"
echo "Client artifacts (0600):"
echo "  nodes.json            : $CLIENT_DIR/nodes.json"
echo "  Shadowrocket URIs     : $CLIENT_DIR/shadowrocket-links.txt"
echo "  Shadowrocket Base64   : $CLIENT_DIR/shadowrocket-sub.b64"
if [ -f "$CLIENT_DIR/clash-wgetcloud.yaml" ]; then
  echo "  Clash WgetCloud YAML  : $CLIENT_DIR/clash-wgetcloud.yaml"
fi
