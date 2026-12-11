#!/usr/bin/python3
"""
右上角系统托盘图标 (GTK3 + AyatanaAppIndicator3)
"""

import os
import signal
import sys

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3, Gtk

ICON_PATH = os.path.expanduser("~/下载/hermesProject/remote-vibe-coding/remote-icon.svg")
GUI_PID = int(sys.argv[1]) if len(sys.argv) > 1 else 0


def on_show(_item):
    if GUI_PID > 0:
        try:
            os.kill(GUI_PID, signal.SIGUSR1)
        except OSError:
            pass


def on_quit(_item):
    if GUI_PID > 0:
        try:
            os.kill(GUI_PID, signal.SIGTERM)
        except OSError:
            pass
    Gtk.main_quit()


def main():
    indicator = AyatanaAppIndicator3.Indicator.new(
        "xiaomi-remote-vibe",
        ICON_PATH,
        AyatanaAppIndicator3.IndicatorCategory.APPLICATION_STATUS,
    )
    indicator.set_icon_full(ICON_PATH, "遥语 VibeRemote")
    indicator.set_status(AyatanaAppIndicator3.IndicatorStatus.ACTIVE)
    indicator.set_title("遥语 VibeRemote")

    menu = Gtk.Menu()
    item_show = Gtk.MenuItem(label="显示控制面板")
    item_show.connect("activate", on_show)
    menu.append(item_show)

    item_quit = Gtk.MenuItem(label="完全退出")
    item_quit.connect("activate", on_quit)
    menu.append(item_quit)

    menu.show_all()
    indicator.set_menu(menu)
    Gtk.main()


if __name__ == "__main__":
    main()
