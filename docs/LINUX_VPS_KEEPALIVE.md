# Linux VPS Cookie 续活完整指南

> 完整的从零部署、MobaXterm / SSH 隧道与排障步骤请看操作手册：[LINUX_VPS_MANUAL.md](LINUX_VPS_MANUAL.md)。

在无桌面环境的 Linux VPS（或 Docker）上部署 `aistudio-api` 时，**并不一定非要在 VPS 上装浏览器**。你可以按自己习惯和机器内存，从下面三种方案里选一种：

| 方案 | 需要 VPS 装浏览器吗 | 需要自己电脑开着吗 | 内存占用 | 风控风险 | 推荐程度 |
|---|---|---|---|---|---|
| **一、本地电脑扩展远程推送到 VPS** | 不需要 | 偶尔开机即可 | 最低（0 额外） | 最低 | ⭐⭐⭐ **首选** |
| **二、纯 VPS 直连续期（`allow_direct_rotate`）** | 不需要 | 不需要 | 最低（0 额外） | 中等（勿与桌面浏览器同号共用） | ⭐⭐ 无人值守首选 |
| **三、VPS 虚拟桌面 + 真实浏览器 + 扩展** | 需要 | 不需要 | 约 500MB～1.2GB | 低 | ⭐ 仅内存充足时考虑 |

---

## 方案一：用自己电脑上的扩展远程推送到 VPS（推荐）

后端扩展接口已经完整支持跨设备远程鉴权（只有本机 `127.0.0.1` 免密，远程推送**必须**验证 VPS 后台管理密码）：

1. **给 Linux VPS 设置后台管理密码**：
   - 在 VPS 的 `.env` 中设置 `AISTUDIO_WEB_PASSWORD=你的强密码` 并重启，或者直接在 VPS 的 Web 控制台里设置登录密码。
   - 若 VPS 通过域名反代，推荐使用 `https://你的域名`（加密传输，更安全）。
2. **在你自己的 Windows / Mac 电脑浏览器安装扩展**：
   - Chrome / Edge 加载项目 `extension/` 目录（或在 GitHub Release 下载 `extension.zip` 解压加载）。
   - Firefox 加载 `extension-firefox/` 或 `aistudio-pg-cookie-sync.xpi`。
3. **在扩展弹窗里指向你的 VPS**：
   - 将 **「网关地址」** 改为 `https://你的域名`（或 `http://VPS-IP:端口`）。
   - 填写与 VPS 一致的 **后台管理密码**，点击保存并测试连接。
4. 登录 Google AI Studio 后点一次 **「同步已有号池」** 或 **「一键导入当前浏览器全部 PG Cookie」**，之后每次你开着浏览器，扩展会自动把最新滚动 Cookie 推送到 VPS。

> [!TIP]
> 远程推送时保持默认的 `allow_direct_rotate: false`，避免 VPS 后端与你的桌面浏览器抢着轮换同一个账号的 `PSIDTS` / `SIDCC`。

---

## 方案二：纯 VPS 无人值守直连续期（`allow_direct_rotate`）

如果你不想依赖自己电脑开机，也不想在 VPS 上跑浏览器，可以开启后端 Python 直连续期：

- **方法 A（网页直接开，推荐）**：打开 Web 控制台 → **「Cookie 续期」** → 勾选 **「无扩展 VPS 直连续期（慎开）」** → 点 **「保存策略（即时生效）」**。
- **方法 B（配置文件）**：在 `config.yaml`（Docker 部署在 `data/config.yaml`）里设置：
  ```yaml
  cookie_keepalive:
    enabled: true
    interval_minutes: 60
    refresh_on_expired: true
    allow_direct_rotate: true
  ```
- **方法 C（接口）**：
  ```bash
  curl -X PUT http://127.0.0.1:8080/pool/cookies \
    -H "Authorization: Bearer 你的后台管理密码" \
    -H "Content-Type: application/json" \
    -d '{"allow_direct_rotate": true}'
  ```

> [!WARNING]
> **风控提醒**：开启 `allow_direct_rotate` 后，后端会直接用 Python `httpx` 调用 Google `RotateCookies` 续期。**请勿同时在本地桌面浏览器长期登录并使用同一批账号**，否则双端不同指纹争抢轮换可能触发 Google 安全登出。

---

## 方案三：在 Linux VPS 上跑虚拟桌面 + 浏览器 + 扩展（Xvfb + noVNC）

如果 VPS 内存 ≥ 2GB（建议 Debian / Ubuntu），可以使用随包脚本一键搭建轻量虚拟桌面并运行真实浏览器：

```bash
# 默认安装 Xvfb + openbox + x11vnc + noVNC + Chromium（Ubuntu 若只有 snap 空壳会自动改用 Google Chrome）
bash scripts/setup-linux-browser.sh

# 指定 Firefox（更省内存，适合无 snap 的 Debian / Ubuntu）
bash scripts/setup-linux-browser.sh --browser firefox

# 预览将执行的配置（不实际安装）
bash scripts/setup-linux-browser.sh --dry-run
```

启动虚拟桌面与浏览器：

```bash
bash ~/aistudio-linux-desktop/start-desktop.sh
```

> [!IMPORTANT]
> 脚本默认把 `x11vnc`（`5900`）和 `noVNC`（`6080`）**严格绑定在 `127.0.0.1`**，不会裸露到公网。请在你自己的电脑终端执行 SSH 端口转发：
> ```bash
> ssh -L 6080:127.0.0.1:6080 <用户名>@<VPS_IP>
> ```
> 然后在本地浏览器打开 **`http://127.0.0.1:6080/vnc.html`** 即可看到 VPS 上的浏览器画面。

首次在虚拟桌面里的操作：

1. 在打开的浏览器里登录 Google 账号并打开 [Google AI Studio](https://aistudio.google.com/prompts/new_chat)。
2. 加载本项目扩展：
   - **Chrome / Chromium**：打开 `chrome://extensions` → 开启「开发者模式」→「加载已解压的扩展程序」→ 选择项目根目录下的 `extension/`（新版 Chromium 已移除 `--load-extension` 自动加载参数，需在界面手动加载一次）。
   - **Firefox**：打开 `about:debugging` →「此 Firefox」→「临时载入附加组件」→ 选择 `extension-firefox/manifest.json`（如需重启保留，使用官方签名/ESR 持久加载方式）。
3. 扩展保持默认地址 `http://127.0.0.1:8080`（本机回环直连免密；若改过端口则改成对应端口）即可自动保活！

日常管理命令：

```bash
bash ~/aistudio-linux-desktop/status-desktop.sh   # 查看运行状态
bash ~/aistudio-linux-desktop/stop-desktop.sh     # 停止虚拟桌面与浏览器
```

---

## 常见问题

- **VPS 跑的是 Docker，浏览器能放容器外吗？**
  可以。`setup-linux-browser.sh` 直接跑在宿主机上，如果 Docker 端口映射在 `127.0.0.1:8080`，宿主机虚拟桌面浏览器直接访问 `http://127.0.0.1:8080` 即可；注意由于经过 Docker 网桥 NAT，网关可能把请求判定为非直连回环，此时在扩展弹窗填上 VPS 后台管理密码即可。
- **想节省磁盘空间？**
  加 `--no-cjk` 跳过中文字体安装（约省 300MB）。
- **WSL2 本机测试可行吗？**
  可行。WSL2 安装 Ubuntu 后可直接跑 `bash install.sh` / `bash start.sh` 和 `bash scripts/setup-linux-browser.sh --dry-run`（或真实安装）。
