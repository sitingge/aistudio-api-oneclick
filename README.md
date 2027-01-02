# aistudio-api

<p align="center">
  <a href="https://github.com/sitingge/aistudio-api-oneclick"><img src="https://img.shields.io/badge/API-OpenAI%20%2B%20Gemini-4f46e5?style=flat-square&logo=google" alt="OpenAI + Gemini API"></a>
  <a href="https://fastapi.tiangolo.com/"><img src="https://img.shields.io/badge/Framework-FastAPI-0ea5e9?style=flat-square&logo=fastapi" alt="FastAPI"></a>
  <a href="https://vuejs.org/"><img src="https://img.shields.io/badge/Frontend-Vue%203%20%2B%20Vite-6366f1?style=flat-square&logo=vuedotjs" alt="Vue 3"></a>
  <a href="https://docs.astral.sh/uv/"><img src="https://img.shields.io/badge/Python-3.11%2B%20%7C%20uv-4338ca?style=flat-square&logo=python" alt="Python uv"></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-green?style=flat-square" alt="License"></a>
</p>

<p align="center">
  基于 <a href="https://github.com/DeconstructedCube/aistudio-api">DeconstructedCube/aistudio-api</a> 二次开发的 Google AI Studio 多账号、多浏览器号池反代网关，<br/>
  同时提供 <b>OpenAI 兼容接口（/v1/*）</b> 与 <b>Google Gemini 原生接口（/v1beta/*）</b>，内置专用 PG Cookie 同步扩展与昼夜双主题 Web 控制台。
</p>

<p align="center">
  <a href="./README_EN.md">English Documentation</a> ·
  <a href="./CHANGELOG.md">完整更新与修复日志 (CHANGELOG)</a>
</p>

> **最近更新（2027-01-02 · `v2027.01.02.1`）** · [查看完整更新与修复日志 (CHANGELOG.md)](./CHANGELOG.md)
>
> - **13 项实测 BUG 全面修复 + 扩展 `v2.3.11` + 全平台「开机自启动」集成至引导控制台与 Web 管理后台（`v2027.01.02.1`）**：① 修复经本机/Docker HTTPS 反向代理与隧道访问后台所有保存操作报 403 CSRF 及 Docker 网桥下所有访客同 IP 触发 429 连坐管理员的问题（`docker-compose.yml` 默认不再锁死 `AISTUDIO_TRUSTED_PROXIES`）；② Chrome/Edge 与 Firefox 扩展升级 **`v2.3.11`**，更换网关地址时严禁沿用旧密码发往新地址，并修复重登瞬间未读到邮箱导致永久跳过自动同步；③ 修复 Key 用量写盘失败不重试、Windows 控制台开启纯 VPS 直连续期因 BOM 重启失效、深层 `$ref` 工具 Schema 报 32 层错、Key 用完最后 1 次额度后断线取不回缓存回放、Python 3.11 Docker 镜像报错账号归因不更新、`storage_cleanup` 漏扫 `.xxx.tmp` 临时文件、`/v1/images/generations` 超长 `size` 报 500 / `3840x2160` 未命中 4K / `n="1"` 被拒、报错日志误打码 `maxOutputTokens`/`totalTokenCount` 以及 Cookies 页提示开关名不一致；④ 新增跨平台开机自启动控制，集成至 **Web 后台「系统设置 → 运行状态、自启与存储」**、**Windows 引导控制台菜单 `13`**（与根目录批处理互通）与 **Linux 控制台菜单 `15`**（`systemd --user` / `crontab @reboot`）；未改动 `waa-signer` 源码，Docker 容器支持直接一键热更新。
> - **全平台磁盘占用深度优化 + 一键安全瘦身 + 四平台隔离编译与自动清理 `waa-signer/.deps`（`v2026.12.31.1`）**：① Web 后台「系统设置」、Windows 控制台菜单 `12`（独立 CLI + 无 BOM UTF-8 避开 PS 5.1 管道坑）与 Linux 控制台菜单 `14` 新增可视化磁盘占比统计与一键安全瘦身（绝不触碰账号 Cookie、`config.yaml`、`.env` 与统计数据）；② **Linux / macOS / Termux / Windows 四平台编译全隔离**：安装与需重编更新时强制将 8 项 Go/Zig 缓存变量隔离在项目私有 `waa-signer/.deps/_build_cache/`，编完自检通过立刻白名单清理（防软链与 Windows Junction 穿透、保留用户未知文件、Termux 仅 `pkg clean` 不卸载包，**绝不污染或破坏用户自装系统环境**），并在服务启动 2 秒后后台二次自动兜底清理（带 PID 编译锁防误删与崩溃死锁恢复）；③ 同步为 `docker-compose.yml` 增加 `10m × 3` 日志轮转、安装脚本自动 `uv cache prune` / `--no-cache-dir` / `--no-dev`、Linux 虚拟桌面切换轻量中文字体并限制浏览器缓存与崩溃转储；保留原有 `dumps/` 200 文件 / 100 MB 规则（未改动 `waa-signer` 源码，Docker 容器支持直接一键热更新）。
> - **修复本机隧道/反代外网调用在访问日志与实时记录中显示 `unknown（未知）`（`v2026.12.30.2`）**：拆分来源 IP 提取边界（`_is_trusted_ip_forward_peer`）与 Host/Proto 信任边界（`_is_trusted_proxy_ip`）——未显式配置 `AISTUDIO_TRUSTED_PROXIES` 时仅默认信任本机回环（`127.0.0.1` / `::1`）解析 `X-Forwarded-For` / `X-Real-IP` / `Forwarded` 还原真实外网 IP（从右向左取值防伪造 `127.0.0.1`，设 `AISTUDIO_TRUSTED_PROXIES=none` 可连回环一并禁用，绝不默认信任 Docker 网桥或局域网/公网直连 IP），同时完整保留严格的 `X-Forwarded-Host` 防护与 `CF-Connecting-IP` 显式开关；统一实时活动中间件改用 `resolve_access_ip()`（未改动 `waa-signer`，Docker 容器支持直接一键热更新）。
> - **Linux / VPS 全链路适配 + 引导控制台 + 自定义路径装浏览器 + 纯 VPS 直连续期自动禁用扩展保活 + 完整操作手册（`v2026.12.30.1`）**：新增纯 Linux 引导控制台 `scripts/linux_console.py`（`bash start.sh --menu`，零 Windows 依赖；菜单 `11` 自定义位置安装独立版浏览器、`12` 纯 VPS 无人值守直连续期开关、`13` 手动重检、`2`/`3` 启停 `Xvfb + noVNC` 虚拟桌面）；Web 控制台顶栏在 Linux 无浏览器时自动显示 **「安装浏览器」** 按钮与弹窗（仅启动/更新后/手动触发检测，绝不轮询）；开放 `PUT /pool/cookies` 的 `allow_direct_rotate` 接口与风控确认弹窗，开启后**自动禁用扩展保活**（同步将 `browser_mode` 置为 `"off"`、`consent` 置为 `"declined"`、`/pool/extension/config` 返回 `enabled: false`）；`setup-linux-browser.sh` 与安装器自动避开 Ubuntu 24.04 snap 空壳、修复 `awk` `SIGPIPE`、`setsid` 防 SSH 断连退出、自动安装 `libnspr4/libnss3` 共享库与 `fonts-noto-cjk` 中文字体，支持 `--browser-bin` 复用与 `--start-url` 双开；`waa-signer/build.sh` 新增阿里云 Go 镜像自动回退（严格保留 SHA-256 校验）；新增完整操作手册 [docs/LINUX_VPS_MANUAL.md](docs/LINUX_VPS_MANUAL.md) 与 [docs/LINUX_VPS_KEEPALIVE.md](docs/LINUX_VPS_KEEPALIVE.md)。
> - **11 项稳定性与协议深度修复 + 扩展 v2.3.7（Chrome / Edge / Firefox 同步适配）（`v2026.12.28.3`）**：修复流式遇无权模型不换号直接 403、保存自动保活设置导致 Python 3.13 卡死/空转、Docker `stop`/`restart` 掐断在途输出（入口循环等待 + Uvicorn 8s 优雅停机）、`start.sh` 覆盖 `.env` 监听地址/端口、`countTokens` 扣 Key 次数、400 参数报错引号回显误隔离模型、>1 MB 大请求记两条通过审计、`/v1/images/generations` 忽略 `n`/`size`、`/v1/responses` 空回复空白以及 `TimeoutError` 错报 500/误入 200 保活流（统一返回 504 `DEADLINE_EXCEEDED`）；Chrome/Edge 与 Firefox 扩展同步升级至 **v2.3.7**，持久化远程密码错误暂停态并每 30 分钟自动试探恢复，同时全面适配火狐原生 `browser.*` API 与 ESR 定时器兼容（未改动 `waa-signer`，Docker 容器支持直接一键热更新）。
> - **扩展模式下修改监听端口新增同步提醒弹窗（`v2026.12.28.2`）**：在 Web 控制台修改网关端口（仅保存或保存并重启）时，若当前启用了浏览器扩展模式且端口发生变化，自动弹出醒目提醒框告知同步修改扩展「网关地址」端口（不改将导致无法传输 Cookie 及自动保活），附带新地址一键复制，点「确定」后消失并继续跳转（纯手动模式不打扰；未改动 `waa-signer`，Docker 容器支持直接一键热更新）。
> - **修复 Docker 部署 `docker compose up -d` 报 `base name (${PYTHON_IMAGE}) should not be blank` 构建失败（`v2026.12.28.1`）**：将 `Dockerfile` 中 `ARG PYTHON_IMAGE=python:3.11-slim-bookworm` 移至首个 `FROM` 之前的全局作用域（此前位于 Stage 1 内部导致 Stage 2 `FROM ${PYTHON_IMAGE}` 读到空值），并补充防回归单测；未改动 `waa-signer`，已运行的 `v2026.12.25.2+` 容器支持直接一键热更新。
> - **Web 后台新增「隐藏原生思维链（关闭 `mode=1`，默认关闭）」开关（`v2026.12.27.2`）**：在「系统设置 → 网关增强与模型探测」新增一键开关（默认关闭，不改变其他任何规则）；开启后仅关掉发往 Google 上游思考配置里的 `mode=1` 展示开关、保留所选思考档位（`low`/`medium`/`high`/`xhigh`）与预算本身——**不影响模型内部深度思考与智力**，仅隐藏 Google 原生英文思考摘要以免抢占酒馆 RP 预设思维链；支持热生效、纳入 Cache Replay 缓存指纹并带未重启后端防呆提醒（未改动 `waa-signer`，Docker 容器支持直接一键热更新）。
> - **回退 `gemini-4-carbon`（4c）`auto` 默认思考强度 + 补齐 OpenAI 全非流式 10s 保活心跳与 Gemini 假流式 5s 心跳（`v2026.12.27.1`）**：移除 `v2026.12.26.1` 对 `4c` 硬编码注入的 `HIGH + mode=1`（`auto` 回归 `gc[16]=None`，上游照常按默认深度思考但不外露 Google 原生思维链，彻底恢复 RP 预设思维链并避免强制 `HIGH` 静默超时；显式传参、思考后缀变体与用户规则仍优先）；为 OpenAI `/v1/chat/completions`、`/v1/responses`、`/v1/completions` 非流式补齐超过 10s 自动激活的每 10s HTTP 换行保活流（兼容断连取消与 Cache Replay 续收回放）；Gemini 原生假流式 SSE 心跳由 15s 收紧至 5s（未改动 `waa-signer`，Docker 容器支持直接一键热更新）。
> - **修复超长回复/超长静默思考在 ~580s 触发 Google GFE `too_many_pings` 断连（`v2026.12.26.3`）**：将 `h2_keepalive.py` 默认 HTTP/2 PING 间隔从 `25s` 调优为 `50s`，新增连接级「无业务帧最大连续 PING 次数」硬上限（默认 `16` 次，支持 `AISTUDIO_H2_MAX_SILENT_PINGS` 配置，达到上限后交由 `TCP SO_KEEPALIVE` 维持，仅收到真实响应头/数据帧后清零），并同步修复 `PING ACK` 隐性重置 `read=900s` 总超时问题（未改动 `waa-signer`，Docker 容器支持直接一键热更新）。
> - **修复调用记录 Token 生成速率（`tok/s`）在静默思考/假流式场景下虚高爆表（`v2026.12.26.2`）**：新增 `first_token_kind` 区分思考首包、正文首包与完整响应，在静默思考、非流式/假流式及上游整包缓冲冲刷场景下将分母对齐为「发往上游 → 请求结束」计算含思考综合速率（断连缓存回放不再产生虚假速率），并在前端补充口径悬浮提示与 `(含思考均速)` 标签。
> - **按模型精准思考档位拉取（含 `minimal` / `xhigh` 与绘图模型）+ `gemini-4-carbon` 默认 `high` 思考 + 防误强刷上游（`v2026.12.26.1`）**：直接复用现有 600 秒缓存的 `ListModels` 元数据精准展示每个模型（含对话、Nano Banana / 3.1 Flash Image 绘图、Gemma 4、Live 等）真实支持的思考档位与默认档位，全程零额外探活；修复切页/开弹窗时误传 `refresh=true` 强刷上游的隐患；完整支持 `-minimal` 变体与全档位运行期 400 被动降级学习；`gemini-4-carbon`（4c）未传思考档位时默认使用 `high`（客户端显式传参仍优先）；高级设置规则编辑器补齐 `XHIGH` 且未重启后端时自动提醒（未改签名器源码，`v2026.12.25.2+` Docker 容器支持直接在线热更新）。
> - **火狐全链路深度适配 + 重打 `v2.3.6` XPI/ZIP 扩展包 + Docker 智能在线热更新（`v2026.12.25.2`）**：补齐 Firefox 原生 `browser.*` Promise/权限手势兼容并重打 `aistudio-pg-cookie-sync.xpi` 与 `extension.zip` 至 `v2.3.6`；火狐永久安装版（Dev/Nightly/ESR）支持自动覆盖 Profile XPI 并温和重启升级，标准版临时载入提供一键打开调试页并修复 `-new-tab` 启动参数。更新器升级至协议 v5：Docker 容器自动校验 `waa-signer` 源码指纹与 Python 依赖，日常代码/前端/扩展同通道更新可直接一键在线拉取并经由 `docker-entrypoint.sh` 守护原地热重启（退出码 `42`），仅在涉及签名器变更、跨稳定/测试通道或新增未安装依赖时才拦截提示去宿主机重建。
> - **付费/试用 Pro 精准识别与单模型隔离 + 局域网免 Key 直连 + 扩展双模式（本机免密 / 跨设备必验密码）（`v2026.12.25.1`）**：自动识别免费/试用 Pro 并发送官方 `TIER1:TRIAL` / `TIER2:TRIAL` 头，付费旗舰模型（如 `gemini-4-neon`）优先分流正式付费号；遇无权、`429 limit:0` 或试用号连续 403 自动单模型隔离秒切，不连累该号其他模型，账号行新增 **`Pro (试用)`** 与可点击解除的 **`不支持: <model> ×`** 标签。未设 API Key 时仅放行本机与标准局域网直连免 Key，公网/反代/隧道继续 401 严拦。扩展同步升至 **v2.3.6**（Chrome/Edge/Firefox）：本机直连彻底免管理密码且不受后台 429 锁定影响，给其他设备/VPS 推送 Cookie 时自动要求填写目标网关管理密码；同步支持扩展模式下手动导入外部非扩展 Cookie、旧版扩展温和重启升级及访问拦截/通过审计日志。
> - **修复「密码正确也一直提示输错」+ 后台安全全面加固（`v2026.12.24.4`）**：浏览器扩展轮询和旧标签页不再触发密码锁定；经同机反向代理 / 内网穿透进来的外部请求不再被当成本机免密放行；服务器 / Docker 首次启动自动生成随机初始密码；访问配置文件损坏时锁定后台而不是变成免密；更新包与编译依赖强制核对官方 SHA-256；同时修复 Gemini 非流式失败只返回空白、半个表情报 500、控制台日志颜色乱码等 Bug。
> - **VPS 全链路网络防扫端口安全加固 + 自定义监听端口 + Web 后台登录密码 + 38 项深度修复（`v2026.12.24.3`）**：未设密码/Key 时自动拦截公网远程免密进入后台（403）与调用 API（401），本机 `127.0.0.1` 保留免密体验；彻底堵死公网伪造 `CF-Connecting-IP`/`X-Forwarded-For` 绕过 IP 白名单；默认关闭 `/docs`/`/openapi.json` 并加固 CSRF、扩展 CORS、密码爆破 429 锁定、`dump_dir` 越权写入脱敏、浏览器启动命令注入与 `import-bundle` 本地读文件边界；新增网页端/配置/脚本全链路自定义监听端口与网卡地址（支持一键改端口重启）；新增网页端 PBKDF2-SHA256 后台登录密码；同步完成 38 项配置防清空、密钥限额、协议附件图片、账号续期、日志容错、前端防丢改动与 Windows 批处理脚本修复。
> - **后台登录与密钥管理 IP 黑白名单 + 审批放行（`v2026.12.24.2`）**：新增独立的后台访问控制（支持关闭 / 仅白名单放行 / 仅拦截黑名单及单个 IP / CIDR 网段，黑名单优先于白名单，默认本机 `127.0.0.1` 防锁死）。仅限制登录后台与创建/管理 API Key，不影响持有 Key 的用户正常调用 `/v1` 与 `/v1beta` 对话；白名单模式下未授权 IP 自动进入待审批队列，可在登录页填写备注申请放行，管理员在设置页一键同意或拉黑。
> - **API Key 创建者 IP 溯源展示（`v2026.12.24.1`）**：单个与批量新建 API Key 自动记录并持久化创建者真实 IP（`created_by_ip`），自动识别本机（统一显示 `127.0.0.1`）、局域网及 Cloudflare Tunnel / 反向代理来访者真实 IP，并在 Web 控制台密钥列表展示来源标签（本机 / 局域网 / 外网·隧道）与 IP。
> - **断连缓存回放（Cache Replay）全链路重构与实机修复（`v2026.12.23.9`）**：指纹纳入思考强度/画幅/抗截断防 `-low`/`-high` 撞键；命中回放免重复扣减单 API Key 限额（只剩 1 次额度也能正常取回缓存，同时仍严查过期/禁用/白名单）；真 16 MiB 滑动内存止损与非流式体积上限；先同步占位防并发双发；新增最外层纯 ASGI 断连追踪绕开 Starlette `BaseHTTPMiddleware` 吞断连缺陷，修复非流式断连续收与 499 静默收尾；补齐 `/v1/responses` 与 `/v1/completions` 全模式接入；残缺取消流与空回答不入缓存；打通实时调用记录 `cache_replay_hit` 与前端「回放命中」徽章。
> - **19 项核心修复 + 7 处全仓同类补漏（`v2026.12.23.8`）**：全链路续期/导入/启用/激活彻底保留 429 额度冷却；OpenAI/Gemini 全入口按真实解析模型执行单 Key 限额防伪造模型名绕过；截断 JSPB 正文不再误判 401；修复 `/v1/responses` 真流式 `output_text` 为空与工具返回普通 JSON 数组丢内容；多账号探测遇 403 跳过不漏槽位；过期刷新指令不补发；假流式子任务报错回传真实账号；Docker 单文件挂载原子写降级；并发 401/429 防叠加升级；设置页新增 `yaml_hash` 乐观锁防覆盖新 Key；损坏 `config.yaml` 回退上次有效配置；重导保留人工验证标记；工具 `anyOf:[T,null]` 支持真实传 `null`；`/v1`/`/v1beta` CORS 放行官方 SDK 头并修正 204 空响应体；流式报错记真实状态码不双记；`/v1/images/generations` 接入调用记录。
> - **32 项深度稳定性、风控防误判与协议修复（`v2026.12.23.7`）**：模型回复含谷歌登录网址不再误判 401、400 工具名含 `captcha` 不再误封号、Cookie 同步/保活/刷新保留 429 额度冷却、`registry.json` 损坏自动备份重建、部分档位拉模型失败保留上次专属模型、原生假流式 15s 保活与缓存命中统计；同步修复工具返回图片拆 `inlineData`、真流式文图工具排序、`/v1/responses` 工具后新开消息、别名防绕过单 Key 限额、Docker 更新前置检查不中断签名器、Netscape `#HttpOnly_` 与注释头兼容及 `config.yaml` 全量原子写入。
> - **安全与全链路多轮加固（`v2026.12.23.1 ~ .6`）**：最后一把 Key 过期改为停用保留（永不退化免密）且支持续期恢复；浏览器扩展升级至 **v2.3.4**（换登核验邮箱拆组防串号、中文管理密码 UTF-8 头全链路支持、仅在同意装扩展后于初次安装/启动/更新时检测扩展版本一致性）；修复 `$defs` 节点上限与 `definitions` 参数名、切号防死锁、真流式多工具索引及测试版直连/大包/并发流保护。
> - **双通道发行与一键原地热切换（稳定版 / 测试版）**：Web 控制台「检查更新」与启动器均接入 GitHub Releases，支持 **稳定版（SpiderMonkey 152）** 与 **测试版（Firefox 159 / SpiderMonkey 159 uTLS 全托管 `rpc.send` + 长上下文摘要 IPC 减负）** 一键原地无缝互切，保留全部账号与配置，并在更新后平滑重启。
> - **精细化 API Key 权限与批量模板**：支持按单 Key 配置可用模型、单模型次数/全局 RPM/每日与总次数限额及到期自动停用，支持保存「配置模板」一键批量生成最多 200 个密钥；Key 限速 `429` 不再误触发上游账号冷却切号。
> - **高性能与防假死底座**：模型目录采用 SWR 后台刷新 + 启动预热 + 共享 `SSLContext`（消除 Windows 下事件循环阻塞）；实时调用记录支持**缓存命中 Token / 命中率**与**精确耗时分布**；内置 Windows QuickEdit 禁用、`WinError 10048` 端口清理、HTTP/2 PING (50s / 静默上限) + TCP `SO_KEEPALIVE`、高负载 `503` 防扣额度与地区不支持独立隔离。

---

## 目录

- [核心特性](#核心特性)
- [技术架构与文档](#技术架构与文档)
- [快速开始](#快速开始)
  - [Windows 一键包 / 源码启动](#windows-一键包--源码启动)
  - [Linux / macOS](#linux--macos)
  - [Docker 部署](#docker-部署)
- [账号凭据 (Cookie) 与多浏览器分池指引](#账号凭据-cookie-与多浏览器分池指引)
- [第三方客户端与多网络环境接入指引](#第三方客户端与多网络环境接入指引)
- [配置与环境变量](#配置与环境变量)
- [API 调用示例](#api-调用示例)
  - [cURL 调用](#curl-调用)
  - [OpenAI Python SDK](#openai-python-sdk)
  - [Google GenAI Python SDK](#google-genai-python-sdk)
  - [工具调用 (Function Calling)](#工具调用-function-calling)
- [Web 管理控制台](#web-管理控制台)
- [开发与测试](#开发与测试)
- [借物表与致谢 (Credits & Acknowledgments)](#借物表与致谢-credits--acknowledgments)
- [开源协议](#开源协议)

---

## 核心特性

| 功能模块 | 说明 |
|---|---|
| **OpenAI + Gemini 双协议** | 同时提供 OpenAI 标准接口（`/v1/chat/completions`、`/v1/completions`、`/v1/models`、`/v1/images/generations`）与 Gemini 原生接口（`/v1beta/...`），共用同一账号池与冷却状态 |
| **PG 专用同步扩展 (`v2.3.4`)** | 废弃易触发 Google 安全拦截的 Playwright 无头登录弹窗，内置仿照 Cookie-Editor 编写的 Chrome/Edge MV3 与 Firefox 扩展，权限仅限读取 `*.google.com` 并回传本机网关；换登自动核验邮箱拆组防串号，登录态过期时仅在归属浏览器后台静默刷新或新建 PG 标签页 |
| **首次运行风险告知与授权** | `start.bat` 启动时自动弹出安全告知：同意后引导在 Chrome / Edge / Firefox 加载扩展；不同意则进入不装扩展的纯手动导入模式 |
| **多浏览器 / 多配置无限分池** | 突破单浏览器最多登录 10 个 Google 账号上限，支持 Chrome、Edge、Firefox 及同一浏览器多配置文件并行接入，自动按独立 `instance_id` 拆分归入 `Cookie 凭据组 #1 / #2 / #3…`，并自动忽略已卸载扩展的残留目录 |
| **严格更新与导入边界** | 日常后台同步、定时续期与 `401` 恢复严格遵循**只更新号池已有账号**；新浏览器全量多登账号（`u/0..u/N`）仅在你主动点击「一键导入所有 Cookie」或单配置「导入账号」时入池 |
| **Web 前台启动控制与即时续期** | 可在控制台查看每个浏览器配置在线状态与名下账号、修改别名、独立开关「启动时打开 PG」；保存新续期间隔后会立刻唤醒后台任务并通知在线扩展重建闹钟 |
| **按模型独立 429 隔离与精确容错** | 单个模型 429 解析真实 Google JSPB 限额详情并仅冷却对应模型族；高负载 `503` 识别为扣额度错误禁止盲重试；地区不支持独立隔离不误封号；默认每日北京时间 `16:00` 重置（可配置） |
| **精细化 API Key 权限与批量模板** | 支持按 Key 单独限制可用模型、单模型次数（防别名绕过）、每分钟速率 (RPM)、每日/总次数与到期自动停用保留记录；支持保存配置模板一键批量创建密钥，Key 限速 `429` 独立拦截不触发号池切号 |
| **双通道在线更新与原地切换** | 接入 GitHub Releases 双通道更新器 v4，Web 端与启动器均可一键更新或在**稳定版 (SM152)** 与**测试版 (FF159 / SM159)** 之间原地切换并自动重启服务 |
| **电光靛蓝昼夜双主题控制台** | 5 页式响应式控制台（额度进度条与变体首页、凭据组账号池、Cookie 与多浏览器、实时调用耗时分布/缓存命中/日志报错排查、系统接入配置），支持窄屏与昼夜主题切换 |
| **局域网 / 公网 / 域名就绪** | 默认监听 `0.0.0.0:8080`，支持反代头透传、自动保存公网/域名配置与公开 API 跨域（CORS），设置页自带本机内网 IP 探测与 Nginx / Caddy / Cloudflare Tunnel 模板一键复制 |
| **本地 WAA 签名与传输保活** | 稳定版采用本地 Go `waa-signer` (SpiderMonkey 152) + Python HTTP/2 PING (50s / 静默上限) & TCP Keepalive；测试版升级 SpiderMonkey 159 + Firefox 159 uTLS 全托管 `rpc.send` 与摘要级 IPC 减负，支持 5 级 403 自愈与 Windows 防假死 |
| **账号归属浏览器验证** | 验证账号时按其绑定的浏览器配置打开，并固定到账号自己的 `u/{auth_user}` 索引，不再统一落到默认浏览器和 `u/0` |
| **代理诊断与强制直连** | 启动阶段不盲扫端口，自动探测会验证 HTTP 代理握手；设置/诊断页展示生效代理与来源，并支持运行时切换强制直连 |

> [!NOTE]
> **更新自动热重启 & 僵死端口清理**：在 Web 端点击更新，或再次双击 `start.bat` 检测到代码更新时，服务会自动平滑重启；启动器同时内置 Windows QuickEdit 禁用与僵死 `8080` 端口自动清理，避免误点黑框假死或重启触发 `WinError 10048`。

---

## 技术架构与文档

```text
┌──────────────────────────────────────────────────────────────────────┐
│  多浏览器 / 多配置 (Chrome / Edge / Firefox Profile 1, 2, 3...)      │
│  [AI Studio PG · Cookie 同步扩展 v2.3.4] -> /pool/extension/sync     │
└───────────────────────────────────────┬──────────────────────────────┘
                                        │ 仅同步已有账号 / 手动一键导入
┌───────────────────────────────────────▼──────────────────────────────┐
│  Clients (Cherry Studio / SillyTavern / NextChat / cURL / SDK)       │
│  OpenAI (/v1/*)  &  Gemini (/v1beta/*)   <-- LAN / Public / HTTPS    │
└───────────────────────────────────────┬──────────────────────────────┘
                                        │
┌───────────────────────────────────────▼──────────────────────────────┐
│                 FastAPI HTTP Gateway (Port 8080)                     │
├──────────────────────────────────┬───────────────────────────────────┤
│  Sticky Account & Model Rotator  │  Dual Codec (OpenAI + Wire/WAA)   │
└──────────────────────────────────┼───────────────────────────────────┘
                                   │ Proof Mint IPC
┌──────────────────────────────────▼───────────────────────────────────┐
│        Local WAA Signer Daemon (SM 152 稳定版 / FF159+SM159 测试版)   │
└──────────────────────────────────┬───────────────────────────────────┘
                                   │ HTTPS / RPC
┌──────────────────────────────────▼───────────────────────────────────┐
│              Google AI Studio (alkalimakersuite-pa)                  │
└──────────────────────────────────────────────────────────────────────┘
```

项目配套技术与部署文档：

- [完整更新与修复日志 (CHANGELOG.md)](./CHANGELOG.md)：按时间线记录自建仓以来的全部版本迭代、修复时间与详细修复清单。
- [局域网、公网与域名调用接入指南 (NETWORK_ACCESS_GUIDE.md)](./docs/NETWORK_ACCESS_GUIDE.md)：内网访问、防火墙放行、API Key/管理密码安全加固及 Nginx / Caddy / Cloudflare Tunnel 域名反代配置。
- [号池与 OpenAI 双协议改造说明 (POOL_AND_OPENAI.md)](./docs/POOL_AND_OPENAI.md)：双协议映射、429/403/5xx 调度策略与每日额度刷新配置。
- [系统架构设计 (ARCHITECTURE.md)](./docs/ARCHITECTURE.md)：分层架构、请求生命周期与并发控制模型。
- [Wire 协议逆向技术规范 (WIRE_SPECIFICATION.md)](./docs/WIRE_SPECIFICATION.md)：Protobuf-JSON 数组映射与多模态结构编码。
- [BotGuard 验证链路机制 (BOTGUARD_VERIFICATION_CHAIN.md)](./docs/BOTGUARD_VERIFICATION_CHAIN.md)：WAA 挑战握手、快照签名与服务端校验流程。
- [WAA 虚拟机内部架构规范 (WAA_VM_ARCHITECTURE.md)](./docs/WAA_VM_ARCHITECTURE.md)：多态指令集 (ISA)、ARX 流密钥派生与签名协议细节。

---

## 快速开始

### Windows 一键包 / 源码启动

> [!TIP]
> **路径提示**：请将目录解压或克隆到不含特殊符号的路径（如 `D:\aistudio-api`），直接双击 **`start.bat`** 即可进入 PowerShell 引导控制台。

- **使用内置签名器的一键包（推荐）**：直接前往 [GitHub Releases](https://github.com/sitingge/aistudio-api-oneclick/releases) 下载稳定版 `aistudio-api-oneclick-stable.zip`（或测试版 `aistudio-api-oneclick-beta.zip`），无需安装 Go/Zig，双击 **`start.bat`** 自动初始化 `.venv` 并安装 Python 依赖后即可启动；后续可在 Web 控制台「检查更新」一键升级或原地互切稳定版/测试版。
- **从 GitHub 源码部署**：

```powershell
git clone https://github.com/sitingge/aistudio-api-oneclick.git
cd aistudio-api-oneclick
.\install.bat
.\start.bat
```

如果本地网络编译 `waa-signer` 较慢，可先执行离线镜像构建脚本：

```powershell
.\scripts\build-signer-offline.ps1
.\start.bat
```

常用配套脚本：
- `start.bat`：启动/检查网关（代码更新时自动重启）、拉起已启用的浏览器打开 Google PG、打开 Web 控制台。
- `停止服务.bat` / `设置开机自启.bat` / `取消开机自启.bat` / `创建桌面快捷方式.bat`：日常启停与开机自启管理。

服务启动后，访问 **`http://localhost:8080`** 进入新版 Web 管理控制台。

---

### Linux / macOS

```bash
git clone https://github.com/sitingge/aistudio-api-oneclick.git
cd aistudio-api-oneclick
bash install.sh
bash start.sh
```

> 支持常用参数：`bash install.sh --start`、`bash install.sh --proxy http://127.0.0.1:7890`、`bash install.sh --rebuild`。
>
> **Linux VPS 的 Cookie 续活**：无桌面环境的 VPS 支持三种方案（本地电脑扩展远程推送 / 开启 `allow_direct_rotate` 无人值守直连续期 / `bash scripts/setup-linux-browser.sh` 一键部署 Xvfb + noVNC 虚拟桌面浏览器），详见 [docs/LINUX_VPS_KEEPALIVE.md](docs/LINUX_VPS_KEEPALIVE.md) 与完整操作手册 [docs/LINUX_VPS_MANUAL.md](docs/LINUX_VPS_MANUAL.md)。

---

### Docker 部署

```bash
docker compose up -d
```

启动后访问 **`http://localhost:8080`** 进入管理控制台；运行数据默认持久化挂载在 `data/`。

- **初始密码**：没有设置 `AISTUDIO_WEB_PASSWORD` 时，首次启动会自动生成随机密码，用 `docker logs aistudio-api` 查看，或打开 `data/initial_admin_password.txt`。登录后请尽快修改。
- **对外访问**：端口默认只绑定服务器本机，推荐用 Nginx / Caddy / Cloudflare Tunnel 反代。确需直连公网时，先设好密码和 API Key，再在 `.env` 里设置 `AISTUDIO_BIND_IP=0.0.0.0`。

---

## 账号凭据 (Cookie) 与多浏览器分池指引

本服务不保存 Google 账号密码，Cookie 与账号状态持久化在 `data/accounts/` 中。

### 方式 A：自带扩展无感知自动同步（推荐）
1. 首次启动 `start.bat` 同意安装扩展，按终端指引选择 **Chrome** 或 **Edge**，在浏览器扩展管理页加载项目根目录下的 **`extension/`** 文件夹；
2. 在浏览器登录你的 Google 账号并打开 [Google AI Studio](https://aistudio.google.com/prompts/new_chat)；
3. 打开 Web 控制台 **`http://localhost:8080/cookies`** 或 **`/accounts`**，点击 **「一键导入所有 Cookie」**（自动探活 `u/0`..`u/N` 全部子账号并补齐邮箱与 Free/Pro/Ultra 等级）；
4. **突破 10 账号限制（多开分池）**：在 Edge/Chrome 新建另一个「用户配置」，同样加载同一 **`extension/`** 目录并登录另一批 Google 账号；回到 Web 控制台 **「Cookie 续期 → 已安装扩展的浏览器与配置文件」**，两张卡片均会显示 **扩展在线**，点击对应卡片上的 **「导入账号」** 即可自动归入独立的 `Cookie 凭据组 #2`、`#3`…；
5. 后续启动网关、浏览器标签页更新或定时续期均只更新已在号池中的账号，可在网页独立开关每个配置的「启动时打开 PG」。

### 方式 B：手动导入（拒绝安装扩展时）
1. 在浏览器用 Cookie-Editor 导出 `aistudio.google.com` 的 Cookie JSON；
2. 进入 Web 控制台 **「账号与号池」**，点击导入按钮粘贴 JSON 或文本即可完成多账号探测入库。

---

## 第三方客户端与多网络环境接入指引

服务同时兼容 OpenAI 与 Gemini 协议，且已在 [app.py](src/aistudio_api/api/app.py) 中为 `/v1/*`、`/v1beta/*` 与 `/health` 放行浏览器 CORS 并启用代理头解析：

| 客户端类型 | 协议格式 | Base URL 填写 | API Key 鉴权方式 |
|---|---|---|---|
| **Cherry Studio / SillyTavern / NextChat / ChatBox** | **OpenAI 兼容** | `http://<地址>:8080/v1`<br/>或 `https://你的域名/v1` | `Authorization: Bearer <API_KEY>` |
| **Google GenAI SDK / Gemini 客户端** | **Google Gemini** | `http://<地址>:8080`<br/>或 `https://你的域名` | `x-goog-api-key` 或 `?key=` |

> [!WARNING]
> **公网与域名暴露安全提醒**：没有设置密码和 API Key 时，只有本机能使用，外部请求会被拒绝。若需开放公网或绑定域名，请务必先在 **「系统配置 → API 密钥管理」** 添加密钥并设置 `AISTUDIO_WEB_PASSWORD`；同时可直接在设置页查看自动识别的本机局域网 IP、Windows 防火墙命令及 Nginx / Caddy / Cloudflare Tunnel 配置模板（详见 [docs/NETWORK_ACCESS_GUIDE.md](docs/NETWORK_ACCESS_GUIDE.md)）。

---

## 配置与环境变量

可通过 Web 控制台 **「系统配置」** 在线可视化编辑并热重载 [config.yaml](config.yaml)，或通过环境变量覆盖：

| 变量名 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `AISTUDIO_PORT` | int | `8080` | 网关 HTTP 监听端口（绑定 `0.0.0.0`） |
| `AISTUDIO_WEB_PASSWORD` | string | `""` | Web 管理控制台登录密码（兼 `AISTUDIO_ADMIN_PASSWORD`）；开启后浏览器扩展弹窗也需填同一密码 |
| `AISTUDIO_AUTO_PASSWORD` | bool | `1` | 服务器 / Docker 首次启动且未设密码时自动生成初始密码；`0` 关闭 |
| `AISTUDIO_TRUSTED_PROXIES` | string | `127.0.0.1,::1` | 信任哪些反向代理传来的来源 IP（逗号分隔 IP 或网段） |
| `AISTUDIO_TRUST_CF_HEADERS` | bool | `0` | 源站只能经 Cloudflare 访问时设为 `1`，采用 `CF-Connecting-IP` 作为来源 IP |
| `AISTUDIO_PROXY` | string | `""` | 上游请求出口代理（`http://` / `https://` / `socks5://`）；设为 `direct` 强制直连 |
| `AISTUDIO_DATA_DIR` | string | `data/` | 持久化数据根目录（含 `accounts/`、`browser_instances.json`、`launcher_prefs.json`、`gateway.log`、`errors.jsonl`） |
| `AISTUDIO_CONFIG_FILE` | string | `config.yaml` | 主配置文件路径 |
| `AISTUDIO_DEFAULT_TEXT_MODEL` | string | `gemini-flash-latest` | 默认文本与回落模型 |
| `AISTUDIO_DISABLE_IPC_TRANSPORT` | bool | `0` | 仅测试版生效：设为 `1` 时绕过 `waa-signer` 的 Firefox 159 uTLS `rpc.send` 转发，临时退回 Python `httpx` 发请求 |
| `AISTUDIO_DUMP_REQUESTS` | bool | `false` | 是否开启请求/响应详细转储（支持 `DEBUG=1`） |

---

## API 调用示例

### cURL 调用

<details>
<summary><b>1. OpenAI 兼容对话 (POST /v1/chat/completions)</b></summary>

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer your-api-key" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gemini-3.8-flash",
    "messages": [{"role": "user", "content": "用一句话介绍你自己。"}],
    "stream": false
  }'
```
</details>

<details>
<summary><b>2. Gemini 原生文本生成 (POST /v1beta/models/...:generateContent)</b></summary>

```bash
curl http://127.0.0.1:8080/v1beta/models/gemini-3.8-flash:generateContent \
  -H "x-goog-api-key: your-api-key" \
  -H "Content-Type: application/json" \
  -d '{
    "contents": [{"role": "user", "parts": [{"text": "用简短的一句话介绍量子计算。"}]}]
  }'
```
</details>

<details>
<summary><b>3. Gemini 原生流式输出 (Server-Sent Events)</b></summary>

```bash
curl http://127.0.0.1:8080/v1beta/models/gemini-3.8-flash:streamGenerateContent?alt=sse \
  -H "x-goog-api-key: your-api-key" \
  -H "Content-Type: application/json" \
  -d '{
    "contents": [{"role": "user", "parts": [{"text": "介绍一下 Python 协程的工作原理。"}]}]
  }'
```
</details>

---

### OpenAI Python SDK

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8080/v1",
    api_key="your-api-key",
)

response = client.chat.completions.create(
    model="gemini-3.8-flash",
    messages=[{"role": "user", "content": "你好，请做个简短自我介绍。"}],
)
print(response.choices[0].message.content)
```

---

### Google GenAI Python SDK

```python
from google import genai

client = genai.Client(
    api_key="your-api-key",
    http_options={
        "api_version": "v1beta",
        "base_url": "http://127.0.0.1:8080",
    },
)

result = client.models.generate_content(
    model="gemini-3.8-flash",
    contents="用 Python 写一个快速排序算法。",
)
print(result.text)
```

---

### 工具调用 (Function Calling)

```python
from google import genai
from google.genai import types

client = genai.Client(
    api_key="your-api-key",
    http_options={
        "api_version": "v1beta",
        "base_url": "http://127.0.0.1:8080",
    },
)

weather_tool = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="get_current_weather",
            description="获取指定地点的实时天气状况",
            parameters=types.Schema(
                type="OBJECT",
                properties={
                    "location": types.Schema(type="STRING", description="城市名称，例如 'Beijing'"),
                },
                required=["location"],
            ),
        )
    ]
)

response = client.models.generate_content(
    model="gemini-3.8-flash",
    contents="今天杭州天气怎么样？",
    config=types.GenerateContentConfig(tools=[weather_tool]),
)
if response.function_calls:
    for call in response.function_calls:
        print(call.name, call.args)
```

---

## Web 管理控制台

内置静态编译的前端控制台（访问 `http://localhost:8080`），采用电光靛蓝配色与顶部/登录页一键切换的**白天 / 夜间模式**：

- **模型额度总览 (`/`)**：以进度条 + 剩余/总次数直观展示所有可用模型余量，支持余量筛选、重置时刻设定、思考档位（含 `xhigh`）与模型变体（`-stream` / `-fake` / `-nt`）开关及一键复制、分账号明细与实时调用缓存命中展示。
- **账号与号池 (`/accounts`)**：按 `Cookie 凭据组` 与来源浏览器标识折叠管理所有子账号，支持一键导入全部 Cookie、手动文本导入、批量启用/停用/清冷却、429 真实限额原因徽章；探活异常会以警告提示当前代理。
- **Cookie 续期 (`/cookies`)**：集中管理 Chrome / Edge / Firefox 多浏览器与多配置文件（实时在线状态、重命名、启动时是否自动打开 PG、单配置导入账号），以及即时生效的网关/扩展自动续期间隔设置；`打开 PG 登录` 会使用账号所属浏览器配置与其 `u` 索引。
- **日志与报错 (`/diagnostics`)**：实时查看 `data/gateway.log` 运行日志、`data/errors.jsonl` 持久化报错详情与窄屏适配的实时请求调用记录（展开可看精确「耗时分布」：前序准备 / WAA 热签或冷启动 / 上游等待首包 / 首包到完成，以及缓存命中率），并展示当前生效代理、来源和强制直连开关。
- **系统配置 (`/settings`)**：精细化 API Key 权限/模板/批量创建与到期自动删除、局域网/公网/域名接入指南（自动保存）、抗截断/假流式增强设置、实时模型探测、可视化 YAML 配置编辑，以及代理状态/强制直连与顶栏「检查更新 / 稳定版测试版原地切换」。

---

## 开发与测试

前端源码位于 `web/`（Vue 3 + TypeScript + Vite + Tailwind CSS v4）：

```powershell
cd web
npx vue-tsc -b       # TypeScript 类型校验
npx vite build       # 编译生产产物至 src/aistudio_api/static/
```

Python 端静态检查与单元测试：

```powershell
uv run --with ruff ruff check .
uv run --with pytest --with pytest-asyncio --python .venv\Scripts\python.exe python -m pytest -q tests/unit
```

---

## 借物表与致谢 (Credits & Acknowledgments)

本项目基于上游开源仓库二次开发，并在协议分析、无头签名与扩展设计过程中参考了以下优秀开源项目与社区成果：

- **[DeconstructedCube/aistudio-api](https://github.com/DeconstructedCube/aistudio-api)**（MIT License）：上游基础仓库，提供了核心 FastAPI 代理架构、Wire 编解码器、账号轮换骨架与 `waa-signer` 集成基础。
- **[Mag1cFall/AIStudio2API](https://github.com/Mag1cFall/AIStudio2API)**：提供了嵌入式 SpiderMonkey（152 / 159）运行时与 Firefox DOM / WebIDL 宿主实现及 uTLS 网络栈设计，`waa-signer` 模块基于其核心逻辑适配抽离。
- **[Lianues/aistudio-pg-bridge](https://github.com/Lianues/aistudio-pg-bridge)**：开创了脱离重型浏览器的轻量化 WAA 证明签名服务思路与 `/v1/proof/mint` 接口规范。
- **[spinsnow](https://waa.spinsnow.fun)**：提供了稳定的 Node.js VM WAA 签名参考。
- **[Camoufox](https://github.com/daijro/camoufox)** 与 **[go-browserforge](https://github.com/brainplusplus/go-browserforge)**：提供了真实浏览器指纹数据集与反指纹生成算法。
- **[Cookie-Editor](https://github.com/Moustachauve/cookie-editor)**：内置 PG Cookie 同步扩展仿照其 Cookie 采集导出机制编写，并将读取范围严格收敛至 Google AI Studio 相关域名。

---

## 开源协议

本项目基于 **[MIT License](./LICENSE)** 许可协议开源。

本仓库是 [DeconstructedCube/aistudio-api](https://github.com/DeconstructedCube/aistudio-api) 的衍生项目，按 MIT License 要求完整保留上游版权声明，本仓库新增与修改部分的版权归属各自作者，详见 [NOTICE](./NOTICE)。
