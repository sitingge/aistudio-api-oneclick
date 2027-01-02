# 更新与修复日志 (CHANGELOG)

> 本日志记录 `aistudio-api-oneclick`（`sitingge/aistudio-api-oneclick`）自 **2026-12-02** 建仓至今的全部重要版本更新、修复时间与具体修复情况。  
> 返回项目主文档：[README.md](./README.md) ｜ [English README](./README_EN.md)

---

## 版本总览速查表

| 日期 | 版本标签 / 提交 | 适用通道 | 重点更新与修复摘要 |
|---|---|---|---|
| **2027-01-02** | `v2027.01.02.1` | 稳定版 / 测试版 | **修复 13 项社区实测 BUG + 扩展升级 `v2.3.11` + 全平台「开机自启动」集成至引导控制台与 Web 管理后台**：① **HTTPS 反代/隧道与 Docker 网桥修复**：拆分 Host 与 Proto 信任边界，本机回环与 Docker 桥接容器网桥发来的 `X-Forwarded-Proto: https` 正常通过同源 CSRF 校验（不可信来源 403 明确提示配置 `AISTUDIO_TRUSTED_PROXIES`），同时 Docker 桥接容器自动识别真实外网 IP 避免扫描器输错密码连坐管理员 429，`docker-compose.yml` 默认不再把 `AISTUDIO_TRUSTED_PROXIES` 锁死为 `127.0.0.1,::1`；② **扩展 `v2.3.11` 安全与稳定性加固**：更换远程网关地址时严禁把旧地址管理密码发给新地址（前后端双拦截提示重填）；未读到邮箱时后端返回 `identity_unverified`，扩展不锁死自动同步；③ **核心稳定性与协议修复**：Key 用量 `flush()` 在写盘锁内取快照并支持失败退避重试与 `WARNING` 日志；`keepalive_override.json` 兼容 `utf-8-sig` 且 Windows 控制台改为无 BOM 写入；深层 `$ref` 工具 Schema 优雅截断不触发 32 层报错（恶意非 `$ref` 深嵌套仍拦）；Key 用完最后 1 次额度断线重连仍可命中 `cache_replay` 取回回复（新请求仍严拦 429）；`attempt_context` 通过独立可变槽位兼容 Python 3.11 Docker 镜像切号报错归因；`storage_cleanup` 补全识别 `.xxx.<pid>.<tid>.<hex>.tmp` 原子写临时文件；`/v1/images/generations` 限制 `size` 位数防 500、`3840x2160` 命中 4K、兼容 `n="1"`/`1.0`；`error_log` 保留 `maxOutputTokens`/`totalTokenCount` 等统计字段同时严守裸 `token` 与密钥打码；修正 `CookiesView.vue` 开关提示名；④ **开机自启动集成**：新增跨平台 `autostart.py`、`GET/POST /system/autostart`、Web 后台「系统设置 → 运行状态、自启与存储 → 开机自启动设置」卡片、Windows 引导控制台菜单 `13`（与根目录批处理互通）与 Linux 控制台菜单 `15`（`systemd --user` / `crontab @reboot`）；未改动 `waa-signer`，Docker 支持直接一键热更新 |
| **2026-12-31** | `v2026.12.31.1` | 稳定版 / 测试版 | **全平台磁盘占用深度优化 + 一键安全瘦身面板 + 四平台（Linux / macOS / Termux / Windows）隔离编译缓存与自动清理 `waa-signer/.deps`**：① 新增磁盘统计与白名单安全清理引擎 `storage_cleanup.py`、`GET /system/storage` & `POST /system/storage/cleanup`、Web 后台「系统设置 → 存储占用与一键安全瘦身」卡片、Windows 引导控制台菜单 `12`（使用无 BOM UTF-8 与独立 CLI 调用彻底避开 PowerShell 5.1 管道 BOM 报错）及 Linux 引导控制台菜单 `14`，绝不触碰账号 Cookie、`config.yaml`、`.env` 与统计数据；② **四平台隔离编译与自动回收**：`install.sh`、`scripts/install.ps1`、`scripts/updater.py` 在安装或需重编更新时强制将 8 项 Go/Zig 缓存变量隔离进 `waa-signer/.deps/_build_cache/`，编完自检通过立刻白名单清理 `.deps`（防符号链接与 Windows Junction 穿透、保留未知用户文件、Termux 仅 `pkg clean` 不卸载任何包，绝不污染或破坏用户自装系统环境），并在服务启动进入运行态 2 秒后后台二次自动兜底清理（含 PID 编译锁防误删与崩溃死锁恢复；传 `--keep-deps`/`-KeepDeps` 或 `AISTUDIO_KEEP_BUILD_DEPS=1` 可按需保留）；③ **全方位控膨胀**：`docker-compose.yml` 增加 `json-file` 日志轮转（`10m × 3`）；安装脚本开启 `--no-cache-dir` / `--no-dev` / `uv cache prune`；Linux 虚拟桌面优先选用轻量 `fonts-wqy-zenhei` 中文字体、清理 apt 缓存、限制 Chrome 磁盘/媒体缓存与禁用崩溃转储；保留原有 `dumps/` 上限配置（200 文件 / 100 MB）并修复日志切换文件句柄泄漏；未改动 `waa-signer` 源码，Docker 容器支持直接一键热更新 |
| **2026-12-30** | `v2026.12.30.2` | 稳定版 / 测试版 | **修复经本机隧道/反代（`cloudflared` / `frpc` / Nginx / Caddy）转发的外网调用在日志中显示 `unknown（未知）`**：拆分来源 IP 提取边界 `_is_trusted_ip_forward_peer()` 与 Host/Proto 信任边界 `_is_trusted_proxy_ip()`——未显式配置 `AISTUDIO_TRUSTED_PROXIES` 时，仅默认允许本机回环（`127.0.0.1` / `::1`）解析 `X-Forwarded-For` / `X-Real-IP` / `Forwarded` 还原真实外网 IP（从右向左取值防左侧伪造 `127.0.0.1`，设 `AISTUDIO_TRUSTED_PROXIES=none` 可连回环一并禁用，仍绝不默认信任 Docker 网桥/局域网/公网直连 IP），同时保持 `/pool/network-info` 与同源校验的严格 `X-Forwarded-Host` 防护与 `CF-Connecting-IP` 显式开关不变；统一 `logging_and_dump_middleware` 改用 `resolve_access_ip()` 使实时调用记录与访问审计口径一致；未改动 `waa-signer`，Docker 容器支持直接一键热更新 |
| **2026-12-30** | `v2026.12.30.1` | 稳定版 / 测试版 | **Linux / VPS 全链路适配 + 引导控制台 + 自定义路径装浏览器 + 纯 VPS 直连续期自动禁用扩展保活 + 完整操作手册**：新增纯 Linux 引导控制台 `scripts/linux_console.py`（`bash start.sh --menu`，零 Windows 依赖；`11` 自定义路径安装独立版浏览器、`12` 纯 VPS 无人值守直连续期开关、`13` 手动重检、`2`/`3` 启停 `Xvfb + noVNC` 虚拟桌面）；Web 控制台顶栏在 Linux 无浏览器时自动显示「安装浏览器」按钮与弹窗（仅启动/更新后/手动触发检测，不轮询）；开放 `PUT /pool/cookies` 的 `allow_direct_rotate` 接口并在开启时**自动禁用扩展保活**（联动 `browser_mode="off"`、`consent="declined"` 与 `/pool/extension/config` `enabled=false`）；`setup-linux-browser.sh` 与 `linux_browser_installer.py` 自动避开 Ubuntu 24.04 snap 空壳、修复 `awk` `SIGPIPE`、`setsid` 防 SSH 断连退出、自动安装 `libnspr4/libnss3` 共享库与 `fonts-noto-cjk` 中文字体、支持 `--browser-bin` 复用与 `--start-url`；`waa-signer/build.sh` 新增阿里云 Go 镜像自动回退（严格保留 SHA-256 校验）；新增 [docs/LINUX_VPS_MANUAL.md](docs/LINUX_VPS_MANUAL.md) 与 [docs/LINUX_VPS_KEEPALIVE.md](docs/LINUX_VPS_KEEPALIVE.md) |
| **2026-12-29** | `v2026.12.29.1` | 稳定版 / 测试版 | **PR #13 安全审计加固（按 4 项兼容性决策合入）+ PR #6 Schema/工具索引修复 + 扩展 `v2.3.10`（修复未登录误报与多登槽位撞 `u/0`）+ 大请求体按鉴权放行策略**（全栈安全加固含 Fail-Closed 在线更新器强制官方 SHA-256 与 503 维护态、管理密码与 `/v1` API Key 彻底解耦、窄化扩展 CORS、跨站 CSRF 拦截、Go/CGO `waa-signer` 代理与稀疏数组边界加固、默认 `0.0.0.0` 与完整 `defaults/config.yaml` 模板；修复 OpenAI/`/v1beta`/`/v1/responses` 空 `enum`/空 `const`/`$defs+$ref` 报 400 与假流式并行工具调用 `index`；`/v1`/`/v1beta` 对合法 Key 或未设 Key 时的本机/局域网直连默认不拦请求体大小，`AISTUDIO_MAX_REQUEST_BODY_BYTES` 显式配置仍生效；扩展 `v2.3.10` 恢复 `*://*.google.com/*` 修复误报未登录、加速重装长轮询连接并修正重装提示、升级 OGS HTML 多账号解析与重定向 URL 校验、`import-all` 随包携带默认容器 `emails_map`，后端锚点同步先统一无冲突修复 `u/0`~`u/N` 槽位再扩散 Cookie；本版涉及 `waa-signer` 源码更新，Docker 容器请宿主机执行 `docker compose build --no-cache && docker compose up -d` 重建） |
| **2026-12-28** | `v2026.12.28.3` | 稳定版 / 测试版 | **11 项稳定性与协议深度修复 + 2 处同源隐患封堵 + Chrome/Edge/Firefox 扩展 v2.3.7 适配**（流式无权模型支持默认自动换号重试；保活双循环独立唤醒事件根治 Python 3.13 保存设置后卡死/空转；Docker 入口脚本等待子进程优雅收尾 + Uvicorn 8s 优雅停机；`start.sh` 保留 `.env` 监听地址/端口；`countTokens` 仅校验不扣 Key 次数；400 参数校验与引号回显防误隔离模型并修齐顶层 JSON 报错解包；>1 MB 大请求审计日志去重；Chrome/Edge 与 Firefox 扩展 v2.3.7 持久化远程鉴权暂停态并每 30 分钟自动试探恢复，补齐火狐原生 `browser.*` API 与 ESR 定时器兼容；`/v1/images/generations` 支持 `size` 宽高比/2K/4K 映射与 `n>1` 明确 400 提示；`/v1/responses` 空回复全通道兜底提示；超时错误统一返回 504 `DEADLINE_EXCEEDED` 且修复前 10s 内超时误入 200 保活流；未改动 `waa-signer`，Docker 容器支持直接一键热更新） |
| **2026-12-28** | `v2026.12.28.2` | 稳定版 / 测试版 | **扩展模式下修改监听端口新增同步修改扩展端口提醒弹窗**（在「系统设置 → 自定义监听端口与网卡地址」点击「仅保存」或「保存并重启生效」且端口实际变更时，若检测到当前启用了扩展模式或有扩展在线连接，自动弹出醒目提示弹窗告知必须同步修改浏览器扩展的「网关地址」端口以免无法传输 Cookie 及自动保活，附带新扩展地址一键复制与操作说明，点击「确定」后消失；重启模式下先停留等点击「确定」再自动跳转新端口，避免被自动跳转冲掉提示；纯手动导入模式与仅改网卡地址不弹窗；未改动 `waa-signer`，Docker 容器支持直接一键热更新） |
| **2026-12-28** | `v2026.12.28.1` | 稳定版 / 测试版 | **修复 Docker 多阶段构建报 `UndefinedArgInFrom / base name (${PYTHON_IMAGE}) should not be blank` 构建失败**（将 `Dockerfile` 中 `ARG PYTHON_IMAGE=python:3.11-slim-bookworm` 从第二阶段 `FROM` 上方移至首个 `FROM` 之前的全局作用域，彻底解决 `docker compose up -d` 在 BuildKit 下因 Stage 1 局部作用域导致 `${PYTHON_IMAGE}` 为空的问题，并新增 Dockerfile 全局 `ARG` 作用域防回归单测；未改动 `waa-signer`，已运行的 `v2026.12.25.2+` Docker 容器支持直接一键在线热更新） |
| **2026-12-27** | `v2026.12.27.2` | 稳定版 / 测试版 | **Web 后台新增「隐藏原生思维链（关闭 `mode=1`，默认关闭）」开关**（位于「系统设置 → 网关增强与模型探测 → 输出增强与容错策略」，附完整大白话说明；默认关闭不影响任何现有行为；开启后在 `wire_codec.py` 编码发包时仅将 `gc[16]` 槽位 0 的 `mode=1` 关掉并保留思考档位/预算，无档位预算时清空，**不影响模型内部深度思考与智力**，仅隐藏 Google 原生英文思维链输出以免抢占酒馆 RP 预设思维链；同步纳入断连缓存回放指纹隔离，并在前端加入旧后端未重启拦截提示；未改动 `waa-signer`，Docker 容器支持直接一键在线热更新） |
| **2026-12-27** | `v2026.12.27.1` | 稳定版 / 测试版 | **回退 `gemini-4-carbon`（4c）`auto` 模式至上游默认思考强度 + 补齐 OpenAI 全非流式 10s 保活心跳与 Gemini 假流式 5s 心跳**（移除 `v2026.12.26.1` 对 `4c` 硬编码的 `HIGH + mode=1` 注入，`auto` 模式下 `gc[16]` 回归 `None`，上游仍按默认深度思考但不再外露 Google 原生思维链，彻底恢复 RP 预设思维链并避免 7 轮短对话因强制 `HIGH` 静默超过 300s 断连；显式传参、`-high`/`-low` 变体与用户规则覆盖仍照常生效；为 OpenAI `/v1/chat/completions`、`/v1/responses`、`/v1/completions` 非流式补齐超过 10s 自动激活的每 10s HTTP 换行保活流，完整支持断连取消与 Cache Replay 后台续收命中回放及延迟报错归因；Gemini 原生假流式 SSE 心跳由 15s 收紧为 5s，补齐 Gemini 非流式 Cache Replay 延迟报错账号归因；未改动 `waa-signer`，Docker 容器支持直接一键在线热更新） |
| **2026-12-26** | `v2026.12.26.3` | 稳定版 / 测试版 | **彻底修复超长思考/超长回复在 ~580s 触发 Google GFE `too_many_pings` 断连（502）**（优化 `h2_keepalive.py`：默认 HTTP/2 PING 间隔由 `25s` 调优为 `50s`，仍低于 60s~120s 常见代理/NAT 空闲超时且 10 分钟仅发 ~11 次；新增连接级「静默期最大连续 PING 次数」硬上限默认 `16` 次，支持 `AISTUDIO_H2_MAX_SILENT_PINGS` 配置，达到上限后停止发应用层 PING、剩余等待交由底层 `TCP SO_KEEPALIVE` 维持，仅在收到真实业务帧 `HEADERS`/`DATA`/`END_STREAM` 后清零；同步修复 `PING ACK` 重入时重置 `read=900s` 总超时的隐性问题；未改动 `waa-signer`，Docker 容器支持直接一键在线热更新） |
| **2026-12-26** | `v2026.12.26.2` | 稳定版 / 测试版 | **修复调用记录 Token 生成速率虚高爆表问题**（新增 `first_token_kind` 区分「思考首包 / 正文首包 / 完整响应」；当存在静默思考 Token 但首包为正文首包、非流式/假流式/抗截断完整响应、或代理/上游整包缓冲在尾段极短瞬间冲刷时，分母自动按「发往上游 → 请求结束」计算含思考综合速率，彻底修复将数百秒思考 Token 除以零点几秒正文尾段算出数万 `tok/s` 的问题；断连缓存回放命中不再产出虚假速率；前端详情与表格新增速率口径悬浮提示与 `(含思考均速)` 标签；未改动 `waa-signer`，Docker 容器支持直接一键在线热更新） |
| **2026-12-26** | `v2026.12.26.1` | 稳定版 / 测试版 | **按模型精准思考档位拉取（含 `minimal` / `xhigh` 与绘图模型）+ `gemini-4-carbon` 默认 `high` 思考 + 防误强刷上游防风控加固**（直接复用现有 `ListModels` `item[71]` 能力元数据解码各模型真实支持的思考档位，全程零额外探活请求；修复切换设置/号池/API Key 弹窗时误传 `refresh=true` 强刷上游 `ListModels` 的风控隐患；完整支持 `-minimal` 后缀与 `level=4` 线协议、绘图模型如 `gemini-nano-banana-3`/`2.1`/`3.1-flash-image` 同时展示画幅/画质与思考强度开关、以及 `gemma-4` 仅 `minimal/high` 精准识别；`gemini-4-carbon` 未指定思考档位时默认启用 `high` 且尊重客户端显式覆盖；升级运行期 400 被动降级学习为全档位通用；规则编辑器补齐 `XHIGH`，并新增前后端版本未重启提醒；因未改动 `waa-signer` 源码，`v2026.12.25.2+` Docker 容器支持直接在线热更新） |
| **2026-12-25** | `v2026.12.25.2` | 稳定版 / 测试版 | **火狐浏览器全链路深度适配 + 重打 `v2.3.6` XPI/ZIP 扩展包 + Docker 智能在线热更新（更新器 v5 + 容器原地守护重启）**（重新打包 `extension-firefox/aistudio-pg-cookie-sync.xpi` 与 `extension/extension.zip` 至 `v2.3.6`；修复火狐弹窗 `browser.*` 原生 Promise 与权限手势兼容；火狐永久安装版支持自动覆盖更新 Profile XPI 并温和重启升级，标准版临时载入新增一键打开 `about:debugging` 调试页并修复 `-new-tab` 启动参数；更新器升级至协议 v5，Docker 容器基于跨平台 `waa-signer` 源码指纹与依赖预检自动放行日常纯代码/前端/扩展热更新，并通过 `docker-entrypoint.sh` 退出码 `42` 守护实现容器不掉线原地热重启，仅在涉及签名器源码变更、跨通道切换或新增依赖时拦阻并给出宿主机重建命令） |
| **2026-12-25** | `v2026.12.25.1` | 稳定版 / 测试版 | **付费 Pro / 免费试用 Pro 区分与单模型自动隔离 + 局域网免 Key 直连 + 扩展双模式（本机免密抗攻击 / 跨设备推 Cookie 必验密码）+ 扩展 v2.3.6 + 访客拦截审计与旧版扩展兼容**（识别 `GetAiStudioBenefitTier` 付费标记并发送官方 `TIER1:TRIAL`/`TIER2:TRIAL` 头；付费旗舰模型优先分流正式付费号，遇无权/`429 limit:0`/试用 Pro 连续 403 自动单模型隔离秒切不连累其他模型；未设 API Key 时仅放行本机与标准局域网直连免 Key，公网/反代/隧道仍严拦 401；本机扩展直连免密不受 429 锁定影响，跨设备推送 Cookie 强制验目标网关管理密码；扩展模式支持手动导入外部非扩展 Google PG Cookie 与旧版扩展温和重启升级） |
| **2026-12-24** | `v2026.12.24.4` | 稳定版 / 测试版 | **修复「密码正确也一直提示输错、被锁定」+ 后台安全全面加固 + 12 项 Bug 修复**（扩展轮询和旧标签页不再触发锁定；同机反代/内网穿透来的外部请求不再被当成本机；服务器首次启动自动生成初始密码；配置文件损坏时锁定后台而不是变成免密；更新包与依赖强制核对官方 SHA-256） |
| **2026-12-24** | `v2026.12.24.3` | 稳定版 / 测试版 | **38 项全仓 Bug 修复 + Web 后台登录密码 + VPS 网络防扫端口安全加固 + 自定义监听端口与地址**（未设后台密码/API Key 时自动拦截公网远程免密访问；杜绝伪造 `CF-Connecting-IP`/`X-Forwarded-For` 绕过 IP 白名单；禁用公开 `/docs` 与 `/openapi.json`；加固 CSRF/扩展 CORS/密码爆破 429 锁定/`dump_dir` 越权写入与明文脱敏/浏览器启动注入/`import-bundle` 本地文件读取边界；支持在网页端、命令行、`config.yaml` 与 Docker 自由修改监听端口与地址；新增网页端 PBKDF2-SHA256 后台登录密码；修复 38 项配置防清空、密钥限额、协议图片/附件、账号续期、日志统计、前端防丢改动与 Windows 批处理脚本问题） |
| **2026-12-24** | `v2026.12.24.2` | 稳定版 / 测试版 | **后台登录与 API Key 管理 IP 黑白名单 + 审批放行队列**（支持关闭 / 仅白名单放行 / 仅拦截黑名单三种模式与精确 IP/CIDR 网段匹配，黑名单优先于白名单；仅限制登录后台与密钥管理，不影响已有 Key 的 `/v1`、`/v1beta` 正常调用；默认本机 `127.0.0.1` 防锁死且禁止远程自锁；白名单模式下陌生 IP 自动进入待审批队列，可在登录页提交申请备注，管理员在设置页一键「同意 / 拉黑 / 忽略」并即时生效） |
| **2026-12-24** | `v2026.12.24.1` | 稳定版 / 测试版 | **API Key 新增创建者 IP 溯源展示**（单个与批量创建密钥自动记录并持久化 `created_by_ip`，支持 `CF-Connecting-IP` / `True-Client-IP` / `X-Forwarded-For` / `X-Real-IP` / `Forwarded` 隧道与反代头识别，本机 `::1`/`::ffff:127.0.0.1`/`localhost` 统一归一化为 `127.0.0.1`，编辑续期自动保留，前端密钥列表直观展示「本机 / 局域网 / 外网·隧道」来源标签与 IP） |
| **2026-12-23** | `v2026.12.23.9` | 稳定版 / 测试版 | **断连缓存回放（Cache Replay）12 项全链路重构与实机修复**（指纹纳入思考强度/画幅/抗截断防 `-low`/`-high` 撞键；命中回放免重复扣单 Key 限额但仍严查过期/禁用/白名单；真 16 MiB 滑动内存止损与非流式体积上限；先同步占位防并发双发；绕开 Starlette `BaseHTTPMiddleware` 吞断连缺陷实现非流式真实断连检测与 499 静默收尾；补齐 `/v1/responses` 与 `/v1/completions` 全模式接入；取消流与空回答不入缓存；关开关收尾自清；去除正常在线流误报日志；打通实时调用记录 `cache_replay_hit` 与前端「回放命中」徽章） |
| **2026-12-23** | `v2026.12.23.8` | 稳定版 / 测试版 | **19 项核心修复 + 7 处全仓同类补漏 + CORS 204 协议修正**（全链路续期/导入/启用/激活彻底保留 429 额度冷却；OpenAI/Gemini 全入口按真实解析模型执行单 Key 限额防伪造模型名绕过；截断 JSPB 正文不再误判登录页 401；`/v1/responses` 真流式 `output_text` 与工具普通 JSON 数组修复；多账号探测遇 403 跳过不漏后续槽位；过期刷新指令出队不重发；假流式子任务账号回传；Docker 单文件挂载原子写降级；并发 401/429 不叠加升级；设置页 `yaml_hash` 乐观锁防覆盖新 Key；损坏 `config.yaml` 回退上次有效配置；重导保留人工验证标记；工具 `anyOf:[T,null]` 转 `nullable`；`/v1`/`/v1beta` CORS 放行 SDK 头且 204 空响应体；流式报错记真实状态码不重复记录；`/v1/images/generations` 接入调用记录） |
| **2026-12-23** | `v2026.12.23.7` | 稳定版 / 测试版 | **32 项深度稳定性、协议兼容与容错修复**（回复含登录网址防误 401、400 工具名 captcha 防误封、同步保活保留 429 额度冷却、`registry.json` 损坏自动重建、部分档位拉模型失败保留旧缓存、原生假流式 15s 保活与缓存命中统计、工具图片拆 `inlineData`、真流式文图工具排序、`Responses` 工具后新开消息、别名防绕过单 Key 限额、Docker 更新前置检查、Netscape `#HttpOnly_` 与注释头处理、`config.yaml` 全量原子写入等） |
| **2026-12-23** | `v2026.12.23.6` (`3ef3118`) | 稳定版 / 测试版 | 浏览器扩展版本不一致提醒改为仅在同意安装扩展后于初次安装/启动项目/更新完成时检测一次，移除 60 秒轮询 |
| **2026-12-23** | `v2026.12.23.5` (`6dddfea`) | 稳定版 / 测试版 | 工作台新增浏览器扩展版本与随包版本不一致时的自动弹窗与顶部横幅提醒 |
| **2026-12-23** | `v2026.12.23.4` (`40221bf`) | 稳定版 / 测试版 | **15 项漏洞与回归修复**（`$defs` 展开 5000 节点防卡死、`definitions` 参数名保留、换登多号拆组防串号、中文管理密码全链路 UTF-8 头编解码、未知块跳过、401 限时退避、403 连试 `norm_model` 500 修复、过期 Key 续期自动恢复、扩展 **v2.3.4** 上报 `emails_map`） |
| **2026-12-23** | `v2026.12.23.3` (`94dc973`) | 稳定版 / 测试版 | **17 项核心安全与协议修复**（最后一把 Key 过期/删除不再变免密、扩展换登邮箱核验防串号、特殊换行符 `U+2028/2029/0085` 不丢字、音频/PDF 附件支持、工具 `$ref/$defs` 展开、真流式保留原状态码、Responses 截断状态与 Codex 工具历史、Cache Replay 按 Key 隔离等） |
| **2026-12-23** | `v2026.12.23.2` (`1dff83a`) | 稳定版 / 测试版 | **全仓深度稳定性修复**（实验性路由凭据损坏切号防死锁、真流式多工具索引累计与 `finish_reason=tool_calls`、选号改用当日错误数、切号不误清 429 递增冷却、同会话 401 联防、测试版签名进程独立等待表防误断流） |
| **2026-12-23** | `v2026.12.23.1` (`3ef359d`) | 稳定版 / 测试版 | **测试版 7 项深度修复 + 模型列表后台刷新 60 秒最短间隔**（`AISTUDIO_PROXY=direct`、单账号签名错误不误杀并发流、备用通道自动切回、非流式取消发 `rpc.cancel`、64MB/128MB 载荷统一防卡死、15 分钟流式超时改为按无新数据超时） |
| **2026-12-22** | `v2026.12.22.6` (`56480f9`) | 稳定版 / 测试版 | 共享 `SSLContext` 消除 Windows 下 `httpx.AsyncClient` 事件循环 ~1.3s 阻塞；常规滚动 Cookie 回写不再误清模型列表缓存 |
| **2026-12-22** | `v2026.12.22.5` (`a79a689`) | 稳定版 / 测试版 | 修复 `/v1/responses` 流式 + 假流式/抗截断必报 500（`NameError`），修复账号绑定失败换号重试 `UnboundLocalError` |
| **2026-12-22** | `v2026.12.22.4` (`14c6389`) | 稳定版 / 测试版 | 传输层长断连防翻倍重试（`stale < 30s` / `proxy_changed < 120s`）、假流式走上游真流式内部聚合避开 600s 静默上限、代理变更同步重启签名器、保留环境变量代理 `mounts`、H2 PING/TCP 保活支持环境变量开关 |
| **2026-12-22** | `v2026.12.22.3` (`7bd4254`) | 稳定版 / 测试版 | Linux / macOS / Docker 适配增强：Unix 在线更新自动重建 `waa-signer`、Docker PID 1 与容器内在线更新保护、`start.sh --channel` |
| **2026-12-22** | `v2026.12.22.2` (`97e7e61` ~ `1d8490c`) | 稳定版 / 测试版 | 模型列表 SWR 后台刷新与启动预热、调用记录新增**缓存命中 Token/命中率**与**精确耗时分布**、文档全面刷新 |
| **2026-12-22** | `v2026.12.22.1` (`88cc8c9` ~ `c7b503e`) | 稳定版 / 测试版 | 更新器 v4 同标签热更新识别与通道置顶、控制台日志/记录筛选框禁止浏览器自动填充 |
| **2026-12-22** | `v2026.12.22` (`6fd4519` ~ `0b7cca9`) | 稳定版 / 测试版 | **双通道架构发布（SM152 稳定版 / FF159+SM159 `rpc.send` 测试版）**、单套程序原地无缝互切、高负载 503 防扣额度、地区不支持独立隔离、Google 429 JSPB 详情、Windows QuickEdit 防假死与 `WinError 10048` 端口清理、HTTP/2 PING (25s) 保活、过滤已卸载扩展残留 |
| **2026-12-21** | `136fe86` / `28153e3` | 主分支 | 支持 `xhigh` 思考强度、实时调用记录时间轴与窄屏适配；支持 API Key 配置模板、批量创建（最多 200 个）与过期时间 |
| **2026-12-19 ~ 20** | `b47eaab` ~ `c16b331` | 主分支 | OpenAI Responses API (`/v1/responses`)、工具数组 `items` 补全、`gemini-helium` 每日配额、统一 401 防风控续票与扩展 **v2.3.2 / v2.3.3** |
| **2026-12-18** | `76c411e` / `21e00ea` | 主分支 | 单 API Key 细粒度权限/模型/RPM/次数限额（429 不误切号）、按最新 PG 配额表更新各等级额度与 `neon` 付费门槛 |
| **2026-12-16 ~ 17** | `6174a26` ~ `9192e66` | 主分支 | Web 控制台检查更新弹窗与自动重启、登录失效后台静默刷新所属浏览器 PG 标签页（扩展 **v2.3.1**）、解耦本地同步与标签页续票冷却 |
| **2026-12-11 ~ 15** | `5b7ff16` ~ `5119a21` | 主分支 | Cache Replay 断线重放、代理自动切换与归属浏览器验证、流式去 gzip 缓冲防卡顿、防掉登安全加固、Docker/Linux 跨平台脚本 |
| **2026-12-06 ~ 10** | `b39c04f` ~ `696afa6` | 主分支 | 火狐专用扩展（`extension-firefox`）、实验性专号路由、CLI 自更新脚本 `updater.py`、Cookie 保活防风控、实时调用记录与思考变体目录 |
| **2026-12-02 ~ 04** | `bdc1978` ~ `1eee663` | 主分支 | 项目建仓、Windows 一键包与本地 `waa-signer` 集成、修复真流变假流、多模型与非对话模型适配、开关自启批处理与双语 README |

---

## 详细更新与修复记录

### 2027-01-02 · `v2027.01.02.1`（稳定版 / 测试版）
- **HTTPS 反代/隧道 CSRF 403 与 Docker 桥接误锁 429 修复**（`activity_log.py`、`app.py`、`docker-compose.yml`）：
  - 在 `_is_same_origin_request` 中将 `X-Forwarded-Host`（仅显式 `AISTUDIO_TRUSTED_PROXIES`）与 `X-Forwarded-Proto`（额外允许本机回环与 Docker 桥接容器自身网桥）拆分，经 Nginx/Caddy/cloudflared 等反代用 HTTPS 访问后台不再全报 403；不可信来源被拦时 403 提示明确给出 `AISTUDIO_TRUSTED_PROXIES` 配置说明。
  - `_is_trusted_ip_forward_peer` 在未配置 `AISTUDIO_TRUSTED_PROXIES` 且处于 Docker 桥接容器时自动信任容器自身网桥子网，从右向左还原真实客户端 IP，防止单个扫描器触发 429 把管理员一起锁死；`docker-compose.yml` 改为 `AISTUDIO_TRUSTED_PROXIES=${AISTUDIO_TRUSTED_PROXIES:-}`。
- **浏览器扩展 `v2.3.11`（Chrome / Edge / Firefox 同步重打）与账号同步修复**（`extension/`、`extension-firefox/`、`extension_bridge.py`）：
  - 更换远程网关地址且密码框留空时，弹窗与后台双重拒绝保存并提示重新输入新网关密码，彻底杜绝将旧网关管理密码发往第三方新地址。
  - `extension_bridge.py` 区分「已确认不在号池」与「网络慢未能读到邮箱（`identity_unverified: true`）」，扩展遇到后者不再永久写入 `skippedUnmatchedAnchor`，下次自动同步继续重试。
- **持久化、协议、缓存回放、归因与日志 9 项修复**：
  - `ApiKeyUsageStore.flush()` 改为在 `_io_lock` 内取快照防并发旧快照覆写，写盘失败恢复 `_dirty` 标记、按指数退避自动重试并提升为 `WARNING` 日志；
  - `model_defaults.py` 使用 `utf-8-sig` 读取 `keepalive_override.json` 且 `launcher.ps1` 改为无 BOM UTF-8 写入，彻底解决 Windows 控制台开启纯 VPS 直连续期重启失效；
  - `_expand_schema_refs` 原地展开 `$ref` 并在循环/超深引用链处优雅截断保留 `type`/`description`，不再因 15+ 层 `$ref` 报 32 层嵌套错误（非 `$ref` 恶意深嵌套保护不变）；
  - `enforce_api_key_policy` 新增 `check_limits` 参数，5 处 `cache_replay` 预检跳过次数与 RPM 上限，用完当天最后 1 次额度后断线重连可正常取回缓存回复（新请求仍严拦 429）；
  - `attempt_context.py` 新增 `create_tracked_task()`，通过独立可变槽位同步异步子任务换号后的最新账号，彻底兼容官方 Python 3.11 Docker 镜像（无需 Python 3.12 `Task.get_context()`）；
  - `storage_cleanup.py` 补全识别 `.文件名.pid.tid.hex.tmp` 原子写残留临时文件；
  - `/v1/images/generations` 限制 `size` 宽高不超过 5 位数字防 500、4K 阈值降至 `3840`（`3840x2160` 命中 `4K`）、`n` 兼容 `"1"` 与 `1.0`；
  - `error_log.py` 白名单放行 `maxOutputTokens`/`totalTokenCount`/`cachedContentTokenCount` 等非密钥计数字段（裸 `token` 与所有凭据字段仍严格打码 `***`）；
  - `CookiesView.vue` 将误写的开关提示更正为「纯 VPS 无人值守直连续期（默认关）」。
- **新增全平台「开机自启动」控制（控制台 + Web 后台实时互通）**（`autostart.py`、`routes_system.py`、`AutostartCard.vue`、`SettingsView.vue`、`launcher.ps1`、`linux_console.py`）：
  - Web 管理后台「系统设置 → 运行状态、自启与存储」新增「开机自启动设置」卡片；Windows 引导控制台新增菜单 `13`（与根目录 `设置开机自启.bat` / `取消开机自启.bat` 共用同一启动快捷方式实时互通）；Linux 引导控制台新增菜单 `15`（优先 `systemd --user`，无 systemd 回退 `crontab @reboot`）；macOS 支持 LaunchAgent；Docker 展示 `restart: unless-stopped` 托管说明。
  - *注：本版本未改动 `waa-signer` 源码，`v2026.12.25.2+` Docker 容器支持直接后台一键热更新。*

### 2026-12-31 · `v2026.12.31.1`（稳定版 / 测试版）
- **四平台（Linux / macOS / Termux / Windows）隔离编译缓存与编完/启动后自动清理 `waa-signer/.deps`**（`install.sh`、`scripts/install.ps1`、`scripts/updater.py`、`scripts/launcher.ps1`、`storage_cleanup.py`、`app.py`）：
  - **全量 8 项构建变量强制隔离**：安装或在线更新触发本地重编 `waa-signer` 时，强制将 `GOCACHE`、`GOPATH`、`GOMODCACHE`、`GOTMPDIR`、`GOENV`、`GOTELEMETRY=off`、`ZIG_GLOBAL_CACHE_DIR`、`ZIG_LOCAL_CACHE_DIR` 全部隔离在项目私有 `waa-signer/.deps/_build_cache/` 目录内，绝不往用户自装的 `~/go`、`~/.cache`、`~/Library/Caches/go-build`、`%USERPROFILE%\go`、`%LOCALAPPDATA%\go-build` 或系统环境写入或删除任何文件。
  - **编完立删 + 启动后 2 秒后台二次兜底**：编译并通过 `-check` 自检后立刻自动清除本项目下载的临时 Go/Zig/SpiderMonkey 工具链与只读模块缓存（通常立省 600 MB – 2 GB）；服务启动进入运行态 2 秒后通过后台异步任务二次检查清理（不阻塞 `/health`），自动处理杀毒软件锁文件、历史残留或崩溃中断留下的死锁残留（带跨平台 PID 存活检测 `.building.lock`，绝不在编译进行中误删）。
  - **严格白名单与防穿透保护**：4 处清理入口统一采用白名单机制，严格跳过 Unix 符号链接与 Windows Junction（`ReparsePoint`）、保留用户在 `.deps/` 内自放的任何未知文件；Termux 下仅执行 `pkg clean` 清理 apt 下载 `.deb` 缓存，绝不卸载任何已安装包；Windows 带预编译 `.exe` 的常规 Release 更新不触发重编，缺失 `.exe` 或纯源码更新才按需重编；可通过 `--keep-deps` / `-KeepDeps` / `AISTUDIO_KEEP_BUILD_DEPS=1` 按需保留缓存。
- **全平台可视化磁盘占用统计与一键安全瘦身**（`storage_cleanup.py`、`routes_system.py`、`StorageCleanupCard.vue`、`SettingsView.vue`、`scripts/launcher.ps1`、`scripts/linux_console.py`）：
  - 新增 `GET /system/storage` 与 `POST /system/storage/cleanup`，在 Web 后台「系统设置 → 存储占用与一键安全瘦身」、Windows 控制台菜单 `12`（采用无 BOM UTF-8 与独立 CLI `python -X utf8 -m aistudio_api.infrastructure.utils.storage_cleanup` 彻底杜绝 PowerShell 5.1 管道 BOM 报错）及 Linux 控制台菜单 `14` 提供按分类体积明细与一键清理，严格白名单保护 `data/accounts/`、`config.yaml`、`.env`、统计、配置与运行中主二进制。
- **全链路空间控膨胀**：
  - `docker-compose.yml` 配置 `json-file` 日志轮转（`max-size: "10m"`, `max-file: "3"`）；
  - `setup-portable.ps1` / `setup-env.ps1` / `setup-env.sh` 启用 `--no-cache-dir`、`uv sync --no-dev`、`uv cache prune` 与非 Windows 跳过多余 `waa-signer.exe`；
  - `setup-linux-browser.sh` 与 `linux_browser_installer.py` 优先使用轻量 `fonts-wqy-zenhei`（~17 MB 替代 ~300 MB `fonts-noto-cjk`）、清理 apt 缓存、限制虚拟桌面浏览器磁盘/媒体缓存（32 MB / 16 MB）并禁用崩溃转储，启动时自动清理一次性浏览器缓存与截断超大桌面日志（绝不触碰 Cookie 与扩展）；
  - 完整保留 `dumps/` 原有上限（200 文件 / 100 MB），并修复 `logger.py` 动态切换日志级别时的旧 `FileHandler` 未关闭泄漏。
  - *注：本版本未改动 `waa-signer` 源码，`v2026.12.25.2+` Docker 容器支持直接后台一键热更新。*

### 2026-12-30 · `v2026.12.30.2`（稳定版 / 测试版）
- **修复同机隧道/反向代理外网调用显示 `unknown（未知）`**（`activity_log.py`、`app.py`、`tests/unit/test_audit_fix_auth.py`）：
  - **拆分客户端 IP 提取与 Host/Proto 信任边界**：新增 `_is_trusted_ip_forward_peer()` 专门控制 `X-Forwarded-For` / `X-Real-IP` / `Forwarded` 的来源 IP 解析——显式设置 `AISTUDIO_TRUSTED_PROXIES` 时严格按配置匹配（支持 `none`/`off`/`false`/`0` 禁用包括本机回环在内的一切代理头）；未设置时仅默认信任本机回环（`127.0.0.1` / `::1`），让同机运行的 `cloudflared`、`frpc`、Nginx、Caddy 等隧道/反代转发的外网请求恢复显示真实来源 IP（从右向左跳过可信跳点，客户端在左侧伪造 `127.0.0.1` 无效），绝不默认信任 Docker 网桥、局域网或公网直连 IP。
  - **安全防线零退化**：`_is_trusted_proxy_ip()` 保持严格显式配置，继续拦住伪造 `X-Forwarded-Host` / `X-Forwarded-Proto` 对 `/pool/network-info` 与同源校验的注入；`CF-Connecting-IP` 仍需显式开启 `AISTUDIO_TRUST_CF_HEADERS=1`；带代理头但解析为回环的请求仍落为 `unknown`，绝不绕过免密本机校验。
  - **审计与实时活动口径一致**：`app.py` 中 `logging_and_dump_middleware` 统一改为 `activity_log.resolve_access_ip(request)`，避免无转发头的代理请求在实时记录中误显 `127.0.0.1`。
  - *注：本版本未改动 `waa-signer` 源码，`v2026.12.25.2+` Docker 容器支持直接后台一键热更新。*

### 2026-12-28 · `v2026.12.28.3`（稳定版 / 测试版）
- **流式无权限模型自动换号 + 保活双循环防卡死 + Docker 优雅停机 + `start.sh` 兼容 `.env`**：
  - **流式换号补齐**（`api_service_gemini.py`）：在流式绑定阶段与流式输出阶段两处换号判断中补齐 `ModelUnavailableForAccountError`，自动重试关闭时遇到无权模型也能与非流式一样自动换号重试，不再直接报 403。
  - **保活双循环防卡死/空转**（`cookie_keepalive.py`）：`keepalive_loop` 与 `silent_browser_keepalive_loop` 改用各自独立的事件循环绑定唤醒信号，循环头部各自清除并支持跨线程 `call_soon_threadsafe` 唤醒，彻底根治保存自动保活设置后 Python 3.13 卡死或 3.11 空转占满 CPU 的问题。
  - **Docker 优雅停机与热重启兼容**（`docker-entrypoint.sh`、`app.py`）：收到 `SIGTERM/SIGINT/QUIT` 后持续 `wait "$CHILD_PID"` 直到网关真正完成收尾退出（保留退出码 `42` 原地热更新），并在 Docker 内为 Uvicorn 配置 `timeout_graceful_shutdown=8`（可用 `AISTUDIO_GRACEFUL_SHUTDOWN_TIMEOUT` 覆盖）。
  - **`start.sh` 保留 `.env` 监听配置**（`start.sh`）：仅在命令行或环境变量显式传入时透传 `--host` / `--port`（兼容 macOS bash 3.2 `set -u`），未显式传入时交由程序按 `环境变量 > .env > config.yaml > 默认值` 顺序解析。
- **接口配额、错误分类、大请求审计、生图与 `/v1/responses` 修复**：
  - **`countTokens` 不扣 Key 次数**（`routes_gemini.py`）：改为 `consume=False`，保留过期与模型白名单检查但不再扣减日/总次数。
  - **400 参数报错防误判单模型隔离**（`domain/errors.py`）：过滤 `Invalid value at` / `function_declarations` / `Invalid JSON payload` 等字段校验错误并剥离引号内回显的用户文本；同步修复 `parse_upstream_grpc_error` 遗漏顶层 JSON 对象错误解包的问题，确保真正的 400/403/404 权限报错仍能精准识别。
  - **>1 MB 大请求单条审计日志**（`app.py`、`dependencies.py`）：`_SecurityGateMiddleware` 预检通过后按作用域写入 `request.state` 标记，避免同一请求在访问审计中重复记两条通过（错误 Key 仍直接拦截 401）。
  - **`/v1/images/generations` 支持 `size` 与 `n` 校验**（`routes_openai.py`）：按模型能力将 `size`（如 `1792x1024`、`2048x2048`、`4096x2304`、`auto`）映射到最接近宽高比，长边 ≥ 2048/4096 自动升级 `2K`/`4K`；`n > 1` 或非法 `n`/`size` 返回清晰 400 提示。
  - **`/v1/responses` 空回复全通道兜底提示**（`openai_compat.py`、`routes_openai.py`）：非流式、假流式、真流式在安全拦截或空候选时统一补齐兜底提示与完整 SSE 生命周期，不误覆盖正常工具调用或思考内容。
  - **超时统一返回 504 `DEADLINE_EXCEEDED`**（`api_service_gemini.py`、`routes_gemini.py`、`routes_openai.py`）：`classify_gemini_error_payload` 支持 `TimeoutError` 与 `httpx.TimeoutException` 映射 504；同步修复 Python 3.11+ 下非流式前 10 秒内抛出 `TimeoutError` 被 `asyncio.wait_for` 误接成 200 保活流的问题。
- **浏览器扩展 v2.3.7（Chrome / Edge / Firefox 同步适配重打）**：
  - `extension/background.js` 与 `extension-firefox/background.js` 持久化远程鉴权暂停态与暂停时间戳（`remoteAuthPaused` / `remoteAuthPausedAt`），后台回收重启后不再用错误密码反复发请求，每 30 分钟自动试探恢复一次；同步将后台脚本全面迁移至 `extApi`（火狐原生 `browser.*` Promise API + ESR 定时器最小周期回退兼容），重打 `extension.zip` 与 `aistudio-pg-cookie-sync.xpi` 至 `v2.3.7`。
  - *注：本版本未改动 `waa-signer` 源码，`v2026.12.25.2+` Docker 容器支持直接后台一键热更新。*

### 2026-12-28 · `v2026.12.28.2`（稳定版 / 测试版）
- **扩展模式下修改监听端口新增同步提醒弹窗**（`NetworkAccessCard.vue`）：
  - 在「系统设置 → 自定义监听端口与网卡地址」保存新端口时，预先检测当前是否启用浏览器扩展模式（已同意安装扩展或有扩展实例在线）；当端口号实际变化且处于扩展模式时，弹出「请同步修改浏览器扩展端口」提醒框，明确提示不改扩展端口会导致无法传输 Cookie 与自动保活续期，并提供新本机扩展地址 `http://127.0.0.1:<新端口>` 一键复制按钮和扩展弹窗修改指引。
  - 点击「确定」后弹窗关闭；若通过「保存并重启生效」触发，会先等待用户点击「确定」再自动跳转至新端口地址，避免 2.8 秒自动跳转导致提示一闪而过；纯手动导入模式或仅改监听网卡地址不弹窗打扰。
  - *注：本版本未改动 `waa-signer` 源码，`v2026.12.25.2+` Docker 容器支持直接后台一键热更新。*

### 2026-12-28 · `v2026.12.28.1`（稳定版 / 测试版）
- **修复 Docker 多阶段构建在 BuildKit 下报 `base name (${PYTHON_IMAGE}) should not be blank` 的构建失败**（`Dockerfile`、`tests/unit/test_stability_and_updater.py`）：
  - **原因**：此前 `ARG PYTHON_IMAGE=python:3.11-slim-bookworm` 位于 Stage 1 `FROM ${GO_IMAGE}` 之后、Stage 2 `FROM ${PYTHON_IMAGE}` 之前；按 Dockerfile 规范，首个 `FROM` 之后声明的 `ARG` 仅在当前构建阶段内有效，导致第二阶段 `FROM ${PYTHON_IMAGE}` 解析为空并直接终止 `docker compose up -d` 构建。
  - **修复**：将 `ARG PYTHON_IMAGE=python:3.11-slim-bookworm` 上移至整个 `Dockerfile` 顶部、首个 `FROM` 之前的全局作用域（与 `ARG GO_IMAGE` 并列），并新增回归单元测试校验所有 `FROM ${ARG}` 均已在全局声明且具备非空默认值。
  - *注：本版本未改动 `waa-signer` 源码，已运行的 `v2026.12.25.2+` Docker 容器仍支持后台一键热更新。*

### 2026-12-27 · `v2026.12.27.2`（稳定版 / 测试版）
- **Web 后台新增「隐藏原生思维链（关闭 `mode=1`，默认关闭）」独立开关**（`model_defaults.py`、`routes_system.py`、`wire_codec.py`、`cache_replay.py`、`SettingsView.vue`、`pool.ts`）：
  - 在 Web 控制台 **系统设置 → 网关增强与模型探测 → 输出增强与容错策略** 卡片下方新增 `enhancements.hide_native_thinking.enabled` 开关（默认 `false`），附带完整大白话说明，保存后即时热生效，不改变其他任何现有规则。
  - 开启后在 `wire_codec.py` 编码发往 Google 上游的请求时，仅把 `gc[16]` 槽位 0 的 `mode=1`（`includeThoughts` 展示开关）改为 `0`（若仅有 `[1]` 而无思考档位/预算则清空为 `None`），完整保留 `-low`/`-medium`/`-high`/`-xhigh` 档位与 `thinkingBudget` 预算本身——**不影响模型内部深度思考与智力**，只隐藏 Google 原生英文思考摘要，方便酒馆 RP 场景在高思考档位下依然纯净使用预设思维链。
  - 同步将该开关状态纳入 `cache_replay` 回放指纹（避免切换开关后误命中旧缓存），并在前端保存响应中增加旧后端未重启检测，若检测到运行中的后端缺少该字段则明确报错提示先重启服务。
  - *注：本版本未改动 `waa-signer` 源码，`v2026.12.25.2+` Docker 容器支持直接后台一键热更新。*

### 2026-12-27 · `v2026.12.27.1`（稳定版 / 测试版）
- **回退 `gemini-4-carbon`（4c）`auto` 默认思考强度，修复 RP 预设思维链被原生 CoT 顶掉及超长静默断连**（`model_defaults.py`、`model_discovery.py`）：
  - **原因**：`v2026.12.26.1` 在 `resolve_model_defaults` 中为 `gemini-4-carbon` 硬编码注入了 `thinking_config = [1, None, None, 3]`（`HIGH + mode=1`），既强开了原生思考摘要输出（`mode=1` 导致酒馆优先展示 Google 原生 CoT、顶掉 RP 预设思维链），又把普通对话强拉至 `HIGH` 深度导致 7 轮短对话静默思考超 300s 触发断连。
  - **修复**：移除 `4c` 硬编码默认注入与 `get_supported_thinking_levels` 强制覆盖 `high` 的逻辑，离线兜底同步回 `medium`。未指定思考参数的 `auto` 请求 `gc[16]` 回归 `None`（实网验证上游仍照常深度思考，但不再外露原生 CoT 摘要）；客户端显式传 `reasoning_effort`、选择 `-high`/`-medium`/`-low` 变体或在 `config.yaml` 自定义规则时依然照常优先生效。
- **为 OpenAI 全系列非流式接口补齐 10 秒 HTTP 换行保活心跳，收紧 Gemini 假流式心跳至 5 秒**（`routes_openai.py`、`api_service_gemini.py`、`routes_gemini.py`）：
  - 新增统一执行器 `_execute_openai_nonstream_response`，接入 `POST /v1/chat/completions`、`POST /v1/responses`、`POST /v1/completions` 非流式（`stream=false`）：10 秒内返回仍走标准 `JSONResponse`（零多余字节）；超过 10 秒自动切换分块保活流，每 10 秒下发一个 JSON 空白换行 `\n`（附带 `Cache-Control: no-cache`、`X-Accel-Buffering: no`），防止客户端或反代在长思考期间提前超时，收尾后吐出完整合法 JSON。
  - 完整兼容关缓存时客户端断连立即取消后台任务、开 Cache Replay 时断连保留后台续收并命中回放（`X-Cache-Replay: hit`），以及超过 10 秒后失败的延迟错误体序列化、单条错误留档与账号归因。
  - 将 Gemini 原生假流式等待期间的 SSE 空文本保活间隔从 `15.0s` 收紧至 `5.0s`，并补齐 Gemini 非流式 Cache Replay 延迟报错时的账号归因（`sync_attempt_account_from_task`）与断连清理。
  - *注：本版本未改动 `waa-signer` 源码，`v2026.12.25.2+` Docker 容器支持直接后台一键热更新。*

### 2026-12-26 · `v2026.12.26.3`（稳定版 / 测试版）
- **彻底修复超长思考/超长回复在 ~580s 触发 Google GFE `ENHANCE_YOUR_CALM (11) / too_many_pings` 报 502**（`h2_keepalive.py`、`.env.example`）：
  - **原因**：此前默认每 `25s` 发送一次 HTTP/2 PING 且静默期无连续次数上限，当 `gemini-4-neon-抗截断`/`假流式` 或超长静默思考请求在无业务帧返回期间持续等待 ~580s~583s（累计 ~23 次连续 PING）时，会精准触发 Google GFE 的 `too_many_pings` 强制下发 `GOAWAY` 断连。
  - **修复**：
    1. 将默认 HTTP/2 PING 间隔从 `25.0s` 调整为 `50.0s`（低于常见代理/NAT 60s~120s 空闲超时，同时 10 分钟仅发 ~11 次、15 分钟最多 16 次，远离 GFE 23 次红线；保留 `AISTUDIO_H2_PING_INTERVAL` 环境变量配置）。
    2. 新增连接级「无业务帧期间最大连续 PING 次数」硬上限（默认 `16` 次，支持 `AISTUDIO_H2_MAX_SILENT_PINGS` 配置为正整数、`0` 关闭或 `unlimited` 不限）；计数挂在连接对象上，收到 `PING ACK` 绝不清零，仅在收到真实业务帧（`ResponseReceived` / `DataReceived` / `StreamEnded` / `StreamReset` 等）时清零；达到上限后停止发应用层 H2 PING，剩余等待交由已启用的 `TCP SO_KEEPALIVE` 维持。
    3. 同步修正此前 `PING ACK` 每次返回重入时悄悄重置 `read=900s` 总读超时的隐性问题，改为按连接级静默起点准确计算总超时。
  - *注：本版本未改动 `waa-signer` 源码，`v2026.12.25.2+` Docker 容器支持直接后台一键热更新。*

### 2026-12-26 · `v2026.12.26.2`（稳定版 / 测试版）
- **修复调用记录 Token 生成速率（`tok/s`）口径错位导致的数万 `tok/s` 爆表问题**（`activity_log.py`、`api_service_gemini.py`、`ActivityDetailPanel.vue`、`DiagnosticsView.vue`）：
  - `mark_first_token` 新增 `first_token_kind`（`thinking` / `body` / `complete`）标记，区分真流式思考首包、正文首包与非流式/假流式完整响应。
  - 修复此前直接用「全部下行 Token（含思考 + 正文）÷ 首包到结束耗时」导致静默思考场景（如上游思考 200s 产出 6000 思考 Token，最后 0.3s 吐出 350 字正文）被算成 `20,000+ tok/s` 的问题：静默思考、非流式/假流式/抗截断、以及代理/上游整包缓冲在尾段极短瞬间冲刷时，分母自动对齐为「发往上游 → 请求结束」计算真实综合生成速率；真流式实时推思考首包或无思考模型继续按「首包到结束」计算实时出字速率；断连缓存回放命中不再产出虚假速率。
  - 前端调用记录与详情卡片新增速率口径悬浮提示，并在静默思考综合速率旁标注 `(含思考均速)`。

### 2026-12-26 · `v2026.12.26.1`（稳定版 / 测试版）
- **零额外请求、零风控的按模型精准思考档位拉取**（`model_discovery.py`、`enhancements.py`、`model_defaults.py`、`routes_system.py`）：
  - 直接复用现有 600 秒 SWR 缓存的 `ListModels` `item[71]` 能力元数据解码各模型真实支持的思考档位与默认档位（`4=minimal / 1=low / 2=medium / 3=high / 5=xhigh`，位置感知区分 Live 首位 `6=off` 与未来末尾 `6=xhigh`），全程**零额外探活、不增加任何上游请求频率**。
  - 修复前端打开「系统设置」「号池」或 API Key 弹窗调用 `/pool/models/live` 时未传 `refresh=false` 导致切页即跳过 600 秒缓存强刷上游 `ListModels` 的旧隐患，改为自动加载一律读缓存，仅手动点击「刷新列表 / 逐个探活」才向 Google 发起拉取。
  - 完整支持 `-minimal` 后缀与 `ThinkingLevel.MINIMAL (4)` 线协议编码（同时保持 `XHIGH = 6`），不带思考后缀的模型依然按 `auto` 原样透传客户端所选思考强度。
- **全面覆盖对话、绘图、Gemma 4、Live 等全系模型 & `gemini-4-carbon` 默认 `high`**：
  - 支持思考档位的**绘图模型**（如 `gemini-nano-banana-3`、`gemini-nano-banana-2.1` 支持 `minimal / medium / high`，`gemini-3.1-flash-image`、`gemini-3.1-flash-lite-image` 支持 `minimal / high`）在控制面板卡片展开后同时提供「画幅/画质」与「思考强度」拉取开关，`/v1/models`、`/v1beta/models` 及手写组合后缀（如 `gemini-nano-banana-3-流式-16:9-2k-high`）全链路生效。
  - **`gemini-4-carbon`（4c）未显式指定思考档位时默认启用 `high` 思考**（客户端显式传 `low` / `medium` 或用户在 `config.yaml` 显式覆写仍优先），控制面板「默认」徽章同步标在 `high`。
  - 高级设置规则编辑器补齐 `XHIGH` 选项；控制面板与实时模型页新增「后端未重启」提醒防呆；运行期遇到上游 400 拒绝任意思考档位时自动被动学习（6 小时内存缓存）并平滑调整至最近可用档位重试一次。
  - *注：本版本未改动 `waa-signer` 源码，已升级至 `v2026.12.25.2` 的 Docker 容器可直接一键在线热更新，无需宿主机重建镜像。*

### 2026-12-25 · `v2026.12.25.1`（稳定版 / 测试版）
- **付费 Pro vs 免费/试用 Pro 精准识别与单账号单模型自动隔离**：
  - 升级 `GetAiStudioBenefitTier` 解析，同时读取 Field 1（订阅等级）与 Field 3（是否正式付费），持久化 `is_trial` 字段并在直连 HTTP、测试版 Firefox 159 `rpc.send` 及 WAA 签名器全链路发送官方对齐的 `X-AIStudio-G1-Tier: TIER1:TRIAL` / `TIER2:TRIAL` 请求头。
  - 付费旗舰模型（如 `gemini-4-neon`、`gemini-4-argon`）在常规调度与实验性切号中自动优先分配给正式付费 Pro/Ultra，试用 Pro 自动降权（池内仅剩试用号时仍平滑兜底）。
  - 新增运行时「单账号 × 单模型」不支持自动学习与隔离：命中模型权益/权限拒绝、`429 limit: 0` 零配额或试用 Pro 在付费模型连续 2 次 403 时，立即精准隔离该模型并秒切下一个可用号，绝不连累该账号上的 `gemini-helium`、`gemini-3.8-flash` 等其他正常模型；控制台账号行新增橙色虚线 **`Pro (试用)`** 徽章与可点击解除的红色 **`不支持: <model> ×`** 标签。
- **局域网与本机直连免 API Key 访问（公网/反代继续严防）**：
  - 未配置任何 API Key 时，放行本机回环与标准 RFC 1918 / ULA / Link-Local 局域网直连访问 `/v1/*` 与 `/v1beta/*`（即使已设置 Web 后台登录密码也不影响局域网免 Key 连 API），同时严格排除 TUN 虚拟网卡、Docker 网桥、反向代理 / Cloudflare 隧道、公网域名 Host 及外部公网网页（一律 401 拦截）；一旦创建任意 API Key，局域网亦须持 Key 调用。
- **浏览器扩展双模式安全升级（Chrome / Edge & Firefox 扩展升至 `v2.3.6`）**：
  - **本机直连免密抗攻击**：扩展自调接口（`/pool/extension/sync`、`/import-all`、`/wait`、`/report`、新增只读 `/config`）对本机回环直连完全免管理密码、不受后台 429 防爆破锁定影响，公网如何攻击管理密码都无法打断本机扩展同步；控制台触发/操作按钮（`/pool/extension/trigger`、`reload`、`restart-browser` 等）仍全程受 Web 后台密码保护。
  - **跨设备推送 Cookie 强制验密**：当扩展填写其他局域网机器或 VPS 远程网关地址时，弹窗自动显示「目标网关管理密码（必填）」输入框并按需申请目标站点权限；目标网关未设后台密码时一律 403 拒收远程推送，已设密码时须校验正确管理密码（支持中文密码）才放行；无论本机或远程均严拦普通网页 Origin / 跨站调用。
- **访问拦截/通过审计日志 + 外部 Cookie 与旧版扩展兼容**：
  - 「日志与报错」新增访问拦截/通过审计记录面板（记录来源 IP、来源分类、时间、路径、放行/拦截原因，并对高频轮询自动合并防刷屏）。
  - 扩展模式下新增「手动导入外部 Cookie」入口与「扩展保活 / 外部导入」徽章区分，自动保活快速跳过外部账号不空等；为 `v2.3.4` 及以下旧版 Chrome / Edge 扩展提供本机温和重启升级通道，同时修复 Uvicorn `proxy_headers=False` 保留真实 TCP 对端 IP 的反代兼容问题。

### 2026-12-24 · `v2026.12.24.4`（稳定版 / 测试版）
- **修复「密码正确也一直提示密码错误 / 尝试次数过多」**（`admin_access.py`、`dependencies.py`、`client.ts`、`auth.ts`、`LoginView.vue`）：
  - 原因：浏览器扩展每 5 秒轮询一次后台，扩展里没填密码或还是旧密码时，每次都算一次输错，很快把本机整个锁住，连正确密码也进不去。
  - 现在没带密码的请求不计数，同一个错误密码重复出现只算一次；10 分钟内输错 10 个**不同**的密码才会锁定（60 / 120 / 300 / 900 秒递增）。旧密码迟到的 401 不会再把刚登录的新密码清掉；被锁定时登录页显示真实剩余秒数。
  - 同一来源同一接口的鉴权失败 5 分钟只记一条日志，不再刷屏，并补上客户端 IP。
- **后台访问判断加固**（`activity_log.py`、`dependencies.py`、`app.py`、`admin_access.py`、`routes_system.py`）：
  - 免密只对「本机程序直接访问本机地址」开放。经同机 Nginx / Caddy / frp / 隧道转发进来的外部请求，以及 DNS 重绑定网页，不再被当成本机。
  - 移除 `testclient` 来源名特例（可被伪造成本机）；`CF-Connecting-IP` 只在显式设置 `AISTUDIO_TRUST_CF_HEADERS=1`，或反代没有给出其他来源头时采信；容器内只信任自己所在网桥，不再信任整个内网段。
  - `data/admin_access.json` 损坏时锁定后台（503）并保留备份，不再退回「没有密码」的状态。
  - 服务器 / Docker 首次启动且从未设置密码时，自动生成随机初始密码（启动日志显示一次，并保存在 `data/initial_admin_password.txt`，改密码后自动删除）。可用 `AISTUDIO_AUTO_PASSWORD=0` 关闭；Windows 桌面使用不受影响。
  - 新密码至少 8 位并拒绝常见弱密码（已在使用的旧密码不受影响）；远程访问时不能清除密码，避免把自己锁在外面；认不出来源 IP 时不允许开启白名单模式。
  - 没有配置任何 Key 时，外部网页不能再借用户的浏览器调用本机接口；超过 1 MB 的请求先鉴权再接收，防止无 Key 者耗尽内存；补上防嵌套（点击劫持）等安全响应头。
- **更新与安装来源加固**（`updater.py`、`setup-env.*`、`setup-portable.ps1`、`build-signer-offline.ps1`、`waa-signer/build.*`、`Dockerfile`）：
  - 第三方镜像只用于加速，并且只在已知官方 SHA-256 时启用，下载后必须一致；没有校验值的内容只从 GitHub 官方下载。uv 安装脚本不再从镜像站获取后直接执行。稳定版新增 `waa-signer/deps.env` 记录依赖的官方校验值。
  - `docker-compose.deploy.yml` 默认只绑定 `127.0.0.1`，需要直连公网时设置 `AISTUDIO_BIND_IP=0.0.0.0`。
- **防信息泄露**：日志里的 API Key 统一打码；`config.yaml` 语法错误只提示行列位置，不再带出原文；日志转义控制字符；文档移除可被直接照抄的示例密钥。
- **其他 Bug 修复**：
  - Gemini 原生非流式：等待较久后失败时只返回空白、也没有日志（`NameError`）。
  - Gemini 假流式：客户端中途断开后，调用记录一直停在「进行中」（`NameError`）。
  - 系统提示词或工具结果里含半个表情时整个请求报 500。
  - `allowed_models` 手写成一行文字时变成「不限制模型」；`max_output_tokens`、`topP` 等常见写法在模型规则里不生效；`clear_generation_config_indexes` 写了越界数字后每次调用都报错。
  - 设置管理密码后，`start.bat` 启动器读不到扩展状态而一直等待。
  - 部分 Windows 控制台把日志颜色显示成 `[33m` 乱码。
  - 网页改端口 / 更新后的自动重启任务可能中途丢失。
  - 设置页时间按 UTC 显示；黑白名单的「添加 / 拉黑」按钮在部分宽度下溢出；「未配置 Key 时接口开放访问」等过时提示。

---

### 2026-12-24 · `v2026.12.24.3`（稳定版 / 测试版）
- **VPS / 公网防扫端口全链路安全加固**（`dependencies.py`、`activity_log.py`、`app.py`、`admin_access.py`、`logger.py`、`extension_bridge.py`、`routes_system.py`、`routes_accounts.py`、`routes_gemini.py`、`docker-compose.yml`）：
  - **默认锁闭（Fail-Closed）**：未设后台登录密码时，自动拦截所有非本机 IP 进入管理后台（HTTP 403）；未设任何 API Key 且未设密码时，自动拦截非本机 IP 调用 `/v1/*` 与 `/v1beta/*`（HTTP 401）；本机 `127.0.0.1` 仍保持免配置直进体验；Docker 默认仅绑定 `127.0.0.1`。
  - **杜绝 IP 伪造绕过白名单**：Uvicorn `forwarded_allow_ips` 收紧为仅信任 `127.0.0.1,::1`（可通过 `AISTUDIO_TRUSTED_PROXIES` 扩展）；直连公网/内网 TCP 请求完全忽略客户端伪造的 `CF-Connecting-IP`/`X-Forwarded-For`/`X-Real-IP`/`Forwarded`；可信反代下 `CF-Connecting-IP` 仅在带 `CF-Ray` 时采信，`X-Forwarded-For` 从右向左解析，Nginx/Caddy 模板同步清除伪造 CF 头。
  - **防爆破、防 CSRF、防越权与防信息泄露**：管理密码连续错 10 次触发 60~300 秒锁定（429），`/auth/request-access` 限速 6 次/分钟/IP；禁用管理接口 `?key=` URL 传密；默认关闭公开 `/docs`、`/redoc`、`/openapi.json`（需 `AISTUDIO_ENABLE_DOCS=1` 开启）；管理接口写操作启用同源 `Origin`/`Sec-Fetch-Site` CSRF 拦截，Chrome/Edge CORS 收紧为仅官方固定扩展 ID；`dump_dir` 限制在 `data/` 或 `dumps/` 且转储全面脱敏；`browsers/launch` 白名单限制 Google URL 与已探测 `profile_key` 防命令注入；`import-bundle` 的 `file_path` 严格限制在 `data/`；`:countTokens` 补齐 API Key 限额校验；`auth_user` 严格校验 1~2 位数字。
- **自定义监听端口与网卡地址**（`config.py`、`main.py`、`app.py`、`model_defaults.py`、`routes_system.py`、`NetworkAccessCard.vue`、`start.bat`/`start.sh`/`launcher.ps1`/`停止服务.bat`/`关闭静默浏览器.bat`）：
  - 支持在网页「系统设置 → 局域网/公网/域名调用接入指南」顶部直接自定义监听地址（`0.0.0.0` 或仅本机 `127.0.0.1`）和端口（`1~65535`），支持「仅保存」或「保存并按新端口重启生效」；持久化写入 `config.yaml` 的 `server` 段，所有启动/停止/清理脚本与 CLI `--host`/`--port` 均自动同步识别。
- **Web 后台登录密码（网页端可选设置）**（`admin_access.py`、`AdminAccessControlCard.vue`）：
  - 支持在网页端直接设置、修改或清除后台登录密码（PBKDF2-SHA256 200,000 次迭代哈希存于 `data/admin_access.json`），兼容中文密码与环境变量 `AISTUDIO_WEB_PASSWORD` 托管模式。
- **38 项全仓稳定性、配置防丢、协议与前端/脚本修复**：
  - 修复配置损坏保存清空文件、筛选模型规则保存删掉隐藏项、YAML 源码打开丢注释、过期 Key 清理竞态覆盖配置、`email: null` 串号、限额校验与毫秒/超大过期时间 500、换号重试日志归属、规则校验、`tier_quotas` 数字键、模型不支持工具 400、手工改规则热生效、Responses `file` 附件/MCP 图片/生图草图、`countTokens` 别名后缀、保活文字间隔与 `browser_mode: off`、断网续期误报、续期覆盖新凭证、并发模型发现重试、开关分组刷新缓存与分组名含 `/` 404、半个 emoji/汉字导致调用与报错日志 500、超 10 秒非流式不写错日志、真流式空回复双计用量、断网/重启误登出与弹窗丢改动，以及 Windows `install.ps1` 参数与「停止服务.bat / 关闭静默浏览器.bat」失效问题。

---

### 2026-12-24 · `v2026.12.24.2`（稳定版 / 测试版）
- **后台登录与密钥管理 IP 黑白名单 + 待审批放行流**（`admin_access.py`、`dependencies.py`、`app.py`、`routes_system.py`、`AdminAccessControlCard.vue`、`LoginView.vue`）：
  - 独立原子持久化至 `data/admin_access.json`（不污染 `config.yaml`），支持 **关闭 (`off`)** / **仅白名单放行 (`whitelist`)** / **仅拦截黑名单 (`blacklist`)** 三种模式，支持精确 IPv4/IPv6 与 CIDR 网段（如 `192.168.1.0/24`），黑名单优先级始终高于白名单。
  - 在 `require_web_auth` 入口拦截：即使未设管理密码也会严格执行黑白名单，且**只限制后台控制台登录与 API Key 创建/管理**，完全不影响已持有合法 Key 的客户端正常调用 `/v1/*` 与 `/v1beta/*` 对话接口。
  - 内置防锁死保护：默认开启 `always_allow_localhost=True`（本机 `127.0.0.1`/`::1` 始终放行且禁止加入黑名单）；从远程 IP 开启白名单时自动将当前管理员 IP 加入白名单，并拒绝管理员把自己移出白名单。
  - 白名单模式下，未授权 IP 打开控制台或尝试调用管理接口时返回结构化 403 并自动记录至「待审批访问申请」队列；访客可在 `/login` 拦截页查看自身 IP 并填写申请备注，管理员在「系统设置 → API 密钥与客户端接入 → 后台登录与密钥管理黑白名单」一键点击「同意 / 拉黑 / 忽略」，被拉黑或移出白名单的在线会话会自动跳回登录拦截页。

---

### 2026-12-24 · `v2026.12.24.1`（稳定版 / 测试版）
- **API Key 创建者 IP 记录与前端展示**（`activity_log.py`、`api_key_policy.py`、`routes_system.py`、`ApiKeyManagerCard.vue`）：
  - 增强 `extract_client_ip()` 并新增 `normalize_client_ip()`：按 `CF-Connecting-IP` → `True-Client-IP` → `X-Forwarded-For` → `X-Real-IP` → `Forwarded` → `client.host` 提取真实来源 IP，本机回环（`::1`、`::ffff:127.0.0.1`、`localhost`）统一归一化为 `127.0.0.1`，局域网双栈地址自动剥离 `::ffff:` 前缀。
  - 单个新建（`POST /api-keys`）与批量新建（`POST /api-keys/batch`）均持久化 `created_by_ip` 到 `config.yaml` 并记入后端日志；后续编辑或续期自动保留原始创建者 IP，历史旧 Key 兼容显示「创建IP: 未记录」。
  - 前端密钥管理列表在「有效期 / 创建信息」列展示来源标签（**本机** / **局域网** / **外网/隧道**）与完整创建者 IP。

---

### 2026-12-23 · `v2026.12.23.9`（稳定版 / 测试版）

本次对「断连缓存回放（Cache Replay）」功能进行全链路深查、重构与隔离端口实网验收，彻底修复 **11 项代码审计缺陷 + 1 项实机暴露的 Starlette 中间件断连检测底层 Bug**：

1. **修复不同后缀模型（`-low`/`-medium`/`-high`/`-xhigh`/画幅/画质）缓存撞键**（`routes_openai.py`、`routes_gemini.py`、`cache_replay.py`）：生成缓存指纹前先执行 `apply_flags_to_request()` 并附加 `flags_replay_extra(flags)`，切思考档位或画幅不再误吐旧缓存。
2. **命中缓存回放免重复扣减单 API Key 限额**（`api_key_policy.py`、`routes_openai.py`、`routes_gemini.py`）：命中缓存时仍严格校验过期（401）、禁用（403）与模型白名单（403），仅在未命中需要调上游时原子扣减每日/总次数/单模型次数与 RPM，彻底杜绝只剩 1 次额度时断连重连报 429 锁死缓存。
3. **修复流式 16 MiB 内存上限形同虚设 + 补齐非流式体积上限**（`cache_replay.py`）：流式超限立即移出缓存表并按最慢活跃订阅者滑动释放已消费分片（无在线订阅者立即停泵）；非流式超 16 MiB 跳过缓存留存。
4. **消除真流式并发重发双发上游的竞态空窗**（`cache_replay.py`）：`StreamReplayHub.attach_or_start` 在 `await upstream_factory()` 前先同步占位并配合 `ready_event`，并发重发只发 1 次上游且不产生孤儿任务。
5. **彻底修复非流式断连检测失效与 1 秒间隙提前删缓存**（`app.py`、`cache_replay.py`、`routes_gemini.py`、`routes_openai.py`）：在 `app.py` 最外层挂载纯 ASGI 断连追踪中间件，提供 `is_client_disconnected()` 直查底层 Uvicorn 连接态，绕开 Starlette `BaseHTTPMiddleware` 吞掉 `request.is_disconnected()` 的框架缺陷；并在交付前二次核验连接状态，断连安静返回 `499`（消除 `RuntimeError: No response returned` 报错堆栈）。
6. **补齐 `/v1/responses`（真流式/假流式/非流式）与 `/v1/completions`（流式/非流式）缓存回放接入**（`routes_openai.py`）。
7. **打通实时调用记录 `cache_replay_hit` 与前端「回放命中」徽章**（`cache_replay.py`、`DiagnosticsView.vue`、`ActivityDetailPanel.vue`、`PoolView.vue`）：命中缓存的请求不再在实时调用记录中隐身，桌面端、窄屏卡片、详情面板与号池页均展示「回放 / 回放命中」徽章。
8. **被取消的半截流、纯心跳空包与安全拦截空候选绝不入缓存**（`cache_replay.py`）：显式捕获 `asyncio.CancelledError` 标记失败，过滤空文本心跳与空候选。
9. **关闭开关后在途任务收尾自动丢弃 + 去除正常在线流误报日志**（`cache_replay.py`）：收尾复查开关状态并仅在确实无在线订阅者/等待者时记录「已暂存等待回放」。

---

### 2026-12-23 · `v2026.12.23.8`（稳定版 / 测试版）

本次针对上一轮遗留缺口、回归边界与全仓同类调用点进行系统性排查与根治，共完成 **19 项核心问题修复 + 7 处全仓同类补漏 + 实机发现的 CORS 204 响应体修正**，并通过双通道 8 套自动化回归及隔离端口多模型实网验证。

#### 一、全链路闭环补全（根治上次未覆盖分支）
1. **所有续期 / 导入 / 启用 / 激活路径彻底保留 429 额度冷却**（`routes_accounts.py`、`routes_system.py`、`extension_bridge.py`）：除自动同步与保活外，手动续期、单个/批量/粘贴导入、账号启用、激活及多浏览器合并同步等全部 10 处续期入口均统一传入 `preserve_drip=True`，仅在明确点击「清冷却」时清空 429 额度冷却。
2. **全入口按真实解析模型执行单 Key 限额，禁止伪造模型名绕过**（`routes_gemini.py`、`routes_openai.py`）：Gemini 原生 3 处路由与 OpenAI 4 处路由（`/v1/chat/completions`、`/v1/responses`、`/v1/completions`、`/v1/images/generations`）统一先通过 `resolve_model_path()` 解析真实目标模型（如伪造的 `claude-xyz` 回落至 `gemini-flash-latest`），再执行单 Key 权限检查与用量扣减。
3. **截断的 JSPB 正文含登录网址不再误判为 401 掉登**（`domain/errors.py`、`client.py`、`streaming.py`）：`is_login_redirect_payload()` 从源头排除以 `)]}'` 或 `[` 开头的 JSPB 响应体，即使回复中途截断仍按可重试 `TransportError` 处理，不再误隔离正常账号。

#### 二、`.7` 回归修复与边界加固
4. **`/v1/responses` 真流式收尾正确填充 `output_text`**（`routes_openai.py`）：收尾聚合全部 `message` 条目的输出文本，不再因消息关闭清空临时缓冲而返回空 `output_text`。
5. **`/v1/responses` 的 `function_call_output` 保留普通 JSON 数组**（`openai_compat.py`）：仅当数组元素全为标准 Responses 内容块（含 `input_text`/`input_image`/`input_file` 等已知 `type`）时拆分为多模态分片；普通 JSON 数组（如 `[{"city":"北京"}]`、`[1,2,3]`）原样序列化传递。
6. **多账号探测跳过 403 子账号，不漏识后续槽位**（`cookie_parser.py`）：探测到未开通 AI Studio 的 403 槽位时记录日志并跳过，不计入连续失败且继续探测后续序号（仍受最大槽位上限保护，防死循环）。
7. **超时作废的刷新指令自动出队且绝不补发给浏览器**（`extension_bridge.py`）：队列指令绑定过期时间与等待句柄，发起方超时立即清理并在扩展重连取指令时跳过已过期/无人等待的作废任务。
8. **假流式子任务报错与正常结束均回传真实 `account_id`**（`attempt_context.py`、`api_service_gemini.py`、`routes_openai.py`）：从子协程上下文同步账号元数据回父协程，确保 Gemini 原生假流式与 OpenAI 假流式的活动日志与报错日志都能定位到具体账号。
9. **Docker 单文件挂载 `config.yaml` 写回兼容**（`infrastructure/utils/common.py`）：`atomic_write_text` / `atomic_write_json` 在 `os.replace()` 遇到单文件绑定挂载的 `EBUSY`/`EXDEV`/`EPERM`/`EACCES` 时自动清理临时文件并退回原地截断写入 + `fsync`（`ENOSPC` 磁盘满仍严格报错）。

#### 三、并发防护、配置安全、Schema 与可观测性修复
10. **并发 401 不再重复累加隔离阶梯**（`account_rotator.py`）：账号已处于登录失效隔离期时，并发到达的后续 401 不重复增加失败次数。
11. **并发 429 不再重复推高冷却时长**（`account_rotator.py`）：模型已处于 429 冷却期时，并发限流不再叠加计次（仅在明确收到更长/每日冷却时顺延截止时间）。
12. **设置页新增 `yaml_hash` 乐观锁，防止旧内容覆盖新建 API Key**（`routes_system.py` + Vue 前端 `SettingsView.vue` / `VisualConfigEditor.vue`）：`GET /config` 返回 `yaml_hash`，保存 `PUT /config/yaml` 时携带 `expected_hash` 校验，检测到外部变更返回 `409 Conflict` 并提示刷新最新配置；切换到「高级设置」标签时自动刷新。
13. **运行中 `config.yaml` 损坏时回退上次有效配置**（`model_defaults.py`）：维护跨缓存失效持久的 `_LAST_GOOD_CONFIG`，文件损坏或解析失败时记录错误日志并回退上次正常配置，避免全部请求报 500。
14. **重导账号保留「需要人工验证」标记**（`account_store.py`）：`save_account` 保留既有 `needs_verification` 与 `verification_reason`，避免账号重新导入后仍停用却失去恢复入口。
15. **工具可选参数 `anyOf: [T, null]` 正确标记 `nullable` 并支持传 `null`**（`chat_service.py`）：剥离 `{"type": "null"}` 分支并设置 `nullable=True`，单剩余分支直接展开到外层类型，不再误转为 `object` 导致模型无法传 `null`（已通过真实上游工具调用实测验证）。
16. **开放 `/v1/*`、`/v1beta/*`、`/health` CORS 预检 SDK 请求头并修正 204 响应体**（`api/app.py`）：动态放行浏览器预检请求的 `Access-Control-Request-Headers`（默认覆盖 OpenAI `x-stainless-*` 与 Google `x-goog-api-client`），并将预检返回由 `JSONResponse(204, None)` 修正为标准空体 `Response(204)`，消除 `h11` 协议报错；`/pool/*` 维持仅允许浏览器扩展访问。
17. **补齐 `/v1/responses` 假流式与 `/v1/completions` 流式失败的 `error_log` 落盘**（`routes_openai.py`）：失败时统一调用 `record_error` 并附带 `error_id`。
18. **流式报错记录真实 HTTP 状态码且不再重复记录**（`api_service_gemini.py`、`routes_openai.py`）：改用 `classify_gemini_error_payload` 真实状态码替代硬编码 `502`，并通过 `record_error_log` 参数消除 OpenAI 真流式单错双记。
19. **`/v1/images/generations` 接入实时调用记录**（`routes_openai.py`）：切换为统一登记活动日志的 `generate_complete`，生图请求在工作台「实时调用记录」完整可见。

---

### 2026-12-23 · `v2026.12.23.7`（稳定版 / 测试版）

本次围绕真实生产反馈，完成 **32 项**覆盖风控防误判、流式与协议兼容、号池容错、权限限额与配置安全的集中修复，并完成双通道自动化回归与隔离端口多模型实网验证。

#### 严重问题修复（6 项）
1. **模型回复提到谷歌登录网址不再误判为 401 掉登**（`infrastructure/gateway/client.py`）：非流式/假流式响应为合法 JSON 时跳过登录页关键字检测，避免正常对话含 `accounts.google.com` 导致账号被连锁隔离；真实 HTML 登录重定向仍正常触发 401。
2. **工具名含 `captcha` 触发 400 参数报错不再误封账号**（`domain/errors.py`）：先判定 HTTP/gRPC 状态码，参数校验类 400 错误不执行人机验证关键字扫描。
3. **Cookie 同步 / 定时保活 / 刷新不再清空 429 每日额度冷却**（`extension_bridge.py`、`cookie_keepalive.py`、`browser_session.py`）：统一使用 `clear_cooldown(..., preserve_drip=True)`，仅在存在 `session_expired` 登录失效时解除登录隔离，完整保留 429 额度冷却与滴流状态。
4. **`registry.json` 损坏时自动备份并从 `meta.json` 重建号池**（`account_store.py`）：不再将损坏注册表视为空号池并覆写清空，改为先备份为 `registry.json.corrupt.<时间戳>` 再逐目录恢复全部账号。
5. **单订阅档位拉取模型失败时保留历史专属模型**（`model_discovery.py`）：当 `Pro/Ultra` 等部分档位临时拉取失败时，从上次真实缓存合并保留缺失的专属模型，防止请求被悄悄回退替换成 `flash`。
6. **Gemini 原生接口假流式等待期间定时保活**（`api_service_gemini.py`）：每 15 秒发送空文本 SSE 分片保活，防止经由 Cloudflare 等代理等待超过 100 秒被断连。

#### 中等问题修复（18 项）
7. **工具 Schema 宽松清洗**（`chat_service.py`）：自动过滤 `required` 中未在 `properties` 声明的字段，移除 `anyOf/oneOf/allOf` 中仅含 `required` 的分支，避免上游报 400。
8. **工具返回图片拆分为真实 `inlineData`**（`openai_compat.py`）：Chat Completions（`role="tool"`）与 Responses API（`function_call_output`）返回的截图/图片不再被序列化成超大 base64 文本，拆为文本 `functionResponse` + 图片 `GeminiPart(inlineData)`。
9. **真流式同分片输出顺序修正**（`streaming.py`）：同一 chunk 同时包含文字、图片与工具调用时，严格按 `文字 -> 图片 -> 工具调用` 顺序下发。
10. **`/v1/responses` 真流式工具调用后的文字不再丢失**（`routes_openai.py`）：消息关闭后再次收到文字时自动新开独立 `message` 条目与新 ID，确保完整写入最终 `output`。
11. **上游 200 残缺/不可解析正文改为可重试网络错误**（`client.py`）：截断 JSON 或完全空解析结果抛出 `TransportError` 触发重试，不再返回空回答 200。
12. **单 API Key 模型限额禁止别名绕过**（`api_key_policy.py`）：`normalize_policy_model_id` 校验与记账前先将 `model_aliases.mapping`（如 `gpt-5 -> gemini-4-argon`）换算为真实目标模型。
13. **API Key 过期停用保留历史累计用量**（`api_key_policy.py`）：过期仅停用保留记录，不再清零历史用量（仅真正删除 Key 时清零），防止续期后总次数限额重置。
14. **缺失完整 `rotator` 配置项时自动补全默认值**（`model_defaults.py`）：在网页仅保存刷新时间（`quota_reset`）后，读取 `rotator` 自动深合并默认项，消除选号 `KeyError`。
15. **多浏览器并行刷新容忍单实例超时**（`extension_bridge.py`）：部分浏览器无回应超时后，保留并返回已成功浏览器的刷新结果。
16. **连续刷新指令改为 FIFO 队列**（`extension_bridge.py`）：将单槽位 `pending_command` 升级为 `deque(maxlen=32)` 队列，避免后发指令覆盖前发指令。
17. **半个 Emoji 孤立代理符签名与正文统一（仅测试版）**（`waa/signer.py`、`chat_service.py`）：统一将 `0xD800..0xDFFF` 替换为 `U+FFFD`，消除摘要与发送正文不一致隐患。
18. **在线更新前置检查先于停止签名器**（`routes_system.py`）：先完成 Docker 容器检测与上游更新预检，确认可更新后再停止 `waa-signer`，避免不可更新时白白中断在线请求。
19. **多账号探测增加上限且拒绝 403 误计**（`cookie_parser.py`）：`probe_google_accounts_infinite` 默认上限 20 个槽位，403 不再被当作有效登录账号或引发无限探测。
20. **批量导入缺省订阅档位自动探测**（`routes_accounts.py`）：`import_bundle` 中未填 `tier` 时不再直接写死 `Free`，而是触发 `probe_account_benefit_tier()` 识别真实档位。
21. **批量导入支持数组/对象格式 `cookies`**（`routes_accounts.py`）：放宽 `BundleAccountItem.cookies` 类型并在导入时自动序列化为 JSON，兼容浏览器扩展直接导出格式。
22. **Netscape 格式 `#HttpOnly_` Cookie 正确解析**（`cookie_parser.py`）：解析前剥离 `#HttpOnly_` 前缀，不再当作注释丢弃 `SID` 等关键登录项。
23. **浏览器会话兜底借用前核对邮箱一致**（`browser_session.py`）：跨浏览器借用 Cookie 前先核验邮箱与目标账号匹配，防止写串其他谷歌账号。
24. **`config.yaml` 全链路原子写入**（`common.py`、`routes_system.py`、`model_defaults.py`、`api_key_policy.py`）：全部配置文件写入统一改为先写临时文件再 `os.replace()` 原子替换，防止异常断电或磁盘满导致配置残缺。

#### 细节优化与小问题修复（8 项）
25. **网页日志支持显示异常堆栈**（`logger.py`）：修复 `_RingLogHandler` 调用不存在的 `self.formatException`，改用 `logging.Formatter().formatException`。
26. **长耗时超过 10 分钟请求完成后自动更正状态**（`activity_log.py`）：超时扫描标记为中断的条目，在真实 `finish()` 到达后按最终结果更正状态且不扣负活跃并发数。
27. **原生 `generateContent` 去除多余 `null` 字段**（`routes_gemini.py`）：路由补充 `response_model_exclude_none=True`，保持响应结构干净一致。
28. **停用或过期 API Key 支持重置用量**（`routes_system.py`）：`/api-keys/reset-usage` 改为从全部 Key 列表查找，不再误报“未找到该 API Key”。
29. **`dump_dir` 留空不再生成名为 `None` 的文件夹**（`routes_system.py`）：空值或 `null` 统一归一为 `None` 使用默认转储目录。
30. **粘贴 Netscape Cookie 自动跳过纯注释文件头**（`routes_system.py`）：`split_cookie_blocks` 过滤仅含 `#` 注释的段落，不再多报一个失败账号。
31. **`cache_replay` 兼容半个 Emoji 截断文本**（`cache_replay.py`）：哈希编码启用 `errors="surrogatepass"` 防止 `UnicodeEncodeError`。
32. **原生假流式调用记录补齐缓存命中数**（`api_service_gemini.py`）：`finish()` 正确传入 `cachedContentTokenCount`。

---

### 2026-12-23 · `v2026.12.23.5` ~ `v2026.12.23.6`（`6dddfea` / `3ef3118`）
- **浏览器扩展版本对账提醒**：工作台自动比对已连扩展版本与随包内置版本，不一致时弹出提醒弹窗并展示顶部横幅，引导在浏览器扩展页点一次「重新加载」。
- **同意授权门控与低打扰触发**：仅当用户已同意安装专用扩展（`consent == "accepted"`）时启用版本检测；触发时机收敛为「初次安装 / 本次网关启动后首次打开 / 在线更新完成 / 手动点检测」，移除 60 秒高频轮询。

---

### 2026-12-23 · `v2026.12.23.4`（`40221bf`，扩展升至 `v2.3.4`）
- **防卡死与 Schema 保护**：`_expand_schema_refs` 增加 5000 节点预算上限防指数膨胀卡死服务；`properties` 内的 `definitions` 字段名不再被当作关键字误删。
- **多号换登防串号与扩展上报邮箱**：扩展升级至 **v2.3.4**，在浏览器侧读取 `emails_map` 一并上报（消除被动同步探测违规）；服务端按邮箱精准更新对应账号与 `auth_user`，未登录账号自动拆组。
- **中文管理密码全链路修复**：Web 控制台与扩展请求头改为 UTF-8 字节编码，后端按 latin-1 还原比对，解决中文管理密码在请求头下报 401/报错问题。
- **稳定性与边界修复**：未知内容块跳过记日志而非整单 400；不明原因 429 成功后清除滴流态；401 改为限时退避隔离（到期自动重试）；`/v1/completions` 流式补齐 1s 保活；修复非流式/假流式 3 次 403 后 `NameError: norm_model` 500；当日错误扣分设上限且不计入网络波动；Responses `input_file` 仅传 `file_id` 显式报错 400；修复 `request_refresh` 读取 `anchors` 字段拼写；过期 Key 续期自动恢复生效并更新前端文案为“自动停用”。

---

### 2026-12-23 · `v2026.12.23.2` ~ `v2026.12.23.3`（`1dff83a` / `94dc973`）
- **鉴权与防串号安全修复**：最后一个 API Key 过期或删除后不再退化为免密模式（改为停用保留）；换登浏览器账号先核对邮箱防覆盖他人凭据；管理密码比较转 UTF-8 字节；Cache Replay 缓存键加入 API Key 隔离。
- **切号调度与并发防死锁**：修复开启实验性路由且选中号凭据损坏时的切号锁重入死锁；选号改用当日错误数替代历史总错误数；切号时保留 429 递增冷却计数；测试版 `waa/daemon.py` 每个子进程使用独立 `_pending/_streams` 等待表。
- **协议与流式完备性**：真流式多工具调用累计索引并正确返回 `finish_reason=tool_calls`；流式按 `\n` 切分避免 `U+2028/2029/0085` 丢字；支持 `input_audio` / PDF 文件附件；展开工具 `$ref/$defs`；真流式保留原 HTTP 错误码；支持原生 `responseJsonSchema`、Responses 长度截断 `incomplete` 状态、Codex `custom_tool_call/local_shell_call`、`/v1/completions` 真流式以及工具结果 `NaN/Infinity` 清洗。
- **监控与细节**：`request_refresh` 严格按 `request_id` 匹配响应；原生参数报错不再泄露服务器路径；批量保活单独统计跳过数。

---

### 2026-12-23 · `v2026.12.23.1`（`3ef359d`）
- **测试版 7 项稳定性修复**：
  1. `AISTUDIO_PROXY=direct` 传入 `-proxy ""` 时正确识别直连而非报错；
  2. 单账号签名遇到网络错误时，若有并发流正在传输不再误重启整个 `waa-signer` 进程；
  3. 签名器恢复后自动切回 `rpc.send` 主通道，不再永久滞留 Python 备用连接；
  4. 非流式/假流式取消或超时时同步发送 `rpc.cancel` 释放后端名额；
  5. 请求/响应大小限制统一并前置返回 413，读取任务退出即标记进程终止自动重建；
  6. 流式请求改按“无新数据静默超时”而非整单总时长 15 分钟硬掐断；
  7. **双通道通用**：模型列表后台刷新新增 60 秒最短间隔，解决单个档位失效时频繁重拉。

---

### 2026-12-22 · `v2026.12.22` ~ `v2026.12.22.6`（`6fd4519` ~ `56480f9`）
- **双通道发行与底层架构跃升**（`6fd4519` / `4a9f202` / `88cc8c9`）：
  - **稳定版（SpiderMonkey 152）** 与 **测试版（Firefox 159 / SpiderMonkey 159 uTLS 全托管 `rpc.send` + 长上下文摘要 IPC 减负）** 双通道并轨，接入 GitHub Releases 更新器 v4，支持单套程序原地无缝互切与同标签热更新检测。
  - 修复测试版同账号 `rpc.send` 并发串行，实现真正独立并发。
- **Windows 防假死与传输保活**（`6fd4519` / `14c6389`）：
  - 启动器与 Python 端禁用 Windows 控制台 QuickEdit，日志改为文件优先写盘，根治误点黑框导致整进程假死；重启前自动清理僵死 `8080` 端口防止 `WinError 10048`。
  - 移植 HTTP/2 PING (25s) + TCP `SO_KEEPALIVE` 保活（支持 `AISTUDIO_H2_PING_INTERVAL` / `AISTUDIO_TCP_KEEPALIVE` 配置）；限制连接层断连自动补发耗时阈值（`stale < 30s`、`proxy_changed < 120s`），彻底杜绝 600s -> 1200s 翻倍卡死；假流式改为内部消费上游真流式聚合；代理变更同步重启 `waa-signer`；保留环境变量代理 `mounts`。
- **风控容错与性能大提速**（`6fd4519` / `97e7e61` / `56480f9`）：
  - 高负载 503 识别为扣额度错误禁止自动重试；地区不支持独立隔离（`RegionNotSupportedError`）；解析 Google 429 真实 JSPB 详情；支持动态 `thinkingBudget = -1` 与 `gemini-helium` 长输出标记；修复订阅等级识别。
  - 模型目录升级 SWR 后台刷新 + 启动 1.5s 预热；共享 `SSLContext` 消除 Windows 下 `httpx.AsyncClient` 构造 ~1.3s 阻塞；滚动 Cookie 回写不再误清健康缓存。
- **跨平台、界面与协议修复**（`0b7cca9` / `c7b503e` / `4d29d3c` / `7bd4254` / `a79a689`）：
  - 修复 `/v1/responses` 假流式/抗截断 500 及账号绑定换号重试 `UnboundLocalError`；
  - 实时调用记录新增缓存命中 Token/命中率与精确准备/签名耗时分布；
  - 过滤卸载扩展后的残留目录不再误激活旧浏览器；禁止浏览器自动填充日志筛选框；
  - Unix/Linux/macOS 更新自动重编译 `waa-signer`，补齐 Docker 容器更新保护与 `start.sh --channel`。

---

### 2026-12-18 ~ 2026-12-21（`76c411e` ~ `136fe86`）
- **2026-12-21**：新增 `xhigh` 思考强度支持与完善实时调用记录时间轴及窄屏适配（`136fe86`）；新增 API Key 配置设定模板、按模板批量创建密钥（最多 200 个）与过期时间管理（`28153e3`）。
- **2026-12-19 ~ 20**：新增 OpenAI Responses API（`/v1/responses` 真流式/非流式）与工具数组 Schema 缺失 `items` 自动补全（`7bfaec0`）；补充 `gemini-helium` 每日配额与旗舰分类（`7549ec6`）；统一对话/拉模型/保活 401 防风控续票，扩展升级至 **v2.3.2 / v2.3.3** 修复长时间挂机静默刷新竞态与未同步新 Cookie 问题（`b47eaab`、`c16b331`）。
- **2026-12-18**：新增单 API Key 细粒度权限与限速控制（可用模型、单模型次数、RPM/每日/总次数，限速 429 不触发上游切号，见 `76c411e`）；按最新 PG 每日额度表更新各订阅等级调用次数、Token 限额及 `neon` 付费门槛（`21e00ea`）。

---

### 2026-12-11 ~ 2026-12-17（`5b7ff16` ~ `9192e66`）
- **2026-12-16 ~ 17**：Web 控制台上线「检查更新」弹窗与在线更新热重启（`6174a26`、`adffc43`）；登录态失效时支持在归属浏览器低频静默刷新 PG 标签页（扩展 **v2.3.1**，`af7d589`、`bd3dfe1`）；解耦 401 本地同步与后台标签页续票冷却（`9192e66`）。
- **2026-12-14 ~ 15**：强化代理自动探测握手与账号归属浏览器验证（`f928ddb`）；新增 `Cache Replay` 断线结果缓存重放机制（`5119a21`）；优化多页控制台状态展示（`3454f6b`）。
- **2026-12-11 ~ 13**：真流式移除 gzip 缓冲消除首包卡顿并加固防掉登安全边界（`961f447`）；完善 Docker / Linux / macOS 部署与 `waa-signer/build.sh` 跨平台脚本（`f596f27`）；修复 `max_tokens` 与前端产物哈希缓存、代理自动切换稳定性（`5b7ff16`、`bfb46db`、`c7b81be`）。

---

### 2026-12-02 ~ 2026-12-10（`bdc1978` ~ `696afa6`）
- **2026-12-08 ~ 10**：新增 Firefox 专用同步扩展（`extension-firefox`）与扩展安装指引（`696afa6`）；新增代理异常自动切换机制（`9189b9f`）；上线实验性智能切号与模型专号路由（`e97d1b0`）；内置零依赖更新器 `scripts/updater.py` 与 Cookie 保活防风控策略（`94229e3`、`27670d3`）。
- **2026-12-03 ~ 06**：完成 Windows 完整一键包整合（内置 `waa-signer.exe`、CRLF 批处理修复、桌面快捷方式与开机自启脚本，`df33e5c`、`9dbceec`）；补齐非对话模型、思考强度变体目录、实时调用记录与重试预算机制（`c10d80a`、`1eee663`、`b39c04f`、`5bef58c`）。
- **2026-12-02**：项目建仓并导入完整一键包基础框架（`bdc1978`、`8e14e4e`），修复“真流变假流”问题（`84170b0`）并完善中英文双语 README（`e91b21b`）。
