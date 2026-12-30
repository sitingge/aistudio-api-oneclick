# Linux / VPS 部署与保活完整操作手册

本手册面向 **纯 Linux / 无桌面 VPS（Debian / Ubuntu / CentOS / Fedora / Arch 等）** 与 **WSL 2 模拟 VPS**，涵盖从零安装、初始密码登录、三种 Cookie 保活方式、虚拟桌面浏览器安装与常见排障。

> 快速对比与原理解释见：[LINUX_VPS_KEEPALIVE.md](LINUX_VPS_KEEPALIVE.md) ｜ 局域网/公网/域名反代见：[NETWORK_ACCESS_GUIDE.md](NETWORK_ACCESS_GUIDE.md)

---

## 一、从零安装（约 2 分钟）

```bash
# 1. 拉取项目
git clone https://github.com/sitingge/aistudio-api-oneclick.git
cd aistudio-api-oneclick

# 2. 一键初始化 Python 依赖并编译本地 WAA 签名引擎 (waa-signer)
bash install.sh
# 国内/需代理环境可指定代理（若 dl.google.com 断开会自动回退阿里云 Go 镜像并校验 SHA-256）：
# bash install.sh --proxy http://127.0.0.1:7897
```

> **WSL 2 本地拷贝提示**：不要直接 `cp -r` 包含 `waa-signer/.deps`（约 600MB Windows 构建缓存）的目录，用 `tar` 排除 `.venv`、`node_modules`、`data`、`.git`、`waa-signer/.deps` 即可 2 秒拷完。

---

## 二、首次登录 Web 后台（解决“只有本机能进后台”）

项目只在 **「未设置后台登录密码」** 时限制仅 `127.0.0.1` 能进后台，防止公网扫描器裸进。

- **真实无桌面 Linux VPS / Docker**：
  首次启动且未设密码时，程序会自动判断为无人值守服务器并**自动生成随机初始密码**，打印在启动日志中，同时保存在 **`data/initial_admin_password.txt`**（权限 `0600`）。直接从自己电脑打开 `http://<VPS_IP>:8080` 输入该密码即可进入后台，登录后建议尽快在右上角「密码设置」修改。
- **自定义后台密码（推荐写入 `.env`）**：
  ```bash
  echo "AISTUDIO_WEB_PASSWORD=换成你的随机强密码" > .env
  ```
  > 使用环境变量托管时，后续改密码需修改 `.env` 并重启。
- **不想暴露公网 `8080` 端口？走 SSH 隧道访问**：
  ```bash
  ssh -L 8080:127.0.0.1:8080 root@你的VPS_IP
  ```
  保持终端连接后，在自己电脑浏览器打开 `http://127.0.0.1:8080/`。
- **WSL 2 模拟 VPS**：WSL 的 `/proc/version` 含 `microsoft`，默认按本地个人电脑处理（本机免密、远程 `403`）；如需模拟真 VPS 远程输密码，写 `.env` 设置 `AISTUDIO_WEB_PASSWORD` 即可。

---

## 三、Linux 引导控制台（`bash start.sh --menu`）

直接跑 `bash start.sh`（或 Docker / systemd）会直接启动后台服务，不弹交互菜单。想用交互式引导控制台时运行：

```bash
bash start.sh --menu
```

| 菜单项 | 功能说明 |
|---|---|
| `1` | 启动网关服务（有 Linux 图形界面时自动用已装浏览器打开 Web 控制台；已配虚拟桌面时自动拉起虚拟桌面并在浏览器打开 PG + Web 控制台） |
| `2` | 配置 / 启动 Linux 虚拟桌面浏览器（`Xvfb + openbox + x11vnc + noVNC`，复用自定义路径已装浏览器，仅监听 `127.0.0.1:6080`） |
| `3` | 停止 Linux 虚拟桌面 |
| `5` | 切换使用模式（扩展同步模式 / 纯手动导入 / 纯 VPS 无人值守直连续期） |
| `6` | 查看当前系统环境、已检出浏览器、虚拟桌面状态、扩展模式与上次检测时间 |
| `10` | 检查/执行在线更新（更新完成后自动重检一次浏览器环境） |
| `11` | **安装浏览器**（仅在“扩展模式 + 未检测到浏览器 + 未开直连续期”时动态显示；可自定义安装路径，默认建议同时配虚拟桌面） |
| `12` | **纯 VPS 无人值守直连续期开关**（默认关闭；开启需输入 `yes` 确认，并**自动禁用扩展保活**防双端风控登出） |
| `13` | 手动重新检测浏览器环境（平时仅启动与更新后各检测一次，绝不后台轮询） |
| `0` | 退出引导控制台 |

---

## 四、三种 Cookie 保活方式（按需三选一）

### 方式一：本地电脑扩展远程推送到 VPS（⭐ 最推荐）
- 保持 `allow_direct_rotate` 关闭；
- 给 VPS 设置好后台管理密码；
- 在自己 Windows / Mac 电脑的 Chrome / Edge / Firefox 安装本项目扩展（`extension/` 或 `extension-firefox/`）；
- 扩展弹窗将「网关地址」改成 `https://你的域名`（或 `http://VPS_IP:8080`），填写 VPS **后台管理密码**，保存并点一次同步即可。

### 方式二：纯 VPS 无人值守直连续期（适合不开自己电脑、不想装浏览器）
- **引导控制台**：运行 `bash start.sh --menu` → 选 **`12`** → 输入 `yes` 确认；
- **Web 控制台**：进入 **「Cookie 续期」** → 点击 **「纯 VPS 无人值守直连续期」** → 在风控确认弹窗点击 **「确认开启并禁用扩展保活」**；
- **自动联动**：开启后后端自动设置 `browser_mode: "off"`、`consent: "declined"`，且 `/pool/extension/config` 返回 `enabled: false`，防止扩展和后端同时抢着轮换触发 Google 风控登出。
- **重要提醒**：开启后**请勿同时在桌面浏览器长期登录并使用同一批 Google 账号**。

### 方式三：在 VPS 上安装浏览器 + 虚拟桌面（`Xvfb + noVNC`）
- **方式 A（控制台）**：`bash start.sh --menu` → 选 **`11`** 安装浏览器（支持自定义目录如 `/opt/aistudio-browser` 或 `~/aistudio-browser`；默认一并安装 `fonts-noto-cjk` 中文字体与运行时共享库，自动避开 Ubuntu 24.04 snap 空壳），完成后选 **`2`** 启动虚拟桌面。
- **方式 B（Web 控制台顶栏）**：检测到 Linux 且无可用浏览器（且未开直连续期）时，顶栏会自动出现 **「安装浏览器」** 按钮，点开可选 Chrome / Chromium / Firefox、自定义安装位置及是否同时配置虚拟桌面。
- **方式 C（独立脚本）**：
  ```bash
  bash scripts/setup-linux-browser.sh --browser chromium --workdir /opt/aistudio-browser/desktop
  # 或指定 Firefox（支持 x86_64 与 ARM64）
  bash scripts/setup-linux-browser.sh --browser firefox
  # 启动 / 状态 / 停止
  bash /opt/aistudio-browser/desktop/start-desktop.sh
  bash /opt/aistudio-browser/desktop/status-desktop.sh
  bash /opt/aistudio-browser/desktop/stop-desktop.sh
  ```
- **从自己电脑操作 VPS 里的浏览器桌面**：
  `x11vnc (5900)` 与 `noVNC (6080)` 默认**严格绑定 `127.0.0.1`**，不会暴露到公网。在自己电脑终端执行 SSH 隧道（或用 MobaXterm `Tunneling`）：
  ```bash
  ssh -L 8080:127.0.0.1:8080 -L 6080:127.0.0.1:6080 root@你的VPS_IP
  ```
  然后本地浏览器打开：
  - Linux 浏览器桌面：`http://127.0.0.1:6080/vnc.html?autoconnect=true&resize=scale`
  - Web 管理控制台：`http://127.0.0.1:8080/`
- **首次在 Linux Chrome 加载扩展**：
  地址栏打开 `chrome://extensions` → 开启右上角「开发者模式」→「加载已解压的扩展程序」→ 选择 **`<项目目录>/extension`**（Firefox 打开 `about:debugging` →「此 Firefox」→ 临时载入 `<项目目录>/extension-firefox/manifest.json`）。

---

## 五、常用启停与排障

### 启动 / 停止
```bash
# 后台启动网关
nohup bash start.sh > data/gateway.log 2>&1 &

# 前台启动按 Ctrl+C 停止；后台强制停止：
pkill -f "main.py server"
pkill -f "waa-signer/bin/waa-signer"

# 停止虚拟桌面
bash /opt/aistudio-browser/desktop/stop-desktop.sh
```

### 常见问题
1. **Chrome 扩展里中文显示成 `□□□` 方块**：
   系统缺少中文字体。执行 `sudo apt-get install -y fonts-noto-cjk && fc-cache -f`，然后重启虚拟桌面浏览器即可（新版脚本已默认自动安装）。
2. **自定义安装的 Chrome 报 `error while loading shared libraries: libnspr4.so`**：
   新版安装器已自动补齐 Debian/Ubuntu/RHEL/Arch/Alpine 运行时共享库并用 `ldd` 校验。旧装法手动补：`sudo apt-get install -y libnspr4 libnss3 libgbm1`。
3. **Ubuntu 24.04 装完 Firefox / Chromium 不能启动**：
   Ubuntu 24.04 默认 `apt` 源里是 snap 空壳。请使用本项目的 `scripts/setup-linux-browser.sh` 或安装器 `11`，会自动跳过 snap 并拉取官方独立版。
4. **下载 Go 时 `dl.google.com:443` 报 `SSL_ERROR_SYSCALL`**：
   新版 `waa-signer/build.sh` 已内置阿里云 Go 镜像自动回退（`mirrors.aliyun.com/golang/`），代理拉不动时自动直连回退并严格核验 SHA-256。
5. **MobaXterm 连 WSL 2 模拟 VPS 报 `Connection refused`**：
   WSL 2 默认未装 `sshd`。需要模拟 SSH 隧道时运行：
   ```bash
   apt-get update && apt-get install -y openssh-server
   passwd root
   echo "PermitRootLogin yes" > /etc/ssh/sshd_config.d/vps-sim.conf
   mkdir -p /run/sshd && /usr/sbin/sshd
   ```
   再用 `hostname -I` 查到的 IP 在 MobaXterm 连 `22` 端口并配置 `8080`/`6080` 端口转发。
6. **客户端调用模型（`/v1/*`、`/v1beta/*`）**：
   不需要后台登录密码，只需要在 Web 控制台「系统设置 → API 密钥管理」创建的 **API Key**。
