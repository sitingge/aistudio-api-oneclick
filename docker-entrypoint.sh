#!/bin/sh
set -e

DATA_DIR="${AISTUDIO_DATA_DIR:-/app/data}"
CONFIG_FILE="${AISTUDIO_CONFIG_FILE:-${DATA_DIR}/config.yaml}"
TEMPLATE_FILE="/app/defaults/config.yaml"
FALLBACK_TEMPLATE="/app/config.yaml"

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

exec "$@"
