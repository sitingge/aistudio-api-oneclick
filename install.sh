#!/usr/bin/env bash
# Unified one-command installer and builder for aistudio-api.
# Covers Android (Termux), Linux (x86_64/arm64), macOS (arm64/Intel), and Git Bash/WSL.

set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
cd "$PROJECT_ROOT"

START_AFTER=0
FORCE_DEPS=0
RUN_TESTS=0
KEEP_DEPS=0
PORT="8080"
PROXY_ARG=()

if [ "${AISTUDIO_KEEP_BUILD_DEPS:-0}" = "1" ]; then
  KEEP_DEPS=1
fi

while [ "$#" -gt 0 ]; do
  case "$1" in
    --start)
      START_AFTER=1
      shift
      ;;
    --force-deps|--rebuild)
      FORCE_DEPS=1
      shift
      ;;
    --keep-deps)
      KEEP_DEPS=1
      shift
      ;;
    --test)
      RUN_TESTS=1
      shift
      ;;
    --port)
      if [ "$#" -lt 2 ]; then
        echo "错误: --port 需要参数" >&2
        exit 1
      fi
      PORT="$2"
      shift 2
      ;;
    --proxy)
      if [ "$#" -lt 2 ]; then
        echo "错误: --proxy 需要参数" >&2
        exit 1
      fi
      PROXY_ARG=(--proxy "$2")
      shift 2
      ;;
    -h|--help)
      cat <<'EOF'
用法: bash install.sh [选项]
  --start          安装编译完成后立即启动服务
  --rebuild        强制重新下载依赖并编译本地签名器
  --keep-deps      保留编译期下载的 Go/Zig/SpiderMonkey 缓存（默认编完自动清理以省 1.5~3 GB 空间）
  --test           运行 Go + Python 测试验证
  --port <端口>    配合 --start 使用，指定监听端口 (默认 8080)
  --proxy <URL>    指定下载代理 (如 http://127.0.0.1:7890)
EOF
      exit 0
      ;;
    *)
      echo "未知选项: $1 (使用 --help 查看帮助)" >&2
      exit 1
      ;;
  esac
done

echo ""
echo "=================================================================="
echo "  aistudio-api 全平台一键安装与本地签名引擎构建"
echo "=================================================================="
echo ""

echo "[1/3] 初始化 Python 与依赖环境..."
bash "${PROJECT_ROOT}/scripts/setup-env.sh" ${PROXY_ARG[@]+"${PROXY_ARG[@]}"}

echo ""
echo "[2/3] 构建本地 WAA IPC 签名引擎 (waa-signer)..."
BUILD_ARGS=()
if [ "${#PROXY_ARG[@]}" -gt 0 ]; then
  BUILD_ARGS+=("${PROXY_ARG[@]}")
fi
if [ "$FORCE_DEPS" -eq 1 ]; then
  BUILD_ARGS+=(--force-deps)
fi
DEPS_DIR="${PROJECT_ROOT}/waa-signer/.deps"
BUILD_CACHE_DIR="${DEPS_DIR}/_build_cache"
BUILD_LOCK_FILE="${DEPS_DIR}/.building.lock"
mkdir -p \
  "${BUILD_CACHE_DIR}/go-build" \
  "${BUILD_CACHE_DIR}/gopath" \
  "${BUILD_CACHE_DIR}/gomod" \
  "${BUILD_CACHE_DIR}/gotmp" \
  "${BUILD_CACHE_DIR}/zig-global" \
  "${BUILD_CACHE_DIR}/zig-local"
printf 'project=%s\nts=%s\n' "${PROJECT_ROOT}" "$(date +%s)" > "${DEPS_DIR}/.aistudio_owned_deps"
printf 'pid=%s\nts=%s\n' "$$" "$(date +%s)" > "${BUILD_LOCK_FILE}"
cleanup_build_lock() {
  rm -f "${BUILD_LOCK_FILE}" 2>/dev/null || true
}
trap cleanup_build_lock EXIT

# 强制将本项目编译期 Go/Zig 缓存、模块目录与配置全部隔离在项目私有 waa-signer/.deps/_build_cache，
# 无论用户是否自装了 Go/Zig，均绝不污染、绝不删除用户本机 ~/go、~/.cache、~/Library/Caches 或系统环境。
BUILD_ENV_ARGS=(
  "GOCACHE=${BUILD_CACHE_DIR}/go-build"
  "GOPATH=${BUILD_CACHE_DIR}/gopath"
  "GOMODCACHE=${BUILD_CACHE_DIR}/gomod"
  "GOTMPDIR=${BUILD_CACHE_DIR}/gotmp"
  "GOENV=${BUILD_CACHE_DIR}/goenv"
  "GOTELEMETRY=off"
  "ZIG_GLOBAL_CACHE_DIR=${BUILD_CACHE_DIR}/zig-global"
  "ZIG_LOCAL_CACHE_DIR=${BUILD_CACHE_DIR}/zig-local"
)
env "${BUILD_ENV_ARGS[@]}" bash "${PROJECT_ROOT}/waa-signer/build.sh" ${BUILD_ARGS[@]+"${BUILD_ARGS[@]}"}

# 非 Windows 环境下移除无用的 Windows waa-signer.exe（节省约 50 MB）
if [ -x "${PROJECT_ROOT}/waa-signer/bin/waa-signer" ] && [ -f "${PROJECT_ROOT}/waa-signer/bin/waa-signer.exe" ]; then
  rm -f "${PROJECT_ROOT}/waa-signer/bin/waa-signer.exe" 2>/dev/null || true
fi

if [ "$RUN_TESTS" -eq 1 ]; then
  echo ""
  echo "[验证] 运行 Go 与 Python 测试套件..."
  env "${BUILD_ENV_ARGS[@]}" bash "${PROJECT_ROOT}/waa-signer/build.sh" --test ${PROXY_ARG[@]+"${PROXY_ARG[@]}"}
  uv run --no-sync --with pytest --with pytest-asyncio pytest
fi

rm -f "${BUILD_LOCK_FILE}" 2>/dev/null || true
trap - EXIT

cleanup_owned_build_deps() {
  local deps_dir="$1"
  [ -d "${deps_dir}" ] && [ ! -L "${deps_dir}" ] || return 0
  local entry base kept_any=0
  shopt -s nullglob dotglob
  for entry in "${deps_dir}"/*; do
    base="$(basename "${entry}")"
    [ "${base}" = "." ] || [ "${base}" = ".." ] && continue
    if [ -L "${entry}" ]; then
      kept_any=1
      continue
    fi
    case "${base}" in
      tools|spidermonkey|_build_cache|cache|zig)
        if [ -d "${entry}" ]; then
          find "${entry}" ! -type l -exec chmod u+w {} + 2>/dev/null || true
          rm -rf "${entry}" 2>/dev/null || true
        else
          kept_any=1
        fi
        ;;
      .aistudio_owned_deps|.building.lock|_goproxy_probe.tmp|*.tar.gz|*.tar.xz|*.zip|*.tmp)
        if [ -f "${entry}" ]; then
          chmod u+w "${entry}" 2>/dev/null || true
          rm -f "${entry}" 2>/dev/null || true
        else
          kept_any=1
        fi
        ;;
      *)
        kept_any=1
        ;;
    esac
  done
  shopt -u nullglob dotglob
  if [ "${kept_any}" -eq 0 ]; then
    rmdir "${deps_dir}" 2>/dev/null || true
  fi
}

# 编译自检通过后立即自动清理本项目私有 waa-signer/.deps（白名单逐项清理，绝不跟随符号链接、绝不动用户自有文件与系统环境）
SIGNER_BIN_PATH="${PROJECT_ROOT}/waa-signer/bin/waa-signer"
SIGNER_SIZE=0
if [ -f "${SIGNER_BIN_PATH}" ] && [ ! -L "${SIGNER_BIN_PATH}" ]; then
  SIGNER_SIZE="$(wc -c < "${SIGNER_BIN_PATH}" 2>/dev/null | tr -d '[:space:]' || echo 0)"
fi
if [ "$KEEP_DEPS" -eq 0 ] && [ -x "${SIGNER_BIN_PATH}" ] && [ "${SIGNER_SIZE:-0}" -ge 1024 ] && [ -d "${DEPS_DIR}" ] && [ ! -L "${DEPS_DIR}" ]; then
  echo "[清理] 正在自动清理本项目编译临时工具链与构建缓存 (waa-signer/.deps)..."
  cleanup_owned_build_deps "${DEPS_DIR}"
  if [ -n "${PREFIX:-}" ] && [[ "${PREFIX}" == *"/com.termux"* ]] && command -v pkg >/dev/null 2>&1; then
    pkg clean >/dev/null 2>&1 || true
  fi
fi

echo ""
echo "[3/3] 检查默认配置..."
if [ ! -f "${PROJECT_ROOT}/config.yaml" ] && [ -f "${PROJECT_ROOT}/defaults/config.yaml" ]; then
  cp "${PROJECT_ROOT}/defaults/config.yaml" "${PROJECT_ROOT}/config.yaml"
  chmod 600 "${PROJECT_ROOT}/config.yaml" 2>/dev/null || true
  echo "已初始化默认配置: config.yaml"
fi

echo ""
echo "=================================================================="
echo "  安装与编译全部完成!"
echo "  日常启动命令: bash start.sh"
echo "  访问管理面板: http://localhost:${PORT}"
if [ -n "${PREFIX:-}" ] && [[ "${PREFIX}" == *"/com.termux"* ]]; then
  echo "  [Termux 提示] 下拉通知栏点击 Acquire Wakelock 并关闭电池优化可防止锁屏杀后台。"
fi
echo "=================================================================="
echo ""

if [ "$START_AFTER" -eq 1 ]; then
  exec bash "${PROJECT_ROOT}/start.sh" --port "$PORT"
fi
