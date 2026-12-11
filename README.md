# 遥语 VibeRemote

将任意蓝牙遥控器改造成 Linux (Wayland / GNOME) 下的 **Vibe Coding 语音输入与快捷键控制器**。

## 界面预览
![遥语 VibeRemote 主界面](assets/screenshot-main.png)

## 实测性能数据
测试环境：HP ProBook 440 G8 (Debian Sid / GNOME 50.2 Wayland / CPU 4 线程推理)
- **本地语音识别耗时**：`0.09s ~ 0.21s`（SenseVoice-Small，短句秒出字）
- **上屏方式**：`wl-copy` + `ydotool` 模拟 `Ctrl+V`，无需安装第三方桌面语音输入法
- **按键接管**：`evdev` 独占遥控器设备，不影响笔记本自带键盘，支持多按键自定义探测绑定

## 核心特性
- **本地离线语音识别**：内置阿里 **SenseVoice-Small**（ONNX 全精度），中英混杂秒级识别，自动加标点 + 编程英文热词纠错，无需桌面语音输入法。
- **通用遥控器适配**：支持在界面中自由选择输入设备，并通过「一键探测」绑定任意蓝牙遥控器按键。
- **防误触与多模式交互**：
  - **语音键**：支持 Toggle（按一下说 / 再按结束）与 PTT（按住说话）双模式。
  - **菜单键**：短按 `Alt+Tab` 弹出应用切换器（方向键选择、确认键切换）；长按 1 秒进入/退出 **鼠标指针模式**。
  - **返回键**：单击退格删字 / 双击复位到初始键盘模式。
  - **主页键**：一键清空当前输入框。
  - **音量 +/-**：切换标签页（`Ctrl+PageDown` / `Ctrl+PageUp`）。
  - **电源键**：拦截防误触，改为桌面通知 + 提示音。
- **原生 GNOME 界面**：基于 GTK4 + libadwaita，支持后台托盘驻留。

## 系统依赖 (Debian / Ubuntu)
```bash
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-ayatanaappindicator3-0.1 ydotool wl-clipboard alsa-utils
```

## 快速安装
```bash
git clone https://github.com/<你的用户名>/vibe-remote.git
cd vibe-remote
chmod +x install.sh
./install.sh
```
安装完成后，在应用菜单搜索 **“遥语 VibeRemote”** 即可启动。
