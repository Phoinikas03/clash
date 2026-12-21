# clash-kit

机场无关、端口与控制口全可配置的 **mihomo (Clash Meta)** 一键部署、节点故障转移、模块化分流规则与自动更新工具包。

> **核心原则**
> - **不绑定任何机场供应商**：自动按上游订阅的 `MATCH` 规则与 AI 规则反查主选择组与 AI 选择组，自动过滤「剩余流量/到期时间」等信息项，按通用区域与协议正则排序；换机场或节点改名照常工作。
> - **高兼容、零侵入**：代理端口（如 `7890` / `7897`）、控制口（TCP 或 Unix Socket）、工作目录、输出路径、运行方式（`systemd-user` / `tmux` / `external`）与多端口 listener 全部通过本地 `profile.yaml` 指定，可无感接管现有服务而不断现有连接。
> - **隐私与安全隔离**：订阅链接、节点凭证、控制口密钥、主机专属规则均存于本机 `0600` 文件，绝不入仓。

---

## 功能特性

1. **一键部署与接管 (`install.sh`)**
   - 新机器：自动拉取官方 `MetaCubeX/mihomo` 二进制（校验 SHA256 与 `-v`）与 `Country.mmdb`，生成密钥与配置，注册 `systemd --user` 常驻服务及定时更新 timer。
   - 现有机器：支持 `tmux` / `external` 模式，保留原有端口、控制口（含 Unix Socket）、日志采集与多端口 listener，走控制口热重载，**零停机切换**。
2. **完善的节点故障转移 (`fallback`)**
   - 默认生成主出口与 AI 出口 `fallback` 组（默认检测间隔 `300s`、`lazy: true`、超时 `5000ms`），自动排到对应 `select` 组首位并默认选中，重载后自动取消手动固定（`unpin`），确保节点失效自动回退。
   - AI 出口默认排除常见受限地区节点（如香港/澳门/中国/俄罗斯），主出口默认将 `hysteria2/hy2` 降权作后备（均可在本地 `profile.yaml` 自定义）。
   - 支持自定义任意额外 `fallback` / `select` / `url-test` 组（可配独立健康检查 URL 与 `expected_status`）及绑定端口的 `extra_listeners`。
3. **模块化规则集 (`rules/`)**
   - `rules/hf-direct.list`：将 HuggingFace / Xet / LFS / `hf-mirror.com` 大文件数据域名直连（`DIRECT`），保留 `huggingface.co` 走代理以兼容公开库与 gated 仓库鉴权，节省 99%+ 代理流量。
   - `rules/cn-mirrors-direct.list`：清华/南大/中科大/上交/阿里云/npmmirror/ModelScope 等国内镜像直连。
   - `rules/ai-services.list`：可选 AI 服务分流规则模板（用于无自带 AI 组的机场订阅）。
   - 本地规则文件与 `rules.extra` 自动前置拼接并幂等去重，上游订阅更新后**永不被覆盖**。
4. **自动检查与安全更新 (`clashctl`)**
   - `update-sub`：使用 mihomo UA 拉取订阅 → 编译规则与故障转移 → `mihomo -t` 校验 → 原子备份与替换 → 热重载 → 连通性探活 → **任一步失败自动回滚备份**。
   - `check-update` / `upgrade-core` / `upgrade-self`：检查并升级 `mihomo` 内核、`Country.mmdb` 与 `clash-kit` 仓库自身。
   - `enable-timer`：一键开启 `systemd --user` 定时自动更新/检查任务。
5. **自建 VPS 多协议一键部署与 WgetCloud 策略模板 (`vps/install-vps.sh` + `clashctl vps`)**
   - **完全解耦具体服务器**：仓库中不写死任何 VPS IP、端口、密码或密钥；日后更换或新增任意 Linux VPS（`amd64`/`arm64`），一条命令即可重新部署并生成配置。
   - **Shadowrocket + Clash/mihomo 全兼容多协议栈**：基于官方 `SagerNet/sing-box` + 加固 `systemd` 单元（`DynamicUser=yes`、`LoadCredential`、BBR、自动校验）一键同时开启：
     - **VLESS + XTLS-Vision + REALITY**（默认 TCP `443`，免域名、免证书维护，主力抗封锁）
     - **Hysteria2**（默认 UDP `443`，QUIC 高速低丢包，自动生成自签证书）
     - **Shadowsocks-2022**（默认 `2022-blake3-aes-128-gcm` TCP+UDP `24443`，通用后备）
   - **内置脱敏 WgetCloud 代理策略模板 (`templates/wgetcloud-strategy.yaml`)**：保留 `🚀 节点选择` / `🎯 全球直连` / `🐟 漏网之鱼` 与完整分流规则及 DNS 配置，自动注入一台或多台自建 VPS 节点，并可无缝衔接 `clashctl apply` 自动加上故障转移与 HF/国内镜像直连。

---

## 快速开始

### 1. 全新机器一键部署

```bash
git clone https://github.com/Phoinikas03/clash.git ~/.clash-kit
cd ~/.clash-kit
./install.sh \
  --port 7890 \
  --sub-url "https://your-provider-subscription-url" \
  --enable-timer \
  --setup-shell
```

重新加载 shell 或执行 `eval "$(clashctl shell-env)"` 即可启用代理及内置 `NO_PROXY`。

### 2. 兼容现有机器（自定义端口 / 控制口 / 零停机接管）

#### 场景 A：现有 `tmux` + TCP 控制口（如 `7890` + `127.0.0.1:9097`）

```bash
./install.sh \
  --mode tmux \
  --port 7890 \
  --controller-port 9097 \
  --secret-file ~/clash/controller-secret \
  --mihomo-bin ~/clash/mihomo \
  --workdir ~/clash \
  --config ~/clash/config.yaml \
  --enable-timer
```

#### 场景 B：现有外部 `systemd` 单元 + Unix Socket 控制口（如 `7897`）

```bash
./install.sh \
  --mode external \
  --port 7897 \
  --controller-unix /run/user/$(id -u)/my-proxy/mihomo.sock \
  --mihomo-bin ~/tools/bin/mihomo \
  --workdir ~/.local/share/my-proxy \
  --config ~/.config/my-proxy/proxy.secret.yaml
```

> `external` 模式**不会**改写现有 systemd unit 或重启进程，仅编译校验并通过 Unix Socket 热重载。

更多配置示例见 [`profiles/`](profiles/)。

### 3. 自建 VPS 部署（支持 Shadowrocket + WgetCloud 策略 Clash YAML）

#### 方式 A：在本地通过 SSH 一键部署任意新 VPS（推荐）

```bash
# SSH 密钥登录（如使用密码登录，先设置临时环境变量 CLASH_KIT_SSH_PASS，切勿入仓）
clashctl vps deploy \
  --host <VPS_IP> \
  --ssh-port 22 \
  --user root \
  --name US-VPS \
  --vless-port 443 \
  --hy2-port 443 \
  --ss-port 24443 \
  --sni www.apple.com \
  --out-dir ~/.config/clash-kit/vps
```

部署完成后会在本地 `~/.config/clash-kit/vps/`（`0600` 权限，已加入 `.gitignore`）自动保存：
- `US-VPS.nodes.json`：服务器节点描述文件（不含服务端私钥）
- `US-VPS.shadowrocket.txt` / `US-VPS.shadowrocket.b64`：小火箭（Shadowrocket）导入链接与 Base64 批量订阅
- `US-VPS.clash-wgetcloud.yaml`：套用 WgetCloud 代理策略模板渲染好的 Clash/mihomo 配置

#### 方式 B：直接在任意新 VPS 上运行

```bash
git clone https://github.com/Phoinikas03/clash.git /tmp/clash-kit
sudo /tmp/clash-kit/vps/install-vps.sh --name US-VPS --vless-port 443 --hy2-port 443 --ss-port 24443
# 产物位于 /etc/clash-kit-vps/client/（0600 权限）
```

#### 更换或新增多台 VPS 时复用模板

```bash
# 将本地目录中所有 VPS 的 *.nodes.json 合并渲染进 WgetCloud 策略 YAML
clashctl vps render \
  --nodes ~/.config/clash-kit/vps \
  --template wgetcloud \
  --out ~/.config/clash-kit/vps.source.yaml

# 导出所有 VPS 的 Shadowrocket 链接（支持 --format text | uri | base64）
clashctl vps links --nodes ~/.config/clash-kit/vps --format text

# 如本机也运行 clash-kit，可直接编译故障转移并热重载
clashctl apply --source ~/.config/clash-kit/vps.source.yaml
```

---

## 常用命令 (`clashctl`)

```bash
# 查看运行状态、各故障转移组配置（检测间隔 / lazy / 自动回退 / 当前节点 / 延迟）
clashctl status

# 仅重编译并热重载（改了本地规则或 profile.yaml 后使用，不重新拉订阅）
clashctl apply

# 干跑校验（只编译 + mihomo -t 校验，不写入不重载）
clashctl apply --dry-run

# 从本地 subscription.url.secret 拉最新订阅 → 编译 → 校验 → 热重载 → 探活（失败自动回滚）
clashctl update-sub

# 检查 mihomo 内核、Country.mmdb 与本仓库更新
clashctl check-update

# 下载校验并升级 mihomo 内核（加 --ensure-mmdb 同时更新地理库）
clashctl upgrade-core --ensure-mmdb

# 更新 clash-kit 自身代码
clashctl upgrade-self

# 手动切换某 select 组节点 / 取消所有 fallback 组手动固定恢复自动回退
clashctl switch <组名> <节点名>
clashctl unpin

# 运行代理 + 直连连通性测试
clashctl test

# 输出带 NO_PROXY 的 shell 环境变量
eval "$(clashctl shell-env)"

# 开启 / 关闭 systemd --user 定时任务（有订阅 URL 时自动更新订阅，否则自动检查更新）
clashctl enable-timer --on-calendar daily
clashctl disable-timer
```

---

## 目录结构

```text
├── install.sh           # 一键部署 / 无感接管脚本
├── vps/
│   └── install-vps.sh   # 通用 Linux VPS 多协议（VLESS-REALITY/Hysteria2/SS-2022）一键安装脚本
├── bin/clashctl         # 统一命令行入口（含 clashctl vps deploy/render/links）
├── lib/
│   ├── common.py        # 配置合并、0600 原子写、备份轮转
│   ├── compiler.py      # 机场无关的配置编译器（组识别/节点排序/规则合并/多监听）
│   ├── controller.py    # mihomo 控制口客户端（原生支持 TCP 与 Unix Socket）
│   ├── updater.py       # 订阅拉取、内核升级、探活与自动回滚
│   ├── vps.py           # VPS 节点渲染（WgetCloud 模板）、Shadowrocket URI 与远程部署
│   └── cli.py           # clashctl 命令实现
├── rules/               # 模块化内置规则集（HF 直连、国内镜像、可选 AI 规则）
├── profiles/            # 本地配置模板（零私密信息，含 vps-wgetcloud.example.yaml）
├── templates/           # systemd 模板与脱敏 WgetCloud 代理策略模板（wgetcloud-strategy.yaml）
├── shell/proxy-env.sh   # proxy_on / proxy_off / proxy_status 辅助脚本
└── tests/               # 单元测试
```

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```
