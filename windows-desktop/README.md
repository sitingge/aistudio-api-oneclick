# AI Studio PG 反代 · Windows 本地桌面版 (`Desktop v1.0.0`)

`windows-desktop/` 是本项目的**第四部署形态（Windows 原生本地桌面版）**，与原有的「Windows 命令行一键包」、「Linux / VPS 脚本部署」、「Docker 容器部署」完全并列且互不干扰。

当前桌面版基于上游 **`v2026.12.31.1`** 核心构建，专为个人 Windows 电脑本机（`127.0.0.1`）及家庭/办公室局域网（同 Wi-Fi 手机、平板、另一台电脑）轻量直连场景打造。

---

## 1. 严格零侵入隔离架构（`0` 行上游文件改动）

桌面版采用**100% 目录级隔离**设计：

- **绝不修改任何上游原始文件**：根目录下的 `src/`、`web/`、`scripts/`、`tests/`、`main.py`、`VERSION.txt`、`README.md` 与 `.gitignore` 均保持与上游 `v2026.12.31.1`（`ca08fcd`）完全一致（`0` 行 diff），日后跟进上游新版本时可直接无冲突合并。
- **全部桌面代码收敛于 `windows-desktop/`**：
  - `AiStudioPgProxy.csproj` / `*.cs`：基于 `.NET Framework 4.8` + `WebView2` 的原生单文件桌面外壳（编译产物为单文件 `AI Studio PG 反代.exe`，零同级 `.dll` 依赖，内置 Windows Job Object 子进程防泄漏守护、系统托盘与开机静默自启）。
  - `desktop_main.py`：桌面端 Python 启动器与运行时钩子（动态注入本机免密管理门禁与桌面版静态版本信息，无需改动 `src/aistudio_api/`）。
  - `ui/`：专为个人桌面裁剪优化的独立前端工程（构建输出至 `windows-desktop/dist-static/`，绝不覆盖根目录 `src/aistudio_api/static/`）。
  - `scripts/package_windows_desktop.py`：确定性双发行包（`Full.zip` + `Lite.zip`）打包器与发版前安全审计门禁（自动将 `dist-static/` 映射至归档内的 `src/aistudio_api/static/`）。
  - `tests/test_windows_desktop.py`：桌面端目录隔离、UI 纯净度、运行时钩子与合成归档打包审计单元测试。

---

## 2. 完整保留与专为桌面强化的核心特性

1. **零黑框原生桌面体验**
   - 双击 `AI Studio PG 反代.exe` 秒开原生 WebView2 控制台；
   - 点击右上角关闭按钮默认最小化到右下角系统托盘常驻保活；
   - 右键托盘菜单支持一键打开主窗口、复制 OpenAI / Gemini 接口地址、引导安装 Chrome / Edge / Firefox 保活扩展、切换开机静默自启及彻底安全退出。
2. **本机 (`127.0.0.1`) 与局域网 (`0.0.0.0`) 一键切换（`LocalNetworkCard.vue`）**
   - 支持在「系统配置 → 本机与局域网接入」一键切换仅本机监听或局域网共享监听及端口号，方便同 Wi-Fi 下的手机、平板或笔记本直接调用 API；
   - **管理后台硬隔离保护**：无论监听在 `127.0.0.1` 还是 `0.0.0.0`，Web 管理控制台始终严格锁定**仅限本机 `127.0.0.1` 免密直连**，自动拦截局域网其他 IP 访问后台管理页面。
3. **默认免密直连 + 单把固定调用密码开关（`SimpleApiKeyCard.vue`）**
   - 默认开启本机与局域网 API 免密直连（Cherry Studio、NextChat、SillyTavern、Roo Code、Cline 等客户端 API Key 留空或填任意占位符如 `123` 即可连接）；
   - 如在公共 Wi-Fi 下开启局域网共享，可一键开启单把固定 API 调用密码。
4. **磁盘存储占用与一键安全瘦身（同步 `v2026.12.31.1` 新特性）**
   - 内置可视化存储占用分析与一键安全瘦身面板（`StorageCleanupCard.vue`），可随时清理运行日志、调试请求转储与临时缓存，**绝不触碰 `data\accounts\` 账号凭据与 `config.yaml`**。
5. **全量核心反代与多账号保活能力**
   - 多账号号池黏性轮询、等级权重（Free / Pro / Ultra）与配额感知自动切换；
   - Chrome / Edge / Firefox 浏览器扩展本地静默同步与 Cookie 自动保活续期；
   - 真实流式输出、假流式心跳保活、防截断自动续写、思考链（Thinking）透传；
   - OpenAI 兼容协议（`/v1/chat/completions`、`/v1/responses`）与 Gemini 原生协议全兼容（支持多模态识图、生图、TTS 语音、视频理解及 Function Calling 工具调用）；
   - 内置 SpiderMonkey 152 本地 IPC 签名器（`waa-signer/bin/waa-signer.exe`）。

---

## 3. 已精简移除的服务器 / 多租户 / Linux / Docker 冗余模块

为保持个人桌面版清爽易用、杜绝误操作锁死，桌面版移除了仅面向公网 VPS 与多租户分发的复杂组件：

- **后台登录页与复杂密码鉴权**：移除 `LoginView.vue` 与多管理员后台登录密码体系（本机 `127.0.0.1` 打开即用）；
- **公网 IP 黑白名单与远程审批流**：移除 `AdminAccessControlCard.vue`、`NetworkAccessCard.vue` 以及诊断页中的「拦截 / 通过记录」审计面板；
- **多租户 API Key 签发与限流策略**：移除 `ApiKeyManagerCard.vue`、批量签发、单 Key 额度/模型策略与预设模板弹窗，简化为单开关固定密码卡片；
- **纯 Linux VPS 无头浏览器续期**：移除 `InstallBrowserModal.vue` 及 `setup-linux-browser.sh` 相关无头浏览器安装引导；
- **服务器源码仓在线 Git 热更新**：移除 `UpdateCheckModal.vue`，`/system/update/check` 固定返回 `has_update: false`（`Desktop v1.0.0`），避免 Git 源码覆盖破坏独立桌面版结构，并新增清爽的 `DesktopAboutModal.vue` 桌面关于弹窗。

---

## 4. 双发行包说明与 GitHub Actions 云端构建

桌面版全部编译与打包流程均由 `.github/workflows/build-windows-desktop.yml` 在云端 `windows-latest` 环境全自动完成：

| 发行包名称 | 适用场景 | 说明 |
| :--- | :--- | :--- |
| **`AI-Studio-PG-Proxy-Windows-x64-Full.zip`** *(推荐)* | **完整离线即用版** | 内置 100% 路径无关的便携 Python 3.12（`runtime/python/`，不含 `pyvenv.cfg`）及全部依赖 + `waa-signer.exe`，任意含中文或空格的目录解压双击 `AI Studio PG 反代.exe` 即可离线运行。 |
| **`AI-Studio-PG-Proxy-Windows-x64-Lite.zip`** | **轻量纯净版** | 不含 `runtime/`，包体小巧；首次双击 `AI Studio PG 反代.exe` 时由原生窗口自动调用 `scripts/setup-portable.ps1` 初始化本地 `.venv` 环境。 |

云端流水线在发版前会依次执行：
1. `windows-desktop/ui` 前端构建（输出至 `windows-desktop/dist-static/`）；
2. `pytest windows-desktop/tests/test_windows_desktop.py -v` 桌面专项测试与 `pytest tests/unit -q` 上游全量单元测试；
3. 单文件 `AI Studio PG 反代.exe --self-test` 零 `.dll` 隔离自检；
4. `package_windows_desktop.py` 归档结构、纯净配置与前端零服务器冗余字符串审计；
5. 解压 `Full.zip` 至含中文与空格路径进行端到端真机网关冒烟测试（验证 `/health`、`/` 与 `/system/update/check`），通过后自动发布至 GitHub Releases（默认标签 `v1.0.0-windows-desktop`）。
