#!/usr/bin/env python3
"""
小米蓝牙语音遥控器 + 本地双引擎（SenseVoice-Small 中文 + Whisper Small 英文）语音转文字自动上屏脚本 (Wayland)
默认按住语音键 (code=217) 开始录音，松开后自动识别并 Ctrl+V 粘贴到当前光标处。
"""

import atexit
import glob
import json
import os
import re
import signal
import struct
import subprocess
import sys
import tempfile
import time
import wave

import evdev
import numpy as np
import sherpa_onnx

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MODEL_DIR = os.path.join(BASE_DIR, "models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17")
WHISPER_DIR = os.path.join(BASE_DIR, "models/sherpa-onnx-whisper-small")
WAV_PATH = os.path.join(tempfile.gettempdir(), "remote_voice_ptt.wav")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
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
    "asr_engine": "auto",  # auto（双引擎路由）| sensevoice | whisper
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
    if "REMOTE_ASR_ENGINE" in os.environ:
        cfg["asr_engine"] = os.environ["REMOTE_ASR_ENGINE"].lower()
    return cfg


CFG = load_config()
PTT_KEY_CODE = int(CFG["ptt_code"])
REMOTE_MODE = str(CFG["mode"]).lower()
ASR_ENGINE = str(CFG.get("asr_engine", "auto")).lower()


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


def load_sensevoice():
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
    print("SenseVoice 模型加载完成！", flush=True)
    return recognizer


def load_whisper():
    encoder = os.path.join(WHISPER_DIR, "small-encoder.int8.onnx")
    decoder = os.path.join(WHISPER_DIR, "small-decoder.int8.onnx")
    tokens = os.path.join(WHISPER_DIR, "small-tokens.txt")
    missing = [p for p in (encoder, decoder, tokens) if not os.path.exists(p)]
    if missing:
        raise FileNotFoundError(f"未找到 Whisper 模型文件: {missing}")
    print("正在加载本地 Whisper Small (int8) 模型...", flush=True)
    # language="" 在 sherpa-onnx 2.0.4 中启用语言自动检测；
    # "auto" 会被拒绝（Invalid language），固定 "zh"/"en" 则会胡译另一种语言。
    recognizer = sherpa_onnx.OfflineRecognizer.from_whisper(
        encoder=encoder,
        decoder=decoder,
        tokens=tokens,
        language="",
        num_threads=4,
        decoding_method="greedy_search",
    )
    print("Whisper 模型加载完成！", flush=True)
    return recognizer


def load_recognizers():
    """按 asr_engine 配置加载引擎：auto=双引擎，sensevoice/whisper=单引擎。"""
    engine = ASR_ENGINE
    if engine == "whisper":
        return None, load_whisper()
    if engine == "sensevoice":
        return load_sensevoice(), None
    # auto：双引擎，加载失败时降级到单引擎并继续运行
    sensevoice = None
    whisper = None
    try:
        sensevoice = load_sensevoice()
    except Exception as exc:
        print(f"⚠️  SenseVoice 加载失败，退化为 Whisper-only: {exc}", flush=True)
    try:
        whisper = load_whisper()
    except Exception as exc:
        print(f"⚠️  Whisper 加载失败，退化为 SenseVoice-only: {exc}", flush=True)
    if sensevoice is None and whisper is None:
        raise RuntimeError("双引擎均加载失败")
    return sensevoice, whisper


def decode_with(recognizer, samples, sr):
    stream = recognizer.create_stream()
    stream.accept_waveform(sr, samples)
    recognizer.decode_stream(stream)
    return stream.result.text.strip()


def _script_stats(text):
    """返回 (CJK 字符数, ASCII 字母数)，用于双引擎路由判定。"""
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    ascii_letters = sum(1 for ch in text if ch.isascii() and ch.isalpha())
    return cjk, ascii_letters


# 分段参数：按静音切段，单段最长 12s，短于 0.35s 的段视为噪声丢弃。
# VAD 用相对能量阈值：语音段峰值的 SPEECH_REL_THRESHOLD 倍以下视为静音/底噪，
# 避免绝对阈值在轻声/远讲时把句中弱音当静音、把一句话误切成多段导致碎片化识别。
MAX_SEGMENT_SEC = 12.0
MIN_SEGMENT_SEC = 0.35
SILENCE_REL_THRESHOLD = 0.18   # 相对语音峰值 RMS 的能量阈值
SILENCE_FLOOR = 0.004          # 绝对下限，防止全静音录音被当成全是语音
SILENCE_HANGOVER_SEC = 0.6     # 挂起：短于此时长的间隙不切段


def split_by_silence(samples, sr, frame_ms=20):
    """按静音把长录音切成段，返回 [(start, end), ...] 样本区间。
    长音频整段一次性解码会丢/串内容（实测中文×3 只剩碎片、英文×3 只剩第一遍），
    分段后再逐段解码可避免。"""
    frame = max(1, int(sr * frame_ms / 1000.0))
    n_frames = len(samples) // frame
    if n_frames == 0:
        return []
    rms = np.sqrt(np.mean(samples[: n_frames * frame].reshape(n_frames, frame) ** 2, axis=1))
    speech_peak = float(rms.max()) if n_frames else 0.0
    if speech_peak <= SILENCE_FLOOR:
        return []
    threshold = max(speech_peak * SILENCE_REL_THRESHOLD, SILENCE_FLOOR)
    is_speech = rms > threshold
    # 挂起：短于挂起时长的间隙不切段，避免把句中停顿误切成多段
    hangover_frames = max(1, int(SILENCE_HANGOVER_SEC * 1000 / frame_ms))
    segments, start = [], None
    silence_run = 0
    for i, speech in enumerate(is_speech):
        if speech:
            if start is None:
                start = i
            silence_run = 0
        elif start is not None:
            silence_run += 1
            if silence_run >= hangover_frames:
                segments.append((start * frame, (i - silence_run + 1) * frame))
                start, silence_run = None, 0
    if start is not None:
        segments.append((start * frame, n_frames * frame))
    # 超长段硬切（无静音的连续长句），并丢弃过短段
    out = []
    for s, e in segments:
        while (e - s) / sr > MAX_SEGMENT_SEC:
            out.append((s, s + int(MAX_SEGMENT_SEC * sr)))
            s += int(MAX_SEGMENT_SEC * sr)
        out.append((s, e))
    return [(s, e) for s, e in out if (e - s) / sr >= MIN_SEGMENT_SEC]


def _recognize_segment(samples, sr, sensevoice=None, whisper=None):
    """单段双引擎路由：SenseVoice 先行，中文占绝对多数时直接采用，
    否则用 Whisper 自动检测复核，复核结果偏英文时采用 Whisper。"""
    if sensevoice is None:
        return decode_with(whisper, samples, sr), "whisper"
    if whisper is None or ASR_ENGINE == "sensevoice":
        return decode_with(sensevoice, samples, sr), "sensevoice"
    sv_text = decode_with(sensevoice, samples, sr)
    if not sv_text:
        return decode_with(whisper, samples, sr), "whisper"
    cjk, ascii_letters = _script_stats(sv_text)
    if cjk > 0 and cjk / (cjk + ascii_letters) >= 0.85:
        return sv_text, "sensevoice"
    wh_text = decode_with(whisper, samples, sr)
    if not wh_text:
        return sv_text, "sensevoice"
    wh_cjk, wh_ascii = _script_stats(wh_text)
    # Whisper 结果以英文为主且 SenseVoice 结果不是纯中文 → Whisper 更可靠（英文/专名更准）
    if wh_ascii > 0 and wh_cjk / (wh_cjk + wh_ascii) < 0.6:
        return wh_text, "whisper"
    return sv_text, "sensevoice"


def recognize(samples, sr, sensevoice=None, whisper=None):
    """按静音分段、逐段路由解码，拼接结果。短音频（≤12s）与旧行为一致。"""
    segments = split_by_silence(samples, sr)
    if len(segments) <= 1:
        if not segments:
            return "", "sensevoice" if sensevoice is not None else "whisper"
        s, e = segments[0]
        return _recognize_segment(samples[s:e], sr, sensevoice=sensevoice, whisper=whisper)
    parts, engines = [], []
    for s, e in segments:
        text, engine = _recognize_segment(samples[s:e], sr, sensevoice=sensevoice, whisper=whisper)
        if text:
            parts.append(text)
            engines.append(engine)
    return " ".join(parts), (engines[-1] if engines else "sensevoice")


_REC_PROC = None


def _cleanup_rec_proc():
    """worker 退出时兜底清理录音进程，避免 arecord 孤儿进程常驻占用麦克风。"""
    global _REC_PROC
    if _REC_PROC is not None and _REC_PROC.poll() is None:
        try:
            _REC_PROC.terminate()
            _REC_PROC.wait(timeout=2)
        except Exception:
            try:
                _REC_PROC.kill()
            except Exception:
                pass
    _REC_PROC = None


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
    try:
        subprocess.run(["wl-copy", "--", text], check=True, timeout=5)
    except Exception as exc:
        # 剪贴板异常不拖垮 worker，直接提示而不粘贴
        print(f"⚠️  剪贴板写入失败，未粘贴 ({exc})", flush=True)
        return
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

    sensevoice_rec, whisper_rec = load_recognizers()
    print(f"已绑定设备: {dev_name} ({dev_path})", flush=True)
    print(f"请按一下遥控器语音键 (code={PTT_KEY_CODE}) 开始录音，再按一下结束并自动上屏。按 Ctrl+C 退出。\n", flush=True)

    dev = evdev.InputDevice(dev_path)
    ui = evdev.UInput.from_device(dev, name="小米遥控器-过滤F5")
    dev.grab()

    global _REC_PROC
    rec_proc = None
    atexit.register(_cleanup_rec_proc)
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
                        rec_proc = _REC_PROC = subprocess.Popen(
                            ["arecord", "-q", "-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "wav", WAV_PATH],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                    elif should_stop:
                        rec_proc.send_signal(signal.SIGINT)
                        try:
                            rec_proc.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            rec_proc.send_signal(signal.SIGTERM)
                            try:
                                rec_proc.wait(timeout=2)
                            except subprocess.TimeoutExpired:
                                rec_proc.kill()
                                rec_proc.wait()
                        rec_proc = _REC_PROC = None

                        # arecord 退出后等文件写稳，避免读到截断的 wav
                        for _ in range(10):
                            if os.path.exists(WAV_PATH) and os.path.getsize(WAV_PATH) >= 1600:
                                break
                            time.sleep(0.05)

                        t0 = time.time()
                        try:
                            samples, sr = read_wav_float32(WAV_PATH)
                        except (wave.Error, EOFError, OSError) as exc:
                            print(f"⚠️  录音文件损坏，已忽略 ({exc})", flush=True)
                            continue
                        if len(samples) / sr < MIN_SEGMENT_SEC:
                            print("⚠️  录音过短，已忽略", flush=True)
                            continue
                        raw_text, engine_used = recognize(
                            samples, sr, sensevoice=sensevoice_rec, whisper=whisper_rec
                        )
                        text = apply_hotwords(raw_text)
                        dt = time.time() - t0

                        if text:
                            print(f"✅ [{dt:.2f}s][{engine_used}] {text}", flush=True)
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
