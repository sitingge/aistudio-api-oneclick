"""Repack Chrome/Edge (extension.zip) and Firefox (aistudio-pg-cookie-sync.xpi) bundles."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import secrets
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CHROME_FILES = [
    "manifest.json",
    "background.js",
    "popup.html",
    "popup.js",
    "icons/icon16.png",
    "icons/icon48.png",
    "icons/icon128.png",
]

FIREFOX_FILES = [
    "manifest.json",
    "background.js",
    "popup.html",
    "popup.js",
    "icons/icon16.png",
    "icons/icon48.png",
    "icons/icon128.png",
    "火狐安装说明.txt",
]


def _pack(ext_dir: Path, out_file: Path, rel_files: list[str]) -> tuple[str, int]:
    buf = io.BytesIO()
    with zipfile.ZipFile(
        buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as zf:
        for rel in rel_files:
            src = ext_dir / rel
            if not src.is_file():
                raise FileNotFoundError(f"缺少扩展文件: {src}")
            zf.write(src, arcname=rel)
    data = buf.getvalue()
    out_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = out_file.with_name(
        f".{out_file.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    )
    try:
        tmp_file.write_bytes(data)
        tmp_file.replace(out_file)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_file.unlink()
        raise

    with zipfile.ZipFile(out_file) as zf:
        mf = json.loads(zf.read("manifest.json").decode("utf-8"))
        bg_pkg = hashlib.sha256(zf.read("background.js")).hexdigest()[:12]
        bg_src = hashlib.sha256((ext_dir / "background.js").read_bytes()).hexdigest()[
            :12
        ]
        if bg_pkg != bg_src:
            raise RuntimeError(f"{out_file.name} 校验失败: background.js 不一致")
        return str(mf.get("version") or "?"), len(data)


def main() -> int:
    target_root = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT
    chrome_bg = (target_root / "extension" / "background.js").read_bytes()
    firefox_bg = (target_root / "extension-firefox" / "background.js").read_bytes()
    if chrome_bg != firefox_bg:
        raise RuntimeError(
            "extension/background.js 与 extension-firefox/background.js 内容不一致，请先同步后再打包"
        )
    ver_c, size_c = _pack(
        target_root / "extension",
        target_root / "extension" / "extension.zip",
        CHROME_FILES,
    )
    print(f"OK extension/extension.zip -> v{ver_c} ({size_c} bytes)")

    ver_f, size_f = _pack(
        target_root / "extension-firefox",
        target_root / "extension-firefox" / "aistudio-pg-cookie-sync.xpi",
        FIREFOX_FILES,
    )
    print(
        f"OK extension-firefox/aistudio-pg-cookie-sync.xpi -> v{ver_f} ({size_f} bytes)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
