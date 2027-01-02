"""跨平台开机自启动管理模块（Windows / Linux / macOS / Docker）。

设计原则：
1. **Windows 100% 互通**：与根目录现有 ``设置开机自启.bat``、``取消开机自启.bat`` 及
   ``scripts/create-desktop-shortcut.ps1 -AutoStart`` 共用同一个启动文件夹快捷方式
   ``%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\Startup\\Google 号池网关.lnk``，
   在批处理、引导控制台或 Web 后台任意一处切换，其他入口状态实时一致。
2. **Linux 双方案自适应**：优先使用 ``systemd --user`` 用户级服务（无需 root），无 systemd
   时回退到用户 ``crontab``（仅维护带 ``# aistudio-api-autostart`` 标记的单行，绝不触碰用户其他定时任务）。
3. **macOS 标准 LaunchAgent**：维护 ``~/Library/LaunchAgents/com.aistudio.api.gateway.plist``。
4. **Docker 友好提示**：容器内由 ``docker-compose.yml`` 的 ``restart: unless-stopped`` 管理，明确告知无需重复设置。
"""

from __future__ import annotations

import contextlib
import json
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

_WIN_SHORTCUT_NAME = "Google 号池网关.lnk"
_LINUX_SYSTEMD_UNIT = "aistudio-api.service"
_CRON_MARKER = "# aistudio-api-autostart"
_MAC_PLIST_LABEL = "com.aistudio.api.gateway"


def _resolve_project_root(root: Path | None = None) -> Path:
    if root is not None:
        return root.resolve()
    try:
        from aistudio_api.config import _PROJECT_ROOT

        return _PROJECT_ROOT.resolve()
    except Exception:
        return Path(__file__).resolve().parents[4].resolve()


def _is_in_docker() -> bool:
    env_flag = (os.getenv("AISTUDIO_IN_DOCKER") or "").strip().lower()
    if env_flag in ("1", "true", "yes"):
        return True
    if env_flag in ("0", "false", "no"):
        return False
    if sys.platform == "win32":
        return False
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


def _is_termux() -> bool:
    prefix = (os.getenv("PREFIX") or "").strip()
    return "/com.termux" in prefix or Path("/data/data/com.termux/files/usr").is_dir()


def _win_startup_shortcut_path() -> Path:
    appdata = (os.getenv("APPDATA") or "").strip()
    if appdata:
        base = Path(appdata)
    else:
        base = Path.home() / "AppData" / "Roaming"
    return (
        base
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / "Startup"
        / _WIN_SHORTCUT_NAME
    )


def _linux_systemd_unit_path() -> Path:
    xdg_cfg = (os.getenv("XDG_CONFIG_HOME") or "").strip()
    base = Path(xdg_cfg) if xdg_cfg else (Path.home() / ".config")
    return base / "systemd" / "user" / _LINUX_SYSTEMD_UNIT


def _mac_launch_agent_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{_MAC_PLIST_LABEL}.plist"


def _has_systemd_user() -> bool:
    if not sys.platform.startswith("linux") or _is_termux():
        return False
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return False
    try:
        r = subprocess.run(
            [systemctl, "--user", "show-environment"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return r.returncode == 0
    except Exception:
        return False


def _read_user_crontab() -> tuple[bool, list[str]]:
    crontab_bin = shutil.which("crontab")
    if not crontab_bin:
        return False, []
    try:
        r = subprocess.run(
            [crontab_bin, "-l"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if r.returncode == 0:
            return True, r.stdout.splitlines()
        # "no crontab for <user>" 视为可写但当前为空
        err_low = (r.stderr or "").lower()
        if "no crontab" in err_low:
            return True, []
        return False, []
    except Exception:
        return False, []


def _write_user_crontab(lines: list[str]) -> tuple[bool, str]:
    crontab_bin = shutil.which("crontab")
    if not crontab_bin:
        return False, "系统未安装 crontab"
    payload = ("\n".join(lines).rstrip("\n") + "\n") if lines else ""
    try:
        r = subprocess.run(
            [crontab_bin, "-"],
            input=payload,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if r.returncode != 0:
            return False, (r.stderr or r.stdout or f"crontab exit={r.returncode}").strip()
        return True, ""
    except Exception as exc:
        return False, str(exc)


def get_autostart_status(root: Path | None = None) -> dict[str, Any]:
    """查询当前平台的开机自启动状态（只读，不修改任何系统配置）。"""
    proj_root = _resolve_project_root(root)

    if _is_in_docker():
        return {
            "ok": True,
            "supported": False,
            "enabled": False,
            "platform": sys.platform,
            "method": "docker_restart_policy",
            "method_label": "Docker 容器策略管理",
            "target_path": str(proj_root / "docker-compose.yml"),
            "detail": "当前运行在 Docker 容器中，docker-compose.yml 已配置 restart: unless-stopped，宿主机重启会自动拉起容器，无需在容器内另设开机自启。",
        }

    if sys.platform == "win32":
        lnk = _win_startup_shortcut_path()
        enabled = lnk.is_file()
        return {
            "ok": True,
            "supported": True,
            "enabled": enabled,
            "platform": "win32",
            "method": "windows_startup_shortcut",
            "method_label": "Windows 启动文件夹快捷方式",
            "target_path": str(lnk),
            "detail": (
                "已开启：下次登录 Windows 将自动启动号池网关（与「设置开机自启.bat / 取消开机自启.bat」及控制台菜单 13 状态完全同步）。"
                if enabled
                else "未开启：开启后将在当前用户「启动」文件夹创建指向 start.bat 的快捷方式，随时可一键关闭。"
            ),
        }

    if sys.platform == "darwin":
        plist_path = _mac_launch_agent_path()
        enabled = plist_path.is_file()
        return {
            "ok": True,
            "supported": True,
            "enabled": enabled,
            "platform": "darwin",
            "method": "macos_launch_agent",
            "method_label": "macOS LaunchAgent 用户启动项",
            "target_path": str(plist_path),
            "detail": (
                "已开启：登录 macOS 时将通过 LaunchAgent 自动后台启动网关。"
                if enabled
                else "未开启：开启后将写入当前用户的 ~/Library/LaunchAgents 启动配置，随时可一键移除。"
            ),
        }

    if sys.platform.startswith("linux"):
        if _is_termux():
            boot_script = Path.home() / ".termux" / "boot" / "aistudio-api.sh"
            enabled = boot_script.is_file()
            return {
                "ok": True,
                "supported": True,
                "enabled": enabled,
                "platform": "termux",
                "method": "termux_boot",
                "method_label": "Termux:Boot 开机脚本",
                "target_path": str(boot_script),
                "detail": (
                    "已写入 ~/.termux/boot/aistudio-api.sh（需配合安装 Termux:Boot 应用在手机开机时自动拉起）。"
                    if enabled
                    else "未开启：开启后将生成 ~/.termux/boot/aistudio-api.sh（配合 Termux:Boot 应用即可实现开机自启）。"
                ),
            }

        unit_path = _linux_systemd_unit_path()
        if _has_systemd_user():
            enabled = False
            if unit_path.is_file():
                systemctl = shutil.which("systemctl") or "systemctl"
                try:
                    r = subprocess.run(
                        [systemctl, "--user", "is-enabled", _LINUX_SYSTEMD_UNIT],
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    enabled = r.returncode == 0
                except Exception:
                    enabled = unit_path.is_file()
            return {
                "ok": True,
                "supported": True,
                "enabled": enabled,
                "platform": "linux",
                "method": "systemd_user",
                "method_label": "Linux systemd 用户级服务（无需 root）",
                "target_path": str(unit_path),
                "detail": (
                    "已开启：系统登录/重启时自动拉起网关（纯 VPS 建议同时执行一次 loginctl enable-linger $USER 确保未登录 SSH 时也会自启）。"
                    if enabled
                    else "未开启：开启后将创建并启用 ~/.config/systemd/user/aistudio-api.service，随时可一键禁用移除。"
                ),
            }

        cron_ok, cron_lines = _read_user_crontab()
        if cron_ok:
            enabled = any(_CRON_MARKER in ln for ln in cron_lines)
            return {
                "ok": True,
                "supported": True,
                "enabled": enabled,
                "platform": "linux",
                "method": "crontab_reboot",
                "method_label": "Linux crontab @reboot 计划任务",
                "target_path": "user crontab (@reboot)",
                "detail": (
                    "已开启：已向当前用户 crontab 添加 @reboot 自启条目（仅维护本项目标记行，不改动其他任务）。"
                    if enabled
                    else "未开启：当前环境无 systemd --user，开启后将通过当前用户 crontab @reboot 自动拉起 start.sh。"
                ),
            }

        return {
            "ok": True,
            "supported": False,
            "enabled": False,
            "platform": "linux",
            "method": "unsupported",
            "method_label": "当前精简 Linux 缺少 systemd 与 crontab",
            "target_path": "",
            "detail": "未检测到 systemd --user 或 crontab，可手动将 `bash start.sh` 加入宿主机进程守护（如 supervisor / rc.local / systemd 系统服务）。",
        }

    return {
        "ok": True,
        "supported": False,
        "enabled": False,
        "platform": sys.platform,
        "method": "unsupported",
        "method_label": f"暂不支持自动配置 ({sys.platform})",
        "target_path": "",
        "detail": f"当前平台 ({sys.platform}) 暂不支持一键配置开机自启。",
    }


def set_autostart(enabled: bool, root: Path | None = None) -> dict[str, Any]:
    """开启或关闭当前平台的开机自启动，返回最新状态。"""
    proj_root = _resolve_project_root(root)
    desired = bool(enabled)

    if _is_in_docker():
        status = get_autostart_status(proj_root)
        return {
            **status,
            "ok": False,
            "error": "Docker 容器内请通过宿主机 docker-compose.yml 的 restart: unless-stopped 控制开机自启。",
        }

    if sys.platform == "win32":
        lnk = _win_startup_shortcut_path()
        if desired:
            script = proj_root / "scripts" / "create-desktop-shortcut.ps1"
            start_bat = proj_root / "start.bat"
            if not start_bat.is_file():
                return {
                    **get_autostart_status(proj_root),
                    "ok": False,
                    "error": f"未找到启动脚本: {start_bat}",
                }
            ps_bin = (
                shutil.which("powershell.exe")
                or shutil.which("powershell")
                or shutil.which("pwsh")
            )
            if not ps_bin or not script.is_file():
                return {
                    **get_autostart_status(proj_root),
                    "ok": False,
                    "error": "未找到 PowerShell 或 scripts/create-desktop-shortcut.ps1，无法创建开机启动快捷方式。",
                }
            try:
                proc = subprocess.run(
                    [
                        ps_bin,
                        "-NoProfile",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-File",
                        str(script),
                        "-AutoStart",
                    ],
                    cwd=str(proj_root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
            except Exception as exc:
                return {
                    **get_autostart_status(proj_root),
                    "ok": False,
                    "error": f"创建开机启动快捷方式失败: {exc}",
                }
            if proc.returncode != 0 or not lnk.is_file():
                err_msg = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
                return {
                    **get_autostart_status(proj_root),
                    "ok": False,
                    "error": f"设置开机自启失败: {err_msg}",
                }
            st = get_autostart_status(proj_root)
            return {**st, "ok": True, "message": "已开启 Windows 开机自启动"}

        # 关闭 Windows 开机自启
        if lnk.exists() or lnk.is_symlink():
            try:
                lnk.unlink()
            except OSError as exc:
                return {
                    **get_autostart_status(proj_root),
                    "ok": False,
                    "error": f"移除启动快捷方式失败: {exc}",
                }
        st = get_autostart_status(proj_root)
        return {**st, "ok": True, "message": "已关闭 Windows 开机自启动"}

    if sys.platform == "darwin":
        plist_path = _mac_launch_agent_path()
        start_sh = proj_root / "start.sh"
        launchctl = shutil.which("launchctl")
        if desired:
            if not start_sh.is_file():
                return {
                    **get_autostart_status(proj_root),
                    "ok": False,
                    "error": f"未找到启动脚本: {start_sh}",
                }
            plist_path.parent.mkdir(parents=True, exist_ok=True)
            log_path = proj_root / "data" / "autostart.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            plist_data = {
                "Label": _MAC_PLIST_LABEL,
                "ProgramArguments": ["/bin/bash", str(start_sh)],
                "WorkingDirectory": str(proj_root),
                "RunAtLoad": True,
                "KeepAlive": False,
                "StandardOutPath": str(log_path),
                "StandardErrorPath": str(log_path),
            }
            try:
                with plist_path.open("wb") as fh:
                    plistlib.dump(plist_data, fh)
                if launchctl:
                    with contextlib.suppress(Exception):
                        subprocess.run(
                            [launchctl, "load", "-w", str(plist_path)],
                            capture_output=True,
                            timeout=10,
                        )
            except OSError as exc:
                return {
                    **get_autostart_status(proj_root),
                    "ok": False,
                    "error": f"写入 macOS LaunchAgent 失败: {exc}",
                }
            st = get_autostart_status(proj_root)
            return {**st, "ok": True, "message": "已开启 macOS 开机自启动"}

        if plist_path.exists() or plist_path.is_symlink():
            if launchctl:
                with contextlib.suppress(Exception):
                    subprocess.run(
                        [launchctl, "unload", "-w", str(plist_path)],
                        capture_output=True,
                        timeout=10,
                    )
            try:
                plist_path.unlink()
            except OSError as exc:
                return {
                    **get_autostart_status(proj_root),
                    "ok": False,
                    "error": f"移除 macOS LaunchAgent 失败: {exc}",
                }
        st = get_autostart_status(proj_root)
        return {**st, "ok": True, "message": "已关闭 macOS 开机自启动"}

    if sys.platform.startswith("linux"):
        start_sh = proj_root / "start.sh"
        if _is_termux():
            boot_script = Path.home() / ".termux" / "boot" / "aistudio-api.sh"
            if desired:
                boot_script.parent.mkdir(parents=True, exist_ok=True)
                content = (
                    "#!/data/data/com.termux/files/usr/bin/sh\n"
                    "termux-wake-lock 2>/dev/null || true\n"
                    f"cd {shlex.quote(str(proj_root))} && nohup bash start.sh >> data/autostart.log 2>&1 &\n"
                )
                boot_script.write_text(content, encoding="utf-8")
                with contextlib.suppress(OSError):
                    boot_script.chmod(0o755)
                st = get_autostart_status(proj_root)
                return {**st, "ok": True, "message": "已写入 Termux:Boot 开机自启脚本"}
            if boot_script.exists() or boot_script.is_symlink():
                boot_script.unlink()
            st = get_autostart_status(proj_root)
            return {**st, "ok": True, "message": "已移除 Termux:Boot 开机自启脚本"}

        if _has_systemd_user():
            unit_path = _linux_systemd_unit_path()
            systemctl = shutil.which("systemctl") or "systemctl"
            if desired:
                if not start_sh.is_file():
                    return {
                        **get_autostart_status(proj_root),
                        "ok": False,
                        "error": f"未找到启动脚本: {start_sh}",
                    }
                unit_path.parent.mkdir(parents=True, exist_ok=True)
                unit_content = (
                    "[Unit]\n"
                    "Description=aistudio-api Gateway Service\n"
                    "After=network-online.target\n"
                    "Wants=network-online.target\n\n"
                    "[Service]\n"
                    "Type=simple\n"
                    f"WorkingDirectory={proj_root}\n"
                    f"ExecStart=/bin/bash {shlex.quote(str(start_sh))}\n"
                    "Restart=on-failure\n"
                    "RestartSec=5\n\n"
                    "[Install]\n"
                    "WantedBy=default.target\n"
                )
                unit_path.write_text(unit_content, encoding="utf-8")
                r1 = subprocess.run(
                    [systemctl, "--user", "daemon-reload"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                r2 = subprocess.run(
                    [systemctl, "--user", "enable", _LINUX_SYSTEMD_UNIT],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if r1.returncode != 0 or r2.returncode != 0:
                    err_txt = ((r2.stderr or r1.stderr or "") + "").strip()
                    return {
                        **get_autostart_status(proj_root),
                        "ok": False,
                        "error": f"启用 systemd 用户服务失败: {err_txt}",
                    }
                st = get_autostart_status(proj_root)
                return {**st, "ok": True, "message": "已开启 Linux systemd 开机自启动"}

            with contextlib.suppress(Exception):
                subprocess.run(
                    [systemctl, "--user", "disable", _LINUX_SYSTEMD_UNIT],
                    capture_output=True,
                    timeout=10,
                )
            if unit_path.exists() or unit_path.is_symlink():
                unit_path.unlink()
            with contextlib.suppress(Exception):
                subprocess.run(
                    [systemctl, "--user", "daemon-reload"],
                    capture_output=True,
                    timeout=10,
                )
            st = get_autostart_status(proj_root)
            return {**st, "ok": True, "message": "已关闭 Linux systemd 开机自启动"}

        cron_ok, cron_lines = _read_user_crontab()
        if cron_ok:
            kept = [ln for ln in cron_lines if _CRON_MARKER not in ln]
            if desired:
                if not start_sh.is_file():
                    return {
                        **get_autostart_status(proj_root),
                        "ok": False,
                        "error": f"未找到启动脚本: {start_sh}",
                    }
                log_file = proj_root / "data" / "autostart.log"
                log_file.parent.mkdir(parents=True, exist_ok=True)
                kept.append(
                    f"@reboot /bin/bash {shlex.quote(str(start_sh))} >> {shlex.quote(str(log_file))} 2>&1 {_CRON_MARKER}"
                )
            ok_w, err_w = _write_user_crontab(kept)
            if not ok_w:
                return {
                    **get_autostart_status(proj_root),
                    "ok": False,
                    "error": f"更新 crontab 失败: {err_w}",
                }
            st = get_autostart_status(proj_root)
            return {
                **st,
                "ok": True,
                "message": "已开启 Linux crontab @reboot 开机自启动"
                if desired
                else "已关闭 Linux crontab @reboot 开机自启动",
            }

    status = get_autostart_status(proj_root)
    return {
        **status,
        "ok": False,
        "error": status.get("detail") or "当前平台不支持一键配置开机自启",
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="aistudio-api autostart manager")
    parser.add_argument("action", choices=("status", "enable", "disable"))
    parser.add_argument("--root", default="", help="Project root directory")
    args = parser.parse_args(argv)
    root_path = Path(args.root).resolve() if args.root else None

    if args.action == "status":
        res = get_autostart_status(root=root_path)
    elif args.action == "enable":
        res = set_autostart(True, root=root_path)
    else:
        res = set_autostart(False, root=root_path)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


__all__ = ["get_autostart_status", "main", "set_autostart"]


if __name__ == "__main__":
    raise SystemExit(main())
