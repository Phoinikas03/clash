# Source this file in ~/.bashrc or ~/.zshrc:
#   [ -f "$HOME/.clash-kit/shell/proxy-env.sh" ] && source "$HOME/.clash-kit/shell/proxy-env.sh"

_clash_kit_default_no_proxy="localhost,127.0.0.1,::1,.cdn.hf.co,.xethub.hf.co,cdn-lfs.hf.co,cdn-lfs-us-1.hf.co,cdn-lfs-eu-1.hf.co,.hf-mirror.com,pypi.tuna.tsinghua.edu.cn,mirrors.tuna.tsinghua.edu.cn,mirrors.nju.edu.cn,mirrors.ustc.edu.cn,mirror.sjtu.edu.cn,mirrors.aliyun.com,modelscope.cn"

proxy_on() {
  local port="${1:-${CLASH_KIT_PORT:-7890}}"
  local np="${CLASH_KIT_NO_PROXY:-$_clash_kit_default_no_proxy}"
  if command -v clashctl >/dev/null 2>&1 && [ -z "${1:-}" ]; then
    eval "$(clashctl shell-env 2>/dev/null)" && return 0
  fi
  export http_proxy="http://127.0.0.1:${port}"
  export https_proxy="http://127.0.0.1:${port}"
  export all_proxy="socks5h://127.0.0.1:${port}"
  export HTTP_PROXY="$http_proxy"
  export HTTPS_PROXY="$https_proxy"
  export ALL_PROXY="$all_proxy"
  export no_proxy="$np"
  export NO_PROXY="$np"
}

proxy_off() {
  unset http_proxy https_proxy all_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY
}

proxy_status() {
  echo "http_proxy=${http_proxy:-<unset>}"
  echo "https_proxy=${https_proxy:-<unset>}"
  echo "all_proxy=${all_proxy:-<unset>}"
  echo "no_proxy=${no_proxy:-<unset>}"
}
