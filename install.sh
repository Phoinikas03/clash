#!/usr/bin/env bash
# One-command installer / zero-downtime adopter for clash-kit.
# Works on fresh Linux/macOS machines and existing mihomo/Clash hosts.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROFILE_PATH="${CLASH_KIT_PROFILE:-$HOME/.config/clash-kit/profile.yaml}"
NAME="$(hostname -s 2>/dev/null || hostname)"
PORT="7890"
CTL_MODE="tcp"
CTL_LISTEN="127.0.0.1:9097"
CTL_UNIX=""
CTL_SECRET_FILE=""
RUNTIME_MODE="auto"
MIHOMO_BIN="$HOME/.local/bin/mihomo"
WORKDIR="$HOME/.local/share/clash-kit"
OUTPUT_CONFIG="$HOME/.config/clash-kit/config.yaml"
SOURCE_CONFIG=""
SUB_URL=""
SUB_URL_FILE=""
INTERVAL="300"
LAZY="true"
FORCE_PROFILE="0"
ENABLE_TIMER="0"
TIMER_CALENDAR="daily"
SETUP_SHELL="0"
NO_START="0"
NO_TEST="0"

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

Options:
  --profile PATH          Local profile path (default: ~/.config/clash-kit/profile.yaml)
  --force-profile         Overwrite existing profile.yaml with CLI flags
  --name NAME             Display name for this host
  --port PORT             Mixed proxy port (default: 7890; e.g. 7897 for custom port)
  --controller-port PORT  TCP controller port on 127.0.0.1 (default: 9097)
  --controller-unix PATH  Use Unix socket controller instead of TCP
  --secret-file PATH      Path to controller secret file
  --mode MODE             Runtime mode: auto | systemd-user | tmux | external (default: auto)
  --mihomo-bin PATH       Existing or target mihomo binary path
  --workdir PATH          mihomo working directory (Country.mmdb / cache)
  --config PATH           Output compiled mihomo YAML path
  --source PATH           Existing upstream subscription YAML to compile from
  --sub-url URL           Subscription URL (saved securely to 0600 file, never printed)
  --sub-url-file PATH     Path to 0600 file containing subscription URL
  --interval SEC          Fallback health-check interval seconds (default: 300)
  --no-lazy               Disable lazy health check (default: lazy=true)
  --enable-timer          Install and enable systemd --user periodic update/check timer
  --timer-calendar EXPR   OnCalendar schedule for timer (default: daily)
  --setup-shell           Add proxy-env.sh source hook into ~/.bashrc
  --no-start              Do not start systemd/tmux service (still hot-reloads if alive)
  --no-test               Skip post-reload smoke test
  -h, --help              Show this help
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --profile) PROFILE_PATH="$2"; shift 2 ;;
    --force-profile) FORCE_PROFILE="1"; shift ;;
    --name) NAME="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --controller-port) CTL_MODE="tcp"; CTL_LISTEN="127.0.0.1:$2"; shift 2 ;;
    --controller-unix) CTL_MODE="unix"; CTL_UNIX="$2"; shift 2 ;;
    --secret-file) CTL_SECRET_FILE="$2"; shift 2 ;;
    --mode) RUNTIME_MODE="$2"; shift 2 ;;
    --mihomo-bin) MIHOMO_BIN="$2"; shift 2 ;;
    --workdir) WORKDIR="$2"; shift 2 ;;
    --config) OUTPUT_CONFIG="$2"; shift 2 ;;
    --source) SOURCE_CONFIG="$2"; shift 2 ;;
    --sub-url) SUB_URL="$2"; shift 2 ;;
    --sub-url-file) SUB_URL_FILE="$2"; shift 2 ;;
    --interval) INTERVAL="$2"; shift 2 ;;
    --no-lazy) LAZY="false"; shift ;;
    --enable-timer) ENABLE_TIMER="1"; shift ;;
    --timer-calendar) TIMER_CALENDAR="$2"; shift 2 ;;
    --setup-shell) SETUP_SHELL="1"; shift ;;
    --no-start) NO_START="1"; shift ;;
    --no-test) NO_TEST="1"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if ! command -v python3 >/dev/null 2>&1; then
  echo "ERROR: python3 is required" >&2
  exit 1
fi
if ! python3 -c "import yaml" >/dev/null 2>&1; then
  echo "ERROR: PyYAML (python3-yaml / pip install pyyaml) is required" >&2
  exit 1
fi

chmod +x "$REPO_ROOT/bin/clashctl" "$REPO_ROOT/install.sh"
mkdir -p "$HOME/.local/bin" "$(dirname "$PROFILE_PATH")"
ln -sfn "$REPO_ROOT/bin/clashctl" "$HOME/.local/bin/clashctl"
export PATH="$HOME/.local/bin:$PATH"

PROFILE_DIR="$(dirname "$PROFILE_PATH")"
[ -n "$CTL_SECRET_FILE" ] || CTL_SECRET_FILE="$PROFILE_DIR/controller-secret"
[ -n "$SUB_URL_FILE" ] || SUB_URL_FILE="$PROFILE_DIR/subscription.url.secret"
[ -n "$SOURCE_CONFIG" ] || SOURCE_CONFIG="$PROFILE_DIR/subscription.source.yaml"

if [ -n "$SUB_URL" ]; then
  umask 077
  printf '%s\n' "$SUB_URL" > "$SUB_URL_FILE"
  chmod 600 "$SUB_URL_FILE"
  echo "Saved subscription URL -> $SUB_URL_FILE (0600)"
fi

if [ ! -f "$PROFILE_PATH" ] || [ "$FORCE_PROFILE" = "1" ]; then
  python3 - "$PROFILE_PATH" "$NAME" "$MIHOMO_BIN" "$WORKDIR" "$SOURCE_CONFIG" "$OUTPUT_CONFIG" \
    "$SUB_URL_FILE" "$RUNTIME_MODE" "$PORT" "$CTL_MODE" "$CTL_LISTEN" "$CTL_UNIX" "$CTL_SECRET_FILE" \
    "$INTERVAL" "$LAZY" <<'PY'
import os, sys, yaml
(
    profile_path, name, mihomo_bin, workdir, source_cfg, output_cfg,
    sub_url_file, runtime_mode, port, ctl_mode, ctl_listen, ctl_unix,
    ctl_secret_file, interval, lazy_s
) = sys.argv[1:]
data = {
    "name": name,
    "mihomo_bin": mihomo_bin,
    "workdir": workdir,
    "source_config": source_cfg,
    "output_config": output_cfg,
    "subscription": {"url_file": sub_url_file},
    "runtime": {"mode": runtime_mode},
    "network": {"mixed_port": int(port), "bind_address": "127.0.0.1", "allow_lan": False, "ipv6": False},
    "controller": {
        "mode": ctl_mode,
        "listen": ctl_listen,
        "secret_file": ctl_secret_file,
        "unix_socket": ctl_unix or None,
    },
    "health_check": {
        "url": "http://www.gstatic.com/generate_204",
        "interval": int(interval),
        "timeout": 5000,
        "lazy": lazy_s.lower() == "true",
    },
    "rules": {"presets": ["hf-direct", "cn-mirrors-direct"], "files": [], "extra": []},
}
os.makedirs(os.path.dirname(os.path.abspath(profile_path)), mode=0o700, exist_ok=True)
fd = os.open(profile_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as f:
    yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False)
os.chmod(profile_path, 0o600)
print(f"Wrote profile -> {profile_path} (0600)")
PY
else
  echo "Using existing profile -> $PROFILE_PATH"
fi

# Resolve actual paths from profile (bash 3.2+ compatible for macOS & Linux)
RESOLVED=()
while IFS= read -r _line; do
  RESOLVED+=("$_line")
done < <(python3 - "$REPO_ROOT" "$PROFILE_PATH" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from lib.common import load_profile, expand_path
p = load_profile(sys.argv[2])
d = p["_profile_dir"]
print(expand_path(p["mihomo_bin"], d) or "")
print(expand_path(p["workdir"], d) or "")
print(expand_path(p["output_config"], d) or "")
print(expand_path(p["source_config"], d) or "")
print(expand_path((p.get("subscription") or {}).get("url_file"), d) or "")
print((p.get("runtime") or {}).get("mode", "auto"))
print((p.get("network") or {}).get("mixed_port", 7890))
print((p.get("controller") or {}).get("mode", "tcp"))
print(expand_path((p.get("controller") or {}).get("unix_socket"), d) or "")
print(p.get("name", "default"))
PY
)
R_BIN="${RESOLVED[0]}"
R_WORKDIR="${RESOLVED[1]}"
R_OUT="${RESOLVED[2]}"
R_SRC="${RESOLVED[3]}"
R_SUB_FILE="${RESOLVED[4]}"
R_MODE="${RESOLVED[5]}"
R_PORT="${RESOLVED[6]}"
R_CTL_MODE="${RESOLVED[7]}"
R_CTL_UNIX="${RESOLVED[8]}"
R_NAME="${RESOLVED[9]}"

if [ ! -x "$R_BIN" ]; then
  echo "mihomo binary not found at $R_BIN; downloading latest official release..."
  clashctl --profile "$PROFILE_PATH" upgrade-core --ensure-mmdb
fi

mkdir -p "$R_WORKDIR"
if [ ! -s "$R_WORKDIR/Country.mmdb" ]; then
  echo "Country.mmdb missing in $R_WORKDIR; fetching..."
  python3 - "$REPO_ROOT" "$PROFILE_PATH" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from lib.common import load_profile
from lib.updater import ensure_country_mmdb
ensure_country_mmdb(load_profile(sys.argv[2]))
PY
fi

APPLY_FLAGS=()
[ "$NO_TEST" = "1" ] && APPLY_FLAGS+=(--no-test)

if [ -s "$R_SUB_FILE" ]; then
  clashctl --profile "$PROFILE_PATH" update-sub "${APPLY_FLAGS[@]}"
elif [ -s "$R_SRC" ]; then
  clashctl --profile "$PROFILE_PATH" apply --source "$R_SRC" "${APPLY_FLAGS[@]}"
elif [ -s "$R_OUT" ]; then
  clashctl --profile "$PROFILE_PATH" apply --source "$R_OUT" "${APPLY_FLAGS[@]}"
else
  echo "WARNING: No subscription URL or existing config found yet."
  echo "Put your subscription URL into $R_SUB_FILE (chmod 600) and run: clashctl --profile $PROFILE_PATH update-sub"
fi

# Optionally start runtime if not already alive and not external/--no-start
IS_ALIVE="$(python3 - "$REPO_ROOT" "$PROFILE_PATH" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from lib.common import load_profile
from lib.controller import MihomoController
print("1" if MihomoController.from_profile(load_profile(sys.argv[2]), timeout=3).is_alive() else "0")
PY
)"

if [ "$NO_START" = "0" ] && [ "$IS_ALIVE" = "0" ] && [ "$R_MODE" != "external" ] && [ -s "$R_OUT" ]; then
  EFF_MODE="$R_MODE"
  if [ "$EFF_MODE" = "auto" ]; then
    if command -v systemctl >/dev/null 2>&1 && systemctl --user is-system-running >/dev/null 2>&1; then
      EFF_MODE="systemd-user"
    elif command -v tmux >/dev/null 2>&1; then
      EFF_MODE="tmux"
    else
      EFF_MODE="manual"
    fi
  fi

  EXTRA_ARGS=""
  if [ "$R_CTL_MODE" = "unix" ] || [ "$R_CTL_MODE" = "both" ]; then
    [ -n "$R_CTL_UNIX" ] && EXTRA_ARGS=" -ext-ctl-unix $R_CTL_UNIX"
  fi

  if [ "$EFF_MODE" = "systemd-user" ]; then
    UNIT_DIR="$HOME/.config/systemd/user"
    mkdir -p "$UNIT_DIR"
    python3 - "$REPO_ROOT/templates/clash-proxy.service.tmpl" "$UNIT_DIR/clash-proxy.service" \
      "$R_NAME" "$R_PORT" "$R_BIN" "$R_WORKDIR" "$R_OUT" "$EXTRA_ARGS" <<'PY'
import sys
tmpl, out, name, port, binp, workdir, cfg, extra = sys.argv[1:]
text = open(tmpl, encoding="utf-8").read()
text = (text.replace("{{PROFILE_NAME}}", name)
            .replace("{{MIXED_PORT}}", port)
            .replace("{{MIHOMO_BIN}}", binp)
            .replace("{{WORKDIR}}", workdir)
            .replace("{{OUTPUT_CONFIG}}", cfg)
            .replace("{{EXTRA_ARGS}}", extra))
open(out, "w", encoding="utf-8").write(text)
PY
    systemctl --user daemon-reload
    systemctl --user enable --now clash-proxy.service
    echo "Started systemd user service: clash-proxy.service"
  elif [ "$EFF_MODE" = "tmux" ]; then
    tmux has-session -t clash 2>/dev/null || tmux new-session -d -s clash -c "$R_WORKDIR" "umask 077; exec '$R_BIN' -d '$R_WORKDIR' -f '$R_OUT'$EXTRA_ARGS"
    echo "Started mihomo in tmux session: clash"
  else
    echo "Start manually: $R_BIN -d $R_WORKDIR -f $R_OUT$EXTRA_ARGS"
  fi
fi

if [ "$ENABLE_TIMER" = "1" ]; then
  clashctl --profile "$PROFILE_PATH" enable-timer --on-calendar "$TIMER_CALENDAR"
fi

if [ "$SETUP_SHELL" = "1" ]; then
  MARKER="# >>> clash-kit proxy env >>>"
  RC_FILE="$HOME/.bashrc"
  if [ -f "$RC_FILE" ] && ! grep -qF "$MARKER" "$RC_FILE"; then
    cat >> "$RC_FILE" <<EOF

$MARKER
export CLASH_KIT_PROFILE="$PROFILE_PATH"
[ -f "$REPO_ROOT/shell/proxy-env.sh" ] && source "$REPO_ROOT/shell/proxy-env.sh"
# <<< clash-kit proxy env <<<
EOF
    echo "Added clash-kit shell hook to $RC_FILE"
  fi
fi

clashctl --profile "$PROFILE_PATH" status || true
