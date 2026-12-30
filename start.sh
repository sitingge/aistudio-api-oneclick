#!/usr/bin/env bash
# Unified one-command launcher for aistudio-api (Linux / macOS / Android Termux).

set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
cd "$PROJECT_ROOT"

PORT="${AISTUDIO_PORT:-}"
HOST="${AISTUDIO_HOST:-}"
ACTION="server"
CHANNEL=""
PROXY_ARGS=()

while [ "$#" -gt 0 ]; do
  case "$1" in
    --port)
      if [ "$#" -lt 2 ]; then
        echo "错误: --port 需要参数" >&2
        exit 1
      fi
      PORT="$2"
      shift 2
      ;;
    --host)
      if [ "$#" -lt 2 ]; then
        echo "错误: --host 需要参数" >&2
        exit 1
      fi
      HOST="$2"
      shift 2
      ;;
    --proxy)
      if [ "$#" -lt 2 ]; then
        echo "错误: --proxy 需要参数" >&2
        exit 1
      fi
      PROXY_ARGS=(--proxy "$2")
      export AISTUDIO_PROXY="$2"
      shift 2
      ;;
    --channel)
      if [ "$#" -lt 2 ]; then
        echo "错误: --channel 需要参数" >&2
        exit 1
      fi
      CHANNEL="$2"
      shift 2
      ;;
    --check-update)
      ACTION="check-update"
      shift
      ;;
    --update)
      ACTION="update"
      shift
      ;;
    --menu)
      ACTION="menu"
      shift
      ;;
    -h|--help)
      cat <<'EOF'
用法: bash start.sh [选项]
  --port <端口>          指定监听端口 (默认按 环境变量 > .env > config.yaml server.port > 8080 解析)
  --host <地址>          指定监听地址 (默认按 环境变量 > .env > config.yaml server.host > 0.0.0.0 解析，公网反代推荐 127.0.0.1)
  --proxy <URL>          指定代理地址 (如 http://127.0.0.1:7897)
  --menu                 打开 Linux 引导控制台（支持浏览器检测/安装与纯 VPS 直连续期开关）
  --channel <通道>       配合更新命令指定通道: stable (稳定版) 或 beta (测试版)
  --check-update         检查 GitHub Releases 上游是否有新版本
  --update               拉取并应用上游最新代码（保留 data/ 与 config.yaml；源码变更时自动重编 waa-signer）
EOF
      exit 0
      ;;
    *)
      shift
      ;;
  esac
done

if [ -n "${PREFIX:-}" ] && [[ "${PREFIX}" == *"/com.termux"* ]]; then
  case ":$PATH:" in
    *":${PREFIX}/bin:"*) ;;
    *) export PATH="${PREFIX}/bin:$PATH" ;;
  esac
else
  for d in "${HOME}/.local/bin" "${HOME}/.cargo/bin" "/opt/homebrew/bin" "/usr/local/bin"; do
    if [ -d "$d" ]; then
      case ":$PATH:" in
        *":$d:"*) ;;
        *) export PATH="$d:$PATH" ;;
      esac
    fi
  done
fi

VENV_PY="${PROJECT_ROOT}/.venv/bin/python"
SIGNER_BIN="${PROJECT_ROOT}/waa-signer/bin/waa-signer"

if [ "$ACTION" = "menu" ]; then
  PY_MENU="$VENV_PY"
  if [ ! -x "$PY_MENU" ]; then
    PY_MENU="$(command -v python3 || command -v python || true)"
  fi
  if [ -z "$PY_MENU" ]; then
    echo "[start][错误] 未找到 Python，请先运行 bash install.sh" >&2
    exit 1
  fi
  exec "$PY_MENU" "${PROJECT_ROOT}/scripts/linux_console.py"
fi

if [ "$ACTION" = "check-update" ] || [ "$ACTION" = "update" ]; then
  PY_BIN="$VENV_PY"
  if [ ! -x "$PY_BIN" ]; then
    PY_BIN="$(command -v python3 || command -v python || true)"
  fi
  if [ -z "$PY_BIN" ]; then
    echo "[start][错误] 未找到 Python，请先运行 bash install.sh" >&2
    exit 1
  fi
  if [ "$ACTION" = "check-update" ]; then
    if [ -n "$CHANNEL" ]; then
      exec "$PY_BIN" "${PROJECT_ROOT}/scripts/updater.py" check --root "${PROJECT_ROOT}" --channel "$CHANNEL"
    else
      exec "$PY_BIN" "${PROJECT_ROOT}/scripts/updater.py" check --root "${PROJECT_ROOT}"
    fi
  else
    rc=0
    if [ -n "$CHANNEL" ]; then
      "$PY_BIN" "${PROJECT_ROOT}/scripts/updater.py" apply --root "${PROJECT_ROOT}" --channel "$CHANNEL" || rc=$?
    else
      "$PY_BIN" "${PROJECT_ROOT}/scripts/updater.py" apply --root "${PROJECT_ROOT}" || rc=$?
    fi
    chmod +x "${PROJECT_ROOT}/install.sh" "${PROJECT_ROOT}/start.sh" "${PROJECT_ROOT}/waa-signer/build.sh" 2>/dev/null || true
    exit "$rc"
  fi
fi

# Auto-heal: if virtual env or local IPC signer is missing/non-executable, run install.sh first
if [ ! -x "$VENV_PY" ] || [ ! -x "$SIGNER_BIN" ]; then
  echo "[start] 检测到尚未完成初始化或缺少本地签名器，正在自动执行安装..."
  bash "${PROJECT_ROOT}/install.sh" ${PROXY_ARGS[@]+"${PROXY_ARGS[@]}"}
fi

if [ ! -f "${PROJECT_ROOT}/config.yaml" ] && [ -f "${PROJECT_ROOT}/defaults/config.yaml" ]; then
  cp "${PROJECT_ROOT}/defaults/config.yaml" "${PROJECT_ROOT}/config.yaml"
  chmod 600 "${PROJECT_ROOT}/config.yaml" 2>/dev/null || true
  echo "[start] 已初始化默认配置: config.yaml"
fi

# 仅在命令行或环境变量显式指定时才透传 --host / --port；
# 未显式指定时交由程序按「环境变量 > .env > config.yaml > 默认值」顺序自行解析，避免覆盖 .env 中的配置。
SERVER_ARGS=()
if [ -n "$HOST" ]; then
  SERVER_ARGS+=(--host "$HOST")
fi
if [ -n "$PORT" ]; then
  SERVER_ARGS+=(--port "$PORT")
fi

DISPLAY_HOST="$HOST"
DISPLAY_PORT="$PORT"
if [ -z "$DISPLAY_HOST" ] || [ -z "$DISPLAY_PORT" ]; then
  PY_CFG="$VENV_PY"
  if [ ! -x "$PY_CFG" ]; then
    PY_CFG="$(command -v python3 || command -v python || true)"
  fi
  if [ -n "$PY_CFG" ]; then
    PARSED_LISTEN="$(PYTHONPATH="${PROJECT_ROOT}/src${PYTHONPATH:+:$PYTHONPATH}" "$PY_CFG" - <<'PYEOF' 2>/dev/null || true
try:
    from aistudio_api.config import resolve_server_host, resolve_server_port
    print(f"{resolve_server_port()}|{resolve_server_host()}")
except Exception:
    pass
PYEOF
)"
    CFG_PORT="${PARSED_LISTEN%%|*}"
    CFG_HOST="${PARSED_LISTEN#*|}"
    if [ -z "$DISPLAY_PORT" ] && [ -n "$CFG_PORT" ]; then DISPLAY_PORT="$CFG_PORT"; fi
    if [ -z "$DISPLAY_HOST" ] && [ -n "$CFG_HOST" ]; then DISPLAY_HOST="$CFG_HOST"; fi
  fi
fi

DISPLAY_PORT="${DISPLAY_PORT:-8080}"
DISPLAY_HOST="${DISPLAY_HOST:-0.0.0.0}"

echo "[start] 正在启动 aistudio-api (监听: ${DISPLAY_HOST}:${DISPLAY_PORT}, 管理面板: http://localhost:${DISPLAY_PORT})..."
if [ -x "$VENV_PY" ]; then
  exec "$VENV_PY" main.py server ${SERVER_ARGS[@]+"${SERVER_ARGS[@]}"}
fi
exec uv run --no-sync python main.py server ${SERVER_ARGS[@]+"${SERVER_ARGS[@]}"}
