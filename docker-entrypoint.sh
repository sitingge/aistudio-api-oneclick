#!/bin/sh
set -e

DATA_DIR="${AISTUDIO_DATA_DIR:-/app/data}"
CONFIG_FILE="${AISTUDIO_CONFIG_FILE:-${DATA_DIR}/config.yaml}"
TEMPLATE_FILE="/app/defaults/config.yaml"
FALLBACK_TEMPLATE="/app/config.yaml"
RESTART_EXIT_CODE="${AISTUDIO_RESTART_EXIT_CODE:-42}"

mkdir -p "${DATA_DIR}/accounts" "${DATA_DIR}/waa_workers"

if [ -d "$CONFIG_FILE" ]; then
    echo "[entrypoint][错误] $CONFIG_FILE 是一个目录而不是文件（通常是宿主机不存在 config.yaml 时直接挂载单文件导致）。请改为仅挂载 - ./data:/app/data 后重试。" >&2
    exit 1
fi

if [ ! -f "$CONFIG_FILE" ]; then
    if [ -f "$TEMPLATE_FILE" ]; then
        mkdir -p "$(dirname "$CONFIG_FILE")"
        cp "$TEMPLATE_FILE" "$CONFIG_FILE"
        echo "[entrypoint] Initialized default config.yaml at $CONFIG_FILE from $TEMPLATE_FILE"
    elif [ -f "$FALLBACK_TEMPLATE" ]; then
        mkdir -p "$(dirname "$CONFIG_FILE")"
        cp "$FALLBACK_TEMPLATE" "$CONFIG_FILE"
        echo "[entrypoint] Initialized default config.yaml at $CONFIG_FILE from $FALLBACK_TEMPLATE"
    fi
fi

# 仅对主网关服务开启轻量守护循环（支持 Web 后台热更新后以 exit 42 原地拉起新版，不掉线）；
# 若外部覆盖了非服务命令（如 sh / bash / pytest），直接 exec 保持原生行为。
IS_SERVER_CMD=0
case "$*" in
    *"main.py server"*|*"aistudio_api"*) IS_SERVER_CMD=1 ;;
esac

if [ "$IS_SERVER_CMD" != "1" ]; then
    exec "$@"
fi

export AISTUDIO_DOCKER_SUPERVISED=1
export AISTUDIO_RESTART_EXIT_CODE="$RESTART_EXIT_CODE"

STOP_REQUESTED=0
CHILD_PID=""

forward_signal() {
    STOP_REQUESTED=1
    if [ -n "$CHILD_PID" ]; then
        kill -TERM "$CHILD_PID" 2>/dev/null || true
    fi
}

trap forward_signal TERM INT QUIT

while :; do
    if [ "$STOP_REQUESTED" = "1" ]; then
        exit 0
    fi
    "$@" &
    CHILD_PID=$!
    set +e
    while :; do
        wait "$CHILD_PID"
        RC=$?
        if [ "$STOP_REQUESTED" != "1" ]; then
            break
        fi
        # 收到停止信号后 POSIX wait 会立即被 trap 打断并返回 128+signum；
        # 必须持续等待子进程真正完成优雅收尾并退出，不能让 PID 1 提前退场导致网关被强杀。
        if ! kill -0 "$CHILD_PID" 2>/dev/null; then
            break
        fi
    done
    # 若子进程在两次 wait 之间刚结束，再 wait 一次回收退出码（已回收则忽略 127）
    if [ "$STOP_REQUESTED" = "1" ] && [ "$RC" -gt 128 ]; then
        wait "$CHILD_PID" 2>/dev/null
        WAIT_RC=$?
        if [ "$WAIT_RC" != "127" ]; then
            RC=$WAIT_RC
        fi
    fi
    set -e
    CHILD_PID=""

    if [ "$STOP_REQUESTED" = "1" ]; then
        exit "$RC"
    fi

    if [ "$RC" = "$RESTART_EXIT_CODE" ]; then
        echo "[entrypoint] 收到在线更新/配置变更重启信号 (exit ${RC})，1 秒后原地重启新版服务..."
        sleep 1
        continue
    fi

    exit "$RC"
done
