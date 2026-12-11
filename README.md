# Context Window Meter (`context-window`)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Antigravity](https://img.shields.io/badge/Antigravity-2.0%20Plugin-emerald.svg)](#)
[![Release](https://img.shields.io/github/v/release/tianshan233/antigravity-context-window)](https://github.com/tianshan233/antigravity-context-window/releases)

**Antigravity 原生上下文窗口实时可视化插件**——直接读取本地 `transcript.jsonl` 官方账单字段（零推测），提供「对话内状态条 + Sidecar 辅助面板 + 桌面置顶迷你悬浮窗（HUD）」三层互补监控方案。

---

## 核心特性

1. **对话内轻量状态条（Inline Meter）**
   - 通过 `hooks.json` 在每轮新消息触发 `PreInvocation` 时注入一行实时上下文进度胶囊。
   - 同一轮内多次工具调用自动去重，仅在跨越 `150K` 台阶或突破警戒阈值时提醒 `/compact`，且在 `/compact` 用量回落后自动重新启用告警。
   - **Token 与通道说明**：为规避部分 Antigravity 语言服务器版本对 `metadata.user_markdown` 的反射异常，默认 `inline_channel` 为 `"system_message"`（每轮注入一行轻量系统提示，约消耗 20~40 Tokens）。若希望**完全零 Token 扰动**，可将 `inline_mode` 设为 `"off"`（仅使用 Sidecar 面板与桌面 HUD），或在已修复该问题的宿主版本中手动设为 `"inline_channel": "user_markdown"`。

2. **右侧辅助面板（Sidecar UI）**
   - 位于 `sidecars/context_meter/`，实时展示当前对话上下文占用、前缀缓存命中率、每步 Token 增长柱状图与历史会话排行。
   - 支持一键切换/启停桌面悬浮窗。

3. **桌面迷你悬浮胶囊（Desktop HUD）**
   - 位于 `hud/context_hud.pyw`，纯 Python 标准库 + Tkinter 零第三方依赖。
   - 支持置顶、左键拖拽记忆坐标、单击展开/收起详情面板、一键复制 `/compact`、切换模型参考上限与智能前台跟随。

4. **内置 `/context-window` 技能**
   - 对话中随时输入 `/context-window` 或询问“现在上下文多少”、“还剩多少窗口”，即可获取精确的账单级统计明细。

---

## 让你的 Agent 一键自动配置（推荐）

如果你正在使用 Antigravity（或其他具备终端与文件操作能力的 AI 编程助手），可以直接复制下方提示词发给你的 Agent，让它自动完成下载、安装、校验与启用：

```text
请帮我安装并配置开源的 Antigravity 上下文窗口监控插件 `context-window`：

1. 仓库地址：https://github.com/tianshan233/antigravity-context-window
2. 目标安装路径：
   - Windows: `%USERPROFILE%\.gemini\config\plugins\context-window`
   - macOS / Linux: `~/.gemini/config/plugins/context-window`
3. 请先检查目标目录是否已存在；若不存在，优先使用 `git clone https://github.com/tianshan233/antigravity-context-window.git` 克隆到上述目标目录（若无 git，则下载最新 GitHub Release 的 `context-window-v*.zip` 并解压使 `plugin.json` 位于插件根目录）。
4. 检查本机环境：确认 `python`（Python 3.8+）与 `node`（Node.js 18+）可用。
5. 运行自检命令验证安装是否成功：
   `python "<插件目录>/hud/context_hud.pyw" --self-test`
6. 如 `~/.gemini/config/plugins/` 下有插件注册或启用配置，请确认 `context-window` 已处于启用状态；最后向我汇报安装结果、当前上下文窗口自检数据，以及如何启动桌面悬浮窗（HUD）。
```

---

## 手动安装（开箱即用发行版）

### 方式一：下载 Release 压缩包（推荐，无需 Git）

1. 前往 [Releases](https://github.com/tianshan233/antigravity-context-window/releases) 下载最新的 `context-window-v1.1.1.zip`（或最新正式版）。
2. 解压到 Antigravity 插件目录：
   - **Windows**：`%USERPROFILE%\.gemini\config\plugins\context-window`
   - **macOS / Linux**：`~/.gemini/config/plugins/context-window`
3. 确保目录结构满足 `...\.gemini\config\plugins\context-window\plugin.json`。
4. 重启 Antigravity 或刷新插件即可生效。

### 方式二：Git 克隆

```bash
git clone https://github.com/tianshan233/antigravity-context-window.git "$HOME/.gemini/config/plugins/context-window"
```

---

## 配置说明 (`config.json`)

编辑插件根目录下的 `config.json` 可随时调整行为：

```json
{
  "inline_mode": "every_turn",
  "inline_channel": "system_message",
  "warn_ratio": 0.75,
  "comfort_tokens": 300000,
  "step_jump_alert_tokens": 150000,
  "model_limits": {
    "claude": 200000,
    "gemini": 1000000,
    "deepseek": 1000000,
    "default": 1000000
  }
}
```

| 配置项 | 说明 | 可选值 / 默认值 |
| :--- | :--- | :--- |
| `inline_mode` | 对话内状态条注入模式 | `"every_turn"`（每轮显示）/ `"warn_only"`（仅预警）/ `"off"`（关闭注入，纯 Sidecar + HUD 零 Token） |
| `inline_channel` | 内联状态条注入通道 | `"system_message"`（默认安全兼容，每条约 20~40 Tokens）/ `"user_markdown"`（实验性仅用户可见零 Token 通道） |
| `warn_ratio` | 红色高占用警戒比例 | `0.75`（75%） |
| `comfort_tokens` | 实战舒适线（超出后建议 `/compact`） | `300000` |
| `step_jump_alert_tokens` | 单步/跨台阶额外提醒步长 | `150000` |
| `model_limits` | 各模型家族参考上下文窗口上限 | 按前缀匹配，未命中时回退至 `default` |

---

## 桌面悬浮窗（HUD）快捷启停

- **Windows 一键启动**：双击 `hud/启动上下文悬浮窗.vbs`（无黑框静默运行）
- **Windows 一键关闭**：双击 `hud/关闭上下文悬浮窗.bat`
- **命令行自检**：
  ```bash
  python hud/context_hud.pyw --self-test
  ```

---

## 目录结构

```text
context-window/
├── plugin.json                      # 插件元数据与建议提示词
├── hooks.json                       # PreInvocation / Stop 钩子声明
├── config.json                      # 默认阈值与内联显示模式配置
├── assets/
│   └── logo.svg                     # 插件图标
├── hooks/
│   └── context_hook.py              # 账单解析与零 Token 内联注入脚本
├── hud/
│   ├── context_hud.pyw              # Tkinter 桌面置顶悬浮胶囊（支持 --self-test）
│   ├── 启动上下文悬浮窗.vbs          # Windows 静默启动脚本
│   └── 关闭上下文悬浮窗.bat          # Windows 一键关闭脚本
├── sidecars/
│   └── context_meter/               # Sidecar 辅助面板（Node.js + Web UI）
│       ├── sidecar.json
│       ├── package.json
│       ├── core.mjs                 # 单飞退避标题缓存、分块日志解析与 HUD 控制核心
│       ├── main.mjs
│       └── index.html
├── tests/                           # Node.js & Python 自动化回归测试
└── skills/
    └── context-window/
        └── SKILL.md                 # /context-window 技能说明
```

---

## 环境要求与兼容性

- **Python**：3.8+（桌面 HUD 需要标准库 `tkinter`，Windows 官方安装包默认自带）
- **Node.js**：18+（用于运行 `sidecars/context_meter/main.mjs`）
- **平台说明**：
  - Hook、Sidecar 面板与 Skill 支持 Windows / macOS / Linux。
  - 桌面悬浮窗（HUD）主程序基于跨平台 Tkinter；快捷启停脚本（`.vbs` / `.bat`）及 Sidecar 面板中的启停按钮当前针对 **Windows** 优化。

---

## License

[MIT](LICENSE) © 2026 Tianshan
