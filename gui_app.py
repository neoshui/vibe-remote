#!/usr/bin/python3
"""
小米蓝牙语音遥控器 - GTK4 + libadwaita 原生桌面控制面板
支持通用蓝牙遥控器设备选择与一键按键探测绑定
"""

import glob
import json
import os
import re
import select
import signal
import struct
import subprocess
import threading
import time
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WORKER_SCRIPT = os.path.join(BASE_DIR, "voice_remote.py")
TRAY_SCRIPT = os.path.join(BASE_DIR, "tray_helper.py")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
ICON_PATH = os.path.join(BASE_DIR, "remote-icon.svg")


def _find_python():
    """优先 conda（带 sherpa_onnx/evdev 依赖），否则回退当前解释器。"""
    conda = os.path.expanduser("~/miniconda3/bin/python3")
    return conda if os.path.exists(conda) else sys.executable


CONDA_PYTHON = _find_python()

DEFAULT_CONFIG = {
    "device_name": "小米蓝牙语音遥控器",
    "mode": "toggle",
    "ptt_code": 63,
    "power_code": 116,
    "back_code": 158,
    "home_code": 172,
    "menu_code": 139,
    "vol_up_code": 115,
    "vol_down_code": 114,
    "power_guard": True,
    "back_delete": True,
    "home_clear": True,
    "menu_switcher": True,
    "vol_tab": True,
}

# (switch_key or None, code_key, title, desc)
KEY_FEATURES = [
    (None, "ptt_code", "语音键", "按一下/按住录音并自动上屏"),
    ("power_guard", "power_code", "电源键", "防误触，改为通知 + 提示音"),
    ("back_delete", "back_code", "返回键", "单击删字 / 双击复位键盘模式"),
    ("home_clear", "home_code", "主页键", "一键清空当前输入框"),
    ("menu_switcher", "menu_code", "菜单键", "短按切应用 / 长按1秒鼠标模式"),
    ("vol_tab", "vol_up_code", "音量 +", "下一标签页 (Ctrl+PageDown)"),
    ("vol_tab", "vol_down_code", "音量 -", "上一标签页 (Ctrl+PageUp)"),
]


def list_input_devices():
    devices = []
    for name_path in sorted(glob.glob("/sys/class/input/event*/device/name")):
        try:
            with open(name_path, "r", encoding="utf-8", errors="ignore") as f:
                name = f.read().strip()
            ev = name_path.split("/")[4]
            if name:
                devices.append((name, f"/dev/input/{ev}"))
        except OSError:
            continue
    return devices


class RemoteControlWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="遥语 VibeRemote · 语音与快捷键助手")
        self.set_default_size(780, 620)

        self.proc = None
        self._done_timer_id = None
        self._rec_fallback_id = None
        self._tray_state = "stopped"
        self.write_tray_status("stopped")
        self.config = self.load_config()
        self.devices = list_input_devices()
        self.code_rows = {}

        toolbar_view = Adw.ToolbarView()
        self.set_content(toolbar_view)

        # 顶部 HeaderBar
        header = Adw.HeaderBar()
        self.restart_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="重启监听服务")
        self.restart_btn.connect("clicked", self.on_restart_clicked)
        header.pack_start(self.restart_btn)

        self.toggle_btn = Gtk.Button(label="启动监听")
        self.toggle_btn.add_css_class("suggested-action")
        self.toggle_btn.connect("clicked", self.on_toggle_clicked)
        header.pack_end(self.toggle_btn)
        toolbar_view.add_top_bar(header)

        # 主滚动内容区
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        toolbar_view.set_content(scrolled)

        clamp = Adw.Clamp(maximum_size=760)
        clamp.set_margin_top(10)
        clamp.set_margin_bottom(14)
        clamp.set_margin_start(14)
        clamp.set_margin_end(14)
        scrolled.set_child(clamp)

        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        clamp.set_child(main_box)

        # 1. 运行状态与设备选择卡片
        status_group = Adw.PreferencesGroup(title="运行状态与设备")
        self.status_row = Adw.ActionRow(
            title="当前状态",
            subtitle="⚪ 未启动 — 点击右上角「启动监听」开始使用",
        )
        icon_img = Gtk.Image.new_from_file(ICON_PATH)
        icon_img.set_pixel_size(24)
        self.status_row.add_prefix(icon_img)
        status_group.add(self.status_row)

        self.dev_row = Adw.ComboRow(title="遥控器设备")
        dev_names = [f"{name} ({path.split('/')[-1]})" for name, path in self.devices] or ["未检测到输入设备"]
        self.dev_row.set_model(Gtk.StringList.new(dev_names))
        target_dev = self.config.get("device_name", "小米蓝牙语音遥控器")
        sel_idx = next((i for i, (n, _) in enumerate(self.devices) if target_dev in n), 0)
        self.dev_row.set_selected(sel_idx)
        self.dev_row.connect("notify::selected", self.on_device_changed)
        status_group.add(self.dev_row)

        self.mode_row = Adw.ComboRow(title="语音键模式")
        model = Gtk.StringList.new(["按一下开始 / 再按结束 (Toggle)", "按住说话 / 松开结束 (PTT)"])
        self.mode_row.set_model(model)
        self.mode_row.set_selected(0 if self.config.get("mode", "toggle") == "toggle" else 1)
        self.mode_row.connect("notify::selected", self.on_mode_changed)
        status_group.add(self.mode_row)
        main_box.append(status_group)

        # 2. 按键配置与探测绑定（双列网格排版）
        cfg_group = Adw.PreferencesGroup(
            title="按键映射与适配探测",
            description="快捷手势：双击右键 = Tab  |  双击返回 = 复位  |  长按菜单 1s = 鼠标模式",
        )
        grid = Gtk.Grid(column_spacing=10, row_spacing=8, column_homogeneous=True)
        for idx, (sw_key, code_key, title, desc) in enumerate(KEY_FEATURES):
            code_val = self.config.get(code_key, DEFAULT_CONFIG[code_key])
            card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            card.add_css_class("card")
            card.set_margin_top(2)
            card.set_margin_bottom(2)
            card.set_padding_top = 8

            inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            inner.set_margin_top(8)
            inner.set_margin_bottom(8)
            inner.set_margin_start(12)
            inner.set_margin_end(10)
            inner.set_hexpand(True)

            text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            text_box.set_hexpand(True)
            t_lbl = Gtk.Label(label=f"{title} (键值: {code_val})", xalign=0)
            t_lbl.add_css_class("heading")
            d_lbl = Gtk.Label(label=desc, xalign=0)
            d_lbl.add_css_class("dim-label")
            d_lbl.add_css_class("caption")
            text_box.append(t_lbl)
            text_box.append(d_lbl)
            inner.append(text_box)
            self.code_rows[code_key] = (t_lbl, title, desc)

            probe_btn = Gtk.Button(label="探测", valign=Gtk.Align.CENTER, tooltip_text="点击后按一下遥控器对应按键")
            probe_btn.connect("clicked", self.on_probe_clicked, code_key, title)
            inner.append(probe_btn)

            if sw_key is not None:
                sw = Gtk.Switch(valign=Gtk.Align.CENTER)
                sw.set_active(bool(self.config.get(sw_key, True)))
                sw.connect("notify::active", self.on_switch_toggled, sw_key)
                inner.append(sw)

            card.append(inner)
            grid.attach(card, idx % 2, idx // 2, 1, 1)

        cfg_group.add(grid)
        main_box.append(cfg_group)

        # 3. 最近识别记录
        self.hist_group = Adw.PreferencesGroup(
            title="最近识别记录",
            description="点击任意一条可重新复制到剪贴板",
        )
        self.empty_row = Adw.ActionRow(title="暂无记录", subtitle="按下遥控器语音键说话即可在此显示")
        self.hist_group.add(self.empty_row)
        main_box.append(self.hist_group)

        # 后台托盘与信号处理
        self.connect("close-request", self.on_close_request)
        self.tray_proc = subprocess.Popen(
            ["/usr/bin/python3", TRAY_SCRIPT, str(os.getpid())],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        signal.signal(signal.SIGUSR1, lambda *_: GLib.idle_add(self.present))
        signal.signal(signal.SIGTERM, lambda *_: GLib.idle_add(self.force_quit))
        signal.signal(signal.SIGUSR2, lambda *_: GLib.idle_add(self.on_toggle_from_tray))

    def write_tray_status(self, state):
        """把监听状态写入 tray_status.json，供托盘菜单轮询同步"""
        self._tray_state = state
        try:
            status_path = os.path.join(os.path.dirname(CONFIG_PATH), "tray_status.json")
            with open(status_path, "w", encoding="utf-8") as f:
                json.dump({"state": state, "pid": os.getpid()}, f)
        except Exception:
            pass

    def _cancel_done_timer(self):
        if self._done_timer_id is not None:
            GLib.source_remove(self._done_timer_id)
            self._done_timer_id = None

    def _on_done_fallback(self):
        self._done_timer_id = None
        # 仅在 worker 仍在运行时回落到待机；已停止时保持 stopped
        if self.proc is not None:
            self.write_tray_status("running")
        return False

    def _cancel_rec_fallback(self):
        if self._rec_fallback_id is not None:
            GLib.source_remove(self._rec_fallback_id)
            self._rec_fallback_id = None

    def _on_recording_fallback(self):
        """录音状态兜底：worker 若在录音结束路径上没有输出（识别异常等），
        60 秒后仍停留在 recording 则强制回落 running，避免红点常驻。"""
        self._rec_fallback_id = None
        if self.proc is not None and self._tray_state == "recording":
            self.write_tray_status("running")
        return False

    def on_toggle_from_tray(self):
        """托盘右键菜单触发的监听启停切换（在 GLib 主循环中执行）"""
        if self.proc is None:
            self.start_worker()
        else:
            self.stop_worker()

    def load_config(self):
        cfg = DEFAULT_CONFIG.copy()
        if os.path.exists(CONFIG_PATH):
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    cfg.update(json.load(f))
            except Exception:
                pass
        return cfg

    def save_config(self):
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(self.config, f, ensure_ascii=False, indent=2)

    def on_device_changed(self, combo_row, _pspec):
        idx = combo_row.get_selected()
        if 0 <= idx < len(self.devices):
            self.config["device_name"] = self.devices[idx][0]
            self.save_config()
            if self.proc is not None:
                self.stop_worker()
                self.start_worker()

    def on_probe_clicked(self, btn, code_key, title):
        idx = self.dev_row.get_selected()
        if not (0 <= idx < len(self.devices)):
            return
        dev_path = self.devices[idx][1]
        was_running = self.proc is not None
        if was_running:
            self.stop_worker()

        btn.set_sensitive(False)
        self.status_row.set_subtitle(f"🔍 请在 8 秒内按一下遥控器上的【{title}】...")

        def probe_thread():
            captured = None
            try:
                with open(dev_path, "rb") as dev:
                    end = time.time() + 8
                    while time.time() < end:
                        r, _, _ = select.select([dev], [], [], 0.2)
                        if r:
                            data = dev.read(24)
                            _, _, typ, code, val = struct.unpack("llHHi", data)
                            if typ == 1 and val == 1:
                                captured = code
                                break
            except Exception:
                pass
            GLib.idle_add(self.on_probe_done, btn, code_key, captured, was_running)

        threading.Thread(target=probe_thread, daemon=True).start()

    def on_probe_done(self, btn, code_key, captured, was_running):
        btn.set_sensitive(True)
        if captured is not None:
            self.config[code_key] = captured
            self.save_config()
            t_lbl, title, _desc = self.code_rows[code_key]
            t_lbl.set_label(f"{title} (键值: {captured})")
            self.status_row.set_subtitle(f"✅ 已绑定【{title}】为键值 {captured}")
        else:
            self.status_row.set_subtitle("⚠️ 探测超时，未检测到按键")

        if was_running:
            self.start_worker()

    def on_switch_toggled(self, sw, _pspec, key):
        self.config[key] = sw.get_active()
        self.save_config()
        if self.proc is not None:
            self.stop_worker()
            self.start_worker()

    def on_mode_changed(self, combo_row, _pspec):
        self.config["mode"] = "toggle" if combo_row.get_selected() == 0 else "ptt"
        self.save_config()
        if self.proc is not None:
            self.stop_worker()
            self.start_worker()

    def on_toggle_clicked(self, _btn):
        if self.proc is None:
            self.start_worker()
        else:
            self.stop_worker()

    def refresh_toggle_ui(self, running):
        """统一刷新主窗口启停按钮与状态行（唯一入口，避免多处改按钮导致脱节）"""
        if running:
            self.toggle_btn.set_label("停止监听")
            self.toggle_btn.remove_css_class("suggested-action")
            self.toggle_btn.add_css_class("destructive-action")
            self.status_row.set_subtitle("🟡 正在加载本地双引擎模型（SenseVoice + Whisper）...")
        else:
            self.toggle_btn.set_label("启动监听")
            self.toggle_btn.remove_css_class("destructive-action")
            self.toggle_btn.add_css_class("suggested-action")
            self.status_row.set_subtitle("⚪ 已停止")

    def on_restart_clicked(self, _btn):
        # 直接重启 worker，不走 stop/start 的按钮状态切换，避免中间态闪烁/误同步
        was_running = self.proc is not None
        if self.proc is not None:
            self.stop_worker()
        self.start_worker()
        if not was_running and self.proc is None:
            self.refresh_toggle_ui(False)

    def start_worker(self):
        if self.proc is not None:
            return
        env = os.environ.copy()
        env["REMOTE_MODE"] = self.config.get("mode", "toggle")
        try:
            self.proc = subprocess.Popen(
                [CONDA_PYTHON, "-u", WORKER_SCRIPT],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
            )
        except Exception as exc:
            # worker 无法启动时（如 Python 缺失）回落主解释器，避免状态卡死
            self.proc = subprocess.Popen(
                [sys.executable, "-u", WORKER_SCRIPT],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
            )
        self._cancel_done_timer()
        self._cancel_rec_fallback()
        self.refresh_toggle_ui(True)
        self.write_tray_status("starting")
        threading.Thread(target=self.read_output, args=(self.proc,), daemon=True).start()

    def stop_worker(self):
        if self.proc is not None:
            try:
                self.proc.send_signal(signal.SIGINT)
                self.proc.wait(timeout=2)
            except Exception:
                self.proc.kill()
            self.proc = None
        self._cancel_done_timer()
        self._cancel_rec_fallback()
        self.write_tray_status("stopped")
        self.refresh_toggle_ui(False)

    def read_output(self, proc):
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            GLib.idle_add(self.handle_worker_line, line)
        GLib.idle_add(self.on_worker_exit, proc)

    def on_worker_exit(self, proc):
        if self.proc is proc:
            self.proc = None
            self._cancel_done_timer()
            self._cancel_rec_fallback()
            self.write_tray_status("stopped")
            self.refresh_toggle_ui(False)
            self.status_row.set_subtitle("⚪ 已退出（worker 异常退出，请检查设备/模型）")

    def handle_worker_line(self, line):
        if "模型加载完成" in line or "已绑定设备" in line:
            self.write_tray_status("running")
            self.status_row.set_subtitle("🟢 待机中 — 遥控器已就绪")
        elif "正在录音" in line:
            self._cancel_done_timer()
            self._cancel_rec_fallback()
            self.write_tray_status("recording")
            self._rec_fallback_id = GLib.timeout_add(60000, self._on_recording_fallback)
            self.status_row.set_subtitle("🔴 正在录音... 说话中")
        elif line.startswith("✅"):
            self.status_row.set_subtitle("🟢 待机中 — 已自动粘贴上屏")
            self.write_tray_status("done")
            self._cancel_done_timer()
            self._cancel_rec_fallback()
            self._done_timer_id = GLib.timeout_add(2500, self._on_done_fallback)
            m = re.match(r"^✅\s+\[[^\]]+\](?:\[[^\]]+\])?\s+(.*)$", line)
            text = m.group(1) if m else line
            self.add_history_row(text)
        elif line.startswith("⚠️"):
            self.status_row.set_subtitle(f"🟡 {line}")
            # 录音过短/未识别到语音等表示本轮录音已结束，红点回落待机
            if self._tray_state in ("recording", "done"):
                self._cancel_done_timer()
                self._cancel_rec_fallback()
                if self.proc is not None:
                    self.write_tray_status("running")
        elif self._tray_state == "recording" and not line.startswith(("🔄", "🧹", "🔀", "🔔")):
            # 录音态下收到与录音无关的其他输出，保守回落，避免红点常驻
            self._cancel_rec_fallback()
            if self.proc is not None:
                self.write_tray_status("running")

    def add_history_row(self, text):
        if self.empty_row is not None:
            self.hist_group.remove(self.empty_row)
            self.empty_row = None

        row = Adw.ActionRow(title=text)
        copy_btn = Gtk.Button(icon_name="edit-copy-symbolic", valign=Gtk.Align.CENTER, tooltip_text="复制")
        copy_btn.add_css_class("flat")
        copy_btn.connect("clicked", lambda _b, t=text: subprocess.run(["wl-copy", "--", t], check=False))
        row.add_suffix(copy_btn)
        self.hist_group.add(row)

    def on_close_request(self, _win):
        self.hide()
        return True

    def force_quit(self):
        self.stop_worker()
        if hasattr(self, "tray_proc") and self.tray_proc is not None:
            self.tray_proc.terminate()
        self.get_application().quit()


class RemoteApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id="com.neoshui.XiaomiRemoteVibe")

    def do_activate(self):
        win = self.props.active_window
        if not win:
            win = RemoteControlWindow(self)
        win.present()


if __name__ == "__main__":
    app = RemoteApp()
    app.run(None)
