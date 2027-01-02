#!/usr/bin/env python3
"""aistudio-api 纯 Linux / VPS 引导控制台（不依赖任何 Windows 环境）。

特性：
- 仅在启动时检测一次浏览器环境、更新完成后重检一次、以及用户主动选「13 手动重新检测浏览器环境」；
- 选择扩展模式且当前 Linux 未检测到浏览器时，动态显示「11 安装浏览器（可自定义路径，默认建议勾选同时装虚拟桌面）」；
- 无桌面环境的 Linux VPS（无 DISPLAY / WAYLAND_DISPLAY）支持：
  - 菜单「2」一键配置/启动 Xvfb + openbox + x11vnc + noVNC 虚拟桌面，并在虚拟桌面浏览器里自动打开 Google PG 与 Web 控制台；
  - 菜单「3」停止虚拟桌面；
  - 全部端口（8080 / 5900 / 6080）默认仅本地/SSH 隧道访问，打印清晰的 ssh -L 命令；
- 提供「12 纯 VPS 无人值守直连续期开关」（默认关闭，开启前风控提示确认并自动禁用扩展保活）。
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def _load_modules():
    from aistudio_api.infrastructure.browser import (
        extension_bridge,
        linux_browser_installer,
    )
    from aistudio_api.infrastructure.gateway import model_defaults

    return extension_bridge, linux_browser_installer, model_defaults


def _display_width(text: str) -> int:
    width = 0
    for ch in text:
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _print_box(title: str, inner_width: int = 66) -> None:
    pad = max(0, inner_width - 2 - _display_width(title))
    bar = "─" * inner_width
    print()
    print(f"┌{bar}┐")
    print(f"│  {title}{' ' * pad}│")
    print(f"└{bar}┘")


def _resolve_panel_port() -> int:
    try:
        from aistudio_api.config import resolve_server_port

        return int(resolve_server_port())
    except Exception:
        return 8080


def _wait_health_ready(port: int, timeout_s: float = 25.0) -> bool:
    url = f"http://127.0.0.1:{port}/health"
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.4)
    return False


def _find_desktop_dir(env: dict[str, object]) -> Path | None:
    install_dir = str(env.get("saved_install_dir") or env.get("default_install_dir") or "")
    candidates = []
    if install_dir:
        candidates.append(Path(install_dir) / "desktop")
    candidates.append(Path.home() / "aistudio-linux-desktop")
    candidates.append(Path("/opt/aistudio-browser/desktop"))
    for d in candidates:
        if (d / "start-desktop.sh").is_file():
            return d
    return None


def _has_linux_gui() -> bool:
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _print_ssh_hint(port: int, novnc_port: int = 6080, with_vnc: bool = False) -> None:
    if with_vnc:
        print(f"     本地电脑 SSH 转发: ssh -L {port}:127.0.0.1:{port} -L {novnc_port}:127.0.0.1:{novnc_port} <用户名>@<VPS_IP>")
        print(f"     Web 控制台:        http://127.0.0.1:{port}/")
        print(f"     Linux 浏览器桌面:  http://127.0.0.1:{novnc_port}/vnc.html?autoconnect=true&resize=scale")
    else:
        print(f"     本地电脑 SSH 转发: ssh -L {port}:127.0.0.1:{port} <用户名>@<VPS_IP>")
        print(f"     Web 控制台:        http://127.0.0.1:{port}/")


def _open_web_console(url: str, env: dict[str, object]) -> None:
    """服务就绪后在纯 Linux 环境下打开或引导打开 Web 控制台。"""
    port = _resolve_panel_port()
    if str(os.environ.get("AISTUDIO_NO_BROWSER") or "").strip().lower() in ("1", "true", "yes"):
        print(f"[OK] Web 控制台地址: {url}")
        return

    extension_bridge, _installer, _md = _load_modules()

    # 1) 有真实 Linux 桌面（DISPLAY / WAYLAND_DISPLAY）且已装浏览器 -> 直接用已装浏览器打开
    if _has_linux_gui() and env.get("has_browser"):
        prefs = extension_bridge.load_launcher_prefs()
        preferred = str(prefs.get("browser") or "").strip() or None
        res = extension_bridge.open_pg_in_real_browser(url, preferred_browser=preferred)
        if res.get("ok"):
            print(f"[OK] 已自动用 Linux 浏览器 ({res.get('browser_exe')}) 打开 Web 控制台: {url}")
            return

    # 2) 无图形界面 Linux VPS：若已配置 Xvfb + noVNC 虚拟桌面则直接启动并打开 Web 控制台
    desk_dir = _find_desktop_dir(env)
    if desk_dir is not None and env.get("has_browser"):
        start_sh = desk_dir / "start-desktop.sh"
        print(f"[..] 检测到无图形界面 VPS，正在启动 Linux 虚拟桌面 ({start_sh})...")
        r = subprocess.run(["bash", str(start_sh)], check=False)
        if r.returncode == 0:
            _print_ssh_hint(port, 6080, with_vnc=True)
            return

    # 3) 无图形界面且未配虚拟桌面：醒目打印访问地址与引导
    print(f"[OK] Web 控制台已就绪: {url}")
    if env.get("has_browser"):
        print("     当前为纯命令行 Linux 环境（无 DISPLAY），浏览器无法直接弹窗。")
        print("     如需在 VPS 里可视化操作浏览器并加载扩展，可返回菜单选「2」一键配置虚拟桌面 (Xvfb + noVNC)。")
    _print_ssh_hint(port, with_vnc=False)


def _setup_or_start_virtual_desktop(env: dict[str, object]) -> None:
    """在纯 Linux VPS 上配置并启动 Xvfb + openbox + x11vnc + noVNC 虚拟桌面。"""
    extension_bridge, installer, _md = _load_modules()
    port = _resolve_panel_port()
    panel_url = f"http://127.0.0.1:{port}/"
    desk_dir = _find_desktop_dir(env)

    if desk_dir is None:
        setup_script = PROJECT_ROOT / "scripts" / "setup-linux-browser.sh"
        if not setup_script.is_file():
            print("[ERR] 未找到 scripts/setup-linux-browser.sh")
            return
        install_dir = str(env.get("saved_install_dir") or env.get("default_install_dir") or installer.DEFAULT_LINUX_INSTALL_DIR)
        target_desk = str(Path(install_dir) / "desktop")
        selected_exe = str(env.get("selected_exe") or "").strip()
        browsers = env.get("browsers") or []
        family = "firefox" if (browsers and browsers[0].get("family") == "firefox") else "chrome"

        print()
        print(f"[..] 当前尚未配置虚拟桌面，将安装 Xvfb + openbox + x11vnc + noVNC 到: {target_desk}")
        if selected_exe:
            print(f"     将直接复用已安装浏览器: {selected_exe}")
        ans = input("确认安装并启动虚拟桌面？(Y/n): ").strip().lower()
        if ans in ("n", "no"):
            print("[已取消]")
            return

        # 顺便补齐独立版浏览器缺失的共享库（例如裸机 Ubuntu 缺 libnspr4/libnss3）
        if selected_exe:
            installer._install_browser_runtime_deps(
                family,
                bool(env.get("has_root_or_sudo")),
                lambda msg: print(f"     {msg}"),
            )

        cmd = [
            "bash",
            str(setup_script),
            "--browser",
            family,
            "--workdir",
            target_desk,
            "--start-url",
            panel_url,
        ]
        if selected_exe:
            cmd.extend(["--browser-bin", selected_exe])
        r = subprocess.run(cmd, check=False)
        if r.returncode != 0:
            print("[ERR] 虚拟桌面配置失败，请检查上方日志（需要 Debian/Ubuntu 及 root 或 sudo 权限）。")
            return
        desk_dir = Path(target_desk)

    print(f"[..] 正在启动 Linux 虚拟桌面 ({desk_dir / 'start-desktop.sh'})...")
    r = subprocess.run(["bash", str(desk_dir / "start-desktop.sh")], check=False)
    if r.returncode == 0:
        print("[OK] Linux 虚拟桌面已启动（仅监听 VPS 本机 127.0.0.1:6080，安全无公网裸露）。")
        _print_ssh_hint(port, 6080, with_vnc=True)
    else:
        print(f"[ERR] 启动虚拟桌面失败，请查看 {desk_dir}/logs/")


def _stop_virtual_desktop(env: dict[str, object]) -> None:
    desk_dir = _find_desktop_dir(env)
    if desk_dir is None or not (desk_dir / "stop-desktop.sh").is_file():
        print("[提示] 尚未检测到已配置的 Linux 虚拟桌面。")
        return
    subprocess.run(["bash", str(desk_dir / "stop-desktop.sh")], check=False)


def _start_gateway_with_auto_open(env: dict[str, object]) -> int:
    port = _resolve_panel_port()
    url = f"http://127.0.0.1:{port}/"
    print()
    print(f"[..] 正在启动网关服务，就绪后 Web 控制台地址: {url}")
    print("     （按 Ctrl+C 停止服务）")

    proc = subprocess.Popen([sys.executable, str(PROJECT_ROOT / "main.py"), "server"])
    stop_event = threading.Event()

    def _watcher() -> None:
        if _wait_health_ready(port, timeout_s=25.0) and not stop_event.is_set() and proc.poll() is None:
            _open_web_console(url, env)

    watcher = threading.Thread(target=_watcher, daemon=True)
    watcher.start()

    def _forward_sig(signum, _frame):
        stop_event.set()
        if proc.poll() is None:
            try:
                proc.send_signal(signum)
            except Exception:
                pass

    prev_int = signal.signal(signal.SIGINT, _forward_sig)
    prev_term = signal.signal(signal.SIGTERM, _forward_sig)
    try:
        return proc.wait()
    finally:
        stop_event.set()
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)


def _prompt_direct_rotate_toggle() -> None:
    extension_bridge, _installer, model_defaults = _load_modules()
    cfg = model_defaults.get_configured_cookie_keepalive()
    cur = bool(cfg.get("allow_direct_rotate", False))

    if not cur:
        print()
        print("╔══════════════════════════════════════════════════════════════════╗")
        print("║  警告：即将开启「纯 VPS 无人值守直连续期」                       ║")
        print("╠══════════════════════════════════════════════════════════════════╣")
        print("║  默认关闭原因：防止与桌面浏览器同时在线触发 Google 风控登出。    ║")
        print("║  开启后将自动执行：                                              ║")
        print("║   1. 自动禁用扩展保活（browser_mode=off，停止扩展定时推送）；    ║")
        print("║   2. 改为由后端 Python 直接调用 RotateCookies 维持会话。         ║")
        print("║                                                                  ║")
        print("║  注意：请勿同时在本地电脑浏览器长期登录并使用同一批 Google 账号！║")
        print("║  更稳妥做法：保持关闭，在自己电脑装扩展填 VPS 地址 + 密码推送。  ║")
        print("╚══════════════════════════════════════════════════════════════════╝")
        ans = input("确认开启并自动禁用扩展保活？输入 yes 确认（其他任意键取消）: ").strip().lower()
        if ans != "yes":
            print("[已取消] 保持默认关闭。")
            return
        model_defaults.set_cookie_keepalive(
            {"allow_direct_rotate": True, "browser_mode": "off"}
        )
        extension_bridge.set_extension_consent("declined")
        print("[OK] 已开启「纯 VPS 无人值守直连续期」，并自动禁用扩展保活。")
        print("     （如网关正在运行，请在 Web 控制台刷新或重启网关以立即生效）")
    else:
        ans = input("当前已开启「纯 VPS 无人值守直连续期」，确定关闭吗？(y/N): ").strip().lower()
        if ans not in ("y", "yes"):
            print("[已取消]")
            return
        model_defaults.set_cookie_keepalive({"allow_direct_rotate": False})
        print("[OK] 已关闭「纯 VPS 无人值守直连续期」。如需使用扩展同步，请在菜单选 5 重新开启。")


def _prompt_install_browser() -> dict[str, object]:
    import asyncio

    _ext, installer, _md = _load_modules()
    env = installer.detect_browser_env(trigger="manual", force=True)
    default_dir = str(env.get("default_install_dir") or installer.DEFAULT_LINUX_INSTALL_DIR)

    print()
    print("请选择要安装的浏览器（均走官方独立包，自动避开 Ubuntu snap 空壳）：")
    print("  1  Google Chrome（x86_64 推荐）")
    print("  2  Chromium（x86_64 自动使用独立版）")
    print("  3  Mozilla Firefox（x86_64 / ARM64 通用）")
    b_choice = input("选择 [默认 1]: ").strip() or "1"
    browser_map = {"1": "chrome", "2": "chromium", "3": "firefox"}
    browser = browser_map.get(b_choice, "chrome")

    raw_dir = input(f"请输入浏览器安装位置 [默认 {default_dir}]: ").strip()
    install_dir = raw_dir or default_dir

    default_desk = not _has_linux_gui()
    prompt_hint = "Y/n" if default_desk else "y/N"
    if default_desk:
        print("提示：当前检测到无图形界面 Linux VPS，推荐同时配置虚拟桌面 (Xvfb + noVNC) 以便打开浏览器登录。")
    desk_ans = input(f"是否同时配置轻量虚拟桌面 (Xvfb + openbox + x11vnc + noVNC)？({prompt_hint}): ").strip().lower()
    install_desktop = (desk_ans not in ("n", "no")) if default_desk else (desk_ans in ("y", "yes"))

    print(f"[..] 正在安装 {browser} 到 {install_dir} ...")
    res = asyncio.run(
        installer.install_linux_browser(
            browser=browser,
            install_dir=install_dir,
            install_desktop=install_desktop,
        )
    )
    for line in res.get("logs") or []:
        print(f"     {line}")
    if res.get("ok"):
        new_env = res.get("env") or installer.detect_browser_env(trigger="manual", force=True)
        print(f"[OK] 安装完成: {res.get('installed_exe')}")
        port = _resolve_panel_port()
        url = f"http://127.0.0.1:{port}/"
        if _wait_health_ready(port, timeout_s=1.0):
            _open_web_console(url, new_env)
        else:
            print(f"[提示] 选 1 启动网关后即可使用 ({url})")
        return new_env
    print(f"[ERR] {res.get('error')}")
    if res.get("manual_command"):
        print(f"      可手动执行: {res['manual_command']}")
    return env


def _choose_mode_interactive() -> str:
    extension_bridge, _installer, model_defaults = _load_modules()
    print()
    print("请选择 Cookie 同步/保活模式：")
    print("  1  使用浏览器扩展同步模式（在 VPS 虚拟桌面运行浏览器，或用本地电脑扩展远程推送）")
    print("  2  纯手动导入模式（不装扩展）")
    print("  3  纯 VPS 无人值守直连续期（自动禁用扩展保活，会有风控提示）")
    c = input("选择 [默认 1]: ").strip() or "1"
    if c == "2":
        extension_bridge.set_extension_consent("declined")
        model_defaults.set_cookie_keepalive({"allow_direct_rotate": False})
        print("[OK] 已切换为纯手动导入模式。")
        return "declined"
    if c == "3":
        _prompt_direct_rotate_toggle()
        return "declined"
    extension_bridge.set_extension_consent("accepted")
    model_defaults.set_cookie_keepalive({"allow_direct_rotate": False})
    print("[OK] 已启用浏览器扩展同步模式。")
    return "accepted"


def _show_status(env: dict[str, object]) -> None:
    extension_bridge, _installer, model_defaults = _load_modules()
    cfg = model_defaults.get_configured_cookie_keepalive()
    prefs = extension_bridge.load_launcher_prefs()
    desk_dir = _find_desktop_dir(env)
    port = _resolve_panel_port()
    print()
    print(f"  系统环境: {env.get('distro_pretty')} ({env.get('arch')})")
    print(f"  图形环境: {'有 ($DISPLAY/$WAYLAND_DISPLAY)' if _has_linux_gui() else '无（纯命令行 VPS）'}")
    print(f"  Docker:   {'是' if env.get('is_docker') else '否'}")
    print(f"  扩展模式: {prefs.get('consent') or '未选择'}")
    print(f"  纯 VPS 直连续期: {'已开启（扩展保活已禁用）' if cfg.get('allow_direct_rotate') else '已关闭（默认）'}")
    print(f"  Web 控制台地址: http://127.0.0.1:{port}/")
    if env.get("has_browser"):
        names = ", ".join(f"{b['label']} ({b['path']})" for b in (env.get("browsers") or []))
        print(f"  已检出浏览器: {names}")
    else:
        print("  已检出浏览器: 无（可选菜单 11 安装浏览器，或选 12 开启纯 VPS 直连续期）")
    print(f"  虚拟桌面: {desk_dir if desk_dir else '未配置（可选菜单 2 一键配置 Xvfb + noVNC）'}")
    print(f"  上次检测时间: {env.get('checked_at_text')}（触发: {env.get('trigger')}）")


def _prompt_storage_cleanup() -> None:
    from aistudio_api.infrastructure.utils import storage_cleanup

    print("\n[..] 正在扫描当前目录与虚拟桌面磁盘占用（只读）...")
    info = storage_cleanup.inspect_storage()
    print(f"  项目总占用: {info['total_size_text']}（共 {info['total_files']} 个文件） | 分区剩余: {info['disk_free_text']}")
    print(f"  可安全回收: {info['reclaimable_size_text']}")
    print("  ─── 可清理分类明细 ───")
    for c in info["categories"]:
        if c["bytes"] > 0:
            print(f"    · {c['label']}: {c['size_text']} ({c['item_count']} 项)")
        else:
            print(f"    · {c['label']}: 0 B")
    print("  注：绝不触碰 data/accounts/ 账号 Cookie、config.yaml、.env 与统计数据。")
    if int(info["reclaimable_bytes"]) <= 0:
        print("[OK] 当前目录已经非常干净，无需清理。")
        return
    ans = input("确认执行一键安全清理？(y/N): ").strip().lower()
    if ans not in ("y", "yes"):
        print("[已取消]")
        return
    res = storage_cleanup.cleanup_storage()
    print(
        f"[OK] 清理完成：已释放 {res['freed_text']}（共 {res['deleted_items']} 项），"
        f"当前项目总占用 {res['storage']['total_size_text']}"
    )
    for w in res.get("warnings") or []:
        print(f"  [提示] {w}")


def _prompt_autostart_toggle() -> None:
    from aistudio_api.infrastructure.utils import autostart

    st = autostart.get_autostart_status(PROJECT_ROOT)
    print()
    print(f"  自启方式: {st.get('method_label')}")
    if st.get("target_path"):
        print(f"  配置位置: {st.get('target_path')}")
    print(f"  说明: {st.get('detail')}")
    if not st.get("supported"):
        return
    cur = bool(st.get("enabled"))
    if not cur:
        ans = input("确认开启开机自启动？(Y/n): ").strip().lower()
        if ans in ("n", "no"):
            print("[已取消]")
            return
        res = autostart.set_autostart(True, PROJECT_ROOT)
    else:
        ans = input("当前已开启开机自启动，确认关闭？(Y/n): ").strip().lower()
        if ans in ("n", "no"):
            print("[已取消]")
            return
        res = autostart.set_autostart(False, PROJECT_ROOT)
    if res.get("ok"):
        print(f"[OK] {res.get('message') or ('已开启' if res.get('enabled') else '已关闭')}")
    else:
        print(f"[ERR] {res.get('error') or '操作失败'}")


def main() -> int:
    extension_bridge, installer, model_defaults = _load_modules()
    # 启动时仅检测一次浏览器环境
    env = installer.detect_browser_env(trigger="startup", force=True)

    prefs = extension_bridge.load_launcher_prefs()
    if not prefs.get("consent"):
        _print_box("aistudio-api / Linux VPS 首次引导")
        _choose_mode_interactive()

    while True:
        prefs = extension_bridge.load_launcher_prefs()
        cfg = model_defaults.get_configured_cookie_keepalive()
        consent = str(prefs.get("consent") or "")
        direct_on = bool(cfg.get("allow_direct_rotate", False))
        need_browser_opt = (consent == "accepted") and (not env.get("has_browser")) and (not direct_on)
        port = _resolve_panel_port()

        _print_box("aistudio-api Linux VPS 引导控制台")
        print(f"  1  启动网关服务 (Web 控制台: http://127.0.0.1:{port}/)")
        print("  2  配置 / 启动 Linux 虚拟桌面浏览器 (Xvfb + noVNC)")
        print("  3  停止 Linux 虚拟桌面")
        print("  5  切换使用模式（扩展模式 / 手动导入 / 纯 VPS 直连）")
        print("  6  查看当前环境、浏览器与虚拟桌面状态")
        print(" 10  检查/执行更新（更新后会自动重检一次浏览器）")
        if need_browser_opt:
            print(" 11  安装浏览器（检测到当前 Linux 无浏览器，可自定义路径）")
        print(f" 12  纯 VPS 无人值守直连续期开关（当前：{'已开启' if direct_on else '已关闭'}）")
        print(" 13  手动重新检测浏览器环境")
        print(" 14  查看磁盘占用与一键安全瘦身（清理编译缓存/浏览器缓存/旧残留，不碰账号）")
        try:
            from aistudio_api.infrastructure.utils import autostart as _autostart_mod

            _as_st = _autostart_mod.get_autostart_status(PROJECT_ROOT)
            _as_label = (
                "已开启"
                if _as_st.get("enabled")
                else ("Docker 托管" if not _as_st.get("supported") else "已关闭")
            )
        except Exception:
            _as_label = "未检测"
        print(f" 15  开机自启动开关（当前：{_as_label}）")
        print("  0  退出")
        choice = input("选择: ").strip()

        if choice == "1":
            return _start_gateway_with_auto_open(env)
        elif choice == "2":
            _setup_or_start_virtual_desktop(env)
        elif choice == "3":
            _stop_virtual_desktop(env)
        elif choice == "5":
            _choose_mode_interactive()
        elif choice == "6":
            _show_status(env)
        elif choice == "10":
            subprocess.run(
                [sys.executable, str(PROJECT_ROOT / "scripts" / "updater.py"), "apply", "--root", str(PROJECT_ROOT)],
                check=False,
            )
            env = installer.detect_browser_env(trigger="post-update", force=True)
            print("[OK] 已在更新后重新检测一次浏览器环境。")
        elif choice == "11" and need_browser_opt:
            env = _prompt_install_browser()
        elif choice == "12":
            _prompt_direct_rotate_toggle()
        elif choice == "13":
            env = installer.detect_browser_env(trigger="manual", force=True)
            _show_status(env)
        elif choice == "14":
            _prompt_storage_cleanup()
        elif choice == "15":
            _prompt_autostart_toggle()
        elif choice == "0":
            return 0
        else:
            print(f"[!!] 无效选项: {choice}")


if __name__ == "__main__":
    raise SystemExit(main())
