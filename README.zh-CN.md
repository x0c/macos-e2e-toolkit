**语言：** [English](README.md) | 简体中文

# macos-e2e-toolkit

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](LICENSE)
[![Platform: macOS](https://img.shields.io/badge/Platform-macOS-black.svg)](#前置条件)
[![skills.sh](https://skills.sh/b/x0c/macos-e2e-toolkit)](https://skills.sh/x0c/macos-e2e-toolkit)

**在后台自动测试、审计并回归原生 macOS 桌面应用——不抢前台窗口，不移动物理鼠标。**

`macos-e2e-toolkit` 将一套带安全护栏的 Python E2E 测试框架（`macos-e2e`，基于 [`cua-driver`](https://cua.ai/docs/cua-driver/quickstart)、macOS Accessibility 与 `screencapture -l`）与一份 AI 编程助手技能（[`SKILL.md`](SKILL.md)）打包在一起，适用于 Claude Code、Codex、Cursor、Pi、OpenCode 和 Antigravity。

> **100% 本地执行 · 零遥测 · 不抢焦点 · 仅限 macOS**
> 所有操作都在你当前工作的窗口背后静默运行。每次驱动调用前后都会校验前台进程 PID 与光标位置（越界即抛 `FocusViolation`），并默认拦截 `Cmd+Q`、`Cmd+Tab`、`Cmd+H`、`Cmd+Space` 等高危系统快捷键。

---

## 为什么需要它

让 AI 助手直接测 macOS 桌面程序，通常会遇到三个痛点：抢走鼠标和前台焦点打断人工作、靠 Mock/测试开关绕过真实渲染与持久化导致“假绿”、以及锁屏或切桌面（Space）后静默卡死。

`macos-e2e-toolkit` 针对性地解决这三类问题：

| 能力 | 具体效果 |
|---|---|
| **不打扰的后台驱动** | 通过 `open -g -n -a` 后台启动应用，在后台完成 AX 点按、快捷键、菜单调用和滚轮操作，全程断言前台不变、光标零漂移。 |
| **无惧遮挡的像素基线** | 按 `window_id` 直接抓窗口缓冲（`screencapture -l`），即使窗口被完全遮挡也能准确对比 Retina 像素，并输出 `actual.png` / `baseline.png` / `diff.png` 与 `manifest.json` 证据清单。 |
| **一键回归与随手快验** | `macos-e2e run .` 自动初始化并运行 `Tests/E2E` 套件；`macos-e2e do` 无需写套件即可单步执行后台点击、热键、菜单、读取 AX 文本或截图。 |
| **内置 CUA 审计计量** | `macos-e2e audit-call` 与 `macos-e2e audit-aggregate` 自动记录每次调用的耗时、响应体积与拒绝原因（`metrics.tsv`），便于实机摸底与多 Agent 并行审计。 |
| **沉淀实战经验的 Agent Skill** | [`SKILL.md`](SKILL.md) 指导 Agent 缺工具时自动按官方路径安装、先分类窗口再动手、规避 live-preview 编辑器误写陷阱，以及执行反“假绿”门禁。 |

---

## 安装（仅限 macOS）

### 1. 安装 `macos-e2e` 命令行工具

```bash
uv tool install git+https://github.com/x0c/macos-e2e-toolkit.git
```

<details>
<summary>备选：使用 pipx 或从源码本地安装</summary>

```bash
# 使用 pipx
pipx install git+https://github.com/x0c/macos-e2e-toolkit.git

# 从本地克隆安装
git clone https://github.com/x0c/macos-e2e-toolkit.git
cd macos-e2e-toolkit
uv venv && uv pip install -e .
```

</details>

### 2. 安装 `cua-driver`（必需的底层驱动）

按 [Cua Driver 官方快速入门](https://cua.ai/docs/cua-driver/quickstart) 安装 `cua-driver`（`>= 0.56`），然后执行一次权限授权：

```bash
cua-driver permissions grant
```

同时在 **系统设置 → 隐私与安全性** 中，为承载 Agent 的终端或 IDE 开启 **辅助功能（Accessibility）** 和 **录屏与系统音频录制（Screen Recording）** 权限。

### 3. 安装 Agent Skill

```bash
npx skills add x0c/macos-e2e-toolkit -g
```

该命令会把 `macos-swift-e2e` 技能（`SKILL.md` 及 `references/`）安装到你的编程助手环境中。若 Agent 在一台新 Mac 上加载了该技能但尚未安装 `macos-e2e` 或 `cua-driver`，技能会直接引导它从官方源安装并用 `macos-e2e doctor` 完成体检。

---

## 快速上手

### 1. 环境体检

```bash
macos-e2e doctor
```

### 2. 初始化并运行确定性 E2E 套件

```bash
macos-e2e run /path/to/your-macos-app
```

首次运行会自动创建 `Tests/E2E/`（含 `conftest.py`、`e2e.json`、`run_e2e.sh`、`test_app_smoke.py`）并生成初始像素基线；再次运行即可验证确定性匹配（`diff_ratio == 0.0`）。

### 3. 单步后台操作（无需创建套件）

```bash
# 读取运行中应用的 AX 文本并截取窗口
macos-e2e do --app MyApp --text --shot /tmp/myapp.png

# 后台按快捷键打开设置窗并读取控件标签
macos-e2e do --app MyApp --hotkey cmd+, --window-title "Settings" --labels

# 后台触发应用菜单项
macos-e2e do --pid 1234 --menu "View>Zoom In"
```

### 4. 带计量的实机 CUA 审计

```bash
CUA_AUDIT_LOG=./audit/myapp/metrics.tsv CUA_AUDIT_SESSION=audit-myapp \
  macos-e2e audit-call get_window_state '{"session":"audit-myapp","pid":1234,"window_id":567,"query":"AXTextArea","include_screenshot":false}'

macos-e2e audit-aggregate ./audit
```

---

## 被测 macOS 应用接入

SwiftUI 的 `WindowGroup` 在后台启动（`open -g`）时默认不会创建窗口，直到应用被激活。为了让应用支持后台无焦点测试，只需加入一小段 `--e2e-testing` 启动钩子：用 AppKit `NSWindow` 配合 `orderBack(nil)` 后台出窗、按 `--e2e-root` 隔离测试数据目录，并固定外观主题。

可直接复用的 Swift 接入模板见 [`references/app-integration-swift.md`](references/app-integration-swift.md)。

---

## 前置条件

- **系统**：macOS 14+（Apple Silicon 或 Intel）。本工具强依赖 AppKit、Quartz、AXUIElement 与 `screencapture -l`，不支持 Linux 或 Windows。
- **Python**：3.11+（推荐 `uv` 或 `pipx`）。
- **驱动**：[`cua-driver`](https://cua.ai/docs/cua-driver/quickstart) `0.56+`。
- **屏幕状态**：需要屏幕唤醒且已解锁，且目标窗口位于当前桌面（macOS 锁屏后会隐藏窗口 AX 树与渲染缓冲）。

---

## 文档导航

- [`SKILL.md`](SKILL.md) — Agent 技能正文：安装引导、模式选择、安全红线、测试 API、反“假绿”门禁与排障手册。
- [`references/cua-audit-guide.md`](references/cua-audit-guide.md) — 观测成本表、两步窗口分类法、实机变更安全与多 Agent 并行规范。
- [`references/app-integration-swift.md`](references/app-integration-swift.md) — Swift/AppKit 后台无焦点出窗最小接入代码。
- [`SECURITY.md`](SECURITY.md) — 安全漏洞私密上报方式。

---

## 关联工具

如果你日常同时使用多个 AI 编程助手，可以一并了解同系列本地优先工具：

| 仓库 | 简介 |
| :--- | :--- |
| **[corral](https://github.com/corral-dev/corral)** | 检索本地编程助手会话、派发持久化任务并协同多 Agent 并行工作（覆盖 Claude Code、Codex、OpenCode、Cursor、Pi、Antigravity）。 |
| **[subswap](https://github.com/x0c/subswap)** | 查看剩余额度并在不退登的前提下切换 Claude Code、Codex、Cursor、Kimi Code 与 OpenCode 账号。 |
| **[agentsync](https://github.com/x0c/agentsync)** | 从单一本地真源同步各编程助手的 `AGENTS.md`、`CLAUDE.md`、skills 与 MCP 配置。 |
| **[agent-doc-skills](https://github.com/x0c/agent-doc-skills)** | 可导航的项目知识库技能集（`doc-init`、`doc-update`、`doc-compact`），避免 Agent 每次会话重新摸索仓库。 |
| **[seshkit](https://github.com/x0c/seshkit)** | 解析并导出 Claude Code、Codex、OpenCode、Cursor、Pi 与 Antigravity 的本地会话记录。 |

[MITNC-1.0 License](LICENSE)
