#!/usr/bin/env bash
set -e

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
SENSEVOICE_DIR="$APP_DIR/models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
WHISPER_DIR="$APP_DIR/models/sherpa-onnx-whisper-small"

echo ">>> 1. 安装 Python 依赖..."
pip install -r "$APP_DIR/requirements.txt"

mkdir -p "$APP_DIR/models"

if [ ! -f "$SENSEVOICE_DIR/model.onnx" ]; then
  echo ">>> 2. 下载 SenseVoice-Small 模型（中文优先，~200MB）..."
  cd "$APP_DIR/models"
  curl -L -o sense-voice.tar.bz2 "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17.tar.bz2"
  tar -xjf sense-voice.tar.bz2
  rm -f sense-voice.tar.bz2
fi

if [ ! -f "$WHISPER_DIR/model.int8.onnx" ]; then
  echo ">>> 3. 下载 Whisper Small 模型（英文/混合，~230MB）..."
  cd "$APP_DIR/models"
  curl -L -o whisper-small.tar.bz2 "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-whisper-small.tar.bz2"
  tar -xjf whisper-small.tar.bz2
  rm -f whisper-small.tar.bz2
fi

echo ">>> 4. 安装桌面图标与启动器..."
mkdir -p ~/.local/share/icons/hicolor/scalable/apps ~/.local/share/applications
cp "$APP_DIR/remote-icon.svg" ~/.local/share/icons/hicolor/scalable/apps/com.neoshui.XiaomiRemoteVibe.svg

cat > ~/.local/share/applications/com.neoshui.XiaomiRemoteVibe.desktop <<EOF
[Desktop Entry]
Type=Application
Name=遥语 VibeRemote
Comment=通用蓝牙遥控器语音输入与快捷键助手
Exec=/usr/bin/python3 $APP_DIR/gui_app.py
Icon=com.neoshui.XiaomiRemoteVibe
Terminal=false
Categories=Utility;AudioVideo;
StartupNotify=true
StartupWMClass=com.neoshui.XiaomiRemoteVibe
EOF

gtk-update-icon-cache -f -t ~/.local/share/icons/hicolor 2>/dev/null || true
update-desktop-database ~/.local/share/applications 2>/dev/null || true

echo "✅ 安装完成！请在应用菜单搜索「遥语 VibeRemote」启动。"
