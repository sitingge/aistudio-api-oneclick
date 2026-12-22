#!/usr/bin/env bash
# Unified one-command launcher for aistudio-api (Linux / macOS / Android Termux).

set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
cd "$PROJECT_ROOT"

PORT="${AISTUDIO_PORT:-8080}"
ACTION="server"
CHANNEL=""
PROXY_ARGS=()

while [ "$#" -gt 0 ]; do
  case "$1" in
    --port)
      PORT="$2"
      shift 2
      ;;
    --proxy)
      PROXY_ARGS=(--proxy "$2")
      export AISTUDIO_PROXY="$2"
      shift 2
      ;;
    --channel)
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
    -h|--help)
      cat <<'EOF'
用法: bash start.sh [选项]
  --port <端口>          指定监听端口 (默认 8080，也可通过 AISTUDIO_PORT 设置)
  --proxy <URL>          指定代理地址 (如 http://127.0.0.1:7897)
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
  bash "${PROJECT_ROOT}/install.sh" "${PROXY_ARGS[@]}"
fi

if [ ! -f "${PROJECT_ROOT}/config.yaml" ] && [ -f "${PROJECT_ROOT}/defaults/config.yaml" ]; then
  cp "${PROJECT_ROOT}/defaults/config.yaml" "${PROJECT_ROOT}/config.yaml"
  echo "[start] 已初始化默认配置: config.yaml"
fi

echo "[start] 正在启动 aistudio-api (端口: ${PORT}, 管理面板: http://localhost:${PORT})..."
if [ -x "$VENV_PY" ]; then
  exec "$VENV_PY" main.py server --port "${PORT}"
fi
exec uv run --no-sync python main.py server --port "${PORT}"
