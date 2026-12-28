# dsh-courseskip

[![DSH](https://img.shields.io/badge/DeepSeek%20Harness-%3E%3D0.2.1--rc.2%20%3C0.5.0-4EA8DE)](#安装指南)
[![Platform](https://img.shields.io/badge/Platform-Windows-0078D6)](#环境要求)
[![License](https://img.shields.io/badge/License-MIT-green)](./LICENSE)

面向 **DeepSeek Harness (DSH)** 的自主刷课与智能答题插件（基于 Cordis Bundle 规范 + 零第三方依赖 Python 后台控制引擎）。

无需单独申请或配置外部 DeepSeek API：插件通过 DeepSeek Harness 原生附件层将网页端或桌面端画面**直接映射给当前对话中的 DeepSeek 模型**完成看图做题与自主复核。

---

## 核心功能

- **自主视频刷课与精准计时切集**
  - 自动读取并记录当前课程视频时长，后台实时倒计时；
  - 计时结束后延迟 1~2 秒（默认 `1.5s`，可随时调整），**自动清除上一条视频的时长记录**，并智能切换下一个视频循环播放（支持雨课堂、超星、智慧树等平台的跨章节目录树与右上角翻页箭头），同时校验页面是否真实切换以防重复计数。
- **题目画面直映 DeepSeek 自主做题**
  - 检测到弹窗或页面习题（含同源 `iframe` 嵌套题目）时自动暂停计时，后台截取题目画面直接注入 DSH 会话；
  - DeepSeek 读图作答后，插件自动勾选单选/多选选项、填写文本并提交。
- **检查模式（Check Mode）二次复核**
  - 开启后（默认开启），DeepSeek 答完一道题（`stage: "draft"`）时插件会暂缓提交，并重新附带题目画面要求 DeepSeek 自主检查是否存在审题疏漏、否定词误读或计算错误；
  - 复核确认无误或纠错后再以 `stage: "verified"` 正式提交，并统计自检纠错次数。
- **网页端 & 原生桌面端双支持，窗口最小化照常运行**
  - **网页端（`mode: "web"`）**：基于零依赖原生 Chrome DevTools Protocol（CDP）连接，内置防休眠保活与防停滞唤醒看门狗，浏览器窗口最小化或被遮挡时依然可读取进度、截题与切集；
  - **原生桌面端（`mode: "desktop"`）**：基于 Win32 `PrintWindow(PW_RENDERFULLCONTENT)` + `DWMWA_CLOAK` 无感离屏捕获与 `PostMessage` 后台点击/快捷键（自动修正标题栏与边框坐标偏移），最小化状态下不抢焦点、不黑屏。
- **桌面调试悬浮窗**
  - 启动刷课后自动在桌面弹出置顶半透明可拖动/可折叠调试悬浮窗（优先 `PySide6`，未安装时自动无缝回退到 Python 内置 `tkinter` 深色主题，零额外依赖开箱即用）；
  - 实时显示状态、视频标题、记录时长与剩余倒计时进度条，支持一键暂停/恢复、强制切下一集、截屏测试、实时开关检查模式、调整切集延迟与滚动查看调试日志。
- **异常/无法答题与刷课完成弹窗 + 音效提醒**
  - 内置 WAV 音频合成器与 Windows 置顶消息框：遇到无法继续的异常或 DeepSeek 判定无法回答的问题时，弹出置顶警示窗并播放急促双音警示音；全部视频刷完后弹出统计摘要窗并播放完成和弦音。

---

## 环境要求

- **操作系统**：Windows 10 / 11
- **DeepSeek Harness**：`>=0.2.1-rc.2 <0.5.0`（`desktop` profile；已在 `0.4.0-rc.1` 上验证）
- **Node.js**：`>=20.0.0`
- **Python**：自动复用 DeepSeek Harness 内置的 Python 3.12 运行时（零额外 `pip` 安装即可运行；若环境装有 `PySide6` 会自动升级为 Qt 悬浮窗）

---

## 安装指南

### 方式一：通过 GitHub 克隆并一键安装（推荐）

```powershell
git clone https://github.com/Essay-cyber/dsh-courseskip.git
cd dsh-courseskip
node install.mjs install
```

`install.mjs` 会自动备份你的 `~/.dsh/profiles/desktop/package.json`，将插件注册进 `dependencies` 和 `dsh.profile.bundles`，并建立目录链接。安装完成后**重启 DeepSeek Harness** 即可生效。

卸载命令：

```powershell
node install.mjs uninstall
```

### 一键更新插件

直接双击插件目录下的 **`一键更新插件.bat`**，或在命令行运行：

```powershell
node update.mjs
```

脚本会自动从 GitHub 拉取最新代码、校验 DSH 链接并展示最新更新日志；更新完成后重启 DeepSeek Harness 即可生效。

### 方式二：在 DeepSeek Harness Profile 中直接引用 GitHub 仓库

在 `~/.dsh/profiles/desktop/package.json` 的 `dependencies` 中添加：

```json
"dsh-courseskip": "github:Essay-cyber/dsh-courseskip"
```

并将 `"dsh-courseskip"` 加入 `dsh.profile.bundles`，随后在 profile 目录执行依赖安装并重启 DeepSeek Harness。

---

## 快速上手

### 1. 网页端最小化刷课

> 注意：新版 Edge / Chrome（Chromium 136+）在使用默认配置目录时会忽略 `--remote-debugging-port=9222`，必须指定一个独立的 `--user-data-dir`。

直接双击插件目录下的 **`启动调试版Edge.bat`**，或在 PowerShell 中运行：

```powershell
Start-Process msedge -ArgumentList '--remote-debugging-port=9222', "--user-data-dir=$env:USERPROFILE\.dsh\dsh-courseskip\edge-profile"
```

- 不会影响你平时正在使用的 Edge 浏览器；
- 首次在新弹出的刷课专用窗口中登录你的课程账号，登录态会自动保存，以后双击即可保持登录；
- 打开课程视频播放页后，在 DeepSeek Harness 中直接说：

> “帮我启动 dsh-courseskip 网页端刷课，开启检查模式，遇到习题自动看图做题并复核。”

之后即可将浏览器最小化到任务栏，通过桌面悬浮窗实时监控和调试。

### 2. 原生桌面端最小化刷课

打开目标课程桌面客户端，在 DeepSeek Harness 中直接说：

> “先列出桌面窗口，找到课程客户端，用 dsh-courseskip 桌面端模式启动刷课并打开调试悬浮窗。”

---

## 注册的 DSH 工具一览

| 工具名 | 功能说明 |
| :--- | :--- |
| `courseskip_list_targets` | 扫描当前可绑定的网页标签页（CDP）与原生桌面窗口（含最小化窗口） |
| `courseskip_start` | 启动网页端或桌面端刷课任务，默认弹出桌面调试悬浮窗 |
| `courseskip_status` | 查询运行状态、记录时长与剩余倒计时、统计信息及调试日志 |
| `courseskip_wait_event` | 监听习题检测（自动附带题目截图给 DeepSeek）、异常或完成事件 |
| `courseskip_capture_frame` | 随时后台捕获当前课程/习题画面并直接映射给 DeepSeek |
| `courseskip_set_duration` | 手动写入或修正当前视频时长（秒）并立即开始倒计时 |
| `courseskip_answer_quiz` | 提交题目答案（支持检查模式 `draft -> verified` 二阶段复核与 `unanswerable` 呼叫人工） |
| `courseskip_control` | 暂停/恢复/人工处理后继续、停止、切下一集、开关检查模式/网页静音/免打扰、调整延迟、导出复盘报告、显隐悬浮窗 |
| `courseskip_doctor` | 生成自动脱敏的环境诊断报告（自动隐藏用户名与凭证），附带 GitHub Issue 反馈链接 |
| `courseskip_alert` | 主动触发异常警示或刷课完成弹窗与音效 |

---

## 默认配置（`cordis.patch.yml`）

```yaml
- insert:
    - id: dsh-courseskip
      name: dsh-courseskip
      config:
        postVideoDelaySec: 1.5   # 单个视频计时结束后延迟切下一集的秒数
        checkMode: true          # 默认开启检查模式（答题后强制二次复核）
        showOverlay: true        # 启动刷课时自动显示桌面调试悬浮窗
        enableAlerts: true       # 开启异常与完成弹窗 + 音效提醒
        cdpPort: 9222            # 网页端浏览器远程调试端口
```

---

## 开发与自测

```powershell
# 运行 Node 宿主与 Python 守护进程集成测试
npm test

# 运行 Python 核心引擎、时长计时、切集校验与检查模式单元测试
python test/python_engine.test.py -v
```

---

## 常见问题

- **启动浏览器后提示 `9222` 端口未打开？**  
  请确认使用了带 `--user-data-dir` 参数的启动方式（直接双击 `启动调试版Edge.bat` 即可）。
- **如何在刷课期间临时关闭或开启检查模式？**  
  直接在桌面悬浮窗勾选/取消勾选「检查模式(复核)」，或在对话中告诉 DeepSeek 调用 `courseskip_control`。
- **某些特殊网课页面切不到下一集怎么办？**  
  可以在启动时传入 `next_button_selector`（网页端自定义下一集按钮 CSS 选择器）或 `next_button_point` / `next_shortcut`（桌面端坐标或快捷键）。

---

## 免责声明

本项目仅供学习 DeepSeek Harness 插件开发与个人辅助学习研究使用。请遵守所在学校、机构及课程平台的相关使用规定，切勿将其用于任何违规考试或违反平台服务条款的场景。因不当使用产生的一切后果由使用者自行承担。

## License

[MIT](./LICENSE) © [Essay-cyber](https://github.com/Essay-cyber)
