"""Unified CLI entrypoint for local development and installed usage."""

from __future__ import annotations

import argparse


def build_parser() -> argparse.ArgumentParser:
    from aistudio_api.config import resolve_server_host, resolve_server_port

    parser = argparse.ArgumentParser(description="AI Studio API entrypoint")
    subparsers = parser.add_subparsers(dest="command")

    server_parser = subparsers.add_parser("server", help="启动 Gemini 兼容 API 服务")
    server_parser.add_argument("--port", type=int, default=resolve_server_port())
    server_parser.add_argument("--host", type=str, default=resolve_server_host())
    return parser


def main():
    from aistudio_api.infrastructure.utils.logger import (
        disable_windows_console_quick_edit,
    )

    disable_windows_console_quick_edit()
    parser = build_parser()
    args = parser.parse_args()

    import sys

    from aistudio_api.api.app import main as server_main
    from aistudio_api.config import resolve_server_host, resolve_server_port

    port = getattr(args, "port", None)
    host = getattr(args, "host", None)

    port_val = port if port is not None else resolve_server_port()
    host_val = (host or "").strip() or resolve_server_host()
    sys.argv = [
        "aistudio-api-server",
        "--host",
        str(host_val),
        "--port",
        str(port_val),
    ]
    server_main()


if __name__ == "__main__":
    main()
