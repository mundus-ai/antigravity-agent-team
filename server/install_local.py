#!/usr/bin/env python3
"""Cross-platform local installer for the Antigravity global `agent-team` plugin.

Installs this repository into `~/.gemini/config/plugins/agent-team` via symlink
(default on macOS/Linux) or directory copy (Windows fallback or `--mode copy`).
Because the bridge Sidecar is bundled inside `sidecars/bridge/`, no separate
sidecar installation step is required.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import sys

PLUGIN_ID = "agent-team"


def default_plugins_root() -> Path:
    return (Path.home() / ".gemini" / "config" / "plugins").resolve()


def plugin_source_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _ignore_copy(_dir: str, names: list[str]) -> set[str]:
    ignored = {".git", "__pycache__", ".pytest_cache", ".DS_Store"}
    return {n for n in names if n in ignored or n.endswith((".pyc", ".pyo", ".db", ".db-wal", ".db-shm"))}


def install_plugin(*, target_root: Path, mode: str = "symlink", force: bool = True) -> Path:
    src = plugin_source_root()
    if not (src / "plugin.json").is_file():
        raise FileNotFoundError(f"未找到插件清单：{src / 'plugin.json'}")

    target_root.mkdir(parents=True, exist_ok=True)
    dest = target_root / PLUGIN_ID

    if dest.exists() or dest.is_symlink():
        if not force:
            raise FileExistsError(f"目标路径已存在：{dest}（如需覆盖请加上 --force）")
        if dest.is_symlink() or dest.is_file():
            dest.unlink()
        else:
            shutil.rmtree(dest)

    effective_mode = mode
    if effective_mode == "symlink":
        try:
            os.symlink(src, dest, target_is_directory=True)
        except OSError as exc:
            if os.name == "nt":
                sys.stderr.write(f"[install_local] symlink 不可用 ({exc})，自动回退为 copy 模式。\n")
                effective_mode = "copy"
            else:
                raise

    if effective_mode == "copy":
        shutil.copytree(src, dest, ignore=_ignore_copy)

    print(f"已安装全局插件 `{PLUGIN_ID}`（{effective_mode} 模式）：")
    print(f"  源目录：{src}")
    print(f"  目标位置：{dest}")
    print(f"  内置桥接：{dest / 'sidecars' / 'bridge' / 'sidecar.json'}")
    print("下一步：")
    print("  1. 在 Antigravity 左侧 Plugins 中确认「AI 团队 (agent-team)」已启用；")
    print("  2. 在左侧 Automations 面板中开启「AI 团队直聊桥接」（仅需开启一次）；")
    print("  3. 在任意项目中打开侧边栏或全局页「AI 团队」即可使用！")
    return dest


def uninstall_plugin(*, target_root: Path) -> bool:
    dest = target_root / PLUGIN_ID
    if not dest.exists() and not dest.is_symlink():
        print(f"未找到已安装的全局插件：{dest}")
        return False
    if dest.is_symlink() or dest.is_file():
        dest.unlink()
    else:
        shutil.rmtree(dest)
    print(f"已卸载全局插件 `{PLUGIN_ID}`：{dest}")
    print("提示：您的个人设置与需求池备份默认保留在 ~/.gemini/antigravity/agent_team_state/，未被删除。")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Install/uninstall the global Antigravity `agent-team` plugin.")
    parser.add_argument(
        "--mode",
        choices=("symlink", "copy"),
        default="symlink",
        help="Install mode: symlink (default, recommended for git pull updates) or copy.",
    )
    parser.add_argument(
        "--target-dir",
        default=str(default_plugins_root()),
        help="Target Antigravity global plugins directory (default: ~/.gemini/config/plugins).",
    )
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove the installed global plugin from the target plugins directory.",
    )
    args = parser.parse_args()

    target_root = Path(args.target_dir).expanduser().resolve()
    if args.uninstall:
        uninstall_plugin(target_root=target_root)
        return 0

    install_plugin(target_root=target_root, mode=args.mode, force=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
