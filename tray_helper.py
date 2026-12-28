#!/usr/bin/python3
"""
右上角系统托盘图标 (GTK3 + AyatanaAppIndicator3)

右键点击图标打开菜单，可直接启停监听（通过 SIGUSR2 通知主窗口）；
菜单状态通过 tray_status.json 与主窗口双向同步，托盘每 2 秒轮询刷新。

同步要点：AyatanaAppIndicator3 在 set_menu 后把菜单导出给 Shell 并缓存，
之后对已有 MenuItem 改 label 不会重新导出。因此状态变化时必须重建整个
Gtk.Menu 并重新 indicator.set_menu()，且仅在状态变化时重建，避免轮询空转。

动态图标：按状态在缓存目录生成带右下角徽章点的 SVG（录音红、完成绿等），
通过 set_icon_full 切换。
"""

import json
import os
import signal
import sys

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3, GLib, Gtk

BASE_ICON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "remote-icon.svg")
# 状态文件放在托盘脚本同目录（即项目目录），与 gui_app.py 共用
STATUS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tray_status.json")
ICON_DIR = os.path.join(os.path.expanduser("~/.cache/viberemote/icons"))
GUI_PID = int(sys.argv[1]) if len(sys.argv) > 1 else 0

_INDICATOR = None
_MENU = None
_CURRENT_STATE = None

# 监听中/启动中/录音/刚完成 都算“运行中”，菜单显示停止
_ACTIVE_STATES = ("running", "starting", "recording", "done")

# 徽章内芯颜色
BADGE_COLORS = {
    "recording": "#e5484d",  # 录音中：红
    "done": "#30a46c",       # 输入完成：绿
    "starting": "#f5b83d",   # 正在启动：琥珀
    "running": "#3e9bff",    # 待机监听：蓝
    "stopped": "#8a8d93",    # 已停止：灰
}

TITLES = {
    "recording": "遥语 VibeRemote — 录音中",
    "done": "遥语 VibeRemote — 已上屏",
    "starting": "遥语 VibeRemote — 正在启动…",
    "running": "遥语 VibeRemote — 监听中",
    "stopped": "遥语 VibeRemote — 已停止",
}


def read_status():
    try:
        with open(STATUS_PATH, "r", encoding="utf-8") as f:
            return json.load(f).get("state", "stopped")
    except Exception:
        return "stopped"


def send_signal(sig):
    if GUI_PID > 0:
        try:
            os.kill(GUI_PID, sig)
            return True
        except OSError:
            pass
    return False


def on_show(_item):
    send_signal(signal.SIGUSR1)


def on_toggle(_item):
    # SIGUSR2: 主窗口在主循环中切换监听启停；400ms 后单次刷新
    send_signal(signal.SIGUSR2)
    GLib.timeout_add(400, _refresh_once)


def _refresh_once():
    refresh_menu()
    return False  # 单次执行，不重复


def on_quit(_item):
    send_signal(signal.SIGTERM)
    Gtk.main_quit()


def icon_for_state(state):
    """生成带状态徽章的 SVG（内容未变时不重写文件），返回缓存路径。"""
    color = BADGE_COLORS.get(state, BADGE_COLORS["stopped"])
    try:
        with open(BASE_ICON_PATH, "r", encoding="utf-8") as f:
            base = f.read()
    except OSError:
        return BASE_ICON_PATH
    badge = (
        f'  <circle cx="50" cy="50" r="8" fill="{color}" stroke="#ffffff" stroke-width="2.2"/>\n'
    )
    content = base.replace("</svg>", badge + "</svg>")
    try:
        os.makedirs(ICON_DIR, exist_ok=True)
        path = os.path.join(ICON_DIR, f"{state}.svg")
        try:
            with open(path, "r", encoding="utf-8") as f:
                if f.read() == content:
                    return path
        except OSError:
            pass
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return path
    except OSError:
        return BASE_ICON_PATH


def build_menu(state):
    """按状态从零构建菜单（每次状态变化都重建，确保 Shell 重新导出）。"""
    menu = Gtk.Menu()

    item_toggle = Gtk.MenuItem(
        label="⏹ 停止监听" if state in _ACTIVE_STATES else "▶ 启动监听"
    )
    item_toggle.connect("activate", on_toggle)
    menu.append(item_toggle)

    menu.append(Gtk.SeparatorMenuItem())

    item_show = Gtk.MenuItem(label="显示控制面板")
    item_show.connect("activate", on_show)
    menu.append(item_show)

    menu.append(Gtk.SeparatorMenuItem())

    item_quit = Gtk.MenuItem(label="完全退出")
    item_quit.connect("activate", on_quit)
    menu.append(item_quit)

    menu.show_all()
    return menu


def refresh_menu():
    """仅当状态变化时重建菜单 + 切换图标 + 更新标题（True 保持 2 秒轮询）。"""
    global _CURRENT_STATE, _MENU
    if _INDICATOR is None:
        return True
    state = read_status()
    if state == _CURRENT_STATE:
        return True
    _CURRENT_STATE = state
    title = TITLES.get(state, TITLES["stopped"])
    if _MENU is not None:
        try:
            _MENU.destroy()
        except Exception:
            pass
    _MENU = build_menu(state)
    _INDICATOR.set_menu(_MENU)
    _INDICATOR.set_icon_full(icon_for_state(state), title)
    _INDICATOR.set_title(title)
    return True


def main():
    global _INDICATOR
    indicator = AyatanaAppIndicator3.Indicator.new(
        "xiaomi-remote-vibe",
        BASE_ICON_PATH,
        AyatanaAppIndicator3.IndicatorCategory.APPLICATION_STATUS,
    )
    indicator.set_icon_full(BASE_ICON_PATH, "遥语 VibeRemote")
    indicator.set_status(AyatanaAppIndicator3.IndicatorStatus.ACTIVE)
    indicator.set_title("遥语 VibeRemote")
    _INDICATOR = indicator
    refresh_menu()
    GLib.timeout_add_seconds(2, refresh_menu)
    Gtk.main()


if __name__ == "__main__":
    main()
