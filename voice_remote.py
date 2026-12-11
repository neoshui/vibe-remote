#!/usr/bin/env python3
"""
小米蓝牙语音遥控器 + 本地 SenseVoice-Small 语音转文字自动上屏脚本 (Wayland)
默认按住语音键 (code=217) 开始录音，松开后自动识别并 Ctrl+V 粘贴到当前光标处。
"""

import glob
import json
import os
import re
import signal
import struct
import subprocess
import sys
import time
import wave

import evdev
import numpy as np
import sherpa_onnx

MODEL_DIR = os.path.expanduser(
    "~/下载/hermesProject/remote-vibe-coding/models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
)
WAV_PATH = "/tmp/remote_voice_ptt.wav"
CONFIG_PATH = os.path.expanduser("~/下载/hermesProject/remote-vibe-coding/config.json")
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


def load_config():
    cfg = DEFAULT_CONFIG.copy()
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception:
            pass
    if "REMOTE_MODE" in os.environ:
        cfg["mode"] = os.environ["REMOTE_MODE"].lower()
    if "REMOTE_PTT_CODE" in os.environ:
        cfg["ptt_code"] = int(os.environ["REMOTE_PTT_CODE"])
    return cfg


CFG = load_config()
PTT_KEY_CODE = int(CFG["ptt_code"])
REMOTE_MODE = str(CFG["mode"]).lower()


def find_remote_event_device(target_name="小米蓝牙语音遥控器"):
    """从 /sys/class/input/event*/device/name 自动查找遥控器对应的 /dev/input/eventX"""
    for name_path in sorted(glob.glob("/sys/class/input/event*/device/name")):
        try:
            with open(name_path, "r", encoding="utf-8", errors="ignore") as f:
                name = f.read().strip()
            if target_name in name:
                event_name = name_path.split("/")[4]  # event24
                return f"/dev/input/{event_name}", name
        except OSError:
            continue
    return None, None


def load_recognizer():
    model_path = os.path.join(MODEL_DIR, "model.onnx")
    tokens_path = os.path.join(MODEL_DIR, "tokens.txt")
    if not os.path.exists(model_path):
        raise FileNotFoundError(f"未找到模型文件: {model_path}")
    print("正在加载本地 SenseVoice-Small (fp32) 模型...", flush=True)
    recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=model_path,
        tokens=tokens_path,
        num_threads=4,
        use_itn=True,
        language="auto",
    )
    print("模型加载完成！", flush=True)
    return recognizer


def read_wav_float32(wav_path):
    with wave.open(wav_path, "rb") as wf:
        sample_rate = wf.getframerate()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)
    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    return samples, sample_rate


# 常用编程英文热词/谐音纠错替换表（按需自行增删）
HOTWORD_REPLACEMENTS = [
    (r"vibe\s*coding|vbe\s*coding|歪脖\s*coding", "vibe coding"),
    (r"claude\s*code|克劳德\s*code", "Claude Code"),
    (r"vs\s*code|vscode", "VS Code"),
    (r"fast\s*api|发斯特\s*api", "FastAPI"),
    (r"type\s*script", "TypeScript"),
    (r"java\s*script", "JavaScript"),
    (r"派森|拍森|\bpython\b", "Python"),
    (r"道克|\bdocker\b", "Docker"),
    (r"吉特哈布|\bgithub\b", "GitHub"),
    (r"\bcursor\b|科索", "Cursor"),
    (r"\breact\b|瑞艾克特", "React"),
    (r"\bwayland\b", "Wayland"),
    (r"\blinux\b", "Linux"),
    (r"\bjson\b", "JSON"),
    (r"\bapi\b", "API"),
    (r"\bsql\b", "SQL"),
    (r"\bgit\b", "git"),
]


def apply_hotwords(text):
    for pattern, repl in HOTWORD_REPLACEMENTS:
        text = re.sub(pattern, repl, text, flags=re.IGNORECASE)
    return text


def paste_text(text):
    if not text:
        return
    subprocess.run(["wl-copy", "--", text], check=True)
    # 短暂等待剪贴板就绪，然后用 ydotool 模拟 Ctrl+V (29=LEFTCTRL, 47=V)
    time.sleep(0.05)
    subprocess.run(["ydotool", "key", "29:1", "47:1", "47:0", "29:0"], check=False)


def notify_connected():
    """电源键提示：弹出桌面通知并播放提示音（如果可用）"""
    print("🔔 遥控器已连接", flush=True)
    subprocess.Popen(
        ["notify-send", "-a", "小米遥控器", "-i", "input-gaming", "小米蓝牙语音遥控器", "已连接到电脑，语音与快捷键就绪"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.Popen(
        ["paplay", "/usr/share/sounds/freedesktop/stereo/message.oga"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def main():
    target_dev = CFG.get("device_name", "小米蓝牙语音遥控器")
    dev_path, dev_name = find_remote_event_device(target_dev)
    if not dev_path:
        print(f"未找到输入设备 ({target_dev})，请确认蓝牙已连接。", file=sys.stderr)
        sys.exit(1)

    recognizer = load_recognizer()
    print(f"已绑定设备: {dev_name} ({dev_path})", flush=True)
    print(f"请按一下遥控器语音键 (code={PTT_KEY_CODE}) 开始录音，再按一下结束并自动上屏。按 Ctrl+C 退出。\n", flush=True)

    dev = evdev.InputDevice(dev_path)
    ui = evdev.UInput.from_device(dev, name="小米遥控器-过滤F5")
    dev.grab()

    rec_proc = None
    mouse_mode = False
    alt_tab_active = False
    menu_press_time = 0.0
    menu_long_handled = False
    last_back_time = 0.0
    last_right_time = 0.0
    power_code = int(CFG.get("power_code", 116))
    back_codes = {int(CFG.get("back_code", 158)), 1} if int(CFG.get("back_code", 158)) == 158 else {int(CFG.get("back_code", 158))}
    home_codes = {int(CFG.get("home_code", 172)), 102} if int(CFG.get("home_code", 172)) == 172 else {int(CFG.get("home_code", 172))}
    menu_codes = {int(CFG.get("menu_code", 139)), 127, 273} if int(CFG.get("menu_code", 139)) == 139 else {int(CFG.get("menu_code", 139))}
    vol_up_code = int(CFG.get("vol_up_code", 115))
    vol_down_code = int(CFG.get("vol_down_code", 114))

    try:
        for event in dev.read_loop():
            if event.type == evdev.ecodes.EV_KEY:
                # 1. 电源键：拦截防误触，改为桌面通知+提示音
                if event.code == power_code and CFG.get("power_guard", True):
                    if event.value == 1:
                        notify_connected()
                    continue

                # 2. 返回键：单击=退格删字，双击(<0.4s)=一键复位到初始键盘模式
                if event.code in back_codes and CFG.get("back_delete", True):
                    if event.value == 1:
                        now = time.time()
                        if now - last_back_time < 0.4:
                            mouse_mode = False
                            if alt_tab_active:
                                subprocess.run(["ydotool", "key", "56:0"], check=False)
                                alt_tab_active = False
                            last_back_time = 0.0
                            print("🔄 已复位到初始键盘模式", flush=True)
                            subprocess.Popen(
                                ["notify-send", "-a", "小米遥控器", "模式复位", "🔄 已回到初始键盘模式"],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                            )
                            continue
                        last_back_time = now
                        subprocess.run(["ydotool", "key", "14:1", "14:0"], check=False)
                    elif event.value == 2:
                        subprocess.run(["ydotool", "key", "14:1", "14:0"], check=False)
                    continue

                # 2.5 主页键：清空当前输入框 (Ctrl+A -> Backspace)
                if event.code in home_codes and CFG.get("home_clear", True):
                    if event.value == 1:
                        print("🧹 清空输入框", flush=True)
                        subprocess.run(["ydotool", "key", "29:1", "30:1", "30:0", "29:0", "14:1", "14:0"], check=False)
                    continue

                # 2.8 菜单键：短按 Alt+Tab 切应用，长按(>=1.0s)进入或退出鼠标指针模式
                if event.code in menu_codes and CFG.get("menu_switcher", True):
                    if event.value == 1:
                        menu_press_time = time.time()
                        menu_long_handled = False
                    elif event.value == 2 and not menu_long_handled and (time.time() - menu_press_time >= 1.0):
                        mouse_mode = not mouse_mode
                        menu_long_handled = True
                        mode_name = "🖱️ 鼠标指针模式（方向键移动，确认键左键点击）" if mouse_mode else "⌨️ 正常键盘模式"
                        print(mode_name, flush=True)
                        subprocess.Popen(
                            ["notify-send", "-a", "小米遥控器", "模式切换", mode_name],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                    elif event.value == 0 and not menu_long_handled:
                        if not alt_tab_active:
                            print("🔀 打开应用切换器 (按方向键/菜单键选择，确认键切换)", flush=True)
                            subprocess.run(["ydotool", "key", "56:1"], check=False)
                            time.sleep(0.04)
                            subprocess.run(["ydotool", "key", "15:1", "15:0"], check=False)
                            alt_tab_active = True
                        else:
                            subprocess.run(["ydotool", "key", "15:1", "15:0"], check=False)
                    continue

                # 2.85 应用切换器激活时：按确认键(28)松开 Alt 完成切换
                if alt_tab_active and event.code == 28:
                    if event.value == 1:
                        subprocess.run(["ydotool", "key", "56:0"], check=False)
                        alt_tab_active = False
                    continue

                # 2.9 鼠标指针模式下的方向键与确认键
                if mouse_mode and event.code in (103, 108, 105, 106, 28):
                    if event.code == 28 and event.value == 1:
                        subprocess.run(["ydotool", "click", "0xC0"], check=False)
                    elif event.value in (1, 2):
                        step = 28
                        moves = {
                            103: (0, -step),  # UP
                            108: (0, step),   # DOWN
                            105: (-step, 0),  # LEFT
                            106: (step, 0),   # RIGHT
                        }
                        if event.code in moves:
                            dx, dy = moves[event.code]
                            subprocess.run(["ydotool", "mousemove", "--", str(dx), str(dy)], check=False)
                    continue

                # 3. 音量+ / 音量-：切换标签页 (Ctrl+PageDown / Ctrl+PageUp)
                if event.code == vol_up_code and CFG.get("vol_tab", True):
                    if event.value == 1:
                        subprocess.run(["ydotool", "key", "29:1", "109:1", "109:0", "29:0"], check=False)
                    continue
                if event.code == vol_down_code and CFG.get("vol_tab", True):
                    if event.value == 1:
                        subprocess.run(["ydotool", "key", "29:1", "104:1", "104:0", "29:0"], check=False)
                    continue

                # 3.5 正常模式下：双击右键 (106) 发送 Tab，单击保持原样右移
                if not mouse_mode and not alt_tab_active and event.code == 106 and event.value == 1:
                    now = time.time()
                    if now - last_right_time < 0.35:
                        last_right_time = 0.0
                        subprocess.run(["ydotool", "key", "15:1", "15:0"], check=False)
                        continue
                    last_right_time = now

                # 4. 语音键 (默认 63)：支持 toggle / ptt 两种模式
                if event.code == PTT_KEY_CODE:
                    should_start = False
                    should_stop = False
                    if REMOTE_MODE == "ptt":
                        if event.value == 1 and rec_proc is None:
                            should_start = True
                        elif event.value == 0 and rec_proc is not None:
                            should_stop = True
                    else:
                        if event.value == 1:
                            if rec_proc is None:
                                should_start = True
                            else:
                                should_stop = True

                    if should_start:
                        tip = "松开结束" if REMOTE_MODE == "ptt" else "再按一次结束"
                        print(f"🎙️  正在录音...（{tip}）", flush=True)
                        rec_proc = subprocess.Popen(
                            ["arecord", "-q", "-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "wav", WAV_PATH],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                    elif should_stop:
                        rec_proc.send_signal(signal.SIGINT)
                        rec_proc.wait(timeout=3)
                        rec_proc = None

                        if not os.path.exists(WAV_PATH) or os.path.getsize(WAV_PATH) < 1600:
                            print("⚠️  录音过短，已忽略", flush=True)
                            continue

                        t0 = time.time()
                        samples, sr = read_wav_float32(WAV_PATH)
                        stream = recognizer.create_stream()
                        stream.accept_waveform(sr, samples)
                        recognizer.decode_stream(stream)
                        text = apply_hotwords(stream.result.text.strip())
                        dt = time.time() - t0

                        if text:
                            print(f"✅ [{dt:.2f}s] {text}", flush=True)
                            paste_text(text)
                        else:
                            print("⚠️  未识别到有效语音", flush=True)
                    continue  # 吞掉语音键(F5)，不透传给系统

            # 其他按键原样透传
            ui.write_event(event)
            if event.type != evdev.ecodes.EV_SYN:
                ui.syn()
    finally:
        try:
            dev.ungrab()
        except OSError:
            pass
        ui.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已退出。")
