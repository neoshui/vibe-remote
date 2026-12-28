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
TAIL_PAD_SEC = 0.4             # 尾部缓冲：最后一段语音后保留的尾音时长，避免截断轻声尾字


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
    # 尾音延伸：仅对最后一段往后扫描，把低于主语音阈值但仍有能量的轻声尾字
    # 并入最后一段，避免松开按键前丢字。段间间隙不动，避免跨段合并。
    if segments:
        last_s, last_e = segments[-1]
        end_frame = last_e // frame
        while end_frame < n_frames and rms[end_frame] > SILENCE_FLOOR:
            end_frame += 1
        segments[-1] = (last_s, end_frame * frame)
    # 超长段硬切（无静音的连续长句），并丢弃过短段
    # 注意：最后一段经过尾音延伸后可能仍短于 MIN_SEGMENT_SEC（轻声尾字场景），
    # 这类段是主语音的延伸而非噪声，保留不丢弃
    out = []
    for idx, (s, e) in enumerate(segments):
        while (e - s) / sr > MAX_SEGMENT_SEC:
            out.append((s, s + int(MAX_SEGMENT_SEC * sr)))
            s += int(MAX_SEGMENT_SEC * sr)
        out.append((s, e))
    result = []
    for i, (s, e) in enumerate(out):
        is_last = (i == len(out) - 1)
        if (e - s) / sr >= MIN_SEGMENT_SEC or is_last:
            result.append((s, e))
    return result


def _recognize_segment(samples, sr, sensevoice=None, whisper=None):
    """单段识别：收集双引擎候选，交给语言模型按困惑度选优（语音输入法式纠错）。
    单引擎或 LM 不可用时回退到旧的启发式路由。"""
    if sensevoice is None:
        return decode_with(whisper, samples, sr), "whisper"
    if whisper is None or ASR_ENGINE == "sensevoice":
        return decode_with(sensevoice, samples, sr), "sensevoice"
    sv_text = decode_with(sensevoice, samples, sr)
    if not sv_text:
        return decode_with(whisper, samples, sr), "whisper"
    # 纯中文结果直接采用（Whisper 对中文无优势）
    cjk, ascii_letters = _script_stats(sv_text)
    if cjk > 0 and cjk / (cjk + ascii_letters) >= 0.85:
        return lm_correct(sv_text), "sensevoice"
    wh_text = decode_with(whisper, samples, sr)
    if not wh_text:
        return lm_correct(sv_text), "sensevoice"
    # 双候选 → LM 困惑度选优 + 混淆纠错
    return lm_rerank([(sv_text, "sensevoice"), (wh_text, "whisper")])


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
    joined = " ".join(parts)
    # 整段再过一次语言模型纠错（去口水词/混淆表），困惑度选优已在段级完成
    if joined:
        joined = lm_correct(joined)
    return joined, (engines[-1] if engines else "sensevoice")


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


# ---------------- 语言模型纠错（类语音输入法的文本纠错） ----------------
# 原理：用日常口语语料统计字符 n-gram，对识别结果算困惑度（越低越像"人话"），
# 在双引擎候选中选更通顺的一个；再做音近/形近混淆纠错与热词注入。

import math
from collections import defaultdict

LM_CORPUS = """今天天气怎么样 明天有什么安排 帮我查一下明天的日程
帮我打开浏览器 打开微信 回复收到 好的谢谢 稍等一下我看看
把这句话发给他 帮我翻译一下这段文字 这个多少钱 太贵了能不能便宜点
我想吃火锅 晚上去看电影吗 周末一起爬山 最近工作忙不忙
帮我定个闹钟 提醒我下午开会 现在几点了 帮我写一封邮件
打开音乐 音量调大一点 静音 播放周杰伦的歌
这个功能怎么用 设置在哪里 帮我截个图 把文件发给我
你好请问在吗 收到马上处理 我这就来 你先忙你的
帮我查一下天气 明天会下雨吗 记得带伞 路上小心
这个问题怎么解决 报错了吗 把日志发给我看看 重启一下试试
帮我搜索一下相关的资料 参考文献在哪里 引用格式不对
帮我检查一遍代码 有没有语法错误 测试通过了吗 部署上线
数据库连接失败 接口超时了 前端页面加载不出来 缓存清一下
这个需求做完了吗 进度怎么样 周五之前能完成吗 我来跟进
会议纪要整理一下 行动项分配给谁 下次会议时间 发到大群
工资什么时候发 报销单提交了吗 假期还剩几天 加班有调休吗
帮我写个脚本 批量重命名文件 统计一下日志行数 定时任务没跑
服务器磁盘满了 内存占用太高 CPU跑满了 看下进程列表
帮我优化一下这段代码 性能瓶颈在哪里 加个索引 分页查询
把这个函数重构一下 提取公共方法 加上注释 单元测试补一下
帮我看看这个报错 空指针异常 类型不匹配 依赖版本冲突
帮我配置一下环境 安装依赖 虚拟环境激活不了 端口被占用
帮我部署到测试环境 看一下nginx配置 证书快过期了 回滚一下
今天星期几 下个月几号 距离放假还有几天 帮我看一下日历
帮我订个会议室 下午三点有空吗 改成线上会议 发会议邀请
导航去最近的加油站 还有多远 走哪条路不堵 附近有停车场吗
帮我点一杯咖啡 少糖去冰 外卖到了吗 取一下快递
帮我算一下这个数 百分比是多少 平均分多少 四舍五入
这个字怎么读 帮我查一下成语意思 这句话翻译成英文 用英文怎么说
帮我润色一下这段文字 语气再正式一点 精简一下 分段排版
"""

# 编程/科技场景补充语料（用户高频场景）
LM_CORPUS += """vibe coding 用 AI 写代码 打开 Claude Code 帮我写一个接口
FastAPI 路由怎么写 TypeScript 类型报错 React 组件渲染
Docker 容器起不来 GitHub 上的 issue Git 提交历史
Python 虚拟环境 JSON 解析 SQL 查询优化 Linux 权限问题
Wayland 桌面环境 GTK 界面开发 托盘图标 状态栏
语音识别 双引擎模型 SenseVoice Whisper 准确率 热词
"""

def _tokenize(text):
    """中文按字、英文/数字按词切分，作为 LM 的基本单元。"""
    tokens = []
    buf = ""
    for ch in text:
        if ch.isascii() and (ch.isalnum() or ch in "._-"):
            buf += ch
        else:
            if buf:
                tokens.append(buf.lower())
                buf = ""
            if not ch.isspace():
                tokens.append(ch)
    if buf:
        tokens.append(buf.lower())
    return tokens


class CharLM:
    """词级 bigram 语言模型（中文按字、英文按词），加法平滑。"""

    def __init__(self, text):
        self.uni = defaultdict(int)
        self.bi = defaultdict(int)
        tokens = _tokenize(text)
        self.vocab = len(set(tokens))
        for i, tk in enumerate(tokens):
            self.uni[tk] += 1
            if i >= 1:
                self.bi[tokens[i-1] + "\uE000" + tk] += 1
        self.total = len(tokens)

    def _logprob(self, tk, prev):
        v = max(self.vocab, 1)
        p_uni = (self.uni[tk] + 0.5) / (self.total + 0.5 * v)
        if prev:
            ctx = prev + "\uE000" + tk
            p_bi = (self.bi[ctx] + 1.0) / (self.bi[prev] + 1.0 * v)
        else:
            p_bi = p_uni
        return math.log(max(p_bi, 1e-12))

    def perplexity(self, text):
        """平均每词困惑度，越低越通顺。空文本返回 inf。"""
        tokens = _tokenize(text)
        if not tokens:
            return float("inf")
        logp = 0.0
        prev = ""
        for tk in tokens:
            logp += self._logprob(tk, prev)
            prev = tk
        return math.exp(-logp / len(tokens))


_LM = None


def get_lm():
    global _LM
    if _LM is None:
        _LM = CharLM(LM_CORPUS)
    return _LM


# 音近/形近混淆纠错表：识别常见 ASR 同音错字 → 正确写法
# 左侧为易错模式，右侧为正确写法（正则）
ASR_CONFUSION_FIXES = [
    (r"哎，?我", "我"),                       # 句首发语词
    (r"嗯，?我", "我"),
    (r"那个那个", "那个"),
    (r"这个这个", "这个"),
    (r"就是就是", "就是"),
    (r"然候", "然后"),
    (r"因该", "应该"),
    (r"在见", "再见"),
    (r"作天", "昨天"),
    (r"今晚上", "今天晚上"),
    (r"作饭", "做饭"),
    (r"以经", "已经"),
    (r"再会", "再见"),
    (r"报歉", "抱歉"),
]

# 语气词/口水词清理：句首与重复的语气词、重复标点
_FILLER_PATTERNS = [
    (r"^(哎|嗯|呃|额|那个|这个|就是|然后)[，,]\s*", ""),
    (r"^(哎|嗯|呃|额)[，,]?", ""),
    (r"([，、])\s*([，、])", r"\1"),
    (r"([了吧呢啊哦哈])\1+", r"\1"),
]


def lm_correct(text):
    """对识别文本做轻量纠错：去口水词/发语词 + 高置信混淆表。"""
    if not text:
        return text
    corrected = text.strip()
    for pattern, repl in _FILLER_PATTERNS:
        corrected = re.sub(pattern, repl, corrected)
    for pattern, repl in ASR_CONFUSION_FIXES:
        corrected = re.sub(pattern, repl, corrected)
    corrected = corrected.strip(" ，、")
    return corrected


def lm_rerank(candidates):
    """从 [(text, engine), ...] 候选中按语言模型困惑度选最通顺的。
    候选不足 2 个时直接返回第一个。"""
    candidates = [(t, e) for t, e in candidates if t and t.strip()]
    if not candidates:
        return "", "none"
    if len(candidates) == 1:
        return candidates[0][0], candidates[0][1]
    lm = get_lm()
    best_text, best_engine, best_ppl = None, None, float("inf")
    for text, engine in candidates:
        # 先做混淆纠错再算困惑度，避免口水词干扰
        cand = lm_correct(text)
        ppl = lm.perplexity(cand)
        if ppl < best_ppl:
            best_text, best_engine, best_ppl = cand, engine, ppl
    return best_text or "", best_engine or "none"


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
