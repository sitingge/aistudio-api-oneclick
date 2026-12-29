#!/bin/sh
set -e

DATA_DIR="${AISTUDIO_DATA_DIR:-/app/data}"
CONFIG_FILE="${AISTUDIO_CONFIG_FILE:-${DATA_DIR}/config.yaml}"
TEMPLATE_FILE="/app/defaults/config.yaml"
RESTART_EXIT_CODE="${AISTUDIO_RESTART_EXIT_CODE:-42}"
MAX_RAPID_RESTARTS="${AISTUDIO_MAX_RAPID_RESTARTS:-5}"
RAPID_WINDOW_SECS="${AISTUDIO_RAPID_RESTART_WINDOW:-15}"
RUN_USER="${AISTUDIO_RUN_USER:-aistudio}"

# 若以 root 启动，先准备持久化目录、初始化默认配置并修正挂载卷权限，再降权至非特权用户运行
if [ "$(id -u)" = "0" ]; then
    mkdir -p "${DATA_DIR}/accounts" "${DATA_DIR}/waa_workers"

    if [ -d "$CONFIG_FILE" ]; then
        echo "[entrypoint][错误] $CONFIG_FILE 是一个目录而不是文件（通常是宿主机不存在 config.yaml 时直接挂载单文件导致）。请改为仅挂载 - ./data:/app/data 后重试。" >&2
        exit 1
    fi

    if [ ! -f "$CONFIG_FILE" ] && [ -f "$TEMPLATE_FILE" ]; then
        mkdir -p "$(dirname "$CONFIG_FILE")"
        cp "$TEMPLATE_FILE" "$CONFIG_FILE"
        chmod 600 "$CONFIG_FILE" 2>/dev/null || true
        echo "[entrypoint] Initialized default config.yaml at $CONFIG_FILE from $TEMPLATE_FILE"
    fi

    if [ ! -f "/app/config.yaml" ] && [ "$CONFIG_FILE" = "/app/config.yaml" ] && [ -f "$TEMPLATE_FILE" ]; then
        cp "$TEMPLATE_FILE" "/app/config.yaml"
        chmod 600 "/app/config.yaml" 2>/dev/null || true
    fi

    chmod 700 "${DATA_DIR}/accounts" 2>/dev/null || true
    if [ -f "$CONFIG_FILE" ]; then
        chmod 600 "$CONFIG_FILE" 2>/dev/null || true
    fi

    if command -v gosu >/dev/null 2>&1 && id "$RUN_USER" >/dev/null 2>&1; then
        chown -R "${RUN_USER}:${RUN_USER}" "$DATA_DIR" 2>/dev/null || true
        if [ -f "$CONFIG_FILE" ]; then
            chown "${RUN_USER}:${RUN_USER}" "$CONFIG_FILE" 2>/dev/null || true
        fi
        exec gosu "$RUN_USER" "$0" "$@"
    fi
fi

mkdir -p "${DATA_DIR}/accounts" "${DATA_DIR}/waa_workers"
chmod 700 "${DATA_DIR}/accounts" 2>/dev/null || true

if [ -d "$CONFIG_FILE" ]; then
    echo "[entrypoint][错误] $CONFIG_FILE 是一个目录而不是文件（通常是宿主机不存在 config.yaml 时直接挂载单文件导致）。请改为仅挂载 - ./data:/app/data 后重试。" >&2
    exit 1
fi

if [ ! -f "$CONFIG_FILE" ] && [ -f "$TEMPLATE_FILE" ]; then
    mkdir -p "$(dirname "$CONFIG_FILE")"
    cp "$TEMPLATE_FILE" "$CONFIG_FILE"
    chmod 600 "$CONFIG_FILE" 2>/dev/null || true
    echo "[entrypoint] Initialized default config.yaml at $CONFIG_FILE from $TEMPLATE_FILE"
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
RAPID_RESTARTS=0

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
    START_TS="$(date +%s 2>/dev/null || echo 0)"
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
        # 必须持续等待子进程真正完成优雅收尾并退出，不能提前退场导致网关被强杀。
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
        END_TS="$(date +%s 2>/dev/null || echo 0)"
        RUN_SECS=$((END_TS - START_TS))
        if [ "$RUN_SECS" -lt "$RAPID_WINDOW_SECS" ]; then
            RAPID_RESTARTS=$((RAPID_RESTARTS + 1))
        else
            RAPID_RESTARTS=0
        fi
        if [ "$RAPID_RESTARTS" -ge "$MAX_RAPID_RESTARTS" ]; then
            echo "[entrypoint][错误] 短时间内连续快速热重启达 ${RAPID_RESTARTS} 次（阈值 ${MAX_RAPID_RESTARTS}），已触发熔断中止，请检查日志。" >&2
            exit 1
        fi
        BACKOFF=1
        if [ "$RAPID_RESTARTS" -gt 0 ]; then
            # 指数退避: 1 -> 2 -> 4 -> 8 -> 16（上限 30 秒）
            i=0
            while [ "$i" -lt "$RAPID_RESTARTS" ]; do
                BACKOFF=$((BACKOFF * 2))
                i=$((i + 1))
            done
            if [ "$BACKOFF" -gt 30 ]; then
                BACKOFF=30
            fi
        fi
        echo "[entrypoint] 收到在线更新/配置变更重启信号 (exit ${RC})，${BACKOFF} 秒后原地重启新版服务..."
        sleep "$BACKOFF"
        continue
    fi

    exit "$RC"
done
