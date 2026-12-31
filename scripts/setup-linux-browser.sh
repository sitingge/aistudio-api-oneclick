#!/usr/bin/env bash
# Setup a lightweight virtual desktop (Xvfb + openbox + x11vnc + noVNC) on a
# headless Linux VPS (Debian / Ubuntu) so you can run a real Chrome / Chromium /
# Firefox browser with the AI Studio PG Cookie sync extension.
#
# Security defaults:
#   - x11vnc listens ONLY on 127.0.0.1 (-localhost)
#   - noVNC (websockify) listens ONLY on 127.0.0.1:6080
#   - Access the desktop via SSH port forwarding:
#       ssh -L 6080:127.0.0.1:6080 user@your-vps-ip
#     then open http://127.0.0.1:6080/vnc.html in your local browser.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

BROWSER="chromium"
CUSTOM_BROWSER_BIN=""
DISPLAY_NUM=":99"
GEOMETRY="1280x800x24"
VNC_PORT="5900"
NOVNC_PORT="6080"
WORKDIR="${HOME}/aistudio-linux-desktop"
SKIP_INSTALL=0
DRY_RUN=0
INSTALL_CJK=1
PG_URL="https://aistudio.google.com/prompts/new_chat"
START_URL=""

log()  { printf '[linux-browser] %s\n' "$*"; }
warn() { printf '[linux-browser][警告] %s\n' "$*" >&2; }
die()  { printf '[linux-browser][错误] %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'EOF'
用法: bash scripts/setup-linux-browser.sh [选项]

在无桌面环境的 Linux VPS（Debian / Ubuntu）上部署轻量虚拟桌面 + 真实浏览器，
用于加载本项目的 Google PG Cookie 同步扩展。

选项:
  --browser <类型>      浏览器类型: chromium | chrome | firefox（默认: chromium）
  --browser-bin <路径>  复用已安装的浏览器可执行文件（如 /opt/aistudio-browser/chrome/chrome）
  --start-url <URL>     虚拟桌面浏览器启动时额外打开的页面（如 http://127.0.0.1:8080/）
  --display <编号>      Xvfb 显示编号（默认: :99）
  --geometry <分辨率>   虚拟屏幕分辨率（默认: 1280x800x24）
  --vnc-port <端口>     本地 x11vnc 端口（仅绑定 127.0.0.1，默认: 5900）
  --port <端口>         本地 noVNC Web 端口（仅绑定 127.0.0.1，默认: 6080）
  --workdir <目录>      生成的启停脚本与浏览器配置目录（默认: ~/aistudio-linux-desktop）
  --project-root <目录> aistudio-api 项目根目录（默认: 脚本所在仓库根目录）
  --no-cjk              跳过中文字体安装（节省约 300MB 磁盘）
  --skip-install        跳过 apt/下载安装，仅生成启停脚本（适用于已装好依赖的机器）
  --dry-run             仅打印将执行的操作与生成路径，不做任何实际安装或写入
  -h, --help            显示此帮助

安全提示:
  默认仅监听 127.0.0.1，不会把 VNC/noVNC 直接暴露给公网。
  请在你自己电脑上通过 SSH 隧道访问：
    ssh -L 6080:127.0.0.1:6080 <你的用户名>@<VPS_IP>
  然后浏览器打开：http://127.0.0.1:6080/vnc.html
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --browser)
      [ "$#" -ge 2 ] || die "--browser 需要参数"
      BROWSER="$(printf '%s' "$2" | tr '[:upper:]' '[:lower:]')"
      shift 2
      ;;
    --browser-bin)
      [ "$#" -ge 2 ] || die "--browser-bin 需要参数"
      CUSTOM_BROWSER_BIN="$2"
      shift 2
      ;;
    --start-url)
      [ "$#" -ge 2 ] || die "--start-url 需要参数"
      START_URL="$2"
      shift 2
      ;;
    --display)
      [ "$#" -ge 2 ] || die "--display 需要参数"
      DISPLAY_NUM="$2"
      shift 2
      ;;
    --geometry)
      [ "$#" -ge 2 ] || die "--geometry 需要参数"
      GEOMETRY="$2"
      shift 2
      ;;
    --vnc-port)
      [ "$#" -ge 2 ] || die "--vnc-port 需要参数"
      VNC_PORT="$2"
      shift 2
      ;;
    --port)
      [ "$#" -ge 2 ] || die "--port 需要参数"
      NOVNC_PORT="$2"
      shift 2
      ;;
    --workdir)
      [ "$#" -ge 2 ] || die "--workdir 需要参数"
      WORKDIR="$2"
      shift 2
      ;;
    --project-root)
      [ "$#" -ge 2 ] || die "--project-root 需要参数"
      PROJECT_ROOT="$2"
      shift 2
      ;;
    --no-cjk)
      INSTALL_CJK=0
      shift
      ;;
    --skip-install)
      SKIP_INSTALL=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "未知选项: $1（使用 --help 查看用法）"
      ;;
  esac
done

case "$BROWSER" in
  chromium|chrome|firefox) ;;
  *) die "不支持的浏览器类型: ${BROWSER}（可选: chromium | chrome | firefox）" ;;
esac

if ! [[ "$VNC_PORT" =~ ^[0-9]+$ ]] || [ "$VNC_PORT" -lt 1 ] || [ "$VNC_PORT" -gt 65535 ]; then
  die "无效的 --vnc-port: ${VNC_PORT}"
fi
if ! [[ "$NOVNC_PORT" =~ ^[0-9]+$ ]] || [ "$NOVNC_PORT" -lt 1 ] || [ "$NOVNC_PORT" -gt 65535 ]; then
  die "无效的 --port: ${NOVNC_PORT}"
fi
if ! [[ "$DISPLAY_NUM" =~ ^:[0-9]+$ ]]; then
  die "无效的 --display: ${DISPLAY_NUM}（示例: :99）"
fi
if ! [[ "$GEOMETRY" =~ ^[0-9]+x[0-9]+x(8|15|16|24|32)$ ]]; then
  die "无效的 --geometry: ${GEOMETRY}（示例: 1280x800x24）"
fi

is_ubuntu_snap_stub() {
  local bin_path
  bin_path="$(command -v "$1" 2>/dev/null || true)"
  [ -n "$bin_path" ] || return 1
  if head -n 5 "$bin_path" 2>/dev/null | grep -qi "snap"; then
    return 0
  fi
  return 1
}

find_browser_bin() {
  if [ -n "$CUSTOM_BROWSER_BIN" ] && [ -x "$CUSTOM_BROWSER_BIN" ]; then
    printf '%s' "$CUSTOM_BROWSER_BIN"
    return 0
  fi
  case "$BROWSER" in
    chrome)
      for p in "/opt/aistudio-browser/chrome/chrome" "/opt/aistudio-browser/chrome/google-chrome"; do
        if [ -x "$p" ]; then printf '%s' "$p"; return 0; fi
      done
      for name in google-chrome google-chrome-stable; do
        if command -v "$name" >/dev/null 2>&1; then
          command -v "$name"
          return 0
        fi
      done
      ;;
    chromium)
      for p in "/opt/aistudio-browser/chrome/chrome" "/opt/aistudio-browser/chrome/google-chrome"; do
        if [ -x "$p" ]; then printf '%s' "$p"; return 0; fi
      done
      for name in chromium chromium-browser google-chrome google-chrome-stable; do
        if command -v "$name" >/dev/null 2>&1; then
          if [ "$name" = "chromium-browser" ] && is_ubuntu_snap_stub "$name"; then
            continue
          fi
          command -v "$name"
          return 0
        fi
      done
      ;;
    firefox)
      for p in "/opt/aistudio-browser/firefox/firefox" "/opt/firefox/firefox"; do
        if [ -x "$p" ]; then printf '%s' "$p"; return 0; fi
      done
      for name in firefox-esr firefox; do
        if command -v "$name" >/dev/null 2>&1; then
          if [ "$name" = "firefox" ] && is_ubuntu_snap_stub "$name"; then
            continue
          fi
          command -v "$name"
          return 0
        fi
      done
      ;;
  esac
  return 1
}

run_as_root() {
  if [ "$(id -u)" -eq 0 ]; then
    "$@"
  elif command -v sudo >/dev/null 2>&1; then
    sudo "$@"
  else
    die "需要 root 或 sudo 权限来执行: $*"
  fi
}

install_packages() {
  if ! command -v apt-get >/dev/null 2>&1; then
    die "当前自动安装仅支持 Debian / Ubuntu (apt-get)。其他发行版请手动安装 xvfb openbox x11vnc novnc websockify dbus-x11 及浏览器，然后加 --skip-install 运行本脚本。"
  fi

  local base_pkgs=(xvfb openbox x11vnc novnc websockify dbus-x11 ca-certificates curl xterm)
  log "更新 apt 索引并安装虚拟桌面依赖: ${base_pkgs[*]}"
  run_as_root apt-get update
  if [ "$INSTALL_CJK" -eq 1 ]; then
    # 优先使用轻量中文字体 fonts-wqy-zenhei（~17 MB），比 fonts-noto-cjk（~300 MB）节省约 280 MB 空间
    if apt-cache show fonts-wqy-zenhei >/dev/null 2>&1; then
      base_pkgs+=(fonts-wqy-zenhei)
    else
      base_pkgs+=(fonts-noto-cjk)
    fi
  fi
  run_as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${base_pkgs[@]}"

  local existing_bin=""
  existing_bin="$(find_browser_bin || true)"
  if [ -n "$existing_bin" ]; then
    log "已检测到可用浏览器: ${existing_bin}"
    run_as_root apt-get clean >/dev/null 2>&1 || true
    run_as_root rm -rf /var/lib/apt/lists/* >/dev/null 2>&1 || true
    return 0
  fi

  local arch
  arch="$(uname -m)"
  case "$BROWSER" in
    chrome)
      if [ "$arch" != "x86_64" ]; then
        warn "Google Chrome 官方 .deb 仅支持 x86_64，当前架构为 ${arch}，尝试改用 Chromium"
        BROWSER="chromium"
        run_as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends chromium || \
          die "安装 chromium 失败，请手动安装浏览器后使用 --skip-install"
      else
        local deb_tmp
        deb_tmp="$(mktemp /tmp/google-chrome-XXXXXX.deb)"
        log "下载 Google Chrome 官方稳定版 .deb..."
        curl -fsSL --retry 2 --connect-timeout 15 --max-time 300 \
          "https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb" -o "$deb_tmp"
        run_as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y "$deb_tmp"
        rm -f "$deb_tmp"
      fi
      ;;
    chromium)
      if apt-cache show chromium >/dev/null 2>&1; then
        local candidate
        candidate="$(apt-cache policy chromium 2>/dev/null | awk '/Candidate:/ && !f {print $2; f=1}')"
        if [ -n "$candidate" ] && [ "$candidate" != "(none)" ]; then
          run_as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends chromium
        fi
      fi
      if [ -z "$(find_browser_bin || true)" ]; then
        if [ "$arch" = "x86_64" ]; then
          warn "当前系统未提供原生 chromium .deb 包（Ubuntu 常见为 snap 空壳），改为安装 Google Chrome 官方 .deb"
          local deb_tmp
          deb_tmp="$(mktemp /tmp/google-chrome-XXXXXX.deb)"
          curl -fsSL --retry 2 --connect-timeout 15 --max-time 300 \
            "https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb" -o "$deb_tmp"
          run_as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y "$deb_tmp"
          rm -f "$deb_tmp"
        else
          die "未能安装原生 Chromium（${arch}）。建议改用 --browser firefox 或手动安装 Flatpak/原生浏览器后加 --skip-install。"
        fi
      fi
      ;;
    firefox)
      if apt-cache show firefox-esr >/dev/null 2>&1; then
        local ff_cand
        ff_cand="$(apt-cache policy firefox-esr 2>/dev/null | awk '/Candidate:/ && !f {print $2; f=1}')"
        if [ -n "$ff_cand" ] && [ "$ff_cand" != "(none)" ] && ! printf '%s' "$ff_cand" | grep -qi "snap"; then
          run_as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends firefox-esr
        fi
      fi
      if [ -z "$(find_browser_bin || true)" ] && apt-cache show firefox >/dev/null 2>&1; then
        local ff_cand2
        ff_cand2="$(apt-cache policy firefox 2>/dev/null | awk '/Candidate:/ && !f {print $2; f=1}')"
        if [ -n "$ff_cand2" ] && [ "$ff_cand2" != "(none)" ] && ! printf '%s' "$ff_cand2" | grep -qi "snap"; then
          run_as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends firefox
        fi
      fi
      if [ -z "$(find_browser_bin || true)" ]; then
        local ff_os=""
        if [ "$arch" = "x86_64" ]; then
          ff_os="linux64"
        elif [ "$arch" = "aarch64" ]; then
          ff_os="linux64-aarch64"
        fi
        if [ -n "$ff_os" ]; then
          warn "当前系统未提供非 snap 版 Firefox apt 包，改为下载 Mozilla 官方独立版 (${ff_os})..."
          run_as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
            bzip2 xz-utils libgtk-3-0 libdbus-glib-1-2 libxt6 libasound2t64 || \
          run_as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
            bzip2 xz-utils libgtk-3-0 libdbus-glib-1-2 libxt6 libasound2 || true
          local ff_tmp
          ff_tmp="$(mktemp /tmp/firefox-XXXXXX.tar)"
          curl -fsSL --retry 2 --connect-timeout 15 --max-time 300 \
            "https://download.mozilla.org/?product=firefox-latest-ssl&os=${ff_os}&lang=en-US" -o "$ff_tmp"
          run_as_root rm -rf /opt/firefox
          run_as_root mkdir -p /opt/firefox
          run_as_root tar -xf "$ff_tmp" --strip-components=1 -C /opt/firefox
          rm -f "$ff_tmp"
          run_as_root ln -sf /opt/firefox/firefox /usr/local/bin/firefox
        fi
      fi
      if [ -z "$(find_browser_bin || true)" ]; then
        die "未能安装非 snap 版 Firefox。可添加 Mozilla APT 源或手动解压 Firefox 后加 --skip-install。"
      fi
      ;;
  esac
  # 安装完成后自动清理 apt 软件包缓存与索引，节省约 150~300 MB 磁盘空间
  run_as_root apt-get clean >/dev/null 2>&1 || true
  run_as_root rm -rf /var/lib/apt/lists/* >/dev/null 2>&1 || true
}

if [ "$DRY_RUN" -eq 1 ]; then
  log "[dry-run] 浏览器: ${BROWSER}"
  log "[dry-run] 虚拟显示: ${DISPLAY_NUM} (${GEOMETRY})"
  log "[dry-run] x11vnc: 127.0.0.1:${VNC_PORT}"
  log "[dry-run] noVNC:  127.0.0.1:${NOVNC_PORT}"
  log "[dry-run] 工作目录: ${WORKDIR}"
  log "[dry-run] 项目目录: ${PROJECT_ROOT}"
  log "[dry-run] 跳过安装: ${SKIP_INSTALL}"
  log "[dry-run] 当前检测浏览器: $(find_browser_bin || echo '未安装')"
  exit 0
fi

if [ "$SKIP_INSTALL" -eq 0 ]; then
  install_packages
fi

BROWSER_BIN="$(find_browser_bin || true)"
if [ -z "$BROWSER_BIN" ] && [ "$SKIP_INSTALL" -eq 0 ]; then
  die "安装后仍未找到可用浏览器可执行文件，请检查上面的日志。"
fi

EXT_DIR="${PROJECT_ROOT}/extension"
if [ "$BROWSER" = "firefox" ]; then
  EXT_DIR="${PROJECT_ROOT}/extension-firefox"
fi

mkdir -p "${WORKDIR}/pids" "${WORKDIR}/logs" "${WORKDIR}/profile"
chmod 700 "${WORKDIR}" "${WORKDIR}/profile"

# Save runtime config cleanly (shell-quoted)
{
  printf 'BROWSER=%q\n' "$BROWSER"
  printf 'BROWSER_BIN=%q\n' "$BROWSER_BIN"
  printf 'DISPLAY_NUM=%q\n' "$DISPLAY_NUM"
  printf 'GEOMETRY=%q\n' "$GEOMETRY"
  printf 'VNC_PORT=%q\n' "$VNC_PORT"
  printf 'NOVNC_PORT=%q\n' "$NOVNC_PORT"
  printf 'PROJECT_ROOT=%q\n' "$PROJECT_ROOT"
  printf 'EXT_DIR=%q\n' "$EXT_DIR"
  printf 'PG_URL=%q\n' "$PG_URL"
  printf 'START_URL=%q\n' "$START_URL"
  printf 'WORKDIR=%q\n' "$WORKDIR"
} > "${WORKDIR}/env.sh"
chmod 600 "${WORKDIR}/env.sh"

cat > "${WORKDIR}/start-desktop.sh" <<'START_EOF'
#!/usr/bin/env bash
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# shellcheck source=/dev/null
source "${HERE}/env.sh"

mkdir -p "${HERE}/pids" "${HERE}/logs" "${HERE}/profile" "${HERE}/runtime"
chmod 700 "${HERE}/runtime"

# 启动前自动清理浏览器一次性缓存（保留 Cookies / Login Data / Extensions 登录态）并防止日志无限膨胀
for cache_rel in \
  "Default/Cache" "Default/Code Cache" "Default/GPUCache" \
  "Default/DawnCache" "Default/DawnGraphiteCache" "Default/DawnWebGPUCache" \
  "Default/Service Worker/CacheStorage" "Default/Service Worker/ScriptCache" \
  "GrShaderCache" "ShaderCache" "GraphiteDawnCache" "BrowserMetrics" "Crashpad" "cache2" "startupCache"; do
  if [ -d "${HERE}/profile/${cache_rel}" ]; then
    rm -rf "${HERE}/profile/${cache_rel}" 2>/dev/null || true
  fi
done
for lf in "${HERE}/logs/"*.log; do
  [ -f "$lf" ] || continue
  lsz="$(wc -c < "$lf" 2>/dev/null || echo 0)"
  if [ "${lsz:-0}" -gt 5242880 ]; then
    tail -c 262144 "$lf" > "${lf}.tmp" 2>/dev/null && mv -f "${lf}.tmp" "$lf" 2>/dev/null || true
  fi
done

is_running() {
  local pf="${HERE}/pids/$1.pid"
  [ -f "$pf" ] || return 1
  local pid
  pid="$(cat "$pf" 2>/dev/null || true)"
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}

start_proc() {
  local name="$1"
  shift
  if is_running "$name"; then
    echo "[desktop] ${name} 已在运行 (PID $(cat "${HERE}/pids/${name}.pid"))"
    return 0
  fi
  if command -v setsid >/dev/null 2>&1; then
    setsid nohup "$@" </dev/null > "${HERE}/logs/${name}.log" 2>&1 &
  else
    nohup "$@" </dev/null > "${HERE}/logs/${name}.log" 2>&1 &
  fi
  echo $! > "${HERE}/pids/${name}.pid"
  sleep 0.8
  if ! is_running "$name"; then
    echo "[desktop][错误] ${name} 启动失败，请查看 ${HERE}/logs/${name}.log" >&2
    exit 1
  fi
  echo "[desktop] 已启动 ${name} (PID $(cat "${HERE}/pids/${name}.pid"))"
}

export DISPLAY="${DISPLAY_NUM}"
export XDG_RUNTIME_DIR="${HERE}/runtime"

command -v Xvfb >/dev/null 2>&1 || { echo "[desktop][错误] 缺少 Xvfb" >&2; exit 1; }
command -v openbox >/dev/null 2>&1 || { echo "[desktop][错误] 缺少 openbox" >&2; exit 1; }
command -v x11vnc >/dev/null 2>&1 || { echo "[desktop][错误] 缺少 x11vnc" >&2; exit 1; }
command -v websockify >/dev/null 2>&1 || { echo "[desktop][错误] 缺少 websockify" >&2; exit 1; }

NOVNC_WEB="/usr/share/novnc"
if [ ! -d "$NOVNC_WEB" ]; then
  echo "[desktop][错误] 未找到 noVNC 静态目录: ${NOVNC_WEB}" >&2
  exit 1
fi

start_proc xvfb Xvfb "${DISPLAY_NUM}" -screen 0 "${GEOMETRY}" -nolisten tcp -ac
start_proc openbox dbus-run-session openbox
start_proc x11vnc x11vnc -display "${DISPLAY_NUM}" -localhost -rfbport "${VNC_PORT}" -forever -shared -nopw -noshm
start_proc novnc websockify --web="${NOVNC_WEB}" "127.0.0.1:${NOVNC_PORT}" "127.0.0.1:${VNC_PORT}"

BIN="${BROWSER_BIN}"
if [ -z "$BIN" ] || [ ! -x "$BIN" ]; then
  case "$BROWSER" in
    firefox) BIN="$(command -v firefox-esr || command -v firefox || true)" ;;
    chrome) BIN="$(command -v google-chrome || command -v google-chrome-stable || true)" ;;
    *) BIN="$(command -v chromium || command -v google-chrome || command -v google-chrome-stable || true)" ;;
  esac
fi

if [ -z "$BIN" ]; then
  echo "[desktop][警告] 未找到浏览器可执行文件，虚拟桌面已启动，请安装浏览器后重启。" >&2
else
  if [ "$BROWSER" = "firefox" ]; then
    FF_URLS=("${PG_URL}")
    if [ -n "${START_URL:-}" ]; then FF_URLS+=("${START_URL}"); fi
    start_proc browser "$BIN" -profile "${HERE}/profile" "${FF_URLS[@]}"
  else
    CHROME_ARGS=(
      "--user-data-dir=${HERE}/profile"
      "--no-first-run"
      "--no-default-browser-check"
      "--disable-dev-shm-usage"
      "--disable-gpu"
      "--disable-gpu-sandbox"
      "--disk-cache-size=33554432"
      "--media-cache-size=16777216"
      "--disable-crash-reporter"
      "--disable-breakpad"
      "--disable-component-update"
    )
    if [ "$(id -u)" -eq 0 ]; then
      CHROME_ARGS+=("--no-sandbox")
    fi
    CHROME_URLS=("${PG_URL}")
    if [ -n "${START_URL:-}" ]; then CHROME_URLS+=("${START_URL}"); fi
    start_proc browser "$BIN" "${CHROME_ARGS[@]}" "${CHROME_URLS[@]}"
  fi
fi

echo ""
echo "=================================================================="
echo "  虚拟桌面已就绪（仅监听 VPS 本机 127.0.0.1:${NOVNC_PORT}）"
echo "  请在你自己电脑终端执行 SSH 端口转发："
echo "    ssh -L ${NOVNC_PORT}:127.0.0.1:${NOVNC_PORT} <用户名>@<VPS_IP>"
echo "  然后本地浏览器访问："
echo "    http://127.0.0.1:${NOVNC_PORT}/vnc.html"
echo ""
echo "  首次加载扩展目录："
echo "    ${EXT_DIR}"
if [ "$BROWSER" = "firefox" ]; then
  echo "    Firefox: 地址栏打开 about:debugging -> 此 Firefox -> 临时载入附加组件"
  echo "             选择 ${EXT_DIR}/manifest.json（或安装签名/打包的 .xpi）"
else
  echo "    Chrome/Chromium: 地址栏打开 chrome://extensions -> 开启开发者模式"
  echo "                     -> 加载已解压的扩展程序 -> 选择 ${EXT_DIR}"
fi
echo "=================================================================="
START_EOF
chmod +x "${WORKDIR}/start-desktop.sh"

cat > "${WORKDIR}/stop-desktop.sh" <<'STOP_EOF'
#!/usr/bin/env bash
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
for name in browser novnc x11vnc openbox xvfb; do
  pf="${HERE}/pids/${name}.pid"
  if [ -f "$pf" ]; then
    pid="$(cat "$pf" 2>/dev/null || true)"
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      kill -TERM -- "-${pid}" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
      for _ in 1 2 3 4 5; do
        kill -0 "$pid" 2>/dev/null || break
        sleep 0.3
      done
      if kill -0 "$pid" 2>/dev/null; then
        kill -KILL -- "-${pid}" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
      fi
      echo "[desktop] 已停止 ${name} (PID ${pid})"
    fi
    rm -f "$pf"
  fi
done
STOP_EOF
chmod +x "${WORKDIR}/stop-desktop.sh"

cat > "${WORKDIR}/status-desktop.sh" <<'STATUS_EOF'
#!/usr/bin/env bash
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
for name in xvfb openbox x11vnc novnc browser; do
  pf="${HERE}/pids/${name}.pid"
  if [ -f "$pf" ]; then
    pid="$(cat "$pf" 2>/dev/null || true)"
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      echo "${name}: 运行中 (PID ${pid})"
      continue
    fi
  fi
  echo "${name}: 未运行"
done
STATUS_EOF
chmod +x "${WORKDIR}/status-desktop.sh"

log "部署脚本已生成在: ${WORKDIR}"
log "  启动虚拟桌面与浏览器: bash ${WORKDIR}/start-desktop.sh"
log "  查看状态:             bash ${WORKDIR}/status-desktop.sh"
log "  停止虚拟桌面:         bash ${WORKDIR}/stop-desktop.sh"
